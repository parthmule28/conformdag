"""Refuse a patch that changes anything except what was reported.

The guard reads the two texts and the reported remediation payloads. It finds each reported call
itself and shares nothing with the codemods, so a wrong codemod does not pass it. A patch may set
the reported keyword of the reported call, or the ``"owner"`` entry of its ``default_args``, to the
reported value, and may add one ``from datetime import timedelta``. Everything else stays as it is,
comments included. A DAG with an owner finding gets an owner tag only if the patch also gives it the
owner that finding asks for.
"""

from __future__ import annotations

import ast
import io
import json
import tokenize
import warnings
from collections.abc import Iterator, Sequence
from typing import cast

from conformdag.analysis.discovery import parser_text
from conformdag.fixing.specs import source_lines
from conformdag.models import RemediationPayload

_BYTE_ORDER_MARK = "\ufeff"
# The keyword each fix kind may set. ``retry-bounds`` names its own, ``retries`` or ``retry_delay``.
_SETTINGS = {
    "required-owner": "default_args",
    "required-tags": "tags",
    "execution-timeout": "execution_timeout",
    "catchup-policy": "catchup",
}
_Path = tuple[tuple[str, int | None], ...]
_Index = dict[tuple[str, int], list[tuple[str | None, ast.expr]]]
# Calls of a class with such a name, or of its partial(), make a task.
_TASK_CLASSES = ("Operator", "Sensor", "SensorAsync")


class PatchRefused(ValueError):
    """The patch does more than what was reported. The message says how."""


def check_patch(
    original: str,
    patched: str,
    reported: Sequence[RemediationPayload],
    owner_findings: Sequence[RemediationPayload] = (),
) -> int | None:
    """Return the line of the import that ``patched`` adds, or None if it adds none.

    Args:
        original: The whole file as it was scanned.
        patched: The whole file as the codemods left it.
        reported: The payloads of the findings being fixed, with line numbers of ``original``.
        owner_findings: The payloads of every finding about a DAG's owner that ``original`` has.

    Raises:
        PatchRefused: ``patched`` does not compile, or changes something that was not reported.
    """
    before_text, after_text = parser_text(original), parser_text(patched)
    before = ast.parse(before_text)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            compile(after_text, "<patched>", "exec", dont_inherit=True)
        after = ast.parse(after_text)
    except (SyntaxError, ValueError) as exc:
        raise PatchRefused("the patched file would not compile") from exc

    import_line = _take_out_added_import(before, after, reported)
    if _comments(before_text, None) != _comments(after_text, import_line):
        raise PatchRefused("the patch would change, move or drop a comment")
    changeable = _take_out_reported_settings(before, after, reported, owner_findings)
    _require_same_lines(original, patched, import_line, changeable)
    if ast.dump(before) != ast.dump(after):
        raise PatchRefused("the patch would change code other than the reported setting")
    return import_line


def _take_out_added_import(before: ast.Module, after: ast.Module, reported: Sequence[RemediationPayload]) -> int | None:
    """Remove the added ``timedelta`` import from ``after`` and return its line.

    It may be added once, only for a value that uses it, below the docstring and above every use.
    """
    added = len(after.body) - len(before.body)
    if added == 0:
        return None
    needed = any(payload.fix_kind == "execution-timeout" or payload.kwarg == "retry_delay" for payload in reported)
    if added == 1 and needed:
        first = 1 if before.body and _is_docstring(before.body[0]) else 0
        uses = [
            (node.lineno, node.col_offset)
            for node in ast.walk(after)
            if isinstance(node, ast.Name) and node.id == "timedelta" and isinstance(node.ctx, ast.Load)
        ]
        for index, statement in enumerate(after.body):
            end = (statement.end_lineno or statement.lineno, statement.end_col_offset or 0)
            if index >= first and _is_timedelta_import(statement) and all(end <= use for use in uses):
                del after.body[index]
                return statement.lineno
    raise PatchRefused("the patch adds or removes a statement that was not reported")


def _is_docstring(statement: ast.stmt) -> bool:
    return (
        isinstance(statement, ast.Expr)
        and isinstance(statement.value, ast.Constant)
        and isinstance(statement.value.value, str)
    )


def _is_timedelta_import(statement: ast.stmt) -> bool:
    return ast.dump(statement) == ast.dump(ast.parse("from datetime import timedelta").body[0])


def _comments(text: str, added_line: int | None) -> list[tuple[int, str]]:
    """Return every comment with its line, numbered as if ``added_line`` were not there."""
    return [
        (token.start[0] - 1 if added_line is not None and token.start[0] > added_line else token.start[0], token.string)
        for token in tokenize.generate_tokens(io.StringIO(text).readline)
        if token.type == tokenize.COMMENT
    ]


