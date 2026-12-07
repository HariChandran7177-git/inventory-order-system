from typing import Optional, Union
import uuid

from fastapi import HTTPException
import httpx
from loguru import logger
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from payment.app.events.producer import emit_order_confirmed, emit_order_failed
from payment.app.models.models import (
    CheckoutItemValidation,
    CheckoutValidationResponse,
    CreateOrderRequest,
    ItemValidationResult,
    Order,
    Payment,
    UpdateOrder,
)
from payment.app.services.checkout import price_breakdown, verify_validation_token
from payment.app.services.inventory_client import INVENTORY_SERVICE_URL, inventory_client
from payment.app.services.payment_gateway import MockPaymentGateway


VALID_TRANSITIONS = {
    "PENDING": {"RESERVED", "FAILED", "EXPIRED"},
    "RESERVED": {"CONFIRMED", "FAILED", "EXPIRED"},
    "CONFIRMED": set(),
    "FAILED": set(),
    "EXPIRED": set(),
}


def _emit(emit, *args) -> None:
    """Publishes a stream event after the DB commit. A Redis error must not turn a finished order into a 500
    with no Payment row; reconciliation and the expiry reaper cover a lost event.
    shortcut: best-effort publish; move to a transactional outbox if lost events show up in reconciliation."""
    try:
        emit(*args)
    except Exception as exc:
        logger.error(f"Failed to publish {getattr(emit, '__name__', 'event')} for order {args[0]}: {exc}")


class OrderStateMachine:
    """
    Enforces the order lifecycle state machine:
    PENDING -> RESERVED -> CONFIRMED | FAILED | EXPIRED
    Rejects illegal transitions with HTTP 409 Conflict.
    """

    @staticmethod
    def validate_transition(current_status: str, new_status: str) -> None:
        curr = (current_status or "").upper()
        target = (new_status or "").upper()

        if curr == target:
            return

        allowed = VALID_TRANSITIONS.get(curr, set())
        if target not in allowed:
            logger.warning(f"Illegal state transition rejected: {curr} -> {target}")
            raise HTTPException(
                status_code=409,
                detail=f"Illegal state transition from {current_status} to {new_status}",
            )


