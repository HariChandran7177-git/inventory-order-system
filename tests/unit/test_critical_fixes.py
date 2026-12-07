"""Regression tests for the critical fixes: fee consistency, token replay, order tampering,
post-commit event failures, client-chosen payment outcome, reservation TTL, guarded product delete,
and reconciliation report de-duplication."""
from unittest.mock import patch
import uuid

import pytest
from fastapi.testclient import TestClient

from payment.app.models.models import Payment, ReconciliationReport
from payment.app.services.checkout import price_breakdown


def _product(inventory_client: TestClient, price: float, quantity: int = 50) -> dict:
    return inventory_client.post("/inventory/product", json={"name": "Item", "price": price, "quantity": quantity}).json()


def _token(client: TestClient, pk: str, qty: int, price: float) -> dict:
    check = client.post("/checkout/validate", json={"product_id": pk, "quantity": qty, "displayed_price": price}).json()
    assert check["status"] == "valid", check
    return check


def _payments(mock_session) -> list[Payment]:
    return [v for v in mock_session.orders.values() if isinstance(v, Payment)]


def test_price_breakdown_is_half_up_per_unit():
    assert price_breakdown(1.00, 10) == (1.0, 0.02, 10.2)
    assert price_breakdown(0.50, 1) == (0.5, 0.01, 0.51)
    assert price_breakdown(19.99, 1) == (19.99, 0.3, 20.29)


@pytest.mark.parametrize("price, qty", [(1.00, 10), (4.99, 7), (12.50, 4), (0.05, 10), (19.99, 3)])
def test_quoted_total_equals_charged_total(integrated_client, inventory_client, price, qty):
    """Stage 1 quote, cart review and the Stage 2 charge used three different roundings; they must agree."""
    pk = _product(inventory_client, price)["pk"]
    cart = integrated_client.post("/orders/validate", json={"items": [
        {"product_id": pk, "order_quantity": qty, "client_price": price}]}).json()
    check = _token(integrated_client, pk, qty, price)
    order = integrated_client.post("/orders/", json={"validation_token": check["token"]}).json()

    assert order["status"] == "CONFIRMED"
    assert check["updated_total"] == cart["updated_total"] == order["total"]
    assert check["updated_platform_fee"] == cart["updated_platform_fee"]


def test_replayed_token_returns_same_order_without_second_charge(integrated_client, inventory_client, mock_session):
    pk = _product(inventory_client, 10.0, quantity=5)["pk"]
    token = _token(integrated_client, pk, 2, 10.0)["token"]

    first = integrated_client.post("/orders/", json={"validation_token": token}).json()
    second = integrated_client.post("/orders/", json={"validation_token": token}).json()

    assert first["order_id"] == second["order_id"]
    assert inventory_client.get(f"/inventory/product/{pk}").json()["quantity"] == 3  # reserved once
    assert len(_payments(mock_session)) == 1


def test_order_update_rejects_non_status_fields(integrated_client, inventory_client):
    pk = _product(inventory_client, 10.0)["pk"]
    order = integrated_client.post("/orders/", json={"validation_token": _token(integrated_client, pk, 1, 10.0)["token"]}).json()
    res = integrated_client.put(f"/orders/{order['order_id']}", json={"total": 0.01, "status": "CONFIRMED"})
    assert res.status_code == 422


def test_stream_failure_after_commit_still_returns_order_and_payment(integrated_client, inventory_client, mock_session):
    pk = _product(inventory_client, 10.0)["pk"]
    token = _token(integrated_client, pk, 1, 10.0)["token"]
    with patch("payment.app.services.order.emit_order_confirmed", side_effect=ConnectionError("redis down")):
        res = integrated_client.post("/orders/", json={"validation_token": token})

    assert res.status_code == 200
    assert res.json()["status"] == "CONFIRMED"
    payments = _payments(mock_session)
    assert len(payments) == 1 and payments[0].provider_tx_id.startswith("tx_")


def test_charged_but_unconfirmed_order_keeps_gateway_tx_id(integrated_client, inventory_client, mock_session):
    pk = _product(inventory_client, 10.0)["pk"]
    token = _token(integrated_client, pk, 1, 10.0)["token"]
    with patch("inventory.app.services.reservation.ReservationManager.confirm_reservation",
               side_effect=__import__("fastapi").HTTPException(status_code=404, detail="expired")):
        order = integrated_client.post("/orders/", json={"validation_token": token}).json()

    assert order["status"] == "FAILED"
    assert _payments(mock_session)[0].provider_tx_id.startswith("tx_")


def test_client_cannot_choose_gateway_outcome_by_default(integrated_client, inventory_client, monkeypatch):
    monkeypatch.setenv("ALLOW_CLIENT_GATEWAY_SIMULATION", "false")
    pk = _product(inventory_client, 10.0)["pk"]
    token = _token(integrated_client, pk, 1, 10.0)["token"]
    order = integrated_client.post("/orders/", json={
        "validation_token": token, "mock_gateway": {"simulate": "failure", "delay_ms": 0}}).json()
    assert order["status"] == "CONFIRMED"


def test_gateway_delay_is_bounded(integrated_client, inventory_client):
    pk = _product(inventory_client, 10.0)["pk"]
    token = _token(integrated_client, pk, 1, 10.0)["token"]
    res = integrated_client.post("/orders/", json={
        "validation_token": token, "mock_gateway": {"simulate": "success", "delay_ms": 10_000_000}})
    assert res.status_code == 422


def test_active_reservation_key_has_no_ttl(inventory_client, fake_redis):
    """A key TTL on an active reservation would drop its held units for good if the reaper was down."""
    pk = _product(inventory_client, 10.0)["pk"]
    order_id = str(uuid.uuid4())
    assert inventory_client.post("/reservations", json={"order_id": order_id, "product_id": pk, "quantity": 1}).status_code == 200
    assert fake_redis.ttl(f"reservation:{order_id}") == -1

    inventory_client.post(f"/reservations/{order_id}/release")
    assert fake_redis.ttl(f"reservation:{order_id}") > 0  # finished reservations still get retention


def test_delete_product_with_active_reservation_is_refused(inventory_client):
    pk = _product(inventory_client, 10.0)["pk"]
    order_id = str(uuid.uuid4())
    inventory_client.post("/reservations", json={"order_id": order_id, "product_id": pk, "quantity": 1})

    assert inventory_client.delete(f"/inventory/product/{pk}").status_code == 409
    inventory_client.post(f"/reservations/{order_id}/release")
    assert inventory_client.delete(f"/inventory/product/{pk}").status_code == 200


def test_reconciliation_does_not_duplicate_open_reports(integrated_client, inventory_client, fake_redis, mock_session):
    pk = _product(inventory_client, 10.0, quantity=10)["pk"]
    fake_redis.hset(f"inventory_order_system:inventory.Product:{pk}", "quantity", "7")

    for _ in range(3):
        assert integrated_client.post("/reconciliation/run").json()["status"] == "discrepancies_found"

    reports = [v for v in mock_session.orders.values() if isinstance(v, ReconciliationReport)]
    assert len(reports) == 1
