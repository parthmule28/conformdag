"""What a setting expression evaluates to in Airflow, worked out without running anything."""

from __future__ import annotations

import ast
import operator
from collections.abc import Callable, Mapping, Sequence
from datetime import timedelta
from typing import Any, Final, cast

# The value of an expression that cannot be followed with certainty.
UNKNOWN: Final = object()

# timedelta and pendulum.duration take these in this order. pendulum also takes years and months,
# whose length depends on the calendar, so a call that uses them is unknown.
DURATION_UNITS: Final = ("days", "seconds", "microseconds", "milliseconds", "minutes", "hours", "weeks")
DURATION_CALLS: Final = frozenset({"datetime.timedelta", "pendulum.duration"})

_OPERATORS: Final[Mapping[type[ast.operator], Callable[[Any, Any], Any]]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}
# Larger than any number of seconds a timedelta holds. It stops arithmetic from growing without limit.
_LARGEST: Final = 1e15


class Duration(float):
    """A timedelta, in seconds. Its own type keeps it apart from a plain number in arithmetic."""


def plain(value: object) -> object:
    """Return ``value`` without the types that are only used while evaluating."""
    if isinstance(value, Duration):
        return float(value)
    if isinstance(value, list):
        return [plain(item) for item in cast("list[object]", value)]
    if isinstance(value, dict):
        return {key: plain(item) for key, item in cast("dict[str, object]", value).items()}
    return value


def _is_number(value: object) -> bool:
    return type(value) in (int, float)


def duration(arguments: Sequence[object], keywords: Mapping[str, object]) -> object:
    """Return the duration that ``timedelta`` or ``pendulum.duration`` makes of these arguments."""
    if len(arguments) > len(DURATION_UNITS):
        return UNKNOWN
    units: dict[str, object] = dict(zip(DURATION_UNITS, arguments, strict=False))
    if units.keys() & keywords.keys() or keywords.keys() - set(DURATION_UNITS):
        return UNKNOWN
    units.update(keywords)
    # An argument that is not understood makes the whole value unknown. It never counts as zero.
    if not all(_is_number(value) for value in units.values()):
        return UNKNOWN
    try:
        return Duration(timedelta(**cast("dict[str, float]", units)).total_seconds())
    except (OverflowError, ValueError):
        return UNKNOWN


def negate(value: object) -> object:
    if isinstance(value, Duration):
        return Duration(-value)
    return -cast(float, value) if _is_number(value) else UNKNOWN


def arithmetic(node: ast.operator, left: object, right: object) -> object:
    """Add, subtract, multiply or divide numbers and durations. Python decides which pairs work."""
    apply = _OPERATORS.get(type(node))
    if apply is None or not all(isinstance(side, Duration) or _is_number(side) for side in (left, right)):
        return UNKNOWN
    try:
        result = apply(*(timedelta(seconds=side) if isinstance(side, Duration) else side for side in (left, right)))
    except (ArithmeticError, TypeError, ValueError):
        return UNKNOWN
    if isinstance(result, timedelta):
        return Duration(result.total_seconds())
    return result if abs(result) <= _LARGEST else UNKNOWN
