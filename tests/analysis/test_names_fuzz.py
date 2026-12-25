"""No setting that is claimed as certain differs from what the program really passes.

Small programs that bind, share and change names are generated from fixed seeds, run with stand-ins
for DAG and the operator, and compared with what the analysis says about them.
"""

import random
from pathlib import Path

from conformdag.analysis import DagRecord, SourceFile, TaskRecord, analyze_source

PROGRAMS = 400
# How often each program is run, with other branches taken.
RUNS = 4
# Answering "unknown" to everything must not pass.
MINIMUM_CLAIMS = 4000
KEYS = ("retries", "queue")
ABSENT = object()

PRELUDE = 'N = 2\nA = {"retries": 1}\nB = {"queue": "x"}\n'
STATEMENTS = (
    "N = 3",
    "N += 1",
    "if flag():\n    N = 4",
    "for item in items():\n    N = item",
    "A['retries'] = 5",
    "A.update({'queue': 'y'})",
    "B['retries'] = N",
    "B = {**A, 'retries': N}",
    "B = dict(A)",
    "B = A.copy()",
    "A = {'retries': N}",
    "B = A",
    "B = A\nB['retries'] = 6",
    "B = A\nB.update(queue='z')",
    "held = [A]\nheld[0]['retries'] = 7",
    "B.pop('retries', None)",
    "A |= {'retries': 8}",
    "A.setdefault('queue', 'w')",
    "if flag():\n    A['retries'] = 9",
    "if flag():\n    B = A\n    B['queue'] = 'v'",
    "def change():\n    A['retries'] = 10\nchange()",
    "def change():\n    A['retries'] = 15",
    "def change():\n    A.update(queue='u')\nif flag():\n    change()",
    "def change():\n    B.update(retries=11)\nchange()",
    "def change():\n    global N\n    N = 12\nchange()",
    "def change(args):\n    args['retries'] = 13\nchange(A)",
    "def change():\n    A = {}\n    A['retries'] = 14\nchange()",
)
USES = (
    "BashOperator(task_id='{n}', **A)",
    "BashOperator(task_id='{n}', default_args=B)",
    "BashOperator(task_id='{n}', retries=N)",
    "BashOperator(task_id='{n}', queue='q', default_args=A)",
    "DAG('{n}', default_args=A)",
    "DAG('{n}', default_args=B)",
)


def _program(seed: int) -> str:
    choose = random.Random(seed)  # noqa: S311 - reproducible test input
    lines = [choose.choice(STATEMENTS) for _ in range(choose.randint(0, 3))]
    lines += [choose.choice(USES) for _ in range(2)]
    lines += [choose.choice(STATEMENTS) for _ in range(choose.randint(0, 1))]
    lines += [choose.choice(USES)]
    numbered = [line.replace("{n}", f"u{number}") for number, line in enumerate(lines)]
    return PRELUDE + "\n".join(numbered) + "\n"


def _run(source: str, seed: int) -> list[tuple[str, dict[str, object]]]:
    """Return, for each call, the settings it really got."""
    chance = random.Random(seed)  # noqa: S311 - reproducible test input
    calls: list[tuple[str, dict[str, object]]] = []

    def operator(task_id: str, default_args: dict[str, object] | None = None, **arguments: object) -> None:
        calls.append((task_id, {**(default_args or {}), **arguments}))

    def dag(dag_id: str, default_args: dict[str, object]) -> None:
        calls.append((dag_id, dict(default_args)))

    scope: dict[str, object] = {
        "BashOperator": operator,
        "DAG": dag,
        "flag": lambda: chance.random() < 0.5,
        "items": lambda: range(chance.randint(0, 2)),
    }
    exec(source, scope)  # noqa: S102 - runs only the statements listed above
    return calls


def _claim(record: TaskRecord | DagRecord, key: str) -> tuple[bool, object]:
    """Return whether the analysis claims to know this setting, and the value it claims."""
    if record.doubtful(key):
        return False, None
    if isinstance(record, TaskRecord):
        if key in record.values:
            return True, record.values[key]
        defaults, unresolved = record.defaults or {}, (*record.unresolved_kwargs, *record.unresolved_defaults)
    else:
        defaults, unresolved = record.defaults, record.unresolved_defaults
    if key in unresolved:
        return False, None
    if key in defaults:
        return True, defaults[key]
    return (False, None) if record.unread else (True, ABSENT)


def _check(seed: int) -> tuple[int, list[str]]:
    source = _program(seed)
    model, issue = analyze_source(SourceFile(Path("fuzz.py"), "fuzz.py", source, "0" * 64))
    assert issue is None and model is not None
    lines = source.splitlines()
    records: dict[str, TaskRecord | DagRecord] = {}
    for record in (*model.tasks, *model.dags):
        records[lines[record.line - 1].split("'")[1]] = record
    claims = 0
    wrong: list[str] = []
    for run in range(RUNS):
        for name, settings in _run(source, seed * RUNS + run):
            for key in KEYS:
                claimed, value = _claim(records[name], key)
                if not claimed:
                    continue
                claims += 1
                real = settings.get(key, ABSENT)
                if value != real:
                    wrong.append(f"seed {seed}, {name}.{key}: claimed {value!r}, got {real!r}\n{source}")
    return claims, wrong


def test_no_certain_claim_is_wrong() -> None:
    results = [_check(seed) for seed in range(PROGRAMS)]

    wrong = sorted((problem for _, problems in results for problem in problems), key=len)
    assert not wrong, f"{len(wrong)} wrong claims, the shortest:\n{wrong[0]}"
    assert sum(claims for claims, _ in results) >= MINIMUM_CLAIMS
