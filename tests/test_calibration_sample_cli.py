import json

import pytest

from scripts.select_calibration_sample import select_from_censuses
from services.calibration_plan import representative_sample


def write_census(path, entries, account='account-a'):
    path.write_text(json.dumps({'accountDigest': account, 'surveys': entries}))
    return path


def survey(sid):
    return {'sid': str(sid), 'status': 'ok', 'sourceFingerprint': f'source-{sid}',
            'sourceMetrics': {'topLevelQuestions': sid, 'childQuestions': 0,
                              'detectedTypes': ['T', 'S']}, 'groupCount': 1}


def test_continuation_replaces_pending_but_keeps_source_failures(tmp_path):
    first = write_census(tmp_path/'first.json', [survey(1),
        {'sid': '2', 'status': 'skipped'}, {'sid': '3', 'status': 'failed', 'error': 'ContractError'}])
    second = write_census(tmp_path/'second.json', [survey(2)])
    plan = select_from_censuses([first, second], 1)
    assert plan['reviewedCount'] == 3
    assert plan['populationCount'] == 2
    assert plan['excluded'] == [{'sid': 3, 'status': 'failed', 'reason': 'ContractError'}]


def test_censuses_from_different_accounts_are_rejected(tmp_path):
    paths = [write_census(tmp_path/'a.json', [survey(1)]),
             write_census(tmp_path/'b.json', [survey(2)], 'account-b')]
    with pytest.raises(ValueError, match='different accounts'):
        select_from_censuses(paths)


def test_source_changes_are_not_silently_merged(tmp_path):
    changed = {**survey(1), 'sourceFingerprint': 'new-source'}
    paths = [write_census(tmp_path/'a.json', [survey(1)]),
             write_census(tmp_path/'b.json', [changed])]
    with pytest.raises(ValueError, match='Source changed'):
        select_from_censuses(paths)


def test_sampling_is_independent_of_input_and_type_order():
    records = [{'sid': i, 'questionCount': i, 'groupCount': i % 3,
                'types': ['T', 'S', 'N'] if i % 2 else ['T', 'S', 'M']}
               for i in range(1, 40)]
    shuffled = [{**row, 'types': list(reversed(row['types']))} for row in reversed(records)]
    first, second = representative_sample(records), representative_sample(shuffled)
    assert [r['sid'] for r in first['training']] == [r['sid'] for r in second['training']]
    assert [r['sid'] for r in first['holdout']] == [r['sid'] for r in second['holdout']]
