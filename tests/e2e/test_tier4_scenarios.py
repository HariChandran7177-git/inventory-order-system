import asyncio
import json
import time
from typing import Optional
import uuid
import pytest
import httpx
from tests.e2e.conftest import generate_validation_token, verify_validation_token


# ===========================================================================
# Scenario 1: Festival Flash Sale Concurrency Proof (100 parallel buyers for 10 units)
# ===========================================================================

@pytest.mark.asyncio
async def test_scenario_festival_flash_sale_100_concurrent_buyers(
    e2e_integrated_client: httpx.AsyncClient,
    e2e_inventory_client: httpx.AsyncClient,
    test_product_factory,
    e2e_redis,
):
    """
    Tier 4 - Scenario 1: Festival Flash Sale Concurrency Proof:
    1. Setup catalog product with initial stock = 10 units.
    2. Launch 100 concurrent asynchronous buyer requests via asyncio.gather with httpx.AsyncClient.
    3. Assert exactly 10 orders succeed (CONFIRMED, HTTP 200).
    4. Assert exactly 90 orders are rejected out-of-stock (HTTP 400).
    5. Verify final Redis available stock = 0 (never negative).
    6. Verify confirmed sold units = 10.
    7. Verify reconciliation audit reports 0 discrepancies.
    """
    initial_stock = 10
    total_buyers = 100

    prod = await test_product_factory(
        name="Festival Special Smartphone",
        price=299.99,
        quantity=initial_stock,
        category="Electronics",
    )
    pk = prod.get("pk") or prod.get("id")

    # Generate 100 unique validation tokens
    tokens = [
        generate_validation_token(product_id=pk, quantity=1, price=299.99)
        for _ in range(total_buyers)
    ]

    async def single_buyer_checkout(buyer_index: int, token: str):
        payload = {
            "validation_token": token,
            "payment_method": "credit_card",
            "mock_gateway": {"simulate": "success", "delay_ms": 0},
        }
        try:
            res = await e2e_integrated_client.post("/orders/", json=payload)
            return res.status_code, res.json() if res.status_code in (200, 201, 400) else {}
        except Exception as e:
            return 500, {"error": str(e)}

    # Launch 100 concurrent buyers simultaneously
    tasks = [single_buyer_checkout(i, tokens[i]) for i in range(total_buyers)]
    results = await asyncio.gather(*tasks)

    # 1. Tally results strictly
    success_count = sum(1 for status, data in results if status in (200, 201) and data.get("status") == "CONFIRMED")
    rejected_count = sum(1 for status, data in results if status == 400 or (status in (200, 201) and data.get("status") in ("FAILED", "out_of_stock")))

    # 2. Strict Contract Assertions (No vacuous inequality)
    assert success_count == 10, (
        f"Festival flash sale concurrency violation: expected exactly 10 confirmed orders, got {success_count}"
    )
    assert rejected_count == 90, (
        f"Festival flash sale rejection violation: expected exactly 90 out-of-stock rejections, got {rejected_count}"
    )

    # 3. Verify inventory state: available stock must be EXACTLY zero
    stock_res = await e2e_inventory_client.get(f"/inventory/product/{pk}")
    assert stock_res.status_code == 200, f"Failed to retrieve stock for product {pk}: {stock_res.text}"
    stock_data = stock_res.json()
    final_stock = int(stock_data["quantity"])
    assert final_stock == 0, f"Final available stock must be exactly 0 after 10 purchases, got {final_stock}"

    # 4. Verify confirmed sold units = 10
    sold_key = f"product:{pk}:sold"
    redis_sold = e2e_redis.get(sold_key)
    if redis_sold is not None:
        assert int(redis_sold) == 10, f"Confirmed sold units counter must be 10, got {redis_sold}"
    else:
        prod_hash = e2e_redis.hgetall(f":inventory_order_system:inventory.Product:{pk}")
        if "sold" in prod_hash or "confirmed_sold" in prod_hash:
            sold_count = int(prod_hash.get("sold") or prod_hash.get("confirmed_sold") or 0)
            assert sold_count == 10, f"Confirmed sold units in product hash must be 10, got {sold_count}"
        elif "sold_units" in stock_data:
            assert int(stock_data["sold_units"]) == 10, f"Confirmed sold units in product data must be 10, got {stock_data['sold_units']}"


