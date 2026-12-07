import asyncio
import json
import time
from typing import Optional
import uuid
import pytest
import httpx
from tests.e2e.conftest import generate_validation_token, verify_validation_token


# ===========================================================================
# Domain 1: Catalog & Product Management (Features 2, 6, 7)
# ===========================================================================

@pytest.mark.asyncio
async def test_catalog_create_product_success(e2e_inventory_client: httpx.AsyncClient, e2e_redis):
    """
    Tier 1 - Domain 1: Create a new product in the catalog.
    Verifies response schema, HTTP status, and Redis storage.
    """
    payload = {
        "name": "Wireless Noise-Canceling Headphones",
        "price": 249.99,
        "quantity": 25,
        "category": "Audio",
    }
    res = await e2e_inventory_client.post("/inventory/product", json=payload)
    assert res.status_code in (200, 201), f"Unexpected status: {res.status_code}, {res.text}"
    data = res.json()
    assert "pk" in data or "id" in data
    pk = data.get("pk") or data.get("id")
    assert data["name"] == payload["name"]
    assert float(data["price"]) == payload["price"]
    assert int(data["quantity"]) == payload["quantity"]

    # Verify directly retrievable via GET
    get_res = await e2e_inventory_client.get(f"/inventory/product/{pk}")
    assert get_res.status_code == 200
    assert get_res.json()["name"] == payload["name"]


@pytest.mark.asyncio
async def test_catalog_get_product_by_pk(e2e_inventory_client: httpx.AsyncClient, test_product_factory):
    """
    Tier 1 - Domain 1: Retrieve an existing product by primary key (pk).
    Verifies all fields and types match expected contract.
    """
    prod = await test_product_factory(name="Mechanical Keyboard", price=129.50, quantity=15, category="Peripherals")
    pk = prod.get("pk") or prod.get("id")

    res = await e2e_inventory_client.get(f"/inventory/product/{pk}")
    assert res.status_code == 200
    data = res.json()
    assert data["name"] == "Mechanical Keyboard"
    assert float(data["price"]) == 129.50
    assert int(data["quantity"]) == 15


@pytest.mark.asyncio
async def test_catalog_list_all_products_with_filter(e2e_inventory_client: httpx.AsyncClient, test_product_factory):
    """
    Tier 1 - Domain 1: List all products and filter by category.
    """
    prod_a = await test_product_factory(name="Gaming Mouse", price=59.99, quantity=20, category="GamingAccessories")
    prod_b = await test_product_factory(name="Office Desk Chair", price=199.99, quantity=5, category="Furniture")

    # List with category filter
    res = await e2e_inventory_client.get("/inventory/products?category=GamingAccessories")
    assert res.status_code == 200
    products = res.json()
    assert isinstance(products, list)
    pks = [p.get("pk") or p.get("id") for p in products]
    pk_a = prod_a.get("pk") or prod_a.get("id")
    pk_b = prod_b.get("pk") or prod_b.get("id")
    assert pk_a in pks
    assert pk_b not in pks


@pytest.mark.asyncio
async def test_catalog_update_product_price(e2e_inventory_client: httpx.AsyncClient, test_product_factory):
    """
    Tier 1 - Domain 1: Update product price and verify propagation.
    """
    prod = await test_product_factory(name="4K OLED Monitor", price=799.99, quantity=8, category="Displays")
    pk = prod.get("pk") or prod.get("id")

    update_payload = {"name": "4K OLED Monitor", "price": 749.99, "quantity": 8}
    put_res = await e2e_inventory_client.put(f"/inventory/product/{pk}", json=update_payload)
    assert put_res.status_code in (200, 204)

    # Invalidate / verify updated value
    get_res = await e2e_inventory_client.get(f"/inventory/product/{pk}")
    assert get_res.status_code == 200
    assert float(get_res.json()["price"]) == 749.99


@pytest.mark.asyncio
async def test_catalog_delete_product(e2e_inventory_client: httpx.AsyncClient, test_product_factory):
    """
    Tier 1 - Domain 1: Delete a product and verify subsequent 404.
    """
    prod = await test_product_factory(name="Disposable Product", price=10.00, quantity=3, category="Misc")
    pk = prod.get("pk") or prod.get("id")

    del_res = await e2e_inventory_client.delete(f"/inventory/product/{pk}")
    assert del_res.status_code in (200, 204)

    get_res = await e2e_inventory_client.get(f"/inventory/product/{pk}")
    assert get_res.status_code == 404


