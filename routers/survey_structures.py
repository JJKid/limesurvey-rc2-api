"""SurveyStructure endpoints for live LimeSurvey data and uploaded .lss files."""

import asyncio
import logging
import json
import time
from typing import Any, Dict, Optional

from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from fastapi import APIRouter, Depends, File, Header, HTTPException, Query, UploadFile

from core.config import LS_SURVEY_LOAD_TIMEOUT_SECONDS, LS_SERVER_MAX_CONCURRENT_CALLS
from core.security import AuthenticatedIdentity, verify_token
from services.error_mapper import raise_limesurvey_error
from repositories.concurrency_repository import ConcurrencyWaitTimeout
from services.limesurvey_session_service import active_limesurvey_session, resume_limesurvey_client
from services.remote_survey_loader import SurveyGroupsNotFoundError
from services.remote_survey_structure_loader import load_remote_survey_structure, SurveyLoadTimeoutError, _get_survey_properties, _available_languages
from services.survey_languages import SurveyLanguageError
from services.survey_structure import (
    SurveyStructureContractError,
    SurveyStructureSourceError,
    UnsupportedQuestionDependencyError,
    survey_structure_from_lss,
)


router = APIRouter(tags=["survey-structures"])
logger = logging.getLogger("uvicorn.error")


@router.get("/survey_languages/{sid}")
async def get_survey_languages(
    sid: int,
    session_key: str = Header(..., alias="X-LimeSurvey-Session"),
    auth: AuthenticatedIdentity = Depends(active_limesurvey_session, scope="request"),
) -> Dict[str, Any]:
    """Read available languages without downloading every survey question."""
    try:
        api = await resume_limesurvey_client(session_key, auth)
        properties = await _get_survey_properties(api, sid)
        return {"baseLanguage": properties.get("language"), "availableLanguages": _available_languages(properties)}
    except Exception as exc:
        await raise_limesurvey_error(session_key, exc, f"reading survey languages for sid {sid}")


@router.get(
    "/survey_structure/{sid}",
    response_model=Dict[str, Any],
    summary="Normalize a live LimeSurvey survey",
)
async def get_survey_structure(
    sid: int,
    session_key: str = Header(..., alias="X-LimeSurvey-Session"),
    language: Optional[str] = Query(
        None,
        description="Language code to request; the survey base language is used when omitted.",
    ),
    refresh: bool = Query(
        False,
        description="Bypass the normalized-question cache and read the live survey again.",
    ),
    auth: AuthenticatedIdentity = Depends(active_limesurvey_session, scope="request"),
) -> Dict[str, Any]:
    """Return a validated SurveyLoadResult for one accessible survey id."""
    return await _load_structure(sid, session_key, auth, language, refresh, LS_SURVEY_LOAD_TIMEOUT_SECONDS)


