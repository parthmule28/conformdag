"""`scan` and `fix` on sources as they are stored, through the CLI, comparing bytes."""

import functools
import json
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner, Result

from conformdag.agent import PrClient
from conformdag.cli import app
from conformdag.fixing import engine as engine_module
from conformdag.fixing import run_fix
from conformdag.fixing.specs import EditSpan
from conformdag.models import RunIssue, ScanReport

BOM = b"\xef\xbb\xbf"

BODY = (
    '"""Daily extract."""',
    "",
    "from airflow.sdk import DAG",
    "from airflow.providers.standard.operators.python import PythonOperator",
    "",
    "",
    "def _extract():",
    "    return 1",
    "",
    "",
    'with DAG(dag_id="fidelity", schedule=None, default_args={"owner": "platform"}) as dag:',
    '    extract = PythonOperator(task_id="extract", python_callable=_extract, retries=9, retry_delay=99999)',
)
# `fix` adds the import below the last one and rewrites the two DAG lines.
ADDED_AT = 4
FIXED_BODY = (
    *BODY[:ADDED_AT],
    "from datetime import timedelta",
    *BODY[ADDED_AT:10],
    'with DAG(dag_id="fidelity", schedule=None, default_args={"owner": "platform"}, '
    'tags=["domain:analytics", "owner:platform"]) as dag:',
    '    extract = PythonOperator(task_id="extract", python_callable=_extract, retries=5, '
    "retry_delay=timedelta(seconds=3600))",
)
FINDINGS = {"AIR-DET-002", "AIR-DET-004", "AIR-DET-007"}


@dataclass(frozen=True)
class Stored:
    """One way of storing the same DAG."""

    header: tuple[str, ...] = ()
    ends: tuple[str, ...] = ("\n",)
    codec: str = "utf-8"
    bom: bool = False
    final_newline: bool = True
    # Text on an unchanged line inside the diff's context, and on a line the fix rewrites.
    returns: str = "1"
    dag_id: str = "fidelity"

    def _ends(self) -> list[str]:
        count = len(self.header) + len(BODY)
        ends = [self.ends[index % len(self.ends)] for index in range(count)]
        if not self.final_newline:
            ends[-1] = ""
        return ends

    def _bytes(self, lines: list[str], ends: list[str]) -> bytes:
        text = "".join(line + end for line, end in zip(lines, ends, strict=True))
        text = text.replace("return 1", f"return {self.returns}").replace('"fidelity"', f'"{self.dag_id}"')
        return (BOM if self.bom else b"") + text.encode(self.codec)

    @property
    def original(self) -> bytes:
        return self._bytes([*self.header, *BODY], self._ends())

    @property
    def expected(self) -> bytes:
        ends = self._ends()
        added = len(self.header) + ADDED_AT
        # The added line takes the end of the line above it.
        return self._bytes([*self.header, *FIXED_BODY], [*ends[:added], ends[added - 1], *ends[added:]])


STORED = {
    "lf": Stored(),
    "crlf": Stored(ends=("\r\n",)),
    "lone cr": Stored(ends=("\r",)),
    "mixed ends": Stored(ends=("\r\n", "\n")),
    "three kinds of end": Stored(ends=("\n", "\r", "\r\n")),
    "no final newline": Stored(final_newline=False),
    "crlf without a final newline": Stored(ends=("\r\n",), final_newline=False),
    "byte order mark": Stored(bom=True),
    "byte order mark and crlf": Stored(bom=True, ends=("\r\n",)),
    "latin-1": Stored(header=("# -*- coding: latin-1 -*-",), codec="latin-1", returns="'café'", dag_id="données"),
    "latin-1 and mixed ends": Stored(
        header=("# -*- coding: latin-1 -*-",), codec="latin-1", ends=("\r\n", "\n"), returns="'café'", dag_id="données"
    ),
    "cp1252 and crlf": Stored(
        header=("# coding: cp1252",), codec="cp1252", ends=("\r\n",), returns="'€'", dag_id="prix €"
    ),
    "form feed and vertical tab": Stored(header=("# a\x0bb", "\x0c")),
    "form feed and crlf": Stored(header=("\x0c",), ends=("\r\n",)),
    "other separators in a string": Stored(header=("X = 'a\x0cb\u2028c\x1cd\x85e'",)),
}


