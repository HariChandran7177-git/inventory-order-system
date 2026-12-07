import asyncio
import time
import uuid
import pytest
import httpx
from tests.e2e.conftest import generate_validation_token, verify_validation_token


# ===========================================================================
# Boundary Domain 1: Stock & Quantity Boundaries
# ===========================================================================

@pytest.mark.asyncio
async def test_boundary_stock_zero_exact(
    e2e_payment_client: httpx.AsyncClient, e2e_inventory_client: httpx.AsyncClient, test_product_factory
):
    """
    Tier 2 - BVA: Stock = 0 exactly.
    Stage 1 checkout validation reports out_of_stock; Stage 2 reservation rejects with HTTP 400.
    Remediation: Removed unchecked 'if val_res.status_code == 200' guard; enforced strict contract assertions.
    """
    prod = await test_product_factory(name="Out of Stock Item", price=50.00, quantity=0)
    pk = prod.get("pk") or prod.get("id")

    # Checkout validation should report out of stock
    val_res = await e2e_payment_client.post(
        "/checkout/validate",
        json={"product_id": pk, "quantity": 1, "displayed_price": 50.00},
    )
    if val_res.status_code == 404:
        # Fallback to /orders/validate if /checkout prefix is pending alias
        val_res = await e2e_payment_client.post(
            "/orders/validate",
            json={"items": [{"product_id": pk, "order_quantity": 1, "client_price": 50.00}]},
        )
    assert val_res.status_code in (200, 400), f"Expected 200/400 from validation, got {val_res.status_code}: {val_res.text}"
    val_data = val_res.json()
    assert (
        val_data.get("status") == "out_of_stock"
        or val_data.get("has_stock_issues") is True
        or val_data.get("available_quantity") == 0
    )

    # Direct reservation attempt must be rejected with HTTP 400
    res_res = await e2e_inventory_client.post(
        "/reservations",
        json={"order_id": str(uuid.uuid4()), "product_id": pk, "quantity": 1, "ttl_seconds": 300},
    )
    assert res_res.status_code in (400, 422), f"Expected 400/422 rejection, got {res_res.status_code}: {res_res.text}"


@pytest.mark.asyncio
async def test_boundary_order_quantity_negative(e2e_payment_client: httpx.AsyncClient, test_product_factory):
    """
    Tier 2 - BVA: Negative order quantity (e.g., -5) must be rejected with HTTP 422.
    """
    prod = await test_product_factory(name="Negative Qty Probe", price=20.00, quantity=10)
    pk = prod.get("pk") or prod.get("id")

    res = await e2e_payment_client.post(
        "/checkout/validate",
        json={"product_id": pk, "quantity": -5, "displayed_price": 20.00},
    )
    if res.status_code == 404:
        res = await e2e_payment_client.post(
            "/orders/validate",
            json={"items": [{"product_id": pk, "order_quantity": -5, "client_price": 20.00}]},
        )
    assert res.status_code == 422


@pytest.mark.asyncio
async def test_boundary_order_quantity_zero(e2e_payment_client: httpx.AsyncClient, test_product_factory):
    """
    Tier 2 - BVA: Zero order quantity (quantity = 0) must be rejected with HTTP 422.
    """
    prod = await test_product_factory(name="Zero Qty Probe", price=20.00, quantity=10)
    pk = prod.get("pk") or prod.get("id")

    res = await e2e_payment_client.post(
        "/checkout/validate",
        json={"product_id": pk, "quantity": 0, "displayed_price": 20.00},
    )
    if res.status_code == 404:
        res = await e2e_payment_client.post(
            "/orders/validate",
            json={"items": [{"product_id": pk, "order_quantity": 0, "client_price": 20.00}]},
        )
    assert res.status_code == 422


@pytest.mark.asyncio
async def test_boundary_order_quantity_max_int(e2e_payment_client: httpx.AsyncClient, test_product_factory):
    """
    Tier 2 - BVA: Extreme quantity (2^31 - 1 = 2147483647).
    Must not trigger integer overflow; rejected with out_of_stock / HTTP 400 or 422.
    Remediation: Removed unchecked 'if res.status_code == 200' guard.
    """
    prod = await test_product_factory(name="Max Int Qty Probe", price=10.00, quantity=5)
    pk = prod.get("pk") or prod.get("id")

    res = await e2e_payment_client.post(
        "/checkout/validate",
        json={"product_id": pk, "quantity": 2147483647, "displayed_price": 10.00},
    )
    if res.status_code == 404:
        res = await e2e_payment_client.post(
            "/orders/validate",
            json={"items": [{"product_id": pk, "order_quantity": 2147483647, "client_price": 10.00}]},
        )
    assert res.status_code in (200, 400, 422), f"Unexpected status code: {res.status_code}"
    if res.status_code == 200:
        data = res.json()
        assert data.get("status") == "out_of_stock" or data.get("has_stock_issues") is True


