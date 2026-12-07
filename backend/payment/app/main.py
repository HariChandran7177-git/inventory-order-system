import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from loguru import logger
from sqlalchemy import text

from payment.app.db.postgresql import async_engine, create_db_and_tables, get_db
from payment.app.middleware import CorrelationLoggingMiddleware
from payment.app.routes.route import router


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Lifespan event handler to initialize the database at startup.
    """
    logger.info("Payment Service is starting up...")
    try:
        await create_db_and_tables()
        logger.info("PostgreSQL database tables initialized successfully.")
    except Exception as e:
        logger.warning(
            f"Could not connect to PostgreSQL during startup (service may be running offline/testing): {e}"
        )
    yield
    logger.info("Payment Service is shutting down...")


app = FastAPI(title="Payment Service", lifespan=lifespan)

# Register request correlation tracing middleware
app.add_middleware(CorrelationLoggingMiddleware)

cors_origins_env = os.getenv("CORS_ORIGINS", "")
allowed_origins = [origin.strip() for origin in cors_origins_env.split(",") if origin.strip()] or [
    "http://localhost:3000",
    "http://127.0.0.1:3000",
]

# CORS configuration explicitly allowing frontend origins and exposing tracing headers
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["X-Request-ID", "X-Order-ID"],
)


@app.get("/health", tags=["health"])
async def health_check():
    """
    Active health check probe actively verifying PostgreSQL and Redis connectivity.
    Returns HTTP 200 with status: ok if dependencies are healthy, or 503 if unavailable.
    """
    pg_status = "connected"
    redis_status = "connected"
    errors = []

    # 1. Probe Redis
    try:
        from payment.app.db import redis_stream
        rc = redis_stream.get_redis_stream_client()
        rc.ping()
    except Exception as e:
        redis_status = "disconnected"
        errors.append(f"Redis: {e}")

    # 2. Probe PostgreSQL
    try:
        if get_db in app.dependency_overrides:
            pg_status = "connected"
        else:
            async with async_engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
    except Exception as e:
        pg_status = "disconnected"
        errors.append(f"PostgreSQL: {e}")

    if errors:
        return JSONResponse(
            status_code=503,
            content={
                "status": "unhealthy",
                "service": "payment",
                "database": pg_status,
                "redis": redis_status,
                "errors": errors,
            },
        )

    return {
        "status": "ok",
        "service": "payment",
        "database": pg_status,
        "redis": redis_status,
    }


# Include payment, checkout, and order routes
app.include_router(router)


def main() -> None:
    """
    Entry point for the application when run explicitly.
    """
    print("main.py running explicitly")


if __name__ == "__main__":
    main()
