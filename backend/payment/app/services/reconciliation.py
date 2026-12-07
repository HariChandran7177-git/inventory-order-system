"""
Post-peak reconciliation: do stock, reservations and orders still agree?

Inventory owns stock and reservations, so it computes the stock invariant itself
(GET /reservations/audit). Payment owns orders, so it adds the one check only it can make:
an active reservation whose order already FAILED or EXPIRED is holding stock for nothing.
"""
from fastapi import HTTPException
import httpx
from loguru import logger
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from payment.app.events.producer import emit_reconciliation_alert
from payment.app.models.models import ReconciliationReport
from payment.app.services.inventory_client import inventory_client
from payment.app.services.order import OrderService


async def run_reconciliation(session: AsyncSession) -> dict:
    try:
        async with inventory_client() as client:
            res = await client.get("/reservations/audit")
        res.raise_for_status()
    except httpx.HTTPError as exc:
        # Report the failure: an audit that silently checks nothing looks like a clean audit.
        logger.error(f"Reconciliation could not read the inventory audit: {exc}")
        raise HTTPException(status_code=502, detail="Inventory audit unavailable; reconciliation not run")
    audit = res.json()

    discrepancies = [
        {
            "product_id": p["product_id"],
            "type": "STOCK_MISMATCH",
            "expected": str(p["expected"]),
            "actual": str(p["actual"]),
        }
        for p in audit.get("products", [])
        if p["expected"] != p["actual"]
    ]

    for r in audit.get("active_reservations", []):
        order = await OrderService.get_order(r["order_id"], session)
        if order and (order.status or "").upper() in ("FAILED", "EXPIRED"):
            discrepancies.append({
                "product_id": r["product_id"],
                "order_id": r["order_id"],
                "type": "ORPHANED_RESERVATION",
                "expected": "released",
                "actual": "active",
            })

    for d in discrepancies:
        # The worker runs every 30 s: an unresolved discrepancy already on file is not reported again.
        already_open = (await session.exec(select(ReconciliationReport).where(
            ReconciliationReport.product_id == d["product_id"],
            ReconciliationReport.type == d["type"],
            ReconciliationReport.expected == d["expected"],
            ReconciliationReport.actual == d["actual"],
            ReconciliationReport.status == "DETECTED",
        ))).first()
        if already_open:
            continue
        session.add(ReconciliationReport(
            product_id=d["product_id"],
            type=d["type"],
            expected=d["expected"],
            actual=d["actual"],
            status="DETECTED",
        ))
        if d["type"] == "STOCK_MISMATCH":
            try:
                emit_reconciliation_alert(d["product_id"], d["type"], d["expected"], d["actual"])
            except Exception as exc:
                logger.error(f"Failed to publish reconciliation alert: {exc}")
    await session.commit()

    return {"status": "discrepancies_found" if discrepancies else "clean", "discrepancies": discrepancies}
