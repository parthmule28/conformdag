"""What a setting expression evaluates to in Airflow, worked out without running anything."""

from __future__ import annotations

import ast
import operator
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from enum import Enum
from typing import Any, Final, Protocol, cast


class Unknown(Enum):
    """The value of an expression that cannot be followed with certainty."""

    UNKNOWN = "unknown"


UNKNOWN: Final = Unknown.UNKNOWN


@dataclass(eq=False)
class Table:
    """A dict with string keys. A dict or list inside it is held as UNKNOWN."""

    values: dict[str, object]
    # Lines of the parts that could not be read. They may hold keys that are not in ``values``.
    unread: tuple[int, ...] = ()
    # Keys that a part written after them, and not read, may replace.
    doubtful: frozenset[str] = frozenset()


@dataclass(eq=False)
class Items:
    """A list, tuple or set. ``known`` holds the entries that are certainly in it."""

    known: list[object]
    complete: bool = True


@dataclass(frozen=True)
class Group:
    """A TaskGroup, with the default_args its tasks get from it and from the groups around it."""

    defaults: Table


@dataclass(frozen=True)
class Date:
    """A datetime, by its day. ``aware`` is whether the source gives it a timezone, or None."""

    day: tuple[int, int, int]
    aware: bool | None


# pendulum and Airflow give a timezone unless told not to; datetime does not.
DATE_CALLS: Final = {"datetime": False, "datetime.datetime": False, "pendulum.datetime": True} | {
    f"{module}.datetime": True
    for module in ("airflow.sdk.timezone", "airflow.utils.timezone", "airflow.providers.common.compat.sdk.timezone")
}
_UTC_NAMES: Final = frozenset(
    {"UTC", "datetime.UTC", "datetime.timezone.utc", "pendulum.UTC", "pytz.UTC", "pytz.utc"}
    | {"airflow.utils.timezone.utc", "airflow.sdk.timezone.utc"}
)
_ZONE_CALLS: Final = frozenset({"pendulum.timezone", "zoneinfo.ZoneInfo"})
_SCALARS: Final = (str, int, float, bool, type(None))
_COMPARISONS: Final[Mapping[type[ast.cmpop], Callable[[Any, Any], Any]]] = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
}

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
# A larger result, or an expression nested deeper, is unknown. This bounds what an expression can cost.
_LARGEST_NUMBER: Final = 1e15
_LONGEST_LIST: Final = 1000
_LONGEST_TEXT: Final = 10_000
_DEEPEST: Final = 40


class Duration(float):
    """A timedelta, in seconds. Its own type keeps it apart from a plain number in arithmetic."""


class Names(Protocol):
    """The names an expression can use."""

    def value(self, name: str) -> object: ...

    def origin(self, node: ast.expr) -> str | None:
        """Return the dotted name that a called expression stands for."""
        ...


def plain(value: object) -> object:
    """Return ``value`` as records hold it, or UNKNOWN when any part of it is not known."""
    if isinstance(value, Duration):
        return float(value)
    if isinstance(value, Items):
        entries = [plain(item) for item in value.known]
        return entries if value.complete and UNKNOWN not in entries else UNKNOWN
    if isinstance(value, Table):
        known = {key: plain(item) for key, item in value.values.items()}
        return known if not value.unread and UNKNOWN not in known.values() else UNKNOWN
    return UNKNOWN if isinstance(value, (Group, Date)) else value


def truth(value: object) -> bool | None:
    """Return whether Python takes a number, string or None as true, or None when that is not known."""
    return bool(value) if isinstance(value, _SCALARS) else None


def merge_into(target: Table, source: object, line: int) -> None:
    """Add what ``source`` holds to ``target``, later entries winning.

    A part that cannot be read may replace any entry that is there already.
    """
    if not isinstance(source, Table):
        target.unread = (*target.unread, line)
        target.doubtful = frozenset(target.values)
        return
    kept = frozenset(target.values) - frozenset(source.values)
    target.doubtful = (kept if source.unread else target.doubtful & kept) | source.doubtful
    target.values.update(source.values)
    target.unread = (*target.unread, *source.unread)


def set_key(target: Table, key: object, value: object, line: int) -> None:
    """Apply ``target[key] = value``."""
    if not isinstance(key, str):
        merge_into(target, UNKNOWN, line)
        return
    merge_into(target, Table({key: UNKNOWN if isinstance(value, (Table, Items)) else value}), line)