def _cases() -> list[object]:
    return [pytest.param(stored, id=name) for name, stored in STORED.items()]


def _repository(build_repository: Callable[[Path], Path], tmp_path: Path, sources: dict[str, bytes]) -> Path:
    root = build_repository(tmp_path / "repository")
    (root / "dags/violations.py").unlink()
    for name, data in sources.items():
        (root / "dags" / name).write_bytes(data)
    return root


def _cli(root: Path, *arguments: str) -> Result:
    return CliRunner().invoke(app, [*arguments, "--path", str(root)])


def _scan(root: Path) -> tuple[int, ScanReport]:
    result = _cli(root, "scan")
    return result.exit_code, ScanReport.model_validate(json.loads(result.stdout))


def _failing(report: ScanReport, path: str) -> set[str]:
    return {
        finding.policy_id
        for finding in report.findings
        if finding.status.value == "FAIL" and finding.location.file == Path(path)
    }


@pytest.fixture(autouse=True)
def isolated_git_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def _git(root: Path, *arguments: str, stdin: bytes | None = None) -> None:
    subprocess.run(["git", *arguments], cwd=root, input=stdin, check=True, capture_output=True)


@pytest.mark.parametrize("stored", _cases())
def test_scan_and_fix_change_only_the_reported_lines(
    build_repository: Callable[[Path], Path], tmp_path: Path, stored: Stored
) -> None:
    root = _repository(build_repository, tmp_path, {"dag.py": stored.original})
    dag = root / "dags/dag.py"
    compile(stored.original, "dag.py", "exec")

    code, report = _scan(root)

    assert (code, report.complete) == (1, True)
    assert _failing(report, "dags/dag.py") == FINDINGS

    result = _cli(root, "fix", "--apply")

    assert result.exit_code == 0, result.stderr
    assert "applied: dags/dag.py" in result.stderr
    assert dag.read_bytes() == stored.expected
    compile(dag.read_bytes(), "dag.py", "exec")

    again = _cli(root, "fix", "--apply")

    assert again.exit_code == 0, again.stderr
    assert "0 verified patch(es)" in again.stderr
    assert dag.read_bytes() == stored.expected


@pytest.mark.parametrize("stored", _cases())
def test_git_apply_of_the_shown_diff_writes_the_bytes_fix_writes(
    build_repository: Callable[[Path], Path], tmp_path: Path, stored: Stored
) -> None:
    root = _repository(build_repository, tmp_path, {"dag.py": stored.original})
    _git(root, "init", "-q")

    result = _cli(root, "fix")

    assert result.exit_code == 0, result.stderr
    assert (root / "dags/dag.py").read_bytes() == stored.original
    _git(root, "apply", "-", stdin=result.stdout_bytes)
    assert (root / "dags/dag.py").read_bytes() == stored.expected


def test_scan_reports_an_undecodable_file_and_scans_the_rest(
    build_repository: Callable[[Path], Path], tmp_path: Path
) -> None:
    good = Stored().original
    bad = b"NAME = 'caf\xe9'\n" + good
    root = _repository(build_repository, tmp_path, {"bad.py": bad, "good.py": good})

    code, report = _scan(root)

    assert (code, report.complete) == (3, False)
    assert [(issue.code, issue.path, issue.fatal) for issue in report.issues] == [
        ("INVALID_SOURCE", Path("dags/bad.py"), True)
    ]
    assert report.files_scanned == [Path("dags/good.py")]
    assert _failing(report, "dags/good.py") == FINDINGS

    # The other file is verified on its own.
    result = _cli(root, "fix", "--apply")

    assert result.exit_code == 0, result.stderr
    assert (root / "dags/good.py").read_bytes() == Stored().expected
    assert (root / "dags/bad.py").read_bytes() == bad


