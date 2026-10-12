"""Select N from verified full-survey repetitions, without remote calls."""
import pytest
from scripts.calibration import candidates


def evidence(durations, rounds=3):
    return {"groups": [{"levels": [
        {"N": n, "medianSeconds": seconds, "completeVerifiedBatches": rounds}
        for n, seconds in durations.items()],
        "runs": [{"N": n, "round": r, "completeVerified": True}
                 for n in durations for r in range(1, rounds + 1)]}]}


def test_fast_but_incomplete_configuration_cannot_win():
    measured = evidence({4: 2, 8: 1, 16: .01})
    measured["groups"][0]["levels"][-1]["completeVerifiedBatches"] = 2
    with pytest.raises(ValueError, match="Faltan"):
        candidates(measured, [4, 8, 16], 3)


@pytest.mark.parametrize("durations,best", [({4: 3, 8: 1, 16: 2}, 8),
                                            ({4: 1, 8: 1, 16: 2}, 4)])
def test_selection_uses_verified_candidates_and_lower_n_for_ties(durations, best):
    result = candidates(evidence(durations), list(durations), 3)
    assert result["bestObservedN"] == best
    assert set(result["levels"]) <= set(durations)


def test_duplicate_completed_round_does_not_replace_missing_round():
    measured = evidence({4: 3, 8: 1, 16: 2})
    measured["groups"][0]["runs"][0]["round"] = 2
    with pytest.raises(ValueError, match="duplicados"):
        candidates(measured, [4, 8, 16], 3)
