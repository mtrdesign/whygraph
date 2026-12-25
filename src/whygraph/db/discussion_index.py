"""The keyword index over pull request and issue text (plan 84, section 5.1).

``discussion_doc`` holds one row for each text part of a pull request or an
issue: its title, its description, every stored conversation comment, review
summary and review-thread comment. ``discussion_fts`` is an FTS5 table in
external-content mode over it, kept in step by three triggers, as
``commit_fts`` is over ``commit`` (:mod:`whygraph.db.search_index`).

Both tables are **derived data**: :func:`rebuild_discussion_docs` builds them
again from ``pull_request`` and ``issue``. The module imports no model class,
because a migration calls it and a later release can add columns to the
models that an older database does not have yet.

Three rules keep the index correct:

1. Never write ``discussion_doc`` with a conflict clause that swaps a row for
   a new one: such a write fires no delete trigger unless
   ``recursive_triggers`` is on. Delete the item's rows, then insert
   (:func:`replace_docs`).
2. A later migration that copies ``discussion_doc`` (``batch_alter_table``
   with a recreate) assigns new rowids and fires no trigger. It must drop the
   index first (:func:`drop_discussion_index`) and call
   :func:`rebuild_discussion_docs` after.
3. Every integrity check uses the ``rank=1`` form
   (:func:`discussion_index_ok`). The plain form checks structure only and
   passes on an index that points at the wrong rows.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Sequence
from typing import Any

from sqlalchemy.exc import DBAPIError

PARTS: tuple[str, ...] = ("title", "body", "comment", "review", "thread")
"""The values of ``discussion_doc.part``."""

DISCUSSION_FTS_STATEMENTS: tuple[str, ...] = (
    """CREATE VIRTUAL TABLE discussion_fts USING fts5(
  title, text,
  content='discussion_doc', content_rowid='id', tokenize='porter unicode61')""",
    """CREATE TRIGGER discussion_fts_ai AFTER INSERT ON discussion_doc BEGIN
  INSERT INTO discussion_fts(rowid, title, text)
  VALUES (NEW.id, NEW.title, NEW.text); END""",
    """CREATE TRIGGER discussion_fts_ad AFTER DELETE ON discussion_doc BEGIN
  INSERT INTO discussion_fts(discussion_fts, rowid, title, text)
  VALUES ('delete', OLD.id, OLD.title, OLD.text); END""",
    """CREATE TRIGGER discussion_fts_au AFTER UPDATE OF title, text ON discussion_doc BEGIN
  INSERT INTO discussion_fts(discussion_fts, rowid, title, text)
  VALUES ('delete', OLD.id, OLD.title, OLD.text);
  INSERT INTO discussion_fts(rowid, title, text)
  VALUES (NEW.id, NEW.title, NEW.text); END""",
)

DISCUSSION_FTS_TRIGGERS: tuple[str, ...] = (
    "discussion_fts_ai",
    "discussion_fts_ad",
    "discussion_fts_au",
)

_INTEGRITY_CHECK = (
    "INSERT INTO discussion_fts(discussion_fts, rank) VALUES('integrity-check', 1)"
)
_REBUILD = "INSERT INTO discussion_fts(discussion_fts) VALUES('rebuild')"

_DOC_COLUMNS = (
    "kind",
    "number",
    "part",
    "idx",
    "author",
    "created_at",
    "path",
    "title",
    "text",
)
_INSERT = (
    f"INSERT INTO discussion_doc ({', '.join(_DOC_COLUMNS)}) "
    f"VALUES ({', '.join('?' for _ in _DOC_COLUMNS)})"
)
_SELECT_ITEM = (
    f"SELECT {', '.join(_DOC_COLUMNS)} FROM discussion_doc "
    "WHERE kind = ? AND number = ? ORDER BY id"
)
_DELETE_ITEM = "DELETE FROM discussion_doc WHERE kind = ? AND number = ?"

_PR_COLUMNS = (
    "number",
    "title",
    "body",
    "author",
    "created_at",
    "comments",
    "review_summaries",
    "review_threads",
)
_ISSUE_COLUMNS = ("number", "title", "body", "author", "created_at", "comments")
_REBUILD_CHUNK = 500


# ---------------------------------------------------------------------------
# Stored columns to text parts (pure)
# ---------------------------------------------------------------------------


def _entries(stored: Any) -> list[dict]:
    """The dicts of a stored JSON list; ``[]`` for anything else."""
    if isinstance(stored, str):
        try:
            stored = json.loads(stored)
        except ValueError:
            return []
    if not isinstance(stored, list):
        return []
    return [entry for entry in stored if isinstance(entry, dict)]


def _text_of(entry: dict) -> str | None:
    """The entry's body when it is indexed: a human, visible, non-empty one."""
    if entry.get("bot") or entry.get("minimized"):
        return None
    body = entry.get("body")
    if not isinstance(body, str) or not body.strip():
        return None
    return body