async def _load_structure(sid, session_key, auth, language, refresh, deadline):
    try:
        api = await resume_limesurvey_client(session_key, auth)
        return await load_remote_survey_structure(api, sid, language, refresh=refresh, timeout_seconds=deadline)
    except ConcurrencyWaitTimeout as exc:
        await raise_limesurvey_error(session_key, exc, f"waiting for survey {sid}")
    except SurveyLoadTimeoutError as exc:
        raise HTTPException(
            status_code=504,
            detail={
                "code": "LS_SURVEY_LOAD_TIMEOUT",
                **exc.context,
                "detail": f"Survey {sid}: deadline exceeded during {exc.context['stage']}.",
                "message": (
                    "LimeSurvey did not provide the complete survey structure "
                    f"within {int(LS_SURVEY_LOAD_TIMEOUT_SECONDS)} seconds."
                ),
            },
        ) from exc
    except SurveyStructureContractError as exc:
        logger.exception("Remote normalization produced an invalid SurveyStructure for sid=%s", sid)
        raise HTTPException(status_code=422, detail={
            "code": "INVALID_SURVEY_STRUCTURE",
            "stage": "survey-structure-normalization",
            "message": str(exc),
            "errors": exc.errors,
            "sid": str(sid), "language": language or "auto",
        }) from exc
    except SurveyGroupsNotFoundError as exc:
        raise HTTPException(status_code=422, detail={
            "code": "LS_SURVEY_NO_GROUPS", "message": str(exc),
            "stage": "list-groups", "sid": str(sid), "language": language or "auto",
            "detail": f"Survey {sid}, language {language or 'base'}: no question groups were returned.",
        }) from exc
    except UnsupportedQuestionDependencyError as exc:
        raise HTTPException(status_code=422, detail={
            "code": "LS_UNSUPPORTED_QUESTION_TYPE", "message": str(exc),
            "stage": "survey-structure-normalization", "sid": str(sid), "language": language or "auto",
            "errors": exc.errors, "unsupported": exc.unsupported,
        }) from exc
    except (SurveyLanguageError, SurveyStructureSourceError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        exc.ls_context = {"sid": str(sid), "language": language or "auto", **getattr(exc, 'ls_context', {})}
        await raise_limesurvey_error(session_key, exc, f"normalizing survey structure for sid {sid}")


class SurveyImportBatch(BaseModel):
    sid: int = Field(gt=0)
    language: Optional[str] = Field(default=None, max_length=32)


class MultiSurveyImportRequest(BaseModel):
    surveys: list[SurveyImportBatch] = Field(min_length=1, max_length=1000)


class MultiSurveyImportResponse(StreamingResponse):
    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            # A failed send can leave the generator suspended at yield. Close it
            # now so queued surveys cancel before the session dependency drains RPCs.
            await self.body_iterator.aclose()


async def stream_structures(surveys, session_key, auth):
    """One transport for the whole selection; only remote RPCs consume N slots.

    Queued work has no 120-second wall deadline. Each dispatched RPC retains its
    connect/read timeout and bounded retries. Disconnect cancels queued work;
    already-dispatched RPCs retain their Redis permit until the HTTP call ends.
    """
    async def load(item):
        started = time.monotonic()
        try:
            result = await _load_structure(item.sid, session_key, auth, item.language, True, None)
            return {"type": "survey", "sid": str(item.sid), "result": result,
                    "fetchDurationMs": round((time.monotonic() - started) * 1000)}
        except HTTPException as error:
            return {"type": "survey", "sid": str(item.sid),
                    "error": {"status": error.status_code, "detail": error.detail},
                    "fetchDurationMs": round((time.monotonic() - started) * 1000)}

    pending = {asyncio.create_task(load(item)) for item in surveys}
    def line(value):
        return json.dumps(value, ensure_ascii=False, allow_nan=False) + "\n"
    try:
        yield line({"type": "start", "total": len(surveys), "remoteCallConcurrency": LS_SERVER_MAX_CONCURRENT_CALLS})
        completed = 0
        while pending:
            done, pending = await asyncio.wait(pending, timeout=10, return_when=asyncio.FIRST_COMPLETED)
            if not done:
                yield line({"type": "heartbeat", "completed": completed, "total": len(surveys)})
            for task in done:
                completed += 1
                yield line(task.result())
        yield line({"type": "complete", "completed": completed})
    finally:
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


@router.post("/survey_structures/batch")
async def load_structure_batch(
    body: MultiSurveyImportRequest,
    session_key: str = Header(..., alias="X-LimeSurvey-Session"),
    auth: AuthenticatedIdentity = Depends(active_limesurvey_session, scope="request"),
):
    if len({item.sid for item in body.surveys}) != len(body.surveys):
        raise HTTPException(status_code=422, detail={"code": "LS_BATCH_INVALID",
                            "stage": "batch-validation", "message": "Survey ids must be unique within a batch.",
                            "detail": "Duplicate sid in surveys; submit each survey once."})
    # Authenticate before sending streaming headers; failures remain ordinary 401/403.
    await resume_limesurvey_client(session_key, auth)
    return MultiSurveyImportResponse(stream_structures(body.surveys, session_key, auth),
                             media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@router.post(
    "/survey_structures/from-lss",
    response_model=Dict[str, Any],
    summary="Normalize an uploaded LimeSurvey .lss file",
)
async def import_lss_as_survey_structure(
    file: UploadFile = File(..., description="LimeSurvey .lss XML survey structure file"),
    language: Optional[str] = Query(None, description="Language available inside the uploaded file."),
    _auth: AuthenticatedIdentity = Depends(verify_token),
) -> Dict[str, Any]:
    """Read an .lss file without opening a remote LimeSurvey session."""
    filename = (file.filename or "").lower()
    if not filename.endswith(".lss"):
        raise HTTPException(status_code=400, detail="Expected a file with .lss extension")
    content = await file.read(20 * 1024 * 1024 + 1)
    try:
        return await asyncio.to_thread(survey_structure_from_lss, content, language)
    except UnsupportedQuestionDependencyError as exc:
        raise HTTPException(status_code=422, detail={
            "code": "LS_UNSUPPORTED_QUESTION_TYPE", "stage": "lss-normalization", "message": str(exc),
            "errors": exc.errors, "unsupported": exc.unsupported,
        }) from exc
    except (SurveyStructureSourceError, SurveyLanguageError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SurveyStructureContractError as exc:
        logger.exception("LSS normalization produced an invalid SurveyStructure file=%s", file.filename)
        raise HTTPException(status_code=422, detail={
            "code": "INVALID_SURVEY_STRUCTURE",
            "stage": "survey-structure-normalization",
            "message": str(exc),
            "errors": exc.errors,
        }) from exc
