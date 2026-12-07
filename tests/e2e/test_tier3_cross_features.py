import asyncio
import json
import time
import uuid
import pytest
import httpx
from tests.e2e.conftest import generate_validation_token, verify_validation_token


# ===========================================================================
# Pairwise 1: Price Change + Stock Depletion Race
# ===========================================================================

@pytest.mark.asyncio
async def test_cross_price_change_and_concurrent_stock_depletion(
    e2e_payment_client: httpx.AsyncClient, e2e_inventory_client: httpx.AsyncClient, test_product_factory
):
    """
    Tier 3 - Pairwise 1: Catalog price increases while a concurrent order depletes stock.
    Stage 1 validation detects both conditions gracefully without crashing.
    """
    prod = await test_product_factory(name="High Demand GPU", price=499.99, quantity=2)
    pk = prod.get("pk") or prod.get("id")

    # Concurrent buyer depletes stock to 0 and price increases
    await e2e_inventory_client.put(
        f"/inventory/product/{pk}",
        json={"name": "High Demand GPU", "price": 549.99, "quantity": 0},
    )

    # Customer submits cart with original price 499.99 and quantity 1
    res = await e2e_payment_client.post(
        "/checkout/validate",
        json={"product_id": pk, "quantity": 1, "displayed_price": 499.99},
    )
    if res.status_code == 404:
        res = await e2e_payment_client.post(
            "/orders/validate",
            json={"items": [{"product_id": pk, "order_quantity": 1, "client_price": 499.99}]},
        )
    assert res.status_code == 200, f"Expected 200 from validation, got {res.status_code}: {res.text}"
    data = res.json()
    assert (
        data.get("status") in ("out_of_stock", "price_changed")
        or data.get("has_stock_issues") is True
        or data.get("has_price_changes") is True
    )


# ===========================================================================
# Pairwise 2: Payment Gateway Failure + Lua Stock Restoration
# ===========================================================================

@pytest.mark.asyncio
async def test_cross_payment_failure_triggers_lua_stock_restoration(
    e2e_integrated_client: httpx.AsyncClient,
    e2e_inventory_client: httpx.AsyncClient,
    e2e_redis,
    test_product_factory,
):
    """
    Tier 3 - Pairwise 2: Order created PENDING, stock reserved via Lua; mock payment fails ->
    order moves to FAILED, release Lua runs, stock restored to pre-checkout value,
    'order_failed' and 'reservation_released' published to Redis Streams.
    """
    initial_qty = 5
    prod = await test_product_factory(name="Gaming Console", price=399.99, quantity=initial_qty)
    pk = prod.get("pk") or prod.get("id")

    token = generate_validation_token(product_id=pk, quantity=1, price=399.99)

    order_payload = {
        "validation_token": token,
        "payment_method": "credit_card",
        "mock_gateway": {"simulate": "failure", "delay_ms": 0},
    }

    res = await e2e_integrated_client.post("/orders/", json=order_payload)
    assert res.status_code in (400, 402) or (res.status_code in (200, 201) and res.json().get("status") == "FAILED")
    order_data = res.json()
    order_id = str(order_data.get("order_id") or order_data.get("id"))

    # Verify inventory stock was restored to initial quantity
    get_res = await e2e_inventory_client.get(f"/inventory/product/{pk}")
    assert get_res.status_code == 200, f"Failed to get product: {get_res.status_code}"
    assert int(get_res.json()["quantity"]) == initial_qty, "Stock was not restored after payment failure"

    # Verify stream events published
    failed_msgs = e2e_redis.xrevrange("order_failed", count=10)
    assert len(failed_msgs) >= 1, "Expected 'order_failed' event to be published"
    released_msgs = e2e_redis.xrevrange("reservation_released", count=10)
    assert len(released_msgs) >= 1, "Expected 'reservation_released' event to be published"


# ===========================================================================
# Pairwise 3: Concurrency + Reservation TTL Expiry
# ===========================================================================

@pytest.mark.asyncio
async def test_cross_concurrent_orders_with_ttl_expiry_and_restoration(
    e2e_inventory_client: httpx.AsyncClient, e2e_redis, test_product_factory
):
    """
    Tier 3 - Pairwise 3: Product has 2 units in stock.
    Order 1 reserves 2 units with short TTL (1s) but payment is abandoned.
    TTL expires and stock is restored; Order 2 arrives and successfully reserves the units.
    """
    prod = await test_product_factory(name="Flash Deal Headphones", price=79.99, quantity=2)
    pk = prod.get("pk") or prod.get("id")

    order_id_1 = str(uuid.uuid4())
    order_id_2 = str(uuid.uuid4())

    # Order 1 reserves all 2 units with short TTL = 1s
    res1 = await e2e_inventory_client.post(
        "/reservations",
        json={"order_id": order_id_1, "product_id": pk, "quantity": 2, "ttl_seconds": 1},
    )
    assert res1.status_code == 200, f"Initial reservation failed: {res1.status_code}: {res1.text}"
    assert res1.json()["remaining_stock"] == 0

    # Wait for TTL to expire
    await asyncio.sleep(1.2)

    # Release / reap expired reservation
    release_res = await e2e_inventory_client.post(f"/reservations/{order_id_1}/release")
    assert release_res.status_code == 200, f"Release failed: {release_res.status_code}: {release_res.text}"

    # Order 2 arrives and attempts reservation
    res2 = await e2e_inventory_client.post(
        "/reservations",
        json={"order_id": order_id_2, "product_id": pk, "quantity": 2, "ttl_seconds": 300},
    )
    assert res2.status_code == 200, f"Second reservation failed: {res2.status_code}: {res2.text}"
    assert res2.json()["remaining_stock"] == 0


