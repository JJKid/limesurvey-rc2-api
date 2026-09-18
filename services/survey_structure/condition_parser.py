"""Translate the supported LimeSurvey condition subset into portable condition trees."""

from __future__ import annotations

import re
import json
import math
from typing import Any, Dict, List, Mapping, Optional, Tuple


from .condition_references import (ConditionReference, ConditionReferenceIndex, UnsupportedConditionError,
                                   build_condition_references, resolve_reference as _resolve_reference)
from .condition_tokens import split_logical as _split_logical, strip_outer_parentheses as _strip_outer_parentheses
from .condition_tokens import split_arguments
from .condition_aggregates import parse_aggregate


_COMPARISON = re.compile(
    r"^([A-Za-z0-9_]+(?:X[0-9]+X[0-9]+X[0-9]+)?(?:_[A-Za-z0-9]+)*(?:#[01])?)"
    r"(?:\.(?:NAOK|code))?\s*(==|!=|>=|<=|>|<)\s*(.+)$",
    re.IGNORECASE,
)

_OPERATORS = {
    "==": "equals",
    "!=": "not-equals",
    ">": "greater-than",
    ">=": "greater-than-or-equal",
    "<": "less-than",
    "<=": "less-than-or-equal",
}

_MACRO_TARGET = r"((?:that|self)(?:\.[A-Za-z0-9_]+)*)"
_COUNT = re.compile(
    rf"^count\s*\(\s*{_MACRO_TARGET}\s*\)\s*(==|!=|>=|<=|>|<)\s*([0-9]+)$",
    re.IGNORECASE,
)
_COUNTIF = re.compile(
    rf"^countif\s*\(\s*['\"](?:Y|1)['\"]\s*,\s*{_MACRO_TARGET}\s*\)"
    r"\s*(==|!=|>=|<=|>|<)\s*([0-9]+)$",
    re.IGNORECASE,
)
_COUNTIFOP = re.compile(
    rf"^countifop\s*\(\s*['\"]==['\"]\s*,\s*['\"](?:Y|1)['\"]\s*,\s*{_MACRO_TARGET}\s*\)"
    r"\s*(==|!=|>=|<=|>|<)\s*([0-9]+)$",
    re.IGNORECASE,
)


