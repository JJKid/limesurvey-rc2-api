from scripts.calibrate_usl import AdminSurveyMonitor, experiment_plan
import asyncio
import threading


def test_one_factor_plan_is_seeded_and_reference_is_separate():
    first = list(experiment_plan([2, 4, 8], 4, 20260920, 'randomized', True, 3))
    assert first == list(experiment_plan([2, 4, 8], 4, 20260920, 'randomized', True, 3))
    assert len(first) == 16
    for round_number in range(3, 7):
        candidates = [config for repetition, config in first if repetition == round_number]
        assert sorted(candidates) == [(4, 2, 2), (4, 3, 8), (4, 4, 4), (4, 8, 8)]
    assert first != list(experiment_plan([2, 4, 8], 4, 20260921, 'randomized', True, 3))


def test_probe_stops_after_observed_relative_degradation():
    monitor = AdminSurveyMonitor('http://example.invalid')
    try:
        monitor.baseline = [{'operationMs': 250}] * 100
        for _ in range(99):
            monitor.observe({'operationMs': 350})
        assert monitor.violation is None
        monitor.observe({'operationMs': 350})
        assert monitor.violation == 'ordinary-operation-p95-exceeded'
    finally:
        monitor.session.close()


def test_cancelling_monitor_keeps_inflight_probe_result():
    asyncio.run(_cancel_monitor())


async def _cancel_monitor():
    monitor = AdminSurveyMonitor('http://example.invalid')
    started, finish = threading.Event(), threading.Event()

    def slow_sample():
        started.set()
        assert finish.wait(2)
        return {'operationMs': 450}

    monitor._sample = slow_sample
    try:
        watcher = asyncio.create_task(monitor.watch())
        assert await asyncio.to_thread(started.wait, 2)
        watcher.cancel()
        await asyncio.sleep(0)
        assert not watcher.done()
        finish.set()
        await watcher
        assert monitor.samples == [{'operationMs': 450}]
    finally:
        finish.set()
        monitor.session.close()
