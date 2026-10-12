"""Resumable read-only experiment: all selected surveys, one shared limit N.

Retries remain enabled and recorded. Completed runs are never repeated on resume.
No automatic rejection for recovered errors or restarting an observation window.
"""
import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import getpass
import hashlib
import json
import logging
from pathlib import Path
import random
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.calibrate_usl import AdminSurveyMonitor, source_version, emit
from core.limesurvey_url import validate_limesurvey_url
from infrastructure.redis_client import initialize_redis, close_redis, get_redis_client
from services.concurrency_calibration import measure_batch, same_content
from services.concurrency_measurements import percentile
from services.limesurvey_client import LimeSurveyClient
from services.remote_call_executor import run_remote_call, drain_remote_calls


class Monitor(AdminSurveyMonitor):
    async def establish_baseline(self):
        for index in range(100):
            self.baseline.append(await asyncio.to_thread(self._sample))
            if index % 20 == 0:
                emit({'event': 'monitor-baseline', 'samples': index + 1})
            await asyncio.sleep(2)

    def observe(self, sample):
        self.samples.append(sample)
        # Diagnostic circuit breaker, not a pass/fail SLO or a USL condition.
        # An entire last-five sequence slower than every baseline observation
        # warrants checking the connection before sending further batch work.
        if len(self.samples) >= 5 and min(s['operationMs'] for s in self.samples[-5:]) > max(s['operationMs'] for s in self.baseline):
            self.violation = 'sustained-slowdown-review-required'