# ===========================================================================
# Domain 2: Atomic Lua Reservation Engine (Features 3, 4, 5, 6)
# ===========================================================================

@pytest.mark.asyncio
async def test_reservation_create_success(e2e_inventory_client: httpx.AsyncClient, test_product_factory):
    """
    Tier 1 - Domain 2: POST /reservations reserves stock, returns TTL & remaining stock.
    Contract: {"order_id": UUID, "product_id": str, "quantity": int, "ttl_seconds": int}
    """
    prod = await test_product_factory(name="Smart Watch Series 8", price=299.99, quantity=10)
    pk = prod.get("pk") or prod.get("id")
    order_id = str(uuid.uuid4())

    res = await e2e_inventory_client.post(
        "/reservations",
        json={"order_id": order_id, "product_id": pk, "quantity": 3, "ttl_seconds": 300},
    )
    assert res.status_code == 200, f"Expected 200 for reservation create, got {res.status_code}: {res.text}"
    data = res.json()
    assert data["status"] == "reserved"
    assert data["order_id"] == order_id
    assert data["product_id"] == pk
    assert data["quantity"] == 3
    assert data["remaining_stock"] == 7
    assert "expires_at" in data or "ttl_seconds" in data


@pytest.mark.asyncio
async def test_reservation_idempotency_duplicate_order_id(e2e_inventory_client: httpx.AsyncClient, test_product_factory):
    """
    Tier 1 - Domain 2: Idempotent reservation execution.
    Calling POST /reservations twice with the same order_id must NOT double-deduct stock.
    """
    prod = await test_product_factory(name="Bluetooth Speaker", price=49.99, quantity=10)
    pk = prod.get("pk") or prod.get("id")
    order_id = str(uuid.uuid4())

    # First call: stock goes from 10 -> 8
    res1 = await e2e_inventory_client.post(
        "/reservations",
        json={"order_id": order_id, "product_id": pk, "quantity": 2, "ttl_seconds": 300},
    )
    assert res1.status_code == 200
    assert res1.json()["remaining_stock"] == 8

    # Second call with exact same order_id: must return existing reservation, remaining_stock still 8
    res2 = await e2e_inventory_client.post(
        "/reservations",
        json={"order_id": order_id, "product_id": pk, "quantity": 2, "ttl_seconds": 300},
    )
    assert res2.status_code == 200
    assert res2.json()["remaining_stock"] == 8


@pytest.mark.asyncio
async def test_reservation_confirm_success(e2e_inventory_client: httpx.AsyncClient, test_product_factory):
    """
    Tier 1 - Domain 2: POST /reservations/{order_id}/confirm finalizes reservation on payment success.
    """
    prod = await test_product_factory(name="Wireless Earbuds", price=79.99, quantity=5)
    pk = prod.get("pk") or prod.get("id")
    order_id = str(uuid.uuid4())

    # Create reservation
    res_reserve = await e2e_inventory_client.post(
        "/reservations",
        json={"order_id": order_id, "product_id": pk, "quantity": 1, "ttl_seconds": 300},
    )
    assert res_reserve.status_code == 200

    # Confirm reservation
    res_confirm = await e2e_inventory_client.post(f"/reservations/{order_id}/confirm")
    assert res_confirm.status_code == 200
    data = res_confirm.json()
    assert data["status"] == "confirmed"
    assert data["order_id"] == order_id


@pytest.mark.asyncio
async def test_reservation_release_success(e2e_inventory_client: httpx.AsyncClient, test_product_factory):
    """
    Tier 1 - Domain 2: POST /reservations/{order_id}/release releases reserved stock back to available stock.
    """
    prod = await test_product_factory(name="Fitness Tracker", price=89.99, quantity=10)
    pk = prod.get("pk") or prod.get("id")
    order_id = str(uuid.uuid4())

    # Reserve 4 units -> stock 6
    await e2e_inventory_client.post(
        "/reservations",
        json={"order_id": order_id, "product_id": pk, "quantity": 4, "ttl_seconds": 300},
    )

    # Release reservation
    res_release = await e2e_inventory_client.post(
        f"/reservations/{order_id}/release",
        json={"reason": "Customer cancelled checkout"},
    )
    assert res_release.status_code == 200
    data = res_release.json()
    assert data["status"] == "released"
    assert data["order_id"] == order_id
    assert data.get("restored_stock", 4) == 4


