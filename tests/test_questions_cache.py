import asyncio
import json
from types import SimpleNamespace

import pytest

import services.remote_survey_loader as remote_survey_loader
import services.remote_survey_structure_loader as remote_structure_loader


class _FakeRedisCache:
    def __init__(self, values):
        self.values = values
        self.saved = []

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value, ex=None):
        self.values[key] = value
        self.saved.append((key, value, ex))


class _FakeCacheRepository:
    def __init__(self, values):
        self.values = values
        self.saved = []

    async def get_json(self, key):
        value = self.values.get(key)
        return json.loads(value) if isinstance(value, str) else value

    async def set_json(self, key, value, ttl_seconds):
        self.values[key] = value
        self.saved.append((key, value, ttl_seconds))


def test_grouped_question_cache_is_scoped_by_limesurvey_account(monkeypatch):
    """Same survey ID from separate LS accounts must not return another account's cache."""
    sid = 123
    first_api = SimpleNamespace(
        url="https://first-limesurvey.example/index.php/admin/remotecontrol",
        username="first-reader",
        session_key="short-lived-first-session",
    )
    second_api = SimpleNamespace(
        url="https://second-limesurvey.example/index.php/admin/remotecontrol",
        username="second-reader",
        session_key="short-lived-second-session",
    )

    first_key = remote_survey_loader.build_grouped_questions_cache_key(first_api, sid)
    second_key = remote_survey_loader.build_grouped_questions_cache_key(second_api, sid)

    assert first_key == remote_survey_loader.build_grouped_questions_cache_key(first_api, sid)
    assert first_key != second_key
    assert "first-limesurvey.example" not in first_key
    assert "first-reader" not in first_key
    assert "short-lived-first-session" not in first_key
    assert remote_survey_loader.build_grouped_questions_cache_key(first_api, sid, "es") \
        != remote_survey_loader.build_grouped_questions_cache_key(first_api, sid, "en")

    cache = _FakeCacheRepository(
        {
            first_key: json.dumps([{"qid": "from-first-account"}]),
            second_key: json.dumps([{"qid": "from-second-account"}]),
        }
    )

    monkeypatch.setattr(remote_survey_loader, "cache_repository", cache)
    first_questions = asyncio.run(remote_survey_loader.load_questions(api=first_api, sid=sid))
    second_questions = asyncio.run(remote_survey_loader.load_questions(api=second_api, sid=sid))

    assert first_questions == [{"qid": "from-first-account"}]
    assert second_questions == [{"qid": "from-second-account"}]


def test_refresh_bypasses_grouped_question_cache_and_replaces_it(monkeypatch):
    class _SurveyOperations:
        @staticmethod
        def list_groups(_sid, _language):
            return [{"gid": "10", "grelevance": "1"}]

    api = SimpleNamespace(
        url="https://ls.example/admin/remotecontrol",
        username="reader",
        survey=_SurveyOperations(),
    )
    cache_key = remote_survey_loader.build_grouped_questions_cache_key(api, 123, "es")
    cache = _FakeCacheRepository({cache_key: [{"qid": "stale"}]})

    async def fetch_questions(_sid, _gid, _semaphore, _max_attempts, _language):
        return [{"qid": "fresh", "title": "Q1"}]

    async def fetch_properties(_qid, _semaphore, _max_attempts, _language):
        return {"condition": "1", "type": "S"}

    monkeypatch.setattr(remote_survey_loader, "cache_repository", cache)
    monkeypatch.setattr(
        remote_survey_loader,
        "make_fetchers",
        lambda _api: (fetch_questions, fetch_properties),
    )

    result = asyncio.run(remote_survey_loader.load_questions(api, 123, "es", refresh=True))

    assert result[0]["qid"] == "fresh"
    assert cache.values[cache_key][0]["qid"] == "fresh"


def test_available_languages_keeps_base_language_and_removes_duplicates():
    assert remote_structure_loader._available_languages({
        "language": "es",
        "additional_languages": "en, fr es",
    }) == ["es", "en", "fr"]


