import pytest

from services.survey_structure import build_survey_structure
from services.survey_structure.contract import SurveyStructureContractError


@pytest.mark.parametrize(('questions', 'rule', 'diagnostic'), [
    ([{'qid': '1', 'title': 'CHOICE', 'type': '!', 'other': 'Y', 'answeroptions': {'A1': 'First'}}],
     "CHOICE.NAOK == '-oth-' or CHOICE.NAOK == 'A7'", 'comparison-value-type-mismatch'),
    ([{'qid': '1', 'title': 'COLLECTION', 'type': 'M'},
      {'qid': '2', 'title': 'SQ001', 'parent_qid': '1', 'type': 'T'}],
     "COLLECTION.NAOK > 'SQ001'", 'comparison-requires-scalar-response'),
])
def test_rejects_survey_with_unrepresentable_comparison(questions, rule, diagnostic):
    with pytest.raises(SurveyStructureContractError) as failure:
        build_survey_structure({'survey': {'sid': '20'}, 'questions': [
            *questions, {'qid': '3', 'title': 'FOLLOW', 'type': 'S', 'relevance': rule},
        ]})

    assert diagnostic in {issue.get('params', {}).get('reason') for issue in failure.value.errors}