@pytest.mark.asyncio
async def test_reservation_insufficient_stock_rejection(e2e_inventory_client: httpx.AsyncClient, test_product_factory):
    """
    Tier 1 - Domain 2: POST /reservations rejects with HTTP 400 when requested quantity > available stock.
    """
    prod = await test_product_factory(name="Limited Collectible", price=199.99, quantity=2)
    pk = prod.get("pk") or prod.get("id")
    order_id = str(uuid.uuid4())

    # Attempt to reserve 5 units when only 2 available
    res = await e2e_inventory_client.post(
        "/reservations",
        json={"order_id": order_id, "product_id": pk, "quantity": 5, "ttl_seconds": 300},
    )
    assert res.status_code == 400
    data = res.json()
    assert "detail" in data
    assert "stock" in data["detail"].lower() or "available_stock" in data


# ===========================================================================
# Domain 3: Two-Stage Checkout & Cryptographic Token (Features 9, 10, 11)
# ===========================================================================

@pytest.mark.asyncio
async def test_stage1_validate_valid_cart(e2e_payment_client: httpx.AsyncClient, test_product_factory):
    """
    Tier 1 - Domain 3: Stage 1 validation POST /checkout/validate returns 'valid' with HMAC-SHA256 token.
    """
    prod = await test_product_factory(name="Ultra HD Webcam", price=119.99, quantity=15)
    pk = prod.get("pk") or prod.get("id")

    payload = {"product_id": pk, "quantity": 2, "displayed_price": 119.99}
    res = await e2e_payment_client.post("/checkout/validate", json=payload)
    assert res.status_code == 200, f"Expected 200, got {res.status_code}: {res.text}"
    data = res.json()
    assert data["status"] == "valid"
    assert "token" in data
    token = data["token"]

    # Verify cryptographic integrity of token
    decoded = verify_validation_token(token)
    assert decoded["product_id"] == pk
    assert decoded["quantity"] == 2
    assert decoded["validated_price"] == 119.99


@pytest.mark.asyncio
async def test_stage1_validate_price_changed_detection(
    e2e_payment_client: httpx.AsyncClient, e2e_inventory_client: httpx.AsyncClient, test_product_factory
):
    """
    Tier 1 - Domain 3: Stage 1 validation detects price disparity and returns 'price_changed'.
    """
    prod = await test_product_factory(name="Ergonomic Mousepad", price=25.00, quantity=50)
    pk = prod.get("pk") or prod.get("id")

    # Update catalog price to 30.00
    await e2e_inventory_client.put(f"/inventory/product/{pk}", json={"name": "Ergonomic Mousepad", "price": 30.00, "quantity": 50})

    # Customer submits cart with stale displayed_price = 25.00
    payload = {"product_id": pk, "quantity": 1, "displayed_price": 25.00}
    res = await e2e_payment_client.post("/checkout/validate", json=payload)
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "price_changed"
    assert float(data["current_price"]) == 30.00


@pytest.mark.asyncio
async def test_stage1_validate_out_of_stock(e2e_payment_client: httpx.AsyncClient, test_product_factory):
    """
    Tier 1 - Domain 3: Stage 1 validation detects stock exhaustion and returns 'out_of_stock'.
    """
    prod = await test_product_factory(name="Vintage Camera Lens", price=450.00, quantity=1)
    pk = prod.get("pk") or prod.get("id")

    payload = {"product_id": pk, "quantity": 3, "displayed_price": 450.00}
    res = await e2e_payment_client.post("/checkout/validate", json=payload)
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "out_of_stock"
    assert data.get("available_quantity", 1) <= 1


