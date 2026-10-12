"""Opt-in Lua checks against an explicitly provided disposable local Redis."""

import asyncio
import json
import math
import os
from pathlib import Path
import time
from types import SimpleNamespace
import uuid

import pytest
import redis.asyncio as redis
from redis.exceptions import NoPermissionError

from repositories import session_repository as repository


@pytest.mark.skipif(not os.getenv("LS_SESSION_TEST_REDIS_URL"), reason="Disposable local Redis required")
def test_atomic_cleanup_and_renewal_never_extend_authorization_or_recreate_claimed_sessions(monkeypatch):
    url = os.environ["LS_SESSION_TEST_REDIS_URL"]
    assert url.startswith(("redis://127.0.0.1:", "redis://localhost:"))
    index = f"test:session-expirations:{uuid.uuid4().hex}"
    monkeypatch.setattr(repository, "SESSION_EXPIRATION_INDEX", index)
    monkeypatch.setattr(repository, "ALLOW_IN_MEMORY_STATE", False)
    monkeypatch.setattr(repository, "SESSION_ACTIVITY_LEASE_SECONDS", 1)
    clock = SimpleNamespace(now=time.time())
    monkeypatch.setattr(repository, "time", SimpleNamespace(time=lambda: clock.now))

    async def run():
        client = redis.Redis.from_url(url, decode_responses=True)
        monkeypatch.setattr(repository, "get_redis_client", lambda: client)
        monkeypatch.setattr("repositories.cache_repository.get_redis_client", lambda: client)
        identifiers = []

        async def save(expiry):
            identifier = f"test-{uuid.uuid4().hex}"
            identifiers.append(identifier)
            record = repository.LimeSurveySessionRecord(
                url="https://example.test/remotecontrol", username="reader", remote_session_key="fake",
                owner_subject="owner", owner_issuer="test", expires_at=expiry,
            )
            await repository.session_repository.save(identifier, record)
            return identifier, record

        try:
            identifier, record = await save(clock.now + 0.1)
            key = repository.session_cache_key(identifier)
            assert await repository.session_repository.renew_activity(identifier, admit=True)
            clock.now += 0.05
            assert await repository.session_repository.renew_activity(identifier, admit=True)  # Overlap.
            deadline = await client.zscore(index, identifier)
            assert deadline == clock.now + 1
            assert await client.expiretime(key) == math.ceil(deadline + repository.SESSION_CLEANUP_GRACE_SECONDS)
            clock.now += 0.15
            assert await repository.session_repository.find(identifier) is None
            assert not await repository.session_repository.renew_activity(identifier, admit=True)
            assert await repository.session_repository.take_expired() == []
            assert await repository.session_repository.renew_activity(identifier)
            assert json.loads(await client.get(key))["expires_at"] == record.expires_at
            # Last admitted operation crashed/stopped: finite lease is claimed once.
            clock.now += 1.01
            assert await repository.session_repository.take_expired() == [(identifier, record)]
            assert await repository.session_repository.take_expired() == []
            assert not await repository.session_repository.renew_activity(identifier)
            assert not await client.exists(key)

            # Competing operations run actual Lua; either renew wins or cleanup
            # wins, never a successful renewal followed by deleting its record.
            for _ in range(20):
                identifier, _ = await save(clock.now - 0.01)
                renew = repository.session_repository.renew_activity(identifier)
                claim = repository.session_repository.take_expired()
                renewed, claimed = await asyncio.gather(renew, claim)
                assert not (renewed and claimed)
                assert renewed or claimed
                assert bool(await client.exists(repository.session_cache_key(identifier))) == renewed
                await repository.session_repository.delete(identifier)
        finally:
            await client.delete(index, *(repository.session_cache_key(identifier) for identifier in identifiers))
            await client.aclose()

    asyncio.run(run())


@pytest.mark.skipif(not os.getenv("LS_SESSION_TEST_REDIS_URL"), reason="Disposable local Redis required")
def test_deployment_acl_allows_session_activity_but_not_other_services_keys(monkeypatch):
    acl_path = Path(__file__).resolve().parents[3] / "limesurvey-dictionary-api/config/redis/users.acl.example"
    if not acl_path.exists():
        pytest.skip("Deployment ACL lives in the ecosystem checkout")
    url = os.environ["LS_SESSION_TEST_REDIS_URL"]
    assert url.startswith(("redis://127.0.0.1:", "redis://localhost:"))
    rules = next(line.split()[2:] for line in acl_path.read_text().splitlines() if line.startswith("user fastapi "))
    username, password = "test-fastapi-" + uuid.uuid4().hex, uuid.uuid4().hex
    rules = [">" + password if rule.startswith("#REPLACE_") else rule for rule in rules]
    identifier = "test-" + uuid.uuid4().hex
    index = "ls:test-expirations:" + identifier
    monkeypatch.setattr(repository, "SESSION_EXPIRATION_INDEX", index)
    monkeypatch.setattr(repository, "ALLOW_IN_MEMORY_STATE", False)

    async def run():
        admin = redis.Redis.from_url(url, decode_responses=True)
        client = redis.Redis.from_url(url, username=username, password=password, decode_responses=True)
        try:
            await admin.execute_command("ACL", "SETUSER", username, *rules)
            monkeypatch.setattr(repository, "get_redis_client", lambda: client)
            monkeypatch.setattr("repositories.cache_repository.get_redis_client", lambda: client)
            record = repository.LimeSurveySessionRecord(url="https://example.test/remotecontrol", username="reader",
                remote_session_key="fake", owner_subject="owner", owner_issuer="test", expires_at=time.time() + 30)
            await repository.session_repository.save(identifier, record)
            assert await repository.session_repository.renew_activity(identifier, admit=True)
            assert await repository.session_repository.find(identifier) == record
            assert await repository.session_repository.take_expired(time.time() + 120) == [(identifier, record)]
            with pytest.raises(NoPermissionError):
                await client.get("form-builder:session:another-service")
        finally:
            await client.aclose()
            await admin.delete(index, repository.session_cache_key(identifier))
            await admin.execute_command("ACL", "DELUSER", username)
            await admin.aclose()

    asyncio.run(run())
