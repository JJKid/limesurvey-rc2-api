"""Copy literal numeric choices from a LimeSurvey multi-flexible matrix."""

from decimal import Decimal, DecimalException
import math

from .source_values import _issue, _text, _yes


MAX_MATRIX_CHOICES = 1000


def apply_numeric_matrix_choices(field, attributes, issues):
    step = _text(attributes.get('multiflexible_step')).strip()
    reverse = _yes(attributes.get('reverse'))
    if not step and not reverse:
        return set()
    if _yes(attributes.get('input_boxes')):
        # These settings populate a dropdown, which LimeSurvey does not render for input boxes.
        return {'multiflexible_step', 'reverse'}

    raw_min = _text(attributes.get('multiflexible_min')).strip()
    raw_max = _text(attributes.get('multiflexible_max')).strip()
    try:
        minimum = Decimal(raw_min or '1')
        maximum = Decimal(raw_max) if raw_max else minimum + (10 if raw_min else 9)
        increment = Decimal(step or '1')
        if not all(value.is_finite() for value in (minimum, maximum, increment)) or increment <= 0 or maximum < minimum:
            raise ValueError
        count = (maximum - minimum) // increment + 1
        if count > MAX_MATRIX_CHOICES:
            raise ValueError
        start, direction = (maximum, -increment) if reverse else (minimum, increment)
        choices = [float(start + index * direction) for index in range(int(count))]
        if not all(map(math.isfinite, choices)) or len(set(choices)) != len(choices):
            raise ValueError
    except (ValueError, DecimalException, OverflowError):
        issues.append(_issue('warning', 'INVALID_VALIDATION', 'Numeric matrix choices require literal bounds and a positive step within the supported list size.',
                             field_id=field['id'], question_code=field['code'], details={'rule': 'multiflexible_step', 'sourceValue': step}))
        return set()

    field['matrix']['numericChoices'] = choices
    return {'multiflexible_step', 'reverse'}
