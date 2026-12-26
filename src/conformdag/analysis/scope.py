"""Which names in a file hold a value that is certain.

No value is followed from one name to another and no branches are joined. A name that is bound or
used in a way not listed here is unknown.

- A number, string or date is that of the last binding in straight-line code of its own scope.
  Any other binding of the name in that scope makes it unknown in the whole scope.
- A dict or list is readable only if every use of the name in the whole file is on a short list.
"""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Final, NamedTuple

from conformdag.analysis.values import DATE_CALLS, DURATION_CALLS, UNKNOWN, Items, Table

# What these names mean in a file that binds them nowhere.
_CONVENTIONAL_NAMES: Final = {"timedelta": "datetime.timedelta"}
# Calls that copy, or only read, their default_args and tags.
_AIRFLOW_CALLS: Final = frozenset({"DAG", "TaskGroup", "dag", "task", "task_group"})
_AIRFLOW_ARGUMENTS: Final = frozenset({"default_args", "tags"})
# Statements whose bodies may run not at all, more than once, or only in part.
_BRANCHING: Final = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.TryStar, ast.Match, ast.AsyncWith)
_COMPREHENSIONS: Final = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def qualified_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = qualified_name(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    return None


def leaf_name(node: ast.AST) -> str:
    """Return the last part of the name a call calls, or "" for anything else."""
    return (qualified_name(node.func) or "").rsplit(".", 1)[-1] if isinstance(node, ast.Call) else ""


class _Binding(NamedTuple):
    """One place a name is bound."""

    # Where the name starts to hold it.
    position: tuple[int, int]
    # What an import binds, or None for anything else.
    path: str | None
    straight: bool


@dataclass
class Scope:
    parent: Scope | None = None
    is_class: bool = False
    bound: set[str] = field(default_factory=set[str])
    # Names with a binding here that does not simply happen once, where it stands.
    unstable: set[str] = field(default_factory=set[str])
    declared: set[str] = field(default_factory=set[str])
    values: dict[str, object] = field(default_factory=dict[str, object])
    bindings: dict[str, list[_Binding]] = field(default_factory=dict[str, list[_Binding]])


@dataclass(frozen=True)
class _Visit:
    node: ast.AST
    parent: ast.AST | None
    grandparent: ast.AST | None
    scope: Scope
    straight: bool


class Names:
    """What is known about the names of one file, at the point the analysis has reached."""

    def __init__(self, tree: ast.Module) -> None:
        self._bindings: Counter[str] = Counter()
        self._imports: dict[str, list[str]] = {}
        # Names used in some way that could change a dict or list they hold.
        self._escaped: set[str] = set()
        self._rebound_elsewhere: set[str] = set()
        self._star_imports: list[tuple[int, int]] = []
        # Dict names changed by a statement that stands on its own, and where.
        self._changed: set[str] = set()
        self._changes: dict[ast.Name, Scope] = {}
        self._module = Scope()
        self._scopes: dict[ast.AST, Scope] = {}
        # The other names that Airflow's DAG class and dag decorator have here.
        self._dag_aliases = frozenset(
            alias.asname
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.level == 0 and (node.module or "").split(".")[0] == "airflow"
            for alias in node.names
            if alias.name in ("DAG", "dag") and alias.asname
        )
        self._survey(tree)
        self.scope = self._module
        # Set while reading a decorator, which keeps its arguments until the function is called.
        self.held = False

    # The survey

    def _survey(self, tree: ast.Module) -> None:
        scopes = [self._module]
        pending = [_Visit(child, tree, None, self._module, True) for child in ast.iter_child_nodes(tree)]
        while pending:
            visit = pending.pop()
            node, scope, straight = visit.node, visit.scope, visit.straight
            self._record(visit)
            inner: Scope | None = None
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda, *_COMPREHENSIONS)):
                inner = self._scopes[node] = Scope(scope, is_class=isinstance(node, ast.ClassDef))
                scopes.append(inner)
            if isinstance(node, _BRANCHING) or (
                isinstance(node, ast.With) and not _only_airflow_contexts(node, self._dag_aliases)
            ):
                straight = False
            for child in ast.iter_child_nodes(node):
                child_scope, child_straight = scope, straight
                if inner is not None and not _runs_outside(node, child):
                    child_scope, child_straight = inner, True
                pending.append(_Visit(child, node, visit.parent, child_scope, child_straight))
        for scope in scopes:
            rebound = scope.declared & scope.bound
            self._rebound_elsewhere |= rebound
            scope.bound -= rebound
        for node, scope in self._changes.items():
            self._changed.add(node.id)
            # Only the scope that binds a name may change what it holds.
            if node.id not in scope.bound:
                self._escaped.add(node.id)

    def _bind_name(self, scope: Scope, name: str, stable: bool, binding: _Binding) -> None:
        self._bindings[name] += 1
        scope.bound.add(name)
        scope.bindings.setdefault(name, []).append(binding)
        if not stable:
            scope.unstable.add(name)

    def _record(self, visit: _Visit) -> None:
        node, parent, scope = visit.node, visit.parent, visit.scope
        if isinstance(node, (ast.Assign, ast.Expr)) and visit.straight:
            for name in _changed_in(node):
                self._changes[name] = scope
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load):
                if node not in self._changes and not _leaves_unchanged(
                    node, parent, visit.grandparent, self._dag_aliases
                ):
                    self._escaped.add(node.id)
            elif not (isinstance(parent, ast.AnnAssign) and parent.value is None):
                once = not isinstance(parent, (ast.AugAssign, ast.NamedExpr, ast.For, ast.AsyncFor, ast.comprehension))
                stable = visit.straight and once and isinstance(node.ctx, ast.Store)
                # An assigned name holds its value once the whole statement has run.
                statement = parent if isinstance(parent, (ast.Assign, ast.AnnAssign)) else node
                self._bind_name(scope, node.id, stable, _Binding(_end(statement), None, visit.straight))
        elif isinstance(node, ast.arg):
            self._bind_name(scope, node.arg, True, _Binding(_start(node), None, visit.straight))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            self._bind_name(scope, node.name, True, _Binding(_end(node), None, visit.straight))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                self._record_import(scope, node, alias, visit.straight)
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
            self._bind_name(scope, node.name, False, _Binding(_start(node), None, False))
        elif isinstance(node, ast.MatchMapping) and node.rest:
            self._bind_name(scope, node.rest, False, _Binding(_start(node), None, False))
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            scope.declared.update(node.names)

    def _record_import(self, scope: Scope, node: ast.Import | ast.ImportFrom, alias: ast.alias, straight: bool) -> None:
        if alias.name == "*":
            self._star_imports.append(_start(node))
            return
        if isinstance(node, ast.Import):
            name = alias.asname or alias.name.partition(".")[0]
            path = alias.name if alias.asname else name
        else:
            name = alias.asname or alias.name
            path = f"{'.' * node.level}{node.module or ''}.{alias.name}"
        self._imports.setdefault(name, []).append(path)
        self._bind_name(scope, name, False, _Binding(_start(node), path, straight))

    # Following the analysis

    def enter(self, node: ast.AST) -> None:
        self.scope = self._scopes[node]

    def leave(self) -> None:
        assert self.scope.parent is not None  # noqa: S101 - leave() only follows enter()
        self.scope = self.scope.parent

    def bind(self, name: str, value: object) -> None:
        self.scope.values[name] = value

    # Looking a name up

    def value(self, name: str) -> object:
        """Return the certain value of ``name`` here, or UNKNOWN."""
        if self._star_imports or name in self._rebound_elsewhere:
            return UNKNOWN
        outer = name not in self.scope.bound
        shared = name in self._escaped or self._bindings[name] != 1 or ((outer or self.held) and name in self._changed)
        # From inside, only a name with one binding in the whole file is certain.
        if outer and self._bindings[name] != 1:
            return UNKNOWN
        scope = self.scope_of(name)
        if scope is None or name in scope.unstable:
            return UNKNOWN
        value = scope.values.get(name, UNKNOWN)
        if isinstance(value, (Table, Items)) and shared:
            return UNKNOWN
        return value

    def scope_of(self, name: str) -> Scope | None:
        """Return the scope whose binding of ``name`` is seen from here."""
        if name in self.scope.bound:
            return self.scope
        scope = self.scope.parent
        while scope is not None and (scope.is_class or name not in scope.bound):
            scope = scope.parent
        return scope

    def airflow_path(self, node: ast.expr) -> tuple[str, ...] | None:
        """Return the parts of the dotted name ``node`` stands for, if it certainly is something of Airflow.

        The file's own imports decide. In the scope that binds a name, what counts is what the name
        holds where ``node`` stands. From a scope inside it, every binding has to agree.
        """
        attributes: list[str] = []
        place = _start(node)
        while isinstance(node, ast.Attribute):
            attributes.append(node.attr)
            node = node.value
        if not isinstance(node, ast.Name) or node.id in self._rebound_elsewhere:
            return None
        scope = self.scope_of(node.id)
        bindings = sorted(scope.bindings.get(node.id, [])) if scope is not None else []
        if scope is self.scope:
            earlier = [binding for binding in bindings if binding.position < place]
            bindings = list[_Binding]()
            for binding in reversed(earlier):
                bindings.append(binding)
                if binding.straight:
                    break
        paths = sorted({binding.path or "" for binding in bindings})
        if not paths or any(path.split(".")[0] != "airflow" for path in paths):
            return None
        first = min(binding.position for binding in bindings)
        # A later star import may replace the name, and one name imported two ways has to be the same thing.
        if any(star > first for star in self._star_imports) or len({path.rsplit(".", 1)[-1] for path in paths}) != 1:
            return None
        return (*paths[0].split("."), *reversed(attributes))

    def origin(self, node: ast.expr) -> str | None:
        """Return the dotted name that a called expression stands for, or None."""
        name = qualified_name(node)
        if name is None:
            return None
        head, dot, rest = name.partition(".")
        if not self._bindings[head]:
            return _CONVENTIONAL_NAMES.get(head, head) + dot + rest
        paths = self._imports.get(head, [])
        if len(set(paths)) != 1 or len(paths) != self._bindings[head]:
            return None
        return paths[0] + dot + rest


