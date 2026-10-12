"""Own the shared Redis connection used by this FastAPI process."""

import logging
from typing import Optional

import redis.asyncio as redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from core.config import (
    ALLOW_IN_MEMORY_STATE,
    IS_PRODUCTION,
    REDIS_DB,
    REDIS_HOST,
    REDIS_PASSWORD,
    REDIS_PORT,
    REDIS_SSL,
    REDIS_SSL_CA_CERTS,
    REDIS_USERNAME,
)


logger = logging.getLogger(__name__)
_redis_client: Optional[redis.Redis] = None


async def initialize_redis() -> None:
    """Open and verify Redis, failing closed in production."""
    global _redis_client
    client = None
    try:
        pool = redis.BlockingConnectionPool(
            # A batch can queue hundreds of surveys before RC2's separate N limit.
            # Wait for local Redis capacity instead of failing at the pool ceiling.
            max_connections=100,
            timeout=5,
            connection_class=redis.SSLConnection if REDIS_SSL else redis.Connection,
            host=REDIS_HOST,
            port=REDIS_PORT,
            password=REDIS_PASSWORD,
            username=REDIS_USERNAME,
            db=REDIS_DB,
            decode_responses=True,
            protocol=2,
            # Do not replay a write when its acknowledgement was lost.
            retry=Retry(NoBackoff(), 0),
            socket_connect_timeout=5,
            socket_timeout=5,
            **({"ssl_ca_certs": REDIS_SSL_CA_CERTS, "ssl_cert_reqs": "required",
                "ssl_check_hostname": True} if REDIS_SSL else {}),
        )
        client = redis.Redis.from_pool(pool)
        await client.ping()
        _redis_client = client
        logger.info("Connected to Redis DB %s", REDIS_DB)
    except Exception as exc:
        _redis_client = None
        if client is not None:
            await client.aclose()
        if IS_PRODUCTION or not ALLOW_IN_MEMORY_STATE:
            raise RuntimeError("Redis is required but could not be reached") from exc
        logger.warning("Redis is unavailable; development-only memory state is active: %s", exc)


async def close_redis() -> None:
    """Close the process Redis connection."""
    global _redis_client
    if _redis_client is not None:
        await _redis_client.aclose()
        _redis_client = None


def get_redis_client() -> Optional[redis.Redis]:
    """Return the initialized Redis client, or None in permitted development mode."""
    return _redis_client