@pytest.mark.parametrize("override,expected_limit", [(None, 3), (5, 5)])
def test_remote_loader_enriches_groups_with_bounded_fetchers_and_caches(monkeypatch, override, expected_limit):
    monkeypatch.setattr(remote_survey_loader, "LS_SURVEY_MAX_CONCURRENT_CALLS", 3)
    class _SurveyOperations:
        @staticmethod
        def list_groups(sid, language):
            assert sid == 783587
            assert language == "es"
            return [{"gid": "10", "grelevance": "CONSENT == 'Y'"}]

    api = SimpleNamespace(
        url="https://ls.example/admin/remotecontrol",
        username="reader",
        survey=_SurveyOperations(),
    )
    cache = _FakeCacheRepository({})
    observed = {}

    async def fetch_questions(sid, gid, semaphore, max_attempts, language):
        observed["question_fetch"] = (sid, gid, max_attempts, language, semaphore._value)
        return [{"qid": "100", "title": "Q01"}]

    async def fetch_properties(qid, semaphore, max_attempts, language):
        observed["property_fetch"] = (qid, max_attempts, language, semaphore._value)
        return {"condition": "AGE >= 18", "type": "S"}

    monkeypatch.setattr(remote_survey_loader, "cache_repository", cache)
    monkeypatch.setattr(
        remote_survey_loader,
        "make_fetchers",
        lambda _api: (fetch_questions, fetch_properties),
    )

    result = asyncio.run(remote_survey_loader.load_questions(api, 783587, "es", question_concurrency=override))

    assert result == [{
        "qid": "100",
        "title": "Q01",
        "condition": "AGE >= 18",
        "type": "S",
        "grelevance": "CONSENT == 'Y'",
        "full_condition": "(CONSENT == 'Y') AND (AGE >= 18)",
    }]
    assert observed["question_fetch"] == (783587, "10", 2, "es", expected_limit)
    assert observed["property_fetch"] == ("100", 2, "es", expected_limit)
    assert cache.saved[0][2] == remote_survey_loader.QUESTIONS_CACHE_TTL_SECONDS


def test_remote_loader_reports_a_survey_without_groups(monkeypatch):
    class _SurveyOperations:
        @staticmethod
        def list_groups(_sid, _language):
            return []

    api = SimpleNamespace(url="https://ls.example", username="reader", survey=_SurveyOperations())
    monkeypatch.setattr(remote_survey_loader, "cache_repository", _FakeCacheRepository({}))

    try:
        asyncio.run(remote_survey_loader.load_questions(api, 123, "es"))
    except remote_survey_loader.SurveyGroupsNotFoundError as error:
        assert str(error) == "No groups found for survey ID 123"
    else:
        raise AssertionError("Expected SurveyGroupsNotFoundError")


@pytest.mark.parametrize("failure", [None, "request", "wrong-parent"])
def test_missing_group_children_are_fetched_once_with_order_and_relevance(monkeypatch, failure):
    from services.survey_structure import build_survey_structure

    api = SimpleNamespace(url="https://ls.example", username="reader")
    cache = _FakeCacheRepository({})
    calls = []
    parent = {"qid": "100", "sid": "123", "gid": "10", "parent_qid": "0",
              "title": "Antojo", "type": "F", "subquestions": {
                  "102": {"title": "A10", "question": "Pasta", "scale_id": "0"},
                  "101": {"title": "A2", "question": "Pollo", "scale_id": "0"}},
              "answeroptions": {"SQ001": {"answer": "Nunca", "order": 1}}}
    rows = {"101": {"qid": "101", "parent_qid": "100", "sid": "123", "gid": "0",
                    "title": "A2", "question": "Pollo", "question_order": "2", "relevance": "0"},
            "102": {"qid": "102", "parent_qid": "100", "sid": "123", "gid": "20",
                    "title": "A10", "question": "Pasta", "question_order": "10", "relevance": "1"}}

    async def fetch_questions(sid, gid, semaphore, attempts, language):
        assert language == "es"
        return [parent] if gid == "10" else [rows["102"]]

    async def fetch_properties(qid, semaphore, attempts, language):
        calls.append(qid)
        assert semaphore._value > 0 and language == "es"
        if qid == "101" and failure == "request":
            raise TimeoutError("read timed out for subquestion 101")
        if qid == "101" and failure == "wrong-parent":
            return {**rows[qid], "parent_qid": "900"}
        return parent if qid == "100" else rows[qid]

    monkeypatch.setattr(remote_survey_loader, "cache_repository", cache)
    monkeypatch.setattr(remote_survey_loader, "make_fetchers", lambda api: (fetch_questions, fetch_properties))
    groups = [{"gid": "10"}, {"gid": "20"}]
    load = remote_survey_loader.load_questions(api, 123, "es", survey_groups=groups)
    if failure:
        with pytest.raises(TimeoutError if failure == "request" else ValueError):
            asyncio.run(load)
        assert not cache.saved
        return
    questions = asyncio.run(load)
    assert sorted(calls) == ["100", "101", "102"]
    assert len(questions) == 3
    assert cache.saved[0][1] == questions
    result = build_survey_structure({"survey": {"sid": "123", "language": "es"},
                                     "groups": groups, "questions": questions})
    matrix = result["survey"]["fields"][0]["matrix"]
    assert [row["code"] for row in matrix["rows"]] == ["A2", "A10"]
    assert "visibility" in matrix["rows"][0]
    assert "visibility" not in matrix["rows"][1]
    assert not result["issues"]
