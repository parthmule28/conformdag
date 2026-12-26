"""A pulled copy and the messages of a pull hold no user name, password or query from the address."""

import base64
import functools
import re
import subprocess
import threading
import traceback
from collections.abc import Callable, Iterator, Mapping
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from shutil import copyfile, copytree
from types import SimpleNamespace
from typing import Any, cast

import pytest
from ruamel.yaml import YAML

from conformdag import packpull
from conformdag.packpull import PackPullError, PulledPack, pack_name_from_source, pull_pack

USER = "packuser"
PASSWORD = "s3cr3t-token-value"
WRONG = "wr0ng-token-value"
_LOGIN = "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()


@pytest.fixture(autouse=True)
def isolated_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep the developer's git settings, helpers and prompts out of these pulls; return the git config file."""
    config = tmp_path / "gitconfig"
    config.write_text("", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    for name in ("GIT_ASKPASS", "SSH_ASKPASS", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS", "GIT_TRACE"):
        monkeypatch.delenv(name, raising=False)
    return config


def _as_git_before_2_31(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make git read no settings from the environment, as releases before 2.31 do."""
    run = cast("Callable[..., subprocess.CompletedProcess[str]]", subprocess.run)

    def without_them(
        command: list[str], *, env: Mapping[str, str] | None = None, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        if env is not None:
            env = {name: value for name, value in env.items() if name != "GIT_CONFIG_COUNT"}
        return run(command, env=env, **kwargs)

    monkeypatch.setattr(packpull.subprocess, "run", without_them)


def _git(repository: Path, *arguments: str) -> str:
    completed = subprocess.run(["git", *arguments], cwd=repository, check=True, capture_output=True, text=True)
    return completed.stdout.strip()


def _pack_tree(root: Path) -> Path:
    (root / "policies").mkdir(parents=True)
    (root / "standards").mkdir()
    copyfile("policies/pack.yaml", root / "policies/pack.yaml")
    copyfile("standards/dag-authoring.md", root / "standards/dag-authoring.md")
    return root


class _LoginRequired(SimpleHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.headers.get("Authorization") != _LOGIN:
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="packs"')
            self.end_headers()
            return
        # git puts the path it asks for after a query in the address; the files are served without the query.
        self.path = re.sub(r"\?private_token=[^/&]*|&service=git-upload-pack", "", self.path)
        super().do_GET()

    def log_message(self, format: str, *args: Any) -> None:
        pass


@pytest.fixture
def server(tmp_path: Path) -> Iterator[str]:
    """Serve a pack repository over HTTP to ``USER`` with ``PASSWORD``; yield its address without a scheme."""
    source = _pack_tree(tmp_path / "source")
    _git(source, "init", "-q", "-b", "main")
    _git(source, "add", "-A")
    _git(source, "-c", "user.email=packer@example.com", "-c", "user.name=Pack CI", "commit", "-q", "-m", "org pack")
    served = tmp_path / "served"
    served.mkdir()
    _git(served, "clone", "-q", "--bare", str(source), "org.git")
    _git(served / "org.git", "update-server-info")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_LoginRequired, directory=str(served)))
    thread = threading.Thread(target=httpd.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        yield f"127.0.0.1:{httpd.server_port}/org.git"
    finally:
        httpd.shutdown()
        httpd.server_close()


def _holding(cache: Path, *words: str) -> list[str]:
    """Every file or link under the cache, git data included, that holds one of the words."""
    found: list[str] = []
    for path in cache.rglob("*"):
        content = str(path.readlink()).encode() if path.is_symlink() else path.read_bytes() if path.is_file() else b""
        if any(word.encode() in content or word in path.name for word in words):
            found.append(str(path.relative_to(cache)))
    return found


def _manifest_source(pulled: PulledPack) -> str:
    cached = pulled.path.parent.parent if pulled.path.parent.name == "policies" else pulled.path.parent
    text = (cached / ".conformdag-pull.yaml").read_text(encoding="utf-8")
    raw = cast("Mapping[str, object]", YAML(typ="safe").load(text))  # pyright: ignore[reportUnknownMemberType]
    return str(raw["source"])


@pytest.mark.parametrize("older_git", [False, True])
@pytest.mark.parametrize(
    ("login", "query"),
    [
        pytest.param(f"{USER}:{PASSWORD}@", "", id="login"),
        pytest.param(f"{USER}:{PASSWORD}@", f"?private_token={WRONG}", id="login-and-query"),
    ],
)
def test_a_pull_keeps_the_address_without_its_login_and_query(
    tmp_path: Path, server: str, monkeypatch: pytest.MonkeyPatch, login: str, query: str, older_git: bool
) -> None:
    if older_git:
        _as_git_before_2_31(monkeypatch)
    cache = tmp_path / "cache"

    pulled = pull_pack(f"http://{login}{server}{query}", cache_root=cache)

    assert pulled.path.is_file()
    assert pulled.source == f"http://{server}"
    assert _manifest_source(pulled) == f"http://{server}"
    assert _git(cache / "org", "config", "--get", "remote.origin.url") == f"http://{server}"
    assert _holding(cache, USER, PASSWORD, WRONG, "private_token") == []


def test_a_pull_from_the_stored_address_logs_in_the_way_git_does(
    tmp_path: Path, server: str, isolated_git: Path
) -> None:
    cache = tmp_path / "cache"
    first = pull_pack(f"http://{USER}:{PASSWORD}@{server}", cache_root=cache)

    with pytest.raises(PackPullError, match="terminal prompts disabled"):
        pull_pack(first.source, cache_root=cache)

    helper = f'!f() {{ test "$1" = get && echo username={USER} && echo password={PASSWORD}; }}; f'
    _git(tmp_path, "config", "--file", str(isolated_git), "credential.helper", helper)

    assert pull_pack(first.source, cache_root=cache).resolved_ref == first.resolved_ref


@pytest.mark.parametrize("layout", ["directory", "link"])
def test_the_next_pull_replaces_a_copy_that_holds_the_address_as_typed(
    tmp_path: Path, server: str, layout: str
) -> None:
    typed = f"http://{USER}:{PASSWORD}@{server}"
    cache = tmp_path / "cache"
    cache.mkdir()
    if layout == "directory":
        # What 1.0.0b1 did: clone into the entry itself, and fetch there on the next pull.
        _git(cache, "clone", "-q", typed, "org")
        _git(cache / "org", "fetch", "-q", "origin")
    else:
        pull_pack(typed, cache_root=cache)
        _git(cache / "org", "remote", "set-url", "origin", typed)
    (cache / "org/.conformdag-pull.yaml").write_text(f"source: {typed}\n", encoding="utf-8")
    assert _holding(cache, PASSWORD)

    pulled = pull_pack(typed, cache_root=cache)

    assert pulled.path.is_file()
    assert _holding(cache, USER, PASSWORD) == []
    assert len(list(cache.rglob("pack.yaml"))) == 1


@pytest.mark.parametrize(
    ("address", "hidden", "told"),
    [
        pytest.param(f"http://{USER}:{WRONG}@{{server}}", [USER, WRONG], "Authentication failed", id="wrong-password"),
        pytest.param(
            f"http://{USER}:{PASSWORD}@{{server}}.old?private_token={WRONG}",
            [USER, PASSWORD, WRONG, "private_token"],
            "not found",
            id="query",
        ),
        pytest.param(f"http://{WRONG}@{{server}}", [WRONG], "could not read Password", id="token-as-user"),
        pytest.param(
            f"http://{USER}:half@{WRONG}@127.0.0.1:1/org.git", [USER, WRONG], "unable to access", id="at-sign"
        ),
        pytest.param(
            f"http://{USER}:half/{WRONG}@127.0.0.1:1/org.git", [WRONG, "half"], "unable to access", id="slash"
        ),
        pytest.param(f"http://127.0.0.1:12/{WRONG}@unused.invalid/org.git", [WRONG], "unable to access", id="digits"),
    ],
)
def test_a_failed_pull_says_why_without_the_login(
    tmp_path: Path, server: str, address: str, hidden: list[str], told: str
) -> None:
    with pytest.raises(PackPullError) as failed:
        pull_pack(address.format(server=server), cache_root=tmp_path / "cache", name="org")

    message = str(failed.value)
    assert told in message
    assert [word for word in hidden if word in message] == []


@pytest.mark.parametrize("older_git", [False, True])
@pytest.mark.parametrize("trace", ["GIT_TRACE", "GIT_CURL_VERBOSE"])
@pytest.mark.parametrize(
    ("login", "query"),
    [
        (f"{USER}:{PASSWORD}@", ""),
        (f"{WRONG}@", ""),
        ("", f"?private_token={WRONG}"),
        (f"{USER}:{WRONG}!'{PASSWORD}@", ""),
    ],
    ids=["login", "token-as-user", "query", "password-git-quotes"],
)
def test_git_tracing_does_not_carry_the_login_into_the_message(
    tmp_path: Path,
    server: str,
    monkeypatch: pytest.MonkeyPatch,
    login: str,
    query: str,
    trace: str,
    older_git: bool,
) -> None:
    if older_git:
        _as_git_before_2_31(monkeypatch)
    monkeypatch.setenv(trace, "1")

    with pytest.raises(PackPullError) as failed:
        pull_pack(f"http://{login}{server}.old{query}", cache_root=tmp_path / "cache", name="org")

    message = str(failed.value)
    assert server.split("/")[0] in message
    assert [word for word in (USER, PASSWORD, WRONG) if word in message] == []


def test_an_ssh_password_is_left_out_of_what_git_prints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(command: list[str], **_kwargs: object) -> SimpleNamespace:
        if command[1] == "ls-remote":  # git before 2.31, so the clone is given the address as typed
            return SimpleNamespace(returncode=0, stdout=command[-1], stderr="")
        said = f"{USER}:{PASSWORD}@host.example: Permission denied (publickey)."
        return SimpleNamespace(returncode=128, stdout="", stderr=said)

    monkeypatch.setattr(packpull.subprocess, "run", refuse)

    with pytest.raises(PackPullError) as failed:
        pull_pack(f"ssh://{USER}:{PASSWORD}@host.example/org/repo.git", cache_root=tmp_path / "cache")

    assert str(failed.value) == f"git clone failed: {USER}:[REDACTED]@host.example: Permission denied (publickey)."


def test_a_timed_out_pull_keeps_the_login_out_of_the_traceback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def time_out(command: list[str], **_kwargs: object) -> SimpleNamespace:
        if command[1] == "ls-remote":  # git before 2.31: the clone names the address as typed
            return SimpleNamespace(returncode=0, stdout=command[-1], stderr="")
        raise subprocess.TimeoutExpired(command, timeout=120)

    monkeypatch.setattr(packpull.subprocess, "run", time_out)

    with pytest.raises(PackPullError) as failed:
        pull_pack(f"https://{USER}:{PASSWORD}@host.example/org/repo.git", cache_root=tmp_path / "cache")

    printed = "".join(traceback.format_exception(failed.value))
    assert "git clone timed out" in printed
    assert USER not in printed
    assert PASSWORD not in printed


def _recording_git(monkeypatch: pytest.MonkeyPatch, pack: Path) -> list[tuple[list[str], Mapping[str, str] | None]]:
    """Stand in for git 2.31 or later: a clone copies ``pack``; return each command with its environment."""
    calls: list[tuple[list[str], Mapping[str, str] | None]] = []

    def run(command: list[str], *, env: Mapping[str, str] | None = None, **_kwargs: object) -> SimpleNamespace:
        calls.append((command, env))
        stdout = "abc123"
        if command[1] == "ls-remote":
            assert env is not None
            rule = next(value for name, value in env.items() if name.startswith("GIT_CONFIG_KEY_") and "://" in value)
            stdout = rule.removeprefix("url.").removesuffix(".insteadOf")
        if command[1] == "clone":
            copytree(pack, command[-1], dirs_exist_ok=True)
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(packpull.subprocess, "run", run)
    return calls


@pytest.mark.parametrize(
    ("source", "stored"),
    [
        ("https://user:token@host.example/org/repo.git", "https://host.example/org/repo.git"),
        ("https://token@host.example/org/repo.git", "https://host.example/org/repo.git"),
        ("https://user:token@host.example:8443/org/repo.git/", "https://host.example:8443/org/repo.git/"),
        ("https://user:token@[::1]:8443/org/repo.git", "https://[::1]:8443/org/repo.git"),
        ("https://user:p%40ss@host.example/org/repo.git", "https://host.example/org/repo.git"),
        ("https://user:p@ss@host.example/org/repo.git", "https://host.example/org/repo.git"),
        ("https://user:pa?ss/word#@host.example/org/repo.git", "https://host.example/org/repo.git"),
        ("https://host.example/org/repo.git?access_token=token#part", "https://host.example/org/repo.git"),
        ("https://host.example?next=/org/token", "https://host.example"),
        ("HTTPS://user:token@host.example/org/repo.git", "HTTPS://host.example/org/repo.git"),
        ("helper::https://user:token@host.example/org/repo", "helper::https://host.example/org/repo"),
        ("ssh://git@host.example/org/repo.git", "ssh://git@host.example/org/repo.git"),
        ("ssh://git:token@host.example:22/org/repo.git", "ssh://git@host.example:22/org/repo.git"),
        ("git+ssh://git@host.example/org/repo", "git+ssh://git@host.example/org/repo"),
        ("git@host.example:org/repo.git", "git@host.example:org/repo.git"),
        ("https://host.example/org/repo@v1", "https://host.example/org/repo@v1"),
        ("https://host.example:8443/org/repo@v1", "https://host.example:8443/org/repo@v1"),
        ("file:///srv/a?b@c/repo.git", "file:///srv/a?b@c/repo.git"),
        ("/srv/a#b?c@d/repo", "/srv/a#b?c@d/repo"),
    ],
)
def test_what_is_stored_for_each_form_of_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, stored: str
) -> None:
    calls = _recording_git(monkeypatch, _pack_tree(tmp_path / "pack"))

    pulled = pull_pack(source, cache_root=tmp_path / "cache", name="org")

    assert pulled.source == stored
    assert _manifest_source(pulled) == stored
    command, environment = next(call for call in calls if call[0][1] == "clone")
    assert command[1:5] == ["clone", "--quiet", "--", stored]
    if stored == source:
        assert environment is None
    else:
        # Git records the address it is given and connects to the one an insteadOf rule puts in its place.
        assert environment is not None
        assert environment["GIT_CONFIG_KEY_0"] == f"url.{source}.insteadOf"
        assert environment["GIT_CONFIG_VALUE_0"] == stored


def test_a_login_in_the_address_leaves_the_git_settings_of_the_environment_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _recording_git(monkeypatch, _pack_tree(tmp_path / "pack"))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "safe.directory")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "*")

    pull_pack("https://token@host.example/org/repo.git", cache_root=tmp_path / "cache")

    environment = next(env for command, env in calls if command[1] == "clone")
    assert environment is not None
    assert environment["GIT_CONFIG_COUNT"] == "2"
    assert environment["GIT_CONFIG_KEY_0"] == "safe.directory"
    assert environment["GIT_CONFIG_KEY_1"] == "url.https://token@host.example/org/repo.git.insteadOf"


@pytest.mark.parametrize(
    "source",
    [
        "https://host.example/org/policies.git?private_token=abc",
        f"https://{USER}:{PASSWORD}@host.example/org/policies",
    ],
)
def test_the_cache_name_comes_from_the_stored_address(source: str) -> None:
    assert pack_name_from_source(source) == "policies"


def test_an_address_without_a_name_is_reported_without_the_login() -> None:
    with pytest.raises(PackPullError) as failed:
        pack_name_from_source(f"https://{USER}:{PASSWORD}@host.example/.git")

    assert str(failed.value) == "cannot derive a pack name from source: https://host.example/.git"


@pytest.mark.parametrize("older_git", [False, True])
@pytest.mark.parametrize("source", ["--no-such-option", "--no-such-option://user:token@host.example/org.git"])
def test_a_source_that_begins_with_a_dash_is_an_address_not_an_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, older_git: bool
) -> None:
    if older_git:
        _as_git_before_2_31(monkeypatch)

    with pytest.raises(PackPullError) as failed:
        pull_pack(source, cache_root=tmp_path / "cache", name="org")

    assert "unknown option" not in str(failed.value)
    assert "usage:" not in str(failed.value)
    assert "token" not in str(failed.value)
