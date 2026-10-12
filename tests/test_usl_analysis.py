"""Synthetic numerical checks only; these are not LimeSurvey measurements."""
import gzip
import json

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("scipy")
from scripts.analyze_usl import analyze_group, fit_usl, load_groups, paired_comparisons, peak_description, usl


def synthetic_report():
    runs = []
    for repetition, noise in enumerate((0.98, 1.0, 1.02, 1.005, 0.995), 1):
        for n in (1, 2, 4, 8, 16, 24):
            calls = [{"outcome": "ok", "attempt": 1, "started": 1, "finished": 1.1,
                      "method": "synthetic_read", "remoteMs": 100}] * 10
            # A failed attempt contributes time, never an extra useful operation.
            if repetition == 1 and n == 8:
                calls = calls + [{"outcome": "ConnectTimeout", "attempt": 1, "started": 0, "finished": 1}]
                calls[0] = {"outcome": "ok", "attempt": 2, "started": 1, "finished": 1.1}
            runs.append({"round": repetition, "triplet": [4, n, n], "durationMs": 10000 / (float(usl(n, 5, 0.1, 0.00625)) * noise),
                         "complete": True, "sameContent": True, "calls": calls,
                         "accountDigest": "synthetic-account", "clientLifecycle": "synthetic",
                         "surveys": [{"sid": "1", "status": "ok", "sourceFingerprint": "source", "fingerprint": "normalized"}]})
    return {"phase": "synthetic-test", "measurementVersion": "test-v1", "surveys": [1], "runs": runs}


def test_known_synthetic_curve_and_boundary_cases():
    n = [1, 2, 4, 8, 16, 24]
    expected = [5, 0.1, 0.00625]  # Maximum exactly N=12.
    params, _ = fit_usl(n, usl(n, *expected))
    assert np.allclose(params, expected, rtol=1e-5)
    assert peak_description(params, 1, 24)["estimate"] == pytest.approx(12)
    assert peak_description([5, 0.1, 0], 1, 24)["estimate"] is None
    assert peak_description([5, 1.1, 0.001], 1, 24)["status"] == "decreasing-for-N-at-least-one"
    assert peak_description([5, 0.1, 0.00001], 1, 24)["status"] == "outside-measured-range"
    with pytest.raises(ValueError):
        fit_usl([1, 2, 4], [1, 2, 3])


def test_retries_failures_versions_and_deterministic_round_bootstrap(tmp_path):
    report = synthetic_report()
    failure = dict(report["runs"][-1], complete=False, sameContent=False, round=6)
    failure["calls"] = [{"outcome": "ConnectTimeout", "attempt": 1}]
    report["runs"].append(failure)
    path = tmp_path / "synthetic.json.gz"
    with gzip.open(path, "wt") as handle:
        json.dump(report, handle)
    groups = load_groups([path])
    assert len(groups) == 1
    recovered = next(r for r in groups[0]["runs"] if r["recoveredCalls"])
    assert recovered["usefulOperations"] == 10
    assert recovered["attempts"] == 11
    assert recovered["includedInFit"]
    result = analyze_group(groups[0], bootstrap=100, seed=7)
    assert result == analyze_group(groups[0], bootstrap=100, seed=7)
    assert result["fit"]["peak"]["supportedInsideMeasuredRange"]
    assert result["fit"]["peak"]["approximate95Interval"] == pytest.approx([12, 12], abs=1e-4)
    assert result["calls"]["outcomes"]["ConnectTimeout"] == 2
    assert result["calls"]["latenciesByMethodMs"]["synthetic_read"]["p99"] == 100
    assert next(level for level in result["levels"] if level["N"] == 24)["excludedBatches"] == 1
    other = tmp_path / "other.json"
    report["measurementVersion"] = "test-v2"
    other.write_text(json.dumps(report))
    assert len(load_groups([path, other])) == 2
    report["measurementVersion"] = "test-v1"
    report["runnerSha256"] = "different-runner"
    other.write_text(json.dumps(report))
    assert len(load_groups([path, other])) == 2
    with pytest.raises(ValueError, match="Repeated input"):
        load_groups([path, path])


def test_changed_content_and_fixed_other_limits_cannot_enter_fit(tmp_path):
    report = synthetic_report()
    report["runs"][-1]["surveys"] = [{"sid": "1", "status": "ok", "sourceFingerprint": "changed", "fingerprint": "changed"}]
    report["runs"][-2]["triplet"] = [4, 3, 16]
    path = tmp_path / "synthetic.json"
    path.write_text(json.dumps(report))
    groups = load_groups([path])
    group = next(g for g in groups if g["policy"] == "fixed-S-N-N")
    assert "content-changed-between-files" in group["runs"][-1]["exclusionReasons"]
    reference = next(g for g in groups if g["policy"].startswith("reference-"))
    assert "not-the-fixed-S-N-N-policy" in reference["runs"][0]["exclusionReasons"]
    assert reference["runs"][0]["completeVerified"]
    report["sourceUnchangedDuringExperiment"] = False
    path.write_text(json.dumps(report))
    assert all(not r["includedInFit"] for g in load_groups([path]) for r in g["runs"])


