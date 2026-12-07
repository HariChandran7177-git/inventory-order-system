"""
Inventory stream worker: the safety net for the order saga.

Payment releases a reservation synchronously when an order fails. If that HTTP call never
reached Inventory (network blip, crash), the reservation would hold stock until it expires.
This worker consumes 'order_failed' and releases the reservation again. release.lua is
idempotent, so a reservation that was already released is a no-op.
"""
import asyncio
import time
import os

import redis
from fastapi import HTTPException
from fastapi_cache import FastAPICache
from fastapi_cache.backends.redis import RedisBackend
from loguru import logger

from inventory.app.db.redis import CustomJsonCoder, get_redis_cache_client, get_redis_om_client
from inventory.app.models.models import Product
from inventory.app.services.reservation import reservation_manager

STREAM_KEY = os.getenv("INVENTORY_STREAM_KEY", "order_failed")
CONSUMER_GROUP = os.getenv("INVENTORY_CONSUMER_GROUP", "inventory_group")
CONSUMER_NAME = os.getenv("INVENTORY_CONSUMER_NAME", "inventory_consumer_1")
PEL_RECOVERY_INTERVAL_SECONDS = 60


def init_consumer_group(client: redis.client.Redis, key: str, group: str) -> None:
    """
    Initializes consumer group for Redis stream if it doesn't already exist.
    """
    try:
        client.xgroup_create(key, group, id="0", mkstream=True)
        logger.info(f"Consumer group '{group}' created for stream '{key}'.")
    except redis.exceptions.ResponseError as e:
        if "BUSYGROUP" in str(e):
            logger.info(f"Consumer group '{group}' already exists for stream '{key}'.")
        else:
            logger.warning(f"Unexpected Redis ResponseError during group creation: {e}")
    except Exception as e:
        logger.warning(f"Failed to create consumer group '{group}': {e}")


async def process_order_failed_message(
    redis_stream_client: redis.client.Redis,
    key: str,
    group: str,
    message_id: str,
    obj: dict,
) -> None:
    """
    Releases the failed order's reservation, then acknowledges the message.
    Unexpected errors (e.g. Redis down) leave the message unacknowledged in the PEL for retry.
    """
    order_id = obj.get("order_id")
    try:
        try:
            await reservation_manager.release_reservation(order_id, reason=obj.get("reason") or "order_failed")
            logger.success(f"Released reservation for failed order {order_id}")
        except HTTPException as exc:
            # 404: reservation never created (reserve itself failed). 400: already confirmed.
            # Retrying cannot change either outcome, so acknowledge.
            logger.info(f"No release needed for failed order {order_id}: {exc.detail}")

        await asyncio.to_thread(redis_stream_client.xack, key, group, message_id)
    except Exception as item_err:
        logger.exception(f"Error processing order_failed message {message_id}: {item_err}")


async def recover_pel_inventory(
    redis_stream_client: redis.client.Redis,
    key: str,
    group: str,
    consumer: str,
    min_idle_time: int = 60000,
) -> None:
    """
    Recover unacknowledged messages from the Pending Entries List (PEL) on startup.
    Uses xautoclaim to claim and process messages idle for longer than min_idle_time ms.
    """
    logger.info(f"Checking for pending entries (PEL recovery) on stream '{key}' for group '{group}'...")
    start_id = "0-0"
    try:
        while True:
            claim_result = await asyncio.to_thread(
                redis_stream_client.xautoclaim,
                key,
                group,
                consumer,
                min_idle_time=min_idle_time,
                start_id=start_id,
                count=50,
            )
            if not claim_result:
                break

            next_start_id = claim_result[0]
            messages = claim_result[1]

            if not messages:
                break

            logger.info(f"PEL recovery: claimed {len(messages)} pending message(s) from stream '{key}'.")
            for message_id, obj in messages:
                if obj:
                    await process_order_failed_message(redis_stream_client, key, group, message_id, obj)

            if next_start_id == "0-0" or next_start_id == start_id or not next_start_id:
                break
            start_id = next_start_id
    except Exception as e:
        logger.warning(f"PEL recovery check encountered: {e}")


async def consume_order_failed(
    redis_stream_client: redis.client.Redis,
    key: str = STREAM_KEY,
    group: str = CONSUMER_GROUP,
    consumer: str = CONSUMER_NAME,
    block_: int = 3000,
):
    """
    Continuously listens to the 'order_failed' stream.
    Non-blocking event loop execution using asyncio.to_thread for synchronous Redis calls.
    """
    init_consumer_group(redis_stream_client, key, group)
    await recover_pel_inventory(redis_stream_client, key, group, consumer)
    last_recovery = time.monotonic()

    while True:
        # A message whose processing failed stays pending; reclaim it on a timer, not only at startup.
        if time.monotonic() - last_recovery >= PEL_RECOVERY_INTERVAL_SECONDS:
            await recover_pel_inventory(redis_stream_client, key, group, consumer)
            last_recovery = time.monotonic()
        try:
            messages = await asyncio.to_thread(
                redis_stream_client.xreadgroup,
                group,
                consumer,
                {key: ">"},
                count=10,
                block=block_,
            )

            if messages:
                for stream_name, message_list in messages:
                    for message_id, obj in message_list:
                        await process_order_failed_message(redis_stream_client, key, group, message_id, obj)

        except Exception as e:
            logger.exception(f"Error consuming Redis stream: {e}")

        await asyncio.sleep(1)  # Prevent busy-waiting


async def consume():
    redis_client = get_redis_om_client()
    Product.set_meta_attr(redis_client, global_key_prefix="inventory_order_system", model_key_prefix="inventory.Product")
    reservation_manager.set_redis(redis_client)
    FastAPICache.init(RedisBackend(get_redis_cache_client()), prefix="fastapi-cache", coder=CustomJsonCoder)

    await consume_order_failed(redis_client, STREAM_KEY, CONSUMER_GROUP)


if __name__ == "__main__":
    asyncio.run(consume())
