"""Where verdicts are kept, which server they belong to, and what happens when they cannot be kept."""

import json
import os
import pwd
import shutil
import threading
from collections.abc import Callable, Mapping
from functools import partial
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner, Result

from conformdag.agent import Verifier, VerifierRequest
from conformdag.agent.verifier import default_verdict_cache_path
from conformdag.cli import app
from conformdag.models import ScanReport
from conformdag.scan import scan_repository

APPROVAL = {"verdict": "approve", "reason_code": "no-semantic-change", "confidence": "high"}
_OLD_CACHE = Path(".conformdag/agent-verdict-cache.json")


def _answer(payload: Mapping[str, object], asked: list[httpx.Request] | None = None) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if asked is not None:
            asked.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(payload)}}]})

    return httpx.MockTransport(handler)


def _verifier(
    cache_path: Path | None,
    asked: list[httpx.Request] | None = None,
    url: str = "https://verifier.test/api",
    payload: Mapping[str, object] | None = None,
) -> Verifier:
    return Verifier(
        url,
        "key",
        VerifierRequest(model="verifier-model"),
        cache_path=cache_path,
        transport=_answer(payload or APPROVAL, asked),
    )


@pytest.fixture(name="report")
def report_fixture(tmp_path: Path, build_repository: Callable[[Path], Path]) -> ScanReport:
    repository = build_repository(tmp_path / "repo")
    return scan_repository(repository, repository / "policies/pack.yaml")


def _without_home(monkeypatch: pytest.MonkeyPatch) -> None:
    """Act as a user that has no home directory: ``HOME`` unset and no password entry."""

    def no_entry(uid: int) -> None:
        raise KeyError(uid)

    monkeypatch.delenv("HOME", raising=False)
    monkeypatch.setattr(pwd, "getpwuid", no_entry)


@pytest.mark.parametrize(
    ("xdg", "expected"),
    [
        pytest.param("{tmp}/cache", "{tmp}/cache/conformdag/agent-verdicts.json", id="xdg"),
        pytest.param(None, "{tmp}/home/.cache/conformdag/agent-verdicts.json", id="default"),
        pytest.param("", "{tmp}/home/.cache/conformdag/agent-verdicts.json", id="empty"),
        pytest.param("relative/cache", "{tmp}/home/.cache/conformdag/agent-verdicts.json", id="relative_is_ignored"),
    ],
)
def test_the_cache_is_the_users_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, xdg: str | None, expected: str
) -> None:
    monkeypatch.setenv("HOME", f"{tmp_path}/home")
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    if xdg is not None:
        monkeypatch.setenv("XDG_CACHE_HOME", xdg.format(tmp=tmp_path))

    assert default_verdict_cache_path() == Path(expected.format(tmp=tmp_path))


@pytest.mark.parametrize("home", ["unknown", "relative"])
def test_there_is_no_cache_without_a_home_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: str) -> None:
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    if home == "unknown":
        _without_home(monkeypatch)
    else:
        monkeypatch.setenv("HOME", "relative/home")

    assert default_verdict_cache_path() is None

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    assert default_verdict_cache_path() == tmp_path / "conformdag" / "agent-verdicts.json"


def _agent_run(root: Path, monkeypatch: pytest.MonkeyPatch, verdict: str, asked: list[httpx.Request]) -> Result:
    for name, value in (("AGENT_BASE_URL", "https://verifier.test/api"), ("AGENT_MODEL", "m"), ("MODEL_API_KEY", "k")):
        monkeypatch.setenv(f"CONFORMDAG_{name}", value)
    monkeypatch.delenv("CONFORMDAG_AGENT_API_KEY_ENV", raising=False)
    payload = {**APPROVAL, "verdict": verdict}
    monkeypatch.setattr("conformdag.agent.Verifier", partial(Verifier, transport=_answer(payload, asked)))
    return CliRunner().invoke(app, ["agent", "run", "--path", str(root)])


def test_agent_run_keeps_verdicts_with_the_user_and_not_in_the_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, build_repository: Callable[[Path], Path]
) -> None:
    first = build_repository(tmp_path / "first")
    second = shutil.copytree(first, tmp_path / "second")
    user_cache = tmp_path / "cache" / "conformdag" / "agent-verdicts.json"
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    asked: list[httpx.Request] = []

    result = _agent_run(first, monkeypatch, "approve", asked)

    assert result.exit_code == 0, result.stderr
    assert not (first / _OLD_CACHE).exists()
    [(key, stored)] = json.loads(user_cache.read_text(encoding="utf-8")).items()
    assert stored["verdict"] == "approve"

    # The old file in the repository is not read, even with a verdict under the same key.
    old_entries = json.dumps({key: {**APPROVAL, "verdict": "reject"}})
    (second / _OLD_CACHE).parent.mkdir(exist_ok=True)
    (second / _OLD_CACHE).write_text(old_entries, encoding="utf-8")
    user_cache.unlink()

    result = _agent_run(second, monkeypatch, "approve", asked)

    assert result.exit_code == 0, result.stderr
    assert "verifier: approve" in result.stderr
    assert len(asked) == 2
    assert list(json.loads(user_cache.read_text(encoding="utf-8"))) == [key]
    assert (second / _OLD_CACHE).read_text(encoding="utf-8") == old_entries


def test_agent_run_works_without_a_home_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, build_repository: Callable[[Path], Path]
) -> None:
    root = build_repository(tmp_path / "repo")
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    _without_home(monkeypatch)
    monkeypatch.chdir(tmp_path)

    result = _agent_run(root, monkeypatch, "approve", [])

    assert result.exit_code == 0, result.stderr
    assert "verifier: approve" in result.stderr
    assert not list(tmp_path.rglob("agent-verdict*.json"))


