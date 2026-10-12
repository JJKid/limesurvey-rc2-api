import asyncio
import json

import pytest
from fastapi import HTTPException
from routers import survey_structures as module


def test_batch_keeps_all_surveys_in_n_dispatcher_and_returns_partial_results(monkeypatch):
    deadlines = []
    async def load(sid, session, auth, language, refresh, deadline):
        deadlines.append(deadline)
        if sid == 2:
            raise HTTPException(504, detail={'code': 'LS_REMOTE_TIMEOUT'})
        return {'survey': {'id': str(sid)}, 'issues': []}
    monkeypatch.setattr(module, '_load_structure', load)
    monkeypatch.setattr(module, 'LS_SERVER_MAX_CONCURRENT_CALLS', 16)
    async def run():
        return [json.loads(line) async for line in module.stream_structures(
            [module.SurveyImportBatch(sid=i) for i in range(1, 112)], 'session', object())]
    events = asyncio.run(run())
    assert deadlines == [None] * 111
    assert events[0] == {'type': 'start', 'total': 111, 'remoteCallConcurrency': 16}
    results = {item['sid']: item for item in events if item['type'] == 'survey'}
    assert len(results) == 111
    assert results['2']['error'] == {'status': 504, 'detail': {'code': 'LS_REMOTE_TIMEOUT'}}
    assert results['111']['result']['survey']['id'] == '111'
    assert events[-1] == {'type': 'complete', 'completed': 111}


def test_batch_heartbeat_and_disconnect_cancel_queued_work(monkeypatch):
    cancelled = []
    async def load(sid, *args):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(sid)
    async def heartbeat(pending, **kwargs):
        await asyncio.sleep(0)
        return set(), pending
    monkeypatch.setattr(module, '_load_structure', load)
    monkeypatch.setattr(module.asyncio, 'wait', heartbeat)
    async def run():
        stream = module.stream_structures([module.SurveyImportBatch(sid=1), module.SurveyImportBatch(sid=2)], 'session', object())
        assert json.loads(await anext(stream))['type'] == 'start'
        assert json.loads(await anext(stream))['type'] == 'heartbeat'
        await stream.aclose()
    asyncio.run(run())
    assert sorted(cancelled) == [1, 2]


def test_batch_authentication_fails_before_streaming(monkeypatch):
    async def denied(*args):
        raise HTTPException(403, 'Not your session')
    monkeypatch.setattr(module, 'resume_limesurvey_client', denied)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(module.load_structure_batch(module.MultiSurveyImportRequest(surveys=[{'sid': 1}]), 'session', object()))
    assert caught.value.status_code == 403


def test_batch_rejects_duplicate_surveys():
    with pytest.raises(HTTPException) as caught:
        asyncio.run(module.load_structure_batch(module.MultiSurveyImportRequest(surveys=[{'sid': 1}, {'sid': 1}]), 'session', object()))
    assert caught.value.status_code == 422


def test_148_survey_batch_preserves_results_when_one_session_read_fails(monkeypatch):
    from redis.exceptions import MaxConnectionsError
    calls = 0

    async def resume(*args):
        nonlocal calls
        calls += 1
        if calls == 7:
            raise MaxConnectionsError('Synthetic local pool exhaustion')
        return object()

    async def load(api, sid, *args, **kwargs):
        return {'survey': {'id': str(sid)}, 'issues': []}

    monkeypatch.setattr(module, 'resume_limesurvey_client', resume)
    monkeypatch.setattr(module, 'load_remote_survey_structure', load)

    async def run():
        return [json.loads(line) async for line in module.stream_structures(
            [module.SurveyImportBatch(sid=i) for i in range(1, 149)], 'session', object())]

    events = asyncio.run(run())
    results = {item['sid']: item for item in events if item['type'] == 'survey'}
    assert len(results) == 148
    assert sum('result' in result for result in results.values()) == 147
    assert results['7']['error']['status'] == 503
    assert results['7']['error']['detail']['code'] == 'IMPORTER_REDIS_UNAVAILABLE'
    assert 'Redis' in results['7']['error']['detail']['message']
    assert 'MaxConnectionsError' in results['7']['error']['detail']['detail']
    assert results['7']['error']['detail']['sid'] == '7'
    assert events[-1] == {'type': 'complete', 'completed': 148}


def test_batch_http_contract_uses_one_authenticated_ndjson_response(admitted_session, client, auth_headers, monkeypatch):
    async def authorized(session, owner):
        assert session == 'local-session'
        assert owner.subject == 'pytest-user'
        return object()
    async def load(sid, *args):
        return {'survey': {'id': str(sid)}, 'issues': []}
    monkeypatch.setattr(module, 'resume_limesurvey_client', authorized)
    monkeypatch.setattr(module, '_load_structure', load)
    response = client.post('/survey_structures/batch', json={'surveys': [{'sid': '123'}]},
                           headers={**auth_headers, 'X-LimeSurvey-Session': 'local-session'})
    assert response.status_code == 200
    assert response.headers['content-type'].startswith('application/x-ndjson')
    assert response.headers['cache-control'] == 'no-store'
    events = [json.loads(line) for line in response.text.splitlines()]
    assert [event['type'] for event in events] == ['start', 'survey', 'complete']
    assert events[1]['sid'] == '123'


@pytest.mark.parametrize('kind', ['read', 'capacity', 'preview', 'groups', 'contract', 'unsupported'])
def test_structure_failures_explain_stage_and_survey(monkeypatch, kind):
    import requests
    from services.remote_survey_structure_loader import SurveyLoadTimeoutError
    from services.survey_structure import SurveyStructureContractError, UnsupportedQuestionDependencyError
    from repositories.concurrency_repository import ConcurrencyWaitTimeout
    from citric.exceptions import LimeSurveyStatusError
    issues = [{'path': ['survey', 'fields', 1, 'visibility', 'condition'],
               'message': 'Missing Q1', 'params': {'reason': 'condition-reference-missing-field', 'fieldCode': 'Q1'}}]
    error = {
        'read': requests.ReadTimeout('Synthetic read timeout'),
        'capacity': ConcurrencyWaitTimeout('Synthetic capacity wait'),
        'preview': SurveyLoadTimeoutError({'sid': '123', 'stage': 'questions-and-properties', 'timeoutSeconds': 120}),
        'groups': LimeSurveyStatusError('No groups found'),
        'contract': SurveyStructureContractError('Synthetic invalid structure', issues),
        'unsupported': UnsupportedQuestionDependencyError('Q1 (K) is unsupported', issues, [{'questionCode': 'Q1', 'details': {'sourceType': 'K'}}]),
    }[kind]
    error.ls_context = {'sid': '123', 'operation': 'get_question_properties', 'qid': '42', 'attempt': 2, 'stage': 'remote-read'}
    async def resume(*args):
        return object()
    async def fail(*args, **kwargs):
        raise error
    monkeypatch.setattr(module, 'resume_limesurvey_client', resume)
    monkeypatch.setattr(module, 'load_remote_survey_structure', fail)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(module._load_structure(123, 'session', object(), 'es-MX', True, 120))
    details = caught.value.detail
    assert details['sid'] == '123'
    assert details['stage']
    assert caught.value.status_code == (504 if kind in {'read', 'capacity', 'preview'} else 422)
    if kind in {'read', 'capacity'}:
        assert details['operation'] == 'get_question_properties'
        assert details['qid'] == '42'
        assert details['attempt'] == 2
    if kind in {'contract', 'unsupported'}:
        assert details['errors'] == issues
