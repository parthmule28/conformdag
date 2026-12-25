"""What the parse cache refuses to return, and how it stays within its size limit."""

import os
import pickle
import tempfile
from pathlib import Path

import pytest

from conformdag.analysis.airflow import analyze_source
from conformdag.analysis.cache import ParseCache
from conformdag.analysis.models import SourceFile, SourceModel


def _model() -> SourceModel:
    content = "value = 1\n"
    model, issue = analyze_source(SourceFile(Path("dags/x.py"), "dags/x.py", content, "e" * 64))
    assert issue is None and model is not None
    return model


def _model_from_before_a_field_was_added() -> SourceModel:
    model = _model()
    del model.__dict__["unresolved_assignments"]
    return model


@pytest.mark.parametrize(
    "stored",
    [
        pytest.param({"imports": []}, id="another_type"),
        pytest.param(_model_from_before_a_field_was_added(), id="model_without_a_newer_field"),
    ],
)
def test_an_entry_that_is_not_a_current_source_model_is_a_miss(tmp_path: Path, stored: object) -> None:
    (tmp_path / "abc.pkl").write_bytes(pickle.dumps(stored))

    assert ParseCache(tmp_path).get("abc") is None


def _skip_sync(_descriptor: int) -> None:
    """Stand in for fsync so 500 writes stay fast."""


def test_the_cache_keeps_the_newest_entries_up_to_its_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "fsync", _skip_sync)
    cache = ParseCache(tmp_path, max_entries=3)
    undeletable = tmp_path / "undeletable.pkl"
    undeletable.mkdir()
    os.utime(undeletable, (495.5, 495.5))
    model = _model()

    for index in range(500):
        cache.put(f"entry-{index}", model)
        os.utime(tmp_path / f"entry-{index}.pkl", (index, index))

    assert sorted(entry.name for entry in tmp_path.iterdir()) == [
        "entry-497.pkl",
        "entry-498.pkl",
        "entry-499.pkl",
        "undeletable.pkl",
    ]


def test_a_cache_that_cannot_create_a_file_does_not_stop_the_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(tempfile, "NamedTemporaryFile", refuse)
    cache = ParseCache(tmp_path)

    cache.put("abc", _model())

    assert cache.get("abc") is None
