"""Recheck the whole visible population before selecting calibration surveys."""

import argparse
import asyncio
import getpass
import json
import logging
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.limesurvey_url import validate_limesurvey_url
from infrastructure.redis_client import initialize_redis, close_redis
from services.calibration_plan import representative_sample
from services.concurrency_calibration import measure_batch
from services.limesurvey_client import LimeSurveyClient
from services.remote_call_executor import run_remote_call, drain_remote_calls


async def census(args, password):
    api = None
    try:
        url = validate_limesurvey_url(args.url)
        await initialize_redis()
        api = LimeSurveyClient(url, args.username)
        await run_remote_call(api, api.open, password)
        password = None
        rows = await run_remote_call(api, api.survey.list_surveys)
        ids = [int(row["sid"]) for row in rows]
        if args.surveys:
            if not set(args.surveys).issubset(ids):
                raise ValueError("Survey not visible to this account")
            ids = args.surveys
        print(json.dumps({"event": "population", "surveyCount": len(ids)}), flush=True)
        result = await measure_batch(api, ids, (4, args.limit, args.limit),
                                     progress=lambda event: print(json.dumps(event), flush=True),
                                     continue_source_errors=True)
        # Detailed per-call traces stay in memory; persist only metrics, hashes,
        # diagnostics and population characteristics, not survey contents.
        result.pop("calls", None)
        records = []
        excluded = []
        for entry in result["surveys"]:
            if entry["status"] != "ok":
                excluded.append({"sid": entry["sid"], "status": entry["status"], "reason": entry.get("error")})
                continue
            metrics = entry["sourceMetrics"]
            records.append({"sid": entry["sid"],
                            "questionCount": metrics["topLevelQuestions"] + metrics["childQuestions"],
                            "types": metrics["detectedTypes"], "groupCount": entry["groupCount"],
                            "conditions": metrics["conditionsDetected"], "validations": metrics["validationQuestions"],
                            "languageCount": entry["languageCount"]})
        result["selection"] = representative_sample(records)
        result["excluded"] = excluded
        result["populationFullyChecked"] = not any(e["status"] == "skipped" for e in result["surveys"])
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2))
        print(json.dumps({"event": "census-result", "populationCount": len(ids), "usable": len(records),
                          "excluded": excluded, "path": str(args.output)}), flush=True)
        return 0 if result["populationFullyChecked"] and not result["metrics"]["errors"] else 1
    finally:
        await drain_remote_calls()
        try:
            if api is not None and api._client is not None:
                await run_remote_call(api, api.close)
        finally:
            await close_redis()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True)
    parser.add_argument("--username", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--limit", type=int, required=True, help="Positive shared RPC ceiling N; uses the fixed (4,N,N) policy")
    parser.add_argument("--surveys", type=int, nargs="+", help="Resume specified pending surveys after investigating a stopped census")
    args = parser.parse_args()
    if args.limit < 1:
        parser.error("--limit must be positive")
    logging.disable(logging.CRITICAL)
    sys.exit(asyncio.run(census(args, getpass.getpass("LimeSurvey password (not stored): "))))
