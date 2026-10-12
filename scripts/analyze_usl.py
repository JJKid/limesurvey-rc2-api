"""Offline USL analysis of complete calibration batches; never contacts LimeSurvey.

Usage: python scripts/analyze_usl.py phase.json[.gz] --output analysis
Install requirements-calibration.txt in a separate Python 3.12 environment.
N is the configured RPC ceiling, not an assertion of constant active requests.
Only the fixed-S policy (S, N, N) is fitted. Failed runs remain in the output.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import gzip
import hashlib
import json
import math
from pathlib import Path
import re
import warnings

import numpy as np
import scipy
from scipy.optimize import OptimizeWarning, curve_fit

SOURCES = {
    "USL": "https://perfdynamics.blogspot.com/2018/05/usl-scalability-modeling-with-three.html",
    "fit": "https://docs.scipy.org/doc/scipy/reference/generated/scipy.optimize.curve_fit.html",
}


def usl(n, gamma, alpha, beta):
    n = np.asarray(n, dtype=float)
    return gamma * n / (1 + alpha * (n - 1) + beta * n * (n - 1))


def fit_usl(levels, throughputs, initial=None):
    """Equal weight per level mean; constraints do not force a finite maximum."""
    x, y = np.asarray(levels, dtype=float), np.asarray(throughputs, dtype=float)
    if len(set(x)) < 4 or np.any(x < 1) or np.any(y <= 0) or not np.all(np.isfinite(y)):
        raise ValueError("At least four distinct positive levels and finite positive means are required")
    guesses = [initial] if initial is not None else [
        (float(y[0] / x[0]), 0.01, 0.001),
        (float(max(y)), 0.5, 0.00001),
    ]
    fits = []
    for guess in guesses:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", OptimizeWarning)
                params, covariance = curve_fit(
                    usl, x, y, p0=guess, bounds=([1e-12, 0, 0], [np.inf] * 3),
                    method="trf", x_scale="jac", max_nfev=5000,
                )
            fits.append((float(np.sum((y - usl(x, *params)) ** 2)), params, covariance))
        except (RuntimeError, ValueError, FloatingPointError):
            continue
    if not fits:
        raise ValueError("Constrained USL fit did not converge")
    _, params, covariance = min(fits, key=lambda item: item[0])
    return params, covariance


def peak_description(params, minimum, maximum):
    _, alpha, beta = params
    if alpha >= 1:
        return {"status": "decreasing-for-N-at-least-one", "estimate": 1.0}
    if beta <= 1e-10:
        return {"status": "no-identifiable-finite-maximum", "estimate": None}
    peak = max(1.0, math.sqrt((1 - alpha) / beta))
    status = "inside-measured-range" if minimum < peak < maximum else "outside-measured-range"
    return {"status": status, "estimate": peak}


def read_report(path):
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as handle:
        return json.load(handle)


def fingerprints(run):
    return sorted((str(s["sid"]), s.get("sourceFingerprint"), s.get("fingerprint"))
                  for s in run["surveys"] if s.get("status") == "ok")


def load_groups(paths):
    """Never pool different phases, code versions, accounts or execution policies."""
    groups, seen, seen_names, seen_runs = {}, set(), set(), set()
    for path in paths:
        path = Path(path).resolve()
        if path in seen:
            raise ValueError(f"Repeated input: {path}")
        if path.name in seen_names:
            raise ValueError("Input filenames must be distinct to identify experiment blocks")
        seen.add(path)
        seen_names.add(path.name)
        report = read_report(path)
        # Missing version permits single-file analysis only, never silent pooling.
        version = report.get("measurementVersion") or f"unversioned:{path.name}"
        baseline = [s["operationMs"] for s in report.get("monitorBaseline", [])]
        records = list(report.get("runs", []))
        if report.get("interruptedRun"):
            interrupted = dict(report["interruptedRun"])
            interrupted.update(complete=False, sameContent=False, interrupted=True)
            records.append(interrupted)
        for run in records:
            config = run.get("triplet", [])
            if len(config) != 3 or any(not isinstance(v, int) or v < 1 for v in config):
                raise ValueError(f"Invalid concurrency configuration in {path.name}")
            identity = (run.get("startedAt"), tuple(config), run.get("accountDigest"))
            if identity[0] is not None:
                if identity in seen_runs:
                    raise ValueError("A recorded batch appears more than once in the input files")
                seen_runs.add(identity)
            survey_set = sorted(str(s) for s in report.get("surveys", []))
            account = run.get("accountDigest") or next((r.get("accountDigest") for r in records if r.get("accountDigest")), None)
            lifecycle = run.get("clientLifecycle") or next((r.get("clientLifecycle") for r in records if r.get("clientLifecycle")), None)
            call_error_policy = run.get("callErrorPolicy", report.get("callErrorPolicy"))
            queue_policy = run.get("sharedQueuePolicy", report.get("sharedQueuePolicy"))
            policy = "fixed-S-N-N" if config[1] == config[2] else "reference-" + ",".join(map(str, config))
            key_data = [report.get("phase"), version, report.get("runnerSha256"), survey_set, config[0], policy, account, lifecycle,
                        report.get("cache"), call_error_policy, queue_policy, report.get("scope")]
            key = json.dumps(key_data, sort_keys=True)
            group = groups.setdefault(key, {"phase": report.get("phase"), "measurementVersion": version,
                "runnerSha256": report.get("runnerSha256"),
                "surveyIds": survey_set, "fixedSurveys": config[0], "accountDigest": account,
                "policy": policy,
                "clientLifecycle": lifecycle, "cache": report.get("cache"),
                "callErrorPolicy": call_error_policy, "sharedQueuePolicy": queue_policy,
                "scope": report.get("scope"),
                "sources": [], "criteria": report.get("criteria", {}), "runs": [],
                "sourceStops": [], "_reference": None, "_useful": None})
            if group["criteria"] != report.get("criteria", {}):
                raise ValueError("Different stopping criteria cannot be pooled in the same phase")
            if path.name not in group["sources"]:
                group["sources"].append(path.name)
                group["sourceStops"].append({"file": path.name, "stopReason": report.get("stopReason")})
            calls = run.get("calls", [])
            successes = sum(c.get("outcome") == "ok" for c in calls)
            errors = sum(c.get("outcome") not in ("ok", "CancelledError") for c in calls)
            seconds = run.get("durationMs", 0) / 1000
            reasons = []
            if report.get("sourceUnchangedDuringExperiment") is False:
                reasons.append("measurement-code-changed-during-experiment")
            if not run.get("complete") or not run.get("sameContent"):
                reasons.append("incomplete-or-content-not-verified")
            if seconds <= 0 or not math.isfinite(seconds) or successes < 1:
                reasons.append("missing-positive-duration-or-useful-operations")
            if not reasons:
                fingerprint = fingerprints(run)
                if not fingerprint or any(not source or not normalized for _, source, normalized in fingerprint):
                    reasons.append("missing-content-fingerprints")
                elif group["_reference"] is None:
                    group["_reference"], group["_useful"] = fingerprint, successes
                elif fingerprint != group["_reference"]:
                    reasons.append("content-changed-between-files")
                elif successes != group["_useful"]:
                    reasons.append("useful-operation-count-changed")
            active_seconds = sum(max(0, c["finished"] - c["started"]) for c in calls
                                 if "started" in c and "finished" in c)
            complete_verified = not reasons
            if config[1] != config[2]:
                reasons.append("not-the-fixed-S-N-N-policy")
            latencies = defaultdict(list)
            for call in calls:
                if "remoteMs" in call:
                    latencies[call.get("method", "unknown")].append(call["remoteMs"])
            group["runs"].append({
                "file": path.name, "round": run.get("round", run.get("repetition")),
                "startedAt": run.get("startedAt"), "triplet": config, "N": config[2],
                "seconds": seconds or None, "includedInFit": not reasons, "exclusionReasons": reasons,
                "completeVerified": complete_verified,
                "contentDigest": hashlib.sha256(json.dumps(fingerprints(run), separators=(",", ":")).encode()).hexdigest()
                                 if complete_verified else None,
                "usefulOperations": successes, "throughput": successes / seconds if complete_verified else None,
                "attempts": sum("started" in c for c in calls), "callErrors": errors,
                "recoveredCalls": sum(c.get("outcome") == "ok" and c.get("attempt", 1) > 1 for c in calls),
                "cancelledCalls": sum(c.get("outcome") == "CancelledError" for c in calls),
                "outcomes": dict(Counter(c.get("outcome", "unknown") for c in calls)),
                "latenciesByMethodMs": latency_summary(latencies), "_latencies": dict(latencies),
                "peakActive": run.get("metrics", {}).get("peakInFlight"),
                "meanActive": active_seconds / seconds if seconds > 0 else None,
                "rejectedSurveys": [{"sid": s.get("sid"), "status": s.get("status"),
                                     "error": s.get("error"), "rules": s.get("rules", [])}
                                    for s in run.get("surveys", []) if s.get("status") != "ok"],
                "monitorSamplesMs": [s["operationMs"] for s in run.get("monitorSamples", [])],
                "monitorBaselineP95Ms": nearest_p95(baseline),
            })
    return list(groups.values())


def nearest_p95(values):
    return nearest_quantile(values, 0.95)


def nearest_quantile(values, fraction):
    return sorted(values)[max(0, math.ceil(len(values) * fraction) - 1)] if values else None


def latency_summary(by_method):
    return {method: {"attempts": len(values), "p50": nearest_quantile(values, 0.5),
                     "p95": nearest_quantile(values, 0.95), "p99": nearest_quantile(values, 0.99)}
            for method, values in sorted(by_method.items())}


def aggregate_calls(runs):
    latencies, outcomes = defaultdict(list), Counter()
    for run in runs:
        outcomes.update(run["outcomes"])
        for method, values in run["_latencies"].items():
            latencies[method].extend(values)
    return {"outcomes": dict(outcomes), "latenciesByMethodMs": latency_summary(latencies)}


def level_summary(n, runs, criteria):
    valid = [r for r in runs if r["completeVerified"]]
    times = [r["seconds"] for r in valid]
    probes = [p for r in runs for p in r["monitorSamplesMs"]]
    # Each file's probe is checked against its own preceding baseline.
    by_file = defaultdict(list)
    for r in runs:
        by_file[r["file"]].append(r)
    probe_checks = []
    for file_runs in by_file.values():
        p95 = nearest_p95([p for r in file_runs for p in r["monitorSamplesMs"]])
        baseline = file_runs[0]["monitorBaselineP95Ms"]
        probe_checks.append(p95 is not None and baseline is not None and
                            p95 <= min(criteria.get("operationP95MaxMs", 2000), baseline *
                                       (1 + criteria.get("operationP95MaxIncreasePercent", 20) / 100)))
    enough_probes = len(probes) >= criteria.get("minimumProbeSamples", 100)
    return {"N": n, "attemptedBatches": len(runs), "completeVerifiedBatches": len(valid),
            **aggregate_calls(runs),
            "excludedBatches": len(runs) - len(valid),
            "callErrors": sum(r["callErrors"] for r in runs),
            "recoveredCalls": sum(r["recoveredCalls"] for r in runs),
            "meanThroughput": float(np.mean([r["throughput"] for r in valid])) if valid else None,
            "medianSeconds": float(np.median(times)) if valid else None,
            "minSeconds": min(times) if times else None, "maxSeconds": max(times) if times else None,
            "probeSamples": len(probes), "probeP95Ms": nearest_p95(probes),
            "probeCriterionMet": bool(enough_probes and all(probe_checks)),
            "zeroCallErrors": not any(r["callErrors"] for r in runs),
            "allBatchesCompleteUnchanged": len(valid) == len(runs)}


def resample_rounds(runs, rng):
    """Resample entire rounds within each source file, retaining paired levels."""
    files = defaultdict(lambda: defaultdict(list))
    for index, run in enumerate(runs):
        block = run["round"] if run["round"] is not None else f"run-{index}"
        files[run["file"]][block].append(run)
    sampled = []
    for blocks in files.values():
        values = list(blocks.values())
        for index in rng.integers(0, len(values), len(values)):
            sampled.extend(values[index])
    return sampled


def level_means(runs):
    levels = sorted({r["N"] for r in runs if r["includedInFit"]})
    return levels, [float(np.mean([r["throughput"] for r in runs
                                  if r["includedInFit"] and r["N"] == n])) for n in levels]


def analyze_group(group, bootstrap=1000, seed=20260920):
    group = dict(group)
    group.pop("_reference", None)
    group["usefulOperationsPerBatch"] = group.pop("_useful", None)
    runs = group["runs"]
    levels = sorted({r["N"] for r in runs})
    group["levels"] = [level_summary(n, [r for r in runs if r["N"] == n], group["criteria"]) for n in levels]
    group["calls"] = {**aggregate_calls(runs), "latencyPopulation": "All timed attempts, including failed calls; excludes queue wait."}
    group["runs"] = runs = [{k: v for k, v in r.items() if not k.startswith("_")} for r in runs]
    x, y = level_means(runs)
    group["fit"] = {"status": "insufficient-distinct-levels", "requiredLevels": 4}
    if len(x) < 4:
        return group
    try:
        params, covariance = fit_usl(x, y)
    except ValueError as error:
        group["fit"] = {"status": "failed", "reason": str(error)}
        return group
    predicted = usl(x, *params)
    residuals = np.asarray(y) - predicted
    variance = float(np.sum((np.asarray(y) - np.mean(y)) ** 2))
    grid = np.linspace(min(x), max(x), 160)
    rng, bootstrap_params, missing_levels = np.random.default_rng(seed), [], 0
    for _ in range(bootstrap):
        bx, by = level_means(resample_rounds(runs, rng))
        if bx != x:
            missing_levels += 1
            continue
        try:
            bootstrap_params.append(fit_usl(bx, by, initial=params)[0])
        except ValueError:
            continue
    peak = peak_description(params, min(x), max(x))
    bpeaks = [peak_description(p, min(x), max(x)) for p in bootstrap_params]
    minimum_repeats = min(sum(r["includedInFit"] and r["N"] == n for r in runs) for n in x)
    finite = [p["estimate"] for p in bpeaks if p["status"] not in
              ("no-identifiable-finite-maximum", "decreasing-for-N-at-least-one")]
    inside = sum(p["status"] == "inside-measured-range" for p in bpeaks)
    # Do not compute an apparently finite interval after discarding infinite peaks.
    # Failed fits or absent levels are not silently discarded to narrow intervals.
    intervals_available = len(bpeaks) == bootstrap and bootstrap >= 100 and minimum_repeats >= 3
    peak_ci = np.quantile(finite, [0.025, 0.975]).tolist() if len(finite) == len(bpeaks) and intervals_available else None
    identifiable = bool(peak["status"] == "inside-measured-range" and peak_ci and
                        min(x) < peak_ci[0] <= peak_ci[1] < max(x))
    band = np.quantile([usl(grid, *p) for p in bootstrap_params], [0.025, 0.975], axis=0).tolist() if intervals_available else None
    loo = []
    if len(x) >= 5:
        for i, n in enumerate(x):
            try:
                p, _ = fit_usl(x[:i] + x[i + 1:], y[:i] + y[i + 1:])
                estimate = float(usl(n, *p))
                loo.append({"N": n, "observed": y[i], "predicted": estimate,
                            "absoluteRelativeError": abs(estimate - y[i]) / y[i]})
            except ValueError:
                loo.append({"N": n, "fitFailed": True})
    condition = float(np.linalg.cond(covariance)) if np.all(np.isfinite(covariance)) else None
    group["fit"] = {
        "status": "fitted", "formula": "gamma*N/(1+alpha*(N-1)+beta*N*(N-1))",
        "parameters": dict(zip(("gamma", "alpha", "beta"), map(float, params))),
        "levelWeighting": "equal weight per observed level mean",
        "rmse": float(np.sqrt(np.mean(residuals ** 2))),
        "rSquared": 1 - float(np.sum(residuals ** 2)) / variance if variance > 0 else None,
        "covarianceConditionNumber": condition if condition is not None and math.isfinite(condition) else None,
        "residuals": [{"N": n, "observedMean": observed, "predicted": float(pred), "residual": float(res)}
                      for n, observed, pred, res in zip(x, y, predicted, residuals)],
        "leaveOneLevelOut": loo,
        "peak": {**peak, "approximate95Interval": peak_ci, "supportedInsideMeasuredRange": identifiable,
                 "bootstrapFinitePeaks": len(finite), "bootstrapInsideRange": inside},
        "bootstrap": {"requested": bootstrap, "converged": len(bootstrap_params),
                      "omittedMissingLevels": missing_levels, "seed": seed,
                      "minimumCompleteReplicatesPerLevel": minimum_repeats,
                      "intervalsAvailable": intervals_available,
                      "unit": "whole rounds resampled within each input file; complete batches only for fit",
                      "warning": "Approximate percentile intervals conditional on observed rounds and model; not a guarantee or a prediction interval."},
        "curve": {"N": grid.tolist(), "throughput": usl(grid, *params).tolist(),
                  "pointwise95Band": band},
        "interpretation": "Guide further measured comparisons; coefficients do not identify server bottlenecks. No automatic configuration selection.",
    }
    return group


def paired_comparisons(groups, bootstrap=1000, seed=20260920):
    """Compare complete matching file/round blocks; retain all-attempt diagnostics."""
    protocol_fields = ("phase", "measurementVersion", "runnerSha256", "surveyIds", "fixedSurveys", "accountDigest",
                       "clientLifecycle", "cache", "callErrorPolicy", "scope", "criteria")
    results = []
    for reference in (g for g in groups if g["policy"] == "reference-4,3,8"):
        for candidate in (g for g in groups if g["policy"] == "fixed-S-N-N"):
            if any(reference[key] != candidate[key] for key in protocol_fields):
                continue
            for level in candidate["levels"]:
                n = level["N"]
                reference_runs = reference["runs"]
                candidate_runs = [r for r in candidate["runs"] if r["N"] == n]
                blocks, excluded = defaultdict(dict), []
                for side, runs in (("reference", reference_runs), ("candidate", candidate_runs)):
                    for run in runs:
                        block = (run["file"], run["round"])
                        if run["round"] is None:
                            excluded.append({"file": run["file"], "round": None, "reason": "missing-round", "side": side})
                        elif side in blocks[block]:
                            raise ValueError("Duplicate configuration within a file/round block")
                        else:
                            blocks[block][side] = run
                pairs = []
                for (file, repetition), block in sorted(blocks.items()):
                    ref, current = block.get("reference"), block.get("candidate")
                    reason = None
                    if ref is None or current is None:
                        reason = "missing-reference-or-candidate"
                    elif not ref["completeVerified"] or not current["completeVerified"]:
                        reason = "incomplete-or-unverified-pair"
                    elif ref["contentDigest"] != current["contentDigest"] or ref["usefulOperations"] != current["usefulOperations"]:
                        reason = "different-content-or-work-between-pair"
                    if reason:
                        excluded.append({"file": file, "round": repetition, "reason": reason})
                        continue
                    pairs.append({"file": file, "round": repetition, "referenceSeconds": ref["seconds"],
                                  "candidateSeconds": current["seconds"],
                                  "reductionPercent": (1 - current["seconds"] / ref["seconds"]) * 100,
                                  "referenceCallErrors": ref["callErrors"], "candidateCallErrors": current["callErrors"],
                                  "referenceRecoveredCalls": ref["recoveredCalls"], "candidateRecoveredCalls": current["recoveredCalls"]})
                reductions = [p["reductionPercent"] for p in pairs]
                reference_seconds = [p["referenceSeconds"] for p in pairs]
                candidate_seconds = [p["candidateSeconds"] for p in pairs]
                median_ref = float(np.median(reference_seconds)) if pairs else None
                median_candidate = float(np.median(candidate_seconds)) if pairs else None
                interval = None
                if len(pairs) >= 8 and bootstrap >= 100:
                    by_file = defaultdict(list)
                    for pair in pairs:
                        by_file[pair["file"]].append(pair["reductionPercent"])
                    rng, boot_medians = np.random.default_rng(seed), []
                    for _ in range(bootstrap):
                        sample = [values[i] for values in by_file.values()
                                  for i in rng.integers(0, len(values), len(values))]
                        boot_medians.append(float(np.median(sample)))
                    interval = np.quantile(boot_medians, [0.025, 0.975]).tolist()
                results.append({
                    "phase": reference["phase"], "measurementVersion": reference["measurementVersion"],
                    "runnerSha256": reference["runnerSha256"],
                    "referenceTriplet": [4, 3, 8], "candidateTriplet": [4, n, n],
                    "referenceSharedQueuePolicy": reference.get("sharedQueuePolicy"),
                    "candidateSharedQueuePolicy": candidate.get("sharedQueuePolicy"),
                    "pairing": "same file and round, protocol, content fingerprints and useful-operation count; reference queue policy may deliberately differ",
                    "completeVerifiedPairs": len(pairs), "excludedPairs": excluded, "pairs": pairs,
                    "referenceSeconds": {"median": median_ref, "min": min(reference_seconds) if pairs else None,
                                         "max": max(reference_seconds) if pairs else None},
                    "candidateSeconds": {"median": median_candidate, "min": min(candidate_seconds) if pairs else None,
                                         "max": max(candidate_seconds) if pairs else None},
                    "reductionOfMediansPercent": (1 - median_candidate / median_ref) * 100 if pairs else None,
                    "pairedReductionPercent": {"median": float(np.median(reductions)) if pairs else None,
                                               "min": min(reductions) if pairs else None, "max": max(reductions) if pairs else None,
                                               "approximate95Interval": interval},
                    "candidateWins": sum(r > 1e-9 for r in reductions), "candidateLosses": sum(r < -1e-9 for r in reductions),
                    "ties": sum(abs(r) <= 1e-9 for r in reductions),
                    "allAttemptDiagnostics": {"reference": reference["levels"][0], "candidate": level},
                    "bootstrap": {"requested": bootstrap, "seed": seed, "minimumPairsForInterval": 8,
                                  "unit": "paired file/round blocks resampled within each file",
                                  "warning": "Approximate percentile interval conditional on observed complete pairs; failed attempts remain in diagnostics. No automatic selection."},
                })
    return results


def plot_group(group, destination):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, (axis, residual_axis) = plt.subplots(2, 1, figsize=(9, 7), height_ratios=(3, 1), layout="constrained")
    valid = [r for r in group["runs"] if r["completeVerified"]]
    axis.scatter([r["N"] for r in valid], [r["throughput"] for r in valid],
                 s=23, alpha=0.5, color="#53718f", label="Conjuntos completos de encuestas")
    retry = [r for r in valid if r["callErrors"]]
    if retry:
        axis.scatter([r["N"] for r in retry], [r["throughput"] for r in retry],
                     s=60, facecolors="none", edgecolors="#b93b32", label="Con errores recuperados")
    means = [level for level in group["levels"] if level["meanThroughput"] is not None]
    axis.scatter([r["N"] for r in means], [r["meanThroughput"] for r in means],
                 marker="D", s=35, color="#183650", label="Promedio para cada N")
    fit = group["fit"]
    if fit["status"] == "fitted":
        curve = fit["curve"]
        axis.plot(curve["N"], curve["throughput"], color="#168477", label="Curva USL")
        if curve["pointwise95Band"]:
            axis.fill_between(curve["N"], *curve["pointwise95Band"], color="#168477", alpha=0.15,
                              label="Intervalo del 95 % en cada N")
        residual_axis.scatter([r["N"] for r in fit["residuals"]], [r["residual"] for r in fit["residuals"]], color="#183650")
    failed = [r for r in group["levels"] if r["excludedBatches"]]
    for row in failed:
        axis.annotate(f"{row['excludedBatches']} conjunto(s) excluido(s)", (row["N"], 0),
                      xytext=(0, 8), textcoords="offset points", rotation=90, color="#b93b32", fontsize=8)
    axis.set(title=f"Calibración USL · {group['phase']}", ylabel="Consultas útiles por segundo")
    axis.set_ylim(bottom=0)
    axis.legend(fontsize=8, loc="best")
    residual_axis.axhline(0, color="#777777", linewidth=0.7)
    residual_axis.set(xlabel="N: máximo configurado de solicitudes simultáneas", ylabel="Residuo (medido − predicho)")
    for ax in (axis, residual_axis):
        ax.grid(alpha=0.2)
        ax.spines[["top", "right"]].set_visible(False)
    fig.suptitle("Fuente: ejecuciones registradas. USL: Gunther (2018).\nBandas aproximadas condicionadas a datos y modelo; fallos conservados en el informe.", fontsize=9)
    for suffix in ("png", "svg"):
        fig.savefig(destination.with_suffix(f".{suffix}"), dpi=180)
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", nargs="+", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--bootstrap", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=20260920)
    parser.add_argument("--no-plots", action="store_true")
    args = parser.parse_args()
    if args.bootstrap < 0:
        parser.error("--bootstrap must be nonnegative")
    groups = [analyze_group(g, args.bootstrap, args.seed) for g in load_groups(args.inputs)]
    comparisons = paired_comparisons(groups, args.bootstrap, args.seed)
    args.output.mkdir(parents=True, exist_ok=True)
    result = {"schema": "usl-analysis-v1", "sources": SOURCES,
              "versions": {"numpy": np.__version__, "scipy": scipy.__version__},
              "inputHashes": {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in args.inputs},
              "groups": groups, "pairedComparisons": comparisons}
    target = args.output / "analysis.json"
    target.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    if not args.no_plots:
        for i, group in enumerate(groups, 1):
            label = re.sub(r"[^A-Za-z0-9_-]", "-", str(group["phase"]))
            plot_group(group, args.output / f"usl-{i}-{label}")
    print(json.dumps({"output": str(target), "groups": [
        {"phase": g["phase"], "levels": g["levels"],
         "fitStatus": g["fit"]["status"], "peak": g["fit"].get("peak")}
        for g in groups], "pairedComparisons": [
            {key: value for key, value in comparison.items() if key not in ("pairs", "allAttemptDiagnostics")}
            for comparison in comparisons]}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
