import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from citric.exceptions import LimeSurveyStatusError

from services.limesurvey_client import LimeSurveyClient
from services.survey_languages import SurveyLanguageError
from services.survey_structure import survey_structure_from_lss
import services.remote_survey_loader as loader
import services.remote_survey_structure_loader as structure_loader
import routers.survey_structures as router


def _api():
    api = LimeSurveyClient("https://survey.example/rpc", "reader")
    api._client = SimpleNamespace(list_groups=Mock(), list_questions=Mock())
    return api


def test_remote_groups_and_questions_are_filtered_without_merging_languages():
    api = _api()
    groups = [{"gid": 1, "language": language, "group_name": language} for language in ["es-MX", "en"]]
    questions = [{"qid": 10, "language": language, "question": language} for language in ["es-MX", "en"]]
    api.client.list_groups.return_value = groups
    api.client.list_questions.return_value = questions
    for index, language in enumerate(["es-MX", "en"]):
        assert api.survey.list_groups(42, language) == [groups[index]]
        assert api.survey.list_questions(42, 1, language) == [questions[index]]
    with pytest.raises(SurveyLanguageError, match="Missing fr translation"):
        api.survey.list_groups(42, "fr")


@pytest.mark.parametrize("error_code", [None, "ERR_NO_DATA"])
def test_empty_group_does_not_discard_the_other_groups(monkeypatch, error_code):
    api = _api()
    api.client.list_questions.side_effect = lambda _sid, gid, _language: (
        [{"qid": 10, "gid": gid, "title": "Q1"}] if gid == 1 else _empty(error_code)
    )
    cache = SimpleNamespace(get_json=AsyncMock(return_value=None), set_json=AsyncMock())
    monkeypatch.setattr(loader, "cache_repository", cache)
    async def questions(sid, gid, _sem, _attempts, language):
        return api.survey.list_questions(sid, gid, language)
    monkeypatch.setattr(loader, "make_fetchers", lambda _api: (questions, AsyncMock(return_value={"type": "S"})))
    result = asyncio.run(loader.load_questions(api, 42, "es", survey_groups=[{"gid": 1}, {"gid": 2}]))
    assert [row["qid"] for row in result] == [10]
    cache.set_json.assert_awaited_once()


def _empty(code):
    raise LimeSurveyStatusError("No questions found", error_code=code)


@pytest.mark.parametrize("message,code,gid", [
    ("Permission denied", "ERR_NO_PERMISSION", 2),
    ("Invalid session key", "ERR_INVALID_SESSION", 2),
    ("Invalid group", "ERR_INVALID_GROUP", 2),
    ("No questions found", "ERR_NO_PERMISSION", 2),
    ("No questions found", None, None),
])
def test_only_explicit_empty_group_status_is_recoverable(message, code, gid):
    api = _api()
    api.client.list_questions.side_effect = LimeSurveyStatusError(message, error_code=code)
    with pytest.raises(LimeSurveyStatusError):
        api.survey.list_questions(42, gid, "es")


def _lss(modern):
    def section(name, rows):
        return f"<{name}><rows>" + "".join("<row>" + "".join(f"<{k}>{v}</{k}>" for k, v in row.items()) + "</row>" for row in rows) + f"</rows></{name}>"
    groups = [{"gid": 1}, {"gid": 2}]
    questions = [{"qid": 10, "gid": 1, "title": "Q1", "type": "L"}]
    answers = [{"aid": 100, "qid": 10, "code": "A1"}]
    group_text = [{"gid": gid, "language": lang, "group_name": f"Group {lang}", "description": f"Description {lang}"} for gid in [1, 2] for lang in ["es-MX", "en"]]
    question_text = [{"qid": 10, "language": lang, "question": f"Question {lang}"} for lang in ["es-MX", "en"]]
    answer_text = [{"aid": 100, "language": lang, "answer": f"Option {lang}"} for lang in ["es-MX", "en"]]
    xml = '<document><LimeSurveyDocType>Survey</LimeSurveyDocType><DBVersion>348</DBVersion><languages><language>es-MX</language><language>en</language></languages>'
    for name, key, base, translations in [("groups", "gid", groups, group_text), ("questions", "qid", questions, question_text), ("answers", "aid", answers, answer_text)]:
        xml += section(name, base if modern else [{**row, **text} for row in base for text in translations if row[key] == text[key]])
        if modern:
            xml += section({"groups": "group_l10ns", "questions": "question_l10ns", "answers": "answer_l10ns"}[name], translations)
    xml += section("surveys", [{"sid": 42, "language": "es-MX"}])
    xml += section("surveys_languagesettings", [{"surveyls_language": lang, "surveyls_title": f"Survey {lang}"} for lang in ["es-MX", "en"]])
    return (xml + "</document>").encode()


