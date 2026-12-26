"""Deterministic per-check-kind codemods producing structured edit spans."""

from __future__ import annotations

import ast
import io
import json
import tokenize
from bisect import bisect_right
from collections.abc import Callable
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
from conformdag.fixing.specs import EditSpan, source_lines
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


def _is_dag_call(node: ast.Call) -> bool:
    qualified = _qualified_name(node.func)
    return bool(qualified and qualified.rsplit(".", 1)[-1] == "DAG")


def _is_task_call(node: ast.Call) -> bool:
    qualified = _qualified_name(node.func)
    return bool(qualified and qualified.rsplit(".", 1)[-1].endswith("Operator"))


def _is_taskflow_decorator_call(node: ast.Call) -> bool:
    qualified = _qualified_name(node.func)
    return bool(qualified and qualified.rsplit(".", 1)[-1] == "task")


def _keyword(call: ast.Call, name: str) -> ast.keyword | None:
    return next((keyword for keyword in call.keywords if keyword.arg == name), None)


def _insert_span(line: int, col: int, text: str) -> EditSpan:
    return EditSpan(line, col, line, col, text)


def _kwarg_addition_span(call: ast.Call, text: str) -> EditSpan:
    if call.keywords:
        line, col = _end_position(call.keywords[-1].value)
        return _insert_span(line, col, f", {text}")
    close_line, close_col = _end_position(call)
    prefix = ", " if call.args else ""
    return _insert_span(close_line, close_col - 1, f"{prefix}{text}")


def _set_kwarg_span(call: ast.Call, name: str, text: str) -> EditSpan | None:
    keyword = _keyword(call, name)
    if keyword is None:
        return None
    end_line, end_col = _end_position(keyword.value)
    return EditSpan(keyword.value.lineno, keyword.value.col_offset, end_line, end_col, text)


def _nearest(candidates: list[ast.Call], line: int) -> ast.Call:
    return min(candidates, key=lambda node: abs(node.lineno - line))


def _find_dag_call(tree: ast.Module, payload: RemediationPayload) -> ast.Call | None:
    enclosing = payload.target.enclosing if payload.target else None
    candidates = [node for node in ast.walk(tree) if isinstance(node, ast.Call) and _is_dag_call(node)]
    if not candidates:
        return None
    if enclosing and not enclosing.startswith("dag@"):
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == enclosing
                and isinstance(node.value, ast.Call)
                and _is_dag_call(node.value)
            ):
                return node.value
    if payload.target is None:
        return candidates[0]
    return _nearest(candidates, payload.target.line)


def _find_task_call(tree: ast.Module, payload: RemediationPayload) -> ast.Call | None:
    enclosing = payload.target.enclosing if payload.target else None
    candidates = [node for node in ast.walk(tree) if isinstance(node, ast.Call) and _is_task_call(node)]
    if not candidates:
        return None
    if enclosing:
        for node in candidates:
            task_id = _keyword(node, "task_id")
            if task_id is not None and isinstance(task_id.value, ast.Constant) and task_id.value.value == enclosing:
                return node
        for node in candidates:
            if _qualified_name(node.func) == enclosing:
                return node
    if payload.target is None:
        return candidates[0]
    return _nearest(candidates, payload.target.line)


def _find_taskflow_decorator(tree: ast.Module, payload: RemediationPayload) -> ast.Call | None:
    """Locate the ``@task(...)`` decorator of the decorated function named by the payload."""
    if payload.target is None:
        return None
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.lineno != payload.target.line:
            continue
        for decorator in node.decorator_list:
            if isinstance(decorator, ast.Call) and _is_taskflow_decorator_call(decorator):
                return decorator
    return None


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
    """Return the character offsets of a node. The parser counts its columns in UTF-8 bytes."""
    lines, starts = _line_starts(source)

    def offset(line: int, byte_column: int) -> int:
        return starts[line - 1] + len(lines[line - 1].encode("utf-8")[:byte_column].decode("utf-8"))

    return offset(node.lineno, node.col_offset), offset(*_end_position(node))


def _tokens_within(source: str, node: ast.expr | ast.keyword) -> list[_Token]:
    """Return the code tokens of a node, without comments and layout."""
    start, end = _node_range(source, node)
    _, starts = _line_starts(source)
    found: list[_Token] = []
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type in _LAYOUT_TOKENS:
            continue
        first = starts[token.start[0] - 1] + token.start[1]
        last = starts[token.end[0] - 1] + token.end[1]
        if start <= first and last <= end:
            found.append(_Token(token.string, first, last))
    return found


