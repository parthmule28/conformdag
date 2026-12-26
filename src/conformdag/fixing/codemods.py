"""Deterministic per-check-kind codemods producing structured edit spans."""

from __future__ import annotations

import ast
import io
import json
import tokenize
from bisect import bisect_right
from collections.abc import Callable, Iterator
from itertools import accumulate
from pathlib import Path
from typing import Any, Final, NamedTuple, TypeGuard, cast

from conformdag.analysis import SourceFile, analyze_source
from conformdag.checks.registry import (
    AUTOFIX_KINDS as _AUTOFIX_KINDS,
)
from conformdag.checks.registry import (
    MANUAL_KINDS as _MANUAL_KINDS,
)
from conformdag.checks.registry import (
    PROPOSED_ONLY_KINDS as _PROPOSED_ONLY_KINDS,
)
from conformdag.fixing.specs import EditSpan, character_column, source_lines
from conformdag.models import RemediationAction, RemediationPayload

AUTOFIX_KINDS: Final[frozenset[str]] = _AUTOFIX_KINDS
MANUAL_KINDS: Final[frozenset[str]] = _MANUAL_KINDS
PROPOSED_ONLY_KINDS: Final[frozenset[str]] = _PROPOSED_ONLY_KINDS

Codemod = Callable[[str, RemediationPayload], list[EditSpan] | None]


class CodemodRefusal(ValueError):
    """The finding is understood, but this source cannot be edited safely. The message says where to make the change."""


def _end_position(node: ast.stmt | ast.expr | ast.keyword) -> tuple[int, int]:
    """Return the end (line, column) of a node parsed from a complete tree."""
    if node.end_lineno is None or node.end_col_offset is None:
        raise ValueError("node end position is unknown")
    return node.end_lineno, node.end_col_offset


def _string_list(raw: str) -> list[str] | None:
    try:
        loaded = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(loaded, list):
        return None
    entries = cast("list[Any]", loaded)
    additions = [entry for entry in entries if isinstance(entry, str)]
    if not additions or len(additions) != len(entries):
        return None
    return additions


