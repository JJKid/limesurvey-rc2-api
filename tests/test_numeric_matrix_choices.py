import pytest

from services.survey_structure import build_survey_structure
from test_all_native_question_codes import import_lss


def matrix_payload(attributes):
    questions = [
        {'qid': '1', 'title': 'GATE', 'type': 'M'},
        {'qid': '2', 'title': 'GRID', 'type': ':', 'mandatory': 'Y', 'attributes': attributes},
        {'qid': '3', 'title': 'R1', 'type': 'T', 'parent_qid': '1'},
        {'qid': '4', 'title': 'R2', 'type': 'T', 'parent_qid': '1'},
        {'qid': '5', 'title': 'R1', 'type': 'T', 'parent_qid': '2'},
        {'qid': '6', 'title': 'R2', 'type': 'T', 'parent_qid': '2'},
        {'qid': '7', 'title': 'C1', 'type': 'T', 'parent_qid': '2', 'scale_id': '1'},
    ]
    return {'survey': {'sid': '123', 'language': 'es'}, 'groups': [{'gid': '10', 'group_name': 'Matrix'}],
            'questions': [{'gid': '10', 'parent_qid': '0', 'language': 'es', 'question': q['title'], **q} for q in questions]}


@pytest.mark.parametrize('source', ['rc2', 'lss'])
@pytest.mark.parametrize('filter_key', ['array_filter', 'array_filter_exclude'])
def test_imports_decimal_sequence_and_disabled_matrix_rows(source, filter_key):
    payload = matrix_payload({'multiflexible_min': '-0.3', 'multiflexible_max': '1', 'multiflexible_step': '0.4',
                              filter_key: 'GATE', 'array_filter_style': '1'})
    result = build_survey_structure(payload) if source == 'rc2' else import_lss(payload, [])
    assert result['issues'] == []
    matrix = result['survey']['fields'][1]['matrix']
    assert matrix['numericChoices'] == [-0.3, 0.1, 0.5, 0.9]
    assert matrix['filteredRows'] == 'disabled'
    condition = matrix['rows'][0]['visibility']['condition']
    comparison = {'type': 'comparison', 'responseReference': {'fieldCode': 'GATE', 'responseItemCode': 'R1'},
                  'operator': 'equals', 'value': 'Y'}
    assert condition == (comparison if filter_key == 'array_filter' else {'type': 'not', 'condition': comparison})


@pytest.mark.parametrize('attributes,expected', [
    ({'multiflexible_step': '3', 'reverse': '1'}, [10, 7, 4, 1]),
    ({'multiflexible_step': '4', 'multiflexible_min': '0'}, [0, 4, 8]),
    ({'multiflexible_step': '0.4', 'input_boxes': '1'}, None),
])
def test_matches_dropdown_defaults_and_leaves_free_entry_unquantized(attributes, expected):
    result = build_survey_structure(matrix_payload(attributes))
    assert result['issues'] == []
    assert result['survey']['fields'][1]['matrix'].get('numericChoices') == expected


def test_keeps_unresolved_filters_and_invalid_steps_as_warnings():
    result = build_survey_structure(matrix_payload({'multiflexible_step': 'broken', 'array_filter': 'MISSING', 'array_filter_style': '1'}))
    rules = {issue['details']['rule'] for issue in result['issues']}
    assert rules == {'array_filter', 'array_filter_style', 'multiflexible_step'}
    matrix = result['survey']['fields'][1]['matrix']
    assert 'numericChoices' not in matrix and 'filteredRows' not in matrix