def _changed_in(node: ast.Assign | ast.Expr) -> Iterator[ast.Name]:
    """Yield the names whose dict this statement changes with ``X[k] = v`` or ``X.update(...)``."""
    if isinstance(node, ast.Assign):
        for target in node.targets:
            if isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name):
                yield target.value
    elif (name := updated_name(node.value)) is not None:
        yield name


def updated_name(node: ast.expr) -> ast.Name | None:
    """Return X where ``node`` is ``X.update(...)``."""
    if not isinstance(node, ast.Call) or len(node.args) > 1 or not isinstance(function := node.func, ast.Attribute):
        return None
    return function.value if function.attr == "update" and isinstance(function.value, ast.Name) else None


def _start(node: ast.expr | ast.stmt | ast.arg | ast.excepthandler | ast.pattern) -> tuple[int, int]:
    return node.lineno, node.col_offset


def _end(node: ast.expr | ast.stmt) -> tuple[int, int]:
    return node.end_lineno or node.lineno, node.end_col_offset or node.col_offset


def _only_airflow_contexts(node: ast.With, dag_aliases: frozenset[str]) -> bool:
    called = (leaf_name(item.context_expr) for item in node.items)
    return all(name in ("DAG", "TaskGroup") or name in dag_aliases for name in called)


def _runs_outside(node: ast.AST, child: ast.AST) -> bool:
    """Whether a part of a function, class or comprehension runs in the scope around it."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return child in node.decorator_list
    return False


def _leaves_unchanged(
    node: ast.Name, parent: ast.AST | None, grandparent: ast.AST | None, dag_aliases: frozenset[str]
) -> bool:
    """Whether this use of a name cannot change a dict or list that it holds."""
    if isinstance(parent, ast.keyword):
        if parent.arg is None:
            return True
        airflow = isinstance(grandparent, ast.Call) and _is_airflow_call(grandparent, dag_aliases)
        return airflow and parent.arg in _AIRFLOW_ARGUMENTS
    if isinstance(parent, ast.Dict):
        return any(key is None and value is node for key, value in zip(parent.keys, parent.values, strict=True))
    if isinstance(parent, ast.Subscript):
        return parent.value is node and isinstance(parent.ctx, ast.Load)
    if isinstance(parent, ast.Attribute):
        called = isinstance(grandparent, ast.Call) and grandparent.func is parent
        return called and parent.attr in ("get", "copy")
    if isinstance(parent, ast.Call):
        return leaf_name(parent) == "dict" and node in parent.args
    if isinstance(parent, ast.BinOp):
        return isinstance(parent.op, (ast.BitOr, ast.Add))
    return isinstance(parent, ast.Starred) and isinstance(grandparent, (ast.List, ast.Tuple, ast.Set))


def _is_airflow_call(node: ast.Call, dag_aliases: frozenset[str]) -> bool:
    leaf = leaf_name(node)
    return leaf in _AIRFLOW_CALLS or leaf in dag_aliases or leaf.endswith(("Operator", "Sensor"))


def names_in(node: ast.expr, names: Names) -> Iterator[ast.Name]:
    """Yield the names that the value of ``node`` depends on."""
    pending: list[ast.AST] = [node]
    while pending:
        each = pending.pop()
        if isinstance(each, ast.Name):
            yield each
        children = list(ast.iter_child_nodes(each))
        # The name of a duration or date function says nothing about a value; any other callee might.
        if isinstance(each, ast.Call) and names.origin(each.func) in (*DURATION_CALLS, *DATE_CALLS):
            children.remove(each.func)
        pending.extend(reversed(children))
