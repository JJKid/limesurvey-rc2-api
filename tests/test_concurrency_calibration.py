import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
import pytest

from services import concurrency_calibration as calibration
from services.concurrency_measurements import measurements


@pytest.fixture(autouse=True)
def local_clients(monkeypatch):
    clients = []
    def factory(url, username, key):
        client = SimpleNamespace(url=url, username=username, session_key=key, transport_closed=False)
        client.close_transport = lambda: setattr(client, "transport_closed", True)
        clients.append(client)
        return client
    monkeypatch.setattr(calibration.LimeSurveyClient, "from_session_key", factory)
    return clients


def parent_client():
    return SimpleNamespace(url="https://ls.example/rpc", username="reader", session_key="test-key")


def test_batch_uses_read_only_fresh_loader_and_enforces_survey_workers(monkeypatch, local_clients):
    active = peak = 0

    @asynccontextmanager
    async def cap(_server, total, *, legacy_polling=False):
        assert total == 12
        assert not legacy_polling
        task = asyncio.create_task(asyncio.sleep(100))
        try:
            yield task
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def loader(api, sid, language, **kwargs):
        nonlocal active, peak
        assert kwargs == {"refresh": True, "question_concurrency": 6, "cache_result": False}
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.001)
        active -= 1
        measurements.get().source_fingerprints[str(sid)] = str(sid)
        return {"survey": {"id": str(sid)}, "sourceMetrics": {}, "issues": []}

    monkeypatch.setattr(calibration, "calibration_server_limit", cap)
    monkeypatch.setattr(calibration, "load_remote_survey_structure", loader)
    api = parent_client()
    result = asyncio.run(calibration.measure_batch(api, [1, 2, 3, 4], (3, 6, 12)))
    assert peak == 3
    assert result["complete"]
    assert result["sharedQueuePolicy"] == "process-fifo-before-redis"
    assert len(result["surveys"]) == 4
    assert "survey" not in result["surveys"][0]
    assert len({id(client) for client in local_clients}) == 4
    assert all(client.session_key == "test-key" and client.transport_closed for client in local_clients)


def test_content_comparison_detects_changes_even_with_equal_counts():
    base = {"complete": True, "surveys": [{"sid": "1", "status": "ok", "fingerprint": "a", "sourceFingerprint": "raw-a"}]}
    changed = {"complete": True, "surveys": [{"sid": "1", "status": "ok", "fingerprint": "a", "sourceFingerprint": "raw-b"}]}
    assert calibration.same_content(base, base)
    assert not calibration.same_content(base, changed)
    assert not calibration.same_content(base, {**base, "complete": False})


def test_failed_survey_stops_launching_the_rest(monkeypatch):
    visited = []

    @asynccontextmanager
    async def cap(*_, **_kwargs):
        task = asyncio.create_task(asyncio.sleep(100))
        try:
            yield task
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def loader(_api, sid, *_args, **_kwargs):
        visited.append(sid)
        raise TimeoutError("must not be included in the report")

    monkeypatch.setattr(calibration, "calibration_server_limit", cap)
    monkeypatch.setattr(calibration, "load_remote_survey_structure", loader)
    result = asyncio.run(calibration.measure_batch(parent_client(), [1, 2, 3], (1, 1, 1)))
    assert visited == [1]
    assert not result["complete"]
    assert [s["status"] for s in result["surveys"]] == ["failed", "skipped", "skipped"]


def test_census_continues_source_validation_failures_but_keeps_them_visible(monkeypatch):
    from services.survey_structure import SurveyStructureSourceError

    @asynccontextmanager
    async def cap(*_, **_kwargs):
        task = asyncio.create_task(asyncio.sleep(100))
        try:
            yield task
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def loader(_api, sid, *_args, **_kwargs):
        if sid == 1:
            raise SurveyStructureSourceError("invalid source")
        measurements.get().source_fingerprints[str(sid)] = "raw"
        return {"survey": {"id": str(sid)}, "sourceMetrics": {}, "issues": []}

    monkeypatch.setattr(calibration, "calibration_server_limit", cap)
    monkeypatch.setattr(calibration, "load_remote_survey_structure", loader)
    result = asyncio.run(calibration.measure_batch(parent_client(), [1, 2], (1, 1, 1), continue_source_errors=True))
    assert not result["complete"]
    assert result["surveys"][0]["errorStage"] == "source-validation"
    assert result["surveys"][1]["status"] == "ok"


def test_calibration_only_the_previous_reference_uses_legacy_polling(monkeypatch):
    policies = []
    question_limits = []

    @asynccontextmanager
    async def cap(_server, _total, *, legacy_polling=False):
        policies.append(legacy_polling)
        task = asyncio.create_task(asyncio.sleep(100))
        try:
            yield task
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def loader(_api, sid, *_args, **_kwargs):
        question_limits.append(_kwargs["question_concurrency"])
        measurements.get().source_fingerprints[str(sid)] = "raw"
        return {"survey": {"id": str(sid)}, "sourceMetrics": {}, "issues": []}

    monkeypatch.setattr(calibration, "calibration_server_limit", cap)
    monkeypatch.setattr(calibration, "load_remote_survey_structure", loader)

    async def run():
        reference = await calibration.measure_batch(parent_client(), [1], (4, 3, 8))
        candidate = await calibration.measure_batch(parent_client(), [1], (4, 8, 8))
        assert reference["sharedQueuePolicy"] == "legacy-redis-polling"
        assert candidate["sharedQueuePolicy"] == "process-fifo-before-redis"

    asyncio.run(run())
    assert policies == [True, False]
    assert question_limits == [3, 8]
