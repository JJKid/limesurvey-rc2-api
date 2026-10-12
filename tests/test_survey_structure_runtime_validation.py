from pathlib import Path
import json
import subprocess

import pytest

from services.survey_structure.contract import (
    SCHEMA_DIRECTORY,
    VALIDATOR_PATH,
    SurveyStructureContractError,
    validate_survey_structure,
    validate_survey_load_result,
)

CASES_PATH = Path(__file__).resolve().parent.parent / "schemas" / "validation-cases.json"


# The full catalog runs in survey-structure/test/validation-parity.test.mjs.
# Here exercise the Python boundary: both entry points, success and rejection.
BOUNDARY_CASE_NAMES = {
    "minimal", "empty editable draft", "valid field reference", "duplicate code",
    "unknown group", "valid load result", "invalid nested survey", "wrong issue details",
}
BOUNDARY_CASES = [case for case in json.loads(CASES_PATH.read_text()) if case["name"] in BOUNDARY_CASE_NAMES]
assert {case["name"] for case in BOUNDARY_CASES} == BOUNDARY_CASE_NAMES


@pytest.mark.parametrize("example", BOUNDARY_CASES, ids=lambda case: case["name"])
def test_python_boundary_accepts_and_rejects_shared_contract_values(example):
    validate = validate_survey_structure if example["contract"] == "SurveyStructure" else validate_survey_load_result
    if example["valid"]:
        assert validate(example["value"]) is example["value"]
    else:
        with pytest.raises(SurveyStructureContractError):
            validate(example["value"])


def test_generated_contract_artifact_is_available_to_fastapi():
    schema_directory = Path(__file__).resolve().parent.parent / "schemas"
    assert SCHEMA_DIRECTORY == schema_directory
    assert VALIDATOR_PATH.is_file()
    assert (schema_directory / "survey-structure.schema.json").is_file()
    assert (schema_directory / "survey-load-result.schema.json").is_file()


@pytest.mark.parametrize("failure", [FileNotFoundError(), subprocess.TimeoutExpired("node", 5)])
def test_complete_validator_failure_never_accepts_unchecked_data(monkeypatch, failure):
    def fail(*args, **kwargs):
        raise failure
    monkeypatch.setattr("services.survey_structure.contract.subprocess.run", fail)
    with pytest.raises(RuntimeError, match="unavailable"):
        validate_survey_structure({"surveyStructureVersion": "2.1.0", "id": "test", "fields": []})


def test_python_output_is_validated_against_the_shared_contract():
    valid = {
        "surveyStructureVersion": "2.1.0",
        "id": "123",
        "fields": [{"id": "1", "code": "Q1", "type": "short-text", "label": "Name"}],
    }
    assert validate_survey_structure(valid) is valid


def test_misspelled_python_output_property_is_rejected():
    invalid = {
        "surveyStructureVersion": "2.1.0",
        "id": "123",
        "fields": [{
            "id": "1",
            "code": "Q1",
            "type": "short-text",
            "label": "Name",
            "renderign": {"widget": "text-input"},
        }],
    }
    with pytest.raises(SurveyStructureContractError, match="renderign"):
        validate_survey_structure(invalid)
