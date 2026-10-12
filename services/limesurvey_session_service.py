"""Create, authorize, resume, and remove LimeSurvey sessions."""

import asyncio
from contextvars import ContextVar
import logging

from fastapi import Depends, Header, HTTPException
from redis.exceptions import RedisError
import time

from core.config import LS_SESSION_TTL_SECONDS
from core.security import AuthenticatedIdentity, verify_token
from repositories.session_repository import (
    LimeSurveySessionRecord,
    SESSION_ACTIVITY_LEASE_SECONDS,
    session_repository,
)
from services.limesurvey_client import LimeSurveyClient
from services.remote_call_executor import drain_remote_calls, request_remote_calls


_active_session: ContextVar[tuple[str, LimeSurveySessionRecord] | None] = ContextVar("active_limesurvey_session", default=None)
_cleanup_tasks: set[asyncio.Task] = set()
logger = logging.getLogger(__name__)


async def store_limesurvey_session(
    local_session_id: str,
    *,
    url: str,
    username: str,
    remote_session_key: str,
    owner: AuthenticatedIdentity,
) -> None:
    """Persist a remote session under a local UUID bound to its caller."""
    await session_repository.save(local_session_id, LimeSurveySessionRecord(
        url=url,
        username=username,
        remote_session_key=remote_session_key,
        owner_subject=owner.subject,
        owner_issuer=owner.issuer,
        expires_at=time.time() + LS_SESSION_TTL_SECONDS,
    ))


async def _authorized_record(
    local_session_id: str,
    owner: AuthenticatedIdentity,
) -> LimeSurveySessionRecord:
    active = _active_session.get()
    record = active[1] if active and active[0] == local_session_id else await session_repository.find(local_session_id)
    if record is None:
        raise HTTPException(status_code=401, detail={
            "code": "LS_SESSION_EXPIRED",
            "message": "LimeSurvey session was not found or has expired. Open a new session.",
        })
    if (
        record.owner_subject != owner.subject
        or record.owner_issuer != owner.issuer
    ):
        raise HTTPException(
            status_code=403,
            detail="LimeSurvey session belongs to another authenticated identity",
        )
    return record


async def resume_limesurvey_client(
    local_session_id: str,
    owner: AuthenticatedIdentity,
) -> LimeSurveyClient:
    """Clone a client for work admitted by this request, or authorize a new use."""
    record = await _authorized_record(local_session_id, owner)
    return LimeSurveyClient.from_session_key(
        url=record.url,
        username=record.username,
        session_key=record.remote_session_key,
    )


async def active_limesurvey_session(
    session_key: str = Header(..., alias="X-LimeSurvey-Session"),
    auth: AuthenticatedIdentity = Depends(verify_token),
):
    """Request-scoped dependency: admitted work may finish after login expiry.

    FastAPI's request scope includes consuming StreamingResponse. Its child
    survey tasks inherit the record, but each resume creates its own client.
    """
    try:
        record = await _authorized_record(session_key, auth)
        if not await session_repository.renew_activity(session_key, admit=True):
            raise HTTPException(status_code=401, detail={
                "code": "LS_SESSION_EXPIRED", "message": "LimeSurvey session expired before the operation started.",
            })
    except HTTPException:
        raise
    except Exception as exc:
        from services.error_mapper import raise_limesurvey_error
        await raise_limesurvey_error(session_key, exc, "authorizing LimeSurvey session activity")

    request_task = asyncio.current_task()

    async def renew():
        try:
            while True:
                await asyncio.sleep(SESSION_ACTIVITY_LEASE_SECONDS / 3)
                if not await session_repository.renew_activity(session_key):
                    raise RuntimeError("Session activity lease no longer exists")
        except Exception as exc:
            # Do not continue dispatching work if its cleanup protection is lost.
            logger.warning(
                "Session activity renewal failed code=%s stage=session-activity-renewal error=%s",
                "IMPORTER_REDIS_UNAVAILABLE" if isinstance(exc, RedisError) else "LS_SESSION_EXPIRED",
                type(exc).__name__,
            )
            request_task.cancel()

    heartbeat = asyncio.create_task(renew())
    calls = set()
    session_token = _active_session.set((session_key, record))
    calls_token = request_remote_calls.set(calls)
    try:
        yield auth
    finally:
        _active_session.reset(session_token)
        request_remote_calls.reset(calls_token)

        async def finish():
            try:
                # Cancellation cannot stop an HTTP worker already dispatched.
                await drain_remote_calls(calls)
            finally:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)

        cleanup = asyncio.create_task(finish())
        _cleanup_tasks.add(cleanup)
        cleanup.add_done_callback(_cleanup_tasks.discard)
        await asyncio.shield(cleanup)


async def delete_limesurvey_session(local_session_id: str) -> None:
    """Remove one local-to-remote session association."""
    await session_repository.delete(local_session_id)
