from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx

from tests.conftest import place_order


def _validate(client: TestClient, pk: str, quantity: int, price: float):
    return client.post("/checkout/validate", json={"product_id": pk, "quantity": quantity, "displayed_price": price})


def test_stock_validation_order_less_than_stock(integrated_client: TestClient, inventory_client: TestClient):
    """
    Tier 1: Ordering less than the stock confirms the order and deducts exactly that quantity.
    """
    prod = inventory_client.post("/inventory/product", json={"name": "SSD", "price": 99.0, "quantity": 10}).json()
    res = place_order(integrated_client, prod["pk"], 5, 99.0)
    assert res.status_code == 200
    assert res.json()["status"] == "CONFIRMED"
    assert inventory_client.get(f"/inventory/product/{prod['pk']}").json()["quantity"] == 5


def test_stock_validation_order_equal_to_stock(integrated_client: TestClient, inventory_client: TestClient):
    """
    Tier 1: Ordering exactly the remaining stock succeeds and leaves zero.
    """
    prod = inventory_client.post("/inventory/product", json={"name": "RAM", "price": 45.0, "quantity": 7}).json()
    res = place_order(integrated_client, prod["pk"], 7, 45.0)
    assert res.status_code == 200
    assert res.json()["order_quantity"] == 7
    assert inventory_client.get(f"/inventory/product/{prod['pk']}").json()["quantity"] == 0


def test_stock_validation_order_exceeds_stock_is_out_of_stock(integrated_client: TestClient, inventory_client: TestClient):
    """
    Tier 1: Requesting more than the stock reports out_of_stock with the real available quantity, and no token.
    """
    prod = inventory_client.post("/inventory/product", json={"name": "GPU", "price": 799.0, "quantity": 2}).json()
    res = _validate(integrated_client, prod["pk"], 5, 799.0)
    assert res.status_code == 200
    assert res.json()["status"] == "out_of_stock"
    assert res.json()["available_quantity"] == 2
    assert res.json()["token"] is None


def test_stock_validation_zero_stock_is_out_of_stock(integrated_client: TestClient, inventory_client: TestClient):
    """
    Tier 1: A sold-out product cannot be checked out.
    """
    prod = inventory_client.post("/inventory/product", json={"name": "Sold Out Item", "price": 20.0, "quantity": 0}).json()
    res = _validate(integrated_client, prod["pk"], 1, 20.0)
    assert res.json()["status"] == "out_of_stock"


def test_stock_validation_missing_product_is_out_of_stock(integrated_client: TestClient):
    """
    Tier 1: An unknown product reports out_of_stock with zero available.
    """
    res = _validate(integrated_client, "non_existent_id_xyz", 1, 10.0)
    assert res.status_code == 200
    assert res.json()["status"] == "out_of_stock"
    assert res.json()["available_quantity"] == 0


def test_stock_validation_inventory_down_returns_502(payment_client: TestClient):
    """
    Tier 1: Payment API returns HTTP 502 when the Inventory service is unreachable.
    """
    with patch.object(httpx.AsyncClient, "get", side_effect=httpx.RequestError("Connection refused")):
        res = _validate(payment_client, "any_id", 1, 10.0)
        assert res.status_code == 502
        assert "Unable to connect to inventory service" in res.json()["detail"]


def test_last_unit_two_valid_tokens_only_one_order_wins(integrated_client: TestClient, inventory_client: TestClient):
    """
    Tier 1 (overselling): two buyers both pass validation for the last unit. A token is not a
    reservation, so the atomic reserve.lua decides: one order is CONFIRMED, the other is rejected,
    and stock never goes negative. The old token-less order path sold both.
    """
    prod = inventory_client.post("/inventory/product", json={"name": "Last One", "price": 30.0, "quantity": 1}).json()
    token_a = _validate(integrated_client, prod["pk"], 1, 30.0).json()["token"]
    token_b = _validate(integrated_client, prod["pk"], 1, 30.0).json()["token"]

    first = integrated_client.post("/orders/", json={"validation_token": token_a})
    second = integrated_client.post("/orders/", json={"validation_token": token_b})

    assert first.status_code == 200 and first.json()["status"] == "CONFIRMED"
    assert second.status_code == 400
    assert inventory_client.get(f"/inventory/product/{prod['pk']}").json()["quantity"] == 0
