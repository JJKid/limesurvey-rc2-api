"""No remote requests: exercise authorization, request/stream lifetime and cleanup."""

import asyncio
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from core.security import AuthenticatedIdentity
from repositories import session_repository as repository
from services import limesurvey_session_service as service
from services.remote_call_executor import run_remote_call


owner = AuthenticatedIdentity(subject="pytest-user", issuer="form-builder-server")
activity = asynccontextmanager(service.active_limesurvey_session)


@pytest.fixture
def memory_session(monkeypatch):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(repository, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(repository, "get_redis_client", lambda: None)
    monkeypatch.setattr(repository, "ALLOW_IN_MEMORY_STATE", True)
    monkeypatch.setattr(repository.cache_repository, "get_json", AsyncMock(return_value=None))
    monkeypatch.setattr(repository.cache_repository, "set_json", AsyncMock())
    monkeypatch.setattr(repository.cache_repository, "add_expiration", AsyncMock())
    repository.session_repository.clear_memory_for_tests()
    monkeypatch.setattr(service.LimeSurveyClient, "from_session_key", lambda **kw: SimpleNamespace(**kw))

    async def save(expires_at=110.0, local_id="synthetic"):
        record = repository.LimeSurveySessionRecord(
            url="https://example.test/remotecontrol", username="reader", remote_session_key="fake",
            owner_subject=owner.subject, owner_issuer=owner.issuer, expires_at=expires_at,
        )
        await repository.session_repository.save(local_id, record)
        return record

    yield clock, save
    repository.session_repository.clear_memory_for_tests()


def test_overlapping_operations_keep_authorization_deadline_and_finite_cleanup(memory_session):
    clock, save = memory_session

    async def run():
        record = await save()
        first_entered, second_entered, first_done = asyncio.Event(), asyncio.Event(), asyncio.Event()
        finish_first, finish_second = asyncio.Event(), asyncio.Event()

        async def first():
            async with activity("synthetic", owner):
                first_entered.set()
                await finish_first.wait()
            first_done.set()

        async def second():
            async with activity("synthetic", owner):
                second_entered.set()
                await finish_second.wait()
                assert (await service.resume_limesurvey_client("synthetic", owner)).session_key == "fake"

        one = asyncio.create_task(first())
        await first_entered.wait()
        clock.now = 105
        two = asyncio.create_task(second())
        await second_entered.wait()
        finish_first.set()
        await first_done.wait()
        clock.now = 161  # First lease ended at160; second protects until165.
        assert await repository.session_repository.take_expired() == []
        assert await repository.session_repository.find("synthetic") is None
        with pytest.raises(HTTPException) as denied:
            async with activity("synthetic", owner):
                pytest.fail("Expired session admitted new work")
        assert denied.value.status_code == 401
        finish_second.set()
        await asyncio.gather(one, two)
        assert repository._memory_sessions["synthetic"].expires_at == record.expires_at
        clock.now = 166
        assert await repository.session_repository.take_expired() == [("synthetic", record)]
        assert await repository.session_repository.take_expired() == []

    asyncio.run(run())


def test_renewal_crosses_original_ttl_and_missing_or_wrong_owner_is_rejected(memory_session, monkeypatch):
    clock, save = memory_session
    monkeypatch.setattr(service, "SESSION_ACTIVITY_LEASE_SECONDS", 0.03)
    original = repository.session_repository.renew_activity
    renewed = asyncio.Event()

    async def renew(*args, **kwargs):
        result = await original(*args, **kwargs)
        if not kwargs.get("admit"):
            renewed.set()
        return result

    monkeypatch.setattr(repository.session_repository, "renew_activity", renew)

    async def run():
        await save()
        async with activity("synthetic", owner):
            clock.now = 155
            await asyncio.wait_for(renewed.wait(), 1)
            clock.now = 170
            assert await repository.session_repository.take_expired() == []
            assert (await service.resume_limesurvey_client("synthetic", owner)).session_key == "fake"
            for local_id, identity, status in [
                ("other", owner, 401),
                ("synthetic", AuthenticatedIdentity(subject="other", issuer=owner.issuer), 403),
            ]:
                with pytest.raises(HTTPException) as caught:
                    await service.resume_limesurvey_client(local_id, identity)
                assert caught.value.status_code == status
        # No release can shorten another request's deadline; no renewal survives completion.
        clock.now = 216
        assert len(await repository.session_repository.take_expired()) == 1
        assert not service._cleanup_tasks

    asyncio.run(run())


@pytest.mark.parametrize("redis_failure", [False, True], ids=["disconnect", "redis-renewal-failure"])
def test_cancellation_drains_dispatched_rpc_before_stopping_cleanup_protection(memory_session, monkeypatch, caplog, redis_failure):
    from repositories import concurrency_repository
    clock, save = memory_session
    monkeypatch.setattr(concurrency_repository, "get_redis_client", lambda: None)
    concurrency_repository._process_semaphores.clear()
    monkeypatch.setattr(service, "SESSION_ACTIVITY_LEASE_SECONDS", 0.03)

    async def run():
        await save()
        loop = asyncio.get_running_loop()
        entered, release, renewed, fail, draining = (asyncio.Event() for _ in range(5))
        original = repository.session_repository.renew_activity
        original_drain = service.drain_remote_calls

        async def observe_drain(calls):
            draining.set()
            await original_drain(calls)

        monkeypatch.setattr(service, "drain_remote_calls", observe_drain)

        async def renew(*args, **kwargs):
            if fail.is_set():
                raise RedisConnectionError("do-not-log-session-secret")
            result = await original(*args, **kwargs)
            if not kwargs.get("admit"):
                renewed.set()
            return result

        monkeypatch.setattr(repository.session_repository, "renew_activity", renew)

        def blocking_rpc():
            loop.call_soon_threadsafe(entered.set)
            asyncio.run_coroutine_threadsafe(release.wait(), loop).result(timeout=2)

        async def request():
            async with activity("synthetic", owner):
                api = await service.resume_limesurvey_client("synthetic", owner)
                await run_remote_call(api, blocking_rpc)
                pytest.fail("A cancelled request must not dispatch subsequent work")

        task = asyncio.create_task(request())
        try:
            await asyncio.wait_for(entered.wait(), 1)
            if redis_failure:
                fail.set()
            else:
                task.cancel()
                clock.now = 155
                await asyncio.wait_for(renewed.wait(), 1)
                clock.now = 170
                assert await repository.session_repository.take_expired() == []
            await asyncio.wait_for(draining.wait(), 1)
            assert not task.done(), "Dependency cleanup must retain dispatched RPCs"
            assert service._cleanup_tasks
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
            assert not service._cleanup_tasks
            if redis_failure:
                assert "code=IMPORTER_REDIS_UNAVAILABLE stage=session-activity-renewal" in caplog.text
                assert "do-not-log-session-secret" not in caplog.text
        finally:
            release.set()

    asyncio.run(run())


def test_fastapi_stream_admits_148_surveys_once_and_keeps_lease_until_body_finishes(memory_session, monkeypatch, auth_headers):
    from app import app
    from routers import survey_structures
    clock, save = memory_session
    original_load = survey_structures._load_structure
    apis = []

    async def run():
        await save()
        start_body = asyncio.Event()

        async def delayed_load(*args):
            await start_body.wait()  # All internal resumes happen after authorization expiry.
            return await original_load(*args)

        async def normalize(api, sid, *args, **kwargs):
            apis.append(api)
            return {"survey": {"id": str(sid)}, "issues": []}

        monkeypatch.setattr(survey_structures, "_load_structure", delayed_load)
        monkeypatch.setattr(survey_structures, "load_remote_survey_structure", normalize)
        messages = []
        body = json.dumps({"surveys": [{"sid": i} for i in range(1, 149)]}).encode()

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            messages.append(message)
            if message["type"] == "http.response.body" and message.get("body"):
                event = json.loads(message["body"])
                clock.now = 120
                assert await repository.session_repository.take_expired() == []
                if event["type"] == "start":
                    start_body.set()

        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1", "method": "POST", "scheme": "http", "path": "/survey_structures/batch",
            "query_string": b"", "root_path": "", "server": ("test", 80), "client": ("test", 1),
            "headers": [(key.lower().encode(), value.encode()) for key, value in {
                **auth_headers, "X-LimeSurvey-Session": "synthetic", "Content-Type": "application/json",
            }.items()],
        }
        await app(scope, receive, send)
        assert messages[0]["status"] == 200
        events = [json.loads(message["body"]) for message in messages if message.get("body")]
        assert events[-1] == {"type": "complete", "completed": 148}
        assert len(apis) == len({id(api) for api in apis}) == 148
        assert all("result" in event for event in events if event["type"] == "survey")
        assert not service._cleanup_tasks
        assert service._active_session.get() is None
        clock.now = 161
        assert len(await repository.session_repository.take_expired()) == 1

    asyncio.run(run())


