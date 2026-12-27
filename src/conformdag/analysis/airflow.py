"""Airflow-specific non-executing AST analysis."""

from __future__ import annotations

import ast
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from typing import Final, NamedTuple, cast

from conformdag.analysis.cache import ParseCache
from conformdag.analysis.models import (
    CallRecord,
    ConstantAssignment,
    DagRecord,
    DynamicDagLoop,
    ImportRecord,
    ParseIssue,
    ParseIssueCode,
    SecretAssignment,
    SourceFile,
    SourceModel,
    StaticValue,
    TaskRecord,
    ValueState,
    secret_like,
)
from conformdag.analysis.scope import Names, leaf_name, names_in, updated_name
from conformdag.analysis.scope import qualified_name as _qualified_name
from conformdag.analysis.values import (
    UNKNOWN,
    Date,
    Group,
    Items,
    Table,
    evaluate,
    merge_into,
    plain,
    set_key,
    truth,
)

# The settings a fix writes into a DAG or task call.
_FIXABLE: Final = ("catchup", "execution_timeout", "retries", "retry_delay", "tags")
# The settings a check judges, and what may give them. Doubt about any other is of no consequence.
_CHECKED: Final = frozenset({"execution_timeout", "owner", "retries", "retry_delay", "start_date", "tags"})
_CARRIERS: Final = {"default_args": "default_args", "**": "a ** argument"}
_TASK_SETTINGS: Final = frozenset({"execution_timeout", "retries", "retry_delay"})
# Calls of a class with such a name make a task, as do calls of its partial().
_TASK_CLASSES: Final = ("Operator", "Sensor", "SensorAsync")
# What Airflow's ``task`` has that changes a task made below it rather than make one.
_TASK_MODIFIERS: Final = frozenset({"skip_if", "run_if"})
_SETUP_HINT: Final = "@setup and @teardown take no settings; add @task under it and set the value there"
# Where code runs from, besides the line of a DAG.
_NO_DAG: Final = 0
_ANYWHERE: Final = -1


class _Key(NamedTuple):
    """A name and the scope that binds it."""

    scope: int
    name: str


class _Use(NamedTuple):
    """One use of a function of the file."""

    how: str  # "call", "override" or "other"
    place: int | _Key  # the line of a DAG, _NO_DAG, _ANYWHERE or the function the use is in
    group: Table | None
    inside: _Key | int | None  # the function it is written in
    group_names: tuple[str, ...]


class _Function(NamedTuple):
    """A decorated function, or what override() returned for one."""

    record: int  # the position of the record that the next override() copies
    layers: tuple[list[ast.keyword], ...]  # the arguments of its decorator, then of each override()
    name: str


@dataclass
class _Pending:
    """A task whose DAG may depend on where a function runs from."""

    record: TaskRecord
    key: _Key | int  # that function, or _ANYWHERE
    group: Table | None  # the task group around the code that makes the task
    call_time: bool  # the group around each use of the function replaces it
    group_names: tuple[str, ...]


@dataclass
class _Settings:
    """The settings of one call, as far as they can be read."""

    values: dict[str, object] = field(default_factory=dict[str, object])
    unresolved: list[str] = field(default_factory=list[str])
    # (setting, name, line) for each value that depends on a name that is not certain.
    doubts: list[tuple[str, str, int]] = field(default_factory=list[tuple[str, str, int]])
    unread: set[int] = field(default_factory=set[int])
    # Settings that a ** argument gives, or may give.
    unwritable: tuple[str, ...] = ()
    # Keys that a ** argument gives with a value that cannot be read.
    hidden: set[str] = field(default_factory=set[str])
    # default_args only: the reading that follows names to their last assignment.
    earlier: tuple[dict[str, object], tuple[str, ...]] = ({}, ())


