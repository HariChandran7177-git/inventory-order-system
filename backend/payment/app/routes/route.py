from typing import List

from fastapi import APIRouter, HTTPException

from payment.app.db.postgresql import SessionDep
from payment.app.models.models import (
    CheckoutValidateRequest,
    CheckoutValidateResponse,
    CheckoutValidationRequest,
    CheckoutValidationResponse,
    CreateOrderRequest,
    Order,
    UpdateOrder,
)
from payment.app.services.checkout import validate_checkout_item
from payment.app.services.order import OrderService, OrderWorkflowService
from payment.app.services.reconciliation import run_reconciliation as run_reconciliation_audit

router = APIRouter()


# ---------------------------------------------------------------------------
# Stage 1: Checkout Validation
# ---------------------------------------------------------------------------
@router.post("/checkout/validate", response_model=CheckoutValidateResponse, tags=["Checkout"])
async def validate_checkout_stage1(payload: CheckoutValidateRequest):
    """
    Stage 1 validation gate:
    Validates requested product quantity and displayed price against live inventory.
    Returns:
    - 'valid' with HMAC-SHA256 token and fee/total calculations
    - 'price_changed' if catalog price differs
    - 'out_of_stock' if requested quantity exceeds current stock
    """
    return await validate_checkout_item(
        product_id=payload.product_id,
        quantity=payload.quantity,
        displayed_price=payload.displayed_price,
    )


@router.post("/orders/validate", response_model=CheckoutValidationResponse, tags=["Orders"])
async def validate_cart(payload: CheckoutValidationRequest):
    """
    Cart review (checkout step 1 in the UI): read-only, no token issued.
    Checks every cart item against live stock and price and reports hikes, drops and shortages.
    """
    return await OrderService.validate_checkout_items(payload.items)


# ---------------------------------------------------------------------------
# Stage 2: Order Creation & Lifecycle
# ---------------------------------------------------------------------------
@router.post("/orders", response_model=Order, tags=["Orders"])
@router.post("/orders/", response_model=Order, tags=["Orders"])
async def create_order(order_req: CreateOrderRequest, session: SessionDep):
    """
    Stage 2 order submission (requires the token from POST /checkout/validate):
    verifies token -> PENDING -> reserves stock in Inventory (RESERVED) -> charges via
    MockPaymentGateway -> confirms reservation -> CONFIRMED, or FAILED with stock released.
    """
    return await OrderWorkflowService.create_stage2_order(order_req, session)


@router.get("/orders/{order_id}", response_model=Order, tags=["Orders"])
async def get_order(order_id: str, session: SessionDep):
    """
    Retrieves an order by UUID or integer ID.
    Returns HTTP 404 if order is not found.
    """
    order = await OrderService.get_order(order_id, session)
    if not order:
        raise HTTPException(status_code=404, detail=f"Order with id {order_id} not found")
    return order


@router.get("/orders", response_model=List[Order], tags=["Orders"])
@router.get("/orders/", response_model=List[Order], tags=["Orders"])
async def get_all_orders(session: SessionDep):
    """
    Retrieves all orders.
    """
    return await OrderService.get_all_orders(session)


@router.put("/orders/{order_id}", response_model=Order, tags=["Orders"])
async def update_order(order_id: str, updated_data: UpdateOrder, session: SessionDep):
    """
    Updates an existing order, enforcing strict state machine transitions.
    Rejects illegal transitions with HTTP 409 Conflict.
    """
    order = await OrderService.update_order(order_id, updated_data, session)
    if not order:
        raise HTTPException(status_code=404, detail=f"Order with id {order_id} not found")
    return order


@router.delete("/orders/{order_id}", response_model=dict, tags=["Orders"])
async def delete_order(order_id: str, session: SessionDep):
    """
    Deletes an order.
    """
    deleted = await OrderService.delete_order(order_id, session)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Order with id {order_id} not found")
    return deleted


# ---------------------------------------------------------------------------
# Post-Peak Reconciliation Trigger
# ---------------------------------------------------------------------------
@router.post("/reconciliation/run", tags=["Reconciliation"])
async def run_reconciliation(session: SessionDep):
    """
    Post-peak reconciliation:
    1. Reads Inventory's stock audit (GET /reservations/audit) and flags STOCK_MISMATCH products.
    2. Flags ORPHANED_RESERVATION: active reservations whose order is FAILED or EXPIRED.
    3. Persists discrepancies to PostgreSQL 'reconciliation_reports'.
    4. Emits stock mismatches to the Redis stream 'reconciliation_alerts'.
    """
    return await run_reconciliation_audit(session)