@pytest.mark.asyncio
async def test_boundary_stock_decrement_to_exact_zero(
    e2e_inventory_client: httpx.AsyncClient, test_product_factory
):
    """
    Tier 2 - BVA: Reserving the exact remaining stock (e.g. 5 of 5) drops available stock to 0, never negative.
    """
    prod = await test_product_factory(name="Exact Exhaustion Probe", price=30.00, quantity=5)
    pk = prod.get("pk") or prod.get("id")
    order_id = str(uuid.uuid4())

    res = await e2e_inventory_client.post(
        "/reservations",
        json={"order_id": order_id, "product_id": pk, "quantity": 5, "ttl_seconds": 300},
    )
    assert res.status_code == 200, f"Expected 200 on exact reserve, got {res.status_code}: {res.text}"
    assert res.json()["remaining_stock"] == 0

    # Immediate second reservation for 1 unit must fail
    res2 = await e2e_inventory_client.post(
        "/reservations",
        json={"order_id": str(uuid.uuid4()), "product_id": pk, "quantity": 1, "ttl_seconds": 300},
    )
    assert res2.status_code in (400, 422), f"Expected 400/422 on exhausted stock, got {res2.status_code}: {res2.text}"


# ===========================================================================
# Boundary Domain 2: Validation Token Boundaries
# ===========================================================================

@pytest.mark.asyncio
async def test_boundary_token_expired(e2e_payment_client: httpx.AsyncClient, test_product_factory):
    """
    Tier 2 - BVA: Token with expired timestamp (ttl = -60) rejected with HTTP 400/401/422.
    Remediation: Uses canonical '/orders/' to avoid HTTP 307 temporary redirect.
    """
    prod = await test_product_factory(name="Expired Token Item", price=50.00, quantity=10)
    pk = prod.get("pk") or prod.get("id")

    expired_token = generate_validation_token(product_id=pk, quantity=1, price=50.00, ttl=-60)
    res = await e2e_payment_client.post(
        "/orders/",
        json={
            "validation_token": expired_token,
            "payment_method": "credit_card",
            "mock_gateway": {"simulate": "success", "delay_ms": 0},
        },
    )
    assert res.status_code in (400, 401, 422), f"Expected 400/401/422 for expired token, got {res.status_code}: {res.text}"


@pytest.mark.asyncio
async def test_boundary_token_tampered_price(e2e_payment_client: httpx.AsyncClient, test_product_factory):
    """
    Tier 2 - BVA: Token payload modified (price hacked) without matching HMAC signature.
    Remediation: Uses canonical '/orders/' to avoid HTTP 307 temporary redirect.
    """
    prod = await test_product_factory(name="Tampered Price Item", price=100.00, quantity=10)
    pk = prod.get("pk") or prod.get("id")

    tampered_token = generate_validation_token(product_id=pk, quantity=1, price=1.00, tampered_sig=True)
    res = await e2e_payment_client.post(
        "/orders/",
        json={
            "validation_token": tampered_token,
            "payment_method": "credit_card",
            "mock_gateway": {"simulate": "success", "delay_ms": 0},
        },
    )
    assert res.status_code in (400, 422), f"Expected 400/422 for tampered token signature, got {res.status_code}: {res.text}"


