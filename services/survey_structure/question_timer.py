"""Convert LimeSurvey's question timers into the portable contract."""

from .source_values import _optional_number, _text, _yes

TIMED_QUESTION_TYPES = frozenset({'S', 'T', 'U', 'X', 'L', '!'})
TIMER_SETTINGS = frozenset({
    'time_limit', 'time_limit_action', 'time_limit_disable_next', 'time_limit_disable_prev',
    'time_limit_countdown_message', 'time_limit_message', 'time_limit_message_delay',
    'time_limit_warning', 'time_limit_warning_message', 'time_limit_warning_display_time',
    'time_limit_warning_2', 'time_limit_warning_2_message', 'time_limit_warning_2_display_time',
})
_ACTIONS = {'1': 'warn-and-advance', '2': 'advance', '3': 'lock-answer'}


def _seconds(value, minimum=1):
    number = _optional_number(value)
    return number if isinstance(number, int) and minimum <= number <= 2_147_483_647 else None


def _message(value, language):
    if isinstance(value, dict):
        value = value.get(language)
    return _text(value).strip() or None


def normalize_question_timer(native_type, attributes, language):
    duration = _seconds(attributes.get('time_limit'))
    action = _ACTIONS.get(_text(attributes.get('time_limit_action')).strip() or '1')
    if native_type not in TIMED_QUESTION_TYPES or duration is None or action is None:
        return None, set()

    timer = {'seconds': duration, 'action': action}
    converted = set(TIMER_SETTINGS)
    for source, target in (
        ('time_limit_disable_next', 'disableNext'), ('time_limit_disable_prev', 'disablePrevious'),
    ):
        if _text(attributes.get(source)).strip():
            timer[target] = _yes(attributes[source])
    for source, target in (
        ('time_limit_countdown_message', 'countdownMessage'), ('time_limit_message', 'expiryMessage'),
    ):
        message = _message(attributes.get(source), language)
        if message is not None:
            timer[target] = message

    delay_key = 'time_limit_message_delay'
    delay = _seconds(attributes.get(delay_key), minimum=0)
    if delay is not None:
        timer['expiryMessageSeconds'] = delay
    elif _text(attributes.get(delay_key)).strip():
        converted.discard(delay_key)

    warnings = []
    for prefix in ('time_limit_warning', 'time_limit_warning_2'):
        threshold = _seconds(attributes.get(prefix), minimum=0)
        if threshold is None or threshold > duration:
            if _text(attributes.get(prefix)).strip():
                converted.difference_update((prefix, f'{prefix}_message', f'{prefix}_display_time'))
            continue
        if not threshold:
            continue
        warning = {'secondsBeforeExpiry': threshold}
        display_key = f'{prefix}_display_time'
        display = _seconds(attributes.get(display_key), minimum=0)
        if display:
            warning['displaySeconds'] = display
        elif display is None and _text(attributes.get(display_key)).strip():
            converted.discard(display_key)
        message = _message(attributes.get(f'{prefix}_message'), language)
        if message is not None:
            warning['message'] = message
        warnings.append(warning)
    if warnings:
        timer['warnings'] = warnings

    return timer, converted
