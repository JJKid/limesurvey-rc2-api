"""Both LimeSurvey sources use the same question timer normalization."""

import pytest

from services.survey_structure import build_survey_structure, survey_structure_from_lss
from test_limesurvey_interactions import as_lss


@pytest.mark.parametrize('source', ['remotecontrol', 'lss'])
@pytest.mark.parametrize(('source_action', 'action'), [
    ('', 'warn-and-advance'),
    ('1', 'warn-and-advance'),
    ('2', 'advance'),
    ('3', 'lock-answer'),
])
def test_converts_timer_settings_without_discarding_required(source, source_action, action):
    attributes = {
        'time_limit': '35', 'time_limit_action': source_action,
        'time_limit_disable_next': '1', 'time_limit_disable_prev': '0',
        'time_limit_countdown_message': 'Tiempo', 'time_limit_message': 'Fin',
        'time_limit_message_delay': '3',
        'time_limit_warning': '15', 'time_limit_warning_message': 'Quedan {TIME}',
        'time_limit_warning_display_time': '4',
        'time_limit_warning_2': '5', 'time_limit_warning_2_message': 'Último aviso',
    }
    payload = {
        'survey': {'sid': '123', 'language': 'es', 'format': 'S'},
        'groups': [{'gid': '10', 'group_name': 'Tiempo'}],
        'questions': [{'qid': '1', 'gid': '10', 'parent_qid': '0', 'title': 'Q1',
                       'type': 'S', 'language': 'es', 'mandatory': 'Y', 'attributes': attributes}],
    }
    result = build_survey_structure(payload) if source == 'remotecontrol' else survey_structure_from_lss(as_lss(payload))
    assert result['issues'] == []
    field = result['survey']['fields'][0]
    assert field['required'] is True
    assert field['timer'] == {
        'seconds': 35, 'action': action, 'disableNext': True, 'disablePrevious': False,
        'countdownMessage': 'Tiempo', 'expiryMessage': 'Fin', 'expiryMessageSeconds': 3,
        'warnings': [
            {'secondsBeforeExpiry': 15, 'displaySeconds': 4, 'message': 'Quedan {TIME}'},
            {'secondsBeforeExpiry': 5, 'message': 'Último aviso'},
        ],
    }


def test_keeps_unsupported_timer_settings_in_source_diagnostics():
    result = build_survey_structure({
        'survey': {'sid': '123', 'language': 'es'},
        'questions': [{'qid': '1', 'title': 'Q1', 'type': 'S', 'attributes': {
            'time_limit': '35', 'time_limit_warning': 'five', 'time_limit_timer_style': 'width: 150px',
            'time_limit_message': {'es': 'Mensaje en español', 'en': 'English message'},
        }}],
    })
    field = result['survey']['fields'][0]
    assert field['timer']['expiryMessage'] == 'Mensaje en español'
    assert {issue['details']['propertyName'] for issue in result['issues']} == {
        'time_limit_warning', 'time_limit_timer_style',
    }