def parse_limesurvey_condition(
    expression: str,
    references: Mapping[str, ConditionReference],
    current_field_code: Optional[str] = None,
    *,
    _allow_if: bool = True,
) -> Dict[str, Any] | None:
    """Return a neutral condition tree, or ``None`` for an unconditional expression."""
    normalized = _strip_outer_parentheses((expression or "").strip())
    if not normalized or normalized.lower() in {"1", "true"}:
        return None
    if normalized.lower() in {"0", "false"}:
        return {
            "type": "constant",
            "value": False,
        }

    parts = _split_logical(normalized, "or")
    if len(parts) > 1:
        return {
            "type": "any",
            "conditions": [_required(parse_limesurvey_condition(part, references, current_field_code, _allow_if=_allow_if), part) for part in parts],
        }

    parts = _split_logical(normalized, "and")
    if len(parts) > 1:
        return {
            "type": "all",
            "conditions": [_required(parse_limesurvey_condition(part, references, current_field_code, _allow_if=_allow_if), part) for part in parts],
        }

    if re.match(r"^not\b", normalized, re.IGNORECASE):
        nested = re.sub(r"^not\b", "", normalized, count=1, flags=re.IGNORECASE).strip()
        return {
            "type": "not",
            "condition": _required(parse_limesurvey_condition(nested, references, current_field_code, _allow_if=_allow_if), nested),
        }
    if normalized.startswith("!"):
        nested = normalized[1:].strip()
        return {
            "type": "not",
            "condition": _required(parse_limesurvey_condition(nested, references, current_field_code, _allow_if=_allow_if), nested),
        }

    conditional = re.fullmatch(r'if\s*\((.*)\)', normalized, re.I | re.S)
    if conditional:
        # ponytail: one-level lowering only; nesting needs a bounded conditional AST.
        if not _allow_if:
            raise UnsupportedConditionError('Nested if is unsupported; boolean expansion is limited to one level.')
        arguments = split_arguments(conditional.group(1))
        if len(arguments) != 3:
            raise UnsupportedConditionError('Boolean if requires exactly three arguments.')
        branches = [_required(parse_limesurvey_condition(argument, references, current_field_code, _allow_if=False), argument)
                    for argument in arguments]
        if any(_contains_bare_response(branch) for branch in branches):
            raise UnsupportedConditionError('Boolean if requires explicit conditions, not response-value branches.')
        test, when_true, when_false = branches
        return {'type': 'any', 'conditions': [
            {'type': 'all', 'conditions': [test, when_true]},
            {'type': 'all', 'conditions': [{'type': 'not', 'condition': test}, when_false]},
        ]}

    aggregate = parse_aggregate(normalized, references, current_field_code, _OPERATORS)
    if aggregate:
        return aggregate

    selection_count = next((pattern.match(normalized) for pattern in (_COUNT, _COUNTIF, _COUNTIFOP) if pattern.match(normalized)), None)
    if selection_count:
        selector, operator, value = selection_count.groups()
        parts = selector.split('.')
        macro = parts.pop(0)
        referenced_field = parts.pop(0) if macro.lower() == 'that' and parts else None
        subselectors = parts[:-1] if parts and parts[-1].lower() in {'naok', 'code'} else parts
        if any(part.lower() != 'nocomments' for part in subselectors):
            raise UnsupportedConditionError(f'Unsupported LimeSurvey count selector: {selector}. Use explicit .NAOK response cells; sq_ requires the source runtime field map.')
        target = _resolve_macro_reference(macro, referenced_field, references, current_field_code)
        count_type = _count_type(normalized, target[0], parts, references)
        return {
            "type": count_type,
            "responseReference": _reference_payload(target),
            "operator": _OPERATORS[operator],
            "value": int(value),
        }

    empty_match = re.match(r"^(?:is_empty|empty)\s*\(([^)]+)\)$", normalized, re.IGNORECASE)
    if empty_match:
        reference = empty_match.group(1).strip()
        if re.fullmatch(r'this(?:\.(?:NAOK|code))?', reference, re.I):
            reference = _current_scalar_reference(current_field_code, references)
        return {
            "type": "not-answered",
            "responseReference": _reference_payload(_resolve_reference(reference, references)),
        }

    comparison = _COMPARISON.match(normalized)
    if comparison:
        reference, operator, raw_value = comparison.groups()
        if reference.lower() == 'this':
            reference = _current_scalar_reference(current_field_code, references)
        return {
            "type": "comparison",
            "responseReference": _reference_payload(_resolve_reference(reference, references)),
            "operator": _OPERATORS[operator],
            "value": _literal(raw_value),
        }

    bare_reference = re.match(r"^([A-Za-z0-9_]+(?:X[0-9]+X[0-9]+X[0-9]+)?(?:_[A-Za-z0-9]+)*)(?:\.(?:NAOK|code))?$", normalized)
    if bare_reference:
        return {
            "type": "answered",
            "responseReference": _reference_payload(_resolve_reference(bare_reference.group(1), references)),
        }

    raise UnsupportedConditionError(f"Unsupported LimeSurvey condition: {expression}")