def test_paired_comparison_known_reduction_preserves_failed_and_recovered_runs(tmp_path):
    report = synthetic_report()
    template = report["runs"][0]
    report["runs"] = []
    for repetition in range(1, 11):
        ref_ms = (20 + repetition) * 1000
        reference = dict(template, round=repetition, triplet=[4, 3, 8], durationMs=ref_ms,
                         sharedQueuePolicy="legacy-polling", callErrorPolicy="observe-existing-retries")
        candidate = dict(template, round=repetition, triplet=[4, 8, 8], durationMs=ref_ms * 0.75,
                         sharedQueuePolicy="process-fifo-before-redis", callErrorPolicy="observe-existing-retries")
        if repetition == 1:
            candidate["calls"] = [dict(c) for c in template["calls"]]
            candidate["calls"][0]["attempt"] = 2
            candidate["calls"].append({"outcome": "ConnectTimeout", "attempt": 1})
        if repetition == 10:
            candidate.update(complete=False, sameContent=False)
        report["runs"].extend((reference, candidate))
    path = tmp_path / "synthetic-paired.json"
    path.write_text(json.dumps(report))
    groups = [analyze_group(g, bootstrap=0) for g in load_groups([path])]
    comparison = paired_comparisons(groups, bootstrap=200, seed=42)[0]
    assert comparison == paired_comparisons(groups, bootstrap=200, seed=42)[0]
    assert comparison["completeVerifiedPairs"] == 9
    assert comparison["referenceSharedQueuePolicy"] == "legacy-polling"
    assert comparison["candidateSharedQueuePolicy"] == "process-fifo-before-redis"
    assert all(g["callErrorPolicy"] == "observe-existing-retries" for g in groups)
    assert comparison["candidateWins"] == 9
    assert comparison["referenceSeconds"] == {"median": 25, "min": 21, "max": 29}
    assert comparison["candidateSeconds"] == {"median": 18.75, "min": 15.75, "max": 21.75}
    assert comparison["reductionOfMediansPercent"] == 25
    assert comparison["pairedReductionPercent"]["approximate95Interval"] == [25, 25]
    assert comparison["allAttemptDiagnostics"]["candidate"]["callErrors"] == 1
    assert comparison["allAttemptDiagnostics"]["candidate"]["recoveredCalls"] == 1
    assert comparison["allAttemptDiagnostics"]["candidate"]["excludedBatches"] == 1
    assert comparison["excludedPairs"] == [{"file": path.name, "round": 10, "reason": "incomplete-or-unverified-pair"}]
    # Both sides may be internally consistent yet have different source content.
    candidate_group = next(g for g in groups if g["policy"] == "fixed-S-N-N")
    for run in candidate_group["runs"]:
        run["contentDigest"] = "different-source"
    assert paired_comparisons(groups, bootstrap=100)[0]["completeVerifiedPairs"] == 0


def test_queue_and_call_error_policies_are_not_silently_pooled(tmp_path):
    report = synthetic_report()
    report["runs"][0]["sharedQueuePolicy"] = "fifo"
    report["runs"][1]["callErrorPolicy"] = "different-policy"
    path = tmp_path / "synthetic-policies.json"
    path.write_text(json.dumps(report))
    groups = load_groups([path])
    assert len(groups) == 3


def test_interrupted_metadata_keeps_failure_with_its_configuration(tmp_path):
    report = synthetic_report()
    report.update(callErrorPolicy="observe-existing-retries", sharedQueuePolicy="process-fifo-before-redis")
    report["interruptedRun"] = {"triplet": [4, 16, 16], "round": 6,
                                "callErrorPolicy": "observe-existing-retries",
                                "sharedQueuePolicy": "process-fifo-before-redis",
                                "monitorSamples": [{"operationMs": 2500}]}
    path = tmp_path / "synthetic-interrupted.json"
    path.write_text(json.dumps(report))
    groups = load_groups([path])
    assert len(groups) == 1
    result = analyze_group(groups[0], bootstrap=0)
    level = next(level for level in result["levels"] if level["N"] == 16)
    assert level["attemptedBatches"] == 6
    assert level["excludedBatches"] == 1
    assert level["allBatchesCompleteUnchanged"] is False
