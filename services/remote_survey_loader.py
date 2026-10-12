"""Load complete LimeSurvey question data with bounded remote work and caching.

This module owns the orchestration needed to turn one survey id into the raw,
enriched question rows consumed by the SurveyStructure builder. HTTP concerns
such as headers, JWT validation and status codes remain in the routers.
"""

from __future__ import annotations

import asyncio
import logging
from functools import partial
from typing import Any, Dict, Optional

from core.account_identity import account_cache_id
from core.config import LS_REMOTE_MAX_ATTEMPTS, LS_SURVEY_MAX_CONCURRENT_CALLS
from repositories.cache_repository import cache_repository
from schemas import QuestionsResp
from services.limesurvey_fetchers import call_with_retry, make_fetchers
from services.round_robin import round_robin
from services.survey_structure import SurveyStructureSourceError


logger = logging.getLogger("uvicorn.error")
QUESTIONS_CACHE_TTL_SECONDS = 600


class SurveyGroupsNotFoundError(LookupError):
    """The requested survey does not contain question groups."""


def build_grouped_questions_cache_key(
    api: Any,
    sid: int,
    language: Optional[str] = None,
) -> str:
    """Return a cache key scoped to one LimeSurvey account and survey.

    Survey ids are only unique inside one LimeSurvey installation. The URL and
    username therefore participate in a SHA-256 digest, but neither they nor
    the remote session key are exposed in the Redis key.
    """
    account_hash = account_cache_id(api)
    language_key = (language or "auto").strip().lower()
    return f"survey:questions:groups:props:v2:{account_hash}:{sid}:{language_key}"


async def load_questions(
    api: Any,
    sid: int,
    language: Optional[str] = None,
    survey_groups: Optional[QuestionsResp] = None,
    refresh: bool = False,
    *,
    question_concurrency: Optional[int] = None,
    cache_result: bool = True,
) -> QuestionsResp:
    """Load and enrich all questions for one LimeSurvey survey.

    Reuse a short-lived account/language-specific cache when available. On a
    cache miss, use the configured concurrency limit to bound remote calls
    with a semaphore, retry temporary network failures, merge group relevance
    with question data and cache the completed result.
    """
    cache_key = build_grouped_questions_cache_key(api, sid, language)
    cached_questions = None if refresh else await cache_repository.get_json(cache_key)
    if isinstance(cached_questions, list):
        logger.info(
            "grouped_questions cache hit sid=%s cache_key=%s questions=%s",
            sid,
            cache_key,
            len(cached_questions),
        )
        return cached_questions

    concurrency = LS_SURVEY_MAX_CONCURRENT_CALLS if question_concurrency is None else question_concurrency
    if concurrency < 1:
        raise ValueError("Question concurrency must be positive")
    semaphore = None if round_robin.get() else asyncio.Semaphore(concurrency)
    max_attempts = LS_REMOTE_MAX_ATTEMPTS

    logger.info("grouped_questions cache miss sid=%s cache_key=%s", sid, cache_key)
    if survey_groups is None:
        survey_groups = await call_with_retry(
            partial(api.survey.list_groups, sid, language), None, api, max_attempts,
        )
    if not survey_groups:
        raise SurveyGroupsNotFoundError(f"No groups found for survey ID {sid}")

    logger.info(
        "grouped_questions loading sid=%s groups=%s semaphore=%s max_attempts=%s",
        sid,
        len(survey_groups),
        concurrency,
        max_attempts,
    )
    fetch_questions, fetch_properties = make_fetchers(api)
    group_results = await gather_cancel_on_error(*(
        _load_group_questions(
            sid=sid,
            group=group,
            semaphore=semaphore,
            max_attempts=max_attempts,
            fetch_questions=fetch_questions,
            fetch_properties=fetch_properties,
            language=language,
        )
        for group in survey_groups
    ))
    questions = [question for group_result in group_results for question in group_result]
    # Some LS rows point to a stale/missing group but still belong to a question.
    # Fetch their full properties: the embedded summary lacks order and relevance.
    known_ids = {str(question["qid"]) for question in questions}
    missing_children = {}
    for question in questions:
        children = question.get("subquestions")
        if isinstance(children, dict):
            for child_id in children:
                if str(child_id) not in known_ids:
                    missing_children[str(child_id)] = str(question["qid"])
    child_results = await gather_cancel_on_error(*(
        fetch_properties(child_id, semaphore, max_attempts, language)
        for child_id in missing_children
    ))
    for (child_id, parent_id), child in zip(missing_children.items(), child_results):
        if (str(child.get("qid")) != child_id or str(child.get("parent_qid")) != parent_id
                or str(child.get("sid")) != str(sid)):
            raise SurveyStructureSourceError(
                f"Subquestion {child_id} does not belong to question {parent_id} in survey {sid}."
            )
        questions.append(child)
    logger.info("grouped_questions loaded sid=%s questions=%s", sid, len(questions))

    if cache_result:
        await cache_repository.set_json(cache_key, questions, QUESTIONS_CACHE_TTL_SECONDS)
    if questions:
        logger.info(
            "grouped_questions cache set sid=%s cache_key=%s ttl_seconds=%s",
            sid,
            cache_key,
            QUESTIONS_CACHE_TTL_SECONDS,
        )

    return questions


async def _load_group_questions(
    sid: int,
    group: Dict[str, Any],
    semaphore: asyncio.Semaphore,
    max_attempts: int,
    fetch_questions,
    fetch_properties,
    language: Optional[str] = None,
) -> QuestionsResp:
    """Load one group's questions and enrich each one with its properties.

    Any failed property request aborts the load. A missing question is not a
    complete survey and must never enter the completed-question cache.
    """
    group_id = group["gid"]
    group_relevance = str(group.get("grelevance") or "1").strip() or "1"

    logger.info("group_processing start sid=%s gid=%s", sid, group_id)
    group_questions = await fetch_questions(
        sid,
        group_id,
        semaphore,
        max_attempts,
        language,
    )
    logger.info(
        "group_processing fetched questions sid=%s gid=%s count=%s",
        sid,
        group_id,
        len(group_questions),
    )
    if not group_questions:
        logger.warning("group_processing empty group sid=%s gid=%s", sid, group_id)
        return []

    tasks = [
        fetch_properties(question["qid"], semaphore, max_attempts, language)
        for question in group_questions
    ]
    results = await gather_cancel_on_error(*tasks)

    enriched_questions: QuestionsResp = []
    for question, result in zip(group_questions, results):
        enriched_questions.append({
            **question,
            **result,
            "grelevance": group_relevance,
            "full_condition": (
                f"({group_relevance}) AND ({result.get('condition', '1')})"
            ),
        })

    logger.info(
        "group_processing done sid=%s gid=%s enriched_questions=%s skipped_questions=%s",
        sid,
        group_id,
        len(enriched_questions),
        len(group_questions) - len(enriched_questions),
    )
    return enriched_questions


async def gather_cancel_on_error(*coroutines):
    """Do not leave sibling fetches launching requests after an import failed."""
    tasks = [asyncio.create_task(coroutine) for coroutine in coroutines]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
