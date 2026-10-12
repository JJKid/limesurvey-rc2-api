"""Build a deterministic plan from censuses of one account, without network access."""
import argparse
import gzip
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from services.calibration_plan import representative_sample, proportional_sample


def select_from_censuses(paths, per_size=4, *, search_percent=None, seed=20260921):
    if per_size < 1:
        raise ValueError('per_size must be positive')
    latest, fingerprints, accounts, inputs = {}, {}, set(), []
    unknown_accounts = False
    for path in paths:
        raw = Path(path).read_bytes()
        report = json.loads(gzip.decompress(raw) if str(path).endswith('.gz') else raw)
        account = report.get('accountDigest')
        unknown_accounts |= not bool(account)
        if account:
            accounts.add(account)
        if len(accounts) > 1:
            raise ValueError('Censuses belong to different accounts')
        inputs.append({'file': Path(path).name, 'sha256': hashlib.sha256(raw).hexdigest()})
        for entry in report['surveys']:
            sid = int(entry['sid'])
            fingerprint = entry.get('sourceFingerprint')
            if fingerprint:
                previous = fingerprints.setdefault(sid, fingerprint)
                if previous != fingerprint:
                    raise ValueError(f'Source changed between censuses for SID {sid}')
            if entry['status'] != 'skipped' or sid not in latest:
                latest[sid] = entry
    records, excluded = [], []
    for sid, entry in sorted(latest.items()):
        if entry['status'] != 'ok':
            excluded.append({'sid': sid, 'status': entry['status'], 'reason': entry.get('error')})
            continue
        metrics = entry['sourceMetrics']
        records.append({'sid': sid,
                        'questionCount': metrics['topLevelQuestions'] + metrics['childQuestions'],
                        'types': sorted(metrics['detectedTypes']), 'groupCount': entry['groupCount'],
                        'languageCount': entry.get('languageCount', 1),
                        'sourceFingerprint': entry.get('sourceFingerprint')})
    plan = (representative_sample(records, per_size) if search_percent is None else
            proportional_sample(records, search_percent, seed))
    plan.update(inputs=inputs, accountDigest=next(iter(accounts), None),
                reviewedCount=len(latest), excluded=excluded, warnings=[])
    if search_percent is None:
        plan['perSize'] = per_size
    if unknown_accounts:
        plan['warnings'].append('Legacy census lacks account identity: verify all inputs belong to the same account.')
    if any(entry['status'] == 'skipped' for entry in excluded):
        plan['warnings'].append('Some surveys remain unchecked; this is a provisional sample.')
    if not plan['holdout']:
        plan['warnings'].append('No independent holdout remains with this sample size.')
    if plan['missingTypes']:
        plan['warnings'].append('The training sample does not cover every observed question type.')
    return plan


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('censuses', nargs='+', type=Path)
    parser.add_argument('--per-size', type=int, default=4)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    plan = select_from_censuses(args.censuses, args.per_size)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + '\n')
    for sample in ('training', 'holdout'):
        print(sample + ': --surveys ' + ' '.join(str(row['sid']) for row in plan[sample]))
    for warning in plan['warnings']:
        print('WARNING: ' + warning)
