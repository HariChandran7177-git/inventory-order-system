from typing import Any, Optional
from uuid import UUID

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response

from inventory.app.models.models import (
    Product,
    ReservationConfirmResponse,
    ReservationCreateRequest,
    ReservationReleaseRequest,
    ReservationReleaseResponse,
    ReservationResponse,
    UpdateProduct,
)
from inventory.app.services.reservation import reservation_manager
from inventory.app.services.service import Service

# Initialize the router with a prefix and tags
router = APIRouter(prefix="/inventory", tags=["inventory"])
reservations_router = APIRouter(prefix="/reservations", tags=["reservations"])

# Initiate the Service
inventory_service = Service()


# Define the routes


@router.get("/products", response_model=list[dict[str, Any]])
async def get_all_products(category: Optional[str] = None) -> list[dict[str, Any]]:
    """
    Get all products, optionally filtered by category.
    """
    if category:
        products = await inventory_service.get_products_by_category(category)
    else:
        products = await inventory_service.get_all_products()
    if isinstance(products, list):
        return list(products)
    raise HTTPException(status_code=500, detail="Expected a list of products, but received invalid format.")


@router.get("/product/{pk}", response_model=dict[str, Any])
async def get_product(pk: str) -> dict[str, Any]:
    """
    Get a product by its primary key (pk).
    """
    product = await inventory_service.get_product_by_pk(pk)
    if isinstance(product, dict):
        return product
    raise HTTPException(status_code=500, detail="Expected product details, but received invalid format.")


@router.post("/product", response_model=Product)
async def add_product(product: Product) -> Product:
    """
    Add a product to the database
    """
    return await inventory_service.add_product(product)


@router.put("/product/{pk}", response_model=Product)
async def update_product(pk: str, update_product: UpdateProduct) -> Product:
    """
    Update a product by its primary key (pk).
    """
    return await inventory_service.update_product_by_pk(pk, update_product)


@router.delete("/product/{pk}", response_model=dict[str, Any])
async def delete_product(pk: str) -> dict[str, Any]:
    """
    Delete a product by its primary key (pk).
    """
    return await inventory_service.delete_product_by_pk(pk)


# ============================================================================
# Reservation Endpoints (POST /reservations, confirm, release)
# ============================================================================


@reservations_router.post("", response_model=ReservationResponse)
async def create_reservation(payload: ReservationCreateRequest):
    """
    Atomically reserve product stock with TTL, preventing overselling.
    Idempotent across repeated calls with identical order_id.
    """
    result = await reservation_manager.reserve_stock(
        order_id=str(payload.order_id),
        product_id=payload.product_id,
        quantity=payload.quantity,
        ttl_seconds=payload.ttl_seconds,
    )
    if isinstance(result, Response):
        return result
    return result


@reservations_router.get("/audit")
async def audit_reservations() -> dict[str, Any]:
    """
    Stock invariant per product (expected vs actual) plus every active reservation.
    Used by the Payment Service's reconciliation so it never reads Inventory's Redis directly.
    """
    return reservation_manager.audit()


@reservations_router.post("/expire")
async def expire_reservations() -> dict[str, Any]:
    """
    Releases reservations past their checkout deadline (abandoned carts / crashed checkouts).
    Each release emits a 'reservation_released' event. Called on a schedule by the reconciliation worker.
    """
    released = await reservation_manager.expire_stale()
    return {"released": released, "count": len(released)}


@reservations_router.post("/{order_id}/confirm", response_model=ReservationConfirmResponse)
async def confirm_reservation(order_id: str):
    """
    Finalize active reservation upon successful checkout/payment confirmation.
    """
    try:
        UUID(order_id)
    except Exception:
        raise HTTPException(
            status_code=422, detail="Invalid order_id format: must be valid UUID"
        )

    await reservation_manager.confirm_reservation(order_id=order_id)
    return {"status": "confirmed", "order_id": order_id}


@reservations_router.post("/{order_id}/release", response_model=ReservationReleaseResponse)
async def release_reservation(
    order_id: str, payload: Optional[ReservationReleaseRequest] = None
):
    """
    Release reserved stock back to inventory on checkout abandonment, cancellation, or payment failure.
    """
    try:
        UUID(order_id)
    except Exception:
        raise HTTPException(
            status_code=422, detail="Invalid order_id format: must be valid UUID"
        )

    reason = payload.reason if payload else None
    result = await reservation_manager.release_reservation(order_id=order_id, reason=reason)
    return {
        "status": "released",
        "order_id": order_id,
        "restored_stock": int(result.get("restored_stock", 0)),
    }


# Also mount under /inventory/reservations as alias
router.include_router(reservations_router)
