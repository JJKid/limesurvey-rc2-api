"""Translate literal LimeSurvey multiple-input sliders into portable controls."""

from math import isfinite

from .numeric_slider_expressions import parse_slider_reference
from .source_values import _issue, _optional_number, _text, _yes


def apply_numeric_sliders(field: dict, attributes: dict, condition_references, issues: list[dict]) -> set[str]:
    if field['source']['nativeType'] != 'K' or not _yes(attributes.get('slider_layout')):
        return set()

    step_key = 'slider_accuracy' if _text(attributes.get('slider_accuracy')).strip() else 'slider_step'
    names = ('slider_min', 'slider_max', step_key, 'slider_default')
    raw = {name: _text(attributes.get(name)).strip() for name in names}
    values = {name: _optional_number(value) for name, value in raw.items()}
    targets = ('min', 'max', 'step', 'start')
    references = {}
    for name, target in zip(names, targets):
        if not raw[name] or values[name] is not None and isfinite(values[name]):
            continue
        reference = parse_slider_reference(raw[name], condition_references)
        if not reference:
            issues.append(_issue(
                'warning', 'INVALID_VALIDATION',
                f'El deslizador {field["code"]} requiere un número, una pregunta numérica o aritmética compatible en {name}.',
                field_id=field['id'], question_code=field['code'],
                details={'rule': name, 'sourceValue': raw[name]},
            ))
            return set()
        references[target] = reference

    validation = field['responseValidation']
    minimum = values['slider_min'] if values['slider_min'] is not None else validation.get('itemMin', 0)
    maximum = values['slider_max'] if values['slider_max'] is not None else validation.get('itemMax', 100)
    step = values[step_key] if values[step_key] is not None else 1
    initial = values['slider_default']
    if (not isfinite(maximum - minimum) or minimum >= maximum or not 0 < step <= maximum - minimum
            or (validation.get('integer') and any(value % 1 for value in (minimum, maximum, step)))
            or (initial is not None and not minimum <= initial <= maximum)):
        return set()

    slider = {'min': minimum, 'max': maximum, 'step': step}
    if initial is not None:
        slider['start'] = initial
        if _yes(attributes.get('slider_default_set', '1')) and 'defaultValue' not in field:
            total = initial * len(field['subquestions'])
            if (not validation.get('itemMin', minimum) <= initial <= validation.get('itemMax', maximum)
                    or (validation.get('integer') and initial % 1)
                    or not validation.get('sumMin', total) <= total <= validation.get('sumMax', total)
                    or validation.get('sumEquals', total) != total):
                return set()
            field['defaultValue'] = {row['code']: str(initial) for row in field['subquestions']}
    elif _yes(attributes.get('slider_middlestart')):
        if references:
            slider['startAtMiddle'] = True
        else:
            slider['start'] = minimum + (maximum - minimum) / 2
    if references:
        slider['references'] = references
    field.setdefault('rendering', {})['numericSlider'] = slider
    converted = {'slider_layout', 'slider_min', 'slider_max', step_key, 'slider_default', 'slider_middlestart'}
    # A dynamic starting position is visual. Only a known value can be
    # stored as a default before the respondent enters the source answer.
    if 'start' in references and _yes(attributes.get('slider_default_set', '1')):
        issues.append(_issue(
            'warning', 'INVALID_VALIDATION',
            f'El deslizador {field["code"]} usa una posición inicial dinámica y requiere una respuesta explícita.',
            field_id=field['id'], question_code=field['code'],
            details={'rule': 'slider_default_set', 'sourceValue': raw['slider_default']},
        ))
    converted.add('slider_default_set')
    return converted