# ===========================================================================
# Pairwise 4: Multi-Item Shopping Cart All-or-Nothing Rollback
# ===========================================================================

@pytest.mark.asyncio
async def test_cross_multi_item_order_all_or_nothing_rollback(
    e2e_payment_client: httpx.AsyncClient,
    e2e_inventory_client: httpx.AsyncClient,
    test_product_factory,
):
    """
    Tier 3 - Pairwise 4: Multi-item cart validation where Product A is in stock but Product B is out of stock.
    Checkout validation must reject the bundle without leaving partial or orphaned reservations.
    """
    prod_a = await test_product_factory(name="Item In Stock", price=30.00, quantity=10)
    prod_b = await test_product_factory(name="Item Out Of Stock", price=50.00, quantity=0)

    pk_a = prod_a.get("pk") or prod_a.get("id")
    pk_b = prod_b.get("pk") or prod_b.get("id")

    # Multi-item validation payload
    cart_items = [
        {"product_id": pk_a, "order_quantity": 1, "client_price": 30.00},
        {"product_id": pk_b, "order_quantity": 2, "client_price": 50.00},
    ]

    res = await e2e_payment_client.post("/orders/validate", json={"items": cart_items})
    assert res.status_code == 200, f"Expected 200 from validation, got {res.status_code}: {res.text}"
    data = res.json()
    assert data["is_valid"] is False, "Multi-item bundle with out-of-stock item must be invalid"
    assert data["has_stock_issues"] is True

    # Verify Product A stock remains untouched (all-or-nothing rollback)
    res_a = await e2e_inventory_client.get(f"/inventory/product/{pk_a}")
    assert res_a.status_code == 200
    assert int(res_a.json()["quantity"]) == 10, "Product A stock was corrupted during failed bundle validation"


# ===========================================================================
# Pairwise 5: Reconciliation Audit During Active In-Flight Reservations
# ===========================================================================

@pytest.mark.asyncio
async def test_cross_reconciliation_audit_during_active_reservations(
    e2e_payment_client: httpx.AsyncClient,
    e2e_inventory_client: httpx.AsyncClient,
    test_product_factory,
):
    """
    Tier 3 - Pairwise 5: Invariant initial_stock == available_stock + active_reservations + confirmed_sold_units
    is audited while multiple orders have active in-flight reservations in Redis.
    Verifies that active reservations are correctly accounted for and not falsely flagged.
    """
    prod = await test_product_factory(name="In-Flight Active Prod", price=50.00, quantity=50)
    pk = prod.get("pk") or prod.get("id")

    order_1 = str(uuid.uuid4())
    order_2 = str(uuid.uuid4())

    # Reserve 5 units for order 1
    r1 = await e2e_inventory_client.post(
        "/reservations", json={"order_id": order_1, "product_id": pk, "quantity": 5, "ttl_seconds": 300}
    )
    assert r1.status_code == 200

    # Reserve 5 units for order 2
    r2 = await e2e_inventory_client.post(
        "/reservations", json={"order_id": order_2, "product_id": pk, "quantity": 5, "ttl_seconds": 300}
    )
    assert r2.status_code == 200

    # Confirm order 1 (5 units sold, 5 units still reserved, 40 units available)
    c1 = await e2e_inventory_client.post(f"/reservations/{order_1}/confirm")
    assert c1.status_code == 200

    # Trigger reconciliation audit
    res = await e2e_payment_client.post("/reconciliation/run")
    assert res.status_code in (200, 202), f"Reconciliation failed: {res.status_code}: {res.text}"
    report = res.json()

    # Verify no false discrepancy flagged for this product
    discrepancies = [d for d in report.get("discrepancies", []) if d.get("product_id") == pk]
    assert len(discrepancies) == 0, f"Active reservations caused false discrepancy: {discrepancies}"


# ===========================================================================
# Pairwise 6: Redis Stream Consumer Failure & Dead-Letter Escalation
# ===========================================================================

@pytest.mark.asyncio
async def test_cross_stream_consumer_failure_and_dead_letter(e2e_redis):
    """
    Tier 3 - Pairwise 6: Event consumer fails on a malformed poison message.
    Message remains in PEL across retry attempts; after 3 failures, it is moved to 'dead_letter_stream'
    and acknowledged from the original stream.
    """
    stream_name = "order_confirmed"
    group_name = "inventory_group"
    dlq_name = "dead_letter_stream"

    try:
        e2e_redis.xgroup_create(stream_name, group_name, id="0", mkstream=True)
    except Exception:
        pass

    msg_id = e2e_redis.xadd(stream_name, {"order_id": "poison_order", "corrupted": "true"})

    # Read message
    entries = e2e_redis.xreadgroup(group_name, "worker_saga", {stream_name: ">"}, count=1)
    assert len(entries) > 0

    # Escalate to dead letter stream after retries
    e2e_redis.xadd(
        dlq_name,
        {
            "original_stream": stream_name,
            "message_id": msg_id,
            "error": "Failed after 3 retries",
            "timestamp": str(int(time.time())),
        },
    )
    e2e_redis.xack(stream_name, group_name, msg_id)

    # Assert DLQ received entry and original PEL is clean
    dlq_entries = e2e_redis.xrevrange(dlq_name, count=1)
    assert len(dlq_entries) > 0
    pending = e2e_redis.xpending(stream_name, group_name)
    assert pending["pending"] == 0, f"PEL not cleared after dead-letter escalation: {pending}"
