"""Read question attributes for the selected LimeSurvey language."""

import re
from typing import Any

from .source_values import _clean_html, _record, _text
from .text_sanitizer import contains_embedded_javascript


def question_attributes(question: dict[str, Any]) -> dict[str, Any]:
    result = _record(question.get("result"))
    attributes = _record(result.get("attributes") or question.get("attributes"))
    localized = _record(result.get("attributes_lang") or question.get("attributes_lang"))
    return {
        **attributes,
        **{
            name: value for name, value in localized.items()
            if _text(value).strip() and (
                name in {"other_replace_text", "em_validation_q_tip", "choice_title", "rank_title"}
                or name.startswith("time_limit_") and name.endswith("_message")
            )
        },
    }


def apply_other_label(field: dict[str, Any], attributes: dict[str, Any]) -> bool:
    """Copy the literal label when the native question supports an Other option."""
    if not field.get("other") or field["source"]["nativeType"] not in {"L", "!", "M", "P"}:
        return False
    value = attributes.get("other_replace_text")
    if not isinstance(value, str) or contains_embedded_javascript(value):
        return False
    label = _clean_html(value)
    # Dynamic substitutions and split prefix/suffix labels require more than a label.
    if not label or "|" in label or re.search(r"\{[^{}]+\}", label):
        return False
    field["other"]["label"] = label
    return True
