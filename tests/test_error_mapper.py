import asyncio

from fastapi import HTTPException
from citric.exceptions import LimeSurveyStatusError, RPCInterfaceNotEnabledError

from services.error_mapper import is_limesurvey_remote_unreachable, is_limesurvey_timeout, raise_limesurvey_error


def test_timeout_is_distinguished_from_unreachable():
    error = TimeoutError("timeout")
    assert is_limesurvey_timeout(error)
    assert not is_limesurvey_remote_unreachable(error)


def test_is_limesurvey_remote_unreachable_by_known_pattern():
    error = Exception("HTTPConnectionPool: Max retries exceeded with url")
    assert is_limesurvey_remote_unreachable(error)


def test_raise_limesurvey_error_maps_unreachable_to_503():
    with_exception = Exception("connection refused while calling remote")
    try:
        asyncio.run(raise_limesurvey_error("abc-session", with_exception, "listing surveys"))
    except HTTPException as exc:
        assert exc.status_code == 503
        assert exc.detail["code"] == "LS_UNREACHABLE"
        assert "listing surveys" in exc.detail["detail"]
    else:
        assert False, "Expected HTTPException"


def test_raise_limesurvey_error_maps_unknown_to_500():
    try:
        asyncio.run(raise_limesurvey_error("abc-session", Exception("boom"), "listing surveys"))
    except HTTPException as exc:
        assert exc.status_code == 500
        assert exc.detail["code"] == "LS_UNKNOWN"
    else:
        assert False, "Expected HTTPException"


def test_raise_limesurvey_error_maps_invalid_session_to_401_and_clears_local_session(monkeypatch):
    deleted = {"key": None}

    async def fake_delete(session_key: str):
        deleted["key"] = session_key

    monkeypatch.setattr("services.error_mapper.delete_limesurvey_session", fake_delete)

    try:
        asyncio.run(raise_limesurvey_error("session-123", Exception("Invalid session key"), "any"))
    except HTTPException as exc:
        assert exc.status_code == 401
        assert exc.detail["code"] == "LS_SESSION_EXPIRED"
        assert deleted["key"] == "session-123"
    else:
        assert False, "Expected HTTPException"


def test_invalid_session_detection_is_case_insensitive(monkeypatch):
    deleted = []
    async def fake_delete(session_key: str):
        deleted.append(session_key)
    monkeypatch.setattr("services.error_mapper.delete_limesurvey_session", fake_delete)
    try:
        asyncio.run(raise_limesurvey_error(
            "session-lowercase",
            Exception("remote control returned INVALID SESSION KEY"),
            "listing surveys",
        ))
    except HTTPException as exc:
        assert exc.status_code == 401
        assert deleted == ["session-lowercase"]
    else:
        assert False, "Expected HTTPException"


def test_citric_status_error_is_returned_as_remote_502():
    try:
        asyncio.run(raise_limesurvey_error("session", LimeSurveyStatusError("Permission denied"), "reading survey"))
    except HTTPException as exc:
        assert exc.status_code == 502
        assert exc.detail["code"] == "LS_REMOTE_REJECTED_REQUEST"
    else:
        assert False, "Expected HTTPException"


def test_disabled_remote_control_has_a_specific_code():
    try:
        asyncio.run(raise_limesurvey_error("session", RPCInterfaceNotEnabledError(), "listing surveys"))
    except HTTPException as exc:
        assert exc.status_code == 502
        assert exc.detail["code"] == "LS_REMOTE_CONTROL_UNAVAILABLE"
    else:
        assert False, "Expected HTTPException"


def test_known_survey_rejections_are_client_errors_and_keep_local_session(monkeypatch):
    deleted = []
    async def fake_delete(session_key):
        deleted.append(session_key)
    monkeypatch.setattr("services.error_mapper.delete_limesurvey_session", fake_delete)
    for error, status, code in [
        (LimeSurveyStatusError("Invalid survey ID", error_code="ERR_INVALID_SURVEY"), 404, "LS_SURVEY_NOT_FOUND"),
        (LimeSurveyStatusError("No permission", error_code="ERR_NO_PERMISSION"), 403, "LS_SURVEY_ACCESS_DENIED"),
        (LimeSurveyStatusError("Language code not found", error_code="ERR_INVALID_LANGUAGE"), 400, "LS_LANGUAGE_NOT_AVAILABLE"),
    ]:
        try:
            asyncio.run(raise_limesurvey_error("session", error, "reading survey"))
        except HTTPException as exc:
            assert exc.status_code == status
            assert exc.detail["code"] == code
        else:
            assert False, "Expected HTTPException"
    assert deleted == []


def test_api_declares_nosniff_on_success_and_authentication_rejection(client):
    for path in ["/smoke", "/surveys"]:
        response = client.get(path)
        assert response.headers["x-content-type-options"] == "nosniff"
