"""Normalize field visibility and report unsupported syntax without executing it."""

import logging
import os
import re
from typing import Any, Dict, List, Optional
from .condition_parser import UnsupportedConditionError, parse_limesurvey_condition
from .source_values import _issue, _text

logger = logging.getLogger("uvicorn.error")


def field_visibility_expression(question: Dict[str, Any]) -> str:
    """Select the field rule once for both conversion and source counting."""
    return next((value for key in ("relevance", "condition", "full_condition")
                 if (value := _text(question.get(key)).strip()) and value != "1"), "")


def report_child_relevance(children: List[Dict[str, Any]], issues: List[Dict[str, Any]],
                           field_id: str, question_code: str) -> None:
    """Retain unsupported per-item relevance as a diagnostic, not parent visibility."""
    spanish = os.environ.get("APP_LOCALE", "es").strip().lower().replace("_", "-").split("-")[0] == "es"
    for child in children:
        expression = _text(child.get("relevance"))
        if expression.strip().lower() in {"", "1", "true"}:
            continue
        identity = f"{_text(child.get('title'))} (qid={_text(child.get('qid'))})"
        message = (f"La relevancia de la subpregunta {identity} no se ejecuta; se conserva en este diagnóstico."
                   if spanish else f"Relevance for subquestion {identity} is not executed; it is retained in this diagnostic.")
        log_unsupported_condition(expression, scope="field", owner=question_code)
        issues.append(_issue("warning", "UNSUPPORTED_SOURCE_EXPRESSION", message,
                             field_id=field_id, question_code=question_code,
                             details={"sourceExpression": expression}))


def normalize_field_visibility(
    question: Dict[str, Any],
    condition_references: Dict[str, tuple[str, Optional[str]]],
    issues: List[Dict[str, Any]],
    field_id: str,
    question_code: str,
    *, row_code: Optional[str] = None, child_question_id: Optional[str] = None,
) -> Dict[str, Any]:
    # Group relevance is represented once on SurveyStructure.groups. Formly
    # combines it with this field-level condition when producing the runtime
    # projection, so it must not be copied into every field here.
    expression = field_visibility_expression(question)
    if not expression:
        return {}
    diagnostics: list[UnsupportedConditionError] = []
    try:
        condition = parse_limesurvey_condition(
            expression,
            condition_references,
            # Row this/self need an explicit response-cell context. A synthetic
            # parent_row code could instead name an unrelated real question.
            current_field_code=None if row_code else question_code,
            diagnostics=diagnostics,
        )
        result = {"condition": condition if condition is not None else {"type": "constant", "value": True}}
    except UnsupportedConditionError as error:
        diagnostics = [error]
        result = {}
    for error in {str(error): error for error in diagnostics}.values():
        log_unsupported_condition(expression, scope="field", owner=question_code)
        issues.append(_issue(
            "warning", error.issue_code, str(error),
            field_id=field_id, question_code=question_code,
            details={"sourceExpression": expression, **({"rowCode": row_code, "childQuestionId": child_question_id or ""} if row_code else {})},
        ))
    return result


def log_unsupported_condition(expression: str, scope: str, owner: str) -> None:
    """Record the unsupported syntax family without logging survey answer data."""
    function_match = re.search(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(", expression)
    suffixes = sorted(set(re.findall(r"\.([A-Za-z_][A-Za-z0-9_]*)", expression)))
    logger.warning(
        "unsupported_expression_script scope=%s owner=%s function=%s suffixes=%s",
        scope,
        owner,
        function_match.group(1).lower() if function_match else "none",
        ",".join(suffix.lower() for suffix in suffixes) or "none",
    )