def _files(directory: Path) -> list[str]:
    return sorted(item.name for item in directory.iterdir())


def test_the_cache_is_readable_by_its_owner_alone(tmp_path: Path, report: ScanReport) -> None:
    cache_path = tmp_path / "cache" / "conformdag" / "agent-verdicts.json"
    previous = os.umask(0)
    try:
        _verifier(cache_path).verify("first diff", report, report)
        assert cache_path.stat().st_mode & 0o777 == 0o600
        assert cache_path.parent.stat().st_mode & 0o777 == 0o700

        cache_path.chmod(0o644)
        _verifier(cache_path).verify("second diff", report, report)

        assert cache_path.stat().st_mode & 0o777 == 0o600
    finally:
        os.umask(previous)


def test_a_verdict_replaces_the_cache_file_and_does_not_edit_it(tmp_path: Path, report: ScanReport) -> None:
    cache_path = tmp_path / "cache" / "agent-verdicts.json"
    _verifier(cache_path).verify("first diff", report, report)
    before = cache_path.read_bytes()

    with cache_path.open("rb") as old:
        _verifier(cache_path).verify("second diff", report, report)
        # Someone who was reading the file still reads a whole one.
        assert old.read() == before

    assert len(json.loads(cache_path.read_text(encoding="utf-8"))) == 2
    assert _files(cache_path.parent) == ["agent-verdicts.json"]


def test_a_failed_write_leaves_the_cache_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, report: ScanReport
) -> None:
    cache_path = tmp_path / "cache" / "agent-verdicts.json"
    _verifier(cache_path).verify("first diff", report, report)
    before = cache_path.read_bytes()

    def disk_full(source: Path, target: Path) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Path, "replace", disk_full)

    verdict = _verifier(cache_path).verify("second diff", report, report)

    assert verdict.verdict == "approve"
    assert cache_path.read_bytes() == before
    assert _files(cache_path.parent) == ["agent-verdicts.json"]


@pytest.mark.parametrize("obstacle", ["a file in the way", "a directory in the way", "a name that is too long"])
def test_a_cache_that_cannot_be_used_is_done_without(tmp_path: Path, report: ScanReport, obstacle: str) -> None:
    cache_path = tmp_path / "cache" / "agent-verdicts.json"
    if obstacle == "a file in the way":
        cache_path.parent.write_text("", encoding="utf-8")
    elif obstacle == "a directory in the way":
        cache_path.mkdir(parents=True)
    else:
        cache_path = tmp_path / ("n" * 300) / "agent-verdicts.json"
    asked: list[httpx.Request] = []
    verifier = _verifier(cache_path, asked)

    verdicts = [verifier.verify("diff", report, report).verdict for _ in range(2)]

    assert verdicts == ["approve", "approve"]
    assert len(asked) == 2


def test_runs_at_the_same_time_leave_a_whole_cache_file(tmp_path: Path, report: ScanReport) -> None:
    cache_path = tmp_path / "cache" / "agent-verdicts.json"
    # A long verdict makes the file big enough that a write can be seen half done.
    long_answer: dict[str, object] = {**APPROVAL, "reasons": ["word " * 400] * 5}
    _verifier(cache_path, payload=long_answer).verify("start", report, report)
    unreadable: list[str] = []
    done = threading.Event()

    def read_again_and_again() -> None:
        # The pause lets the writers run: a loop without one holds the interpreter lock.
        while not done.wait(0.001):
            try:
                json.loads(cache_path.read_text(encoding="utf-8"))
            except ValueError as exc:
                unreadable.append(str(exc))

    def run(number: int) -> None:
        verifier = _verifier(cache_path, payload=long_answer)
        for index in range(10):
            verifier.verify(f"diff {number} {index}", report, report)

    reader = threading.Thread(target=read_again_and_again)
    writers = [threading.Thread(target=run, args=(number,)) for number in range(4)]
    reader.start()
    for thread in writers:
        thread.start()
    for thread in writers:
        thread.join()
    done.set()
    reader.join()

    assert unreadable == []
    assert isinstance(json.loads(cache_path.read_text(encoding="utf-8")), dict)
    assert _files(cache_path.parent) == ["agent-verdicts.json"]


@pytest.mark.parametrize(
    ("first", "second", "requests"),
    [
        pytest.param("https://verifier.test/v1", "https://other.test/v1", 2, id="host"),
        pytest.param("https://verifier.test/v1", "http://verifier.test/v1", 2, id="scheme"),
        pytest.param("https://verifier.test/v1", "https://verifier.test:8443/v1", 2, id="port"),
        pytest.param("https://verifier.test/v1", "https://verifier.test/v2", 2, id="path"),
        pytest.param("https://verifier.test/a%2Fb", "https://verifier.test/a/b", 2, id="encoded_slash"),
        pytest.param("https://verifier.test:443/v1/", "https://VERIFIER.test/v1", 1, id="written_differently"),
        pytest.param("https://verifier.test/v1", "https://user:pw@verifier.test/v1?k=1", 1, id="user_and_query"),
    ],
)
def test_a_verdict_belongs_to_the_server_that_gave_it(
    tmp_path: Path, report: ScanReport, first: str, second: str, requests: int
) -> None:
    cache_path = tmp_path / "agent-verdicts.json"
    asked: list[httpx.Request] = []

    for url in (first, second):
        _verifier(cache_path, asked, url=url).verify("diff", report, report)

    assert len(asked) == requests
