from datetime import datetime
from typing import Literal, Optional
from uuid import UUID

from loguru import logger
from pydantic import BaseModel, Field, field_validator
from redis_om import HashModel


class BaseRedisModel(HashModel):
    class Meta:
        database = None  # Will be set dynamically
        global_key_prefix = ""  # Default prefix for all models
        model_key_prefix = "BaseRedisModel"  # Default prefix for the model

    @classmethod
    def set_meta_attr(cls, db, global_key_prefix: str, model_key_prefix: str):
        cls.set_database(db)
        cls.set_prefix(global_key_prefix, model_key_prefix)

    @classmethod
    def set_database(cls, db):
        cls.Meta.database = db

    @classmethod
    def set_prefix(cls, global_key_prefix: str, model_key_prefix: str):
        cls.Meta.global_key_prefix = global_key_prefix
        cls.Meta.model_key_prefix = model_key_prefix


class Product(BaseRedisModel):
    name: str = Field(min_length=1, max_length=120)
    price: float = Field(ge=0)
    quantity: int = Field(ge=0)
    initial_quantity: Optional[int] = Field(default=None)
    confirmed_sold_units: int = Field(default=0)
    category: str = Field(default="Uncategorized")
    # Store timestamp as ISO 8601 string
    creation_time: str = Field(default_factory=lambda: datetime.now().isoformat())

    # class Meta:
    # https://github.com/redis/redis-om-python/blob/main/docs/models.md
    # This is the Redis connection
    # for each product it will store a hash in Redis

    # database = redis_db

    # key structure: {global_key_prefix}:{model_key_prefix}:{primary_key}
    # defaults to :* and {new_class.__module__}.{new_class.__name__}
    # or you can set custom prefix

    # global_key_prefix = "inventory_order_system"
    # model_key_prefix = "inventory"

    class Config:
        json_schema_extra = {
            "example": {
                "name": "New Product",
                "price": 34.99,
                "quantity": 30,
                "creation_time": "2023-10-01T12:00:00",
            }
        }


class UpdateProduct(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    price: Optional[float] = Field(default=None, ge=0)
    quantity: Optional[int] = Field(default=None, ge=0)
    category: Optional[str] = Field(default=None, min_length=1)

    class Config:
        json_schema_extra = {
            "example": {
                "name": "Updated Product",
                "price": 19.99,
                "quantity": 10,
            }
        }


class ReservationCreateRequest(BaseModel):
    order_id: UUID = Field(
        ...,
        description="Unique order identifier strictly validated as a UUID4 string"
    )
    product_id: str = Field(
        ...,
        min_length=1,
        max_length=120,
        description="Primary key identifier of catalog product"
    )
    quantity: int = Field(
        ...,
        gt=0,
        description="Units to reserve; must be strictly positive integer (>= 1)"
    )
    ttl_seconds: int = Field(
        default=300,
        gt=0,
        le=86400,
        description="Reservation time-to-live in seconds (1 to 86400)"
    )

    @field_validator("product_id")
    def clean_product_id(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("product_id must not be empty or whitespace only")
        return s


# Backwards compatibility alias
ReservationRequest = ReservationCreateRequest


class ReservationResponse(BaseModel):
    status: Literal["reserved"] = Field(
        default="reserved",
        description="Reservation confirmation status"
    )
    order_id: str = Field(..., description="UUID string of the order")
    product_id: str = Field(..., description="Product ID string")
    quantity: int = Field(..., description="Reserved units quantity")
    remaining_stock: int = Field(..., ge=0, description="Available stock remaining after reservation")
    expires_at: Optional[int] = Field(None, description="Unix timestamp of reservation expiry")
    ttl_seconds: Optional[int] = Field(None, description="TTL duration in seconds")


class ReservationConfirmResponse(BaseModel):
    status: Literal["confirmed"] = Field(
        default="confirmed",
        description="Confirmation state"
    )
    order_id: str = Field(..., description="UUID string of confirmed order")


class ReservationReleaseRequest(BaseModel):
    reason: Optional[str] = Field(
        default=None,
        max_length=255,
        description="Optional diagnostic reason for releasing reserved stock"
    )


# Backwards compatibility alias
ReleaseRequest = ReservationReleaseRequest


class ReservationReleaseResponse(BaseModel):
    status: Literal["released"] = Field(
        default="released",
        description="Release state"
    )
    order_id: str = Field(..., description="UUID string of released order")
    restored_stock: int = Field(
        ...,
        ge=0,
        description="Quantity of units restored to inventory available stock"
    )


class ProductDetailResponse(BaseModel):
    id: str = Field(..., description="Product ID")
    pk: Optional[str] = Field(None, description="Primary key alias")
    name: str = Field(..., min_length=1, max_length=120)
    price: float = Field(..., ge=0.0)
    quantity: int = Field(..., ge=0)
    initial_quantity: Optional[int] = Field(default=None)
    confirmed_sold_units: Optional[int] = Field(default=0)
    category: str = Field(default="Uncategorized")
    creation_time: Optional[str] = Field(default=None)


class HealthCheckResponse(BaseModel):
    status: Literal["ok", "unhealthy"] = Field(..., description="Health status string")
    service: Literal["inventory"] = Field(default="inventory", description="Microservice name")
    redis: Optional[str] = Field(default=None, description="Redis connectivity state")


def _migrate_keys(
    redis_client,
    OLD_PREFIX: str = ":inventory.app.models.models.Product",
    NEW_PREFIX: str = ":Product",
) -> None:
    """
    Migrate Redis hash keys from an old naming convention to a new one.
    This function scans Redis for keys matching the old prefix, extracts the
    unique identifier from each key, and creates a new key using the new prefix.
    The hash data associated with the old key is copied to the new key, and the
    old key is deleted after the migration.
    Args:
        OLD_PREFIX (str): The prefix of the old Redis keys to be migrated.
                          Defaults to ":inventory.app.models.models.Product".
        NEW_PREFIX (str): The prefix for the new Redis keys. Defaults to ":Product".
        redis_client: The Redis client instance used to interact with the Redis database.
    Returns:
        None
    """

    cursor = 0
    while True:
        # Scan for keys with the old prefix
        cursor, keys = redis_client.scan(cursor, match=f"{OLD_PREFIX}:*")

        for old_key in keys:
            product_id = old_key.split(":")[-1]  # Extract ID from the old key
            new_key = f"{NEW_PREFIX}:{product_id}"  # New key format

            logger.info(f"Migrating {old_key} → {new_key}")

            # Copy hash data
            product_data = redis_client.hgetall(old_key)
            redis_client.hset(new_key, mapping=product_data)

            logger.info(f"Product data: {product_data}")

            # Delete old key after copying
            redis_client.delete(old_key)

            logger.info(f"Migrated {old_key} → {new_key}")

        # If scan is complete, break
        if cursor == 0:
            break


if __name__ == "__main__":
    # _migrate_keys()
    print("models.py ran successfully")