def _qualified_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _qualified_name(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    return None


# Calls of a class with such a name, or of its partial(), make a task.
_TASK_CLASSES = ("Operator", "Sensor", "SensorAsync")


def _imported_names(tree: ast.Module) -> dict[str, str]:
    """Map each name that an import of Airflow gives to something else back to what it imports."""
    return {
        alias.asname: alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.level == 0 and (node.module or "").split(".")[0] == "airflow"
        for alias in node.names
        if alias.asname
    }


def _name_parts(node: ast.expr, imported: dict[str, str]) -> list[str]:
    """Return the dotted name of a callee or a decorator, the first part under the name Airflow gives it."""
    first, *rest = (_qualified_name(node.func if isinstance(node, ast.Call) else node) or "").split(".")
    return [imported.get(first, first), *rest]


def _is_override(node: ast.AST) -> TypeGuard[ast.Call]:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "override"


def _is_task_call(node: ast.Call, imported: dict[str, str]) -> bool:
    parts = _name_parts(node, imported)
    if len(parts) > 1 and parts[-1] == "partial":
        parts = parts[:-1]
    return parts[-1].endswith(_TASK_CLASSES)


def _task_decorator(node: ast.FunctionDef | ast.AsyncFunctionDef, imported: dict[str, str]) -> ast.expr | None:
    """Return the decorator that takes the task's settings, or None if none can."""
    for decorator in reversed(node.decorator_list):
        parts = _name_parts(decorator, imported)
        if parts[-1] == "task" or (parts[-2:-1] == ["task"] and parts[-1] not in {"skip_if", "run_if"}):
            return decorator
        if parts[-1] in {"setup", "teardown"}:
            # @setup and @teardown take no settings.
            return None
    return None


def _dag_makers(tree: ast.Module) -> list[ast.expr]:
    """Return the DAG calls and the dag decorators of a file."""
    imported = _imported_names(tree)
    found: list[ast.expr] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _name_parts(node, imported)[-1] == "DAG":
            found.append(node)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            found += [each for each in node.decorator_list if _name_parts(each, imported)[-1] == "dag"]
    return found


def _arguments(node: ast.expr) -> list[ast.keyword]:
    """Return the keywords of a call. A decorator written without parentheses has none."""
    return node.keywords if isinstance(node, ast.Call) else []


def _keyword(call: ast.expr, name: str) -> ast.keyword | None:
    return next((keyword for keyword in _arguments(call) if keyword.arg == name), None)


def _insert_span(line: int, col: int, text: str) -> EditSpan:
    return EditSpan(line, col, line, col, text)


def _bound_variables(tree: ast.Module) -> dict[ast.expr, str]:
    """Map an expression to the variable that an assignment or a ``with`` binds it to."""
    bound: dict[ast.expr, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            bound[node.value] = node.targets[0].id
        elif isinstance(node, ast.withitem) and isinstance(node.optional_vars, ast.Name):
            bound[node.context_expr] = node.optional_vars.id
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            bound.update(dict.fromkeys(node.decorator_list, node.name))
    return bound


def _reported_dags(tree: ast.Module, payload: RemediationPayload) -> list[ast.expr]:
    """Return the DAG calls and dag decorators a finding may be about: those on its line, narrowed by name."""
    calls = _dag_makers(tree)
    target = payload.target
    if target is None:
        return calls
    calls = [call for call in calls if call.lineno == target.line]
    if len(calls) > 1:
        bound = _bound_variables(tree)
        enclosing = target.enclosing
        variable = None if enclosing is None or enclosing.startswith("dag@") else enclosing
        calls = [call for call in calls if bound.get(call) == variable] or calls
    return calls


def _task_name(call: ast.Call, otherwise: str | None) -> str | None:
    """Return the name the scan gives a task, or None if its ``task_id`` is not written as a string."""
    task_id = _keyword(call, "task_id")
    if task_id is None:
        return otherwise
    return str(task_id.value.value) if _is_string(task_id.value) else None


def _reported_tasks(tree: ast.Module, payload: RemediationPayload) -> list[ast.expr]:
    """Return the task calls, override() calls and task decorators a finding may be about.

    They are those on its line, narrowed by the task name. A ``task_id`` that is not
    written as a string could be any name, so such a task stays a possibility.
    """
    target = payload.target
    imported = _imported_names(tree)
    found: list[tuple[str | None, ast.expr]] = []
    # An override() that another one is called on only adds to what the last one gives.
    inner: set[ast.expr] = set()
    for node in ast.walk(tree):
        if _is_override(node):
            inner.add(cast(ast.Attribute, node.func).value)
        if isinstance(node, ast.Call) and (target is None or node.lineno == target.line):
            if _is_override(node):
                if node not in inner:
                    found.append((_task_name(node, None), node))
            elif _is_task_call(node, imported):
                found.append((_task_name(node, _qualified_name(node.func)), node))
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and (
            target is None or node.lineno == target.line
        ):
            item = _task_decorator(node, imported)
            if item is not None:
                found.append((_task_name(item, node.name) if isinstance(item, ast.Call) else node.name, item))
    if len(found) > 1 and target is not None:
        found = [item for item in found if item[0] in {None, target.enclosing}] or found
    return [node for _, node in found]


def _only[Node: ast.expr](nodes: list[Node], reason: str) -> Node | None:
    """Return the one reported node or None, and refuse when the finding does not settle which it is."""
    if len(nodes) > 1:
        raise CodemodRefusal(reason)
    return nodes[0] if nodes else None


class _Token(NamedTuple):
    text: str
    start: int
    end: int


_LAYOUT_TOKENS = frozenset(
    {tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT, tokenize.ENDMARKER}
)


def _line_starts(source: str) -> tuple[list[str], list[int]]:
    """Return the lines Python's parser numbers and the character offset each one starts at."""
    lines = source_lines(source)
    return lines, [0, *accumulate(map(len, lines))]


def _node_range(source: str, node: ast.expr | ast.keyword) -> tuple[int, int]:
    """Return the character offsets of a node."""
    lines, starts = _line_starts(source)

    def offset(line: int, byte_column: int) -> int:
        return starts[line - 1] + character_column(lines[line - 1], byte_column)

    return offset(node.lineno, node.col_offset), offset(*_end_position(node))


def _tokens(text: str) -> Iterator[tokenize.TokenInfo]:
    return tokenize.generate_tokens(io.StringIO(text).readline)


def _tokens_within(source: str, node: ast.expr | ast.keyword) -> list[_Token]:
    """Return the code tokens of a node, without comments and layout."""
    start, end = _node_range(source, node)
    # The parentheses let a node that spans lines be tokenized on its own.
    text = f"({source[start:end]})"
    _, starts = _line_starts(text)
    found = [
        _Token(
            token.string,
            start - 1 + starts[token.start[0] - 1] + token.start[1],
            start - 1 + starts[token.end[0] - 1] + token.end[1],
        )
        for token in _tokens(text)
        if token.type not in _LAYOUT_TOKENS
    ]
    return found[1:-1]


def _position(source: str, offset: int) -> tuple[int, int]:
    """Express a character offset as the line and UTF-8 byte column that ``EditSpan`` holds."""
    _, starts = _line_starts(source)
    line = max(1, min(bisect_right(starts, offset), len(starts) - 1))
    return line, len(source[starts[line - 1] : offset].encode("utf-8"))


def _replace(source: str, start: int, end: int, text: str) -> EditSpan:
    """Replace ``source[start:end]`` and keep the number of lines.

    Findings are fixed one at a time and find their call by line, so an edit must not move the code below it.
    """
    text += "\n" * (source.count("\n", start, end) - text.count("\n"))
    return EditSpan(*_position(source, start), *_position(source, end), text)


def _over_lines(old: str, new: str) -> str:
    """Lay the call ``new`` over the lines of the value it replaces, so that no blank lines follow it."""
    lines = old.split("\n")
    name, bracket, arguments = new.partition("(")
    if len(lines) == 1 or not bracket:
        return new
    inner, closing = (line[: len(line) - len(line.lstrip())] for line in (lines[1], lines[-1]))
    breaks = "\n" * (len(lines) - 2)
    return f"{name}(\n{inner}{arguments[:-1]}{breaks}{closing if breaks else ''})"


def _append_item_spans(source: str, node: ast.Call | ast.Dict | ast.List, item: str) -> list[EditSpan]:
    """Add ``item`` as the last argument of a call or the last entry of a dict or list literal.

    The place comes from the tokens. Node positions leave out the parentheses around an argument
    and say nothing about a trailing comma. If a comment follows the last value, the item goes on
    the closing bracket's line, so that the comment stays beside that value.
    """
    tokens = _tokens_within(source, node)
    last, closing = tokens[-2], tokens[-1]
    if last.text in {"(", "{", "["}:
        return [_replace(source, last.end, last.end, item)]
    trailing_comma = last.text == ","
    point = tokens[-3].end if trailing_comma else last.end
    if "#" not in source[point : closing.start]:
        return [_replace(source, point, point, f", {item}")]
    closing_line = source[source.rfind("\n", 0, closing.start) + 1 : closing.start]
    value_line = source[source.rfind("\n", 0, point) + 1 : point]
    deeper = len(value_line) - len(value_line.lstrip()) - len(closing_line)
    spans = [_replace(source, closing.start, closing.start, " " * (deeper if deeper > 0 else 4) + item)]
    if not trailing_comma:
        spans.append(_replace(source, point, point, ","))
    return spans


def _remove_keyword_span(source: str, call: ast.Call, keyword: ast.keyword) -> EditSpan:
    """Remove one keyword argument with the comma that separated it, keeping every comment."""
    start, end = _node_range(source, keyword)
    tokens = _tokens_within(source, call)
    before = next(token for token in reversed(tokens) if token.end <= start)
    after, following = [*(token for token in tokens if token.start >= end), _Token("", end, end)][:2]
    if after.text == "," and following.text != ")":
        end = after.end
        while source[end : end + 1] in {" ", "\t"}:
            end += 1
    elif before.text == "," and "\n" not in source[before.end : start]:
        start = before.start
    elif after.text == ",":
        end = after.end
    line_start = source.rfind("\n", 0, start) + 1
    if not source[line_start:start].strip():
        rest = source[end:].split("\n", 1)[0]
        if rest.strip():
            end += len(rest) - len(rest.lstrip())
        else:
            start = line_start
    return _replace(source, start, end, "")


def _holds_comment(source: str, start: int, end: int) -> bool:
    """Return whether the expression at ``source[start:end]`` has a comment inside it."""
    return any(token.type == tokenize.COMMENT for token in _tokens(f"({source[start:end]})"))


def _refuse_unpacked(call: ast.expr, name: str, text: str) -> None:
    """Refuse to add a keyword to a call that unpacks a mapping, which may already hold it."""
    if any(keyword.arg is None for keyword in _arguments(call)):
        raise CodemodRefusal(f"the call unpacks a mapping that may already set {name}; set {name}={text} there by hand")


def _add_argument(source: str, node: ast.expr, argument: str) -> list[EditSpan]:
    """Add an argument to a call. A decorator written without parentheses gains them for it."""
    if isinstance(node, ast.Call):
        return _append_item_spans(source, node, argument)
    end = _node_range(source, node)[1]
    return [_replace(source, end, end, f"({argument})")]


def _keyword_spans(
    source: str, call: ast.expr, action: RemediationAction, name: str, text: str
) -> list[EditSpan] | None:
    """Return the edits that give ``call`` the keyword ``name=text``."""
    if action is RemediationAction.SET_KWARG:
        keyword = _keyword(call, name)
        if keyword is None:
            return None
        start, end = _node_range(source, keyword.value)
        if _holds_comment(source, start, end):
            raise CodemodRefusal(f"the value of {name} holds a comment, so set {name}={text} by hand")
        return [_replace(source, start, end, _over_lines(source[start:end], text))]
    _refuse_unpacked(call, name, text)
    return _add_argument(source, call, f"{name}={text}")


def _string_literal(value: str) -> str:
    """Render ``value`` as a double-quoted Python literal, as Black and Ruff write it."""
    escaped = "".join(
        f"\\{char}" if char in {'"', "\\"} else char if char.isprintable() else repr(char)[1:-1] for char in value
    )
    return f'"{escaped}"'


def _is_string(node: ast.expr | None) -> TypeGuard[ast.Constant]:
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def _requested_entry(tree: ast.Module, owner: str) -> str:
    """Render the entry a refusal asks for. Reasons carry no source text, so a value the file writes is not repeated."""
    written = any(isinstance(node, ast.Constant) and node.value == owner for node in ast.walk(tree))
    return f'"owner": {"<an approved owner>" if written else _string_literal(owner)}'


def _bound_without_name_node(node: ast.AST) -> list[str]:
    """Return the names a node binds other than through ``ast.Name``."""
    if isinstance(node, ast.alias):
        return [node.asname or node.name.split(".")[0]]
    if isinstance(node, ast.Global | ast.Nonlocal):
        return node.names
    if isinstance(node, ast.arg):
        return [node.arg]
    if isinstance(node, ast.MatchMapping):
        return [node.rest] if node.rest else []
    if isinstance(
        node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.ExceptHandler | ast.MatchAs | ast.MatchStar
    ):
        return [node.name] if node.name else []
    return []


def _default_args_dict(tree: ast.Module, name: str) -> tuple[ast.Dict, list[ast.expr]] | None:
    """Return the dict ``name`` stands for and the DAGs that receive it, if nothing else uses the name."""
    received: dict[ast.expr, ast.expr] = {}
    for maker in _dag_makers(tree):
        keyword = _keyword(maker, "default_args")
        if keyword is not None:
            received[keyword.value] = maker
    assignments: list[ast.Assign] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name) and target.id == name:
                assignments.append(node)
    if len(assignments) != 1 or not isinstance(assignments[0].value, ast.Dict):
        return None
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == name:
            if node is not assignments[0].targets[0] and node not in received:
                return None
        elif {name, "*"}.intersection(_bound_without_name_node(node)):
            return None
    dags = [call for value, call in received.items() if isinstance(value, ast.Name) and value.id == name]
    return assignments[0].value, dags


def _literal_owner(table: ast.Dict) -> object:
    """Return the string a dict literal writes under its last ``"owner"`` key, or None."""
    for key, value in zip(reversed(table.keys), reversed(table.values), strict=True):
        if _is_string(key) and key.value == "owner":
            return value.value if _is_string(value) else None
    return None


def _requested_owner(call: ast.expr) -> object:
    """Return what a DAG call's own ``owner`` argument asks for, or None if it has none."""
    argument = _keyword(call, "owner")
    if argument is None:
        return None
    return argument.value.value if _is_string(argument.value) else ast.dump(argument.value)


def _check_reads(source: str, name: str) -> bool:
    """Return whether the scan resolves ``name`` to its entries, so that an edit to the literal can be verified."""
    model, _ = analyze_source(SourceFile(Path("dag.py"), "dag.py", source, ""))
    return model is not None and name in model.assignments


def _editable_defaults(source: str, tree: ast.Module, value: ast.expr, owner: str, entry: str) -> ast.Dict:
    """Return the dict literal behind ``default_args``, or refuse with the place where the owner has to go."""
    if isinstance(value, ast.Dict):
        return value
    if not isinstance(value, ast.Name):
        raise CodemodRefusal(f"default_args is not a dict literal; add {entry} where it is built")
    found = _default_args_dict(tree, value.id)
    if found is None:
        raise CodemodRefusal(
            f"{value.id} is not one plain dict literal that only DAG calls use as default_args; "
            f"add {entry} where it is built, or pass default_args={{**{value.id}, {entry}}} to the DAG"
        )
    table, dags = found
    if _literal_owner(table) != owner and len({_requested_owner(call) for call in dags}) > 1:
        raise CodemodRefusal(
            f"the DAGs that share {value.id} do not ask for the same owner; "
            f"give each its own, for example default_args={{**{value.id}, {entry}}}"
        )
    if not all(_is_string(key) for key in table.keys) and not _check_reads(source, value.id):
        raise CodemodRefusal(
            f"{value.id} unpacks a mapping or computes a key, so the check cannot read its entries; "
            f"pass default_args={{**{value.id}, {entry}}} to the DAG"
        )
    return table


def _owner_entry_spans(source: str, table: ast.Dict, owner: str, entry: str) -> list[EditSpan]:
    """Return the edits that make ``owner`` the owner a dict literal ends up with."""
    literal = _string_literal(owner)
    positions = [index for index, key in enumerate(table.keys) if _is_string(key) and key.value == "owner"]
    if not positions:
        return _append_item_spans(source, table, f'"owner": {literal}')
    if not all(_is_string(key) for key in table.keys[positions[-1] + 1 :]):
        raise CodemodRefusal(f'default_args unpacks a mapping or computes a key after "owner"; set {entry} after it')
    current = table.values[positions[-1]]
    if not _is_string(current):
        raise CodemodRefusal(f'default_args["owner"] is computed; set {entry} there')
    if current.value == owner:
        return []
    return [_replace(source, *_node_range(source, current), literal)]


def _fix_dag_kwarg(
    source: str, payload: RemediationPayload, name: str, text: str, tree: ast.Module | None = None
) -> list[EditSpan] | None:
    reason = f"more than one DAG call matches this finding; set {name}={text} on the right one by hand"
    call = _only(_reported_dags(tree or ast.parse(source), payload), reason)
    return None if call is None else _keyword_spans(source, call, payload.action, name, text)


def _fix_task_kwarg(
    source: str, payload: RemediationPayload, name: str, text: str, tree: ast.Module | None = None
) -> list[EditSpan] | None:
    where = f" on line {payload.target.line}" if payload.target else ""
    reason = f"more than one task{where} matches this finding; set {name}={text} on the right one by hand"
    task = _only(_reported_tasks(tree or ast.parse(source), payload), reason)
    return None if task is None else _keyword_spans(source, task, payload.action, name, text)


def fix_owner(source: str, payload: RemediationPayload, tree: ast.Module | None = None) -> list[EditSpan] | None:
    """Put the owner into ``default_args``, the only place Airflow reads it from.

    Raises:
        CodemodRefusal: The source cannot be edited safely.
    """
    if payload.value is None:
        return None
    tree = tree or ast.parse(source)
    entry = f'"owner": {_string_literal(payload.value)}'
    requested = _requested_entry(tree, payload.value)
    reason = f"more than one DAG call matches this finding; add {requested} to each one's default_args"
    call = _only(_reported_dags(tree, payload), reason)
    if call is None:
        return None
    argument = _keyword(call, "owner")
    if argument is not None and not _is_string(argument.value):
        raise CodemodRefusal(
            'DAG(owner=...) is computed and Airflow does not accept that argument; put the value in default_args["owner"]'
        )
    defaults = _keyword(call, "default_args")
    if defaults is None:
        if any(keyword.arg is None for keyword in _arguments(call)):
            raise CodemodRefusal(
                f"the DAG call unpacks a mapping that may already set default_args; add {requested} to default_args there"
            )
        addition = f"default_args={{{entry}}}"
        if argument is None:
            return _add_argument(source, call, addition)
        return [_replace(source, *_node_range(source, argument), addition)]
    table = _editable_defaults(source, tree, defaults.value, payload.value, requested)
    spans = _owner_entry_spans(source, table, payload.value, requested)
    if argument is not None:
        spans.append(_remove_keyword_span(source, cast(ast.Call, call), argument))
    return spans


def _written_owner(tree: ast.Module, call: ast.expr) -> str | None:
    """Return the string that the ``default_args`` of a DAG call writes as its owner, or None."""
    defaults = _keyword(call, "default_args")
    table = defaults.value if defaults else None
    if isinstance(table, ast.Name):
        found = _default_args_dict(tree, table.id)
        table = found[0] if found else None
    if not isinstance(table, ast.Dict):
        return None
    owner = None
    for key, value in zip(table.keys, table.values, strict=True):
        if not isinstance(key, ast.Constant):
            owner = None  # it unpacks a mapping or computes a key, which may replace the owner
        elif key.value == "owner":
            owner = value.value if _is_string(value) else None
    return str(owner) if owner is not None else None


def fix_tags(source: str, payload: RemediationPayload, tree: ast.Module | None = None) -> list[EditSpan] | None:
    """Append the reported tags to the DAG's list of tags.

    A bare ``owner`` key is written as ``owner:<owner>``, with the owner that ``default_args`` writes.

    Raises:
        CodemodRefusal: The source cannot be edited safely.
    """
    if payload.value is None:
        return None
    additions = _string_list(payload.value)
    if additions is None:
        return None
    # A reason must not repeat a value from the source, so it names the owner tag by its key.
    wanted = ", ".join(_string_literal("owner:<team>" if tag == "owner" else tag) for tag in additions)
    tree = tree or ast.parse(source)
    reason = f"more than one DAG call matches this finding; add {wanted} to the tags of the right one by hand"
    call = _only(_reported_dags(tree, payload), reason)
    if call is None:
        return None
    keyword = _keyword(call, "tags")
    tags = None if keyword is None else keyword.value
    if tags is None:
        _refuse_unpacked(call, "tags", f"[{wanted}]")
    elif not isinstance(tags, ast.List):
        raise CodemodRefusal(f"tags is not a list literal; add {wanted} where it is built")
    if "owner" in additions:
        owner = _written_owner(tree, call)
        if owner is None:
            raise CodemodRefusal(
                f'default_args writes no "owner" string that is certain to apply; add {wanted} to the tags by hand'
            )
        additions = [f"owner:{owner}" if tag == "owner" else tag for tag in additions]
    rendered = ", ".join(map(_string_literal, additions))
    if tags is None:
        return _add_argument(source, call, f"tags=[{rendered}]")
    return _append_item_spans(source, tags, rendered)


def fix_execution_timeout(
    source: str, payload: RemediationPayload, tree: ast.Module | None = None
) -> list[EditSpan] | None:
    if payload.value is None:
        return None
    text = f"timedelta(seconds={payload.value})"
    return _fix_task_kwarg(source, payload, "execution_timeout", text, tree)


def fix_retry_bounds(source: str, payload: RemediationPayload, tree: ast.Module | None = None) -> list[EditSpan] | None:
    if payload.value is None or payload.kwarg is None:
        return None
    if payload.kwarg == "retries":
        return _fix_task_kwarg(source, payload, "retries", payload.value, tree)
    if payload.kwarg == "retry_delay":
        text = f"timedelta(seconds={payload.value})"
        return _fix_task_kwarg(source, payload, "retry_delay", text, tree)
    return None


def fix_catchup(source: str, payload: RemediationPayload, tree: ast.Module | None = None) -> list[EditSpan] | None:
    return _fix_dag_kwarg(source, payload, "catchup", "False", tree)


def _is_datetime_import(node: ast.AST) -> TypeGuard[ast.ImportFrom]:
    return isinstance(node, ast.ImportFrom) and node.module == "datetime" and node.level == 0


def _import_end(tree: ast.Module) -> tuple[int, int] | None:
    """Return where the first module-level ``from datetime import timedelta`` ends, or None."""
    ends = [
        _end_position(node)
        for node in tree.body
        if _is_datetime_import(node)
        and any(alias.name == "timedelta" and alias.asname in {None, "timedelta"} for alias in node.names)
    ]
    return min(ends, default=None)


def needs_timedelta_import(source: str) -> bool:
    """Return whether a use of ``timedelta`` has no module-level import of ``datetime.timedelta`` above it."""
    tree = ast.parse(source)
    imported = _import_end(tree)
    return imported is None or any(
        (node.lineno, node.col_offset) < imported
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and node.id == "timedelta" and isinstance(node.ctx, ast.Load)
    )


def _timedelta_means_something_else(source: str) -> bool:
    """Return whether the file binds ``timedelta`` to anything but ``datetime.timedelta``, or may do so."""
    tree = ast.parse(source)
    good = {
        alias
        for node in ast.walk(tree)
        if _is_datetime_import(node)
        for alias in node.names
        if alias.name == "timedelta"
    }
    imported = _import_end(tree)
    # A star import below the import can replace the name.
    last_safe_line = imported[0] if imported else timedelta_import_span(source).start_line - 1
    return any(
        (isinstance(node, ast.Name) and node.id == "timedelta" and not isinstance(node.ctx, ast.Load))
        or (node not in good and "timedelta" in _bound_without_name_node(node))
        or (
            isinstance(node, ast.ImportFrom)
            and node.module != "datetime"
            and node.lineno > last_safe_line
            and any(alias.name == "*" for alias in node.names)
        )
        for node in ast.walk(tree)
    )


def _is_import(statement: ast.stmt) -> bool:
    return isinstance(statement, ast.Import | ast.ImportFrom)


def _leading_imports_end(body: list[ast.stmt]) -> int:
    """Return the line that the first run of imports ends on, or the docstring if there is none, else 0.

    Statements that share its last line count too, so that a new line can follow it.
    """
    first = next((index for index, statement in enumerate(body) if _is_import(statement)), None)
    if first is not None:
        anchor = first
        while anchor + 1 < len(body) and _is_import(body[anchor + 1]):
            anchor += 1
    elif body and isinstance(body[0], ast.Expr) and _is_string(body[0].value):
        anchor = 0
    else:
        return 0
    line = _end_position(body[anchor])[0]
    for statement in body[anchor + 1 :]:
        if statement.lineno > line:
            break
        line = _end_position(statement)[0]
    return line


def _first_statement_line(body: list[ast.stmt]) -> int:
    """Return the first line of the first statement that may follow an added import."""
    for index, statement in enumerate(body):
        docstring = index == 0 and isinstance(statement, ast.Expr) and _is_string(statement.value)
        if not docstring and not (isinstance(statement, ast.ImportFrom) and statement.module == "__future__"):
            decorators: list[ast.expr] = getattr(statement, "decorator_list", [])
            return min([statement.lineno, *(decorator.lineno for decorator in decorators)])
    return 1


def timedelta_import_span(source: str) -> EditSpan:
    """Build the zero-width span that adds the ``timedelta`` import to the leading import block.

    The import follows the first run of imports, or the docstring when the file has no import. If a
    use of ``timedelta`` comes before that place, it goes before the first statement instead.

    Args:
        source: The complete current content of the target file.

    Returns:
        A zero-width EditSpan inserting ``from datetime import timedelta``.
    """
    tree = ast.parse(source)
    used = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and node.id == "timedelta" and isinstance(node.ctx, ast.Load)
    ]
    end = _leading_imports_end(tree.body)
    line = end + 1 if end and (not used or end < min(used)) else _first_statement_line(tree.body)
    return _insert_span(line, 0, "from datetime import timedelta\n")