class OrderWorkflowService:
    """
    Coordinates Stage 2 order submission, inventory reservation, and payment processing.
    """

    @staticmethod
    async def _fail(order: Order, session: AsyncSession, reason: str, release: bool) -> None:
        """Marks the order FAILED, optionally releases its reservation, and emits order_failed."""
        order.status = "FAILED"
        session.add(order)
        await session.commit()
        await session.refresh(order)
        if release:
            try:
                async with inventory_client() as client:
                    await client.post(f"/reservations/{order.order_id}/release", json={"reason": reason})
            except Exception as exc:
                # The inventory worker releases it from the order_failed event below.
                logger.error(f"Error releasing reservation {order.order_id}: {exc}")
        _emit(emit_order_failed, order.order_id, order.product_id, order.order_quantity, reason)

    @staticmethod
    async def create_stage2_order(
        req: CreateOrderRequest,
        session: AsyncSession,
    ) -> Order:
        """
        Executes the Stage 2 checkout workflow:
        1. Validates cryptographic token integrity, expiry, and product match.
        2. Creates Order record in PENDING state.
        3. Calls Inventory Service POST /reservations (atomic Lua script) -> RESERVED.
        4. Calls MockPaymentGateway.
        5. On success: confirms the reservation in Inventory, then CONFIRMED + order_confirmed event.
           Inventory refusing the confirm (e.g. reservation expired) fails the order instead.
        6. On failure: FAILED, releases reservation, emits order_failed stream event.
        """
        try:
            token_payload = verify_validation_token(req.validation_token)
        except ValueError as exc:
            logger.warning(f"Validation token rejected: {exc}")
            raise HTTPException(status_code=400, detail=str(exc))

        if req.product_id and str(req.product_id) != str(token_payload.get("product_id")):
            raise HTTPException(
                status_code=400,
                detail="Product ID in request does not match validation token",
            )

        product_id = str(token_payload["product_id"])
        quantity = int(token_payload["quantity"])
        unit_price, fee_per_unit, total = price_breakdown(token_payload["validated_price"], quantity)
        # The order id comes from the token's nonce, so replaying a token returns the same order
        # instead of placing (and charging) a second one at the locked price.
        nonce = token_payload.get("nonce")
        order_id = str(uuid.UUID(hex=nonce)) if nonce else str(uuid.uuid4())
        existing = await session.get(Order, order_id)
        if existing:
            logger.info(f"Validation token replayed; returning existing order {order_id}")
            return existing

        order = Order(
            order_id=order_id,
            product_id=product_id,
            price=unit_price,
            fee_per_unit=fee_per_unit,
            total=total,
            order_quantity=quantity,
            status="PENDING",
        )
        session.add(order)
        try:
            await session.commit()
        except IntegrityError:
            # A concurrent replay of the same token inserted this order first.
            await session.rollback()
            return await session.get(Order, order_id)
        await session.refresh(order)

        # Synchronous HTTPX reservation call to Inventory Service
        reservation_payload = {
            "order_id": order_id,
            "product_id": product_id,
            "quantity": quantity,
            "ttl_seconds": 300,
        }

        try:
            async with inventory_client() as client:
                res_reserve = await client.post("/reservations", json=reservation_payload)
        except httpx.RequestError as exc:
            logger.error(f"Failed to reach inventory service for reservation: {exc}")
            await OrderWorkflowService._fail(order, session, "Unable to connect to inventory service", release=False)
            raise HTTPException(
                status_code=502,
                detail=f"Unable to connect to inventory service at {INVENTORY_SERVICE_URL}",
            )

        if res_reserve.status_code != 200:
            logger.warning(f"Inventory reservation failed with status {res_reserve.status_code}")
            await OrderWorkflowService._fail(order, session, "Insufficient stock or reservation rejected", release=False)
            detail = res_reserve.json().get("detail", "Insufficient stock") if res_reserve.headers.get("content-type") == "application/json" else "Insufficient stock"
            raise HTTPException(status_code=400, detail=detail)

        # Transition to RESERVED
        order.status = "RESERVED"
        session.add(order)
        await session.commit()
        await session.refresh(order)

        # Process payment via Mock Payment Gateway
        success, tx_or_error = await MockPaymentGateway.process_payment(
            order_id=order_id,
            amount=total,
            method=req.payment_method or "credit_card",
            config=req.mock_gateway,
        )

        gateway_tx_id = tx_or_error if success else None
        if success:
            # Stock must be finalized before the order counts as CONFIRMED: if the reservation
            # expired during a slow payment, its units may already be back on sale.
            try:
                async with inventory_client() as client:
                    res_confirm = await client.post(f"/reservations/{order_id}/confirm")
                confirmed = res_confirm.status_code == 200
            except httpx.RequestError as exc:
                logger.error(f"Error finalizing reservation {order_id}: {exc}")
                confirmed = False

            if not confirmed:
                # shortcut: the mock gateway has no refund call; a real gateway must void/refund gateway_tx_id here.
                logger.error(f"Order {order_id} charged ({gateway_tx_id}) but reservation not confirmed: refund required")
                success, tx_or_error = False, "Reservation could not be confirmed (expired or unreachable); payment voided"

        if success:
            order.status = "CONFIRMED"
            session.add(order)
            await session.commit()
            await session.refresh(order)
            _emit(emit_order_confirmed, order_id, product_id, quantity, total)
        else:
            await OrderWorkflowService._fail(order, session, tx_or_error, release=True)

        # Persist payment record
        session.add(Payment(
            order_id=order_id,
            amount=total,
            payment_method=req.payment_method or "credit_card",
            status=order.status,
            provider_tx_id=gateway_tx_id,  # kept on failure too, so a charge that must be refunded is traceable
        ))
        await session.commit()

        return order


