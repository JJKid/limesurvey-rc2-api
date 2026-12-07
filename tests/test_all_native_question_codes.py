"""Check the complete LimeSurvey type catalogue through both import paths."""

from copy import deepcopy
from xml.etree.ElementTree import SubElement, fromstring, tostring

import pytest

from services.survey_structure import build_survey_structure, survey_structure_from_lss
from test_fixed_question_types import as_lss


EXPECTED = {
    'S': 'short-text', 'T': 'long-text', 'U': 'long-text', 'X': 'display',
    'D': 'date', 'N': 'number', '5': 'single-choice', 'Y': 'yes-no', 'G': 'gender',
    'L': 'single-choice', '!': 'single-choice', 'O': 'list-with-comment',
    'M': 'multiple-choice', 'P': 'multiple-choice-with-comments', 'R': 'ranking',
    'Q': 'multiple-input', 'K': 'multiple-input',
    'F': 'matrix', 'H': 'matrix', 'A': 'matrix', 'B': 'matrix', 'C': 'matrix',
    'E': 'matrix', ';': 'matrix', ':': 'matrix', '1': 'matrix',
}
EXCLUDED = {'I', '|', '*'}


def payload():
    source = {
        'survey': {'sid': '1100', 'language': 'es', 'format': 'G'},
        'groups': [{'gid': '10', 'group_name': 'Tipos de preguntas', 'language': 'es'}],
        'questions': [],
    }
    answers = []
    for index, native in enumerate([*EXPECTED, *sorted(EXCLUDED)], 1):
        qid = str(index)
        common = {'gid': '10', 'language': 'es', 'type': native}
        question = {**common, 'qid': qid, 'parent_qid': '0', 'title': f'Q{index:02d}', 'question': f'Pregunta {index}'}
        if native == 'R':
            question['attributes'] = {'choice_title': 'Opciones del catálogo', 'rank_title': 'Orden elegido'}
        source['questions'].append(question)
        if native in {'M', 'P', 'Q', 'K'} or EXPECTED.get(native) == 'matrix':
            source['questions'].append({**common, 'qid': str(index + 100), 'parent_qid': qid,
                                        'title': 'ROW', 'question': 'Fila', 'scale_id': '0'})
        if native in {';', ':'}:
            source['questions'].append({**common, 'qid': str(index + 200), 'parent_qid': qid,
                                        'title': 'COL', 'question': 'Columna', 'scale_id': '1'})
        if native in {'L', '!', 'O', 'R', 'F', 'H', '1'}:
            for scale in range(2 if native == '1' else 1):
                choices = {'A': {'answer': f'Opción A escala {scale}'}, 'B': {'answer': f'Opción B escala {scale}'}}
                if native == '1':
                    question.setdefault('answeroptions', {})[str(scale)] = choices
                else:
                    question['answeroptions'] = choices
                answers.extend({'qid': qid, 'code': code, 'answer': entry['answer'], 'scale_id': str(scale),
                                'sortorder': str(order), 'language': 'es'}
                               for order, (code, entry) in enumerate(choices.items()))
    return source, answers


def import_lss(source, answers):
    xml_source = deepcopy(source)
    attributes = []
    for item in xml_source['questions']:
        item.pop('answeroptions', None)
        attributes.extend((item['qid'], name, value) for name, value in item.pop('attributes', {}).items())
    root = fromstring(as_lss(xml_source))
    attribute_rows = SubElement(SubElement(root, 'question_attributes'), 'rows')
    for qid, name, value in attributes:
        row = SubElement(attribute_rows, 'row')
        for key, content in (('qid', qid), ('attribute', name), ('value', value), ('language', 'es')):
            SubElement(row, key).text = content
    rows = SubElement(SubElement(root, 'answers'), 'rows')
    for answer in answers:
        row = SubElement(rows, 'row')
        for key, value in answer.items():
            SubElement(row, key).text = value
    return survey_structure_from_lss(tostring(root))


@pytest.mark.parametrize('source_format', ['rc2', 'lss'])
def test_imports_exactly_the_26_documented_native_codes(source_format):
    source, answers = payload()
    result = build_survey_structure(source) if source_format == 'rc2' else import_lss(source, answers)
    fields = {field['source']['nativeType']: field for field in result['survey']['fields']}
    assert {native: field['type'] for native, field in fields.items()} == EXPECTED
    assert {issue['details']['sourceType'] for issue in result['issues'] if issue['code'] == 'UNSUPPORTED_TYPE'} == EXCLUDED
    assert [option['code'] for option in fields['E']['matrix']['columns']] == ['I', 'S', 'D']
    assert [option['label'] for option in fields['E']['matrix']['columns']] == ['Aumenta', 'Igual', 'Disminuye']
    assert fields[';']['matrix']['mode'] == 'text'
    assert fields[':']['matrix']['mode'] == 'number'
    assert fields['K']['responseValidation']['numericText'] is True
    assert [scale['options'][0]['label'] for scale in fields['1']['matrix']['columns']] == [
        'Opción A escala 0', 'Opción A escala 1',
    ]
