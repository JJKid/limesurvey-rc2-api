"""Read-only single-limit USL experiments using the production survey loader.

Run with --help. Credentials are prompted, never stored. Fitting is offline.
"""
from __future__ import annotations
import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import getpass
import hashlib
from html.parser import HTMLParser
import json
import logging
from pathlib import Path
import random
import statistics
import sys
import time
from urllib.parse import urljoin, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.limesurvey_url import validate_limesurvey_url
from infrastructure.redis_client import initialize_redis, close_redis, get_redis_client
from services.citric_session_adapter import TimeoutHttpSession
from services.concurrency_calibration import measure_batch, same_content
from services.concurrency_measurements import percentile
from services.limesurvey_client import LimeSurveyClient
from services.remote_call_executor import run_remote_call, drain_remote_calls


def emit(value):
    print(json.dumps(value, ensure_ascii=False), flush=True)


class HiddenInputs(HTMLParser):
    def __init__(self):
        super().__init__()
        self.values = {}

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == 'input' and values.get('type') == 'hidden' and values.get('name'):
            self.values[values['name']] = values.get('value', '')


class AdminSurveyMonitor:
    """Measure an authenticated survey listing, outside the import semaphore."""
    def __init__(self, base):
        self.base = base.rstrip('/')
        self.operation_url = self.base + '/admin/survey/sa/listsurveys'
        self.baseline, self.samples = [], []
        self.violation = self.error_type = None
        self.session = TimeoutHttpSession()

    def login(self, username, password):
        url = self.base + '/admin/authentication/sa/login'
        response = self.session.get(url, timeout=(5, 10))
        response.raise_for_status()
        parser = HiddenInputs()
        parser.feed(response.text)
        if 'YII_CSRF_TOKEN' not in parser.values:
            raise RuntimeError('Expected LimeSurvey login form')
        parser.values.update(user=username, password=password, authMethod='Authdb',
                             action='login', login_submit='login', loginlang='es')
        response = self.session.post(url, data=parser.values, timeout=(5, 10))
        parser.values.clear()
        for _ in range(5):
            if not response.is_redirect:
                break
            target = urljoin(response.url, response.headers['Location'])
            if (urlsplit(target).scheme, urlsplit(target).netloc) != (urlsplit(self.base).scheme, urlsplit(self.base).netloc):
                raise RuntimeError('Cross-origin login redirect')
            response = self.session.get(target, timeout=(5, 10))
        if response.status_code != 200 or 'id="loginform"' in response.text:
            raise RuntimeError('Admin login failed')
        self._sample()

    def _sample(self):
        started = time.perf_counter()
        response = self.session.get(self.operation_url, timeout=(5, 5))
        duration = (time.perf_counter() - started) * 1000
        if response.status_code != 200 or 'survey-grid' not in response.text or 'id="loginform"' in response.text:
            raise RuntimeError('Authenticated survey listing unavailable')
        return {'time': time.time(), 'operationMs': duration, 'queue': None, 'activeProcesses': None}

    def close(self):
        try:
            self.session.get(self.base + '/admin/authentication/sa/logout', timeout=(5, 10))
        finally:
            self.session.close()

    async def establish_baseline(self):
        for index in range(100):
            self.baseline.append(await asyncio.to_thread(self._sample))
            if index % 10 == 0:
                emit({'event': 'monitor-baseline', 'samples': index + 1, 'required': 100})
            await asyncio.sleep(2)
        if percentile([s['operationMs'] for s in self.baseline]) > 2000:
            raise RuntimeError('Ordinary operation already exceeds 2s p95')

    def observe(self, sample):
        self.samples.append(sample)
        if len(self.samples) >= 100:
            limit = min(2000, percentile([s['operationMs'] for s in self.baseline]) * 1.2)
            if percentile([s['operationMs'] for s in self.samples[-100:]]) > limit:
                self.violation = 'ordinary-operation-p95-exceeded'

    async def watch(self):
        while True:
            probe = asyncio.create_task(asyncio.to_thread(self._sample))
            try:
                self.observe(await asyncio.shield(probe))
            except asyncio.CancelledError:
                # Cancellation does not stop the HTTP thread. Drain and record it
                # before reusing the session or switching the experimental level.
                try:
                    self.observe(await probe)
                except Exception as error:
                    self.error_type = type(error).__name__
                    self.violation = 'monitoring-unavailable-or-http-error'
                return
            except Exception as error:
                self.error_type = type(error).__name__
                self.violation = 'monitoring-unavailable-or-http-error'
            if self.violation:
                return
            await asyncio.sleep(2)


