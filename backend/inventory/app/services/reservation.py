import json
import time
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import HTTPException
from fastapi.responses import JSONResponse, Response
from loguru import logger

from inventory.app.models.models import Product
from inventory.app.services.utils import clear_cache_by_namespace, clear_cache_by_pk

LUA_DIR = Path(__file__).resolve().parent.parent / "lua"


class ReservationManager:
    """
    Manages Redis Lua script compilation, SHA caching, and execution
    for high-performance atomic stock reservations, confirmations, and releases.
    """

    def __init__(self, redis_client=None):
        self._redis = redis_client
        self._scripts: Dict[str, str] = {}
        self._shas: Dict[str, str] = {}
        self._load_scripts()

    @property
    def redis(self):
        if self._redis is not None:
            return self._redis
        try:
            return Product.db()
        except Exception:
            return None

    def set_redis(self, redis_client):
        self._redis = redis_client
        self._load_scripts()

    def _load_scripts(self):
        for name in ["reserve", "confirm", "release"]:
            lua_file = LUA_DIR / f"{name}.lua"
            if lua_file.exists():
                self._scripts[name] = lua_file.read_text(encoding="utf-8")

        if self._redis is not None:
            for name, content in self._scripts.items():
                try:
                    self._shas[name] = self._redis.script_load(content)
                except Exception as e:
                    logger.warning(f"Could not pre-load SHA for {name}.lua: {e}")

    def execute_lua(self, name: str, keys: list, args: list) -> Dict[str, Any]:
        r = self.redis
        if r is None:
            raise RuntimeError("Redis client is not available in ReservationManager")

        script = self._scripts.get(name)
        if not script:
            lua_file = LUA_DIR / f"{name}.lua"
            script = lua_file.read_text(encoding="utf-8")
            self._scripts[name] = script

        sha = self._shas.get(name)
        raw = None
        if sha:
            try:
                raw = r.evalsha(sha, len(keys), *keys, *args)
            except Exception as exc:
                if "NOSCRIPT" in str(exc) or "No matching script" in str(exc):
                    try:
                        sha = r.script_load(script)
                        self._shas[name] = sha
                        raw = r.evalsha(sha, len(keys), *keys, *args)
                    except Exception:
                        raw = r.eval(script, len(keys), *keys, *args)
                else:
                    raw = r.eval(script, len(keys), *keys, *args)
        else:
            try:
                sha = r.script_load(script)
                self._shas[name] = sha
                raw = r.evalsha(sha, len(keys), *keys, *args)
            except Exception:
                raw = r.eval(script, len(keys), *keys, *args)

        if isinstance(raw, (bytes, str)):
            return json.loads(raw)
        elif isinstance(raw, dict):
            return raw
        return {"raw": raw}

    def resolve_product_key(self, product_id: str) -> str:
        """Resolves primary Redis OM key or alternative convention."""
        r = self.redis
        try:
            om_key = Product.make_primary_key(product_id)
            if r.exists(om_key):
                return om_key
        except Exception:
            om_key = f"inventory_order_system:inventory.Product:{product_id}"
            if r.exists(om_key):
                return om_key

        candidates = [
            f"inventory_order_system:inventory.Product:{product_id}",
            f"inventory:product:{product_id}",
            f"product:{product_id}",
            str(product_id),
        ]
        for cand in candidates:
            if r.exists(cand):
                return cand

        return om_key

    def get_reservation_key(self, order_id: str) -> str:
        r = self.redis
        candidates = [
            f"reservation:{order_id}",
            f"inventory:reservation:{order_id}",
        ]
        if r is not None:
            for cand in candidates:
                if r.exists(cand):
                    return cand
        return f"reservation:{order_id}"

    def get_active_set_key(self, product_id: str) -> str:
        return f"inventory:active_reservations:{product_id}"

    def read_reservation(self, res_key: str) -> Dict[str, Any]:
        """Reads a reservation stored as a hash (Lua scripts) or a JSON string (older records)."""
        r = self.redis
        k_type = r.type(res_key)
        if isinstance(k_type, bytes):
            k_type = k_type.decode("utf-8")
        if k_type == "hash":
            return r.hgetall(res_key) or {}
        if k_type == "string":
            try:
                return json.loads(r.get(res_key)) or {}
            except Exception:
                return {}
        return {}

    def _active_reservations(self):
        """Yields (order_id, data) for every reservation still holding stock. SCAN, never KEYS: KEYS blocks Redis."""
        for res_key in self.redis.scan_iter(match="reservation:*", count=500):
            data = self.read_reservation(res_key)
            if data.get("status") in ("RESERVED", "active"):
                yield res_key.split(":", 1)[1], data

    def audit(self) -> Dict[str, Any]:
        """
        Checks the stock invariant for every product:
            quantity == initial_quantity - confirmed_sold_units - units held by active reservations
        Inventory owns this data, so other services audit through this method's endpoint, not Redis.
        """
        r = self.redis
        active = []
        held: Dict[str, int] = {}
        for order_id, data in self._active_reservations():
            pid, qty = str(data.get("product_id")), int(data.get("quantity") or 0)
            held[pid] = held.get(pid, 0) + qty
            active.append({
                "order_id": order_id,
                "product_id": pid,
                "quantity": qty,
                "expires_at": int(data.get("expires_at") or 0),
            })

        products = []
        for prod_key in r.scan_iter(match=Product.make_primary_key("*"), count=500):
            if r.type(prod_key) != "hash":
                continue
            quantity, initial, sold = r.hmget(prod_key, "quantity", "initial_quantity", "confirmed_sold_units")
            if quantity is None or initial is None:
                continue  # no baseline recorded: nothing to compare against
            pid = prod_key.rsplit(":", 1)[1]
            expected = int(initial) - int(sold or 0) - held.get(pid, 0)
            products.append({"product_id": pid, "expected": expected, "actual": int(quantity)})

        return {"products": products, "active_reservations": active}

    async def expire_stale(self, now: Optional[int] = None) -> list[str]:
        """Releases reservations past their checkout deadline so abandoned carts return stock."""
        now = now or int(time.time())
        expired = [oid for oid, data in self._active_reservations() if 0 < int(data.get("expires_at") or 0) < now]
        released = []
        for order_id in expired:
            try:
                await self.release_reservation(order_id, reason="expired")
                released.append(order_id)
            except HTTPException as exc:
                # Confirmed or released between the scan and now: release.lua refused, which is correct.
                logger.info(f"Skipped expiring reservation {order_id}: {exc.detail}")
        return released

    async def reserve_stock(
        self, order_id: str, product_id: str, quantity: int, ttl_seconds: int = 300
    ) -> Dict[str, Any] | Response:
        prod_key = self.resolve_product_key(product_id)
        res_key = self.get_reservation_key(order_id)
        active_key = self.get_active_set_key(product_id)
        now = int(time.time())

        result = self.execute_lua(
            "reserve",
            [prod_key, res_key, active_key],
            [order_id, product_id, quantity, ttl_seconds, now],
        )

        if result.get("status") == "error":
            err = result.get("error_code")
            if err == "PRODUCT_NOT_FOUND":
                raise HTTPException(status_code=404, detail="Product not found")
            elif err == "INSUFFICIENT_STOCK":
                return JSONResponse(
                    status_code=400,
                    content={
                        "detail": "Insufficient stock",
                        "available_stock": result.get("available_stock", 0),
                        "requested_quantity": quantity,
                    },
                )
            raise HTTPException(status_code=400, detail=result.get("detail", "Reservation failed"))

        # Invalidate catalog caches so immediate GET reads updated stock
        try:
            await clear_cache_by_pk(pk=product_id, namespace="inventory.product")
            await clear_cache_by_namespace(namespace="inventory.products")
        except Exception as e:
            logger.warning(f"Cache invalidation notice: {e}")

        return result

    async def confirm_reservation(self, order_id: str) -> Dict[str, Any]:
        res_key = self.get_reservation_key(order_id)
        r = self.redis

        if not r.exists(res_key):
            raise HTTPException(
                status_code=404, detail="Reservation not found or cannot be confirmed"
            )

        prod_id = self.read_reservation(res_key).get("product_id") or "unknown"

        prod_key = self.resolve_product_key(prod_id)
        active_key = self.get_active_set_key(prod_id)
        now = int(time.time())

        result = self.execute_lua("confirm", [prod_key, res_key, active_key], [order_id, now])

        if result.get("status") == "error":
            err = result.get("error_code")
            if err in ("RESERVATION_NOT_FOUND", "RESERVATION_EXPIRED"):
                raise HTTPException(
                    status_code=404,
                    detail="Reservation not found or cannot be confirmed",
                )
            raise HTTPException(status_code=400, detail=result.get("detail", "Confirmation failed"))

        return result

    async def release_reservation(
        self, order_id: str, reason: Optional[str] = None
    ) -> Dict[str, Any]:
        res_key = self.get_reservation_key(order_id)
        r = self.redis

        if not r.exists(res_key):
            raise HTTPException(
                status_code=404, detail="Reservation not found or already released"
            )

        prod_id = self.read_reservation(res_key).get("product_id") or "unknown"

        prod_key = self.resolve_product_key(prod_id)
        active_key = self.get_active_set_key(prod_id)

        result = self.execute_lua(
            "release", [prod_key, res_key, active_key], [order_id, reason or ""]
        )

        if result.get("status") == "error":
            err = result.get("error_code")
            if err == "RESERVATION_NOT_FOUND":
                raise HTTPException(
                    status_code=404, detail="Reservation not found or already released"
                )
            raise HTTPException(status_code=400, detail=result.get("detail", "Release failed"))

        # Invalidate catalog caches so immediate GET reads restored stock
        try:
            await clear_cache_by_pk(pk=prod_id, namespace="inventory.product")
            await clear_cache_by_namespace(namespace="inventory.products")
        except Exception as e:
            logger.warning(f"Cache invalidation notice: {e}")

        # Emit Redis Streams event 'reservation_released'
        try:
            stream_payload = {
                "order_id": str(order_id),
                "product_id": str(result.get("product_id") or prod_id),
                "quantity": str(result.get("restored_stock", 0)),
                "restored_stock": str(result.get("restored_stock", 0)),
                "reason": str(reason or ""),
                "timestamp": str(int(time.time())),
            }
            r.xadd("reservation_released", stream_payload)
            logger.info(f"Emitted 'reservation_released' event for order {order_id}")
        except Exception as e:
            logger.warning(f"Failed to emit reservation_released stream event: {e}")

        return result


# Singleton instance
reservation_manager = ReservationManager()