def evaluate(node: ast.expr, names: Names, depth: int = 0) -> object:
    """Return the value of an expression, following only what is certain."""
    if depth > _DEEPEST:
        return UNKNOWN
    if isinstance(node, ast.Constant):
        value = node.value
        return value if isinstance(value, (str, int, float, bool, type(None))) else UNKNOWN
    if isinstance(node, ast.Name):
        return names.value(node.id)
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return _items(node, names, depth + 1)
    if isinstance(node, ast.Dict):
        return _table(node, names, depth + 1)
    if isinstance(node, ast.UnaryOp):
        return _unary(node, names, depth + 1)
    if isinstance(node, ast.BoolOp):
        return _either(node, names, depth + 1)
    if isinstance(node, ast.Compare) and len(node.ops) == 1:
        right = evaluate(node.comparators[0], names, depth + 1)
        return _compare(node.ops[0], evaluate(node.left, names, depth + 1), right)
    if isinstance(node, ast.IfExp):
        test = truth(evaluate(node.test, names, depth + 1))
        return UNKNOWN if test is None else _element(node.body if test else node.orelse, names, depth + 1)
    if isinstance(node, ast.JoinedStr):
        return _text(node, names, depth + 1)
    if isinstance(node, ast.BinOp):
        return _binary(node, names, depth + 1)
    if isinstance(node, ast.Subscript):
        return _key(evaluate(node.value, names, depth + 1), evaluate(node.slice, names, depth + 1), UNKNOWN)
    if isinstance(node, ast.Call):
        return _call(node, names, depth + 1)
    return UNKNOWN


def _binary(node: ast.BinOp, names: Names, depth: int) -> object:
    left, right = evaluate(node.left, names, depth), evaluate(node.right, names, depth)
    if isinstance(node.op, ast.BitOr) and (isinstance(left, Table) or isinstance(right, Table)):
        union = Table({})
        merge_into(union, left, node.left.lineno)
        merge_into(union, right, node.right.lineno)
        return union
    if isinstance(node.op, (ast.Add, ast.BitOr)) and (isinstance(left, Items) or isinstance(right, Items)):
        return _join_lists([left, right])
    return arithmetic(node.op, left, right)


def _join_lists(sides: Sequence[object]) -> object:
    """Join lists. A side that cannot be read may add entries that are not listed."""
    read = [side for side in sides if isinstance(side, Items)]
    if sum(len(side.known) for side in read) > _LONGEST_LIST:
        return UNKNOWN
    complete = len(read) == len(sides) and all(side.complete for side in read)
    return Items([entry for side in read for entry in side.known], complete)


def _key(table: object, key: object, default: object) -> object:
    """Read one key, with ``default`` where the dict certainly has no such key."""
    if not isinstance(table, Table) or not isinstance(key, str) or key in table.doubtful:
        return UNKNOWN
    if key in table.values:
        return table.values[key]
    return UNKNOWN if table.unread else default


def _unary(node: ast.UnaryOp, names: Names, depth: int) -> object:
    value = evaluate(node.operand, names, depth)
    if isinstance(node.op, ast.USub):
        return negate(value)
    if isinstance(node.op, ast.Not) and (result := truth(value)) is not None:
        return not result
    return UNKNOWN


def _either(node: ast.BoolOp, names: Names, depth: int) -> object:
    """Return the operand that ``and`` or ``or`` gives. A dict or list is not passed on."""
    stops_at = isinstance(node.op, ast.Or)
    value: object = UNKNOWN
    for operand in node.values:
        value = _element(operand, names, depth)
        result = truth(value)
        if result is None:
            return UNKNOWN
        if result is stops_at:
            break
    return value


def _compare(node: ast.cmpop, left: object, right: object) -> object:
    apply: Callable[[Any, Any], Any] | None = _COMPARISONS.get(type(node))
    # A duration is a float here, and must not compare equal to a number.
    comparable = type(left) is type(right) or (_is_number(left) and _is_number(right))
    if apply is None or not comparable or not isinstance(left, _SCALARS):
        return UNKNOWN
    try:
        # Ordering None, or a number against a string, raises.
        return apply(left, right)
    except TypeError:
        return UNKNOWN


def _text(node: ast.JoinedStr, names: Names, depth: int) -> object:
    """Return an f-string of values that are certain."""
    parts: list[str] = []
    for part in node.values:
        if isinstance(part, ast.Constant):
            parts.append(str(part.value))
            continue
        part = cast(ast.FormattedValue, part)
        value = evaluate(part.value, names, depth)
        spec = "" if part.format_spec is None else _text(cast(ast.JoinedStr, part.format_spec), names, depth)
        # A long run of digits would ask for a very long string.
        if type(value) not in _SCALARS or not isinstance(spec, str) or re.search(r"\d{4}", spec):
            return UNKNOWN
        convert = {ord("r"): repr, ord("a"): ascii, ord("s"): str}.get(part.conversion)
        try:
            parts.append(format(value if convert is None else convert(value), spec))
        except (TypeError, ValueError):
            return UNKNOWN
        if sum(map(len, parts)) > _LONGEST_TEXT:
            return UNKNOWN
    return "".join(parts)


