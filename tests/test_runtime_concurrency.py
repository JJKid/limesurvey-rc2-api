"""Preserve production defaults; calibration supplies its limits and executor."""

import asyncio
import importlib
import os
import subprocess
import sys
from unittest.mock import Mock


def test_production_keeps_three_question_slots_independent_of_calibration_limit():
    result = subprocess.run(
        [sys.executable, "-c", "from core.config import LS_SERVER_MAX_CONCURRENT_CALLS, LS_SURVEY_MAX_CONCURRENT_CALLS; print(LS_SERVER_MAX_CONCURRENT_CALLS, LS_SURVEY_MAX_CONCURRENT_CALLS)"],
        env={**os.environ, "LS_SERVER_MAX_CONCURRENT_CALLS": "8", "LS_SURVEY_MAX_CONCURRENT_CALLS": "2"},
        capture_output=True, text=True, check=True,
    )
    assert result.stdout.strip() == "8 3"


def test_lifespan_preserves_loop_executor_and_drains_before_closing_redis(monkeypatch):
    module = importlib.import_module("app")
    events = []

    async def initialize():
        events.append("redis-open")

    async def reap(stop):
        await stop.wait()
        events.append("reaper-stopped")

    async def drain():
        assert await asyncio.to_thread(lambda: "finished") == "finished"
        events.append("calls-drained")

    async def close():
        events.append("redis-closed")

    monkeypatch.setattr(module, "initialize_redis", initialize)
    monkeypatch.setattr(module, "run_session_reaper", reap)
    monkeypatch.setattr(module, "drain_remote_calls", drain)
    monkeypatch.setattr(module, "close_redis", close)

    async def scenario():
        loop = asyncio.get_running_loop()
        assert await asyncio.to_thread(lambda: "ready") == "ready"
        install = Mock(side_effect=AssertionError("Application must not replace the loop executor"))
        monkeypatch.setattr(loop, "set_default_executor", install)
        async with module.lifespan(module.app):
            assert await asyncio.to_thread(lambda: "running") == "running"
        install.assert_not_called()
        assert await asyncio.to_thread(lambda: "still-open") == "still-open"
        assert events == ["redis-open", "reaper-stopped", "calls-drained", "redis-closed"]

    asyncio.run(scenario())
