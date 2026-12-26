"""Airflow-specific non-executing AST analysis."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Final, cast

from conformdag.analysis.cache import ParseCache
from conformdag.analysis.models import (
    CallRecord,
    ConstantAssignment,
    DagRecord,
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
        self._groups: list[Table] = []
        self._function_depth = 0
        self._with_dag_stack: list[tuple[str | None, int | None]] = []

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
            if item.optional_vars is not None:
                self.visit(item.optional_vars)
            if isinstance(group, Group):
                self._groups.append(group.defaults)
                if isinstance(item.optional_vars, ast.Name):
                    self.names.bind(item.optional_vars.id, group)
        for statement in node.body:
            self.visit(statement)
        del self._groups[groups:]
        for _ in entered:
            self._with_dag_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        groups = len(self._groups)
        self._enter_decorated_function(node)
        self._visit_scope(node)
        self._function_depth -= 1
        del self._groups[groups:]

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        groups = len(self._groups)
        self._enter_decorated_function(node)
        self._visit_scope(node)
        self._function_depth -= 1
        del self._groups[groups:]

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._visit_scope(node)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self._visit_scope(node)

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
        self.names.enter(node)
        for child in ast.iter_child_nodes(node):
            if child not in decorators:
                self.visit(child)
        self.names.leave()
        for decorator in decorators:
            self.visit(decorator)

    def visit_For(self, node: ast.For) -> None:
        if self._function_depth == 0:
            for nested in ast.walk(node):
                if isinstance(nested, ast.Call) and self._is_dag_call(nested):
                    self.model.dynamic_dag_lines.append(node.lineno)
                    break
        self.generic_visit(node)

    def _enter_decorated_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.names.held = True
        self._check_taskflow_decorator(node)
        self._function_depth += 1
        for decorator in node.decorator_list:
            if leaf_name(decorator) == "task_group":
                self._groups.append(self._group_defaults(cast(ast.Call, decorator)))
        self.names.held = False

    def _check_taskflow_decorator(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for decorator in node.decorator_list:
            target = decorator.func if isinstance(decorator, ast.Call) else decorator
            qualified_name = _qualified_name(target)
            if qualified_name is None:
                continue
            leaf = qualified_name.rsplit(".", 1)[-1]
            if leaf != "task":
                continue
            keywords = decorator.keywords if isinstance(decorator, ast.Call) else []
            settings = self._settings(keywords)
            task_id = settings.values.get("task_id")
            dag_name: str | None = None
            dag_line: int | None = None
            if self._with_dag_stack:
                dag_name, dag_line = self._with_dag_stack[-1]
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
            )
            self._add_task_defaults(record, keywords, settings.unread, node.lineno)
            self.model.tasks.append(record)

    def visit_Call(self, node: ast.Call) -> None:
        qualified_name = _qualified_name(node.func)
        self.model.calls.append(
            CallRecord(
                qualified_name or "<dynamic>",
                node.lineno,
                node.col_offset,
                self._function_depth == 0,
                uncertain=qualified_name is None,
            )
        )
        if qualified_name:
            if self._is_dag_call(node):
                self.model.dags.append(self._dag_record(node))
            elif qualified_name.rsplit(".", 1)[-1].endswith("Operator"):
                self.model.tasks.append(self._task_record(node, qualified_name))
        self.generic_visit(node)

    @staticmethod
    def _is_dag_call(node: ast.Call) -> bool:
        qualified_name = _qualified_name(node.func)
        return bool(qualified_name and qualified_name.rsplit(".", 1)[-1] == "DAG")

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
        for dag in self.model.dags:
            if dag.variable_name == node.id:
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
    records = [(f"DAG at line {dag.line}", dag.doubts, dag.unread, dag.catchup_line, "") for dag in model.dags]
    records += [
        (
            f"task {task.task_id or task.qualified_name} at line {task.line}",
            task.doubts,
            task.unread,
            None,
            # Unlike a DAG's, these do not make the setting an ERROR.
            ", ".join(name for name in task.unresolved_defaults if name in _TASK_SETTINGS and name not in task.values),
        )
        for task in model.tasks
    ]
    for subject, doubts, unread, catchup_line, unresolved in records:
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
        if reasons:
            yield f"check the {subject} by hand: " + "; ".join(reasons)


def iter_module_scope_calls(model: SourceModel) -> Iterator[CallRecord]:
    return (call for call in model.calls if call.module_scope)