def _date(node: ast.Call, names: Names, depth: int, aware_by_default: bool) -> object:
    keywords = {keyword.arg: keyword.value for keyword in node.keywords if keyword.arg}
    if len(keywords) != len(node.keywords) or any(isinstance(argument, ast.Starred) for argument in node.args):
        return UNKNOWN
    parts: list[object] = []
    for index, name in enumerate(("year", "month", "day")):
        written = node.args[index] if index < len(node.args) else keywords.get(name)
        parts.append(UNKNOWN if written is None else evaluate(written, names, depth))
    if not all(type(part) is int for part in parts):
        return UNKNOWN
    year, month, day = cast("list[int]", parts)
    try:
        date(year, month, day)
    except (OverflowError, ValueError):
        return UNKNOWN
    zone = node.args[7] if len(node.args) > 7 else keywords.get("tz", keywords.get("tzinfo"))
    return Date((year, month, day), aware_by_default if zone is None else _has_zone(zone, names, depth))


def _has_zone(node: ast.expr, names: Names, depth: int) -> bool | None:
    value = evaluate(node, names, depth)
    if value is None:
        return False
    if isinstance(value, str) or names.origin(node) in _UTC_NAMES:
        return True
    return True if isinstance(node, ast.Call) and names.origin(node.func) in _ZONE_CALLS else None


def _element(node: ast.expr, names: Names, depth: int) -> object:
    """Return an entry of a dict or list. One that is itself a dict or list is not looked into."""
    value = evaluate(node, names, depth)
    return UNKNOWN if isinstance(value, (Table, Items)) else value


def _items(node: ast.List | ast.Tuple | ast.Set, names: Names, depth: int) -> object:
    parts: list[object] = []
    for element in node.elts:
        if isinstance(element, ast.Starred):
            parts.append(evaluate(element.value, names, depth))
        else:
            entry = _element(element, names, depth)
            parts.append(Items([], False) if entry is UNKNOWN else Items([entry]))
    return _join_lists(parts)


def _table(node: ast.Dict, names: Names, depth: int) -> Table:
    table = Table({})
    for key, value in zip(node.keys, node.values, strict=True):
        if key is None:
            merge_into(table, evaluate(value, names, depth), value.lineno)
        else:
            set_key(table, evaluate(key, names, depth), _element(value, names, depth), key.lineno)
    return table


def _dict_call(node: ast.Call, names: Names, depth: int) -> Table:
    table = Table({})
    for argument in node.args:
        merge_into(table, evaluate(argument, names, depth), argument.lineno)
    for keyword in node.keywords:
        if keyword.arg is None:
            merge_into(table, evaluate(keyword.value, names, depth), keyword.value.lineno)
        else:
            set_key(table, keyword.arg, _element(keyword.value, names, depth), keyword.value.lineno)
    return table


def _call(node: ast.Call, names: Names, depth: int) -> object:
    origin = names.origin(node.func)
    if origin in DATE_CALLS:
        return _date(node, names, depth, DATE_CALLS[origin])
    if origin == "dict" and len(node.args) <= 1:
        return _dict_call(node, names, depth)
    if isinstance(node.func, ast.Attribute) and node.func.attr in ("copy", "get") and not node.keywords:
        return _method(node, node.func, names, depth)
    if origin not in DURATION_CALLS or any(keyword.arg is None for keyword in node.keywords):
        return UNKNOWN
    return duration(
        [evaluate(argument, names, depth) for argument in node.args],
        {keyword.arg: evaluate(keyword.value, names, depth) for keyword in node.keywords if keyword.arg},
    )


def _method(node: ast.Call, function: ast.Attribute, names: Names, depth: int) -> object:
    owner = evaluate(function.value, names, depth)
    arguments = [evaluate(argument, names, depth) for argument in node.args]
    if function.attr == "get" and len(arguments) in (1, 2):
        return _key(owner, arguments[0], arguments[1] if len(arguments) > 1 else None)
    if function.attr == "copy" and not arguments:
        if isinstance(owner, Table):
            return Table(dict(owner.values), owner.unread, owner.doubtful)
        if isinstance(owner, Items):
            return Items(list(owner.known), owner.complete)
    return UNKNOWN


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
    first, second = (timedelta(seconds=side) if isinstance(side, Duration) else side for side in (left, right))
    try:
        result = apply(first, second)
    except (ArithmeticError, TypeError, ValueError):
        return UNKNOWN
    if isinstance(result, timedelta):
        return Duration(result.total_seconds())
    return result if abs(result) <= _LARGEST_NUMBER else UNKNOWN
