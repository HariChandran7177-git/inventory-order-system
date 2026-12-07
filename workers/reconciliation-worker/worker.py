"""
Reconciliation worker: the scheduler for the two periodic integrity jobs.

Every RECONCILIATION_INTERVAL_SECONDS it:
1. POST {inventory}/reservations/expire  -> releases reservations past their checkout deadline
   (each release emits 'reservation_released'; the payment worker marks those orders EXPIRED).
2. POST {payment}/reconciliation/run     -> checks stock vs reservations vs orders, stores reports,
   and alerts on 'reconciliation_alerts'.

It holds no data and calls the services over HTTP, so each service stays the only owner of its store.
"""
import os
import time

import httpx
from loguru import logger

INVENTORY_URL = os.getenv("INVENTORY_SERVICE_URL", "http://localhost:8000").rstrip("/")
PAYMENT_URL = os.getenv("PAYMENT_SERVICE_URL", "http://localhost:8001").rstrip("/")
INTERVAL = int(os.getenv("RECONCILIATION_INTERVAL_SECONDS", "30"))


def run_cycle(client: httpx.Client) -> None:
    """One tick. Each job is isolated: a failing expire must not skip the audit, and vice versa."""
    for name, url in (
        ("expire", f"{INVENTORY_URL}/reservations/expire"),
        ("reconciliation", f"{PAYMENT_URL}/reconciliation/run"),
    ):
        try:
            res = client.post(url)
            res.raise_for_status()
            body = res.json()
            if name == "expire" and body.get("count"):
                logger.info(f"Expired {body['count']} stale reservation(s): {body['released']}")
            elif name == "reconciliation" and body.get("status") != "clean":
                logger.warning(f"Reconciliation found {len(body.get('discrepancies', []))} discrepancy(ies)")
        except Exception as exc:
            logger.error(f"{name} job failed: {exc}")


def main() -> None:
    logger.info(f"Reconciliation worker started: every {INTERVAL}s, inventory={INVENTORY_URL}, payment={PAYMENT_URL}")
    with httpx.Client(timeout=30.0) as client:
        while True:
            run_cycle(client)
            time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
