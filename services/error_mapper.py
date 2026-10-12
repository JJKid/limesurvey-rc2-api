"""
Error mapping for LimeSurvey integration.

This module centralizes translation of low-level network/SDK failures into a
stable API contract consumed by the frontend.
"""

import re

from fastapi import HTTPException
import requests
from redis.exceptions import RedisError

from citric.exceptions import (
    InvalidJSONResponseError,
    LimeSurveyApiError,
    LimeSurveyStatusError,
    RPCInterfaceNotEnabledError,
)

from services.limesurvey_session_service import delete_limesurvey_session
from repositories.concurrency_repository import ConcurrencyWaitTimeout


def is_limesurvey_timeout(error: Exception) -> bool:
    return isinstance(error, (TimeoutError, requests.Timeout)) or any(
        pattern in str(error).lower() for pattern in ("read timed out", "connect timeout", "timed out")
    )


def is_limesurvey_remote_unreachable(error: Exception) -> bool:
    """
    Classify connectivity failures towards remote LimeSurvey.
    """
    if is_limesurvey_timeout(error):
        return False
    if isinstance(error, requests.ConnectionError):
        return True

    error_text = str(error).lower()
    unreachable_patterns = [
        "connection refused",
        "failed to establish a new connection",
        "max retries exceeded",
        "all connection attempts failed",
        "network is unreachable",
        "connection aborted",
        "name or service not known",
        "failed to resolve",
        "temporary failure in name resolution",
        "nodename nor servname provided",
    ]
    return any(pattern in error_text for pattern in unreachable_patterns)


async def raise_limesurvey_error(session_key: str, error: Exception, context: str) -> None:
    """
    Raise a normalized HTTPException with one of these codes:
      - LS_SESSION_EXPIRED (401)
      - IMPORTER_REDIS_UNAVAILABLE (503)
      - LS_UNREACHABLE (503)
      - LS_REMOTE_TIMEOUT (504)
      - LS_REMOTE_CONTROL_UNAVAILABLE (502)
      - LS_REMOTE_REJECTED_REQUEST (502)
      - LS_UNKNOWN (500)
    """
    error_text = str(error)
    normalized_error = error_text.casefold()
    error_code = str(getattr(error, "error_code", "") or "").casefold()
    diagnostics = {"task": context, **getattr(error, "ls_context", {})}

    if isinstance(error, RedisError):
        raise HTTPException(status_code=503, detail={
            "code": "IMPORTER_REDIS_UNAVAILABLE",
            "message": "The importer's local Redis state is unavailable. Retry the request.",
            "detail": f"{context}: {type(error).__name__}",
            **diagnostics,
        }) from error

    session_expired_patterns = (
        r"invalid\s+session\s+key",
        r"session\s+key[^.]*invalid",
        r"session[^.]*expired",
    )
    structured_status_error = isinstance(error, LimeSurveyStatusError)
    if structured_status_error and error_code == "err_invalid_survey":
        raise HTTPException(status_code=404, detail={
            "code": "LS_SURVEY_NOT_FOUND",
            "message": "LimeSurvey did not find an accessible survey with this identifier.",
            **diagnostics,
        }) from error
    if structured_status_error and error_code == "err_no_permission":
        raise HTTPException(status_code=403, detail={
            "code": "LS_SURVEY_ACCESS_DENIED",
            "message": "The connected LimeSurvey account cannot perform this operation.",
            **diagnostics,
        }) from error
    if structured_status_error and error_code == "err_invalid_language":
        raise HTTPException(status_code=400, detail={
            "code": "LS_LANGUAGE_NOT_AVAILABLE",
            "message": "The requested language is not available in this LimeSurvey survey.",
            **diagnostics,
        }) from error
    if structured_status_error and normalized_error.split(" (error code:", 1)[0].strip() == "no groups found":
        raise HTTPException(status_code=422, detail={
            "code": "LS_SURVEY_NO_GROUPS",
            "message": "LimeSurvey returned no question groups for this survey and language.",
            "detail": f"{context}: {error_text}",
            **diagnostics,
        })
    if structured_status_error and "survey table does not exist" in normalized_error:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "LS_RESPONSE_TABLE_MISSING",
                "message": "LimeSurvey has no response table for this survey. Check whether it was activated or its responses were archived.",
                "detail": error_text,
            },
        )

    structured_session_error = structured_status_error and any(
        token in error_code for token in ("invalid_session", "session_expired", "invalidsession")
    )
    if structured_session_error or any(re.search(pattern, normalized_error) for pattern in session_expired_patterns):
        await delete_limesurvey_session(session_key)
        raise HTTPException(
            status_code=401,
            detail={
                "code": "LS_SESSION_EXPIRED",
                "message": "LimeSurvey session expired. Please login again.",
                "detail": error_text,
            },
        )

    if isinstance(error, ConcurrencyWaitTimeout):
        raise HTTPException(status_code=504, detail={
            "code": "LS_CONCURRENCY_WAIT_TIMEOUT",
            "message": "No remote call slot became available before the capacity wait deadline.",
            "detail": f"{context}: waiting for shared remote-call capacity.",
            **diagnostics,
        })

    if is_limesurvey_timeout(error):
        raise HTTPException(status_code=504, detail={
            "code": "LS_REMOTE_TIMEOUT",
            "message": "LimeSurvey did not respond within the remote request deadline.",
            "detail": f"{context}: {error_text}",
            **diagnostics,
        })

    if is_limesurvey_remote_unreachable(error):
        raise HTTPException(
            status_code=503,
            detail={
                "code": "LS_UNREACHABLE",
                "message": "LimeSurvey remote is unreachable.",
                "detail": f"{context}: {error_text}",
            },
        )

    if isinstance(error, (RPCInterfaceNotEnabledError, InvalidJSONResponseError)):
        raise HTTPException(
            status_code=502,
            detail={
                "code": "LS_REMOTE_CONTROL_UNAVAILABLE",
                "message": "LimeSurvey RemoteControl 2 is disabled or did not return JSON.",
                "detail": error_text,
            },
        )

    if isinstance(error, (LimeSurveyStatusError, LimeSurveyApiError)):
        raise HTTPException(
            status_code=502,
            detail={
                "code": "LS_REMOTE_REJECTED_REQUEST",
                "message": "LimeSurvey rejected the RemoteControl 2 request.",
                "detail": error_text,
            },
        )

    raise HTTPException(
        status_code=500,
        detail={
            "code": "LS_UNKNOWN",
            "message": f"Unexpected LimeSurvey error while {context}.",
            "detail": error_text,
        },
    )
