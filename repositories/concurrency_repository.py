"""Cross-worker capacity shared by every account at one LimeSurvey endpoint."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
import time
import uuid
import json
from typing import AsyncIterator, Dict

from core.config import (
    LS_ACCOUNT_CONCURRENCY_LEASE_SECONDS,
    LS_ACCOUNT_CONCURRENCY_WAIT_SECONDS,
    LS_SERVER_MAX_CONCURRENT_CALLS,
)
from infrastructure.redis_client import get_redis_client


_ACQUIRE_SCRIPT = """
local key = KEYS[1]
local clock = redis.call('TIME')
local now = tonumber(clock[1]) + tonumber(clock[2]) / 1000000
local expires = now + tonumber(ARGV[1])
local token = ARGV[2]
local limit = tonumber(ARGV[3])
local override = redis.call('GET', KEYS[2])
if override then limit = tonumber(cjson.decode(override).limit) end
redis.call('ZREMRANGEBYSCORE', key, '-inf', now)
if redis.call('ZCARD', key) < limit then
  redis.call('ZADD', key, expires, token)
  redis.call('EXPIRE', key, math.ceil(expires - now))
  return 1
end
return 0
"""


_process_semaphores: Dict[str, asyncio.Semaphore] = {}
# Production retains Redis polling; only calibration opts into the process FIFO.
_use_process_fifo = ContextVar("ls_use_process_fifo", default=False)

_RENEW_SLOT = """
if not redis.call('ZSCORE', KEYS[1], ARGV[1]) then return 0 end
local clock = redis.call('TIME')
local now = tonumber(clock[1]) + tonumber(clock[2]) / 1000000
redis.call('ZADD', KEYS[1], 'XX', now + tonumber(ARGV[2]), ARGV[1])
redis.call('EXPIRE', KEYS[1], ARGV[2])
return 1
"""


class ConcurrencyWaitTimeout(TimeoutError):
    """The request could not obtain capacity; no remote timeout is implied."""


async def _renew_slot(client, key, token):
    while True:
        await asyncio.sleep(max(0.1, LS_ACCOUNT_CONCURRENCY_LEASE_SECONDS / 3))
        await client.eval(_RENEW_SLOT, 1, key, token, LS_ACCOUNT_CONCURRENCY_LEASE_SECONDS)


@asynccontextmanager
async def server_concurrency_slot(server_id: str) -> AsyncIterator[None]:
    """Limit concurrent RC2 calls across accounts and, with Redis, workers."""
    client = get_redis_client()
    deadline = time.monotonic() + LS_ACCOUNT_CONCURRENCY_WAIT_SECONDS
    semaphore = None
    if client is None or _use_process_fifo.get():
        semaphore = _process_semaphores.setdefault(
            server_id,
            asyncio.Semaphore(max(1, LS_SERVER_MAX_CONCURRENT_CALLS)),
        )
        try:
            await asyncio.wait_for(semaphore.acquire(), max(0, deadline - time.monotonic()))
        except TimeoutError as error:
            raise ConcurrencyWaitTimeout("Timed out waiting for a LimeSurvey server concurrency slot") from error
    try:
        if client is None:
            yield
            return

        key = f"ls:concurrency:server:{server_id}"
        token = uuid.uuid4().hex
        while True:
            acquired = await client.eval(
                _ACQUIRE_SCRIPT,
                2,
                key,
                f"{key}:calibration",
                LS_ACCOUNT_CONCURRENCY_LEASE_SECONDS,
                token,
                max(1, LS_SERVER_MAX_CONCURRENT_CALLS),
            )
            if acquired:
                break
            if time.monotonic() >= deadline:
                raise ConcurrencyWaitTimeout("Timed out waiting for a LimeSurvey server concurrency slot")
            await asyncio.sleep(min(0.05, max(0, deadline - time.monotonic())))

        renewal = asyncio.create_task(_renew_slot(client, key, token))
        try:
            yield
        finally:
            renewal.cancel()
            await asyncio.gather(renewal, return_exceptions=True)
            await client.zrem(key, token)
    finally:
        if semaphore is not None:
            semaphore.release()


@asynccontextmanager
async def calibration_server_limit(server_id: str, limit: int, *, legacy_polling: bool = False):
    """CLI-only temporary cap, visible to all workers; auto-expire after a crash.

    Never exposes a request parameter that would let an API caller raise caps.
    Keep one calibration per installation; restore the deployment cap on exit.
    """
    client = get_redis_client()
    if client is None:
        raise RuntimeError("Calibration requires shared Redis, not process-local limits")
    if limit < 1:
        raise ValueError("Concurrency must be positive")
    # The CLI changes levels only after its preceding calls have finished.
    from services.remote_call_executor import drain_remote_calls
    await drain_remote_calls()
    key = f"ls:concurrency:server:{server_id}:calibration"
    value = json.dumps({"owner": uuid.uuid4().hex, "limit": limit})
    if not await client.set(key, value, nx=True, ex=60):
        raise RuntimeError("Another calibration already owns this LimeSurvey installation")
    previous_semaphore = _process_semaphores.get(server_id)
    _process_semaphores[server_id] = asyncio.Semaphore(limit)
    policy_token = _use_process_fifo.set(not legacy_polling)

    async def renew():
        while True:
            await asyncio.sleep(10)
            renewed = await client.eval("""
                if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
                return redis.call('EXPIRE', KEYS[1], 60)
            """, 1, key, value)
            if not renewed:
                raise RuntimeError("Calibration lost its shared concurrency policy")

    heartbeat = asyncio.create_task(renew())
    try:
        yield heartbeat
        if heartbeat.done():
            heartbeat.result()
    finally:
        try:
            await drain_remote_calls()
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)
            _use_process_fifo.reset(policy_token)
            if previous_semaphore is None:
                _process_semaphores.pop(server_id, None)
            else:
                _process_semaphores[server_id] = previous_semaphore
            await client.eval("""
                if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end
                return 0
            """, 1, key, value)
