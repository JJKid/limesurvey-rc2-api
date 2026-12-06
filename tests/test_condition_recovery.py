from services.survey_structure import build_survey_structure


def test_missing_choice_does_not_remove_valid_other_branch():
    result = build_survey_structure({'survey': {'sid': '20'}, 'questions': [
        {'qid': '1', 'title': 'CHOICE', 'type': '!', 'other': 'Y', 'answeroptions': {'A1': 'First'}},
        {'qid': '2', 'title': 'FOLLOW', 'type': 'S',
         'relevance': "CHOICE.NAOK == '-oth-' or CHOICE.NAOK == 'A7'"},
    ]})
    assert result['survey']['fields'][1]['visibility']['condition'] == {'type': 'any', 'conditions': [
        {'type': 'comparison', 'responseReference': {'fieldCode': 'CHOICE'}, 'operator': 'equals', 'value': '-oth-'},
        {'type': 'constant', 'value': False},
    ]}
    assert [issue['code'] for issue in result['issues']] == ['MISSING_CONDITION_REFERENCE']


def test_ordered_comparison_on_whole_collection_warns_without_rejecting_the_survey():
    result = build_survey_structure({'survey': {'sid': '20'}, 'questions': [
        {'qid': '1', 'title': 'COLLECTION', 'type': 'M'},
        {'qid': '2', 'title': 'SQ001', 'parent_qid': '1', 'type': 'T'},
        {'qid': '3', 'title': 'FOLLOW', 'type': 'S', 'relevance': "COLLECTION.NAOK > 'SQ001'"},
    ]})
    assert [field['code'] for field in result['survey']['fields']] == ['COLLECTION', 'FOLLOW']
    assert 'visibility' not in result['survey']['fields'][1]
    assert [issue['code'] for issue in result['issues']] == ['UNSUPPORTED_SOURCE_EXPRESSION']