def test_a_residual_line_names_the_issue_without_quoting_the_file(
    build_repository: Callable[[Path], Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(build_repository, tmp_path, {"good.py": Stored().original})
    real_scan = engine_module.scan_repository

    def rescan(repository: Path, policy_pack: Path | None = None) -> ScanReport:
        report = real_scan(repository, policy_pack)
        if repository == root.resolve():
            return report
        issue = RunIssue(
            code="PARSE_ERROR", message="quarterly_numbers", phase="analysis", path=Path("dags/good.py"), fatal=True
        )
        return report.model_copy(update={"complete": False, "issues": [*report.issues, issue]})

    monkeypatch.setattr(engine_module, "scan_repository", rescan)

    result = _cli(root, "fix")

    assert (
        "residual: AIR-DET-004 dags/good.py:12 [retry-bounds] unresolved after 1 iteration(s): "
        "the patched file could not be scanned: PARSE_ERROR; make the change by hand\n"
    ) in result.stderr
    assert "quarterly_numbers" not in result.stderr


def test_columns_are_counted_in_bytes_as_the_parser_counts_them(
    build_repository: Callable[[Path], Path], tmp_path: Path
) -> None:
    source = (
        "from datetime import timedelta\n"
        "from airflow.sdk import DAG\n"
        "from airflow.providers.standard.operators.python import PythonOperator\n"
        "\n"
        'with DAG(dag_id="données", schedule=None, default_args={"owner": "platform"}, catchup=True ) as dag:\n'
        '    load = PythonOperator(task_id="chargé €", retries=9 ,)\n'
    )
    expected = source.replace("catchup=True ", 'catchup=False, tags=["domain:analytics", "owner:platform"] ').replace(
        "retries=9 ,", "retries=5 ,"
    )
    root = _repository(build_repository, tmp_path, {"dag.py": source.encode("utf-8")})

    result = _cli(root, "fix", "--apply")

    assert result.exit_code == 0, result.stderr
    assert (root / "dags/dag.py").read_bytes() == expected.encode("utf-8")


def test_a_proposed_move_takes_the_reported_line_below_a_form_feed(
    build_repository: Callable[[Path], Path], tmp_path: Path
) -> None:
    source = (
        b"import boto3\n"
        b"from airflow.sdk import DAG\n"
        b"\x0c\n"
        b"CLIENT = boto3.client('s3')\n"
        b"\n\n"
        b"def _fetch():\n"
        b"    return CLIENT\n"
    )
    root = _repository(build_repository, tmp_path, {"dag.py": source})

    result = _cli(root, "fix")

    assert "PROPOSED ONLY (never applied) AIR-DET-005 dags/dag.py" in result.stdout
    changed = [line for line in result.stdout.split("\n") if line.startswith(("-C", "+ "))]
    assert changed == ["-CLIENT = boto3.client('s3')", "+    CLIENT = boto3.client('s3')"]


def _change_after_the_scan(monkeypatch: pytest.MonkeyPatch, change: Callable[[], object]) -> None:
    """Edit the real file once the patched copy has been re-scanned, before anything is written."""
    real_scan = engine_module.scan_repository
    scans: list[Path] = []

    def scan(root: Path, policy_pack: Path | None = None) -> ScanReport:
        report = real_scan(root, policy_pack)
        scans.append(root)
        if len(scans) == 2:
            change()
        return report

    monkeypatch.setattr(engine_module, "scan_repository", scan)


def _append_a_line(data: bytes) -> bytes:
    return data + b"# saved meanwhile\n"


def _use_windows_line_ends(data: bytes) -> bytes:
    return data.replace(b"\n", b"\r\n")


def _add_a_byte_order_mark(data: bytes) -> bytes:
    return BOM + data


@pytest.mark.parametrize(
    "edit",
    [
        pytest.param(_append_a_line, id="edited"),
        pytest.param(_use_windows_line_ends, id="only the line ends changed"),
        pytest.param(_add_a_byte_order_mark, id="only a byte order mark added"),
    ],
)
def test_a_file_changed_since_the_scan_is_not_overwritten(
    build_repository: Callable[[Path], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    edit: Callable[[bytes], bytes],
) -> None:
    original = Stored().original
    root = _repository(build_repository, tmp_path, {"changed.py": original, "kept.py": original})
    changed = root / "dags/changed.py"
    _change_after_the_scan(monkeypatch, lambda: changed.write_bytes(edit(original)))

    result = _cli(root, "fix", "--apply")

    assert result.exit_code == 1, result.stderr
    assert changed.read_bytes() == edit(original)
    assert (root / "dags/kept.py").read_bytes() == Stored().expected
    assert "applied: dags/kept.py\n" in result.stderr
    assert (
        "residual: AIR-DET-004 dags/changed.py:12 [retry-bounds] unresolved after 1 iteration(s): "
        "the file changed on disk after the scan; it was not overwritten, so run fix again\n"
    ) in result.stderr
    assert "a/dags/changed.py" not in result.stdout


def test_a_refused_finding_is_listed_once_when_its_file_also_changed_on_disk(
    build_repository: Callable[[Path], Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = (
        b'from airflow import DAG\nTAGS = ["domain:data"]\n'
        b'dag = DAG("a", default_args={"owner": "platform"}, tags=TAGS, catchup=True)\n'
    )
    root = _repository(build_repository, tmp_path, {"dag.py": original})
    changed = root / "dags/dag.py"
    _change_after_the_scan(monkeypatch, lambda: changed.write_bytes(_append_a_line(original)))

    outcome = run_fix(root, apply=True)

    assert changed.read_bytes() == _append_a_line(original)
    assert [residual.policy_id for residual in outcome.residuals] == ["AIR-DET-002", "AIR-DET-008"]
    refused, unwritten = (residual.reason for residual in outcome.residuals)
    assert "tags is not a list literal" in refused
    assert "changed on disk" in unwritten


def test_a_file_removed_since_the_scan_is_not_created_again(
    build_repository: Callable[[Path], Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(build_repository, tmp_path, {"dag.py": Stored().original})
    _change_after_the_scan(monkeypatch, (root / "dags/dag.py").unlink)

    outcome = run_fix(root, apply=True)

    assert not (root / "dags/dag.py").exists()
    assert outcome.applied_files == [] and outcome.patches == []
    assert {residual.reason for residual in outcome.residuals} == {
        "the file changed on disk after the scan; it was not overwritten, so run fix again"
    }


@pytest.mark.parametrize(
    ("header", "codec", "reason"),
    [
        pytest.param(
            "# coding: latin-1",
            "latin-1",
            "the file's encoding (iso-8859-1) cannot represent 'д'",
            id="character outside the encoding",
        ),
        pytest.param(
            "# coding: raw_unicode_escape\n# \\u0041",
            "ascii",
            "does not write this file back byte for byte",
            id="codec that cannot write the file back",
        ),
    ],
)
def test_a_file_that_cannot_be_written_faithfully_is_refused_with_a_reason(
    build_repository: Callable[[Path], Path], tmp_path: Path, header: str, codec: str, reason: str
) -> None:
    refused = f"{header}\n".encode(codec) + Stored().original
    root = _repository(build_repository, tmp_path, {"refused.py": refused, "plain.py": Stored().original})
    pack = root / "policies/pack.yaml"
    pack.write_text(
        pack.read_text(encoding="utf-8").replace("domain: [data, analytics, platform]", "domain: ['дата']"),
        encoding="utf-8",
    )
    compile(refused, "refused.py", "exec")

    result = _cli(root, "fix", "--apply")

    assert result.exit_code == 1, result.stderr
    assert (root / "dags/refused.py").read_bytes() == refused
    assert "applied: dags/plain.py\n" in result.stderr
    residuals = [line for line in result.stderr.split("\n") if line.startswith("residual: ")]
    assert residuals and all(line.startswith("residual: AIR-DET-") for line in residuals)
    assert all(
        " dags/refused.py:" in line and line.endswith(f"{reason}; make the change by hand") for line in residuals
    )
    assert 'tags=["domain:дата", "owner:platform"]'.encode() in (root / "dags/plain.py").read_bytes()


COOKIE = (
    "#!/usr/bin/env python\n"
    "# coding: latin-1\n"
    "NAME = 'café'\n"
    'with DAG(dag_id="x", schedule=None, default_args={"owner": "platform"}, '
    'tags=["domain:data", "owner:platform"]) as dag:\n'
    '    task = PythonOperator(task_id="t", retry_delay=99999)\n'
).encode("latin-1")


def test_an_added_import_stays_below_the_coding_cookie(
    build_repository: Callable[[Path], Path], tmp_path: Path
) -> None:
    root = _repository(build_repository, tmp_path, {"dag.py": COOKIE})

    outcome = run_fix(root, apply=True)

    assert outcome.residuals == []
    assert (root / "dags/dag.py").read_bytes() == COOKIE.replace(
        b"NAME =", b"from datetime import timedelta\nNAME ="
    ).replace(b"99999", b"timedelta(seconds=3600)")


def test_an_import_that_would_push_the_coding_cookie_out_of_place_is_refused(
    build_repository: Callable[[Path], Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(build_repository, tmp_path, {"dag.py": COOKIE})

    def above_the_cookie(_source: str) -> EditSpan:
        return EditSpan(2, 0, 2, 0, "from datetime import timedelta\n")

    monkeypatch.setattr(engine_module, "timedelta_import_span", above_the_cookie)

    outcome = run_fix(root, apply=True)

    assert (root / "dags/dag.py").read_bytes() == COOKIE
    assert outcome.patches == []
    assert outcome.residuals and all("Python" in residual.reason for residual in outcome.residuals)


@dataclass(frozen=True)
class Checkout:
    """A committed DAG, how it sits in the work tree, and the settings that relate the two."""

    committed: Stored
    checked_out: Stored
    config: tuple[tuple[str, str], ...] = ()
    attributes: str = ""


AUTOCRLF = (("core.autocrlf", "true"),)
LF = Stored()
CRLF = Stored(ends=("\r\n",))
CHECKOUTS = {
    "lf": Checkout(LF, LF),
    "crlf committed": Checkout(CRLF, CRLF),
    "lf committed, crlf checked out by autocrlf": Checkout(LF, CRLF, AUTOCRLF),
    # `git add` keeps CRLF for a file that already has it, which `git hash-object` would not.
    "crlf committed, autocrlf": Checkout(CRLF, CRLF, AUTOCRLF),
    "lf committed, crlf checked out by attributes": Checkout(LF, CRLF, attributes="*.py text eol=crlf\n"),
    "mixed ends": Checkout(STORED["mixed ends"], STORED["mixed ends"]),
    "byte order mark": Checkout(STORED["byte order mark"], STORED["byte order mark"]),
    "byte order mark, autocrlf": Checkout(STORED["byte order mark"], STORED["byte order mark and crlf"], AUTOCRLF),
    "latin-1": Checkout(STORED["latin-1 and mixed ends"], STORED["latin-1 and mixed ends"]),
    "lf committed, latin-1 crlf checked out by autocrlf": Checkout(
        STORED["latin-1"],
        replace(STORED["latin-1"], ends=("\r\n",)),
        AUTOCRLF,
    ),
    "autocrlf input": Checkout(LF, CRLF, (("core.autocrlf", "input"),)),
    "attributes keep crlf": Checkout(CRLF, CRLF, AUTOCRLF, attributes="*.py -text\n"),
}


def _git_bytes(root: Path, *arguments: str) -> bytes:
    return subprocess.run(["git", *arguments], cwd=root, check=True, capture_output=True).stdout


def _push_checkout(root: Path, checkout: Checkout) -> Path:
    remote = root.parent / "remote.git"
    dag = root / "dags/dag.py"
    dag.write_bytes(checkout.committed.original)
    if checkout.attributes:
        (root / ".gitattributes").write_text(checkout.attributes, encoding="utf-8")
    _git(root, "init", "-q", "--bare", str(remote))
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "agent@example.com")
    _git(root, "config", "user.name", "ConformDAG Agent")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "baseline")
    _git(root, "remote", "add", "origin", str(remote))
    _git(root, "push", "-q", "origin", "HEAD:refs/heads/main")
    for key, value in checkout.config:
        _git(root, "config", key, value)
    dag.write_bytes(checkout.checked_out.original)
    return remote


def _open_pull_request(root: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Result, list[httpx.Request]]:
    calls: list[httpx.Request] = []

    def github(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(201, json={"html_url": "https://github.com/acme/repo/pull/1"})

    monkeypatch.setenv("CONFORMDAG_GITHUB_TOKEN", "test-token")
    monkeypatch.setenv("CONFORMDAG_GITHUB_REPO", "acme/repo")
    monkeypatch.setattr("conformdag.agent.PrClient", functools.partial(PrClient, transport=httpx.MockTransport(github)))
    return _cli(root, "agent", "run", "--open-pr", "--no-verifier"), calls


@pytest.mark.parametrize("checkout", [pytest.param(checkout, id=name) for name, checkout in CHECKOUTS.items()])
def test_agent_commits_what_git_add_would_commit_of_the_fixed_file(
    build_repository: Callable[[Path], Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, checkout: Checkout
) -> None:
    root = _repository(build_repository, tmp_path, {})
    remote = _push_checkout(root, checkout)
    _git(root, "diff", "--quiet", "HEAD")  # the work tree starts clean as git sees it

    result, calls = _open_pull_request(root, monkeypatch)

    assert result.exit_code == 0, result.stderr
    assert len(calls) == 1
    assert (root / "dags/dag.py").read_bytes() == checkout.checked_out.expected
    branch = json.loads(calls[0].content)["head"]
    assert _git_bytes(remote, "show", f"{branch}:dags/dag.py") == checkout.committed.expected
    assert _git_bytes(root, "status", "--porcelain", "--", "dags") == b""


@pytest.mark.parametrize(
    "checkout", [pytest.param(CHECKOUTS[name], id=name) for name in ("crlf committed, autocrlf", "latin-1")]
)
def test_agent_refuses_a_file_with_uncommitted_edits(
    build_repository: Callable[[Path], Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, checkout: Checkout
) -> None:
    root = _repository(build_repository, tmp_path, {})
    remote = _push_checkout(root, checkout)
    dag = root / "dags/dag.py"
    dag.write_bytes(dag.read_bytes() + b"# not committed\r\n")

    result, calls = _open_pull_request(root, monkeypatch)

    assert result.exit_code != 0
    assert "pre-existing uncommitted changes" in result.stderr
    assert calls == []
    assert _git_bytes(remote, "branch", "--list", "conformdag/*") == b""


def test_agent_follows_attributes_that_are_not_committed(
    build_repository: Callable[[Path], Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(build_repository, tmp_path, {})
    remote = _push_checkout(root, Checkout(LF, LF))
    (root / ".git/info").mkdir(exist_ok=True)
    (root / "dags/.gitattributes").write_text("*.py text\n", encoding="utf-8")
    (root / "dags/dag.py").write_bytes(CRLF.original)

    result, calls = _open_pull_request(root, monkeypatch)

    assert result.exit_code == 0, result.stderr
    branch = json.loads(calls[0].content)["head"]
    assert _git_bytes(remote, "show", f"{branch}:dags/dag.py") == LF.expected