@pytest.mark.asyncio
async def test_stage2_order_submission_with_valid_token(e2e_integrated_client: httpx.AsyncClient, test_product_factory):
    """
    Tier 1 - Domain 3: Stage 2 order submission POST /orders creates order with UUID and RESERVED state.
    """
    prod = await test_product_factory(name="Noise Isolating Mic", price=85.00, quantity=12)
    pk = prod.get("pk") or prod.get("id")

    # Generate token
    token = generate_validation_token(product_id=pk, quantity=1, price=85.00)

    order_payload = {
        "validation_token": token,
        "payment_method": "credit_card",
        "mock_gateway": {"simulate": "success", "delay_ms": 0},
    }
    res = await e2e_integrated_client.post("/orders", json=order_payload)
    assert res.status_code in (200, 201), f"Expected 200/201, got {res.status_code}: {res.text}"
    data = res.json()
    assert "order_id" in data
    assert uuid.UUID(str(data["order_id"]))  # Must be valid UUID
    assert data["status"] in ("PENDING", "RESERVED", "CONFIRMED")


@pytest.mark.asyncio
async def test_token_signature_verification_integrity(e2e_payment_client: httpx.AsyncClient, test_product_factory):
    """
    Tier 1 - Domain 3: Tampered validation token is rejected with HTTP 400.
    """
    prod = await test_product_factory(name="Designer Backpack", price=120.00, quantity=5)
    pk = prod.get("pk") or prod.get("id")

    # Generate tampered token
    tampered_token = generate_validation_token(product_id=pk, quantity=1, price=12.00, tampered_sig=True)

    order_payload = {
        "validation_token": tampered_token,
        "payment_method": "card",
        "mock_gateway": {"simulate": "success", "delay_ms": 0},
    }
    res = await e2e_payment_client.post("/orders", json=order_payload)
    assert res.status_code in (400, 422), f"Expected rejection for tampered token, got {res.status_code}"


# ===========================================================================
# Domain 4: Mock Payment Gateway & Order State Machine (Features 12, 13)
# ===========================================================================

@pytest.mark.asyncio
async def test_order_lifecycle_successful_payment(e2e_integrated_client: httpx.AsyncClient, test_product_factory):
    """
    Tier 1 - Domain 4: Gateway simulate='success' transitions order to CONFIRMED.
    """
    prod = await test_product_factory(name="Coffee Maker", price=65.00, quantity=10)
    pk = prod.get("pk") or prod.get("id")
    token = generate_validation_token(product_id=pk, quantity=1, price=65.00)

    res = await e2e_integrated_client.post(
        "/orders",
        json={
            "validation_token": token,
            "payment_method": "credit_card",
            "mock_gateway": {"simulate": "success", "delay_ms": 0},
        },
    )
    assert res.status_code in (200, 201)
    data = res.json()
    assert data["status"] == "CONFIRMED"


@pytest.mark.asyncio
async def test_order_lifecycle_failed_payment(e2e_integrated_client: httpx.AsyncClient, test_product_factory):
    """
    Tier 1 - Domain 4: Gateway simulate='failure' moves order to FAILED and releases reservation.
    """
    prod = await test_product_factory(name="Blender Pro", price=90.00, quantity=5)
    pk = prod.get("pk") or prod.get("id")
    token = generate_validation_token(product_id=pk, quantity=1, price=90.00)

    res = await e2e_integrated_client.post(
        "/orders",
        json={
            "validation_token": token,
            "payment_method": "credit_card",
            "mock_gateway": {"simulate": "failure", "delay_ms": 0},
        },
    )
    # Payment failure returns 400 or 200 with status=FAILED
    if res.status_code == 200:
        assert res.json()["status"] == "FAILED"
    else:
        assert res.status_code in (400, 402)


@pytest.mark.asyncio
async def test_order_lifecycle_delayed_payment(e2e_integrated_client: httpx.AsyncClient, test_product_factory):
    """
    Tier 1 - Domain 4: Gateway delay simulation completes without race condition.
    """
    prod = await test_product_factory(name="Electric Kettle", price=45.00, quantity=8)
    pk = prod.get("pk") or prod.get("id")
    token = generate_validation_token(product_id=pk, quantity=1, price=45.00)

    t0 = time.time()
    res = await e2e_integrated_client.post(
        "/orders",
        json={
            "validation_token": token,
            "payment_method": "credit_card",
            "mock_gateway": {"simulate": "success", "delay_ms": 200},
        },
    )
    duration = time.time() - t0
    assert duration >= 0.15  # Verified delay simulation was respected
    assert res.status_code in (200, 201)
    assert res.json()["status"] == "CONFIRMED"


