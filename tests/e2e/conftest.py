import asyncio
import base64
import hashlib
import hmac
import json
import os
import sys
import time
import uuid
import warnings
from typing import AsyncGenerator, Dict, Optional

import fakeredis
import httpx
import pytest
import pytest_asyncio
import redis

# Ensure backend microservices are resolvable
backend_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "backend"))
if backend_path not in sys.path:
    sys.path.insert(0, backend_path)

from inventory.app.main import app as inventory_app
from inventory.app.models.models import Product
from payment.app.main import app as payment_app

# Dual-Mode Execution Switch
LIVE_TEST = os.getenv("LIVE_TEST", "false").lower() in ("true", "1", "yes")

DEFAULT_SECRET_KEY = os.getenv("VALIDATION_SECRET_KEY", "test-e2e-hmac-secret-key-32chars")
INVENTORY_LIVE_URL = os.getenv("INVENTORY_SERVICE_URL", "http://localhost:8000")
PAYMENT_LIVE_URL = os.getenv("PAYMENT_SERVICE_URL", "http://localhost:8001")
REDIS_LIVE_URL = os.getenv("REDIS_URL", "redis://localhost:6379")


# ---------------------------------------------------------------------------
# Cryptographic Token Helpers (HMAC-SHA256) per PROJECT.md & TEST_INFRA.md
# ---------------------------------------------------------------------------
def generate_validation_token(
    product_id: str,
    quantity: int,
    price: float,
    secret: str = DEFAULT_SECRET_KEY,
    ttl: int = 300,
    tampered_sig: bool = False,
) -> str:
    """
    Generates a cryptographically signed HMAC-SHA256 validation token.
    Token format: <base64_payload>.<signature>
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
    Verifies the integrity, signature, and expiration of a validation token.
    Raises ValueError on invalid token or expiration.
    """
    parts = token.split(".")
    if len(parts) != 2:
        raise ValueError("Invalid token format: expected payload.signature")
    b64_payload, signature = parts
    expected_sig = hmac.new(secret.encode("utf-8"), b64_payload.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected_sig):
        raise ValueError("Token signature verification failed")
    payload_bytes = base64.urlsafe_b64decode(b64_payload.encode("utf-8"))
    payload = json.loads(payload_bytes.decode("utf-8"))
    if payload.get("exp", 0) < time.time():
        raise ValueError("Token has expired")
    return payload


# ---------------------------------------------------------------------------
# Redis Client Fixture (Dual-Mode: fakeredis with Lua support vs Live Redis)
# ---------------------------------------------------------------------------
@pytest.fixture(scope="function")
def e2e_redis(setup_isolated_test_env):
    """
    Provides a Redis client:
    - In LIVE_TEST mode: connects to the live Redis container.
    - In default in-process mode: reuses the shared fake Redis instance
      configured by setup_isolated_test_env, ensuring tests, inventory_app,
      and payment_app operate on the same data store.
    """
    if LIVE_TEST:
        client = redis.Redis.from_url(REDIS_LIVE_URL, decode_responses=True)
        yield client
        try:
            # Clean up streams and flush keys to prevent BUSYGROUP or residue on repeat runs
            client.flushdb()
        except Exception:
            pass
        client.close()
    else:
        fake_client = setup_isolated_test_env["fake_sync_redis"]
        yield fake_client
        fake_client.flushall()


# ---------------------------------------------------------------------------
# Inventory Service Async Client (Dual-Mode)
# ---------------------------------------------------------------------------
@pytest_asyncio.fixture(loop_scope="function")
async def e2e_inventory_client() -> AsyncGenerator[httpx.AsyncClient, None]:
    """
    Async HTTP client for the Inventory Service:
    - LIVE_TEST=true: sends HTTP requests to INVENTORY_LIVE_URL.
    - Default: uses httpx.ASGITransport directly against inventory_app.
    """
    if LIVE_TEST:
        async with httpx.AsyncClient(base_url=INVENTORY_LIVE_URL, timeout=10.0, follow_redirects=True) as client:
            yield client
    else:
        transport = httpx.ASGITransport(app=inventory_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test-inventory", timeout=10.0, follow_redirects=True) as client:
            yield client


# ---------------------------------------------------------------------------
# Payment Service Async Client (Dual-Mode)
# ---------------------------------------------------------------------------
@pytest_asyncio.fixture(loop_scope="function")
async def e2e_payment_client(e2e_integrated_client) -> AsyncGenerator[httpx.AsyncClient, None]:
    """
    Async HTTP client for the Payment Service. Same as e2e_integrated_client: payment's
    checkout/order paths call inventory, so in-process mode must route those calls too.
    """
    yield e2e_integrated_client


# ---------------------------------------------------------------------------
# Inter-Service Integrated Async Client
# ---------------------------------------------------------------------------
@pytest_asyncio.fixture(loop_scope="function")
async def e2e_integrated_client(mock_session) -> AsyncGenerator[httpx.AsyncClient, None]:
    """
    Async client for Payment Service with inter-service transport patched
    to route calls to Inventory Service in-process without external network ports.
    """
    if LIVE_TEST:
        async with httpx.AsyncClient(base_url=PAYMENT_LIVE_URL, timeout=10.0, follow_redirects=True) as client:
            yield client
    else:
        from unittest.mock import patch
        from payment.app.db.postgresql import get_db

        async def override_get_db() -> AsyncGenerator:
            yield mock_session

        payment_app.dependency_overrides[get_db] = override_get_db
        inv_transport = httpx.ASGITransport(app=inventory_app)

        original_async_client = httpx.AsyncClient

        def mocked_client_builder(*args, **kwargs):
            if "base_url" in kwargs and ("8000" in str(kwargs["base_url"]) or "inventory" in str(kwargs["base_url"])):
                kwargs["transport"] = inv_transport
            kwargs.setdefault("follow_redirects", True)
            return original_async_client(*args, **kwargs)

        with patch("httpx.AsyncClient", side_effect=mocked_client_builder):
            pay_transport = httpx.ASGITransport(app=payment_app)
            async with httpx.AsyncClient(transport=pay_transport, base_url="http://test-payment", timeout=10.0, follow_redirects=True) as client:
                yield client

        payment_app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# Test Data Fixtures & Helper Utilities
# ---------------------------------------------------------------------------
@pytest.fixture
def token_helpers():
    return {
        "generate": generate_validation_token,
        "verify": verify_validation_token,
        "secret": DEFAULT_SECRET_KEY,
    }


@pytest_asyncio.fixture(loop_scope="function")
async def test_product_factory(e2e_inventory_client):
    """Factory fixture to create and auto-cleanup catalog products."""
    created_pks = []

    async def _create(name: str = "Test Gadget", price: float = 99.99, quantity: int = 10, category: str = "Electronics"):
        res = await e2e_inventory_client.post(
            "/inventory/product",
            json={"name": name, "price": price, "quantity": quantity, "category": category},
        )
        if res.status_code in (200, 201):
            data = res.json()
            pk = data.get("pk") or data.get("id")
            if pk:
                created_pks.append(pk)
            return data
        return res.json()

    yield _create

    # Cleanup after test
    for pk in created_pks:
        try:
            await e2e_inventory_client.delete(f"/inventory/product/{pk}")
        except Exception:
            pass
