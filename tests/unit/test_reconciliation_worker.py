import importlib.util
from pathlib import Path

import httpx

_spec = importlib.util.spec_from_file_location(
    "reconciliation_worker", Path(__file__).resolve().parents[2] / "workers" / "reconciliation-worker" / "worker.py"
)
worker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(worker)


def test_cycle_runs_expire_then_reconciliation():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        body = {"released": [], "count": 0} if request.url.path.endswith("/expire") else {"status": "clean", "discrepancies": []}
        return httpx.Response(200, json=body)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        worker.run_cycle(client)

    assert calls == ["/reservations/expire", "/reconciliation/run"]


def test_cycle_failing_expire_still_runs_reconciliation():
    """Inventory being down must not stop the audit (and the audit failing must not crash the loop)."""
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(503) if request.url.path.endswith("/expire") else httpx.Response(502)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        worker.run_cycle(client)  # must not raise

    assert calls == ["/reservations/expire", "/reconciliation/run"]