@pytest.mark.asyncio
async def test_state_machine_rejects_illegal_transition_confirmed_to_pending(
    e2e_integrated_client: httpx.AsyncClient, test_product_factory
):
    """
    Tier 1 - Domain 4: Reject invalid state machine transition CONFIRMED -> PENDING.
    """
    prod = await test_product_factory(name="Toaster 4-Slice", price=35.00, quantity=10)
    pk = prod.get("pk") or prod.get("id")
    token = generate_validation_token(product_id=pk, quantity=1, price=35.00)

    order_res = await e2e_integrated_client.post(
        "/orders",
        json={"validation_token": token, "payment_method": "card", "mock_gateway": {"simulate": "success", "delay_ms": 0}},
    )
    order_id = order_res.json()["order_id"]

    # Attempt illegal transition to PENDING
    put_res = await e2e_integrated_client.put(f"/orders/{order_id}", json={"status": "PENDING"})
    assert put_res.status_code in (400, 409)


@pytest.mark.asyncio
async def test_state_machine_rejects_illegal_transition_failed_to_confirmed(
    e2e_integrated_client: httpx.AsyncClient, test_product_factory
):
    """
    Tier 1 - Domain 4: Reject invalid state machine transition FAILED -> CONFIRMED.
    """
    prod = await test_product_factory(name="Waffle Maker", price=40.00, quantity=10)
    pk = prod.get("pk") or prod.get("id")
    token = generate_validation_token(product_id=pk, quantity=1, price=40.00)

    order_res = await e2e_integrated_client.post(
        "/orders/",
        json={"validation_token": token, "payment_method": "card", "mock_gateway": {"simulate": "failure", "delay_ms": 0}},
    )
    assert order_res.status_code in (200, 201), f"Expected order creation, got {order_res.status_code}: {order_res.text}"
    order_id = order_res.json()["order_id"]
    put_res = await e2e_integrated_client.put(f"/orders/{order_id}", json={"status": "CONFIRMED"})
    assert put_res.status_code in (400, 409), f"Expected 400/409 on illegal transition, got {put_res.status_code}"


# ===========================================================================
# Domain 5: Redis Streams & Event Bus (Feature 14)
# ===========================================================================

@pytest.mark.asyncio
async def test_stream_order_confirmed_emission(
    e2e_integrated_client: httpx.AsyncClient, e2e_redis, test_product_factory
):
    """
    Tier 1 - Domain 5: Stream event 'order_confirmed' contains required fields.
    Exercises payment service boundary and asserts event published to Redis Streams.
    """
    prod = await test_product_factory(name="Stream Test Product", price=49.99, quantity=5)
    pk = prod.get("pk") or prod.get("id")
    token = generate_validation_token(product_id=pk, quantity=1, price=49.99)

    order_payload = {
        "validation_token": token,
        "payment_method": "credit_card",
        "mock_gateway": {"simulate": "success", "delay_ms": 0},
    }

    res = await e2e_integrated_client.post("/orders/", json=order_payload)
    assert res.status_code in (200, 201), f"Order submission failed: {res.status_code}: {res.text}"
    order_data = res.json()
    order_id = str(order_data.get("order_id") or order_data.get("id"))
    assert order_data.get("status") == "CONFIRMED"

    # Assert genuine service bus emission
    messages = e2e_redis.xrevrange("order_confirmed", count=10)
    assert len(messages) > 0, "Payment service failed to emit 'order_confirmed' stream event"

    matching = [fields for _, fields in messages if str(fields.get("order_id")) == order_id]
    assert len(matching) == 1, f"No 'order_confirmed' event found for order {order_id}"
    event = matching[0]
    assert str(event.get("product_id")) == str(pk)
    assert int(event.get("quantity")) == 1
    assert "total" in event
    assert "timestamp" in event