def _doc(
    kind: str,
    number: int,
    part: str,
    idx: int,
    *,
    author: Any,
    created_at: Any,
    path: Any = None,
    title: str = "",
    text: str = "",
) -> dict:
    return {
        "kind": kind,
        "number": number,
        "part": part,
        "idx": idx,
        "author": author if isinstance(author, str) else None,
        "created_at": created_at if isinstance(created_at, str) else None,
        "path": path if isinstance(path, str) and path else None,
        "title": title,
        "text": text,
    }


def _head_docs(
    kind: str, number: int, title: Any, body: Any, author: Any, created_at: Any
) -> list[dict]:
    """The ``title`` row, and the ``body`` row of a non-empty description."""
    docs = [
        _doc(
            kind,
            number,
            "title",
            0,
            author=author,
            created_at=created_at,
            title=title if isinstance(title, str) else "",
        )
    ]
    if isinstance(body, str) and body.strip():
        docs.append(
            _doc(
                kind, number, "body", 0, author=author, created_at=created_at, text=body
            )
        )
    return docs


def _entry_docs(
    kind: str, number: int, part: str, stored: Any, time_key: str
) -> list[dict]:
    docs: list[dict] = []
    for entry in _entries(stored):
        text = _text_of(entry)
        if text is None:
            continue
        docs.append(
            _doc(
                kind,
                number,
                part,
                len(docs),
                author=entry.get("author"),
                created_at=entry.get(time_key),
                text=text,
            )
        )
    return docs


def pr_docs(
    *,
    number: int,
    title: Any,
    body: Any,
    author: Any,
    created_at: Any,
    comments: Any,
    review_summaries: Any,
    review_threads: Any,
) -> list[dict]:
    """The text parts of one pull request, as ``discussion_doc`` rows.

    Parameters
    ----------
    number : int
        The pull request's number.
    title, body, author, created_at
        The row's columns.
    comments, review_summaries, review_threads
        The row's JSON columns, as stored text (or as decoded lists). A
        column that is not a list of dicts gives no rows.

    Returns
    -------
    list of dict
        One ``title`` row always; a ``body`` row for a non-empty
        description; one ``comment``, ``review`` and ``thread`` row for each
        stored entry with a non-empty body that is neither ``bot`` nor
        ``minimized``. ``idx`` counts the rows of one part; for ``thread``
        it runs over all threads in stored order, and ``path`` is the
        thread's file. A review's ``created_at`` is its ``submitted_at``.
    """
    docs = _head_docs("pr", number, title, body, author, created_at)
    docs += _entry_docs("pr", number, "comment", comments, "created_at")
    docs += _entry_docs("pr", number, "review", review_summaries, "submitted_at")
    idx = 0
    for thread in _entries(review_threads):
        for entry in _entries(thread.get("comments")):
            text = _text_of(entry)
            if text is None:
                continue
            docs.append(
                _doc(
                    "pr",
                    number,
                    "thread",
                    idx,
                    author=entry.get("author"),
                    created_at=entry.get("created_at"),
                    path=thread.get("path"),
                    text=text,
                )
            )
            idx += 1
    return docs


def issue_docs(
    *,
    number: int,
    title: Any,
    body: Any,
    author: Any,
    created_at: Any,
    comments: Any,
) -> list[dict]:
    """The text parts of one issue, as ``discussion_doc`` rows.

    Parameters
    ----------
    number : int
        The issue's number.
    title, body, author, created_at
        The row's columns.
    comments
        The row's JSON column, as stored text (or as a decoded list).

    Returns
    -------
    list of dict
        One ``title`` row always, a ``body`` row for a non-empty
        description, and one ``comment`` row for each stored comment that
        :func:`pr_docs` would keep.
    """
    docs = _head_docs("issue", number, title, body, author, created_at)
    docs += _entry_docs("issue", number, "comment", comments, "created_at")
    return docs


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------


def _values(doc: dict) -> tuple:
    return tuple(doc[column] for column in _DOC_COLUMNS)


def replace_docs(session: Any, kind: str, number: int, docs: Sequence[dict]) -> bool:
    """Make ``docs`` the rows of one item; write nothing when they already are.

    Parameters
    ----------
    session
        A SQLAlchemy / SQLModel session. The statements run on its
        connection, inside its transaction.
    kind : str
        ``"pr"`` or ``"issue"``.
    number : int
        The item's number.
    docs : sequence of dict
        The rows :func:`pr_docs` or :func:`issue_docs` returned.

    Returns
    -------
    bool
        ``True`` when rows were written, ``False`` when the stored rows
        were equal. The triggers keep ``discussion_fts`` in step.

    Raises
    ------
    sqlalchemy.exc.DatabaseError
        When the table or the index is missing or damaged. The caller
        decides: the GitHub crawl goes on without the docs.
    """
    connection = session.connection()
    wanted = [_values(doc) for doc in docs]
    stored = [
        tuple(row)
        for row in connection.exec_driver_sql(_SELECT_ITEM, (kind, number)).all()
    ]
    if stored == wanted:
        return False
    connection.exec_driver_sql(_DELETE_ITEM, (kind, number))
    if wanted:
        connection.exec_driver_sql(_INSERT, wanted)
    return True


