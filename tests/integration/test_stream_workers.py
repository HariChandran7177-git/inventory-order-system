import time
import uuid
from unittest.mock import patch

from fastapi.testclient import TestClient
import pytest

from inventory.app.models.models import Product
from inventory.app.services.reservation import reservation_manager
from inventory.app.workers.consumer import init_consumer_group, process_order_failed_message
from payment.app.models.models import Order
from payment.app.workers.consumer import (
    init_consumer_group as init_payment_group,
    process_reservation_released_message,
)
from tests.conftest import MockAsyncSession


def _product(quantity: int) -> Product:
    prod = Product(name="Worker Test Item", price=10.0, quantity=quantity, initial_quantity=quantity)
    prod.save()
    return prod


def _order(order_id: str, status: str) -> Order:
    return Order(order_id=order_id, product_id="p", price=10.0, fee_per_unit=0.15, total=10.15, order_quantity=1, status=status)


class _SessionContext:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *args):
        pass


@pytest.mark.asyncio
async def test_inventory_worker_order_failed_releases_reservation(fake_redis):
    """
    Safety net: payment's release call never arrived, so the reservation still holds stock.
    The order_failed event makes the inventory worker release it, and the message is acked.
    """
    prod = _product(10)
    order_id = str(uuid.uuid4())
    await reservation_manager.reserve_stock(order_id, prod.pk, 4)
    assert int(fake_redis.hget(prod.key(), "quantity")) == 6

    init_consumer_group(fake_redis, "order_failed", "inventory_group")
    msg_id = fake_redis.xadd("order_failed", {"order_id": order_id, "product_id": prod.pk, "quantity": "4", "reason": "x"})
    fake_redis.xreadgroup("inventory_group", "c1", {"order_failed": ">"})

    await process_order_failed_message(fake_redis, "order_failed", "inventory_group", msg_id, {"order_id": order_id, "reason": "x"})

    assert int(fake_redis.hget(prod.key(), "quantity")) == 10
    assert fake_redis.xpending("order_failed", "inventory_group")["pending"] == 0


@pytest.mark.asyncio
async def test_inventory_worker_order_failed_without_reservation_is_acked(fake_redis):
    """
    The order failed before anything was reserved: there is nothing to release, and retrying
    cannot change that, so the message is acknowledged instead of looping in the PEL.
    """
    init_consumer_group(fake_redis, "order_failed", "inventory_group")
    order_id = str(uuid.uuid4())
    msg_id = fake_redis.xadd("order_failed", {"order_id": order_id})
    fake_redis.xreadgroup("inventory_group", "c1", {"order_failed": ">"})

    await process_order_failed_message(fake_redis, "order_failed", "inventory_group", msg_id, {"order_id": order_id})

    assert fake_redis.xpending("order_failed", "inventory_group")["pending"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("start, end", [("RESERVED", "EXPIRED"), ("PENDING", "EXPIRED"), ("CONFIRMED", "CONFIRMED"), ("FAILED", "FAILED")])
async def test_payment_worker_reservation_released_expires_only_in_flight_orders(fake_redis, mock_session: MockAsyncSession, start, end):
    """
    reservation_released for an order still in flight -> EXPIRED. Finished orders keep their status.
    """
    order_id = str(uuid.uuid4())
    mock_session.orders[order_id] = _order(order_id, start)
    init_payment_group(fake_redis, "reservation_released", "payment_group")
    msg_id = fake_redis.xadd("reservation_released", {"order_id": order_id, "reason": "expired"})
    fake_redis.xreadgroup("payment_group", "c1", {"reservation_released": ">"})

    with patch("payment.app.workers.consumer.AsyncSession", return_value=_SessionContext(mock_session)):
        await process_reservation_released_message(
            fake_redis, "reservation_released", "payment_group", msg_id, {"order_id": order_id, "reason": "expired"}
        )

    assert mock_session.orders[order_id].status == end
    assert fake_redis.xpending("reservation_released", "payment_group")["pending"] == 0


def test_expire_endpoint_releases_only_overdue_reservations(inventory_client: TestClient, fake_redis):
    """
    The reaper: an abandoned reservation past its deadline goes back on sale and emits
    reservation_released; a reservation still inside its window is untouched.
    """
    prod = inventory_client.post("/inventory/product", json={"name": "Cart Item", "price": 5.0, "quantity": 10}).json()
    overdue, live = str(uuid.uuid4()), str(uuid.uuid4())
    for order_id in (overdue, live):
        assert inventory_client.post(
            "/reservations", json={"order_id": order_id, "product_id": prod["pk"], "quantity": 2, "ttl_seconds": 300}
        ).status_code == 200
    fake_redis.hset(f"reservation:{overdue}", "expires_at", str(int(time.time()) - 1))

    res = inventory_client.post("/reservations/expire").json()

    assert res["released"] == [overdue]
    assert inventory_client.get(f"/inventory/product/{prod['pk']}").json()["quantity"] == 8
    assert fake_redis.hget(f"reservation:{live}", "status") == "RESERVED"
    events = [f for _, f in fake_redis.xrange("reservation_released")]
    assert [e["order_id"] for e in events] == [overdue] and events[0]["reason"] == "expired"


def test_audit_endpoint_reports_invariant_per_product(inventory_client: TestClient, fake_redis):
    """
    GET /reservations/audit: expected = initial - sold - reserved. Untouched stock matches;
    a direct Redis write that bypasses the Lua scripts shows up as a mismatch.
    """
    prod = inventory_client.post("/inventory/product", json={"name": "Audited", "price": 5.0, "quantity": 10}).json()
    order_id = str(uuid.uuid4())
    inventory_client.post("/reservations", json={"order_id": order_id, "product_id": prod["pk"], "quantity": 3})

    row = lambda: next(p for p in inventory_client.get("/reservations/audit").json()["products"] if p["product_id"] == prod["pk"])
    assert row() == {"product_id": prod["pk"], "expected": 7, "actual": 7}

    fake_redis.hset(f"inventory_order_system:inventory.Product:{prod['pk']}", "quantity", "5")
    assert row() == {"product_id": prod["pk"], "expected": 7, "actual": 5}
