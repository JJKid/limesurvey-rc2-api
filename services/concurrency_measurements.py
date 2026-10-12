"""Opt-in measurements for calibration; never retain survey text or credentials."""

from contextvars import ContextVar
from dataclasses import dataclass, field
import math


@dataclass
class CallMeasurements:
    calls: list = field(default_factory=list)
    source_fingerprints: dict = field(default_factory=dict)
    stop_requested: bool = False
    stop_on_call_error: bool = True


measurements: ContextVar = ContextVar("ls_call_measurements", default=None)
survey_id: ContextVar = ContextVar("ls_measured_survey", default=None)


def percentile(values, fraction=0.95):
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * fraction) - 1)] if ordered else None


def summarize_calls(calls):
    """Use actual worker execution intervals, not time queued for a worker."""
    events = []
    for call in calls:
        if "started" in call:
            events.extend(((call["started"], 1), (call["finished"], -1)))
    active = peak = 0
    for _, delta in sorted(events):
        active += delta
        peak = max(peak, active)
    return {
        "attempts": sum("started" in call for call in calls),
        "cancelled": sum(call["outcome"] == "CancelledError" for call in calls),
        "errors": sum(call["outcome"] not in ("ok", "CancelledError") for call in calls),
        "peakInFlight": peak,
        "remoteP95Ms": percentile([c["remoteMs"] for c in calls if "remoteMs" in c]),
        "localWaitP95Ms": percentile([c["localWaitMs"] for c in calls if "localWaitMs" in c]),
        "sharedWaitP95Ms": percentile([c["sharedWaitMs"] for c in calls if "sharedWaitMs" in c]),
        "workerWaitP95Ms": percentile([c["workerWaitMs"] for c in calls if "workerWaitMs" in c]),
    }
