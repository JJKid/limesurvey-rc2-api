import pytest

from services.survey_structure import build_survey_structure


@pytest.mark.parametrize('dynamic', [False, True])
def test_literal_slider_import_preserves_presentation_and_answer_defaults(dynamic):
    attributes = {'slider_layout': '1', 'slider_min': '0', 'slider_max': '10',
                  'slider_accuracy': '0.5', 'slider_default': '2.5'}
    if dynamic:
        attributes['slider_max'] = '{LIMIT.NAOK}'
    result = build_survey_structure({'survey': {'sid': '20'}, 'questions': [
        {'qid': '1', 'title': 'K1', 'type': 'K', 'attributes': attributes},
        {'qid': '2', 'title': 'SQ01', 'parent_qid': '1', 'type': 'T'},
    ]})
    field = result['survey']['fields'][0]
    if dynamic:
        assert 'numericSlider' not in field.get('rendering', {})
        assert any(issue.get('details', {}).get('rule') == 'slider_layout' for issue in result['issues'])
    else:
        assert result['issues'] == []
        assert field['rendering']['numericSlider'] == {'min': 0, 'max': 10, 'step': 0.5, 'start': 2.5}
        assert field['defaultValue'] == {'SQ01': '2.5'}


def test_slider_reads_direct_numeric_references_and_leaves_formulas_as_warnings():
    def import_slider(maximum):
        return build_survey_structure({'survey': {'sid': '20'}, 'questions': [
            {'qid': '1', 'title': 'LIMIT', 'type': 'N'},
            {'qid': '2', 'title': 'K1', 'type': 'K', 'attributes': {
                'slider_layout': '1', 'slider_max': maximum, 'slider_accuracy': '2',
                'slider_default': '{LIMIT.NAOK}', 'slider_default_set': '0'}},
            {'qid': '3', 'title': 'SQ01', 'parent_qid': '2', 'type': 'T'},
        ]})

    supported = import_slider('{LIMIT.NAOK}')
    assert supported['survey']['fields'][1]['rendering']['numericSlider'] == {
        'min': 0, 'max': 100, 'step': 2, 'references': {'max': 'LIMIT', 'start': 'LIMIT'},
    }
    assert 'defaultValue' not in supported['survey']['fields'][1]
    assert supported['issues'] == []

    arithmetic = import_slider('{(LIMIT.NAOK + 1) * 2}')
    assert arithmetic['survey']['fields'][1]['rendering']['numericSlider']['references']['max'] == [
        {'fieldCode': 'LIMIT'}, 1, {'operator': '+'}, 2, {'operator': '*'},
    ]

    unsupported = import_slider('{if(LIMIT.NAOK, 1, 2)}')
    assert 'numericSlider' not in unsupported['survey']['fields'][1].get('rendering', {})
    assert any(issue.get('details', {}).get('rule') == 'slider_max' for issue in unsupported['issues'])
