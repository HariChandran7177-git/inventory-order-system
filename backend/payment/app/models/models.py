import datetime
from typing import Any, Literal, Optional
import uuid

import pydantic
from pydantic import BaseModel
from sqlalchemy import Column, String
from sqlmodel import Field, SQLModel


class Order(SQLModel, table=True):  # type: ignore
    """
    Represents an order in the system.
    """
    __tablename__ = "orders"

    order_id: Optional[Any] = Field(
        default_factory=lambda: str(uuid.uuid4()),
        sa_column=Column(String, primary_key=True, index=True),
        description="Unique order ID",
    )
    product_id: str = Field(
        index=True, description="Unique identifier for the product"
    )
    price: float = Field(..., description="Price of the product")
    fee_per_unit: float = Field(
        ..., description="Platform fee for the product (1.5%)"
    )
    total: float = Field(..., description="Total amount for the product")
    order_quantity: int = Field(..., description="Quantity of the product")
    status: str = Field(
        default="PENDING",
        index=True,
        description="Status of the order (e.g., PENDING, RESERVED, CONFIRMED, FAILED, EXPIRED)",
    )
    created_at: str = Field(
        default_factory=lambda: datetime.datetime.now().isoformat(),
        description="Timestamp when the order was created",
    )

    class Config:
        json_schema_extra = {
            "example": {
                "product_id": "12345",
                "price": 100.00,
                "fee_per_unit": 1.50,
                "total": 203.00,
                "order_quantity": 2,
                "status": "pending",
            }
        }


class Payment(SQLModel, table=True):  # type: ignore
    """
    Represents a payment transaction associated with an order.
    """
    __tablename__ = "payments"

    payment_id: Optional[str] = Field(
        default_factory=lambda: str(uuid.uuid4()), primary_key=True, index=True
    )
    order_id: str = Field(index=True, description="Associated order ID")
    amount: float = Field(..., description="Monetary amount charged")
    payment_method: str = Field(default="credit_card", description="Payment method used")
    status: str = Field(..., description="Status of the payment (CONFIRMED or FAILED)")
    provider_tx_id: Optional[str] = Field(default=None, description="Gateway transaction reference")
    created_at: str = Field(
        default_factory=lambda: datetime.datetime.now().isoformat(),
        description="Timestamp when the payment occurred",
    )


class ReconciliationReport(SQLModel, table=True):  # type: ignore
    """
    Represents a reconciliation discrepancy report in PostgreSQL.
    """
    __tablename__ = "reconciliation_reports"

    id: Optional[int] = Field(default=None, primary_key=True, index=True)
    product_id: str = Field(index=True, description="Product with discrepancy")
    type: str = Field(..., description="Type of discrepancy (STOCK_MISMATCH, ORPHANED_RESERVATION, etc.)")
    expected: str = Field(..., description="Expected value")
    actual: str = Field(..., description="Actual observed value")
    detected_at: str = Field(
        default_factory=lambda: datetime.datetime.now().isoformat(),
        description="Timestamp when discrepancy was detected",
    )
    status: str = Field(default="DETECTED", description="Resolution status (DETECTED, LOGGED, ALERTED, RESOLVED)")


class UpdateOrder(SQLModel):
    """
    The only field an order update may change is its status (validated by the state machine).
    Price, total, product and quantity are fixed at checkout, so they are rejected, not ignored.
    """
    model_config = {"extra": "forbid"}

    status: Optional[str] = Field(None, description="New status, e.g. FAILED or EXPIRED")


class CheckoutValidateRequest(BaseModel):
    """
    Stage 1 validation request for a single product item.
    """
    product_id: str = pydantic.Field(..., description="Unique identifier for the product")
    quantity: int = pydantic.Field(..., gt=0, description="Quantity requested")
    displayed_price: float = pydantic.Field(..., ge=0.0, description="Price currently displayed on client")


class CheckoutValidateResponse(BaseModel):
    """
    Stage 1 validation response with status, cryptographic token, and fee calculations.
    """
    status: str  # "valid" | "price_changed" | "out_of_stock"
    token: Optional[str] = None
    current_price: Optional[float] = None
    available_quantity: Optional[int] = None
    updated_platform_fee: Optional[float] = None
    updated_total: Optional[float] = None
    # Compatibility attributes
    product_id: Optional[str] = None
    quantity: Optional[int] = None
    fee: Optional[float] = None
    total: Optional[float] = None
    is_valid: Optional[bool] = None
    has_stock_issues: Optional[bool] = None
    has_price_changes: Optional[bool] = None


class MockGatewayConfig(BaseModel):
    """
    Configuration for mock payment gateway latency and simulation.
    """
    simulate: Literal["success", "failure"] = "success"
    delay_ms: int = pydantic.Field(0, ge=0, le=10_000)


class CreateOrderRequest(BaseModel):
    """
    Stage 2 order creation. The signed token from POST /checkout/validate is required:
    it fixes product, quantity and price, so the client cannot choose its own price.
    """
    validation_token: str = pydantic.Field(..., min_length=1, pattern=r"\S", description="Token from /checkout/validate")
    product_id: Optional[str] = pydantic.Field(default=None, description="Optional; must match the token if given")
    payment_method: Optional[str] = "credit_card"
    mock_gateway: Optional[MockGatewayConfig] = None


# Multi-item cart review schemas (POST /orders/validate)
class CheckoutItemValidation(BaseModel):
    product_id: str = pydantic.Field(..., description="Product ID to validate")
    order_quantity: int = pydantic.Field(..., gt=0, description="Quantity requested")
    client_price: float = pydantic.Field(..., ge=0.0, description="Current price on customer's client")


class CheckoutValidationRequest(BaseModel):
    items: list[CheckoutItemValidation] = pydantic.Field(..., description="List of cart items to validate")


class ItemValidationResult(BaseModel):
    product_id: str
    name: str = ""
    requested_quantity: int
    available_stock: int
    has_sufficient_stock: bool
    client_price: float
    current_price: float
    price_difference: float
    price_change_type: str  # "hike" | "drop" | "none"
    status: str  # "ok" | "price_changed" | "insufficient_stock" | "not_found"


class CheckoutValidationResponse(BaseModel):
    is_valid: bool
    has_stock_issues: bool
    has_price_changes: bool
    items: list[ItemValidationResult]
    updated_subtotal: float
    updated_platform_fee: float
    updated_total: float
