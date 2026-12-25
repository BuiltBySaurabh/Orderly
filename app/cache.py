import logging
from functools import lru_cache
from uuid import UUID

from pydantic import BaseModel
from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from redis.retry import Retry

from app.config import CacheSettings
from app.metrics import CATALOG_CACHE_ERRORS, CATALOG_CACHE_READS

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def cache_settings() -> CacheSettings:
    return CacheSettings()


@lru_cache(maxsize=1)
def redis_client(url: str) -> Redis:
    return Redis.from_url(
        url,
        decode_responses=True,
        socket_connect_timeout=0.1,
        socket_timeout=0.1,
        retry=Retry(NoBackoff(), 0),
    )


def active_cache() -> Redis | None:
    settings = cache_settings()
    if not settings.catalog_cache_enabled:
        return None
    return redis_client(settings.catalog_cache_url)


def product_cache_key(product_id: UUID) -> str:
    return f"orderly:catalog:product:v1:{product_id}"


def cached_product[T: BaseModel](product_id: UUID, schema: type[T]) -> T | None:
    try:
        cache = active_cache()
        if cache is None:
            CATALOG_CACHE_READS.labels("bypass").inc()
            return None

        payload = cache.get(product_cache_key(product_id))
        if payload is None:
            CATALOG_CACHE_READS.labels("miss").inc()
            return None

        product = schema.model_validate_json(payload)
    except (RedisError, ValueError):
        CATALOG_CACHE_ERRORS.labels("read").inc()
        CATALOG_CACHE_READS.labels("error").inc()
        return None

    CATALOG_CACHE_READS.labels("hit").inc()
    return product


def cache_product(product_id: UUID, product: BaseModel) -> None:
    try:
        cache = active_cache()
        if cache is not None:
            cache.set(
                product_cache_key(product_id),
                product.model_dump_json(),
                ex=cache_settings().catalog_cache_ttl_seconds,
            )
    except (RedisError, ValueError):
        CATALOG_CACHE_ERRORS.labels("fill").inc()


def invalidate_product(product_id: UUID) -> None:
    try:
        cache = active_cache()
        if cache is not None:
            cache.delete(product_cache_key(product_id))
    except (RedisError, ValueError):
        CATALOG_CACHE_ERRORS.labels("invalidate").inc()
        logger.warning("Product cache invalidation failed after the database commit.")