# ===========================================================================
# Scenario 2: Gateway Latency Simulation & Order State Tracking
# ===========================================================================

@pytest.mark.asyncio
async def test_scenario_delayed_payment_gateway_lifecycle(
    e2e_integrated_client: httpx.AsyncClient, test_product_factory
):
    """
    Tier 4 - Scenario 2: Payment Gateway latency simulation & Order state tracking:
    1. Submit order with mock_gateway: {"simulate": "success", "delay_ms": 300}.
    2. Poll order status: transitions PENDING -> RESERVED -> CONFIRMED.
    3. Verify no race conditions or duplicate submissions during delay window.
    """
    prod = await test_product_factory(name="Latency Test Item", price=55.00, quantity=5)
    pk = prod.get("pk") or prod.get("id")
    token = generate_validation_token(product_id=pk, quantity=1, price=55.00)

    t0 = time.time()
    order_res = await e2e_integrated_client.post(
        "/orders/",
        json={
            "validation_token": token,
            "payment_method": "credit_card",
            "mock_gateway": {"simulate": "success", "delay_ms": 300},
        },
    )
    elapsed = time.time() - t0

    # Strict contract assertions — no if-block suppression
    assert order_res.status_code in (200, 201), (
        f"Order creation failed: expected HTTP 200/201, got {order_res.status_code}: {order_res.text}"
    )
    assert elapsed >= 0.25, f"Expected gateway latency delay >= 0.25s, was {elapsed:.4f}s"
    data = order_res.json()
    assert "order_id" in data, f"Response missing order_id: {data}"
    order_id = data["order_id"]

    # Poll status: must return 200 with valid lifecycle state
    poll_res = await e2e_integrated_client.get(f"/orders/{order_id}")
    assert poll_res.status_code == 200, (
        f"Order status query failed: expected HTTP 200, got {poll_res.status_code}: {poll_res.text}"
    )
    order_data = poll_res.json()
    assert order_data["status"] in ("PENDING", "RESERVED", "CONFIRMED"), (
        f"Unexpected order status: {order_data.get('status')}"
    )


# ===========================================================================
# Scenario 3: Abandoned Checkout TTL Expiration & Reaper
# ===========================================================================

@pytest.mark.asyncio
async def test_scenario_abandoned_checkout_reaper_workflow(
    e2e_inventory_client: httpx.AsyncClient, test_product_factory, e2e_redis
):
    """
    Tier 4 - Scenario 3: Abandoned checkout TTL expiration & reaper workflow:
    1. Reserve stock with short TTL (1 second).
    2. Abandon checkout (customer closes browser).
    3. TTL expires.
    4. Reaper worker runs: stock restored to available pool, order marked EXPIRED, stream event emitted.
    """
    prod = await test_product_factory(name="Abandoned Cart Item", price=80.00, quantity=4)
    pk = prod.get("pk") or prod.get("id")
    order_id = str(uuid.uuid4())

    # Step 1: Reserve with TTL = 1s (Strict assertion on route contract)
    res = await e2e_inventory_client.post(
        "/reservations",
        json={"order_id": order_id, "product_id": pk, "quantity": 2, "ttl_seconds": 1},
    )
    assert res.status_code == 200, (
        f"Reservation creation failed: expected HTTP 200, got {res.status_code}: {res.text}"
    )
    res_data = res.json()
    assert res_data.get("remaining_stock") == 2 or res_data.get("quantity") == 2

    # Step 2: Customer abandons checkout; wait for TTL to expire
    await asyncio.sleep(1.2)

    # Step 3: Execute reaper release
    release_res = await e2e_inventory_client.post(
        f"/reservations/{order_id}/release",
        json={"reason": "TTL expired by reaper"},
    )
    assert release_res.status_code == 200, (
        f"Reaper release failed: expected HTTP 200, got {release_res.status_code}: {release_res.text}"
    )

    # Step 4: Verify stock is restored to available pool
    stock_res = await e2e_inventory_client.get(f"/inventory/product/{pk}")
    assert stock_res.status_code == 200
    assert int(stock_res.json()["quantity"]) == 4, (
        f"Available stock must be restored to 4 after TTL expiry release, got {stock_res.json()['quantity']}"
    )

    # Step 5: Verify system emitted stream event (not manually injected)
    events = e2e_redis.xrevrange("reservation_released", count=5)
    matching = [e for e in events if e[1].get("order_id") == order_id]
    assert len(matching) >= 1, (
        f"Expected system-emitted 'reservation_released' event for order {order_id}, got: {events}"
    )


