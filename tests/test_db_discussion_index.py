"""The discussion docs and their keyword index (plan 84, section 5.1)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Iterator

import pytest
from alembic import command
from sqlmodel import Session

from whygraph import core
from whygraph.core.config import Config
from whygraph.db import engine as db_engine
from whygraph.db.bootstrap import alembic_config
from whygraph.db.discussion_index import (
    DISCUSSION_FTS_TRIGGERS,
    discussion_index_ok,
    issue_docs,
    pr_docs,
    rebuild_discussion_docs,
    replace_docs,
)

PARENT = "b7e2a94c1d58"
REVISION = "e2a6c4f91b37"
_SRC = Path(__file__).resolve().parents[1] / "src" / "whygraph"


@pytest.fixture(autouse=True)
def _db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    db_path = tmp_path / "whygraph.db"
    monkeypatch.setattr(core, "_config", Config(whygraph_db=db_path))
    db_engine._reset_engine()
    try:
        yield db_path
    finally:
        db_engine._reset_engine()
        core._reset_config()


def _comment(body: str, author: str = "ann", at: str = "2026-01-02", **more) -> dict:
    return {"author": author, "body": body, "created_at": at, **more}


def _insert_pr(conn: sqlite3.Connection, number: int, **columns) -> None:
    row = {
        "number": number,
        "title": f"PR {number}",
        "body": None,
        "state": "open",
        "created_at": "2026-01-01",
        "updated_at": "2026-01-03",
        "head_sha": "h",
        "base_ref": "main",
        "author": "ann",
        "html_url": "u",
        "labels": "[]",
        "fetched_at": "x",
    } | columns
    names = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    conn.execute(
        f"INSERT INTO pull_request ({names}) VALUES ({marks})", tuple(row.values())
    )


def _insert_issue(conn: sqlite3.Connection, number: int, **columns) -> None:
    row = {
        "number": number,
        "title": f"Issue {number}",
        "body": None,
        "state": "open",
        "created_at": "2026-01-01",
        "updated_at": "2026-01-03",
        "author": "bob",
        "html_url": "u",
        "labels": "[]",
        "fetched_at": "x",
    } | columns
    names = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    conn.execute(f"INSERT INTO issue ({names}) VALUES ({marks})", tuple(row.values()))


def _match(conn: sqlite3.Connection, word: str) -> list[tuple[str, int, str]]:
    rows = conn.execute(
        "SELECT d.kind, d.number, d.part FROM discussion_fts "
        "JOIN discussion_doc d ON d.id = discussion_fts.rowid "
        "WHERE discussion_fts MATCH ? ORDER BY d.kind, d.number, d.id",
        (f'"{word}"',),
    ).fetchall()
    return [tuple(r) for r in rows]


def _seed(conn: sqlite3.Connection) -> None:
    _insert_pr(
        conn,
        1,
        title="Add the alpha cache",
        body="Describes bravo.",
        comments=json.dumps([_comment("charlie in a comment")]),
        review_summaries=json.dumps(
            [
                {
                    "author": "rev",
                    "state": "APPROVED",
                    "body": "delta review",
                    "submitted_at": "2026-01-04",
                }
            ]
        ),
        review_threads=json.dumps(
            [
                {
                    "path": "src/a.py",
                    "comments": [_comment("echo thread", bot=False, minimized=False)],
                }
            ]
        ),
    )
    _insert_pr(conn, 2, title="Untouched")
    _insert_issue(
        conn,
        7,
        title="foxtrot breaks",
        body="golf details",
        comments=json.dumps([_comment("hotel reply")]),
    )


@pytest.fixture
def migrated(_db: Path) -> Iterator[sqlite3.Connection]:
    """A database upgraded from the parent revision with rows already stored."""
    command.upgrade(alembic_config(), PARENT)
    db_engine._reset_engine()
    conn = sqlite3.connect(_db)
    _seed(conn)
    conn.commit()
    conn.close()
    command.upgrade(alembic_config(), "head")
    db_engine._reset_engine()
    conn = sqlite3.connect(_db)
    try:
        yield conn
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# pr_docs / issue_docs
# ---------------------------------------------------------------------------


def _pr(**columns) -> list[dict]:
    row = {
        "number": 5,
        "title": "T",
        "body": None,
        "author": "ann",
        "created_at": "2026-01-01",
        "comments": "[]",
        "review_summaries": "[]",
        "review_threads": "[]",
    } | columns
    return pr_docs(**row)


def test_an_item_always_has_one_title_row() -> None:
    docs = _pr(title="")
    assert [(d["part"], d["title"], d["text"]) for d in docs] == [("title", "", "")]
    assert docs[0] | {"title": ""} == {
        "kind": "pr",
        "number": 5,
        "part": "title",
        "idx": 0,
        "author": "ann",
        "created_at": "2026-01-01",
        "path": None,
        "title": "",
        "text": "",
    }


def test_a_body_row_only_for_a_non_empty_description() -> None:
    assert [d["part"] for d in _pr(body="  \n ")] == ["title"]
    docs = _pr(body="why")
    assert [(d["part"], d["title"], d["text"]) for d in docs] == [
        ("title", "T", ""),
        ("body", "", "why"),
    ]


def test_one_row_for_each_stored_entry() -> None:
    docs = _pr(
        comments=json.dumps([_comment("c0"), _comment("c1", author="bob")]),
        review_summaries=json.dumps(
            [{"author": "rev", "body": "r0", "submitted_at": "2026-02-02"}]
        ),
        review_threads=json.dumps(
            [
                {"path": "a.py", "comments": [_comment("t0"), _comment("t1")]},
                {"path": "b.py", "comments": [_comment("t2")]},
            ]
        ),
    )
    by_part = [(d["part"], d["idx"], d["text"], d["path"]) for d in docs[1:]]
    assert by_part == [
        ("comment", 0, "c0", None),
        ("comment", 1, "c1", None),
        ("review", 0, "r0", None),
        ("thread", 0, "t0", "a.py"),
        ("thread", 1, "t1", "a.py"),
        ("thread", 2, "t2", "b.py"),  # idx runs flat over the threads
    ]
    review = next(d for d in docs if d["part"] == "review")
    assert (review["author"], review["created_at"]) == ("rev", "2026-02-02")
    assert docs[2]["author"] == "bob"


def test_bot_minimized_and_empty_entries_are_left_out() -> None:
    docs = _pr(
        comments=json.dumps(
            [_comment("kept"), _comment("  "), _comment("hidden", minimized=True)]
        ),
        review_threads=json.dumps(
            [
                {
                    "path": "a.py",
                    "comments": [
                        _comment("bot opener", bot=True, minimized=False),
                        _comment("human reply"),
                    ],
                }
            ]
        ),
    )
    assert [(d["part"], d["idx"], d["text"]) for d in docs[1:]] == [
        ("comment", 0, "kept"),
        ("thread", 0, "human reply"),
    ]


@pytest.mark.parametrize("bad", ["not json", "{}", '"text"', "[1, null]", None, "[[]]"])
def test_a_malformed_column_gives_only_the_title_row(bad: object) -> None:
    docs = _pr(comments=bad, review_summaries=bad, review_threads=bad)
    assert [d["part"] for d in docs] == ["title"]


def test_issue_docs() -> None:
    docs = issue_docs(
        number=9,
        title="I",
        body="b",
        author="bob",
        created_at="2026-01-01",
        comments=[_comment("c0")],  # a decoded list is accepted too
    )
    assert [(d["kind"], d["number"], d["part"]) for d in docs] == [
        ("issue", 9, "title"),
        ("issue", 9, "body"),
        ("issue", 9, "comment"),
    ]


# ---------------------------------------------------------------------------
# The migration
# ---------------------------------------------------------------------------


def test_the_migration_fills_docs_from_stored_rows(
    migrated: sqlite3.Connection,
) -> None:
    assert discussion_index_ok(migrated, full=True)
    migrated.rollback()
    names = {
        r[0]
        for r in migrated.execute("SELECT name FROM sqlite_master WHERE type='trigger'")
    }
    assert set(DISCUSSION_FTS_TRIGGERS) <= names
    assert _match(migrated, "alpha") == [("pr", 1, "title")]
    assert _match(migrated, "bravo") == [("pr", 1, "body")]
    assert _match(migrated, "charlie") == [("pr", 1, "comment")]
    assert _match(migrated, "delta") == [("pr", 1, "review")]
    assert _match(migrated, "echo") == [("pr", 1, "thread")]
    assert _match(migrated, "foxtrot") == [("issue", 7, "title")]
    assert _match(migrated, "golf") == [("issue", 7, "body")]
    assert _match(migrated, "hotel") == [("issue", 7, "comment")]
    path = migrated.execute(
        "SELECT path FROM discussion_doc WHERE part = 'thread'"
    ).fetchone()
    assert path == ("src/a.py",)
    # Every item has a title row, also the PR with no text at all.
    assert migrated.execute(
        "SELECT count(*) FROM discussion_doc WHERE part = 'title'"
    ).fetchone() == (3,)


def test_the_migration_needs_no_model_column(_db: Path) -> None:
    """A later release adds model columns the tables of this revision lack."""
    for name in (
        "discussion_index.py",
        f"migrations/versions/{REVISION}_add_discussion_index.py",
    ):
        source = (_SRC / "db" / name).read_text()
        assert "whygraph.db.models" not in source and "from .models" not in source

    command.upgrade(alembic_config(), PARENT)
    db_engine._reset_engine()
    conn = sqlite3.connect(_db)
    _seed(conn)
    # The shape of an older database: a column of the model is not there.
    conn.execute("ALTER TABLE pull_request DROP COLUMN author_trusted")
    conn.commit()
    conn.close()
    command.upgrade(alembic_config(), REVISION)
    db_engine._reset_engine()
    conn = sqlite3.connect(_db)
    try:
        assert _match(conn, "echo") == [("pr", 1, "thread")]
    finally:
        conn.close()


def test_an_interrupted_migration_can_run_again(_db: Path) -> None:
    command.upgrade(alembic_config(), PARENT)
    db_engine._reset_engine()
    conn = sqlite3.connect(_db)
    _seed(conn)
    # What a run that stopped during the fill leaves: the table with some
    # rows, an index, and the old revision.
    conn.execute(
        "CREATE TABLE discussion_doc (id INTEGER NOT NULL, kind TEXT NOT NULL, "
        "number INTEGER NOT NULL, part TEXT NOT NULL, idx INTEGER NOT NULL, "
        "author TEXT, created_at TEXT, path TEXT, title TEXT NOT NULL, "
        "text TEXT NOT NULL, PRIMARY KEY (id))"
    )
    conn.execute("CREATE INDEX ix_discussion_doc_item ON discussion_doc (kind, number)")
    conn.execute(
        "INSERT INTO discussion_doc (kind, number, part, idx, title, text) "
        "VALUES ('pr', 99, 'title', 0, 'stale', '')"
    )
    conn.commit()
    conn.close()
    command.upgrade(alembic_config(), "head")
    db_engine._reset_engine()
    conn = sqlite3.connect(_db)
    try:
        assert discussion_index_ok(conn, full=True)
        conn.rollback()
        assert _match(conn, "stale") == []
        assert _match(conn, "alpha") == [("pr", 1, "title")]
    finally:
        conn.close()


def test_downgrade_drops_everything(_db: Path, migrated: sqlite3.Connection) -> None:
    migrated.close()
    db_engine._reset_engine()
    command.downgrade(alembic_config(), PARENT)
    conn = sqlite3.connect(_db)
    try:
        left = conn.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE '%discussion%'"
        ).fetchall()
    finally:
        conn.close()
    assert left == []


# ---------------------------------------------------------------------------
# replace_docs and the triggers
# ---------------------------------------------------------------------------


def _replace(kind: str, number: int, docs: list[dict]) -> bool:
    with Session(db_engine.get_engine()) as session:
        wrote = replace_docs(session, kind, number, docs)
        session.commit()
    return wrote


def test_replace_docs_replaces_the_items_rows(migrated: sqlite3.Connection) -> None:
    docs = _pr(
        number=1,
        title="Add the alpha cache",
        comments=json.dumps([_comment("india now")]),
    )
    assert _replace("pr", 1, docs) is True
    assert _match(migrated, "india") == [("pr", 1, "comment")]
    assert _match(migrated, "charlie") == []  # the removed comment
    assert _match(migrated, "bravo") == []  # the removed description
    assert _match(migrated, "alpha") == [("pr", 1, "title")]
    assert _match(migrated, "hotel") == [("issue", 7, "comment")]  # others stay
    assert discussion_index_ok(migrated, full=True)
    migrated.rollback()


def test_replace_docs_writes_nothing_when_the_docs_are_equal(
    migrated: sqlite3.Connection,
) -> None:
    before = migrated.execute(
        "SELECT id FROM discussion_doc WHERE kind = 'pr' AND number = 1 ORDER BY id"
    ).fetchall()
    stored = migrated.execute(
        "SELECT number, title, body, author, created_at, comments, review_summaries, "
        "review_threads FROM pull_request WHERE number = 1"
    ).fetchone()
    names = (
        "number",
        "title",
        "body",
        "author",
        "created_at",
        "comments",
        "review_summaries",
        "review_threads",
    )
    assert _replace("pr", 1, pr_docs(**dict(zip(names, stored)))) is False
    after = migrated.execute(
        "SELECT id FROM discussion_doc WHERE kind = 'pr' AND number = 1 ORDER BY id"
    ).fetchall()
    assert after == before  # no delete and insert: the rowids are the same


def test_the_triggers_keep_the_index_in_step(migrated: sqlite3.Connection) -> None:
    c = migrated
    c.execute(
        "INSERT INTO discussion_doc (kind, number, part, idx, title, text) "
        "VALUES ('pr', 2, 'comment', 0, '', 'juliet text')"
    )
    assert _match(c, "juliet") == [("pr", 2, "comment")]
    c.execute("UPDATE discussion_doc SET text = 'kilo text' WHERE text = 'juliet text'")
    assert _match(c, "juliet") == [] and _match(c, "kilo") == [("pr", 2, "comment")]
    c.execute("DELETE FROM discussion_doc WHERE text = 'kilo text'")
    assert _match(c, "kilo") == []
    c.commit()
    assert discussion_index_ok(c, full=True)
    c.rollback()


# ---------------------------------------------------------------------------
# discussion_index_ok and the rebuild
# ---------------------------------------------------------------------------


def test_the_check_fails_without_the_fts_table(migrated: sqlite3.Connection) -> None:
    migrated.execute("DROP TABLE discussion_fts")
    migrated.commit()
    assert not discussion_index_ok(migrated, full=False)
    rebuild_discussion_docs(migrated)
    migrated.commit()
    assert discussion_index_ok(migrated, full=True)
    migrated.rollback()
    assert _match(migrated, "echo") == [("pr", 1, "thread")]


def test_the_cheap_check_sees_an_item_without_docs(
    migrated: sqlite3.Connection,
) -> None:
    _insert_pr(migrated, 3, title="lima later")
    migrated.commit()
    assert not discussion_index_ok(migrated, full=False)
    rebuild_discussion_docs(migrated)
    migrated.commit()
    assert discussion_index_ok(migrated, full=False)
    assert _match(migrated, "lima") == [("pr", 3, "title")]


def test_only_the_full_check_sees_a_damaged_index(
    migrated: sqlite3.Connection,
) -> None:
    c = migrated
    for name in DISCUSSION_FTS_TRIGGERS:
        c.execute(f"DROP TRIGGER {name}")
    c.execute(
        "UPDATE discussion_doc SET text = 'mike' WHERE part = 'body' AND kind = 'pr'"
    )
    c.commit()
    assert discussion_index_ok(c, full=False)  # the counts still agree
    assert not discussion_index_ok(c, full=True)
    c.rollback()
    rebuild_discussion_docs(c)
    c.commit()
    assert discussion_index_ok(c, full=True)
    c.rollback()
    assert _match(c, "bravo") == [("pr", 1, "body")]  # rebuilt from pull_request
    names = {
        r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='trigger'")
    }
    assert set(DISCUSSION_FTS_TRIGGERS) <= names


def test_the_rebuild_reads_in_chunks(migrated: sqlite3.Connection) -> None:
    for number in range(100, 1300):
        _insert_pr(migrated, number, title=f"bulk november{number}")
    migrated.commit()
    rebuild_discussion_docs(migrated)
    migrated.commit()
    assert discussion_index_ok(migrated, full=True)
    migrated.rollback()
    assert _match(migrated, "november1299") == [("pr", 1299, "title")]
    assert migrated.execute(
        "SELECT count(*) FROM discussion_doc WHERE part = 'title'"
    ).fetchone() == (1203,)
