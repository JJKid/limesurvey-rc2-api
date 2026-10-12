"""Opt-in real Redis checks; isolated UUID keys, no LimeSurvey HTTP traffic."""

import asyncio
import os
import sys
import uuid

import pytest

from infrastructure.redis_client import initialize_redis, close_redis, get_redis_client
from repositories import concurrency_repository as repository


@pytest.mark.skipif(os.getenv("LS_TEST_REDIS") != "1", reason="Explicit local Redis integration only")
def test_shared_override_atomic_slots_renewal_and_cleanup(monkeypatch):
    monkeypatch.setattr(repository, "LS_ACCOUNT_CONCURRENCY_LEASE_SECONDS", 1)
    identity = f"test-{uuid.uuid4().hex}"
    key = f"ls:concurrency:server:{identity}"

    async def run():
        await initialize_redis()
        client = get_redis_client()
        assert client is not None
        entered = asyncio.Event()
        assert not repository._use_process_fifo.get()
        try:
            async with repository.calibration_server_limit(identity, 1):
                assert repository._use_process_fifo.get()
                with pytest.raises(RuntimeError, match="Another calibration"):
                    async with repository.calibration_server_limit(identity, 2):
                        pass

                async def second():
                    async with repository.server_concurrency_slot(identity):
                        entered.set()

                async with repository.server_concurrency_slot(identity):
                    waiting = asyncio.create_task(second())
                    await asyncio.sleep(1.3)  # Lease has expired unless renewed.
                    assert not entered.is_set()
                    assert await client.zcard(key) == 1
                await asyncio.wait_for(waiting, 2)
                assert entered.is_set()
            assert not repository._use_process_fifo.get()
            assert not await client.exists(f"{key}:calibration")
            assert await client.zcard(key) == 0
            assert identity not in repository._process_semaphores
            with pytest.raises(ValueError):
                async with repository.calibration_server_limit(identity, 1):
                    raise ValueError("simulated failure")
            assert not repository._use_process_fifo.get()
            assert not await client.exists(f"{key}:calibration")
            assert identity not in repository._process_semaphores

            async with repository.calibration_server_limit(identity, 1, legacy_polling=True):
                assert not repository._use_process_fifo.get()
                gate = repository._process_semaphores[identity]
                await gate.acquire()

                async def legacy_call():
                    async with repository.server_concurrency_slot(identity):
                        assert await client.zcard(key) == 1

                try:
                    await asyncio.wait_for(legacy_call(), 1)
                finally:
                    gate.release()

            for limit in (1, 3, 1):
                ready, release = asyncio.Event(), asyncio.Event()
                active = 0

                async def hold():
                    nonlocal active
                    async with repository.server_concurrency_slot(identity):
                        active += 1
                        if active == limit:
                            ready.set()
                        await release.wait()

                async with repository.calibration_server_limit(identity, limit):
                    tasks = [asyncio.create_task(hold()) for _ in range(limit)]
                    try:
                        await asyncio.wait_for(ready.wait(), 2)
                        assert await client.zcard(key) == limit
                    finally:
                        release.set()
                        await asyncio.gather(*tasks)
                assert identity not in repository._process_semaphores
        finally:
            await client.delete(key, f"{key}:calibration")
            await close_redis()

    asyncio.run(run())


@pytest.mark.skipif(os.getenv("LS_TEST_REDIS") != "1", reason="Explicit local Redis integration only")
def test_calibration_fifo_and_production_polling_share_redis_slots_across_processes():
    identity = f"test-{uuid.uuid4().hex}"
    key = f"ls:concurrency:server:{identity}"
    child_code = """
import asyncio, sys
from infrastructure.redis_client import initialize_redis, close_redis
from repositories.concurrency_repository import server_concurrency_slot, _use_process_fifo
async def run():
    assert not _use_process_fifo.get()
    await initialize_redis()
    try:
        print('ready', flush=True)
        async with server_concurrency_slot(sys.argv[1]):
            print('acquired', flush=True)
            await asyncio.to_thread(sys.stdin.readline)
    finally:
        await close_redis()
asyncio.run(run())
"""

    async def run():
        await initialize_redis()
        client = get_redis_client()
        process = None
        try:
            async with repository.calibration_server_limit(identity, 1):
                async with repository.server_concurrency_slot(identity):
                    process = await asyncio.create_subprocess_exec(
                        sys.executable, "-u", "-c", child_code, identity,
                        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    assert await asyncio.wait_for(process.stdout.readline(), 3) == b"ready\n"
                    with pytest.raises(asyncio.TimeoutError):
                        await asyncio.wait_for(process.stdout.readline(), 0.15)
                    assert await client.zcard(key) == 1
                assert await asyncio.wait_for(process.stdout.readline(), 3) == b"acquired\n"
                assert await client.zcard(key) == 1
                process.stdin.write(b"release\n")
                await process.stdin.drain()
                assert await asyncio.wait_for(process.wait(), 3) == 0
            assert await client.zcard(key) == 0
            assert not await client.exists(f"{key}:calibration")
        finally:
            if process is not None and process.returncode is None:
                process.kill()
                await process.wait()
            await client.delete(key, f"{key}:calibration")
            await close_redis()

    asyncio.run(run())