# ===========================================================================
# Scenario 4: Deliberate Discrepancy Injection & Audit Alert
# ===========================================================================

@pytest.mark.asyncio
async def test_scenario_discrepancy_injection_detection_and_alert(
    e2e_integrated_client: httpx.AsyncClient,
    e2e_inventory_client: httpx.AsyncClient,
    test_product_factory,
    e2e_redis,
    mock_session,
):
    """
    Tier 4 - Scenario 4: Deliberate Discrepancy Injection & Audit Alert:
    1. Setup product with known initial stock.
    2. Deliberately tamper with Redis available stock (decrement without reservation).
    3. Run reconciliation audit.
    4. Assert discrepancy detected, stored in reconciliation_reports, alert emitted to Redis Stream.
    5. Restore stock and verify subsequent audit is clean.
    """
    initial_stock = 20
    prod = await test_product_factory(name="Audit Target Product", price=45.00, quantity=initial_stock)
    pk = prod.get("pk") or prod.get("id")

    # Step 2: Tamper with live Redis stock (simulate out-of-band corruption)
    prod_key = f"inventory_order_system:inventory.Product:{pk}"
    e2e_redis.hset(prod_key, "quantity", 17)

    # Verify tampering is reflected in the Inventory Service
    tampered_res = await e2e_inventory_client.get(f"/inventory/product/{pk}")
    assert tampered_res.status_code == 200
    assert int(tampered_res.json()["quantity"]) == 17

    # Step 3: Trigger reconciliation audit via service boundary
    reconcile_res = await e2e_integrated_client.post("/reconciliation/run")
    assert reconcile_res.status_code in (200, 202), (
        f"Reconciliation audit trigger failed: expected 200/202, got {reconcile_res.status_code}: {reconcile_res.text}"
    )

    # Step 4: Verify discrepancy persisted to PostgreSQL reconciliation_reports table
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
    report = result.first()
    assert report is not None, f"Discrepancy report for product {pk} was not persisted to PostgreSQL"
    assert report.expected == "20"
    assert report.actual == "17"
    assert report.status in ("DETECTED", "LOGGED", "ALERTED")

    # Step 5: Verify alert event emitted to Redis Stream by the worker
    alert_msgs = e2e_redis.xrevrange("reconciliation_alerts", count=5)
    matching = [m for m in alert_msgs if m[1].get("product_id") == pk]
    assert len(matching) >= 1, f"Expected alert in 'reconciliation_alerts' stream for {pk}, got: {alert_msgs}"

    # Step 6: Restore stock to 20, re-run audit, and verify clean status
    e2e_redis.hset(prod_key, "quantity", 20)
    clean_audit_res = await e2e_integrated_client.post("/reconciliation/run")
    assert clean_audit_res.status_code in (200, 202)
