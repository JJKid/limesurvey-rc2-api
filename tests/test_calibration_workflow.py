import shlex
import json
import sys
from types import SimpleNamespace

import pytest

from core.account_identity import account_cache_id
from services.calibration_plan import proportional_sample
from scripts import calibration as workflow


def records(count):
    return [dict(sid=i, questionCount=i*i, groupCount=i % 5, types=['S', 'M'] if i % 2 else ['S'])
            for i in range(1, count+1)]


@pytest.mark.parametrize('count,search', [(31, 12), (150, 60), (200, 80)])
def test_proportional_partition_is_complete_disjoint_and_reproducible(count, search):
    population = records(count)
    plan = proportional_sample(population, 40, 7)
    assert plan == proportional_sample(list(reversed(population)), 40, 7)
    first = {r['sid'] for r in plan['training']}
    other = {r['sid'] for r in plan['holdout']}
    assert len(first) == search
    assert not first & other
    assert first | other == set(range(1, count+1))
    assert sum(s['searchCount'] for s in plan['strata']) == search
    assert all(abs(s['searchCount'] - search*s['count']/count) < 1 for s in plan['strata'])
    assert first != {r['sid'] for r in proportional_sample(population, 40, 8)['training']}


def test_invalid_or_too_small_partitions_are_explicit():
    for value in (0, 100, float('nan'), float('inf')):
        with pytest.raises(ValueError):
            proportional_sample(records(31), value, 1)
    with pytest.raises(ValueError, match='six'):
        proportional_sample(records(5), 40, 1)
    with pytest.raises(ValueError, match='empty'):
        proportional_sample(records(6), 10, 1)


def analysis(levels, best=8, rounds=4):
    return dict(groups=[dict(levels=[dict(N=n, medianSeconds=10+abs(n-best),
                completeVerifiedBatches=rounds, attemptedBatches=rounds,
                allBatchesCompleteUnchanged=True, callErrors=1) for n in levels],
                runs=[dict(N=n, round=r, completeVerified=True) for n in levels for r in range(1, rounds+1)])],
                pairedComparisons=[dict(leftN=4, rightN=8, rightMinusLeftSeconds=dict(approximate95Interval=[-3, -1])),
                                   dict(leftN=8, rightN=12, rightMinusLeftSeconds=dict(approximate95Interval=[1, 3]))])


def test_candidate_rule_and_incomplete_evidence():
    levels = [4, 8, 12, 16]
    measured = analysis(levels)
    assert workflow.candidates(measured, levels, 4)['levels'] == [4, 8, 12]
    assert workflow.candidates(analysis(levels, best=16), levels, 4)['status'] == 'extend-range'
    assert workflow.candidates(analysis(levels, best=4), levels, 4)['boundary'] == 'lower'
    measured['groups'][0]['levels'][0]['completeVerifiedBatches'] = 3
    with pytest.raises(ValueError, match='Faltan'):
        workflow.candidates(measured, levels, 4)
    measured = analysis([4, 8, 12], rounds=6)
    assert workflow.speed_result(measured)['advantageConfirmed']
    measured['pairedComparisons'][0]['rightMinusLeftSeconds']['approximate95Interval'] = [-3, 1]
    assert not workflow.speed_result(measured)['advantageConfirmed']


def test_resumed_failures_are_preserved_without_rejecting_completed_repetitions():
    measured = analysis([4, 8, 12, 16])
    measured['groups'][0]['levels'][0].update(attemptedBatches=5, allBatchesCompleteUnchanged=False)
    measured['groups'][0]['runs'].append(dict(N=4, round=1, completeVerified=False))
    assert workflow.candidates(measured, [4, 8, 12, 16], 4)['levels'] == [4, 8, 12]
    measured['groups'][0]['runs'][0]['round'] = 2
    with pytest.raises(ValueError, match='duplicados'):
        workflow.candidates(measured, [4, 8, 12, 16], 4)


