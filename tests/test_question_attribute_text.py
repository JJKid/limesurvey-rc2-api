import pytest

from services.survey_structure import build_survey_structure


def _import_question(attributes, localized=None, *, other='Y'):
    return build_survey_structure({'survey': {'sid': '1', 'language': 'es'}, 'questions': [{
        'qid': '1', 'title': 'Q1', 'type': 'L', 'other': other,
        'help': 'Ayuda de la pregunta', 'answeroptions': {'A1': {'answer': 'Primera'}},
        'attributes': attributes, 'attributes_lang': localized,
    }]})


def test_selected_language_overrides_base_other_label():
    result = _import_question({'other_replace_text': 'Other'}, {
        'other_replace_text': ' <b>Otra (especifique)</b> ',
    })
    field = result['survey']['fields'][0]
    assert field['other']['label'] == 'Otra (especifique)'
    assert field['help'] == 'Ayuda de la pregunta'
    assert result['issues'] == []


@pytest.mark.parametrize('attributes', [
    {},
    {'hide_tip': '1'},
    {'em_validation_q': 'Q1.NAOK != "A1"'},
])
def test_validation_tip_is_preserved_without_changing_question_help(attributes):
    result = _import_question(attributes, {'em_validation_q_tip': 'Ingresa sólo una palabra'})
    assert result['survey']['fields'][0]['help'] == 'Ayuda de la pregunta'
    diagnostics = [(i['level'], i['details'].get('propertyName') or i['details'].get('rule'))
                   for i in result['issues']]
    expected = [('warning', 'em_validation_q')] if 'em_validation_q' in attributes else []
    assert diagnostics == [*expected, ('warning', 'em_validation_q_tip')]


@pytest.mark.parametrize(('other', 'label'), [
    ('N', 'Otra'), ('Y', '{Q2.NAOK}'), ('Y', 'Peso|kg'), ('Y', '<script>window.run()</script>Otra'),
])
def test_other_label_remains_a_warning_when_the_same_label_cannot_be_reproduced(other, label):
    result = _import_question({}, {'other_replace_text': label}, other=other)
    assert result['survey']['fields'][0].get('other', {}).get('label') != label
    assert [i['details']['propertyName'] for i in result['issues']] == ['other_replace_text']