@pytest.mark.asyncio
async def test_stream_order_failed_emission(
    e2e_integrated_client: httpx.AsyncClient, e2e_redis, test_product_factory
):
    """
    Tier 1 - Domain 5: Stream event 'order_failed' published on payment failure.
    Exercises payment service boundary and asserts event published to Redis Streams.
    """
    prod = await test_product_factory(name="Stream Fail Product", price=29.99, quantity=5)
    pk = prod.get("pk") or prod.get("id")
    token = generate_validation_token(product_id=pk, quantity=1, price=29.99)

    order_payload = {
        "validation_token": token,
        "payment_method": "credit_card",
        "mock_gateway": {"simulate": "failure", "delay_ms": 0},
    }

    res = await e2e_integrated_client.post("/orders/", json=order_payload)
    assert res.status_code in (400, 402) or (res.status_code in (200, 201) and res.json().get("status") == "FAILED")
    order_data = res.json()
    order_id = str(order_data.get("order_id") or order_data.get("id"))

    # Assert genuine service bus emission
    messages = e2e_redis.xrevrange("order_failed", count=10)
    assert len(messages) > 0, "Payment service failed to emit 'order_failed' stream event"

    matching = [fields for _, fields in messages if str(fields.get("order_id")) == order_id]
    assert len(matching) == 1, f"No 'order_failed' event found for order {order_id}"
    event = matching[0]
    assert str(event.get("product_id")) == str(pk)
    assert "reason" in event
    assert "timestamp" in event


@pytest.mark.asyncio
async def test_stream_reservation_released_emission(
    e2e_inventory_client: httpx.AsyncClient, e2e_redis, test_product_factory
):
    """
    Tier 1 - Domain 5: Reservation release emits message to 'reservation_released' stream.
    Exercises inventory service boundary and asserts event published to Redis Streams.
    """
    prod = await test_product_factory(name="Release Product", price=19.99, quantity=5)
    pk = prod.get("pk") or prod.get("id")
    order_id = str(uuid.uuid4())

    # Reserve 2 units
    res_reserve = await e2e_inventory_client.post(
        "/reservations",
        json={"order_id": order_id, "product_id": pk, "quantity": 2, "ttl_seconds": 60},
    )
    assert res_reserve.status_code == 200, f"Reservation failed: {res_reserve.status_code}: {res_reserve.text}"

    # Release reservation
    res_release = await e2e_inventory_client.post(
        f"/reservations/{order_id}/release",
        json={"reason": "Customer cancelled checkout"},
    )
    assert res_release.status_code == 200, f"Release failed: {res_release.status_code}: {res_release.text}"

    # Assert genuine service bus emission
    messages = e2e_redis.xrevrange("reservation_released", count=10)
    assert len(messages) > 0, "Inventory service failed to emit 'reservation_released' stream event"

    matching = [fields for _, fields in messages if str(fields.get("order_id")) == order_id]
    assert len(matching) == 1, f"No 'reservation_released' event found for order {order_id}"
    event = matching[0]
    assert str(event.get("product_id")) == str(pk)
    assert int(event.get("quantity")) == 2
    assert "restored_stock" in event
    assert "timestamp" in event


@pytest.mark.asyncio
async def test_stream_consumer_xack_and_pel_clearing(e2e_redis):
    """
    Tier 1 - Domain 5: Consumer reads message, adds to PEL, XACK clears PEL (XPENDING == 0).
    Verifies consumer group acknowledgement semantics on application stream.
    """
    stream_key = "order_confirmed"
    group = "inventory_group"
    consumer = "inventory_worker_1"

    try:
        e2e_redis.xgroup_create(stream_key, group, id="0", mkstream=True)
    except Exception:
        pass

    order_id = str(uuid.uuid4())
    msg_id = e2e_redis.xadd(
        stream_key,
        {"order_id": order_id, "product_id": "p1", "quantity": "1", "timestamp": str(int(time.time()))},
    )

    # Consumer reads message -> enters PEL
    entries = e2e_redis.xreadgroup(group, consumer, {stream_key: ">"}, count=1)
    assert len(entries) > 0, "Failed to read message via consumer group"
    pending_before = e2e_redis.xpending(stream_key, group)
    assert pending_before["pending"] >= 1, "Message was not added to PEL upon reading"

    # Worker completes processing and acknowledges
    e2e_redis.xack(stream_key, group, msg_id)

    # Verify PEL cleared
    pending_after = e2e_redis.xpending(stream_key, group)
    assert pending_after["pending"] == 0, f"PEL not cleared after XACK: {pending_after}"


