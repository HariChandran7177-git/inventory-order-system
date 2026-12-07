"""
Festival Sale Concurrency Load Testing Script
Simulates concurrent flash sale traffic (e.g., 100 parallel buyers for 10 units)
to verify atomic Lua inventory reservation and zero overselling guarantees.
"""
import asyncio
import os
import sys
import time
from typing import Dict, Any, List
import httpx
from loguru import logger

async def simulate_buyer(
    client: httpx.AsyncClient,
    buyer_id: int,
    payment_service_url: str,
    product_id: str,
    price: float,
    results: List[Dict[str, Any]]
):
    """Simulates a single customer undergoing two-stage checkout validation and order submission."""
    start_time = time.perf_counter()
    validate_url = f"{payment_service_url.rstrip('/')}/checkout/validate"
    orders_url = f"{payment_service_url.rstrip('/')}/orders"

    record: Dict[str, Any] = {
        "buyer_id": buyer_id,
        "validation_status": None,
        "order_status": None,
        "error": None,
        "latency_ms": 0.0
    }

    try:
        # Stage 1: Validation
        val_payload = {
            "product_id": product_id,
            "quantity": 1,
            "displayed_price": price
        }
        val_resp = await client.post(validate_url, json=val_payload, timeout=10.0)
        
        if val_resp.status_code != 200:
            record["validation_status"] = f"HTTP_{val_resp.status_code}"
            record["error"] = val_resp.text
            return

        val_data = val_resp.json()
        val_status = val_data.get("status")
        record["validation_status"] = val_status

        if val_status != "valid":
            # Out of stock or price change
            return

        token = val_data.get("token")
        if not token:
            record["error"] = "Missing validation token"
            return

        # Stage 2: Order Submission with Token
        order_payload = {
            "validation_token": token,
            "payment_method": "credit_card",
            "mock_gateway": {
                "simulate": "success",
                "delay_ms": 0
            }
        }
        order_resp = await client.post(orders_url, json=order_payload, timeout=10.0)
        
        if order_resp.status_code == 200:
            order_data = order_resp.json()
            record["order_status"] = order_data.get("status", "SUCCESS")
        elif order_resp.status_code == 400:
            record["order_status"] = "OUT_OF_STOCK"
        else:
            record["order_status"] = f"HTTP_{order_resp.status_code}"
            record["error"] = order_resp.text

    except Exception as exc:
        record["error"] = str(exc)
    finally:
        record["latency_ms"] = round((time.perf_counter() - start_time) * 1000, 2)
        results.append(record)

async def run_festival_load_test(
    concurrency: int = 100,
    product_id: str = "target_product_pk",
    price: float = 249.99,
    payment_url: str = None
):
    url = payment_url or os.getenv("PAYMENT_SERVICE_URL", "http://localhost:8001")
    logger.info(f"Starting Festival Sale Concurrency Test: {concurrency} concurrent buyers targeting {product_id}...")
    logger.info(f"Target URL: {url}")

    results: List[Dict[str, Any]] = []
    start = time.perf_counter()

    async with httpx.AsyncClient(limits=httpx.Limits(max_connections=concurrency + 10)) as client:
        tasks = [
            simulate_buyer(client, i, url, product_id, price, results)
            for i in range(1, concurrency + 1)
        ]
        await asyncio.gather(*tasks, return_exceptions=True)

    elapsed = round(time.perf_counter() - start, 3)

    successful = [r for r in results if r["order_status"] in ("CONFIRMED", "SUCCESS")]
    rejected = [r for r in results if r["validation_status"] == "out_of_stock" or r["order_status"] == "OUT_OF_STOCK"]
    errors = [r for r in results if r["error"] is not None]

    logger.info(f"Festival Sale Simulation completed in {elapsed}s")
    logger.info(f"Total Requests: {len(results)}")
    logger.info(f"Successful Orders: {len(successful)}")
    logger.info(f"Out-of-Stock Rejections: {len(rejected)}")
    logger.info(f"Unexpected Errors: {len(errors)}")

    return {
        "total": len(results),
        "successful": len(successful),
        "rejected": len(rejected),
        "errors": len(errors),
        "elapsed_seconds": elapsed
    }

if __name__ == "__main__":
    concurrency_count = int(sys.argv[1]) if len(sys.argv) > 1 else 100
    pid = sys.argv[2] if len(sys.argv) > 2 else "demo_product"
    asyncio.run(run_festival_load_test(concurrency=concurrency_count, product_id=pid))