def fix_move_statement(
    source: str, payload: RemediationPayload, tree: ast.Module | None = None
) -> list[EditSpan] | None:
    """Build the proposed-only structural move spans for one module-scope statement."""
    if payload.target is None:
        return None
    tree = tree or ast.parse(source)
    statement = next(
        (node for node in tree.body if node.lineno <= payload.target.line <= (node.end_lineno or node.lineno)),
        None,
    )
    if statement is None or not isinstance(statement, (ast.Assign, ast.Expr)):
        return None
    end_line, _ = _end_position(statement)
    following = next(
        (
            node
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.lineno > end_line
        ),
        None,
    )
    if following is None or not following.body:
        return None
    anchor = following.body[0]
    lines = source_lines(source)
    moved = lines[statement.lineno - 1 : end_line]
    dedented = [line[statement.col_offset :] if line.strip() else line for line in moved]
    indented = "".join(" " * anchor.col_offset + line if line.strip() else line for line in dedented)
    if not indented.endswith("\n"):
        indented += "\n"
    return [
        EditSpan(statement.lineno, 0, end_line + 1, 0, ""),
        _insert_span(anchor.lineno, 0, indented),
    ]


FIXERS: Final[dict[str, Codemod]] = {
    "required-owner": fix_owner,
    "required-tags": fix_tags,
    "execution-timeout": fix_execution_timeout,
    "retry-bounds": fix_retry_bounds,
    "catchup-policy": fix_catchup,
    "top-level-io": fix_move_statement,
}


def generate_spans(source: str, payload: RemediationPayload) -> tuple[list[EditSpan], bool] | None:
    """Run the registered codemod for a payload.

    Args:
        source: The complete current content of the target file.
        payload: The finding's remediation payload describing the edit.

    Returns:
        A tuple of the edit spans and whether the edit uses ``timedelta``,
        or None when the codemod cannot handle the construct.

    Raises:
        CodemodRefusal: The source cannot be edited safely.
    """
    codemod = FIXERS.get(payload.fix_kind)
    if codemod is None:
        return None
    spans = codemod(source, payload)
    if spans is None:
        return None
    uses_timedelta = payload.fix_kind == "execution-timeout" or payload.kwarg == "retry_delay"
    if uses_timedelta and _timedelta_means_something_else(source):
        raise CodemodRefusal(f"timedelta may not stay datetime.timedelta in this file, so set {payload.kwarg} by hand")
    return spans, uses_timedelta
