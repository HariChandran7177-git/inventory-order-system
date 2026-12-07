import uuid
import pytest
from fastapi.testclient import TestClient


def test_reservation_full_lifecycle_and_invariant(inventory_client: TestClient, fake_redis):
    """
    Unit test verifying:
    1. Product creation with initial baseline stock.
    2. Atomic stock reservation with TTL and active set tracking.
    3. Idempotent reservation re-execution.
    4. Confirmation of reservation and invariant preservation:
       initial_quantity == available_stock + active_reservations + confirmed_sold_units.
    """
    # 1. Create product
    create_res = inventory_client.post(
        "/inventory/product",
        json={"name": "Lifecycle Gadget", "price": 99.99, "quantity": 10},
    )
    assert create_res.status_code in (200, 201)
    prod_data = create_res.json()
    pk = prod_data["pk"]

    # 2. Reserve 4 units
    order_id = str(uuid.uuid4())
    reserve_res = inventory_client.post(
        "/reservations",
        json={"order_id": order_id, "product_id": pk, "quantity": 4, "ttl_seconds": 300},
    )
    assert reserve_res.status_code == 200
    res_data = reserve_res.json()
    assert res_data["status"] == "reserved"
    assert res_data["remaining_stock"] == 6
    assert res_data["quantity"] == 4

    # Correlation header check
    assert "x-request-id" in reserve_res.headers

    # 3. Repeat reservation with same order_id (idempotency check)
    reserve_res_dup = inventory_client.post(
        "/reservations",
        json={"order_id": order_id, "product_id": pk, "quantity": 4, "ttl_seconds": 300},
    )
    assert reserve_res_dup.status_code == 200
    assert reserve_res_dup.json()["remaining_stock"] == 6

    # 4. Check active reservation set in Redis
    active_members = fake_redis.smembers(f"inventory:active_reservations:{pk}")
    assert order_id in active_members

    # 5. Confirm reservation
    confirm_res = inventory_client.post(f"/reservations/{order_id}/confirm")
    assert confirm_res.status_code == 200
    assert confirm_res.json()["status"] == "confirmed"

    # Confirm again (idempotent repeat)
    confirm_res_dup = inventory_client.post(f"/reservations/{order_id}/confirm")
    assert confirm_res_dup.status_code == 200

    # Active reservations set must now be cleared
    active_after = fake_redis.smembers(f"inventory:active_reservations:{pk}")
    assert order_id not in active_after

    # 6. Verify invariant on catalog GET
    detail_res = inventory_client.get(f"/inventory/product/{pk}")
    assert detail_res.status_code == 200
    detail = detail_res.json()
    assert detail["quantity"] == 6
    assert detail["initial_quantity"] == 10
    assert detail["confirmed_sold_units"] == 4
    # Invariant: 10 == 6 (available) + 0 (active) + 4 (confirmed)
    assert detail["initial_quantity"] == detail["quantity"] + len(active_after) + detail["confirmed_sold_units"]


def test_reservation_release_restores_stock(inventory_client: TestClient, fake_redis):
    """
    Unit test verifying:
    1. Stock deduction on reservation.
    2. Stock restoration on release.
    3. Idempotent release (calling release twice does not double-restore stock).
    """
    create_res = inventory_client.post(
        "/inventory/product",
        json={"name": "Restoration Item", "price": 40.00, "quantity": 10},
    )
    pk = create_res.json()["pk"]
    order_id = str(uuid.uuid4())

    # Reserve 3 units -> stock becomes 7
    res = inventory_client.post(
        "/reservations",
        json={"order_id": order_id, "product_id": pk, "quantity": 3, "ttl_seconds": 300},
    )
    assert res.status_code == 200
    assert res.json()["remaining_stock"] == 7

    # Release reservation -> stock restored to 10
    rel1 = inventory_client.post(
        f"/reservations/{order_id}/release",
        json={"reason": "Test Release"},
    )
    assert rel1.status_code == 200
    assert rel1.json()["status"] == "released"
    assert rel1.json()["restored_stock"] == 3

    # Check restored stock in catalog
    detail1 = inventory_client.get(f"/inventory/product/{pk}").json()
    assert detail1["quantity"] == 10

    # Release again (must be idempotent: stock stays 10, not 13)
    rel2 = inventory_client.post(f"/reservations/{order_id}/release")
    assert rel2.status_code == 200

    detail2 = inventory_client.get(f"/inventory/product/{pk}").json()
    assert detail2["quantity"] == 10


def test_reservation_validation_errors(inventory_client: TestClient):
    """
    Unit test verifying:
    1. Rejection of negative quantity (HTTP 422).
    2. Rejection of zero quantity (HTTP 422).
    3. Rejection of malformed order_id (HTTP 422).
    4. Rejection of non-existent product (HTTP 404).
    """
    valid_order = str(uuid.uuid4())

    # Negative quantity
    r_neg = inventory_client.post(
        "/reservations",
        json={"order_id": valid_order, "product_id": "any_pk", "quantity": -3},
    )
    assert r_neg.status_code == 422

    # Zero quantity
    r_zero = inventory_client.post(
        "/reservations",
        json={"order_id": valid_order, "product_id": "any_pk", "quantity": 0},
    )
    assert r_zero.status_code == 422

    # Malformed UUID order_id
    r_bad_uuid = inventory_client.post(
        "/reservations",
        json={"order_id": "not-a-uuid", "product_id": "any_pk", "quantity": 1},
    )
    assert r_bad_uuid.status_code == 422

    # Non-existent product
    r_404 = inventory_client.post(
        "/reservations",
        json={"order_id": valid_order, "product_id": "non_existent_pk_123", "quantity": 1},
    )
    assert r_404.status_code == 404
