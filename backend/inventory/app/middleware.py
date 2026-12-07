import contextvars
import json
import re
import sys
import time
import uuid
from typing import Optional

from loguru import logger
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

# Context variables for correlation tracking
request_id_ctx: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "request_id", default=None
)
order_id_ctx: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "order_id", default=None
)

# Regex to detect order_id in paths like /reservations/{uuid}/... or /orders/{uuid}/...
ORDER_ID_PATH_RE = re.compile(
    r"/(?:reservations|orders)/([0-9a-fA-F-]{36}|[0-9a-zA-Z_-]+)"
)


class CorrelationLoggingMiddleware(BaseHTTPMiddleware):
    """
    ASGI middleware that ensures request correlation tracing across microservices.
    - Extracts or generates X-Request-ID
    - Extracts X-Order-ID from headers or URL path parameters
    - Propagates IDs into contextvars and response headers
    - Logs structured request lifecycle events
    """

    async def dispatch(self, request: Request, call_next) -> Response:
        # 1. Resolve or generate request_id
        req_id = request.headers.get("X-Request-ID")
        if not req_id or not req_id.strip():
            req_id = str(uuid.uuid4())
        req_token = request_id_ctx.set(req_id)

        # 2. Resolve order_id from header or URL path
        ord_id = request.headers.get("X-Order-ID")
        if not ord_id:
            match = ORDER_ID_PATH_RE.search(request.url.path)
            if match:
                ord_id = match.group(1)
        ord_token = order_id_ctx.set(ord_id if ord_id else None)

        start_time = time.perf_counter()

        logger.debug(
            f"--> {request.method} {request.url.path} (request_id={req_id}, order_id={ord_id})"
        )

        try:
            response = await call_next(request)
            duration_ms = (time.perf_counter() - start_time) * 1000.0

            # Inject correlation headers on outbound response
            response.headers["X-Request-ID"] = req_id
            if ord_id:
                response.headers["X-Order-ID"] = ord_id

            logger.info(
                f"<-- {request.method} {request.url.path} status={response.status_code} "
                f"duration={duration_ms:.2f}ms request_id={req_id} order_id={ord_id or '-'}"
            )
            return response
        except Exception as exc:
            duration_ms = (time.perf_counter() - start_time) * 1000.0
            logger.error(
                f"<-- {request.method} {request.url.path} EXCEPTION: {exc} "
                f"duration={duration_ms:.2f}ms request_id={req_id} order_id={ord_id or '-'}"
            )
            raise exc
        finally:
            request_id_ctx.reset(req_token)
            order_id_ctx.reset(ord_token)


def json_log_formatter(record):
    """
    Custom Loguru serializer producing production-grade structured JSON log entries.
    """
    log_record = {
        "timestamp": record["time"].isoformat(),
        "level": record["level"].name,
        "service": "inventory-service",
        "request_id": request_id_ctx.get() or record["extra"].get("request_id"),
        "order_id": order_id_ctx.get() or record["extra"].get("order_id"),
        "message": record["message"],
        "module": record["name"],
        "line": record["line"],
    }
    if record["exception"]:
        log_record["exception"] = record["exception"]
    return json.dumps(log_record) + "\n"