def _count_type(expression, code, selectors, references) -> str:
    """Distinguish selected options from answered cells before building the tree."""
    selected_match = re.match(r'^countif(?:op)?\s*\(\s*(?:[\'\"]==[\'\"]\s*,\s*)?[\'\"]([Y1])[\'\"]', expression, re.I)
    selected_value = selected_match.group(1) if selected_match else None
    if selected_value not in {None, 'Y', '1'}:
        raise UnsupportedConditionError('Count criteria are case-sensitive; only selected codes Y and 1 are supported.')
    if not isinstance(references, ConditionReferenceIndex):
        if selected_value == '1':
            raise UnsupportedConditionError('Counting value 1 requires numeric-checkbox matrix metadata.')
        return 'selection-count'
    question = references.questions.get(code, {})
    native = question.get('type')
    selected_only = selected_match is not None
    other = str(question.get('other', '')).upper() == 'Y'
    excludes_comments = 'nocomments' in [part.lower() for part in selectors]
    if native in {'M', 'P'} and selected_value != '1' and not other and (native == 'M' or excludes_comments):
        return 'selection-count'
    if native == 'R' and not selected_only:
        return 'selection-count'
    attributes = (question.get('result') or {}).get('attributes') or question.get('attributes') or {}
    if native == ':' and selected_value == '1' and str(attributes.get('multiflexible_checkbox', '')).upper() in {'1', 'Y'}:
        return 'selection-count'
    if native in {'Q', ';', ':', 'F', 'H', 'B', '1'} and not selected_only:
        if native != ':' or str(attributes.get('multiflexible_checkbox', '')).upper() not in {'1', 'Y'}:
            return 'answered-count'
    raise UnsupportedConditionError(
        f'Count expression for "{code}" (LimeSurvey type {native}) includes responses or filters '
        'that cannot be counted faithfully by the supported neutral condition. The condition was omitted.'
    )


def _contains_bare_response(condition):
    if condition['type'] == 'answered':
        return True
    if condition['type'] in {'all', 'any'}:
        return any(_contains_bare_response(child) for child in condition['conditions'])
    return condition['type'] == 'not' and _contains_bare_response(condition['condition'])


def _current_scalar_reference(current, references):
    if not current:
        raise UnsupportedConditionError('The "this" variable requires a current scalar question context.')
    if isinstance(references, ConditionReferenceIndex):
        native = references.questions.get(current, {}).get('type')
        if native not in {'S', 'T', 'N', 'D', 'Y', 'G', 'L', '!'}:
            raise UnsupportedConditionError('The "this" variable requires a specific response cell; question-level context is insufficient.')
    return current



def _resolve_macro_reference(
    macro: str,
    referenced_field: Optional[str],
    references: Mapping[str, ConditionReference],
    current_field_code: Optional[str],
) -> ConditionReference:
    if macro.lower() == "that":
        if not referenced_field:
            raise UnsupportedConditionError('The "that" macro requires a question code.')
        reference = _resolve_reference(referenced_field, references)
        if reference[1]:
            raise UnsupportedConditionError('The "that" macro requires a whole question, not a response cell.')
        return reference
    if not current_field_code:
        raise UnsupportedConditionError(
            'The "self" macro requires the current question context, which is not available here.'
        )
    if referenced_field and referenced_field.lower() not in {"naok", "code"}:
        raise UnsupportedConditionError(
            f'Unsupported LimeSurvey self sub-selector: {referenced_field}'
        )
    return _resolve_reference(current_field_code, references)


def _reference_payload(reference: ConditionReference) -> Dict[str, str]:
    field_code, response_item_code = reference
    payload = {"fieldCode": field_code}
    if response_item_code:
        payload["responseItemCode"] = response_item_code
    return payload



def _literal(raw_value: str) -> Any:
    value = _strip_outer_parentheses(raw_value.strip())
    if re.fullmatch(r'"(?:[^"\\]|\\.)*"', value):
        try:
            return json.loads(value)
        except ValueError as error:
            raise UnsupportedConditionError(f"Unsupported quoted condition value: {raw_value}") from error
    if re.fullmatch(r"'(?:[^'\\]|\\.)*'", value):
        return value[1:-1].replace("\\'", "'").replace("\\\\", "\\")
    lowered = value.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    if lowered in {"null", "none"}:
        return None
    try:
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("Non-finite numeric literal")
        return int(number) if number.is_integer() else number
    except ValueError as error:
        raise UnsupportedConditionError(f"Unsupported condition literal: {raw_value}") from error


def _required(condition: Dict[str, Any] | None, expression: str) -> Dict[str, Any]:
    if condition is None:
        return {"type": "constant", "value": True}
    return condition


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()
