"""Project configuration loading and environment resolution."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from conformdag.models import ProjectConfig
from conformdag.security.filesystem import PathOutsideRootError, resolve_inside

SEMANTIC_API_KEY_ENV = "CONFORMDAG_MODEL_API_KEY"


def load_project_config(path: Path = Path("conformdag.yaml")) -> ProjectConfig:
    """Load a project config, returning defaults when the file is absent.

    A linked file must lead to a place inside the directory it stands in.
    """
    if path.is_symlink():
        try:
            resolve_inside(path.parent, Path(path.name))
        except PathOutsideRootError:
            raise ValueError(f"{path.name} leads outside the repository") from None
    if not path.exists():
        return ProjectConfig()

    yaml = YAML(typ="safe")
    text = path.read_text(encoding="utf-8")
    try:
        raw: Any = yaml.load(text) or {}  # pyright: ignore[reportUnknownMemberType]
    # ValueError and KeyError come from explicit tags, such as `!!bool` on a word.
    except (YAMLError, ValueError, KeyError) as exc:
        mark = getattr(exc, "problem_mark", None)
        position = "" if mark is None else f", line {mark.line + 1}, column {mark.column + 1}"
        # The error text quotes values, aliases and tags from the file: keep neither it nor its traceback.
        raise ValueError(f"invalid YAML in {path.name}{position}") from None
    if not isinstance(raw, dict):
        raise ValueError("project configuration must be a YAML mapping")
    return ProjectConfig.model_validate(raw)


def semantic_api_key() -> str | None:
    """Read the semantic provider key. The variable name is fixed, so a project file cannot choose it."""
    return os.environ.get(SEMANTIC_API_KEY_ENV)
