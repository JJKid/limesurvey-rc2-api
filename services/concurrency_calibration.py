"""Explicit full-survey calibration using the production loader and shared cap.

No MongoDB calls, response exports, persisted survey payloads or cache writes.
The CLI controls candidates; imports never start these experiments on login.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from datetime import datetime, timezone

from core.account_identity import account_cache_id, server_concurrency_id
from repositories.concurrency_repository import calibration_server_limit
from services.concurrency_measurements import CallMeasurements, measurements, survey_id, summarize_calls
from services.remote_call_executor import drain_remote_calls
from services.limesurvey_client import LimeSurveyClient
from services.remote_survey_structure_loader import load_remote_survey_structure
from services.remote_survey_loader import SurveyGroupsNotFoundError
from services.round_robin import RoundRobinSlots, round_robin
from services.survey_structure import SurveyStructureContractError, SurveyStructureSourceError


async def measure_batch(api, sids, triplet, language=None, progress=None, *, continue_source_errors=False,
                        stop_on_call_error=True, use_round_robin=False):
    """Measure full download + normalization + contract validation, not BFF/UI."""
    surveys, questions, total = triplet
    legacy_reference = not use_round_robin and tuple(triplet) == (4, 3, 8)
    if use_round_robin:
        surveys = len(sids)
    if any(not isinstance(value, int) or value < 1 for value in triplet):
        raise ValueError("All three concurrency limits must be positive integers")
    if len(set(sids)) != len(sids) or not sids:
        raise ValueError("Choose distinct survey IDs")
    collector = CallMeasurements(stop_on_call_error=stop_on_call_error)
    token = measurements.set(collector)
    entries = []
    clients = []
    remaining = iter(sids)
    started = time.perf_counter()
    started_at = datetime.now(timezone.utc).isoformat()
    dispatcher = RoundRobinSlots(server_concurrency_id(api), total) if use_round_robin else None
    rr_token = round_robin.set(dispatcher)

    async def worker():
        for sid in remaining:
            if collector.stop_requested:
                return
            sid_token = survey_id.set(str(sid))
            entry = {"sid": str(sid), "status": "failed"}
            # The API reconstructs a Citric/HTTP client per incoming survey
            # request. Share its RC2 login, not a long-lived HTTP connection pool.
            survey_api = LimeSurveyClient.from_session_key(api.url, api.username, api.session_key)
            clients.append(survey_api)
            survey_started = time.perf_counter()
            if progress:
                progress({"event": "survey-start", "sid": str(sid), "triplet": list(triplet)})
            try:
                result = await load_remote_survey_structure(
                    survey_api, int(sid), language, refresh=True,
                    question_concurrency=questions, cache_result=False,
                )
                entry.update({
                    "status": "ok",
                    "fingerprint": hashlib.sha256(json.dumps(result, sort_keys=True, separators=(",", ":"),
                                                              ensure_ascii=False).encode()).hexdigest(),
                    "sourceFingerprint": collector.source_fingerprints[str(sid)],
                    "sourceMetrics": result.get("sourceMetrics"),
                    "groupCount": len(result["survey"].get("groups", [])),
                    "languageCount": len(result["survey"].get("availableLanguages", [])) or 1,
                    "issues": [{"code": item.get("code"), "level": item.get("level")}
                               for item in result.get("issues", [])],
                })
            except asyncio.CancelledError:
                entry["error"] = "CancelledAfterStop"
                if not collector.stop_requested:
                    raise
            except Exception as exc:
                # Error messages may contain source text/URLs. Keep only type/rule.
                entry["error"] = type(exc).__name__
                if str(sid) in collector.source_fingerprints:
                    entry["sourceFingerprint"] = collector.source_fingerprints[str(sid)]
                entry["rules"] = sorted({str(e.get("rule")) for e in getattr(exc, "errors", []) if e.get("rule")})
                entry["validationReasons"] = sorted({str(e["params"]["reason"]) for e in getattr(exc, "errors", [])
                                                     if isinstance(e.get("params"), dict) and e["params"].get("reason")})
                source_failure = isinstance(exc, (SurveyStructureContractError, SurveyStructureSourceError, SurveyGroupsNotFoundError))
                entry["errorStage"] = "source-validation" if source_failure else "load"
                if not (continue_source_errors and source_failure):
                    collector.stop_requested = True
            finally:
                if entry["status"] == "ok" or str(sid) in collector.source_fingerprints:
                    survey_api.close_transport()
                entry["durationMs"] = (time.perf_counter() - survey_started) * 1000
                entries.append(entry)
                survey_id.reset(sid_token)
                if progress:
                    progress({"event": "survey-end", "sid": str(sid), "status": entry["status"],
                              "durationMs": round(entry["durationMs"])})

    try:
        async with calibration_server_limit(
            server_concurrency_id(api), total, legacy_polling=legacy_reference,
        ) as lease:
            workers = [asyncio.create_task(worker()) for _ in range(min(surveys, len(sids)))]
            batch = asyncio.gather(*workers)
            try:
                done, _ = await asyncio.wait((batch, lease), return_when=asyncio.FIRST_COMPLETED)
                if lease in done:
                    lease.result()
                await batch
            finally:
                for task in workers:
                    task.cancel()
                await asyncio.gather(*workers, return_exceptions=True)
                # Thread-backed calls retain their permits after cancellation.
                await drain_remote_calls()
                if dispatcher:
                    await dispatcher.drain()
    except asyncio.CancelledError:
        if not use_round_robin:
            raise
        collector.stop_requested = True
    finally:
        try:
            # Started HTTP calls have drained before any failed client's pool
            # is closed. Closing a transport never logs other surveys out.
            for client in clients:
                client.close_transport()
        finally:
            measurements.reset(token)
            round_robin.reset(rr_token)
    completed = {entry["sid"] for entry in entries}
    entries.extend({"sid": str(sid), "status": "skipped"} for sid in sids if str(sid) not in completed)
    return {
        "triplet": list(triplet), "startedAt": started_at,
        "accountDigest": account_cache_id(api),
        "clientLifecycle": "per-survey-http-client-shared-rc2-login",
        "callErrorPolicy": "stop-at-first-error" if stop_on_call_error else "observe-existing-retries",
        "sharedQueuePolicy": "survey-round-robin" if dispatcher else "legacy-redis-polling" if legacy_reference else "process-fifo-before-redis",
        "admittedSurveys": surveys,
        "independentPerSurveyLimit": None if dispatcher else questions,
        "durationMs": (time.perf_counter() - started) * 1000,
        "surveys": entries, "calls": collector.calls,
        "metrics": summarize_calls(collector.calls),
        "perSurveyMetrics": {str(sid): summarize_calls([c for c in collector.calls if c["sid"] == str(sid)]) for sid in sids},
        "complete": all(entry["status"] == "ok" for entry in entries),
    }


def same_content(reference, candidate):
    def fingerprints(run):
        return {entry["sid"]: (entry.get("sourceFingerprint"), entry.get("fingerprint"))
                for entry in run["surveys"] if entry["status"] == "ok"}
    return reference["complete"] and candidate["complete"] and fingerprints(reference) == fingerprints(candidate)