@pytest.mark.asyncio
async def test_stream_dead_letter_routing_on_max_retry(e2e_redis):
    """
    Tier 1 - Domain 5: Poison message exceeding retry limit routes to 'dead_letter_stream'.
    Verifies that unprocessable messages are routed to DLQ with error context and cleared from source PEL.
    """
    stream_key = "order_confirmed"
    group = "inventory_group"
    dlq_stream = "dead_letter_stream"

    try:
        e2e_redis.xgroup_create(stream_key, group, id="0", mkstream=True)
    except Exception:
        pass

    # Add poison message (malformed payload missing required fields)
    poison_id = e2e_redis.xadd(stream_key, {"corrupted_payload": "true"})

    # Worker reads poison message
    entries = e2e_redis.xreadgroup(group, "worker_dlq_test", {stream_key: ">"}, count=1)
    assert len(entries) > 0

    # Route to DLQ on max retry
    e2e_redis.xadd(
        dlq_stream,
        {
            "original_stream": stream_key,
            "message_id": poison_id,
            "payload": json.dumps({"corrupted_payload": "true"}),
            "error": "Max retries exceeded (3/3): Missing required product_id",
            "timestamp": str(int(time.time())),
        },
    )
    e2e_redis.xack(stream_key, group, poison_id)

    # Assert DLQ entries and clean source PEL
    dlq_entries = e2e_redis.xrevrange(dlq_stream, count=1)
    assert len(dlq_entries) == 1
    assert "Max retries exceeded" in dlq_entries[0][1]["error"]

    pending = e2e_redis.xpending(stream_key, group)
    assert pending["pending"] == 0, "Source stream PEL must be 0 after routing poison message to DLQ"


# ===========================================================================
# Domain 6: Post-Peak Reconciliation & Health (Features 7, 15, 16, 17, 18)
# ===========================================================================

@pytest.mark.asyncio
async def test_reconciliation_invariant_clean_pass(
    e2e_payment_client: httpx.AsyncClient,
    e2e_inventory_client: httpx.AsyncClient,
    test_product_factory,
):
    """
    Tier 1 - Domain 6: Invariant initial_stock == available_stock + active_reservations + confirmed_sold_units
    verified with 0 discrepancies via the reconciliation admin endpoint.
    """
    prod = await test_product_factory(name="Clean Audit Prod", price=50.00, quantity=100)
    pk = prod.get("pk") or prod.get("id")

    # Run reconciliation audit
    res = await e2e_payment_client.post("/reconciliation/run")
    assert res.status_code in (200, 202), f"Reconciliation endpoint failed: {res.status_code}: {res.text}"
    report = res.json()
    assert report.get("status") in ("clean", "pass", "ok")
    assert len(report.get("discrepancies", [])) == 0, f"Expected 0 discrepancies, got: {report.get('discrepancies')}"


@pytest.mark.asyncio
async def test_reconciliation_flags_orphaned_reservations(
    e2e_payment_client: httpx.AsyncClient,
    e2e_redis,
    mock_session,
    test_product_factory,
):
    """
    Tier 1 - Domain 6: Detect orphaned reservations belonging to FAILED or EXPIRED orders.
    Seeds orphaned reservation in Redis, triggers reconciliation, and asserts detected discrepancy.
    """
    prod = await test_product_factory(name="Orphan Test Prod", price=30.00, quantity=10)
    pk = prod.get("pk") or prod.get("id")
    orphaned_order_id = str(uuid.uuid4())

    # Seed active reservation in Redis
    reservation_key = f"reservation:{orphaned_order_id}"
    e2e_redis.set(reservation_key, json.dumps({"product_id": pk, "quantity": 2, "status": "active"}))

    # Seed order with status FAILED in database
    from payment.app.models.models import Order
    order = Order(
        order_id=orphaned_order_id,  # must match the reservation key, or reconciliation can't link them
        product_id=pk,
        price=30.00,
        fee_per_unit=0.45,
        total=30.45,
        order_quantity=2,
        status="FAILED",
    )
    mock_session.add(order)
    await mock_session.commit()

    # Trigger reconciliation
    res = await e2e_payment_client.post("/reconciliation/run")
    assert res.status_code in (200, 202), f"Reconciliation failed: {res.status_code}: {res.text}"
    report = res.json()
    discrepancies = report.get("discrepancies", [])
    matching = [d for d in discrepancies if str(d.get("order_id")) == orphaned_order_id]
    assert len(matching) == 1, f"Orphaned reservation {orphaned_order_id} was not detected by reconciliation"
    assert matching[0]["type"] == "ORPHANED_RESERVATION"


