"""Identify the unique constraint behind a database integrity failure."""

from sqlalchemy.exc import IntegrityError


def violates_unique(exc: IntegrityError, *, constraint: str, sqlite_columns: str) -> bool:
    """Return whether ``exc`` is a violation of one unique constraint.

    PostgreSQL names the constraint in a diagnostic field. Its message is not
    read, because it can repeat stored values. SQLite gives no name: only its
    message lists the columns.
    """
    diagnostic = getattr(exc.orig, "diag", None)
    if diagnostic is not None:
        return diagnostic.constraint_name == constraint
    return str(exc.orig) == f"UNIQUE constraint failed: {sqlite_columns}"
