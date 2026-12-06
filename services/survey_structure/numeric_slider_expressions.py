"""Translate bounded numeric slider expressions without evaluating source code."""

import ast
from math import isfinite
import re

from .condition_references import ConditionReferenceIndex, UnsupportedConditionError, resolve_reference

_REFERENCE = re.compile(r'(?<![\w.])(?:\d+X\d+X\d+|[A-Za-z_][A-Za-z0-9_]*)(?:\.NAOK)?\b', re.I)
_OPERATORS = {ast.Add: '+', ast.Sub: '-', ast.Mult: '*', ast.Div: '/'}


def parse_slider_reference(raw: str, references) -> str | list | None:
    if not isinstance(references, ConditionReferenceIndex) or len(raw) > 256:
        return None
    text = raw.strip()
    if text.startswith('{') and text.endswith('}'):
        text = text[1:-1].strip()
    names: dict[str, str] = {}

    def bind(match):
        code, row = resolve_reference(match[0], references)
        if row is not None or references.questions.get(code, {}).get('type') != 'N':
            raise UnsupportedConditionError('A slider expression needs an individual numeric question.')
        name = f'ref{len(names)}'
        names[name] = code
        return name

    def tokens(node):
        if isinstance(node, ast.Constant) and type(node.value) in {int, float} and isfinite(node.value):
            return [node.value]
        if isinstance(node, ast.Name) and node.id in names:
            return [{'fieldCode': names[node.id]}]
        if isinstance(node, ast.BinOp) and type(node.op) in _OPERATORS:
            return [*tokens(node.left), *tokens(node.right), {'operator': _OPERATORS[type(node.op)]}]
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.UAdd):
            return tokens(node.operand)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return [0, *tokens(node.operand), {'operator': '-'}]
        raise UnsupportedConditionError('Unsupported slider arithmetic.')

    # The upstream setting accepts numeric ExpressionScript. Limit this
    # projection to basic arithmetic and declared numeric responses.
    if not re.fullmatch(r'[A-Za-z0-9_.+*/() \t-]+', text):
        return None
    try:
        expression = _REFERENCE.sub(bind, text)
        if not names:
            return None
        output = tokens(ast.parse(expression, mode='eval').body)
    except (SyntaxError, OverflowError, UnsupportedConditionError):
        return None
    if len(output) == 1 and isinstance(output[0], dict):
        return output[0]['fieldCode']
    return output if len(output) <= 32 else None
