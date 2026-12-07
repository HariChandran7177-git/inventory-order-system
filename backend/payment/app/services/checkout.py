import base64
from decimal import ROUND_HALF_UP, Decimal
import hashlib
import hmac
import json
import os
import time
from typing import Optional
import uuid

from dotenv import load_dotenv
from fastapi import HTTPException
import httpx
from loguru import logger

from payment.app.models.models import CheckoutValidateResponse
from payment.app.services.inventory_client import INVENTORY_SERVICE_URL, inventory_client

load_dotenv()

# No fallback: a default secret in source code lets anyone forge checkout tokens (and fix their own price).
DEFAULT_SECRET_KEY = os.getenv("VALIDATION_SECRET_KEY", "")
if len(DEFAULT_SECRET_KEY) < 32:
    raise RuntimeError("VALIDATION_SECRET_KEY must be set to at least 32 characters (see .env.example)")


PLATFORM_FEE_RATE = Decimal("0.015")
CENT = Decimal("0.01")


def price_breakdown(unit_price: float, quantity: int) -> tuple[float, float, float]:
    """
    The one fee formula (quote, cart review and charge all use it):
    fee_per_unit = 1.5% of unit price, rounded half-up to the cent; total = (price + fee_per_unit) * quantity.
    Decimal, because float rounding sent 1.00 x 10 to 10.15 in one place and 10.10 in another.
    Returns (unit_price, fee_per_unit, total).
    """
    price = Decimal(str(unit_price)).quantize(CENT, ROUND_HALF_UP)
    fee = (price * PLATFORM_FEE_RATE).quantize(CENT, ROUND_HALF_UP)
    return float(price), float(fee), float((price + fee) * quantity)


def generate_validation_token(
    product_id: str,
    quantity: int,
    price: float,
    secret: str = DEFAULT_SECRET_KEY,
    ttl: int = 300,
    tampered_sig: bool = False,
) -> str:
    """
    Generates an HMAC-SHA256 cryptographically signed validation token.
    Token structure: <base64_payload>.<signature>
    Payload includes product_id, quantity, validated_price, exp (expiration epoch), and unique nonce.
    """
    payload = {
        "product_id": str(product_id),
        "quantity": int(quantity),
        "validated_price": float(price),
        "exp": int(time.time()) + ttl,
        "nonce": uuid.uuid4().hex,
    }
    payload_json = json.dumps(payload, sort_keys=True)
    b64_payload = base64.urlsafe_b64encode(payload_json.encode("utf-8")).decode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), b64_payload.encode("utf-8"), hashlib.sha256).hexdigest()
    if tampered_sig:
        sig = "tampered_" + sig[:-9]
    return f"{b64_payload}.{sig}"


def verify_validation_token(
    token: str,
    secret: str = DEFAULT_SECRET_KEY,
) -> dict:
    """
    Verifies the HMAC-SHA256 signature, integrity, and expiration of a validation token.
    Uses constant-time comparison (hmac.compare_digest) to prevent timing attacks.
    Raises ValueError on invalid signature or expiration.
    """
    parts = token.split(".")
    if len(parts) != 2:
        raise ValueError("Invalid token format: expected payload.signature")

    b64_payload, signature = parts
    expected_sig = hmac.new(secret.encode("utf-8"), b64_payload.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected_sig):
        raise ValueError("Token signature verification failed")

    try:
        payload_bytes = base64.urlsafe_b64decode(b64_payload.encode("utf-8"))
        payload = json.loads(payload_bytes.decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"Invalid token payload encoding: {exc}")

    if payload.get("exp", 0) < time.time():
        raise ValueError("Token has expired")

    return payload


async def validate_checkout_item(
    product_id: str,
    quantity: int,
    displayed_price: float,
) -> CheckoutValidateResponse:
    """
    Stage 1 validation:
    Queries Inventory Service GET /inventory/product/{product_id}.
    - If product not found or stock insufficient -> status 'out_of_stock'
    - If price changed -> status 'price_changed'
    - If valid -> computes platform fee (1.5% half-up) and issues signed validation token.
    """
    product_url = f"/inventory/product/{product_id}"

    try:
        async with inventory_client() as client:
            res = await client.get(product_url)
    except httpx.RequestError as exc:
        logger.error(f"Failed to connect to inventory service at {INVENTORY_SERVICE_URL}: {exc}")
        raise HTTPException(
            status_code=502,
            detail=f"Unable to connect to inventory service at {INVENTORY_SERVICE_URL}",
        )

    if res.status_code == 404:
        return CheckoutValidateResponse(
            status="out_of_stock",
            available_quantity=0,
            has_stock_issues=True,
            is_valid=False,
        )

    if res.status_code != 200:
        raise HTTPException(
            status_code=502,
            detail=f"Inventory service returned status code {res.status_code}",
        )

    prod = res.json()
    current_price = round(float(prod.get("price", displayed_price)), 2)
    current_stock = int(prod.get("quantity", 0))

    # Check stock
    if current_stock < quantity:
        return CheckoutValidateResponse(
            status="out_of_stock",
            available_quantity=current_stock,
            current_price=current_price,
            has_stock_issues=True,
            is_valid=False,
        )

    # Check price disparity
    displayed_float = round(float(displayed_price), 2)
    if abs(current_price - displayed_float) > 0.001:
        return CheckoutValidateResponse(
            status="price_changed",
            current_price=current_price,
            available_quantity=current_stock,
            has_price_changes=True,
            is_valid=False,
        )

    _, fee_per_unit, total = price_breakdown(current_price, quantity)
    fee = round(fee_per_unit * quantity, 2)

    # Issue cryptographic token
    token = generate_validation_token(
        product_id=product_id,
        quantity=quantity,
        price=current_price,
    )

    return CheckoutValidateResponse(
        status="valid",
        token=token,
        current_price=current_price,
        available_quantity=current_stock,
        updated_platform_fee=fee,
        updated_total=total,
        product_id=str(product_id),
        quantity=quantity,
        fee=fee,
        total=total,
        is_valid=True,
        has_stock_issues=False,
        has_price_changes=False,
    )