# ---------------------------------------------------------------------------
# The index: create, drop, check, rebuild
# ---------------------------------------------------------------------------


def create_discussion_index(connection: Any) -> None:
    """Create ``discussion_fts`` and its three triggers (no fill).

    Parameters
    ----------
    connection
        A DB-API connection or a SQLAlchemy connection.

    Notes
    -----
    SQLite commits each ``CREATE`` on its own, so an interrupted run leaves
    the table and the triggers behind. The function therefore drops them
    first (:func:`drop_discussion_index`): it can run again.
    """
    drop_discussion_index(connection)
    for statement in DISCUSSION_FTS_STATEMENTS:
        _run(connection, statement)


def drop_discussion_index(connection: Any) -> None:
    """Drop the three triggers, then ``discussion_fts``.

    Parameters
    ----------
    connection
        A DB-API connection or a SQLAlchemy connection.
    """
    for name in DISCUSSION_FTS_TRIGGERS:
        _run(connection, f"DROP TRIGGER IF EXISTS {name}")
    _run(connection, "DROP TABLE IF EXISTS discussion_fts")


def discussion_index_ok(connection: Any, *, full: bool) -> bool:
    """Whether the docs and the index are complete.

    Parameters
    ----------
    connection
        A DB-API connection or a SQLAlchemy connection.
    full : bool
        Also run the strong FTS integrity check. It reads every doc under
        the write lock, so quick scans pass ``False``.

    Returns
    -------
    bool
        ``False`` when ``discussion_fts`` is missing, when the number of
        items with docs differs from the number of ``pull_request`` plus
        ``issue`` rows (every item has a ``title`` row, so the two are
        equal when the docs are complete), when the integrity check fails
        (``full``), or when SQLite raises a database error.
    """
    try:
        if not _rows(
            connection,
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            ("discussion_fts",),
        ):
            return False
        ((with_docs,),) = _rows(
            connection,
            "SELECT count(*) FROM (SELECT DISTINCT kind, number FROM discussion_doc)",
        )
        ((items,),) = _rows(
            connection,
            "SELECT (SELECT count(*) FROM pull_request) + (SELECT count(*) FROM issue)",
        )
        if with_docs != items:
            return False
        if full:
            _run(connection, _INTEGRITY_CHECK)
    except (DBAPIError, sqlite3.DatabaseError):
        # SQLAlchemy wraps the driver's error; a raw connection raises it bare.
        return False
    return True


def rebuild_discussion_docs(connection: Any) -> None:
    """Build ``discussion_doc`` and ``discussion_fts`` again from the stored rows.

    Parameters
    ----------
    connection
        A DB-API connection or a SQLAlchemy connection. ``discussion_doc``,
        ``pull_request`` and ``issue`` must exist.

    Notes
    -----
    The order is the tested one: drop the triggers and ``discussion_fts``
    (so a damaged index cannot fail the next statements); empty
    ``discussion_doc``; fill it in chunks of 500 items, read with raw SQL
    and named columns; create ``discussion_fts`` and the triggers; rebuild
    the index. No trigger exists during the fill, so each row is indexed
    once.
    """
    drop_discussion_index(connection)
    _run(connection, "DELETE FROM discussion_doc")
    _fill(connection, "pull_request", _PR_COLUMNS, pr_docs)
    _fill(connection, "issue", _ISSUE_COLUMNS, issue_docs)
    for statement in DISCUSSION_FTS_STATEMENTS:
        _run(connection, statement)
    _run(connection, _REBUILD)


def _fill(connection: Any, table: str, columns: tuple[str, ...], build: Any) -> None:
    """Insert the docs of every row of ``table``, read in chunks by number."""
    select = (
        f"SELECT {', '.join(columns)} FROM {table} "
        f"WHERE number > ? ORDER BY number LIMIT {_REBUILD_CHUNK}"
    )
    after = -1
    while True:
        rows = _rows(connection, select, (after,))
        if not rows:
            return
        values: list[tuple] = []
        for row in rows:
            values.extend(_values(doc) for doc in build(**dict(zip(columns, row))))
        _run_many(connection, _INSERT, values)
        after = rows[-1][0]


def _run(connection: Any, sql: str) -> None:
    """Execute one statement on either connection kind."""
    if hasattr(connection, "exec_driver_sql"):
        connection.exec_driver_sql(sql)
    else:
        connection.execute(sql)


def _run_many(connection: Any, sql: str, values: Iterable[tuple]) -> None:
    """Execute one statement for each tuple of ``values``."""
    values = list(values)
    if not values:
        return
    if hasattr(connection, "exec_driver_sql"):
        connection.exec_driver_sql(sql, values)
    else:
        connection.executemany(sql, values)


def _rows(connection: Any, sql: str, params: tuple = ()) -> list[tuple]:
    """Fetch every row of one statement on either connection kind."""
    if hasattr(connection, "exec_driver_sql"):
        return [tuple(row) for row in connection.exec_driver_sql(sql, params).all()]
    return [tuple(row) for row in connection.execute(sql, params).fetchall()]
