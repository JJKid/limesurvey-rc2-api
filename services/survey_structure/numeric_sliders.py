"""Translate literal LimeSurvey multiple-input sliders into portable controls."""

from math import isfinite

from .source_values import _optional_number, _text, _yes


def apply_numeric_sliders(field: dict, attributes: dict) -> set[str]:
    if field['source']['nativeType'] != 'K' or not _yes(attributes.get('slider_layout')):
        return set()

    step_key = 'slider_accuracy' if _text(attributes.get('slider_accuracy')).strip() else 'slider_step'
    names = ('slider_min', 'slider_max', step_key, 'slider_default')
    raw = {name: _text(attributes.get(name)).strip() for name in names}
    values = {name: _optional_number(value) for name, value in raw.items()}
    if any(raw[name] and (values[name] is None or not isfinite(values[name])) for name in names):
        return set()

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
        slider['start'] = minimum + (maximum - minimum) / 2
    field.setdefault('rendering', {})['numericSlider'] = slider
    return {'slider_layout', 'slider_min', 'slider_max', step_key, 'slider_default',
            'slider_default_set', 'slider_middlestart'}