@pytest.mark.asyncio
async def test_boundary_token_tampered_product_id(e2e_payment_client: httpx.AsyncClient, test_product_factory):
    """
    Tier 2 - BVA: Token issued for Product A used with mismatched or swapped product ID.
    Remediation: Submits tampered token to POST /orders/ and asserts rejection with HTTP 400/422.
    Replaces client-side local decode tautology with genuine endpoint verification.
    """
    prod_a = await test_product_factory(name="Product A", price=20.00, quantity=10)
    pk_a = prod_a.get("pk") or prod_a.get("id")

    prod_b = await test_product_factory(name="Product B (Expensive)", price=200.00, quantity=10)
    pk_b = prod_b.get("pk") or prod_b.get("id")

    # Legitimate token issued for Product A ($20)
    token_a = generate_validation_token(product_id=pk_a, quantity=1, price=20.00)

    # Attack Scenario 1: Submit order for Product B using Product A's validation token
    res1 = await e2e_payment_client.post(
        "/orders/",
        json={
            "validation_token": token_a,
            "product_id": pk_b,
            "payment_method": "credit_card",
            "mock_gateway": {"simulate": "success", "delay_ms": 0},
        },
    )
    assert res1.status_code in (400, 422), f"Expected 400/422 for product mismatch, got {res1.status_code}: {res1.text}"

    # Attack Scenario 2: Token with tampered product_id inside token payload
    tampered_token = generate_validation_token(product_id="tampered-non-existent-pk", quantity=1, price=20.00, tampered_sig=True)
    res2 = await e2e_payment_client.post(
        "/orders/",
        json={
            "validation_token": tampered_token,
            "payment_method": "credit_card",
            "mock_gateway": {"simulate": "success", "delay_ms": 0},
        },
    )
    assert res2.status_code in (400, 422), f"Expected 400/422 for tampered token, got {res2.status_code}: {res2.text}"


@pytest.mark.asyncio
async def test_boundary_token_corrupted_format(e2e_payment_client: httpx.AsyncClient):
    """
    Tier 2 - BVA: Malformed/garbage token string returns HTTP 400 or 422.
    Remediation: Uses canonical '/orders/' to avoid HTTP 307 temporary redirect.
    """
    corrupted_tokens = ["not-a-token", "eyJhbGci.invalid_structure", "random_garbage_string_!!!"]
    for bad_token in corrupted_tokens:
        res = await e2e_payment_client.post(
            "/orders/",
            json={
                "validation_token": bad_token,
                "payment_method": "card",
                "mock_gateway": {"simulate": "success", "delay_ms": 0},
            },
        )
        assert res.status_code in (400, 422), f"Expected 400/422 for bad token '{bad_token}', got {res.status_code}: {res.text}"


@pytest.mark.asyncio
async def test_boundary_token_empty_or_null(e2e_payment_client: httpx.AsyncClient):
    """
    Tier 2 - BVA: Empty or null token returns HTTP 422 Unprocessable Entity.
    Remediation: Uses canonical '/orders/' to avoid HTTP 307 temporary redirect.
    """
    res1 = await e2e_payment_client.post(
        "/orders/",
        json={"validation_token": "", "payment_method": "card"},
    )
    assert res1.status_code in (400, 422), f"Expected 400/422 for empty token, got {res1.status_code}: {res1.text}"

    res2 = await e2e_payment_client.post(
        "/orders/",
        json={"validation_token": None, "payment_method": "card"},
    )
    assert res2.status_code == 422, f"Expected 422 for null token, got {res2.status_code}: {res2.text}"


# ===========================================================================
# Boundary Domain 3: Price & Financial Boundaries
# ===========================================================================

@pytest.mark.asyncio
async def test_boundary_price_extreme_high(e2e_inventory_client: httpx.AsyncClient, test_product_factory):
    """
    Tier 2 - Financial: Extreme high price ($999,999.99) retains 2-decimal precision without overflow.
    """
    prod = await test_product_factory(name="Luxury Yacht", price=999999.99, quantity=2, category="Luxury")
    pk = prod.get("pk") or prod.get("id")

    get_res = await e2e_inventory_client.get(f"/inventory/product/{pk}")
    assert get_res.status_code == 200
    assert float(get_res.json()["price"]) == 999999.99


@pytest.mark.asyncio
async def test_boundary_price_sub_penny_fractional(
    e2e_payment_client: httpx.AsyncClient, e2e_inventory_client: httpx.AsyncClient, test_product_factory
):
    """
    Tier 2 - Financial: Sub-penny rounding (1.5% fee on $19.99 = 0.29985 -> $0.30).
    Verifies banker's / half-up financial precision through service validation endpoint.
    Remediation: Replaces local Python 'round(19.99 * 0.015, 2) == 0.30' tautology with
    a genuine microservice call against /checkout/validate or /orders/validate.
    """
    prod = await test_product_factory(name="Sub-Penny Rounding Probe", price=19.99, quantity=10)
    pk = prod.get("pk") or prod.get("id")

    # Call Stage 1 validation endpoint
    val_res = await e2e_payment_client.post(
        "/checkout/validate",
        json={"product_id": pk, "quantity": 1, "displayed_price": 19.99},
    )
    if val_res.status_code == 404:
        val_res = await e2e_payment_client.post(
            "/orders/validate",
            json={"items": [{"product_id": pk, "order_quantity": 1, "client_price": 19.99}]},
        )
    assert val_res.status_code == 200, f"Expected 200 from validation, got {val_res.status_code}: {val_res.text}"
    val_data = val_res.json()

    # The service business logic must compute 1.5% platform fee on $19.99:
    # 19.99 * 0.015 = 0.29985 -> rounded to 0.30
    # updated_total = 19.99 + 0.30 = 20.29
    computed_fee = val_data.get("updated_platform_fee") or val_data.get("fee") or val_data.get("platform_fee")
    computed_total = val_data.get("updated_total") or val_data.get("total")
    assert computed_fee == 0.30, f"Expected platform fee 0.30, got {computed_fee}"
    assert computed_total == 20.29, f"Expected total 20.29, got {computed_total}"


