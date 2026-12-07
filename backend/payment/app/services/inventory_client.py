"""
Single place that knows how Payment talks to the Inventory Service.
"""
import os

import httpx

INVENTORY_SERVICE_URL = os.getenv("INVENTORY_SERVICE_URL", "http://127.0.0.1:8000").rstrip("/")

# Built once: creating an SSL context loads the CA bundle, which costs milliseconds per call.
_SSL_CONTEXT = httpx.create_ssl_context()


def inventory_client(timeout: float = 10.0) -> httpx.AsyncClient:
    """
    Client for Inventory calls. retries=2 re-attempts only failed *connections*
    (the request never reached Inventory), so it is safe for non-idempotent POSTs too.
    shortcut: one client per call (no shared pool), keeps tests' in-process routing simple;
    move to an app-lifespan client if inventory call volume makes connection setup show up in latency.
    """
    return httpx.AsyncClient(
        base_url=INVENTORY_SERVICE_URL,
        timeout=timeout,
        transport=httpx.AsyncHTTPTransport(retries=2, verify=_SSL_CONTEXT),
    )