def _nodes(tree: ast.AST) -> Iterator[tuple[ast.AST, _Path]]:
    """Yield every node with the fields and indexes that lead to it."""
    stack: list[tuple[ast.AST, _Path]] = [(tree, ())]
    while stack:
        node, path = stack.pop()
        yield node, path
        for name, value in ast.iter_fields(node):
            if isinstance(value, ast.AST):
                stack.append((value, (*path, (name, None))))
            elif isinstance(value, list):
                stack.extend(
                    (item, (*path, (name, index)))
                    for index, item in enumerate(cast("list[object]", value))
                    if isinstance(item, ast.AST)
                )


def _follow(tree: ast.AST, path: _Path) -> ast.AST | None:
    node: object = tree
    for name, index in path:
        value: object = getattr(node, name, None)
        if index is not None:
            items = cast("list[object]", value) if isinstance(value, list) else []
            value = items[index] if index < len(items) else None
        node = value
    return node if isinstance(node, ast.AST) else None


def _dotted(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    return ""


def _keyword(call: ast.Call, name: str) -> ast.keyword | None:
    return next((keyword for keyword in call.keywords if keyword.arg == name), None)


def _task_name(node: ast.expr, otherwise: str | None) -> str | None:
    """Return the name a finding gives a task, or None if its ``task_id`` is not written as a string."""
    keyword = _keyword(node, "task_id") if isinstance(node, ast.Call) else None
    if keyword is None:
        return otherwise
    value = keyword.value
    return value.value if isinstance(value, ast.Constant) and isinstance(value.value, str) else None


def _bound_names(tree: ast.Module) -> dict[ast.expr, str]:
    """Map an expression to the variable that an assignment or a ``with`` binds it to."""
    bound: dict[ast.expr, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            bound[node.value] = node.targets[0].id
        elif isinstance(node, ast.withitem) and isinstance(node.optional_vars, ast.Name):
            bound[node.context_expr] = node.optional_vars.id
    return bound


def _imported(tree: ast.Module) -> dict[str, str]:
    """Map each name that an import of Airflow gives to something else back to what it imports."""
    found: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and f"{node.module}.".startswith("airflow."):
            found.update((alias.asname, alias.name) for alias in node.names if alias.asname)
    return found


def _called(node: ast.expr, imported: dict[str, str]) -> list[str]:
    """Return the parts of the name that a call or a decorator calls, the first as Airflow names it."""
    first, *rest = _dotted(node.func if isinstance(node, ast.Call) else node).split(".")
    return [imported.get(first, first), *rest]


def _task_decorator(function: ast.FunctionDef | ast.AsyncFunctionDef, imported: dict[str, str]) -> ast.expr | None:
    """Return the decorator nearest the function that takes its task's settings, or None."""
    for item in reversed(function.decorator_list):
        *_, parent, leaf = ["", *_called(item, imported)]
        if leaf == "task" or (parent == "task" and leaf not in ("skip_if", "run_if")):
            return item
        if leaf in ("setup", "teardown"):
            break
    return None


def _reportable(tree: ast.Module) -> _Index:
    """Index the DAGs and tasks by node kind and line, each with the name a finding gives it."""
    names = _bound_names(tree)
    imported = _imported(tree)
    found: _Index = {}
    # What an override() is called on. Only the last override() of a row is where a setting goes.
    overridden: set[ast.expr] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            parts = _called(node, imported)
            if parts[-1] == "DAG":
                found.setdefault(("dag-call", node.lineno), []).append((names.get(node), node))
            elif isinstance(node.func, ast.Attribute) and node.func.attr == "override":
                overridden.add(node.func.value)
                if node not in overridden:
                    found.setdefault(("task-call", node.lineno), []).append((_task_name(node, None), node))
            elif (parts[:-1] if parts[1:] and parts[-1] == "partial" else parts)[-1].endswith(_TASK_CLASSES):
                found.setdefault(("task-call", node.lineno), []).append((_task_name(node, _dotted(node.func)), node))
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            for item in node.decorator_list:
                if _called(item, imported)[-1] == "dag":
                    found.setdefault(("dag-call", item.lineno), []).append((node.name, item))
            item = _task_decorator(node, imported)
            if item is not None:
                found.setdefault(("task-call", node.lineno), []).append((_task_name(item, node.name), item))
    return found


def _reported_node(index: _Index, payload: RemediationPayload) -> ast.expr | None:
    """Return the call or decorator a finding was reported on, or None if the line and name do not settle it."""
    target = payload.target
    if target is None:
        return None
    found = index.get((target.node, target.line), [])
    if len(found) > 1:
        if target.node == "dag-call":
            enclosing = target.enclosing
            variable = None if enclosing is None or enclosing.startswith("dag@") else enclosing
            found = [item for item in found if item[0] == variable]
        else:
            found = [item for item in found if item[0] in {None, target.enclosing}]
    return found[0][1] if len(found) == 1 else None


def _concerns(index: _Index, payload: RemediationPayload, call: ast.expr) -> bool:
    """Return whether a finding is about ``call``, or may be: the line and name do not always settle it."""
    node = _reported_node(index, payload)
    return node is call or (node is None and payload.target is not None and payload.target.line == call.lineno)


def _as_call(node: ast.expr) -> ast.Call:
    """Read a decorator written without parentheses as a call with no arguments."""
    return node if isinstance(node, ast.Call) else ast.Call(node, [], [])


def _adds_owner_tag(old: ast.Call, new: ast.Call) -> bool:
    kept, tags = _keyword(old, "tags"), _keyword(new, "tags")
    start = len(kept.value.elts) if kept and isinstance(kept.value, ast.List) else 0
    return (
        tags is not None
        and isinstance(tags.value, ast.List)
        and any(
            isinstance(item, ast.Constant) and str(item.value).split(":", 1)[0] == "owner"
            for item in tags.value.elts[start:]
        )
    )


def _take_out_reported_settings(
    before: ast.Module,
    after: ast.Module,
    reported: Sequence[RemediationPayload],
    owner_findings: Sequence[RemediationPayload],
) -> set[int]:
    """Put each reported setting of ``after`` back to what ``before`` has, if it holds the reported value.

    Returns:
        The lines of ``before`` that hold a reported setting. Only those may differ as text.
    """
    paths = {id(node): path for node, path in _nodes(before)}
    index = _reportable(before)
    settings: dict[_Path, dict[str, list[str]]] = {}
    lines: set[int] = set()
    for payload in reported:
        node = _reported_node(index, payload)
        setting = payload.kwarg if payload.fix_kind == "retry-bounds" else _SETTINGS.get(payload.fix_kind)
        if node is None or setting is None or payload.value is None:
            continue
        settings.setdefault(paths[id(node)], {}).setdefault(setting, []).append(payload.value)
        lines.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))

    # Read before anything is put back: two DAGs can share the dict that holds their owner.
    owners = {path: _default_owner(after, _follow(after, path)) for path in settings}
    for path, wanted in settings.items():
        old, new = _follow(before, path), _follow(after, path)
        if not (isinstance(old, ast.expr) and isinstance(new, ast.Call) and _adds_owner_tag(_as_call(old), new)):
            continue
        mine = [payload for payload in owner_findings if _concerns(index, payload, old)]
        fixed = (
            _keyword(new, "owner") is None
            and all(payload in reported for payload in mine)
            and owners[path] in wanted.get("default_args", [])
        )
        if mine and not fixed:
            raise PatchRefused("the patch would tag a DAG with its owner while an owner finding is not fixed")
    for path, wanted in settings.items():
        old, new = _follow(before, path), _follow(after, path)
        if not (isinstance(old, ast.expr) and isinstance(new, ast.Call)):
            continue
        for name, values in wanted.items():
            if name != "default_args":
                _take_out_keyword(old, new, name, values, owners[path])
            else:
                lines.update(_take_out_owner(before, after, paths, _as_call(old), new, values))
        # A bare decorator may gain parentheses for the reported keyword, and nothing more.
        if not isinstance(old, ast.Call) and not new.args and not new.keywords:
            function = _follow(after, path[:-1])
            index = path[-1][1]
            if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef) and index is not None:
                function.decorator_list[index] = new.func
    return lines