def _position(source: str, offset: int) -> tuple[int, int]:
    """Express a character offset as the line and UTF-8 byte column that ``EditSpan`` holds."""
    _, starts = _line_starts(source)
    line = max(1, min(bisect_right(starts, offset), len(starts) - 1))
    return line, len(source[starts[line - 1] : offset].encode("utf-8"))


def _replace(source: str, start: int, end: int, text: str) -> EditSpan:
    """Replace ``source[start:end]`` and keep the number of lines.

    Findings are fixed one at a time and find their call by line, so an edit must not move the code below it.
    """
    text += "\n" * source.count("\n", start, end)
    return EditSpan(*_position(source, start), *_position(source, end), text)


def _append_item_spans(source: str, node: ast.Call | ast.Dict, item: str) -> list[EditSpan]:
    """Add ``item`` as the last argument of a call or the last entry of a dict literal.

    The place comes from the tokens. Node positions leave out the parentheses around an argument
    and say nothing about a trailing comma. If a comment follows the last value, the item goes on
    the closing bracket's line, so that the comment stays beside that value.
    """
    tokens = _tokens_within(source, node)
    last, closing = tokens[-2], tokens[-1]
    if last.text in {"(", "{"}:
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


def _find_owner_call(tree: ast.Module, payload: RemediationPayload, entry: str) -> ast.Call | None:
    """Locate the DAG call of an owner finding: by the variable it is bound to, then by the nearest line."""
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call) and _is_dag_call(node)]
    if payload.target is not None and calls:
        bound: dict[ast.expr, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
                bound[node.value] = node.targets[0].id
            elif isinstance(node, ast.withitem) and isinstance(node.optional_vars, ast.Name):
                bound[node.context_expr] = node.optional_vars.id
        enclosing = payload.target.enclosing
        variable = None if enclosing is None or enclosing.startswith("dag@") else enclosing
        calls = [call for call in calls if bound.get(call) == variable] or calls
        line = payload.target.line
        distance = min(abs(call.lineno - line) for call in calls)
        calls = [call for call in calls if abs(call.lineno - line) == distance]
    if len(calls) > 1:
        raise CodemodRefusal(f"more than one DAG call matches this finding; add {entry} to each one's default_args")
    return calls[0] if calls else None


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


def _default_args_dict(tree: ast.Module, name: str) -> tuple[ast.Dict, list[ast.Call]] | None:
    """Return the dict ``name`` stands for and the DAG calls that receive it, if nothing else uses the name."""
    received: dict[ast.expr, ast.Call] = {}
    assignments: list[ast.Assign] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _is_dag_call(node):
            keyword = _keyword(node, "default_args")
            if keyword is not None:
                received[keyword.value] = node
        elif isinstance(node, ast.Assign) and len(node.targets) == 1:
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


def _requested_owner(call: ast.Call) -> object:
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
    call = _find_dag_call(tree or ast.parse(source), payload)
    if call is None:
        return None
    if payload.action is RemediationAction.SET_KWARG:
        span = _set_kwarg_span(call, name, text)
        return [span] if span else None
    return [_kwarg_addition_span(call, f"{name}={text}")]


def _fix_task_kwarg(
    source: str, payload: RemediationPayload, name: str, text: str, tree: ast.Module | None = None
) -> list[EditSpan] | None:
    call = _find_task_call(tree or ast.parse(source), payload)
    if call is None:
        return None
    if payload.action is RemediationAction.SET_KWARG:
        span = _set_kwarg_span(call, name, text)
        return [span] if span else None
    return [_kwarg_addition_span(call, f"{name}={text}")]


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
    call = _find_owner_call(tree, payload, requested)
    if call is None:
        return None
    argument = _keyword(call, "owner")
    if argument is not None and not _is_string(argument.value):
        raise CodemodRefusal(
            'DAG(owner=...) is computed and Airflow does not accept that argument; put the value in default_args["owner"]'
        )
    defaults = _keyword(call, "default_args")
    if defaults is None:
        if any(keyword.arg is None for keyword in call.keywords):
            raise CodemodRefusal(
                f"the DAG call unpacks a mapping that may already set default_args; add {requested} to default_args there"
            )
        addition = f"default_args={{{entry}}}"
        if argument is None:
            return _append_item_spans(source, call, addition)
        return [_replace(source, *_node_range(source, argument), addition)]
    table = _editable_defaults(source, tree, defaults.value, payload.value, requested)
    spans = _owner_entry_spans(source, table, payload.value, requested)
    if argument is not None:
        spans.append(_remove_keyword_span(source, call, argument))
    return spans


def fix_tags(source: str, payload: RemediationPayload, tree: ast.Module | None = None) -> list[EditSpan] | None:
    if payload.value is None:
        return None
    additions = _string_list(payload.value)
    if additions is None:
        return None
    call = _find_dag_call(tree or ast.parse(source), payload)
    if call is None:
        return None
    rendered = ", ".join(repr(item) for item in additions)
    keyword = _keyword(call, "tags")
    if keyword is None:
        return [_kwarg_addition_span(call, f"tags=[{rendered}]")]
    if not isinstance(keyword.value, ast.List):
        return None
    if keyword.value.elts:
        line, col = _end_position(keyword.value.elts[-1])
        return [_insert_span(line, col, f", {rendered}")]
    return [_insert_span(keyword.value.lineno, keyword.value.col_offset + 1, rendered)]


def fix_execution_timeout(
    source: str, payload: RemediationPayload, tree: ast.Module | None = None
) -> list[EditSpan] | None:
    if payload.value is None:
        return None
    text = f"timedelta(seconds={payload.value})"
    return _fix_task_kwarg(source, payload, "execution_timeout", text, tree)


def _fix_retry_kwarg(
    source: str, payload: RemediationPayload, name: str, text: str, tree: ast.Module | None = None
) -> list[EditSpan] | None:
    parsed = tree or ast.parse(source)
    call = _find_taskflow_decorator(parsed, payload) or _find_task_call(parsed, payload)
    if call is None:
        return None
    if payload.action is RemediationAction.SET_KWARG:
        span = _set_kwarg_span(call, name, text)
        return [span] if span else None
    return [_kwarg_addition_span(call, f"{name}={text}")]


def fix_retry_bounds(source: str, payload: RemediationPayload, tree: ast.Module | None = None) -> list[EditSpan] | None:
    if payload.value is None or payload.kwarg is None:
        return None
    if payload.kwarg == "retries":
        return _fix_retry_kwarg(source, payload, "retries", payload.value, tree)
    if payload.kwarg == "retry_delay":
        text = f"timedelta(seconds={payload.value})"
        return _fix_retry_kwarg(source, payload, "retry_delay", text, tree)
    return None


def fix_catchup(source: str, payload: RemediationPayload, tree: ast.Module | None = None) -> list[EditSpan] | None:
    return _fix_dag_kwarg(source, payload, "catchup", "False", tree)


def _needs_timedelta_import(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == "datetime"
            and any(alias.name == "timedelta" and alias.asname is None for alias in node.names)
        ):
            return False
    return True


def timedelta_import_span(source: str) -> EditSpan:
    """Build a zero-width span inserting the timedelta import at a stable position.

    The import is placed after the last top-level import, after the module
    docstring, or after a shebang line when neither exists.

    Args:
        source: The complete current content of the target file.

    Returns:
        A zero-width EditSpan inserting ``from datetime import timedelta``.
    """
    tree = ast.parse(source)
    imports = [node for node in tree.body if isinstance(node, (ast.Import, ast.ImportFrom))]
    if imports:
        line, _ = _end_position(imports[-1])
        return _insert_span(line + 1, 0, "from datetime import timedelta\n")
    docstring = next(
        (
            node
            for node in tree.body
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
        ),
        None,
    )
    if docstring is not None:
        line, _ = _end_position(docstring)
        return _insert_span(line + 1, 0, "from datetime import timedelta\n")
    skip = 2 if source.startswith("#!") else 1
    return _insert_span(skip, 0, "from datetime import timedelta\n")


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

TIMEDELTA_KINDS: Final[frozenset[str]] = frozenset({"execution-timeout", "retry-bounds"})


def generate_spans(source: str, payload: RemediationPayload) -> tuple[list[EditSpan], bool] | None:
    """Run the registered codemod for a payload, reporting timedelta import needs.

    Args:
        source: The complete current content of the target file.
        payload: The finding's remediation payload describing the edit.

    Returns:
        A tuple of the edit spans and whether a timedelta import must be
        inserted, or None when the codemod cannot handle the construct.
    """
    codemod = FIXERS.get(payload.fix_kind)
    if codemod is None:
        return None
    spans = codemod(source, payload)
    if spans is None:
        return None
    needs_import = payload.fix_kind in TIMEDELTA_KINDS and _needs_timedelta_import(ast.parse(source))
    return spans, needs_import
