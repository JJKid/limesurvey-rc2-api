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
