"""Build a complete SurveyLoadResult from one live LimeSurvey survey."""

from __future__ import annotations

import asyncio
import re
import hashlib
import json
from collections import Counter
import logging
from functools import partial
from typing import Any, Dict, Optional

from core.config import LS_REMOTE_MAX_ATTEMPTS, LS_SURVEY_LOAD_TIMEOUT_SECONDS, LS_SERVER_MAX_CONCURRENT_CALLS
from core.account_identity import server_concurrency_id
from services.remote_survey_loader import load_questions, gather_cancel_on_error
from services.limesurvey_fetchers import call_with_retry
from services.survey_structure import build_survey_structure
from services.survey_languages import SurveyLanguageError
from services.concurrency_measurements import measurements, survey_id
from services.round_robin import round_robin, server_dispatcher


logger = logging.getLogger("uvicorn.error")

SURVEY_WIZARD_SETTINGS = [
    "sid",
    "active",
    "format",
    "showwelcome",
    "showprogress",
    "allowprev",
    "questionindex",
    "navigationdelay",
    "showgroupinfo",
    "language",
    "additional_languages",
]

SURVEY_LANGUAGE_SETTINGS = [
    "surveyls_title",
    "surveyls_description",
    "surveyls_welcometext",
    "surveyls_endtext",
    "surveyls_policy_notice",
]


class SurveyLoadTimeoutError(TimeoutError):
    """The whole preview expired; distinct from any individual RPC timeout."""

    def __init__(self, context):
        super().__init__('Survey preview deadline exceeded')
        self.context = context


async def load_remote_survey_structure(
    api: Any,
    sid: int,
    language: Optional[str] = None,
    refresh: bool = False,
    *,
    question_concurrency: Optional[int] = None,
    cache_result: bool = True,
    timeout_seconds: Optional[float] = LS_SURVEY_LOAD_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    """Load remote survey parts, normalize them, and enforce a total timeout."""
    identity = survey_id.set(str(sid))
    dispatcher_token = None
    # Explicit question_concurrency belongs to the archived calibration path.
    # Ordinary structure imports use only the server's shared N.
    if round_robin.get() is None and question_concurrency is None:
        dispatcher_token = round_robin.set(server_dispatcher(server_concurrency_id(api), LS_SERVER_MAX_CONCURRENT_CALLS))
    progress = {"sid": str(sid), "language": language or "auto", "stage": "survey-properties",
                "operation": "load-survey-structure", "timeoutSeconds": timeout_seconds}
    try:
        return await asyncio.wait_for(
            _load_remote_survey_structure(api, sid, language, refresh, question_concurrency, cache_result, progress),
            timeout=timeout_seconds,
        )
    except asyncio.TimeoutError as exc:
        if getattr(exc, 'ls_context', None):
            raise
        raise SurveyLoadTimeoutError(progress) from exc
    finally:
        if dispatcher_token is not None:
            round_robin.reset(dispatcher_token)
        survey_id.reset(identity)


async def _load_remote_survey_structure(
    api: Any,
    sid: int,
    language: Optional[str],
    refresh: bool,
    question_concurrency: Optional[int] = None,
    cache_result: bool = True,
    progress: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    progress = progress if progress is not None else {}
    survey_properties = await _get_survey_properties(api, sid)
    selected_language = language or survey_properties.get("language")
    progress.update(language=selected_language, stage="groups-and-language-properties")
    available_languages = _available_languages(survey_properties)
    if language and language not in available_languages:
        raise SurveyLanguageError(f"Language {language} is not available ({', '.join(available_languages)}).")

    language_properties, groups = await gather_cancel_on_error(
        _get_language_properties(api, sid, selected_language),
        _list_groups(api, sid, selected_language),
    )
    calibration_options = {} if question_concurrency is None and cache_result else {
        "question_concurrency": question_concurrency, "cache_result": cache_result,
    }
    progress['stage'] = 'questions-and-properties'
    questions = await load_questions(
        api=api,
        sid=sid,
        language=selected_language,
        survey_groups=groups,
        refresh=refresh,
        **calibration_options,
    )

    question_type_counts = Counter(str(question.get("type") or "") for question in questions)
    logger.info(
        "survey_structure normalized sid=%s groups=%s questions=%s language=%s question_types=%s",
        sid,
        len(groups),
        len(questions),
        selected_language,
        dict(question_type_counts),
    )

    source_payload = {
        "survey": survey_properties,
        "language": language_properties,
        "groups": groups,
        "questions": questions,
        "source": {
            "selectedLanguage": selected_language,
            "availableLanguages": available_languages,
        },
        "completion_context": _build_response_state({**survey_properties, "language": selected_language}, language_properties),
    }
    collector = measurements.get()
    if collector is not None:
        collector.source_fingerprints[str(sid)] = hashlib.sha256(
            json.dumps(source_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        ).hexdigest()
    progress['stage'] = 'survey-structure-normalization'
    return await asyncio.to_thread(build_survey_structure, source_payload, source_format="remotecontrol")


def _build_response_state(
    survey_properties: Dict[str, Any],
    language_properties: Dict[str, Any],
) -> Dict[str, Any]:
    """Represent whether the current LimeSurvey survey accepts responses."""
    is_active = str(survey_properties.get("active") or "").strip().upper() == "Y"
    return {
        "active": is_active,
        "canSaveResponses": is_active,
        "submitMode": "submit" if is_active else "submit_preview",
        "language": survey_properties.get("language"),
        "endText": language_properties.get("surveyls_endtext", "") or "",
        "warningCodes": [] if is_active else ["SURVEY_NOT_ACTIVE_PREVIEW"],
        "didNotSaveCode": None if is_active else "SURVEY_NOT_ACTIVE_NOT_RECORDED",
    }


async def _get_survey_properties(api: Any, sid: int) -> Dict[str, Any]:
    return await call_with_retry(
        partial(api.survey.get_survey_properties, sid, SURVEY_WIZARD_SETTINGS),
        None, api, LS_REMOTE_MAX_ATTEMPTS,
    )


async def _get_language_properties(
    api: Any,
    sid: int,
    language: Optional[str],
) -> Dict[str, Any]:
    return await call_with_retry(
        partial(api.survey.get_language_properties, sid, SURVEY_LANGUAGE_SETTINGS, language),
        None, api, LS_REMOTE_MAX_ATTEMPTS,
    )


async def _list_groups(api: Any, sid: int, language: Optional[str]) -> list[Dict[str, Any]]:
    return await call_with_retry(
        partial(api.survey.list_groups, sid, language),
        None, api, LS_REMOTE_MAX_ATTEMPTS,
    )


def _available_languages(survey_properties: Dict[str, Any]) -> list[str]:
    values: list[str] = []
    base_language = str(survey_properties.get("language") or "").strip()
    if base_language:
        values.append(base_language)
    additional = survey_properties.get("additional_languages")
    candidates = additional if isinstance(additional, list) else re.split(
        r"[\s,;]+", str(additional or "").strip()
    )
    for candidate in candidates:
        normalized = str(candidate or "").strip()
        if normalized and normalized not in values:
            values.append(normalized)
    return values
