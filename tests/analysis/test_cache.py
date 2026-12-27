"""Tests for direct parse-cache ownership and pickle compatibility."""

from __future__ import annotations

import pickle
import pickletools
from os import stat_result
from pathlib import Path

import pytest

from conformdag.analysis import cache as cache_module
from conformdag.analysis.airflow import analyze_source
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
)


def _source_file(source: str) -> SourceFile:
    return SourceFile(
        path=Path("dags/x.py"),
        relative_path="dags/x.py",
        content=source,
        content_hash="e" * 64,
    )


def _model(source: str = "value = 1\n") -> SourceModel:
    model, issue = analyze_source(_source_file(source))
    assert issue is None
    assert model is not None
    return model


def _cached_entry(cache: ParseCache, content_hash: str) -> Path:
    """Store a model and return the file it went to, after confirming the hit."""
    cache.put(content_hash, _model())
    assert cache.get(content_hash) is not None
    [entry] = cache.directory.iterdir()
    return entry


@pytest.mark.parametrize("payload", [b"", b"not a pickle"])
def test_damaged_entry_is_a_miss(tmp_path: Path, payload: bytes) -> None:
    cache = ParseCache(tmp_path / "cache")
    _cached_entry(cache, "abc").write_bytes(payload)

    assert cache.get("abc") is None


def test_entry_of_another_analysis_version_is_not_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = ParseCache(tmp_path / "cache")
    cache.put("abc", _model())
    assert cache.get("abc") is not None

    monkeypatch.setattr(cache_module, "ANALYSIS_VERSION", cache_module.ANALYSIS_VERSION + 1)

    assert cache.get("abc") is None


def test_entry_named_by_content_alone_is_not_found(tmp_path: Path) -> None:
    cache = ParseCache(tmp_path / "cache")
    entry = _cached_entry(cache, "abc")
    entry.rename(cache.directory / "abc.pkl")

    assert cache.get("abc") is None


def test_new_entries_keep_historical_pickle_module_path(tmp_path: Path) -> None:
    cache = ParseCache(tmp_path / "cache")
    cache.put("abc", _model())

    [entry] = cache.directory.iterdir()
    payload = entry.read_bytes()
    strings = [argument for _, argument, _ in pickletools.genops(payload) if isinstance(argument, str)]

    assert "conformdag.analysis" in strings
    assert "conformdag.analysis.models" not in strings


def test_legacy_analysis_pickle_entry_is_readable(tmp_path: Path) -> None:
    cache = ParseCache(tmp_path / "cache")
    model = _model("value = 2\n")
    entry = _cached_entry(cache, "legacy")
    cache_models = (
        ParseIssueCode,
        ValueState,
        SourceFile,
        ParseIssue,
        StaticValue,
        ImportRecord,
        CallRecord,
        DagRecord,
        DynamicDagLoop,
        TaskRecord,
        ConstantAssignment,
        SecretAssignment,
        SourceModel,
    )
    original_modules = {model_type: model_type.__module__ for model_type in cache_models}
    try:
        for model_type in cache_models:
            model_type.__module__ = "conformdag.analysis"
        payload = pickle.dumps(model)
    finally:
        for model_type, module_name in original_modules.items():
            model_type.__module__ = module_name
    entry.write_bytes(payload)

    cached = cache.get("legacy")

    assert isinstance(cached, SourceModel)
    assert cached.source.content == "value = 2\n"


def test_atomic_replace_failure_preserves_last_good_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = ParseCache(tmp_path / "cache")
    first = _model("value = 1\n")
    second = _model("value = 2\n")
    cache.put("abc", first)

    original_replace = Path.replace
    replacements: list[Path] = []

    def fail_replace(self: Path, target: Path) -> Path:
        replacements.append(self)
        raise OSError("simulated atomic replace failure")

    monkeypatch.setattr(Path, "replace", fail_replace)
    cache.put("abc", second)
    monkeypatch.setattr(Path, "replace", original_replace)

    cached = cache.get("abc")
    assert replacements
    assert cached is not None
    assert cached.source.content == "value = 1\n"
    assert not list(cache.directory.glob(".*.tmp"))


def test_prune_ignores_entries_removed_by_a_racing_writer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = ParseCache(tmp_path / "cache")
    model = _model()
    for index in range(499):
        cache.put(f"entry-{index}", model)

    original_stat = Path.stat

    def missing_stat(path: Path, *, follow_symlinks: bool = True) -> stat_result:
        if path.suffix == ".pkl":
            raise FileNotFoundError("entry disappeared during prune")
        return original_stat(path, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", missing_stat)
    cache.put("abc", model)

    assert cache.get("abc") is not None
