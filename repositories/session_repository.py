"""Persist local UUID to remote LimeSurvey session mappings."""

from dataclasses import asdict, dataclass
import json
import time
from typing import Dict, Optional

from core.config import ALLOW_IN_MEMORY_STATE, LS_SESSION_TTL_SECONDS
from repositories.cache_repository import cache_repository
from infrastructure.redis_client import get_redis_client


@dataclass(frozen=True)
class LimeSurveySessionRecord:
    """Data required to resume one remote session without storing a password."""

    url: str
    username: str
    remote_session_key: str
    owner_subject: str
    owner_issuer: str
    expires_at: float


_memory_sessions: Dict[str, LimeSurveySessionRecord] = {}
_memory_cleanup_deadlines: Dict[str, float] = {}
SESSION_EXPIRATION_INDEX = "ls:session-expirations"
SESSION_CLEANUP_GRACE_SECONDS = 300
SESSION_ACTIVITY_LEASE_SECONDS = 60

# expires_at remains the admission deadline; the index only schedules cleanup.
_RENEW_ACTIVITY = """
local raw = redis.call('GET', KEYS[1])
local score = redis.call('ZSCORE', KEYS[2], ARGV[1])
if not raw or not score then return 0 end
if ARGV[5] == '1' and cjson.decode(raw).expires_at <= tonumber(ARGV[2]) then return 0 end
local deadline = math.max(tonumber(score), tonumber(ARGV[2]) + tonumber(ARGV[3]))
redis.call('ZADD', KEYS[2], deadline, ARGV[1])
redis.call('EXPIREAT', KEYS[1], math.ceil(deadline + tonumber(ARGV[4])))
return 1
"""

_TAKE_EXPIRED = """
local expired = {}
for _, id in ipairs(redis.call('ZRANGEBYSCORE', KEYS[1], 0, ARGV[1])) do
    local key = ARGV[2] .. id
    local raw = redis.call('GET', key)
    redis.call('ZREM', KEYS[1], id)
    redis.call('DEL', key)
    if raw then table.insert(expired, id); table.insert(expired, raw) end
end
return expired
"""


def session_cache_key(local_session_id: str) -> str:
    """Build the private Redis key for one opaque local UUID."""
    return f"ls:session:{local_session_id}"


class SessionRepository:
    """Store sessions in Redis, with an explicit development-only fallback."""

    async def save(self, local_session_id: str, record: LimeSurveySessionRecord) -> None:
        await cache_repository.set_json(
            session_cache_key(local_session_id),
            asdict(record),
            LS_SESSION_TTL_SECONDS + SESSION_CLEANUP_GRACE_SECONDS,
        )
        await cache_repository.add_expiration(
            SESSION_EXPIRATION_INDEX,
            local_session_id,
            record.expires_at,
        )
        if ALLOW_IN_MEMORY_STATE:
            _memory_sessions[local_session_id] = record
            _memory_cleanup_deadlines[local_session_id] = record.expires_at

    async def find(self, local_session_id: str) -> Optional[LimeSurveySessionRecord]:
        raw = await cache_repository.get_json(session_cache_key(local_session_id))
        if isinstance(raw, dict):
            try:
                record = LimeSurveySessionRecord(**raw)
                return record if record.expires_at > time.time() else None
            except TypeError:
                return None
        if not ALLOW_IN_MEMORY_STATE:
            return None
        fallback = _memory_sessions.get(local_session_id)
        if not fallback:
            return None
        if fallback.expires_at <= time.time():
            return None
        return fallback

    async def delete(self, local_session_id: str) -> None:
        await cache_repository.delete(session_cache_key(local_session_id))
        await cache_repository.remove_expiration(SESSION_EXPIRATION_INDEX, local_session_id)
        _memory_sessions.pop(local_session_id, None)
        _memory_cleanup_deadlines.pop(local_session_id, None)

    async def renew_activity(self, local_session_id: str, *, admit: bool = False) -> bool:
        """Defer cleanup for admitted work, never extending authorization.

        Completion stops renewal instead of reducing a shared deadline: another
        request may still use this session. A crashed worker loses its lease.
        """
        now = time.time()
        client = get_redis_client()
        if client is not None:
            return bool(await client.eval(
                _RENEW_ACTIVITY, 2, session_cache_key(local_session_id),
                SESSION_EXPIRATION_INDEX, local_session_id, now,
                SESSION_ACTIVITY_LEASE_SECONDS, SESSION_CLEANUP_GRACE_SECONDS, int(admit),
            ))
        if not ALLOW_IN_MEMORY_STATE:
            return False
        record = _memory_sessions.get(local_session_id)
        if record is None or (admit and record.expires_at <= now):
            return False
        _memory_cleanup_deadlines[local_session_id] = max(
            _memory_cleanup_deadlines[local_session_id], now + SESSION_ACTIVITY_LEASE_SECONDS,
        )
        return True

    async def take_expired(self, now: Optional[float] = None) -> list[tuple[str, LimeSurveySessionRecord]]:
        current = time.time() if now is None else now
        client = get_redis_client()
        if client is not None:
            # Renewal and claim cannot interleave between inspecting and deleting.
            values = await client.eval(_TAKE_EXPIRED, 1, SESSION_EXPIRATION_INDEX, current, session_cache_key(""))
            expired = []
            for identifier, raw in zip(values[::2], values[1::2]):
                _memory_sessions.pop(identifier, None)
                _memory_cleanup_deadlines.pop(identifier, None)
                try:
                    expired.append((identifier, LimeSurveySessionRecord(**json.loads(raw))))
                except (TypeError, json.JSONDecodeError):
                    continue
            return expired
        if not ALLOW_IN_MEMORY_STATE:
            return []
        identifiers = [identifier for identifier, deadline in _memory_cleanup_deadlines.items() if deadline <= current]
        expired = [(identifier, _memory_sessions.pop(identifier)) for identifier in identifiers]
        for identifier in identifiers:
            _memory_cleanup_deadlines.pop(identifier, None)
        return expired

    def clear_memory_for_tests(self) -> None:
        _memory_sessions.clear()
        _memory_cleanup_deadlines.clear()


session_repository = SessionRepository()