def experiment_plan(levels, rounds, seed, order, include_reference=False, round_start=1):
    """One factor N; four admitted surveys and per-survey ceiling derived as N."""
    candidates = [(4, level, level) for level in levels]
    if include_reference:
        candidates.append((4, 3, 8))
    for repetition in range(round_start, round_start + rounds):
        ordered = list(candidates)
        if order == 'randomized':
            random.Random(seed + repetition).shuffle(ordered)
        yield from ((repetition, config) for config in ordered)


def source_version():
    root = Path(__file__).resolve().parents[1]
    paths = sorted(p for folder in ('core', 'services', 'repositories', 'infrastructure', 'schemas', 'models')
                   for p in (root / folder).rglob('*')
                   if p.is_file() and p.suffix in ('.py', '.js', '.json'))
    paths.extend(sorted(root.glob('*.py')))
    digest = hashlib.sha256()
    for path in paths:
        digest.update(str(path.relative_to(root)).encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


async def run(args, password):
    workers = max(32, max(args.levels) + 1)
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=workers))
    report = {
        'method': 'single-limit-USL', 'measurementVersion': source_version(),
        'runnerSha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'startedAt': datetime.now(timezone.utc).isoformat(),
        'scope': 'adapter-download-normalize-validate', 'phase': args.phase,
        'policy': {'admittedSurveys': 4, 'perSurveyLimit': 'N', 'sharedServerLimit': 'N',
                   'reference': [4, 3, 8] if args.include_reference else None},
        'cache': 'bypassed-without-writing', 'executorWorkers': workers,
        'callErrorPolicy': 'observe-existing-retries',
        'sharedQueuePolicy': 'process-fifo-before-redis',
        'referenceSharedQueuePolicy': 'legacy-redis-polling' if args.include_reference else None,
        'requestedLevels': args.levels, 'requestedRounds': args.rounds,
        'order': args.order, 'seed': args.seed, 'roundStart': args.round_start, 'surveys': args.surveys,
        'criteria': {'operationP95MaxMs': 2000, 'operationP95MaxIncreasePercent': 20,
                     'minimumProbeSamples': 100, 'minimumImprovementPercent': 5,
                     'requiresCompleteUnchangedSurveys': True,
                     'retryPolicy': 'unchanged-production-two-attempts',
                     'pauseAfterAnyCallError': True},
        'limitations': ['External authenticated survey-listing probe; no server internal telemetry.',
                        'Finite batch, base language, cache bypassed; excludes BFF/UI/persistence.'],
        'runs': [], 'stopReason': None,
    }
    api = monitor = None

    def save():
        args.output.parent.mkdir(parents=True, exist_ok=True)
        temporary = args.output.with_suffix('.tmp')
        temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2))
        temporary.replace(args.output)

    try:
        url = validate_limesurvey_url(args.url)
        await initialize_redis()
        if get_redis_client() is None:
            raise RuntimeError('Shared Redis required')
        api = LimeSurveyClient(url, args.username)
        await run_remote_call(api, api.open, password)
        available = {int(row['sid']) for row in await run_remote_call(api, api.survey.list_surveys)}
        report['visibleSurveyCount'] = len(available)
        if not set(args.surveys).issubset(available):
            raise ValueError('Requested survey not visible to this account')
        monitor = AdminSurveyMonitor(url.rsplit('/admin/remotecontrol', 1)[0])
        await asyncio.to_thread(monitor.login, args.username, password)
        password = None
        await monitor.establish_baseline()
        report['monitorBaseline'] = monitor.baseline
        emit({'event': 'baseline-ready', 'p95Ms': percentile([s['operationMs'] for s in monitor.baseline])})
        save()
        reference, samples_by_config = None, {}
        for repetition, config in experiment_plan(args.levels, args.rounds, args.seed, args.order, args.include_reference, args.round_start):
            key = ','.join(map(str, config))
            monitor.samples = list(samples_by_config.get(key, []))
            monitor.violation = monitor.error_type = None
            before = len(monitor.samples)
            surveys = list(args.surveys)
            random.Random(args.seed + repetition).shuffle(surveys)
            emit({'event': 'batch-start', 'N': config[2], 'triplet': config, 'round': repetition, 'surveys': len(surveys)})
            watcher = asyncio.create_task(monitor.watch())
            # Allow the existing retry to finish; never hide its failed attempt.
            batch = asyncio.create_task(measure_batch(api, surveys, config, stop_on_call_error=False))
            try:
                done, _ = await asyncio.wait((watcher, batch), return_when=asyncio.FIRST_COMPLETED)
                if watcher in done:
                    report['stopReason'] = monitor.violation
                    batch.cancel()
                    await asyncio.gather(batch, return_exceptions=True)
                    report['interruptedRun'] = {'triplet': config, 'round': repetition,
                                               'isReference': config == (4, 3, 8),
                                               'callErrorPolicy': 'observe-existing-retries',
                                               'sharedQueuePolicy': 'legacy-redis-polling' if config == (4, 3, 8) else 'process-fifo-before-redis',
                                               'monitorErrorType': monitor.error_type,
                                               'monitorSamples': monitor.samples[before:]}
                    break
                result = await batch
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
                if not batch.done():
                    batch.cancel()
                    await asyncio.gather(batch, return_exceptions=True)
            result.update(round=repetition, surveyOrder=surveys, monitorSamples=monitor.samples[before:])
            samples_by_config[key] = list(monitor.samples)
            if reference is None and result['complete']:
                reference = result
            result['sameContent'] = same_content(reference, result) if reference else False
            result['N'] = config[2]
            result['isReference'] = config == (4, 3, 8)
            report['runs'].append(result)
            if monitor.violation:
                report['stopReason'] = monitor.violation
            elif not result['complete']:
                report['stopReason'] = 'incomplete-survey'
            elif not result['sameContent']:
                report['stopReason'] = 'source-or-normalized-content-changed'
            elif result['metrics']['errors']:
                report['stopReason'] = 'call-error-pause-before-further-load'
            emit({'event': 'batch-end', 'N': config[2], 'triplet': config, 'round': repetition,
                  'seconds': round(result['durationMs']/1000, 3), 'metrics': result['metrics'],
                  'probeSamples': len(monitor.samples),
                  'probeP95Ms': percentile([s['operationMs'] for s in monitor.samples]),
                  'stopReason': report['stopReason']})
            save()
            if report['stopReason']:
                break
    except asyncio.CancelledError:
        report['stopReason'] = 'interrupted'
        raise
    except Exception as error:
        report['stopReason'] = type(error).__name__
        emit({'event': 'failed', 'errorType': type(error).__name__})
    finally:
        await drain_remote_calls()
        if monitor:
            report['monitorBaseline'] = monitor.baseline
            try:
                await asyncio.to_thread(monitor.close)
            except Exception:
                report['adminSessionReleaseFailed'] = True
        if api is not None and api._client is not None:
            try:
                await run_remote_call(api, api.close)
            except Exception:
                report['remoteSessionReleaseFailed'] = True
        await close_redis()
        report['finishedAt'] = datetime.now(timezone.utc).isoformat()
        report['sourceUnchangedDuringExperiment'] = report['measurementVersion'] == source_version()
        save()
        emit({'event': 'report', 'path': str(args.output), 'runs': len(report['runs']), 'stopReason': report['stopReason']})
    return 1 if report['stopReason'] else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', required=True)
    parser.add_argument('--username', required=True)
    parser.add_argument('--surveys', nargs='+', type=int, required=True)
    parser.add_argument('--levels', nargs='+', type=int, required=True)
    parser.add_argument('--rounds', type=int, default=4)
    parser.add_argument('--round-start', type=int, default=1)
    parser.add_argument('--phase', required=True)
    parser.add_argument('--order', choices=['ascending', 'randomized'], default='randomized')
    parser.add_argument('--seed', type=int, default=20260920)
    parser.add_argument('--include-reference', action='store_true')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.rounds < 1 or args.round_start < 1 or min(args.levels) < 1 or len(set(args.levels)) != len(args.levels):
        parser.error('Positive rounds and distinct positive levels required')
    if args.order == 'ascending':
        args.levels.sort()
    if not args.url.rstrip('/').endswith('/admin/remotecontrol'):
        parser.error('Canonical /admin/remotecontrol endpoint required')
    logging.disable(logging.CRITICAL)
    try:
        return asyncio.run(run(args, getpass.getpass('LimeSurvey password (not stored): ')))
    except KeyboardInterrupt:
        return 130


if __name__ == '__main__':
    sys.exit(main())