class OrderService:
    """
    Order CRUD operations.
    """

    @staticmethod
    async def get_order(order_id: Union[str, int], session: AsyncSession) -> Optional[Order]:
        # Support both int and str identifier lookups
        order = await session.get(Order, order_id)
        if not order and isinstance(order_id, str) and order_id.isdigit():
            order = await session.get(Order, int(order_id))
        return order

    @staticmethod
    async def get_all_orders(session: AsyncSession) -> list[Order]:
        return list((await session.exec(select(Order))).all())

    @staticmethod
    async def update_order(
        order_id: Union[str, int],
        updated_data: UpdateOrder,
        session: AsyncSession,
    ) -> Optional[Order]:
        existing_order = await OrderService.get_order(order_id, session)
        if not existing_order:
            return None

        update_dict = updated_data.model_dump(exclude_unset=True)
        if not update_dict:
            return existing_order

        # Enforce state machine transition validation
        if "status" in update_dict and update_dict["status"] is not None:
            OrderStateMachine.validate_transition(
                current_status=existing_order.status,
                new_status=update_dict["status"],
            )

        for key, value in update_dict.items():
            setattr(existing_order, key, value)

        session.add(existing_order)
        await session.commit()
        await session.refresh(existing_order)
        return existing_order

    @staticmethod
    async def delete_order(order_id: Union[str, int], session: AsyncSession) -> Optional[dict]:
        existing_order = await OrderService.get_order(order_id, session)
        if not existing_order:
            return None

        order_dict = existing_order.model_dump()
        await session.delete(existing_order)
        await session.commit()
        return order_dict

    @staticmethod
    async def validate_checkout_items(items: list[CheckoutItemValidation]) -> CheckoutValidationResponse:
        """
        Multi-item cart review: live stock and price check for every item (read-only).
        """
        validation_results: list[ItemValidationResult] = []
        updated_subtotal = updated_platform_fee = updated_total = 0.0

        async with inventory_client() as client:
            for item in items:
                product_url = f"/inventory/product/{item.product_id}"
                try:
                    res = await client.get(product_url)
                except httpx.RequestError as exc:
                    logger.error(f"Failed to reach inventory service for item {item.product_id}: {exc}")
                    raise HTTPException(
                        status_code=502,
                        detail=f"Unable to connect to inventory service at {INVENTORY_SERVICE_URL}",
                    )

                if res.status_code == 404:
                    validation_results.append(
                        ItemValidationResult(
                            product_id=item.product_id,
                            name="Unknown Product",
                            requested_quantity=item.order_quantity,
                            available_stock=0,
                            has_sufficient_stock=False,
                            client_price=item.client_price,
                            current_price=item.client_price,
                            price_difference=0.0,
                            price_change_type="none",
                            status="not_found",
                        )
                    )
                    continue

                if res.status_code != 200:
                    raise HTTPException(
                        status_code=502,
                        detail=f"Inventory service returned status code {res.status_code} during validation",
                    )

                prod = res.json()
                current_stock = int(prod.get("quantity", 0))
                current_price = round(float(prod.get("price", item.client_price)), 2)
                prod_name = str(prod.get("name", "Product"))
                has_sufficient_stock = current_stock >= item.order_quantity

                price_diff = round(current_price - round(float(item.client_price), 2), 2)
                if price_diff > 0.001:
                    price_change_type = "hike"
                elif price_diff < -0.001:
                    price_change_type = "drop"
                else:
                    price_change_type = "none"

                if not has_sufficient_stock:
                    status = "insufficient_stock"
                elif price_change_type != "none":
                    status = "price_changed"
                else:
                    status = "ok"

                validation_results.append(
                    ItemValidationResult(
                        product_id=item.product_id,
                        name=prod_name,
                        requested_quantity=item.order_quantity,
                        available_stock=current_stock,
                        has_sufficient_stock=has_sufficient_stock,
                        client_price=item.client_price,
                        current_price=current_price,
                        price_difference=price_diff,
                        price_change_type=price_change_type,
                        status=status,
                    )
                )
                _, fee_per_unit, line_total = price_breakdown(current_price, item.order_quantity)
                updated_subtotal += current_price * item.order_quantity
                updated_platform_fee += fee_per_unit * item.order_quantity
                updated_total += line_total

        updated_subtotal = round(updated_subtotal, 2)
        updated_platform_fee = round(updated_platform_fee, 2)
        updated_total = round(updated_total, 2)

        has_stock_issues = any(not r.has_sufficient_stock for r in validation_results)
        has_price_changes = any(r.price_change_type != "none" for r in validation_results)
        is_valid = not has_stock_issues and not has_price_changes

        return CheckoutValidationResponse(
            is_valid=is_valid,
            has_stock_issues=has_stock_issues,
            has_price_changes=has_price_changes,
            items=validation_results,
            updated_subtotal=updated_subtotal,
            updated_platform_fee=updated_platform_fee,
            updated_total=updated_total,
        )
