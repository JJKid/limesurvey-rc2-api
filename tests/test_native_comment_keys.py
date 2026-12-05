import pytest

from services.survey_structure import build_survey_structure


def test_native_comment_keys_and_other_are_not_reformatted():
    result = build_survey_structure({'survey': {'sid': '1'}, 'questions': [
        {'qid': '1', 'title': 'Q001', 'type': 'O', 'answeroptions': {'A': {'answer': 'A'}}, 'other': 'Y'},
        {'qid': '2', 'title': 'Q002', 'type': 'P', 'other': 'Y'},
        {'qid': '3', 'title': 'A1', 'type': 'T', 'parent_qid': '2'},
    ]})
    first, second = result['survey']['fields']
    assert first['commentResponseKey'] == 'Q001_comment'
    assert first['other']['textResponseKey'] == 'Q001_other'
    assert second['options'][0]['commentResponseKey'] == 'Q002_A1comment'
    assert second['other']['commentResponseKey'] == 'Q002_othercomment'


def test_dual_scale_fallback_uses_survey_language_and_preserves_custom_headers():
    question = {'qid': '1', 'title': 'M', 'type': '1',
                'result': {'answeroptions_multiscale': {'0': {'A': {'answer': 'A'}}, '1': {'B': {'answer': 'B'}}}}}
    for language, expected in [('es', 'Escala'), ('en', 'Scale')]:
        result = build_survey_structure({'survey': {'sid': '1', 'language': language}, 'questions': [question,
            {'qid': '2', 'parent_qid': '1', 'title': 'A1', 'type': 'T'}]})
        assert [c['label'] for c in result['survey']['fields'][0]['matrix']['columns']] == [expected+' 1', expected+' 2']


def test_dual_scale_preserves_the_authored_headers_in_both_languages():
    for language in ['es', 'en']:
        result = build_survey_structure({'survey': {'sid': '1', 'language': language}, 'questions': [
            {'qid': '1', 'title': 'M', 'type': '1', 'attributes': {
                'dualscale_headerA': 'Frecuencia', 'dualscale_headerB': 'Intensidad'},
             'result': {'answeroptions_multiscale': {'0': {'A': {'answer': 'A'}}, '1': {'B': {'answer': 'B'}}}}},
            {'qid': '2', 'parent_qid': '1', 'title': 'A1', 'type': 'T'}]})
        assert [c['label'] for c in result['survey']['fields'][0]['matrix']['columns']] == ['Frecuencia', 'Intensidad']


@pytest.mark.parametrize('complete', [True, False])
def test_dual_scale_imports_only_explicitly_assigned_rc2_options(complete):
    answeroptions = {
        'A2': {'answer': 'Quality 2', 'scale_id': '0', 'order': '2'},
        'B1': {'answer': 'Quantity 1', 'scale_id': '1', 'order': '1'},
        'A1': {'answer': 'Quality 1', 'scale_id': '0', 'order': '1'},
    }
    if not complete:
        del answeroptions['B1']['scale_id']
    result = build_survey_structure({'survey': {'sid': '1'}, 'questions': [
        {'qid': '1', 'title': 'Q2', 'type': '1', 'result': {'answeroptions': answeroptions}},
        {'qid': '2', 'parent_qid': '1', 'title': 'SQ001', 'type': 'T'},
    ]})
    if complete:
        assert result['issues'] == []
        columns = result['survey']['fields'][0]['matrix']['columns']
        assert [[(o['code'], o['label']) for o in c['options']] for c in columns] == [
            [('A1', 'Quality 1'), ('A2', 'Quality 2')], [('B1', 'Quantity 1')],
        ]
    else:
        assert result['survey']['fields'] == []
        assert [issue['code'] for issue in result['issues']] == ['UNSUPPORTED_TYPE']


@pytest.mark.parametrize('source_format', ['rc2', 'lss'])
def test_expression_manager_other_and_comment_keys_are_the_same_in_both_imports(source_format):
    from test_all_native_question_codes import import_lss

    source = {'survey': {'sid': '1100', 'language': 'es'},
              'groups': [{'gid': '10', 'language': 'es'}], 'questions': [
                  {'qid': '1', 'gid': '10', 'language': 'es', 'title': 'Q1', 'type': 'O',
                   'answeroptions': {'A': {'answer': 'Sí'}}},
                  {'qid': '11', 'gid': '10', 'language': 'es', 'title': 'Q11', 'type': 'P', 'other': 'Y'},
                  {'qid': '111', 'gid': '10', 'language': 'es', 'title': 'SQ001', 'type': 'P', 'parent_qid': '11'},
                  {'qid': '12', 'gid': '10', 'language': 'es', 'title': 'Q12', 'type': 'L', 'other': 'Y',
                   'answeroptions': {'A': {'answer': 'Sí'}}},
              ]}
    answers = [{'qid': qid, 'code': 'A', 'answer': 'Sí', 'language': 'es', 'scale_id': '0'} for qid in ('1', '12')]
    result = build_survey_structure(source) if source_format == 'rc2' else import_lss(source, answers)
    fields = {field['code']: field for field in result['survey']['fields']}
    assert fields['Q1']['commentResponseKey'] == 'Q1_comment'
    assert fields['Q12']['other']['textResponseKey'] == 'Q12_other'
    assert fields['Q11']['options'][0]['commentResponseKey'] == 'Q11_SQ001comment'
    assert fields['Q11']['other']['commentResponseKey'] == 'Q11_othercomment'
