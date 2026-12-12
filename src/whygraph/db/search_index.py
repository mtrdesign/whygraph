"""The keyword index over ``commit`` (plan 75, section 5.1).

``commit_fts`` is an FTS5 table in external-content mode: it holds no second
copy of the text, and three triggers keep it in step with ``commit``. The five
statements below are the whole of the DDL; the migration runs them through
:func:`create_commit_fts`.

Three rules keep the index correct:

1. A later migration that copies ``commit`` (``batch_alter_table`` with a
   recreate) assigns new rowids and fires no trigger. It must drop the index
   first (:func:`drop_commit_fts`), then recreate it with
   :func:`create_commit_fts`, which ends in a rebuild.
2. Never write ``commit`` with ``INSERT OR REPLACE`` or any REPLACE conflict
   clause: REPLACE fires no delete trigger unless ``recursive_triggers`` is on.
   Use ``ON CONFLICT DO UPDATE``, which fires the update trigger.
3. Every integrity check uses the ``rank=1`` form
   (:func:`commit_fts_ok`). The plain form checks structure only and passes on
   an index that points at the wrong rows.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from sqlalchemy.exc import DBAPIError

COMMIT_FTS_STATEMENTS: tuple[str, ...] = (
    """CREATE VIRTUAL TABLE commit_fts USING fts5(
  subject, body, llm_description,
  content='commit', content_rowid='rowid', tokenize='porter unicode61')""",
    """CREATE TRIGGER commit_fts_ai AFTER INSERT ON "commit" BEGIN
  INSERT INTO commit_fts(rowid, subject, body, llm_description)
  VALUES (NEW.rowid, NEW.subject, NEW.body, NEW.llm_description); END""",
    """CREATE TRIGGER commit_fts_ad AFTER DELETE ON "commit" BEGIN
  INSERT INTO commit_fts(commit_fts, rowid, subject, body, llm_description)
  VALUES ('delete', OLD.rowid, OLD.subject, OLD.body, OLD.llm_description); END""",
    """CREATE TRIGGER commit_fts_au AFTER UPDATE OF subject, body, llm_description ON "commit" BEGIN
  INSERT INTO commit_fts(commit_fts, rowid, subject, body, llm_description)
  VALUES ('delete', OLD.rowid, OLD.subject, OLD.body, OLD.llm_description);
  INSERT INTO commit_fts(rowid, subject, body, llm_description)
  VALUES (NEW.rowid, NEW.subject, NEW.body, NEW.llm_description); END""",
    "INSERT INTO commit_fts(commit_fts) VALUES('rebuild')",
)

COMMIT_FTS_TRIGGERS: tuple[str, ...] = (
    "commit_fts_ai",
    "commit_fts_ad",
    "commit_fts_au",
)

_INTEGRITY_CHECK = (
    "INSERT INTO commit_fts(commit_fts, rank) VALUES('integrity-check', 1)"
)
_REBUILD = "INSERT INTO commit_fts(commit_fts) VALUES('rebuild')"


def create_commit_fts(op: Any) -> None:
    """Create ``commit_fts``, its three triggers, and fill it.

    Parameters
    ----------
    op
        The Alembic ``op`` object; each statement is one ``op.execute`` call.

    Notes
    -----
    SQLite commits each ``CREATE`` on its own, so a migration that stops
    during the rebuild leaves the table and the triggers behind with the
    old revision. The function therefore drops them first
    (:func:`drop_commit_fts`): it can run again on such a database.
    """
    drop_commit_fts(op)
    for statement in COMMIT_FTS_STATEMENTS:
        op.execute(statement)


def drop_commit_fts(op: Any) -> None:
    """Drop the three triggers, then ``commit_fts``.

    Parameters
    ----------
    op
        The Alembic ``op`` object.
    """
    for name in COMMIT_FTS_TRIGGERS:
        op.execute(f"DROP TRIGGER IF EXISTS {name}")
    op.execute("DROP TABLE IF EXISTS commit_fts")


def commit_fts_ok(connection: Any) -> bool:
    """Run the strong integrity check on ``commit_fts``.

    Parameters
    ----------
    connection
        A DB-API connection or a SQLAlchemy connection.

    Returns
    -------
    bool
        ``True`` when the index matches ``commit``; ``False`` when SQLite
        raises a database error.
    """
    try:
        _run(connection, _INTEGRITY_CHECK)
    except (DBAPIError, sqlite3.DatabaseError):
        # SQLAlchemy wraps the driver's error; a raw connection raises it bare.
        return False
    return True


def rebuild_commit_fts(connection: Any) -> None:
    """Rebuild ``commit_fts`` from ``commit``.

    Parameters
    ----------
    connection
        A DB-API connection or a SQLAlchemy connection.
    """
    _run(connection, _REBUILD)


def _run(connection: Any, sql: str) -> None:
    """Execute one statement on either connection kind."""
    if hasattr(connection, "exec_driver_sql"):
        connection.exec_driver_sql(sql)
    else:
        connection.execute(sql)