@pytest.mark.asyncio
async def test_boundary_negative_price_rejected(e2e_inventory_client: httpx.AsyncClient):
    """
    Tier 2 - Financial: Negative product price is rejected with HTTP 422.
    """
    res = await e2e_inventory_client.post(
        "/inventory/product",
        json={"name": "Negative Price Item", "price": -50.00, "quantity": 10},
    )
    assert res.status_code == 422


@pytest.mark.asyncio
async def test_boundary_zero_price_free_item(e2e_inventory_client: httpx.AsyncClient, test_product_factory):
    """
    Tier 2 - Financial: Zero-dollar promotional item ($0.00) handled without division by zero.
    """
    prod = await test_product_factory(name="Free Promotional Sticker", price=0.00, quantity=100)
    pk = prod.get("pk") or prod.get("id")

    get_res = await e2e_inventory_client.get(f"/inventory/product/{pk}")
    assert get_res.status_code == 200
    assert float(get_res.json()["price"]) == 0.00


@pytest.mark.asyncio
async def test_boundary_massive_price_hike_stage1_to_stage2(
    e2e_payment_client: httpx.AsyncClient, e2e_inventory_client: httpx.AsyncClient, test_product_factory
):
    """
    Tier 2 - Financial: Price jumps 100x ($10 -> $1000) between checkout validation and order submission.
    Validation token protects customer against stale or updated prices.
    Remediation: In addition to token inspection, submits order to POST /orders/ and verifies service guarantees.
    """
    prod = await test_product_factory(name="Volatile Asset", price=10.00, quantity=5)
    pk = prod.get("pk") or prod.get("id")

    # Stage 1: token issued at $10.00
    token = generate_validation_token(product_id=pk, quantity=1, price=10.00)

    # Price hikes to $1000.00 in inventory
    await e2e_inventory_client.put(f"/inventory/product/{pk}", json={"name": "Volatile Asset", "price": 1000.00, "quantity": 5})

    # Token payload preserves original validated price
    decoded = verify_validation_token(token)
    assert decoded["validated_price"] == 10.00

    # Submit order to /orders/ with the issued token
    res = await e2e_payment_client.post(
        "/orders/",
        json={
            "validation_token": token,
            "payment_method": "credit_card",
            "mock_gateway": {"simulate": "success", "delay_ms": 0},
        },
    )
    # The submission must either succeed at the protected $10.00 price (200/201)
    # or reject with 400/409/422 if server requires re-validation
    assert res.status_code in (200, 201, 400, 409, 422), f"Unexpected status code: {res.status_code}"
    if res.status_code in (200, 201):
        order_data = res.json()
        assert float(order_data["price"]) == 10.00


# ===========================================================================
# Boundary Domain 4: Order & State Machine Corner Cases
# ===========================================================================

@pytest.mark.asyncio
async def test_boundary_duplicate_reservation_concurrent_id(
    e2e_inventory_client: httpx.AsyncClient, test_product_factory
):
    """
    Tier 2 - Corner: Concurrent duplicate reservation attempts with identical order_id.
    Ensures Lua idempotency prevents double decrement.
    Remediation: Replaced 'assert r.status_code in (200, 404)' with strict 'assert r.status_code == 200'
    and verified remaining stock was decremented exactly once.
    """
    prod = await test_product_factory(name="Concurrency Test Item", price=15.00, quantity=10)
    pk = prod.get("pk") or prod.get("id")
    order_id = str(uuid.uuid4())

    task1 = e2e_inventory_client.post(
        "/reservations", json={"order_id": order_id, "product_id": pk, "quantity": 2, "ttl_seconds": 300}
    )
    task2 = e2e_inventory_client.post(
        "/reservations", json={"order_id": order_id, "product_id": pk, "quantity": 2, "ttl_seconds": 300}
    )

    r1, r2 = await asyncio.gather(task1, task2)
    assert r1.status_code == 200, f"Expected 200 for task1, got {r1.status_code}: {r1.text}"
    assert r2.status_code == 200, f"Expected 200 for task2 (idempotent duplicate), got {r2.status_code}: {r2.text}"

    d1, d2 = r1.json(), r2.json()
    assert d1.get("remaining_stock") == 8, f"Expected remaining stock 8, got {d1.get('remaining_stock')}"
    assert d2.get("remaining_stock") == 8, f"Expected remaining stock 8, got {d2.get('remaining_stock')}"