def _expected(name: str, value: str) -> str:
    """Return the source of the value a payload asks for."""
    return f"timedelta(seconds={value})" if name in {"execution_timeout", "retry_delay"} else value


def _is_source(node: ast.expr, source: str) -> bool:
    return ast.dump(node) == ast.dump(ast.parse(source, mode="eval").body)


def _take_out_keyword(old: ast.AST | None, new: ast.Call, name: str, values: list[str], owner: str | None) -> None:
    keyword = _keyword(new, name)
    original = _keyword(old, name) if isinstance(old, ast.Call) else None
    if keyword is None or (original is not None and ast.dump(keyword.value) == ast.dump(original.value)):
        return
    if name == "tags":
        reported = _extends_tags(original.value if original else None, keyword.value, values, owner)
    else:
        reported = any(_is_source(keyword.value, _expected(name, value)) for value in values)
    if not reported:
        raise PatchRefused(f"the patch would write a value for {name} that was not reported")
    if original is None:
        new.keywords.remove(keyword)
    else:
        keyword.value = original.value


def _extends_tags(old: ast.expr | None, new: ast.expr, values: list[str], owner: str | None) -> bool:
    """Return whether ``new`` is the old list with only reported tags after it.

    A reported ``owner`` key may carry the owner of the DAG as its value.
    """
    if not isinstance(new, ast.List) or (old is not None and not isinstance(old, ast.List)):
        return False
    kept = old.elts if old is not None else []
    if [ast.dump(item) for item in new.elts[: len(kept)]] != [ast.dump(item) for item in kept]:
        return False
    allowed = {tag for value in values for tag in cast("list[str]", json.loads(value))}
    if "owner" in allowed and owner is not None:
        allowed.add(f"owner:{owner}")
    return all(isinstance(item, ast.Constant) and item.value in allowed for item in new.elts[len(kept) :])