def test_prepare_can_use_local_census_without_credentials_or_network(tmp_path, monkeypatch):
    args = SimpleNamespace(url='https://ls.example.org/admin/remotecontrol', username='reader',
            output=tmp_path/'campaign with spaces', search_percent=40, seed=7, levels=[4, 8, 12, 16],
            rounds=4, confirmation_rounds=6, survey_timeout=120, inventory_limit=4, max_n=24)
    account = account_cache_id(args)
    surveys = [dict(sid=r['sid'], status='ok', sourceFingerprint=str(r['sid']), groupCount=r['groupCount'],
                    sourceMetrics=dict(topLevelQuestions=r['questionCount'], childQuestions=0, detectedTypes=r['types']))
               for r in records(200)]
    census = tmp_path/'inventory.json'
    census.write_text(json.dumps(dict(accountDigest=account, surveys=surveys)))
    args.census = [census]
    monkeypatch.setattr(workflow.getpass, 'getpass', lambda *a: pytest.fail('Offline preparation asked for a password'))
    assert workflow.prepare(args) == 0
    plan = json.loads((args.output/'plan.json').read_text())
    assert plan['maxN'] == 24
    assert len(plan['selection']['training']) == 80
    assert len(plan['selection']['holdout']) == 120
    command = next(line for line in (args.output/'plan.md').read_text().splitlines()
                   if line.startswith('python scripts/calibration.py run '))
    assert shlex.split(command) == ['python', 'scripts/calibration.py', 'run', str(args.output/'plan.json')]
    assert 'password' not in json.dumps(plan)
    with pytest.raises(ValueError, match='existe'):
        workflow.prepare(args)


def test_workflow_runs_both_sets_and_resumes_without_remeasurement(tmp_path, monkeypatch):
    from scripts import calibrate_round_robin
    selection = proportional_sample(records(31), 40, 7)
    selection['accountDigest'] = 'account'
    plan = dict(schema='proportional-round-robin-v1', codeHash='fixed', selection=selection,
                url='https://ls.example.org/admin/remotecontrol', username='reader', seed=7,
                levels=[4, 8, 12, 16], searchRounds=4, confirmationRounds=6, surveyTimeoutSeconds=120)
    path = tmp_path/'plan.json'
    path.write_text(json.dumps(plan))
    calls = []

    async def run(args, password):
        calls.append((args.phase, len(args.surveys), args.levels, args.rounds))
        assert password == 'only-in-memory'
        report = dict(surveys=args.surveys, requestedLevels=args.levels, requestedRounds=args.rounds,
                      seed=args.seed, phase=args.phase, stopReason=None,
                      runs=[dict(round=r, N=n, complete=True, sameContent=True, accountDigest='account', surveys=[])
                            for r in range(1, args.rounds+1) for n in args.levels])
        args.output.write_text(json.dumps(report))
        return 0

    def analyze(inputs, output, **kwargs):
        report = json.loads(inputs[0].read_text())
        return analysis(report['requestedLevels'], rounds=report['requestedRounds'])

    monkeypatch.setattr(workflow, 'code_hash', lambda: 'fixed')
    monkeypatch.setattr(workflow.getpass, 'getpass', lambda *a: 'only-in-memory')
    monkeypatch.setattr(calibrate_round_robin, 'run', run)
    monkeypatch.setitem(sys.modules, 'scripts.analyze_round_robin', SimpleNamespace(analyze=analyze))
    assert workflow.execute(SimpleNamespace(plan=path)) == 0
    assert calls == [('search', 12, [4, 8, 12, 16], 4), ('confirmation', 19, [4, 8, 12], 6)]
    assert json.loads((tmp_path/'result.json').read_text())['advantageConfirmed']
    monkeypatch.setattr(workflow.getpass, 'getpass', lambda *a: pytest.fail('Completed work must not request credentials'))
    assert workflow.execute(SimpleNamespace(plan=path)) == 0
    assert len(calls) == 2
    assert all('only-in-memory' not in p.read_text() for p in tmp_path.glob('*'))
    plan['surveyTimeoutSeconds'] = 240
    path.write_text(json.dumps(plan))
    with pytest.raises(ValueError, match='plan cambió'):
        workflow.execute(SimpleNamespace(plan=path))


@pytest.mark.parametrize('levels,boundary,cap,expected', [
    ([4, 8, 12, 16], 'upper', 24, [4, 8, 12, 16, 20]),
    ([4, 8, 12, 16], 'upper', 18, [4, 8, 12, 16, 18]),
    ([4, 8, 12, 16], 'upper', 16, None),
    ([4, 8, 12, 16], 'lower', 24, [1, 4, 8, 12, 16]),
    ([1, 4, 8, 12], 'lower', 24, None),
    ([4, 8, 12, 16], 'upper', None, None),
])
def test_extension_stays_within_authorized_range(levels, boundary, cap, expected):
    assert workflow.extend_levels(levels, boundary, cap) == expected