@pytest.mark.parametrize("modern", [False, True])
@pytest.mark.parametrize("requested,selected", [(None, "es-MX"), ("es-MX", "es-MX"), ("en", "en")])
def test_lss_keeps_one_language_and_warns_about_empty_group(modern, requested, selected, monkeypatch):
    monkeypatch.setenv("APP_LOCALE", "es")
    result = survey_structure_from_lss(_lss(modern), requested)
    survey = result["survey"]
    assert survey["language"] == selected
    assert survey["availableLanguages"] == ["es-MX", "en"]
    assert [group["id"] for group in survey["groups"]] == ["1", "2"]
    assert all(group["title"] == f"Group {selected}" for group in survey["groups"])
    assert survey["groups"][1]["description"] == f"Description {selected}"
    assert len(survey["fields"]) == 1
    assert survey["fields"][0]["label"] == f"Question {selected}"
    assert survey["fields"][0]["options"][0]["label"] == f"Option {selected}"
    assert len(result["issues"]) == 1
    assert result["issues"][0]["level"] == "warning"
    assert "gid=2" in result["issues"][0]["message"]


def test_remote_selected_language_reaches_response_state_and_all_fetches(monkeypatch):
    monkeypatch.setattr(structure_loader, "_get_survey_properties", AsyncMock(return_value={"sid": "42", "language": "es-MX", "additional_languages": "en", "active": "Y"}))
    language_fetch = AsyncMock(return_value={"surveyls_title": "English"})
    groups_fetch = AsyncMock(return_value=[{"gid": "1", "language": "en"}])
    questions_fetch = AsyncMock(return_value=[{"qid": "10", "gid": "1", "language": "en", "type": "S", "title": "Q1"}])
    monkeypatch.setattr(structure_loader, "_get_language_properties", language_fetch)
    monkeypatch.setattr(structure_loader, "_list_groups", groups_fetch)
    monkeypatch.setattr(structure_loader, "load_questions", questions_fetch)
    api = _api()
    result = asyncio.run(structure_loader.load_remote_survey_structure(api, 42, "en"))
    assert result["survey"]["language"] == result["responseState"]["language"] == "en"
    language_fetch.assert_awaited_once_with(api, 42, "en")
    groups_fetch.assert_awaited_once_with(api, 42, "en")
    assert questions_fetch.await_args.kwargs["language"] == "en"
    with pytest.raises(SurveyLanguageError, match="not available"):
        asyncio.run(structure_loader.load_remote_survey_structure(api, 42, "fr"))


def test_languages_endpoint_and_invalid_language_status(admitted_session, client, auth_headers, monkeypatch):
    monkeypatch.setattr(router, "resume_limesurvey_client", AsyncMock(return_value=object()))
    monkeypatch.setattr(router, "_get_survey_properties", AsyncMock(return_value={"language": "es-MX", "additional_languages": "en"}))
    headers = {**auth_headers, "X-LimeSurvey-Session": "synthetic"}
    response = client.get("/survey_languages/42", headers=headers)
    assert response.status_code == 200
    assert response.json() == {"baseLanguage": "es-MX", "availableLanguages": ["es-MX", "en"]}
    monkeypatch.setattr(router, "load_remote_survey_structure", AsyncMock(side_effect=SurveyLanguageError("Language fr is not available.")))
    assert client.get("/survey_structure/42?language=fr", headers=headers).status_code == 400
    assert client.post("/survey_structures/from-lss?language=en", headers=auth_headers, files={"file": ("survey.lss", _lss(False))}).status_code == 200