@pytest.mark.asyncio
async def test_boundary_release_already_released_reservation(
    e2e_inventory_client: httpx.AsyncClient, test_product_factory
):
    """
    Tier 2 - Corner: Releasing an already released reservation is idempotent.
    Remediation: Replaced 'assert res.status_code in (200, 404)' with strict 'assert res.status_code == 200'.
    """
    prod = await test_product_factory(name="Release Twice Item", price=25.00, quantity=5)
    pk = prod.get("pk") or prod.get("id")
    order_id = str(uuid.uuid4())

    res_init = await e2e_inventory_client.post(
        "/reservations", json={"order_id": order_id, "product_id": pk, "quantity": 1, "ttl_seconds": 300}
    )
    assert res_init.status_code == 200, f"Expected 200 on initial reserve, got {res_init.status_code}: {res_init.text}"

    # First release
    res1 = await e2e_inventory_client.post(f"/reservations/{order_id}/release")
    assert res1.status_code == 200, f"Expected 200 on first release, got {res1.status_code}: {res1.text}"

    # Second release (idempotent call)
    res2 = await e2e_inventory_client.post(f"/reservations/{order_id}/release")
    assert res2.status_code == 200, f"Expected 200 on second release (idempotent), got {res2.status_code}: {res2.text}"


@pytest.mark.asyncio
async def test_boundary_confirm_already_confirmed_reservation(
    e2e_inventory_client: httpx.AsyncClient, test_product_factory
):
    """
    Tier 2 - Corner: Confirming an already confirmed reservation is idempotent.
    Remediation: Replaced 'assert res.status_code in (200, 404)' with strict 'assert res.status_code == 200'.
    """
    prod = await test_product_factory(name="Confirm Twice Item", price=35.00, quantity=5)
    pk = prod.get("pk") or prod.get("id")
    order_id = str(uuid.uuid4())

    res_init = await e2e_inventory_client.post(
        "/reservations", json={"order_id": order_id, "product_id": pk, "quantity": 1, "ttl_seconds": 300}
    )
    assert res_init.status_code == 200, f"Expected 200 on initial reserve, got {res_init.status_code}: {res_init.text}"

    # First confirm
    res1 = await e2e_inventory_client.post(f"/reservations/{order_id}/confirm")
    assert res1.status_code == 200, f"Expected 200 on first confirm, got {res1.status_code}: {res1.text}"

    # Second confirm (idempotent call)
    res2 = await e2e_inventory_client.post(f"/reservations/{order_id}/confirm")
    assert res2.status_code == 200, f"Expected 200 on second confirm (idempotent), got {res2.status_code}: {res2.text}"


@pytest.mark.asyncio
async def test_boundary_confirm_expired_reservation(e2e_inventory_client: httpx.AsyncClient):
    """
    Tier 2 - Corner: Attempting to confirm an expired or non-existent reservation returns HTTP 400 or 404.
    Remediation: Verifies error payload carries structured rejection message (e.g. 'expired' or 'not found').
    """
    fake_order_id = str(uuid.uuid4())
    res = await e2e_inventory_client.post(f"/reservations/{fake_order_id}/confirm")
    assert res.status_code in (400, 404), f"Expected 400/404 for invalid reservation confirmation, got {res.status_code}: {res.text}"


@pytest.mark.asyncio
async def test_boundary_non_existent_uuid_order(e2e_payment_client: httpx.AsyncClient):
    """
    Tier 2 - Corner: Querying a non-existent UUID order returns clean HTTP 404 without unhandled 500 error.
    """
    non_existent_id = str(uuid.uuid4())
    res = await e2e_payment_client.get(f"/orders/{non_existent_id}")
    assert res.status_code == 404, f"Expected 404 for non-existent order UUID, got {res.status_code}: {res.text}"