async def run(args, password):
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=max(32, max(args.levels) + 1)))
    if args.output.exists():
        if not args.resume:
            raise ValueError('Output exists; use --resume to retain and continue it')
        report = json.loads(args.output.read_text())
        if (report['measurementVersion'] != source_version() or report['surveys'] != args.surveys
                or report['requestedLevels'] != args.levels or report['requestedRounds'] != args.rounds
                or report['seed'] != args.seed or report['phase'] != args.phase):
            raise ValueError('Resume requires identical source, sample, plan and seed')
    else:
        report = dict(method='single-limit-USL-round-robin', measurementVersion=source_version(),
                      runnerSha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                      startedAt=datetime.now(timezone.utc).isoformat(), phase=args.phase,
                      scope='adapter-download-normalize-validate', surveys=args.surveys,
                      requestedLevels=args.levels, requestedRounds=args.rounds, seed=args.seed,
                      policy={'admittedSurveys': 'all-selected', 'perSurveyLimit': None, 'sharedServerLimit': 'N'},
                      cache='bypassed-without-writing', executorWorkers=max(32, max(args.levels) + 1),
                      callErrorPolicy='observe-existing-retries', sharedQueuePolicy='survey-round-robin',
                      criteria={'requiresCompleteUnchangedSurveys': True, 'pauseAfterRecoveredError': False,
                                'monitorEvaluation': 'compare-each-run-to-own-baseline-no-count-reset-rejection',
                                'guard': 'five-successive-listings-slower-than-baseline-maximum:pause-and-review'},
                      limitations=['Redis cap shared across processes; survey turns are local to the dispatcher process.',
                                   'One external listing operation cannot establish no impact on all users.',
                                   'All selected surveys are available from start; excludes browser/BFF/storage.'],
                      runs=[], sessions=[], interruptedRuns=[])
    def save():
        args.output.parent.mkdir(parents=True, exist_ok=True)
        temporary = args.output.with_suffix('.tmp')
        temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2))
        temporary.replace(args.output)
    api = monitor = None
    session = {'startedAt': datetime.now(timezone.utc).isoformat(), 'baseline': []}
    report['sessions'].append(session)
    report['stopReason'] = None
    save()
    try:
        url = validate_limesurvey_url(args.url)
        await initialize_redis()
        if get_redis_client() is None:
            raise RuntimeError('Shared Redis required')
        api = LimeSurveyClient(url, args.username)
        await run_remote_call(api, api.open, password)
        available = {int(row['sid']) for row in await run_remote_call(api, api.survey.list_surveys)}
        if not set(args.surveys).issubset(available):
            raise ValueError('Requested survey not visible')
        monitor = Monitor(url.rsplit('/admin/remotecontrol', 1)[0])
        await asyncio.to_thread(monitor.login, args.username, password)
        password = None
        await monitor.establish_baseline()
        session['baseline'] = monitor.baseline
        emit({'event': 'baseline-ready', 'p95Ms': percentile([s['operationMs'] for s in monitor.baseline])})
        save()
        completed = {(r['round'], r['N']) for r in report['runs'] if r['complete'] and r['sameContent']}
        reference = next((r for r in report['runs'] if r['complete']), None)
        for repetition in range(1, args.rounds + 1):
            ordered = list(args.levels)
            random.Random(args.seed + repetition).shuffle(ordered)
            surveys = list(args.surveys)
            random.Random(args.seed + repetition).shuffle(surveys)
            for n in ordered:
                if (repetition, n) in completed:
                    continue
                monitor.samples = []
                monitor.violation = monitor.error_type = None
                emit({'event': 'batch-start', 'N': n, 'round': repetition, 'surveys': len(surveys)})
                watcher = asyncio.create_task(monitor.watch())
                batch = asyncio.create_task(measure_batch(api, surveys, (len(surveys), n, n),
                                                         stop_on_call_error=False, use_round_robin=True))
                try:
                    done, _ = await asyncio.wait((watcher, batch), return_when=asyncio.FIRST_COMPLETED)
                    if watcher in done:
                        report['stopReason'] = monitor.violation or 'monitor-stopped'
                        batch.cancel()
                        partial = (await asyncio.gather(batch, return_exceptions=True))[0]
                        interrupted = partial if isinstance(partial, dict) else {}
                        interrupted.update(N=n, round=repetition, session=len(report['sessions'])-1,
                                           monitorSamples=monitor.samples, reason=report['stopReason'])
                        report['interruptedRuns'].append(interrupted)
                        save()
                        return 1
                    result = await batch
                finally:
                    watcher.cancel()
                    await asyncio.gather(watcher, return_exceptions=True)
                    if not batch.done():
                        batch.cancel()
                        await asyncio.gather(batch, return_exceptions=True)
                if reference is None and result['complete']:
                    reference = result
                result.update(N=n, round=repetition, surveyOrder=surveys, isReference=False,
                              monitorSamples=monitor.samples, monitorBaseline=monitor.baseline,
                              monitorSession=len(report['sessions'])-1,
                              sameContent=same_content(reference, result) if reference else False)
                report['runs'].append(result)
                emit({'event': 'batch-end', 'N': n, 'round': repetition,
                      'seconds': round(result['durationMs']/1000, 3), 'metrics': result['metrics'],
                      'complete': result['complete'], 'sameContent': result['sameContent'],
                      'listingSamples': len(monitor.samples),
                      'listingP95Ms': percentile([s['operationMs'] for s in monitor.samples])})
                if not result['complete'] or not result['sameContent']:
                    report['stopReason'] = 'incomplete-or-changed-content'
                save()
                if report['stopReason']:
                    return 1
    except asyncio.CancelledError:
        report['stopReason'] = 'interrupted'
        raise
    except Exception as error:
        report['stopReason'] = type(error).__name__
        emit({'event': 'failed', 'errorType': type(error).__name__})
        return 1
    finally:
        await drain_remote_calls()
        if monitor:
            session['baseline'] = monitor.baseline
            try:
                await asyncio.to_thread(monitor.close)
            except Exception:
                session['adminSessionReleaseFailed'] = True
        if api is not None and api._client is not None:
            try:
                await run_remote_call(api, api.close)
            except Exception:
                session['remoteSessionReleaseFailed'] = True
        await close_redis()
        session['finishedAt'] = datetime.now(timezone.utc).isoformat()
        session['stopReason'] = report['stopReason']
        report['finishedAt'] = session['finishedAt']
        report['sourceUnchangedDuringExperiment'] = report['measurementVersion'] == source_version()
        save()
        emit({'event': 'report', 'runs': len(report['runs']), 'stopReason': report['stopReason']})
    return 0


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', required=True)
    parser.add_argument('--username', required=True)
    parser.add_argument('--surveys', nargs='+', type=int, required=True)
    parser.add_argument('--levels', nargs='+', type=int, required=True)
    parser.add_argument('--rounds', type=int, default=4)
    parser.add_argument('--phase', required=True)
    parser.add_argument('--seed', type=int, default=20260921)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--resume', action='store_true')
    args = parser.parse_args()
    if args.rounds < 1 or not args.levels or min(args.levels) < 1 or len(set(args.levels)) != len(args.levels):
        parser.error('Positive rounds and distinct positive levels required')
    logging.disable(logging.CRITICAL)
    sys.exit(asyncio.run(run(args, getpass.getpass('LimeSurvey password (not stored): '))))