@pytest.mark.parametrize('best_search,best_confirmation,cap,expected_status', [
    (16, 16, 24, 0),  # search extends once; confirmation is interior
    (12, 16, 24, 0),  # confirmation extends independently on the reserved surveys
    (24, 24, 24, 2),  # stop at max N; never start confirmation
])
def test_automatic_extensions_resume_and_do_not_exceed_maximum(
        tmp_path, monkeypatch, best_search, best_confirmation, cap, expected_status):
    from scripts import calibrate_round_robin
    selection = proportional_sample(records(31), 40, 7)
    selection['accountDigest'] = 'account'
    plan = dict(schema='proportional-round-robin-v1', codeHash='fixed', selection=selection,
                url='https://ls.example.org/admin/remotecontrol', username='reader', seed=7,
                levels=[4, 8, 12, 16], searchRounds=4, confirmationRounds=6,
                surveyTimeoutSeconds=120, maxN=cap)
    path = tmp_path/'plan.json'
    path.write_text(json.dumps(plan))
    calls = []
    pause_once = True

    async def run(args, password):
        nonlocal pause_once
        calls.append((args.phase, args.levels))
        assert max(args.levels) <= cap
        rows = [dict(round=r, N=n, complete=True, sameContent=True, accountDigest='account',
                     surveys=[dict(sid=sid, sourceFingerprint=str(sid), fingerprint=str(sid))
                              for sid in args.surveys])
                for r in range(1, args.rounds+1) for n in args.levels]
        paused = 'extension' in args.phase and pause_once
        if paused:
            pause_once = False
        args.output.write_text(json.dumps(dict(
            surveys=args.surveys, requestedLevels=args.levels, requestedRounds=args.rounds,
            seed=args.seed, phase=args.phase, stopReason='connection-interrupted' if paused else None,
            runs=rows[:1] if paused else rows)))
        return int(paused)

    def analyze(inputs, output, **kwargs):
        report = json.loads(inputs[0].read_text())
        best = best_search if report['phase'].startswith('search') else best_confirmation
        return analysis(report['requestedLevels'], best=best, rounds=report['requestedRounds'])

    monkeypatch.setattr(workflow, 'code_hash', lambda: 'fixed')
    monkeypatch.setattr(workflow.getpass, 'getpass', lambda *a: 'not-written')
    monkeypatch.setattr(calibrate_round_robin, 'run', run)
    monkeypatch.setitem(sys.modules, 'scripts.analyze_round_robin', SimpleNamespace(analyze=analyze))
    assert workflow.execute(SimpleNamespace(plan=path)) == 1
    original = (tmp_path/'search.json').read_bytes()
    assert workflow.execute(SimpleNamespace(plan=path)) == expected_status
    assert (tmp_path/'search.json').read_bytes() == original
    assert sum(name == 'search' for name, _ in calls) == 1
    result = json.loads((tmp_path/'result.json').read_text())
    assert result['needsFurtherSearch'] == (expected_status == 2)
    if expected_status == 2:
        assert result['fastestObservedN'] == cap
        assert not any(name.startswith('confirmation') for name, _ in calls)
    count = len(calls)
    monkeypatch.setattr(workflow.getpass, 'getpass', lambda *a: pytest.fail('Must reuse complete stages'))
    assert workflow.execute(SimpleNamespace(plan=path)) == expected_status
    assert len(calls) == count
    assert all('not-written' not in f.read_text() for f in tmp_path.glob('*.json'))
    # A changed survey between stages must stop the decision, retaining evidence.
    extended = next(tmp_path.glob('*extension*.json'))
    changed = json.loads(extended.read_text())
    changed['runs'][0]['surveys'][0]['fingerprint'] = 'changed'
    extended.write_text(json.dumps(changed))
    with pytest.raises(ValueError, match='contenido'):
        workflow.execute(SimpleNamespace(plan=path))


def test_invalid_maximum_rejected_before_measurement(tmp_path, monkeypatch):
    path = tmp_path/'plan.json'
    path.write_text(json.dumps(dict(schema='proportional-round-robin-v1', codeHash='fixed',
                                   levels=[4, 8, 12, 16], maxN=12)))
    monkeypatch.setattr(workflow, 'code_hash', lambda: 'fixed')
    with pytest.raises(ValueError, match='maxN'):
        workflow.execute(SimpleNamespace(plan=path))
