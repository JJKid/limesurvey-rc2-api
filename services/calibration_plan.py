"""Deterministic survey sampling for explicit calibration runs."""

from collections import Counter
from decimal import Decimal, ROUND_HALF_UP
import random


def proportional_sample(records, search_percent, seed):
    """Proportional allocation, then random sampling without replacement per size third.

    The percentage is an explicit experiment budget, not a NIST/USL constant.
    Keep the historical coverage-based selector below for reproducing old plans.
    """
    percent = Decimal(str(search_percent))
    if not percent.is_finite() or not 0 < percent < 100:
        raise ValueError('search_percent must be between 0 and 100')
    ordered = sorted(records, key=lambda r: (r['questionCount'], int(r['sid'])))
    if len({int(r['sid']) for r in ordered}) != len(ordered):
        raise ValueError('Survey IDs must be unique')
    count = len(ordered)
    if count < 6:
        raise ValueError('At least six processable surveys are needed for two sets in three size groups')
    buckets = [ordered[count*i//3:count*(i+1)//3] for i in range(3)]
    target = int((count * percent / 100).to_integral_value(rounding=ROUND_HALF_UP))
    quotas = [target * len(b) // count for b in buckets]
    remainder_order = sorted(range(3), key=lambda i: (-(target * len(buckets[i]) % count), i))
    for i in remainder_order[:target-sum(quotas)]:
        quotas[i] += 1
    if any(q < 1 or q >= len(b) for q, b in zip(quotas, buckets)):
        raise ValueError('This percentage leaves a size group empty in search or confirmation; choose another percentage')
    rng = random.Random(seed)
    chosen = {int(r['sid']) for b, q in zip(buckets, quotas) for r in rng.sample(b, q)}
    training = [r for r in ordered if int(r['sid']) in chosen]
    holdout = [r for r in ordered if int(r['sid']) not in chosen]
    types = {t for r in ordered for t in r['types']}
    selected_types = {t for r in training for t in r['types']}
    return dict(training=training, holdout=holdout, populationCount=count,
                populationTypes=sorted(types), trainingTypes=sorted(selected_types),
                missingTypes=sorted(types-selected_types), requestedSearchPercent=float(percent),
                actualSearchPercent=100*len(training)/count, seed=seed,
                selectionMethod='size-thirds-proportional-random-without-replacement-v1',
                strata=[dict(count=len(b), searchCount=q, confirmationCount=len(b)-q,
                             minQuestions=b[0]['questionCount'], maxQuestions=b[-1]['questionCount'])
                        for b, q in zip(buckets, quotas)])


def representative_sample(records, per_size=4):
    """Cover three size strata, rare question types and both size extremes.

    Records describe surveys already checked by the full loader. Keep source
    failures in the census separately; never reinterpret a failed load as fast.
    """
    ordered = sorted(records, key=lambda row: (row["questionCount"], row["sid"]))
    strata = [ordered[len(ordered) * i // 3:len(ordered) * (i + 1) // 3] for i in range(3)]
    frequencies = Counter(kind for row in ordered for kind in set(row["types"]))
    selected = []
    seen = set()
    for index, bucket in enumerate(strata):
        remaining = list(bucket)
        chosen = []
        if remaining and index in (0, 2):
            extreme = remaining.pop(0 if index == 0 else -1)
            chosen.append(extreme)
            seen.update(extreme["types"])
        while remaining and len(chosen) < per_size:
            def score(row):
                novelty = sum(1 / frequencies[kind] for kind in sorted(set(row["types"]) - seen))
                distance = min((abs(row["questionCount"] - c["questionCount"]) for c in chosen), default=0)
                return novelty, distance, row.get("groupCount", 0), row["sid"]
            candidate = max(remaining, key=score)
            remaining.remove(candidate)
            chosen.append(candidate)
            seen.update(candidate["types"])
        selected.extend(chosen)
    ids = {row["sid"] for row in selected}
    holdout = [row for row in ordered if row["sid"] not in ids]
    return {
        "training": selected,
        "holdout": holdout,
        "populationCount": len(ordered),
        "populationTypes": sorted(frequencies),
        "trainingTypes": sorted(seen),
        "missingTypes": sorted(set(frequencies) - seen),
        "strata": [{"count": len(bucket), "minQuestions": bucket[0]["questionCount"] if bucket else None,
                    "maxQuestions": bucket[-1]["questionCount"] if bucket else None} for bucket in strata],
    }