@pytest.mark.parametrize("disconnect_mode", ["socket-error", "http-disconnect", "cancel-task"])
def test_asgi_disconnect_cancels_queued_surveys_but_finishes_dispatched_rpc(memory_session, monkeypatch, auth_headers, disconnect_mode):
    from app import app
    from repositories import concurrency_repository
    from routers import survey_structures
    from starlette.requests import ClientDisconnect
    _, save = memory_session
    monkeypatch.setattr(concurrency_repository, "get_redis_client", lambda: None)
    monkeypatch.setattr(concurrency_repository, "LS_SERVER_MAX_CONCURRENT_CALLS", 1)
    concurrency_repository._process_semaphores.clear()

    async def run():
        await save()
        loop = asyncio.get_running_loop()
        entered, release, disconnected = (asyncio.Event() for _ in range(3))
        called = []

        async def normalize(api, sid, *args, **kwargs):
            def remote():
                called.append(sid)
                loop.call_soon_threadsafe(entered.set)
                asyncio.run_coroutine_threadsafe(release.wait(), loop).result(timeout=2)
            await run_remote_call(api, remote)
            return {"survey": {"id": str(sid)}, "issues": []}

        monkeypatch.setattr(survey_structures, "load_remote_survey_structure", normalize)

        received = False

        async def receive():
            nonlocal received
            if not received:
                received = True
                return {"type": "http.request", "body": b'{"surveys":[{"sid":1},{"sid":2}]}', "more_body": False}
            await entered.wait()
            disconnected.set()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.body":
                await entered.wait()
                disconnected.set()
                if disconnect_mode == "socket-error":
                    raise OSError("Client closed the socket")
                await asyncio.Event().wait()

        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3" if disconnect_mode == "http-disconnect" else "2.4"},
            "http_version": "1.1", "method": "POST", "scheme": "http", "path": "/survey_structures/batch",
            "query_string": b"", "root_path": "", "server": ("test", 80), "client": ("test", 1),
            "headers": [(key.lower().encode(), value.encode()) for key, value in {
                **auth_headers, "X-LimeSurvey-Session": "synthetic", "Content-Type": "application/json",
            }.items()],
        }
        request = asyncio.create_task(app(scope, receive, send))
        try:
            await asyncio.wait_for(disconnected.wait(), 1)
            if disconnect_mode == "cancel-task":
                request.cancel()
            await asyncio.sleep(0.02)
            assert not request.done(), "Request cleanup waits for its dispatched HTTP worker"
            release.set()
            if disconnect_mode == "http-disconnect":
                await asyncio.wait_for(request, 1)
            else:
                with pytest.raises(ClientDisconnect if disconnect_mode == "socket-error" else asyncio.CancelledError):
                    await asyncio.wait_for(request, 1)
            assert len(called) == 1, "The second queued survey must never reach the remote"
            assert not service._cleanup_tasks
        finally:
            release.set()

    asyncio.run(run())
