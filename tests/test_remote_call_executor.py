import asyncio
from contextvars import ContextVar
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from repositories import concurrency_repository
from services.remote_call_executor import run_remote_call


def redis_slot_client():
    active = 0

    async def evaluate(script, *_args):
        nonlocal active
        if script == concurrency_repository._ACQUIRE_SCRIPT:
            if active:
                return 0
            active += 1
        return 1

    async def remove(*_args):
        nonlocal active
        active -= 1
        assert active == 0
        return 1

    return SimpleNamespace(eval=AsyncMock(side_effect=evaluate), zrem=AsyncMock(side_effect=remove))


@pytest.mark.parametrize("with_redis,fifo", [(False, False), (True, False), (True, True)], ids=["memory", "production-polling", "calibration-fifo"])
def test_cancelled_caller_keeps_slot_until_worker_finishes(monkeypatch, with_redis, fifo):
    client = redis_slot_client() if with_redis else None
    monkeypatch.setattr(concurrency_repository, "_use_process_fifo", ContextVar("test_fifo_policy", default=fifo))
    monkeypatch.setattr(concurrency_repository, "get_redis_client", lambda: client)
    monkeypatch.setattr(concurrency_repository, "LS_SERVER_MAX_CONCURRENT_CALLS", 1)
    concurrency_repository._process_semaphores.clear()
    api = SimpleNamespace(url="https://example.test/remotecontrol", username="test")

    async def run():
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = asyncio.Event()
        second_entered = asyncio.Event()
        local = asyncio.Semaphore(1)

        def first_operation():
            loop.call_soon_threadsafe(entered.set)
            asyncio.run_coroutine_threadsafe(release.wait(), loop).result(timeout=2)

        def second_operation():
            loop.call_soon_threadsafe(second_entered.set)

        first = asyncio.create_task(run_remote_call(api, first_operation, _local_semaphore=local))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            assert local.locked(), "Cancellation must retain the per-survey permit too"
            second = asyncio.create_task(run_remote_call(api, second_operation))
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(second_entered.wait(), 0.03)
            release.set()
            await asyncio.wait_for(second, 1)
            assert second_entered.is_set()
            assert not local.locked()
        finally:
            release.set()

    asyncio.run(run())


@pytest.mark.parametrize("with_redis,fifo", [(False, False), (True, False), (True, True)], ids=["memory", "production-polling", "calibration-fifo"])
def test_cancelled_queued_call_never_reaches_limesurvey(monkeypatch, with_redis, fifo):
    client = redis_slot_client() if with_redis else None
    monkeypatch.setattr(concurrency_repository, "_use_process_fifo", ContextVar("test_fifo_policy", default=fifo))
    monkeypatch.setattr(concurrency_repository, "get_redis_client", lambda: client)
    monkeypatch.setattr(concurrency_repository, "LS_SERVER_MAX_CONCURRENT_CALLS", 1)
    concurrency_repository._process_semaphores.clear()
    api = SimpleNamespace(url="https://example.test/remotecontrol", username="test")
    called = []

    async def run():
        from core.account_identity import server_concurrency_id
        async with concurrency_repository.server_concurrency_slot(server_concurrency_id(api)):
            queued = asyncio.create_task(run_remote_call(api, lambda: called.append(True)))
            await asyncio.sleep(0)
            queued.cancel()
            with pytest.raises(asyncio.CancelledError):
                await queued
        await asyncio.sleep(0)
        assert called == []

    asyncio.run(run())


def test_calibration_keeps_error_types_without_sensitive_exception_messages(monkeypatch):
    import json
    from services.concurrency_measurements import CallMeasurements, measurements

    monkeypatch.setattr(concurrency_repository, "get_redis_client", lambda: None)
    concurrency_repository._process_semaphores.clear()
    api = SimpleNamespace(url="https://example.test/remotecontrol", username="test")
    collector = CallMeasurements()

    def failed():
        try:
            raise TimeoutError("private-upstream-detail")
        except TimeoutError as cause:
            raise ConnectionError("private-session-key") from cause

    async def run():
        token = measurements.set(collector)
        try:
            with pytest.raises(ConnectionError):
                await run_remote_call(api, failed)
        finally:
            measurements.reset(token)

    asyncio.run(run())
    assert collector.calls[0]["causeTypes"] == ["TimeoutError"]
    assert "private-" not in json.dumps(collector.calls)
    assert collector.stop_requested


@pytest.mark.parametrize('recover', [True, False])
def test_observer_preserves_existing_retry_success_or_exhaustion(monkeypatch, recover):
    import requests
    from services import limesurvey_fetchers
    from services.concurrency_measurements import CallMeasurements, measurements

    monkeypatch.setattr(concurrency_repository, 'get_redis_client', lambda: None)
    monkeypatch.setattr(limesurvey_fetchers, 'LS_REMOTE_BACKOFF_BASE_SECONDS', 0)
    concurrency_repository._process_semaphores.clear()
    api = SimpleNamespace(url='https://example.test/remotecontrol', username='test')
    collector = CallMeasurements(stop_on_call_error=False)
    attempts = []

    def operation():
        attempts.append(1)
        if len(attempts) == 1 or not recover:
            raise requests.ConnectionError('connection closed')
        return {'complete': True}

    async def run():
        token = measurements.set(collector)
        try:
            result = limesurvey_fetchers.call_with_retry(operation, asyncio.Semaphore(1), api, 2)
            if recover:
                assert await result == {'complete': True}
            else:
                with pytest.raises(requests.ConnectionError):
                    await result
        finally:
            measurements.reset(token)

    asyncio.run(run())
    assert len(attempts) == 2
    assert [c['attempt'] for c in collector.calls] == [1, 2]
    assert collector.calls[0]['outcome'] == 'ConnectionError'
    assert collector.calls[1]['outcome'] == ('ok' if recover else 'ConnectionError')
    assert not collector.stop_requested


def test_remote_failure_keeps_operation_identifiers_without_session(monkeypatch):
    from functools import partial
    import requests
    from services.concurrency_measurements import survey_id
    monkeypatch.setattr(concurrency_repository, 'get_redis_client', lambda: None)
    concurrency_repository._process_semaphores.clear()
    api = SimpleNamespace(url='https://example.test/remotecontrol', username='test', session_key='secret')
    def get_question_properties(qid, properties, language):
        raise requests.ReadTimeout('Synthetic read timeout')
    async def run():
        token = survey_id.set('123')
        try:
            with pytest.raises(requests.ReadTimeout) as caught:
                await run_remote_call(api, partial(get_question_properties, 42, None, 'es'), _attempt=2)
            assert caught.value.ls_context == {'operation': 'get_question_properties', 'sid': '123',
                                              'qid': '42', 'attempt': 2, 'stage': 'remote-read'}
        finally:
            survey_id.reset(token)
    asyncio.run(run())
