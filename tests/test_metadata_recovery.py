import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from repositories import concurrency_repository
from services import limesurvey_fetchers, remote_survey_structure_loader as loader


@pytest.mark.parametrize('method,helper,arguments', [
    ('get_survey_properties', loader._get_survey_properties, (42,)),
    ('get_language_properties', loader._get_language_properties, (42, 'es')),
    ('list_groups', loader._list_groups, (42, 'es')),
])
@pytest.mark.parametrize('failure', ['recoverable', 'exhausted', 'invalid-data'])
def test_metadata_reads_recover_only_bounded_network_failures(monkeypatch, method, helper, arguments, failure):
    monkeypatch.setattr(concurrency_repository, 'get_redis_client', lambda: None)
    monkeypatch.setattr(limesurvey_fetchers, 'LS_REMOTE_BACKOFF_BASE_SECONDS', 0)
    concurrency_repository._process_semaphores.clear()
    expected = [{'gid': 7}] if method == 'list_groups' else {'language': 'es'}
    if failure == 'recoverable':
        operation = Mock(side_effect=[requests.ConnectTimeout(), expected])
    elif failure == 'exhausted':
        operation = Mock(side_effect=requests.ConnectionError())
    else:
        operation = Mock(side_effect=ValueError('invalid source data'))
    api = SimpleNamespace(url='https://example.test/remotecontrol', username='test',
                          survey=SimpleNamespace(**{method: operation}))

    async def run():
        if failure == 'recoverable':
            assert await helper(api, *arguments) == expected
        else:
            with pytest.raises(requests.ConnectionError if failure == 'exhausted' else ValueError):
                await helper(api, *arguments)

    asyncio.run(run())
    assert operation.call_count == (1 if failure == 'invalid-data' else 2)
    assert all(call.args == operation.call_args_list[0].args for call in operation.call_args_list)


def test_metadata_backoff_stays_inside_total_survey_timeout(monkeypatch):
    monkeypatch.setattr(concurrency_repository, 'get_redis_client', lambda: None)
    concurrency_repository._process_semaphores.clear()
    monkeypatch.setattr(limesurvey_fetchers, 'LS_REMOTE_BACKOFF_BASE_SECONDS', 1)
    operation = Mock(side_effect=requests.ConnectTimeout())
    api = SimpleNamespace(url='https://example.test/remotecontrol', username='test',
                          survey=SimpleNamespace(get_survey_properties=operation))

    async def run():
        with pytest.raises(loader.SurveyLoadTimeoutError) as caught:
            await loader.load_remote_survey_structure(api, 42, timeout_seconds=0.05)
        assert caught.value.context["stage"] == "survey-properties"
        assert caught.value.context["sid"] == "42"

    asyncio.run(run())
    assert operation.call_count == 1