class _ModelVisitor(ast.NodeVisitor):
    """Read one file.

    A setting is read strictly, by ``evaluate``. Where a name makes that uncertain, the setting is
    what ``_resolve_value`` reads, which follows every name to its last assignment, and it is
    marked as doubtful.
    """

    def __init__(self, source: SourceFile, names: Names) -> None:
        self.model = SourceModel(source)
        self.names = names
        self._source_lines = source.content.encode("utf-8").splitlines(keepends=True)
        self._groups: list[Table] = []
        self._task_group_names: list[str] = []
        self._enclosing_names: list[str] = []
        self._function_depth = 0
        self._with_dag_stack: list[tuple[str | None, int | None]] = []
        self._task_bodies = 0
        # The functions whose bodies are being read, or _ANYWHERE for one that is not followed.
        self._functions: list[_Key | int] = []
        self._dag_functions: dict[_Key, DagRecord] = {}
        self._dag_instances: dict[str, DagRecord] = {}
        self._task_functions: dict[_Key, _Function] = {}
        # The task group functions, each with what the default_args of its decorator give.
        self._group_functions: dict[_Key, Table] = {}
        # The names bound to what override() returns for one, and the function each stands for.
        self._group_names: dict[_Key, _Key] = {}
        # The task group around each function where it is written, whose settings are already read.
        self._written_in: dict[_Key, Table | None] = {}
        self._decorated_tasks: list[tuple[_Key, TaskRecord]] = []
        self._override_copies: dict[int, tuple[TaskRecord, _Function]] = {}
        # Names whose uses are recorded, the uses, and the nodes that are already accounted for.
        self._followed: set[str] = set()
        self._uses: dict[_Key, list[_Use]] = {}
        self._counted: set[int] = set()
        self._pending: list[_Pending] = []

    def _source(self, node: ast.expr) -> str:
        """Return the text of ``node``. ast counts columns in UTF-8 bytes."""
        lines = self._source_lines[node.lineno - 1 : node.end_lineno]
        lines[-1] = lines[-1][: node.end_col_offset]
        lines[0] = lines[0][node.col_offset :]
        return b"".join(lines).decode("utf-8")

    def _task_group_name(self, node: ast.AST, fallback: str) -> str:
        if not isinstance(node, ast.Call):
            return fallback
        group_id = next((keyword.value for keyword in node.keywords if keyword.arg == "group_id"), None)
        if group_id is None and node.args:
            group_id = node.args[0]
        if group_id is None:
            return fallback
        value = self._resolve_value(group_id)
        return value if isinstance(value, str) else self._source(group_id) or fallback

    def _task_group_paths(self, names: tuple[str, ...] | None = None) -> tuple[tuple[str, ...], ...]:
        current = tuple(self._task_group_names) if names is None else names
        return (current,) if current else ()

    def _task_id_expression(self, keywords: Sequence[ast.keyword], task_id: object) -> str | None:
        if isinstance(task_id, str):
            return None
        expression = next((keyword.value for keyword in keywords if keyword.arg == "task_id"), None)
        return self._source(expression) if expression is not None else None

    def _loop_header(self, node: ast.For) -> str:
        return f"for {self._source(node.target)} in {self._source(node.iter)}"

    def visit_Module(self, node: ast.Module) -> None:
        for each in ast.walk(node):
            if isinstance(each, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self._followed.add(each.name)
            elif isinstance(each, ast.Assign) and leaf_name(each.value) == "override":
                self._followed.update(target.id for target in each.targets if isinstance(target, ast.Name))
        self.generic_visit(node)
        self._place_tasks()

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load) and node.id in self._followed and id(node) not in self._counted:
            self._use(node, "other")

    def visit_Import(self, node: ast.Import) -> None:
        for item in node.names:
            self.model.imports.append(ImportRecord(item.name, item.asname, node.lineno))
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = "." * node.level + (node.module or "")
        for item in node.names:
            self.model.imports.append(ImportRecord(f"{module}.{item.name}", item.asname, node.lineno))
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        self.generic_visit(node)
        self._bind(node.targets, node.value)
        value = self._resolve_value(node.value)
        unresolved: tuple[str, ...] = ()
        if isinstance(node.value, (ast.Dict, ast.Name)):
            mapped_value, unresolved = self._resolve_mapping(node.value)
            if unresolved or isinstance(value, dict):
                value = mapped_value
        if len(node.targets) == 1 and isinstance(node.targets[0], ast.Name) and value is not _UNRESOLVED_VALUE:
            name = node.targets[0].id
            self.model.assignments[name] = value
            if unresolved:
                self.model.unresolved_assignments[name] = unresolved
            else:
                self.model.unresolved_assignments.pop(name, None)
            if self._function_depth == 0 and not unresolved:
                self.model.constants.append(ConstantAssignment(node.lineno, node.targets[0].id, value))
                if isinstance(value, str) and secret_like(node.targets[0].id):
                    self.model.secret_assignments.append(SecretAssignment(node.lineno, node.targets[0].id))
        if isinstance(node.value, ast.Call) and self._is_dag_call(node.value):
            variable_name = node.targets[0].id if isinstance(node.targets[0], ast.Name) else None
            for dag in reversed(self.model.dags):
                if dag.line == node.value.lineno:
                    dag.variable_name = variable_name
                    break
        if isinstance(node.value, ast.Call) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            self._follow_binding(node.targets[0].id, node.value)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self.generic_visit(node)
        if node.value is not None:
            self._bind([node.target], node.value)

    def visit_Expr(self, node: ast.Expr) -> None:
        self.generic_visit(node)
        name = updated_name(node.value)
        if name is not None:
            self._update(self.names.value(name.id), cast(ast.Call, node.value))

    def _update(self, table: object, call: ast.Call) -> None:
        if not isinstance(table, Table):
            return
        for argument in call.args:
            merge_into(table, evaluate(argument, self.names), argument.lineno)
        for keyword in call.keywords:
            value = evaluate(keyword.value, self.names)
            if keyword.arg is None:
                merge_into(table, value, keyword.value.lineno)
            else:
                set_key(table, keyword.arg, value, keyword.value.lineno)

    def _value(self, node: ast.expr) -> object:
        if leaf_name(node) == "TaskGroup":
            return Group(self._group_defaults(cast(ast.Call, node)))
        return evaluate(node, self.names)

    def _bind(self, targets: list[ast.expr], node: ast.expr) -> None:
        """Keep what each target name certainly holds, and follow ``NAME[key] = value``."""
        value = self._value(node)
        for target in targets:
            if isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name):
                table = self.names.value(target.value.id)
                if isinstance(table, Table):
                    set_key(table, evaluate(target.slice, self.names), value, target.lineno)
                else:
                    self.names.bind(target.value.id, UNKNOWN)
        for target in targets:
            for name in (e for e in ast.walk(target) if isinstance(e, ast.Name) and isinstance(e.ctx, ast.Store)):
                # A dict or list under a second name, or under two at once, is not followed.
                shared = isinstance(node, ast.Name) or len(targets) > 1
                certain = name is target and not (shared and isinstance(value, (Table, Items)))
                self.names.bind(name.id, value if certain else UNKNOWN)

    def visit_With(self, node: ast.With) -> None:
        entered: list[str | None] = []
        groups = len(self._groups)
        for item in node.items:
            context = item.context_expr
            is_dag = isinstance(context, ast.Call) and self._is_dag_call(context)
            dag_count = len(self.model.dags)
            group = self._value(context) if leaf_name(context) == "TaskGroup" else evaluate(context, self.names)
            self.visit(context)
            if is_dag:
                name: str | None = None
                if item.optional_vars is not None and isinstance(item.optional_vars, ast.Name):
                    name = item.optional_vars.id
                dag_line: int | None = None
                if len(self.model.dags) > dag_count:
                    dag_record = self.model.dags[dag_count]
                    dag_record.variable_name = name
                    dag_line = dag_record.line
                self._with_dag_stack.append((name, dag_line))
                entered.append(name)
            elif (made := self._dag_instance(context)) is not None:
                self._with_dag_stack.append((None, made.line))
                entered.append(None)
            if item.optional_vars is not None:
                self.visit(item.optional_vars)
            if isinstance(group, Group):
                self._groups.append(group.defaults)
                if isinstance(item.optional_vars, ast.Name):
                    fallback_group_name = item.optional_vars.id
                elif isinstance(context, ast.Call):
                    fallback_group_name = self._source(context.func) or "TaskGroup"
                else:
                    fallback_group_name = self._source(context) or "TaskGroup"
                self._task_group_names.append(self._task_group_name(context, fallback_group_name))
                if isinstance(item.optional_vars, ast.Name):
                    self.names.bind(item.optional_vars.id, group)
        for statement in node.body:
            self.visit(statement)
        del self._groups[groups:]
        del self._task_group_names[groups:]
        for _ in entered:
            self._with_dag_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._visit_scope(node)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        functions = self._functions
        self._functions = [*functions, _ANYWHERE]
        self._visit_scope(node)
        self._functions = functions

    def visit_ListComp(self, node: ast.ListComp) -> None:
        self._visit_scope(node)

    def visit_SetComp(self, node: ast.SetComp) -> None:
        self._visit_scope(node)

    def visit_DictComp(self, node: ast.DictComp) -> None:
        self._visit_scope(node)

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
        self._visit_scope(node)

    def _visit_scope(self, node: ast.AST) -> None:
        # Decorators are evaluated in the scope around the function or class, so their names are read there.
        decorators: list[ast.expr] = getattr(node, "decorator_list", [])
        context_name = getattr(node, "name", None)
        if isinstance(context_name, str):
            self._enclosing_names.append(context_name)
        self.names.enter(node)
        for child in ast.iter_child_nodes(node):
            if child not in decorators:
                self.visit(child)
        self.names.leave()
        for decorator in decorators:
            self.visit(decorator)
        if isinstance(context_name, str):
            self._enclosing_names.pop()

    def visit_For(self, node: ast.For) -> None:
        if self._function_depth == 0 and any(self._makes_a_dag(nested) for nested in ast.walk(node)):
            self.model.dynamic_dag_loops.append(DynamicDagLoop(node.lineno, self._loop_header(node)))
        self.generic_visit(node)

    def _makes_a_dag(self, node: ast.AST) -> bool:
        """Whether running ``node`` once more makes another DAG."""
        if isinstance(node, ast.Call):
            made = isinstance(node.func, ast.Name) and self._dag_function(node.func.id) is not None
            return made or self._is_dag_call(node)
        return isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and self._dag_decorator(node) is not None

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        groups = len(self._groups)
        group_names = len(self._task_group_names)
        stack, functions = self._with_dag_stack, self._functions
        key = _Key(id(self.names.scope), node.name)
        followed: _Key | int = _ANYWHERE if self.names.scope.is_class else key
        self.names.held = True
        dag = self._add_decorated_dag(node, key)
        is_task = self._add_decorated_task(node, key)
        self._written_in[key] = self._groups[-1] if self._groups else None
        for decorator in node.decorator_list:
            if leaf_name(decorator) == "task_group":
                self._groups.append(self._group_defaults(cast(ast.Call, decorator)))
                self._task_group_names.append(self._task_group_name(decorator, node.name))
            if self._airflow_leaf(_called(decorator)) == "task_group":
                self._group_functions[key] = self._groups[-1] if leaf_name(decorator) == "task_group" else Table({})
        self.names.held = False
        if dag is not None:
            # The body runs when the DAG is made, so it is module scope where the code around it is.
            self._with_dag_stack = [*stack, (None, dag.line)]
        else:
            self._function_depth += 1
            self._functions = [*functions, followed]
            if is_task:
                # A task body runs later, outside the DAG that a decorator makes around it.
                self._task_bodies += 1
                decorated = {record.line for record in self.model.dags if record.decorated}
                self._with_dag_stack = [entry for entry in stack if entry[1] not in decorated]
        self._visit_scope(node)
        self._with_dag_stack, self._functions = stack, functions
        if dag is None:
            self._function_depth -= 1
            self._task_bodies -= is_task
        del self._groups[groups:]
        del self._task_group_names[group_names:]

    def _airflow_leaf(self, node: ast.expr) -> str:
        """Return the own name of what ``node`` stands for, if it is certainly something of Airflow."""
        path = self.names.airflow_path(node)
        return path[-1] if path else ""

    def _dag_decorator(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> ast.expr | None:
        return next((each for each in node.decorator_list if self._airflow_leaf(_called(each)) == "dag"), None)

    def _add_decorated_dag(self, node: ast.FunctionDef | ast.AsyncFunctionDef, key: _Key) -> DagRecord | None:
        decorator = self._dag_decorator(node)
        if decorator is None:
            return None
        bare = ast.Call(decorator, [], [])
        call = decorator if isinstance(decorator, ast.Call) else ast.copy_location(bare, decorator)
        record = self._dag_record(call)
        record.variable_name = node.name
        record.decorated = True
        record.factory_function = node.name
        self.model.dags.append(record)
        self._dag_functions[key] = record
        return record

    def _add_decorated_task(self, node: ast.FunctionDef | ast.AsyncFunctionDef, key: _Key) -> bool:
        """Add the one task that a decorated function makes, with the settings of the decorator making it."""
        # The decorator nearest the function makes the task. Those above it keep its settings.
        for decorator in reversed(node.decorator_list):
            target = _called(decorator)
            path = self.names.airflow_path(target) or ()
            written = (_qualified_name(target) or "").rsplit(".", 1)[-1]
            own = path[-1] if path else ""
            if "task" in (written, own) or (path[-2:-1] == ("task",) and own not in _TASK_MODIFIERS):
                hint = None
            elif own in ("setup", "teardown"):
                hint = _SETUP_HINT
            else:
                continue
            keywords = decorator.keywords if isinstance(decorator, ast.Call) and hint is None else []
            settings = self._settings(keywords)
            task_id = settings.values.get("task_id")
            dag_name: str | None = None
            dag_line: int | None = None
            if self._with_dag_stack:
                dag_name, dag_line = self._with_dag_stack[-1]
            group_names = tuple(self._task_group_names) + tuple(
                self._task_group_name(each, node.name)
                for each in node.decorator_list
                if self._airflow_leaf(_called(each)) == "task_group"
            )
            record = TaskRecord(
                line=node.lineno,
                qualified_name=node.name + " (taskflow)",
                task_id=task_id if isinstance(task_id, str) else node.name,
                dag_name=dag_name,
                values=settings.values,
                taskflow=True,
                dag_line=dag_line,
                unresolved_kwargs=tuple(settings.unresolved),
                doubts=tuple(settings.doubts),
                unwritable=settings.unwritable,
                manual_hint=hint,
                task_id_expression=self._task_id_expression(keywords, task_id),
                task_groups=self._task_group_paths(group_names),
                enclosing_names=(*self._enclosing_names, node.name),
            )
            self._add_task_defaults(record, keywords, settings.unread, node.lineno)
            if path:
                self._task_functions[key] = _Function(len(self.model.tasks), (keywords,), node.name)
                self._decorated_tasks.append((key, record))
                self._add_task(record, key, call_time=True)
            else:
                self.model.tasks.append(record)
            return True
        return False

    def _add_task(self, record: TaskRecord, key: _Key | int | None = None, call_time: bool = False) -> None:
        """Keep a task, and note it where only the uses of a function say which DAG it is in."""
        self.model.tasks.append(record)
        if key is None and self._functions:
            key = self._functions[-1]
        # An operator with dag= says which DAG it is in. A decorated task takes its name from the block around it.
        if key is not None and (record.dag_name is None or record.taskflow) and not self._task_bodies:
            group = self._groups[-1] if self._groups else None
            self._pending.append(_Pending(record, key, group, call_time, tuple(self._task_group_names)))

    def visit_Call(self, node: ast.Call) -> None:
        qualified_name = _qualified_name(node.func)
        self.model.calls.append(
            CallRecord(
                qualified_name or "<dynamic>",
                node.lineno,
                node.col_offset,
                self._function_depth == 0,
                uncertain=qualified_name is None and not self._calls_a_copy(node),
                source_text=self._source(node) if self._function_depth == 0 or self._makes_a_task(node) else None,
            )
        )
        self._note_use(node)
        if qualified_name:
            if self._is_dag_call(node):
                self.model.dags.append(self._dag_record(node))
            elif qualified_name.rsplit(".", 1)[-1].endswith("Operator") or (
                # A task body runs later, so a call known by its import is not a task of the DAG there.
                not self._task_bodies and self._makes_a_task(node)
            ):
                self._add_task(self._task_record(node, qualified_name))
            elif not self._task_bodies and id(node) not in self._counted:
                self._add_copy(node)
        self.generic_visit(node)

    def _is_dag_call(self, node: ast.Call) -> bool:
        return leaf_name(node) == "DAG" or self._airflow_leaf(node.func) == "DAG"

    def _makes_a_task(self, node: ast.Call) -> bool:
        """Whether this calls a task class of Airflow, or its partial(), by any name."""
        path = self.names.airflow_path(node.func) or ()
        if path[-1:] == ("partial",):
            path = path[:-1]
        return bool(path) and path[-1].endswith(_TASK_CLASSES)

    def _key(self, name: str) -> _Key | None:
        scope = self.names.scope_of(name)
        return None if scope is None else _Key(id(scope), name)

    def _note_use(self, node: ast.Call) -> None:
        function = node.func
        if isinstance(function, ast.Name) and function.id in self._followed:
            self._use(function, "call")
        if not isinstance(function, ast.Attribute) or id(node) in self._counted:
            return
        target, calls = self._overridden(node) if function.attr == "override" else (function.value, [])
        if not isinstance(target, ast.Name) or target.id not in self._followed:
            return
        if calls:
            # A row of override() calls is one use, noted at its last call.
            self._counted.update(map(id, calls[:-1]))
            key = self._group_function(target.id)
            group = None
            replacing = [call for call in calls if any(each.arg in ("default_args", None) for each in call.keywords)]
            if replacing and key is not None:
                # What override() gives a task group reaches its tasks like a group around the call. It
                # replaces what the decorator gave, so neither is certain.
                group = Table({})
                for call in replacing:
                    merge_into(group, self._group_defaults(call), node.lineno)
                merge_into(group, self._group_functions[key], node.lineno)
            self._use(target, "override", group)
        elif function.attr in ("partial", "expand", "expand_kwargs"):
            self._use(target, "call")

    def _group_function(self, name: str) -> _Key | None:
        """Return the task group function that ``name`` stands for."""
        key = self._key(name)
        key = None if key is None else self._group_names.get(key, key)
        return key if key in self._group_functions else None

    def _use(self, node: ast.Name, how: str, group: Table | None = None) -> None:
        self._counted.add(id(node))
        key = self._key(node.id)
        key = None if key is None else self._group_names.get(key, key)
        # A function called from a task body runs as plain code and makes no task.
        if key is None or self._task_bodies:
            return
        place: int | _Key = _ANYWHERE
        if how != "other":
            line = self._with_dag_stack[-1][1] if self._with_dag_stack else None
            place = line if line is not None else self._functions[-1] if self._functions else _NO_DAG
        group = group or (self._groups[-1] if self._groups else None)
        self._uses.setdefault(key, []).append(
            _Use(how, place, group, self._functions[-1] if self._functions else None, tuple(self._task_group_names))
        )

    def _dag_function(self, name: str) -> DagRecord | None:
        key = self._key(name)
        return None if key is None else self._dag_functions.get(key)

    def _dag_instance(self, node: ast.expr) -> DagRecord | None:
        """Return the DAG of the dag decorator that ``node`` stands for."""
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            return self._dag_function(node.func.id)
        return self._dag_instances.get(node.id) if isinstance(node, ast.Name) else None

    def _overridden(self, node: ast.expr) -> tuple[ast.expr, list[ast.Call]]:
        """Split ``node`` into what override() is called on and those calls, the first one first."""
        calls: list[ast.Call] = []
        while isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "override":
            calls.append(node)
            node = node.func.value
        return node, calls[::-1]

    def _calls_a_copy(self, node: ast.Call) -> bool:
        """Whether ``node`` calls what override() returns for a decorated function of the file."""
        target, calls = self._overridden(node.func)
        if not calls or not isinstance(target, ast.Name):
            return False
        key = self._key(target.id)
        return key in self._task_functions or key in self._group_functions

    def _add_copy(self, node: ast.Call) -> None:
        """Add the task that override() makes: the settings of the decorator, replaced by its own."""
        target, calls = self._overridden(node)
        if not calls or not isinstance(target, ast.Name):
            return
        key = self._key(target.id)
        function = None if key is None else self._task_functions.get(key)
        if function is None:
            return
        self._counted.update(map(id, calls))
        layers = (*function.layers, *(call.keywords for call in calls))
        settings = self._settings(layers[0])
        keywords = list(layers[0])
        given: set[str] = set()
        for layer in layers[1:]:
            over = self._settings(layer)
            names = {keyword.arg for keyword in layer if keyword.arg} | set(over.values) | over.hidden
            settings = _replaced(settings, over, names)
            keywords = [keyword for keyword in keywords if keyword.arg not in names] + layer
            given |= names
        task_id = settings.values.get("task_id")
        record = TaskRecord(
            line=node.lineno,
            qualified_name=f"{function.name} (taskflow)",
            task_id=task_id if isinstance(task_id, str) else function.name,
            dag_name=None,
            values=settings.values,
            taskflow=True,
            dag_line=self._with_dag_stack[-1][1] if self._with_dag_stack else None,
            unresolved_kwargs=tuple(settings.unresolved),
            doubts=tuple(settings.doubts),
            unwritable=settings.unwritable,
            override_of=function.record,
            overridden=frozenset(given),
            inherited=frozenset(settings.values) - {keyword.arg for keyword in layers[-1] if keyword.arg},
            task_id_expression=self._task_id_expression(keywords, task_id),
            task_groups=self._task_group_paths(),
            enclosing_names=tuple(self._enclosing_names),
        )
        self._add_task_defaults(record, keywords, settings.unread, node.lineno)
        self._add_task(record)
        self._override_copies[id(node)] = (record, _Function(len(self.model.tasks) - 1, layers, function.name))

    def _follow_binding(self, name: str, call: ast.Call) -> None:
        """Note what a name stands for when it takes a DAG, or a function with other arguments."""
        key = self._key(name)
        if key is None:
            return
        target, calls = self._overridden(call)
        if isinstance(target, ast.Name) and calls and (group := self._group_function(target.id)) is not None:
            self._group_names[key] = group
        elif isinstance(call.func, ast.Name) and (dag := self._dag_function(call.func.id)) is not None:
            self._dag_instances[name] = dag
        elif (copy := self._override_copies.get(id(call))) is not None:
            record, self._task_functions[key] = copy
            # The task is made where the new name is used, not where it is bound.
            self._pending = [each for each in self._pending if each.record is not record]
            group = self._groups[-1] if self._groups else None
            self._pending.append(
                _Pending(record, key, group, call_time=True, group_names=tuple(self._task_group_names))
            )
        elif (
            isinstance(call.func, ast.Attribute)
            and call.func.attr == "partial"
            and isinstance(target := call.func.value, ast.Name)
            and target.id in self._followed
        ):
            self._use(target, "other")

    def _place_tasks(self) -> None:
        """Say what the places a function runs from may give the tasks made in it.

        A dag decorator decides their DAG, and a task group around a call may set their settings.
        """
        for key, record in self._decorated_tasks:
            uses = self._uses.get(key, [])
            record.definition_only = bool(uses) and all(use.how == "override" for use in uses)
        decorated = {dag.line: dag for dag in self.model.dags if dag.decorated}
        # What a task with no DAG is read against.
        fallback = [dag for dag in self.model.dags if not dag.decorated][:1]
        read = {_NO_DAG, *(dag.line for dag in fallback)}
        for pending in self._pending:
            record, key = pending.record, pending.key
            places, around, group_paths = (
                self._runs_from(key) if isinstance(key, _Key) else ({_ANYWHERE}, list[Table](), set[tuple[str, ...]]())
            )
            if pending.group_names:
                group_paths.add(pending.group_names)
            record.task_groups = tuple(sorted(set(record.task_groups) | group_paths))
            if record.dag_line is None:
                if len(places) == 1 and min(places) in decorated:
                    record.dag_line = min(places)
                elif places - read:
                    dags = [dag for dag in self.model.dags if dag.line in places or _ANYWHERE in places]
                    record.uncertain |= _given_by_dags([*dags, *fallback])
            direct = [use.group for use in self._uses.get(key, [])] if isinstance(key, _Key) else []
            written = self._written_in.get(key) if isinstance(key, _Key) else None
            tables = [group for group in direct if group is not None and group not in (pending.group, written)] + around
            if pending.call_time and pending.group and any(group is not pending.group for group in direct):
                tables.append(pending.group)
            for table in tables:
                record.uncertain |= _given_by_group(table)

    def _runs_from(self, key: _Key) -> tuple[set[int], list[Table], set[tuple[str, ...]]]:
        """Return where the function ``key`` runs from, and the task groups around the calls that lead there."""
        places: set[int] = set()
        around: list[Table] = []
        group_paths: set[tuple[str, ...]] = set()
        seen = {key}
        pending = [key]
        while pending:
            for use in self._uses.get(pending.pop(), []):
                if isinstance(use.place, int):
                    places.add(use.place)
                if use.group_names:
                    group_paths.add(use.group_names)
                # The groups around the calls of a task group function reach the uses written in it.
                outer = use.inside if use.inside in self._group_functions else use.place
                if isinstance(outer, _Key) and outer not in seen:
                    seen.add(outer)
                    pending.append(outer)
                    around += [
                        each.group
                        for each in self._uses.get(outer, [])
                        if each.group is not None and each.group is not self._written_in.get(outer)
                    ]
        return places, around, group_paths

    def _dag_record(self, node: ast.Call) -> DagRecord:
        owner: str | None = None
        owner_source: str | None = None
        owner_argument = StaticValue(ValueState.ABSENT)
        tags: tuple[str, ...] = ()
        defaults = _Settings()
        start_date: tuple[int, int, int] | None = None
        start_date_tz: bool | None = None
        catchup: bool | None = None
        schedule: str | None = None
        max_active_runs: int | None = None
        tag_settings = _Settings()
        catchup_line: int | None = None
        anchor_tags: tuple[str, ...] = ()
        start_date_written = False
        for keyword in node.keywords:
            if keyword.arg == "owner":
                if isinstance(keyword.value, ast.Constant) and isinstance(keyword.value.value, str):
                    owner_argument = StaticValue(ValueState.RESOLVED, keyword.value.value)
                else:
                    owner_argument = StaticValue(ValueState.UNRESOLVED)
            if keyword.arg == "default_args":
                defaults = self._default_args(keyword.value)
                default_owner = defaults.values.get("owner")
                if isinstance(default_owner, str):
                    owner = default_owner
                    owner_source = "DAG.default_args.owner"
            if keyword.arg == "tags":
                tags = self._read_tags(tag_settings, keyword.value)
                anchor_tags = _strings(self._resolve_value(keyword.value))
            if keyword.arg == "start_date":
                start_date_written = datetime_parts(keyword.value)[0] is not None
            if keyword.arg == "catchup":
                catchup = truth(evaluate(keyword.value, self.names))
                catchup_line = keyword.value.lineno if catchup is None else None
            if keyword.arg == "schedule" and isinstance(keyword.value, ast.Constant):
                schedule = str(keyword.value.value)
            if (
                keyword.arg == "max_active_runs"
                and isinstance(keyword.value, ast.Constant)
                and isinstance(keyword.value.value, int)
            ):
                max_active_runs = keyword.value.value
        unpacked = self._settings([keyword for keyword in node.keywords if keyword.arg is None])
        written = {keyword.arg for keyword in node.keywords}
        unpacked.unwritable = tuple(name for name in unpacked.unwritable if name not in written)
        if "catchup" in unpacked.values:
            catchup = truth(unpacked.values["catchup"])
        date_settings = _Settings()
        start_date, start_date_tz = self._read_start_date(date_settings, node, unpacked)
        dag_id_expression = next((keyword.value for keyword in node.keywords if keyword.arg == "dag_id"), None)
        if dag_id_expression is None and node.args:
            dag_id_expression = node.args[0]
        dag_id_value = self._resolve_value(dag_id_expression) if dag_id_expression is not None else None
        return DagRecord(
            node.lineno,
            owner,
            owner_source,
            tags,
            defaults=defaults.values,
            unresolved_defaults=tuple(defaults.unresolved),
            doubts=(*defaults.doubts, *tag_settings.doubts, *date_settings.doubts, *unpacked.doubts),
            unknown=(*tag_settings.unresolved, *date_settings.unresolved, *(["catchup"] if catchup_line else [])),
            catchup_line=catchup_line,
            anchor_tags=anchor_tags,
            earlier_defaults=defaults.earlier[0],
            earlier_unresolved=defaults.earlier[1],
            start_date_written=start_date_written,
            unread=tuple(sorted(defaults.unread | unpacked.unread)),
            unwritable=unpacked.unwritable,
            owner_hidden=self._owner_hidden(node),
            start_date=start_date,
            start_date_tz=start_date_tz,
            catchup=catchup,
            schedule=schedule,
            max_active_runs=max_active_runs,
            owner_argument=owner_argument,
            dag_id=dag_id_value if isinstance(dag_id_value, str) else None,
            dag_id_expression=(
                self._source(dag_id_expression)
                if dag_id_expression is not None and not isinstance(dag_id_value, str)
                else None
            ),
            enclosing_names=tuple(self._enclosing_names),
        )

    def _task_record(self, node: ast.Call, qualified_name: str) -> TaskRecord:
        dag_name: str | None = None
        dag_line: int | None = None
        keywords: list[ast.keyword] = []
        for keyword in node.keywords:
            if keyword.arg == "dag" and isinstance(keyword.value, ast.Name):
                bound_line = self._resolve_dag_binding(keyword.value)
                if bound_line is not None:
                    dag_name = keyword.value.id
                    dag_line = bound_line
                    continue
            keywords.append(keyword)
        settings = self._settings(keywords)
        values = settings.values
        if dag_name is None:
            raw_dag = values.get("dag")
            if isinstance(raw_dag, str):
                dag_name = raw_dag
        if dag_line is None and self._with_dag_stack:
            dag_line = self._with_dag_stack[-1][1]
        task_id = values.get("task_id")
        record = TaskRecord(
            line=node.lineno,
            qualified_name=qualified_name,
            task_id=task_id if isinstance(task_id, str) else None,
            dag_name=dag_name,
            values=values,
            dag_line=dag_line,
            unresolved_kwargs=tuple(settings.unresolved),
            doubts=tuple(settings.doubts),
            unwritable=settings.unwritable,
            task_id_expression=self._task_id_expression(node.keywords, task_id),
            task_groups=self._task_group_paths(),
            enclosing_names=tuple(self._enclosing_names),
        )
        self._add_task_defaults(record, node.keywords, settings.unread, node.lineno)
        return record

    def _settings(self, keywords: list[ast.keyword]) -> _Settings:
        settings = _Settings()
        for keyword in keywords:
            if keyword.arg:
                self._read(settings, keyword.arg, keyword.value)
        for keyword in keywords:
            if keyword.arg is None:
                self._unpack(settings, keyword.value)
        # ** cannot give what is written in the call as well.
        written = {keyword.arg for keyword in keywords}
        settings.unwritable = tuple(name for name in settings.unwritable if name not in written)
        return settings

    def _unpack(self, settings: _Settings, node: ast.expr) -> None:
        """Add what a ** argument certainly gives. Earlier releases read nothing from it."""
        table = evaluate(node, self.names)
        given = table.values if isinstance(table, Table) else {}
        certain = frozenset(given) - table.doubtful if isinstance(table, Table) else frozenset[str]()
        read = {key: value for key in certain if (value := plain(given[key])) is not UNKNOWN}
        settings.values.update(read)
        settings.hidden.update(set(given) - set(read))
        complete = isinstance(table, Table) and not table.unread
        if not complete or len(read) < len(given):
            settings.unread.add(node.lineno)
            name = next(names_in(node, self.names), None)
            if name is not None:
                settings.doubts.append(("**", name.id, name.lineno))
        settings.unwritable = tuple(key for key in _FIXABLE if key in given or not complete)

    def _group_defaults(self, node: ast.Call) -> Table:
        """Return the default_args that tasks of the TaskGroup made by ``node`` get from it."""
        defaults = Table({})
        if self._groups:
            merge_into(defaults, self._groups[-1], node.lineno)
        for keyword in node.keywords:
            if keyword.arg == "default_args" or keyword.arg is None:
                value = evaluate(keyword.value, self.names) if keyword.arg else UNKNOWN
                self._add_defaults(defaults, value, keyword.value.lineno)
        return defaults

    @staticmethod
    def _add_defaults(target: Table, default_args: object, line: int) -> None:
        if default_args is not None:
            merge_into(target, default_args, line)

    def _add_task_defaults(self, record: TaskRecord, keywords: list[ast.keyword], unread: set[int], line: int) -> None:
        """Note what the task's group and its own default_args certainly give it."""
        defaults = Table({})
        written = {keyword.arg: keyword.value for keyword in keywords if keyword.arg}
        if "task_group" in written:
            group = evaluate(written["task_group"], self.names)
            merge_into(defaults, group.defaults if isinstance(group, Group) else UNKNOWN, line)
        elif self._groups:
            merge_into(defaults, self._groups[-1], line)
        if "default_args" in written:
            self._add_defaults(defaults, evaluate(written["default_args"], self.names), line)
        known = {key: plain(value) for key, value in defaults.values.items() if key not in defaults.doubtful}
        record.defaults = {key: value for key, value in known.items() if value is not UNKNOWN}
        record.unresolved_defaults = tuple(key for key in defaults.values if key not in record.defaults)
        record.unread = tuple(sorted(unread | set(defaults.unread)))

    def _owner_hidden(self, node: ast.Call) -> bool:
        """Whether a part of a default_args literal that cannot be read may set the owner."""
        hidden = False
        for keyword in node.keywords:
            if keyword.arg == "default_args" and isinstance(keyword.value, ast.Dict):
                for key, value in zip(keyword.value.keys, keyword.value.values, strict=True):
                    if key is None:
                        table = evaluate(value, self.names)
                        hidden = hidden or not (isinstance(table, Table) and not table.unread)
                    elif isinstance(key, ast.Constant) and key.value == "owner":
                        hidden = False
        return hidden

    def _read(self, settings: _Settings, setting: str, node: ast.expr) -> None:
        value = plain(evaluate(node, self.names))
        if value is UNKNOWN:
            # A name makes it uncertain. Without one, the expression is simply not understood.
            name = next(names_in(node, self.names), None)
            value = _UNRESOLVED_VALUE if name is None else self._resolve_value(node)
            if value is _UNRESOLVED_VALUE:
                settings.unresolved.append(setting)
                return
            assert name is not None  # noqa: S101 - a value was read only for an expression with a name
            settings.doubts.append((setting, name.id, name.lineno))
        settings.values[setting] = value

    def _default_args(self, node: ast.expr) -> _Settings:
        """Read default_args key by key."""
        settings = _Settings()
        table = evaluate(node, self.names)
        if table is None:
            return settings
        loose, loose_unresolved = self._resolve_mapping(node)
        settings.earlier = (loose, loose_unresolved)
        written: dict[str, ast.expr] = {}
        if isinstance(node, ast.Dict):
            for key, value_node in zip(node.keys, node.values, strict=True):
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    written[key.value] = value_node
        certain = (
            {key: value for key, value in table.values.items() if key not in table.doubtful}
            if isinstance(table, Table)
            else {}
        )
        complete = isinstance(table, Table) and not table.unread
        given = table.values if isinstance(table, Table) else {}
        for key in dict.fromkeys([*given, *loose, *loose_unresolved]):
            value = plain(certain[key]) if key in certain else UNKNOWN
            if value is not UNKNOWN:
                settings.values[key] = value
            elif key in certain or not complete:
                name = next(names_in(written.get(key, node), self.names), None)
                if name is None and key not in certain:
                    # Another part of the expression may replace it.
                    name = next(names_in(node, self.names), None)
                if key in loose and name is not None:
                    settings.values[key] = loose[key]
                    settings.doubts.append((key, name.id, name.lineno))
                elif key in loose or key in loose_unresolved:
                    settings.unresolved.append(key)
                else:
                    # Nothing was read from this part before, so it only counts as not read. Where
                    # the dict is incomplete, the lines of its unread parts are added below.
                    if complete:
                        settings.unread.add(node.lineno)
                    if name is not None:
                        settings.doubts.append(("default_args", name.id, name.lineno))
        if not complete:
            settings.unread.update(table.unread if isinstance(table, Table) else [node.lineno])
            name = next(names_in(node, self.names), None)
            # What was read of it may not be all, so a setting that it lacks is doubtful too.
            if loose and name is not None:
                settings.doubts.append(("default_args", name.id, name.lineno))
        return settings

    def _read_tags(self, settings: _Settings, node: ast.expr) -> tuple[str, ...]:
        """Return the tags of a DAG. Where not all can be read, those that certainly are in it."""
        value = evaluate(node, self.names)
        if value is None:
            return ()
        if isinstance(value, Items) and value.complete:
            return _strings(value.known)
        name = next(names_in(node, self.names), None)
        loose = self._resolve_value(node)
        if name is not None and isinstance(loose, list):
            settings.doubts.append(("tags", name.id, name.lineno))
            return _strings(cast(list[object], loose))
        settings.unresolved.append("tags")
        return _strings(value.known) if isinstance(value, Items) else ()

    def _read_start_date(
        self, settings: _Settings, node: ast.Call, unpacked: _Settings
    ) -> tuple[tuple[int, int, int] | None, bool | None]:
        """Return the day of a DAG's start_date and whether it has a timezone.

        The argument comes first, and None there does not fall back to default_args.
        """
        written = {keyword.arg: keyword.value for keyword in node.keywords if keyword.arg}
        if "start_date" in written:
            expression = written["start_date"]
            value = evaluate(expression, self.names)
            day, aware = _day_and_zone(value, from_default_args=False)
            if day is not None or value is None:
                return day, aware
            day, aware = datetime_parts(expression)
            name = next(names_in(expression, self.names), None)
            if day is not None and name is not None:
                settings.doubts.append(("start_date", name.id, name.lineno))
                return day, aware
        elif not unpacked.unread and "start_date" not in unpacked.hidden:
            table = evaluate(written["default_args"], self.names) if "default_args" in written else None
            if table is None:
                return None, None
            if isinstance(table, Table):
                if "start_date" not in table.values and not table.unread:
                    return None, None
                if "start_date" in table.values and "start_date" not in table.doubtful:
                    day, aware = _day_and_zone(table.values["start_date"], from_default_args=True)
                    if day is not None or table.values["start_date"] is None:
                        return day, aware
        settings.unresolved.append("start_date")
        return None, None

    def _resolve_dag_binding(self, node: ast.AST) -> int | None:
        """Return the concrete DagRecord line when the node names a known DAG variable."""
        if not isinstance(node, ast.Name):
            return None
        if (made := self._dag_instances.get(node.id)) is not None:
            return made.line
        for dag in self.model.dags:
            if dag.variable_name == node.id and not dag.decorated:
                return dag.line
        return None

    def _resolve_value(self, node: ast.AST) -> object:
        if isinstance(node, ast.Constant) and isinstance(node.value, (str, int, float, bool, type(None))):
            return node.value
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            resolved_items: list[object] = []
            for item in node.elts:
                value = self._resolve_value(item)
                if value is _UNRESOLVED_VALUE:
                    return _UNRESOLVED_VALUE
                resolved_items.append(value)
            return resolved_items
        if isinstance(node, ast.Dict):
            values: dict[str, object] = {}
            for key, value_node in zip(node.keys, node.values, strict=True):
                if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
                    return _UNRESOLVED_VALUE
                value = self._resolve_value(value_node)
                if value is _UNRESOLVED_VALUE:
                    return _UNRESOLVED_VALUE
                values[key.value] = value
            return values
        if isinstance(node, ast.Call) and _qualified_name(node.func) == "timedelta":
            units: dict[str, object] = {}
            for keyword in node.keywords:
                if not keyword.arg:
                    return _UNRESOLVED_VALUE
                value = self._resolve_value(keyword.value)
                if value is _UNRESOLVED_VALUE:
                    return _UNRESOLVED_VALUE
                units[keyword.arg] = value
            total = 0.0
            for unit, multiplier in (
                ("weeks", 604800),
                ("days", 86400),
                ("hours", 3600),
                ("minutes", 60),
                ("seconds", 1),
            ):
                value = units.get(unit, 0)
                if not isinstance(value, (int, float)) or isinstance(value, bool):
                    return _UNRESOLVED_VALUE
                total += float(value) * multiplier
            return total
        if isinstance(node, ast.Name):
            return self.model.assignments.get(node.id, _UNRESOLVED_VALUE)
        return _UNRESOLVED_VALUE

    def _resolve_mapping(self, node: ast.AST) -> tuple[dict[str, object], tuple[str, ...]]:
        value = self._resolve_value(node)
        if isinstance(value, dict):
            unresolved_keys = self.model.unresolved_assignments.get(node.id, ()) if isinstance(node, ast.Name) else ()
            return cast(dict[str, object], value), tuple(unresolved_keys)
        if isinstance(node, ast.Dict):
            resolved: dict[str, object] = {}
            unresolved: list[str] = []
            for key, value_node in zip(node.keys, node.values, strict=True):
                if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
                    continue
                value = self._resolve_value(value_node)
                if value is _UNRESOLVED_VALUE:
                    unresolved.append(key.value)
                else:
                    resolved[key.value] = value
            return resolved, tuple(unresolved)
        return {}, ()


def _called(decorator: ast.expr) -> ast.expr:
    return decorator.func if isinstance(decorator, ast.Call) else decorator


def _replaced(base: _Settings, over: _Settings, names: set[str]) -> _Settings:
    """Return the settings of ``base`` with those of ``over`` on top, as override() merges them."""
    merged = _Settings(
        values={name: value for name, value in base.values.items() if name not in names} | over.values,
        unresolved=[name for name in base.unresolved if name not in names] + over.unresolved,
        doubts=[doubt for doubt in base.doubts if doubt[0] not in names] + over.doubts,
        unread=base.unread | over.unread,
        unwritable=tuple(dict.fromkeys([*over.unwritable, *(name for name in base.unwritable if name not in names)])),
    )
    # A ** argument that cannot be read may replace anything that came before it.
    for setting, source, line in over.doubts:
        if setting == "**":
            merged.doubts += [(name, source, line) for name in merged.values if name not in names]
    return merged


def _given_by_dags(dags: Sequence[DagRecord]) -> frozenset[str]:
    """Return the task settings that any of these DAGs may give."""
    return frozenset(
        setting
        for dag in dags
        for setting in _TASK_SETTINGS
        if setting in dag.defaults
        or setting in dag.unresolved_defaults
        or dag.unread
        or dag.doubtful(setting)
        or dag.doubtful("default_args")
    )


def _given_by_group(table: Table) -> frozenset[str]:
    return _TASK_SETTINGS if table.unread else _TASK_SETTINGS & frozenset(table.values)


def _strings(value: object) -> tuple[str, ...]:
    return tuple(item for item in cast(list[object], value) if isinstance(item, str)) if isinstance(value, list) else ()


def _day_and_zone(value: object, from_default_args: bool) -> tuple[tuple[int, int, int] | None, bool | None]:
    if isinstance(value, Date):
        return value.day, value.aware
    if isinstance(value, str):
        parts = value.split("-")
        if len(parts) == 3 and all(part.strip().isdigit() for part in parts):
            # Airflow reads a string in default_args as UTC. It does not accept one as the argument itself.
            return (int(parts[0]), int(parts[1]), int(parts[2])), from_default_args
    return None, None


def _literal_value(node: ast.AST) -> object:
    if isinstance(node, ast.Constant) and isinstance(node.value, (str, int, float, bool, type(None))):
        return node.value
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return [_literal_value(item) for item in node.elts]
    if isinstance(node, ast.Dict):
        result: dict[str, object] = {}
        for key, value in zip(node.keys, node.values, strict=True):
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                result[key.value] = _literal_value(value)
        return result
    if isinstance(node, ast.Call) and _qualified_name(node.func) == "timedelta":
        units = {keyword.arg: _literal_value(keyword.value) for keyword in node.keywords if keyword.arg}
        total = 0.0
        for unit, multiplier in (
            ("weeks", 604800),
            ("days", 86400),
            ("hours", 3600),
            ("minutes", 60),
            ("seconds", 1),
        ):
            value = units.get(unit, 0)
            if not isinstance(value, (int, float)):
                return None
            total += float(value) * multiplier
        return total
    return None


_UNRESOLVED_VALUE = object()


def datetime_parts(node: ast.AST) -> tuple[tuple[int, int, int] | None, bool | None]:
    """Extract (year, month, day) and timezone-awareness from a date expression.

    Understands ``datetime(y, m, d)`` / ``pendulum.datetime(...)`` calls (with
    an optional tz keyword marking awareness) and ISO ``"YYYY-MM-DD"`` strings.
    """
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        parts = node.value.split("-")
        if len(parts) == 3 and all(part.strip().isdigit() for part in parts):
            return (int(parts[0]), int(parts[1]), int(parts[2])), False
        return None, None
    if not isinstance(node, ast.Call):
        return None, None
    components: list[int] = []
    for arg in node.args[:3]:
        value = _literal_value(arg)
        if not isinstance(value, int) or isinstance(value, bool):
            return None, None
        components.append(value)
    if len(components) < 3 or any(part < 0 for part in components):
        return None, None
    has_tz = any(keyword.arg in {"tz", "tzinfo"} for keyword in node.keywords)
    return (components[0], components[1], components[2]), has_tz


def analyze_source(source: SourceFile, cache: ParseCache | None = None) -> tuple[SourceModel | None, ParseIssue | None]:
    """Parse one file only; importing or executing repository code never occurs."""
    if cache is not None:
        cached = cache.get(source.content_hash)
        if cached is not None:
            cached.source = source
            return cached, None
    try:
        tree = ast.parse(source.content, filename=source.relative_path)
    except SyntaxError as exc:
        return None, ParseIssue(source.relative_path, exc.msg, exc.lineno, ParseIssueCode.INVALID_SOURCE)
    visitor = _ModelVisitor(source, Names(tree))
    visitor.visit(tree)
    model = visitor.model
    if cache is not None:
        cache.put(source.content_hash, model)
    return model, None


def unchecked_settings(model: SourceModel) -> Iterator[str]:
    """Say, for each DAG and task, which settings are not certain."""
    records = [(f"DAG at line {dag.line}", dag.doubts, dag.unread, dag.catchup_line, "", "") for dag in model.dags]
    for task in model.tasks:
        # Unlike a DAG's, these do not make the setting an ERROR.
        unresolved = [name for name in task.unresolved_defaults if name in _TASK_SETTINGS and name not in task.values]
        uncertain = sorted(task.uncertain - set(task.values))
        subject = f"task {task.task_id or task.qualified_name} at line {task.line}"
        records.append((subject, task.doubts, task.unread, None, ", ".join(unresolved), ", ".join(uncertain)))
    for subject, doubts, unread, catchup_line, unresolved, uncertain in records:
        reasons: list[str] = []
        if unresolved:
            reasons.append(f"{unresolved} in the default_args of the task or its task group cannot be read")
        if catchup_line is not None:
            reasons.append(f"catchup at line {catchup_line} cannot be read")
        doubts = tuple(doubt for doubt in doubts if doubt[0] in _CHECKED or doubt[0] in _CARRIERS)
        if doubts:
            settings = ", ".join(dict.fromkeys(_CARRIERS.get(setting, setting) for setting, _, _ in doubts))
            sources = ", ".join(dict.fromkeys(f"{name} (line {line})" for _, name, line in doubts))
            reasons.append(f"{settings} depends on {sources}, which may have another value when Airflow runs")
        if unread:
            where = ("line " if len(unread) == 1 else "lines ") + ", ".join(map(str, unread))
            reasons.append(f"part of the settings from {where} cannot be read")
        if uncertain:
            reasons.append(f"{uncertain} may be set by a DAG or task group it runs in")
        if reasons:
            yield f"check the {subject} by hand: " + "; ".join(reasons)


def iter_module_scope_calls(model: SourceModel) -> Iterator[CallRecord]:
    return (call for call in model.calls if call.module_scope)
