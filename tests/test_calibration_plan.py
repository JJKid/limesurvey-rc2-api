from services.calibration_plan import representative_sample


def test_sample_has_size_coverage_extremes_and_independent_holdout():
    records = [{"sid": str(i), "questionCount": i * i, "types": ["S"] if i != 18 else ["R"], "groupCount": 2}
               for i in range(1, 37)]
    sample = representative_sample(records)
    selected = {row["sid"] for row in sample["training"]}
    holdout = {row["sid"] for row in sample["holdout"]}
    assert len(selected) == 12
    assert len(holdout) == 24
    assert not selected & holdout
    assert {"1", "18", "36"} <= selected
    assert sample["missingTypes"] == []
    for start in (1, 13, 25):
        assert sum(str(i) in selected for i in range(start, start + 12)) == 4