def _owner_position(table: ast.Dict) -> int | None:
    positions = [
        index for index, key in enumerate(table.keys) if isinstance(key, ast.Constant) and key.value == "owner"
    ]
    return positions[-1] if positions else None


def _dict_behind(tree: ast.Module, node: ast.expr) -> ast.Dict | None:
    """Return the dict literal a ``default_args`` value is, or the one its name is assigned once."""
    if isinstance(node, ast.Name):
        assigned = [
            item.value
            for item in ast.walk(tree)
            if isinstance(item, ast.Assign)
            and len(item.targets) == 1
            and isinstance(item.targets[0], ast.Name)
            and item.targets[0].id == node.id
        ]
        return assigned[0] if len(assigned) == 1 and isinstance(assigned[0], ast.Dict) else None
    return node if isinstance(node, ast.Dict) else None


def _default_owner(tree: ast.Module, call: ast.AST | None) -> str | None:
    """Return the string that the ``default_args`` of a call writes as its owner, or None.

    A later entry that unpacks a mapping or computes a key may replace it, so then there is none.
    """
    defaults = _keyword(call, "default_args") if isinstance(call, ast.Call) else None
    table = _dict_behind(tree, defaults.value) if defaults else None
    position = _owner_position(table) if table else None
    if table is None or position is None or not all(isinstance(key, ast.Constant) for key in table.keys[position:]):
        return None
    value = table.values[position]
    return value.value if isinstance(value, ast.Constant) and isinstance(value.value, str) else None


def _take_out_owner(
    before: ast.Module, after: ast.Module, paths: dict[int, _Path], old: ast.Call, new: ast.Call, values: list[str]
) -> set[int]:
    """Undo the reported owner change: ``owner=`` removed, and ``"owner"`` set in ``default_args``.

    Returns:
        The lines of the ``default_args`` dict, when it is written somewhere else than the call.
    """
    if _keyword(new, "owner") is None:
        old.keywords = [keyword for keyword in old.keywords if keyword.arg != "owner"]
    defaults, added = _keyword(old, "default_args"), _keyword(new, "default_args")
    if added is None:
        return set()
    if defaults is None:
        if not any(_is_source(added.value, f"{{'owner': {value!r}}}") for value in values):
            raise PatchRefused("the patch would write a default_args that was not reported")
        new.keywords.remove(added)
        return set()
    table = _dict_behind(before, defaults.value)
    if table is None:
        return set()
    # Removing ``owner=`` shifts the call's keywords, so a dict written in the call is taken from the keyword.
    twin = added.value if table is defaults.value else _follow(after, paths[id(table)])
    position = _owner_position(twin) if isinstance(twin, ast.Dict) else None
    if isinstance(twin, ast.Dict) and position is not None:
        entry, original = twin.values[position], _owner_position(table)
        if original is None or ast.dump(entry) != ast.dump(table.values[original]):
            if not (isinstance(entry, ast.Constant) and entry.value in values):
                raise PatchRefused('the patch would write an "owner" that was not reported')
            if original is None:
                del twin.keys[position], twin.values[position]
            else:
                twin.values[position] = table.values[original]
    return set(range(table.lineno, (table.end_lineno or table.lineno) + 1))


def _require_same_lines(original: str, patched: str, added_line: int | None, changeable: set[int]) -> None:
    """Refuse a change of text, spacing or line end on any line that holds no reported setting."""
    old = source_lines(original.removeprefix(_BYTE_ORDER_MARK))
    new = source_lines(patched.removeprefix(_BYTE_ORDER_MARK))
    if added_line is not None:
        del new[added_line - 1]
    same = original.startswith(_BYTE_ORDER_MARK) == patched.startswith(_BYTE_ORDER_MARK) and len(old) == len(new)
    if not same or any(a != b for line, (a, b) in enumerate(zip(old, new, strict=True), 1) if line not in changeable):
        raise PatchRefused("the patch would change a line outside the reported setting")
