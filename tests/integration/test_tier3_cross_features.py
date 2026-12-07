import uuid

from fastapi.testclient import TestClient

from tests.conftest import place_order


def _new_product(inventory_client: TestClient, name: str, price: float, quantity: int) -> dict:
    return inventory_client.post("/inventory/product", json={"name": name, "price": price, "quantity": quantity}).json()


def _stock(inventory_client: TestClient, pk: str) -> int:
    return inventory_client.get(f"/inventory/product/{pk}").json()["quantity"]


def test_create_product_then_place_order_reduces_stock(integrated_client: TestClient, inventory_client: TestClient):
    """
    Tier 3: Create a product with 50 units, check out 10 through Payment -> stock is exactly 40
    immediately (reserve.lua + confirm.lua run inside the order request; no worker needed).
    """
    prod = _new_product(inventory_client, "Gaming Keyboard", 100.0, 50)

    order = place_order(integrated_client, prod["pk"], 10, 100.0)

    assert order.status_code == 200
    assert order.json()["status"] == "CONFIRMED"
    assert order.json()["order_quantity"] == 10
    assert _stock(inventory_client, prod["pk"]) == 40


def test_payment_failure_releases_reserved_stock(integrated_client: TestClient, inventory_client: TestClient):
    """
    Tier 3: Compensation. Payment declines after stock was reserved -> order FAILED and the
    reserved units go back on sale (release.lua).
    """
    prod = _new_product(inventory_client, "Limited Collector Item", 500.0, 5)
    check = integrated_client.post(
        "/checkout/validate", json={"product_id": prod["pk"], "quantity": 3, "displayed_price": 500.0}
    ).json()

    order = integrated_client.post(
        "/orders/", json={"validation_token": check["token"], "mock_gateway": {"simulate": "failure"}}
    )

    assert order.status_code == 200
    assert order.json()["status"] == "FAILED"
    assert _stock(inventory_client, prod["pk"]) == 5


def test_delete_product_blocks_subsequent_order_placement(integrated_client: TestClient, inventory_client: TestClient):
    """
    Tier 3: A deleted product reports out_of_stock at checkout, so no token (and no order) is possible.
    """
    prod = _new_product(inventory_client, "Temporary Item", 20.0, 15)
    assert inventory_client.delete(f"/inventory/product/{prod['pk']}").status_code == 200

    res = integrated_client.post(
        "/checkout/validate", json={"product_id": prod["pk"], "quantity": 1, "displayed_price": 20.0}
    )
    assert res.json()["status"] == "out_of_stock"
    assert res.json()["token"] is None


def test_update_product_price_propagates_to_new_order_fees(integrated_client: TestClient, inventory_client: TestClient):
    """
    Tier 3: Price changed $10 -> $20 -> a new order uses $20, fee 1.5% ($0.30), total (20 + 0.30) * 2.
    """
    prod = _new_product(inventory_client, "Priced Item", 10.0, 30)
    assert inventory_client.put(f"/inventory/product/{prod['pk']}", json={"price": 20.0}).status_code == 200

    order = place_order(integrated_client, prod["pk"], 2, 20.0)

    data = order.json()
    assert data["price"] == 20.0
    assert data["fee_per_unit"] == 0.30
    assert data["total"] == 40.60


def test_cache_invalidation_after_product_update(inventory_client: TestClient):
    """
    Tier 3: GET (fills cache) -> PUT -> GET returns the new values.
    """
    prod = _new_product(inventory_client, "Cached Mouse", 29.99, 10)
    assert inventory_client.get(f"/inventory/product/{prod['pk']}").json()["name"] == "Cached Mouse"

    inventory_client.put(f"/inventory/product/{prod['pk']}", json={"name": "Updated Cached Mouse"})

    assert inventory_client.get(f"/inventory/product/{prod['pk']}").json()["name"] == "Updated Cached Mouse"


def test_admin_price_edit_does_not_undo_active_reservation(inventory_client: TestClient):
    """
    Tier 3 (regression): editing a product's price while a reservation holds stock must not
    write the old quantity back. It used to: product.save() rewrote every field.
    """
    prod = _new_product(inventory_client, "Hot Item", 40.0, 10)
    reserve = inventory_client.post(
        "/reservations", json={"order_id": str(uuid.uuid4()), "product_id": prod["pk"], "quantity": 4}
    )
    assert reserve.status_code == 200

    inventory_client.put(f"/inventory/product/{prod['pk']}", json={"price": 45.0})

    assert _stock(inventory_client, prod["pk"]) == 6


def test_admin_restock_keeps_reconciliation_clean(integrated_client: TestClient, inventory_client: TestClient):
    """
    Tier 3: setting quantity (restock) moves the reconciliation baseline with it, so a
    legitimate restock is not reported as a stock mismatch.
    """
    prod = _new_product(inventory_client, "Restocked Item", 12.0, 10)
    place_order(integrated_client, prod["pk"], 3, 12.0)  # 7 left, 3 sold

    inventory_client.put(f"/inventory/product/{prod['pk']}", json={"quantity": 20})

    report = integrated_client.post("/reconciliation/run").json()
    assert [d for d in report["discrepancies"] if d["product_id"] == prod["pk"]] == []