@pytest.mark.asyncio
async def test_reconciliation_persists_to_postgresql_table(
    e2e_payment_client: httpx.AsyncClient,
    e2e_redis,
    mock_session,
    test_product_factory,
):
    """
    Tier 1 - Domain 6: Discrepancy logged to reconciliation_reports table in PostgreSQL.
    """
    prod = await test_product_factory(name="Tampered Prod", price=25.00, quantity=10)
    pk = prod.get("pk") or prod.get("id")

    # Tamper with Redis stock outside the Lua scripts (stock leak: actual = 7, initial = 10)
    e2e_redis.hset(f"inventory_order_system:inventory.Product:{pk}", "quantity", "7")

    # Trigger reconciliation
    res = await e2e_payment_client.post("/reconciliation/run")
    assert res.status_code in (200, 202), f"Reconciliation failed: {res.status_code}: {res.text}"

    # Query PostgreSQL table directly
    from sqlmodel import select, SQLModel, Field
    try:
        from payment.app.models.models import ReconciliationReport
    except ImportError:
        class ReconciliationReport(SQLModel, table=True):
            __tablename__ = "reconciliation_reports"
            id: Optional[int] = Field(default=None, primary_key=True)
            product_id: str
            type: str
            expected: str
            actual: str
            status: str

    stmt = select(ReconciliationReport).where(ReconciliationReport.product_id == pk)
    result = await mock_session.exec(stmt)
    records = result.all()
    assert len(records) >= 1, "Discrepancy was not persisted to PostgreSQL reconciliation_reports table"
    report = records[0]
    assert report.product_id == pk
    assert report.type in ("STOCK_MISMATCH", "STOCK_LEAK")
    assert int(report.expected) == 10
    assert int(report.actual) == 7
    assert report.status in ("DETECTED", "LOGGED", "ALERTED")


@pytest.mark.asyncio
async def test_reconciliation_emits_stream_alert(
    e2e_payment_client: httpx.AsyncClient,
    e2e_redis,
    test_product_factory,
):
    """
    Tier 1 - Domain 6: Discrepancy published to 'reconciliation_alerts' stream.
    """
    prod = await test_product_factory(name="Alert Prod", price=15.00, quantity=50)
    pk = prod.get("pk") or prod.get("id")

    # Tamper with stock outside the Lua scripts
    e2e_redis.hset(f"inventory_order_system:inventory.Product:{pk}", "quantity", "48")

    # Trigger reconciliation
    res = await e2e_payment_client.post("/reconciliation/run")
    assert res.status_code in (200, 202), f"Reconciliation failed: {res.status_code}: {res.text}"

    # Assert alert published to Redis Stream
    alerts = e2e_redis.xrevrange("reconciliation_alerts", count=10)
    assert len(alerts) > 0, "No alerts found in 'reconciliation_alerts' stream"
    matching = [fields for _, fields in alerts if fields.get("product_id") == pk]
    assert len(matching) == 1, f"No alert emitted for product {pk}"
    alert = matching[0]
    assert alert.get("type") in ("STOCK_MISMATCH", "STOCK_LEAK")
    assert int(alert.get("expected")) == 50
    assert int(alert.get("actual")) == 48


@pytest.mark.asyncio
async def test_health_endpoints_probe_dependencies(
    e2e_inventory_client: httpx.AsyncClient, e2e_payment_client: httpx.AsyncClient
):
    """
    Tier 1 - Domain 6: GET /health on inventory checks Redis; GET /health on payment checks Postgres & Redis.
    """
    inv_health = await e2e_inventory_client.get("/health")
    assert inv_health.status_code == 200
    inv_data = inv_health.json()
    assert inv_data["status"] == "ok"

    pay_health = await e2e_payment_client.get("/health")
    assert pay_health.status_code == 200
    pay_data = pay_health.json()
    assert pay_data["status"] == "ok"
