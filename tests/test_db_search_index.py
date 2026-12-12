"""The ``commit_fts`` keyword index (plan 75, section 5.1 and 9.3 item 1)."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Iterator

import pytest
from alembic import command

from whygraph import core
from whygraph.core.config import Config
from whygraph.db import engine as db_engine
from whygraph.db.bootstrap import alembic_config
from whygraph.db.search_index import (
    COMMIT_FTS_STATEMENTS,
    COMMIT_FTS_TRIGGERS,
    commit_fts_ok,
    rebuild_commit_fts,
)
from whygraph.scan.child import repair_commit_fts

PARENT = "c5f2a8e4d716"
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


def _insert(conn: sqlite3.Connection, sha: str, subject: str, body: str = "b") -> None:
    conn.execute(
        'INSERT INTO "commit" (sha, parent_shas, author_name, author_email, '
        "authored_at, committed_at, subject, body, files_changed, insertions, deletions, "
        "scanned_at, refactor_score, on_default_branch) "
        "VALUES (?, '', 'a', 'a@x', 'x', 'x', ?, ?, 0, 0, 0, 'x', 0, 1)",
        (sha, subject, body),
    )


def _ok(conn: sqlite3.Connection) -> bool:
    return commit_fts_ok(conn)


def _match(conn: sqlite3.Connection, word: str) -> list[str]:
    rows = conn.execute(
        'SELECT c.sha FROM commit_fts JOIN "commit" c ON c.rowid = commit_fts.rowid '
        "WHERE commit_fts MATCH ?",
        (f'"{word}"',),
    ).fetchall()
    return sorted(r[0] for r in rows)


@pytest.fixture
def migrated(_db: Path) -> Iterator[sqlite3.Connection]:
    command.upgrade(alembic_config(), PARENT)
    conn = sqlite3.connect(_db)
    for sha, word in [
        ("s1", "alpha"),
        ("s2", "bravo"),
        ("s3", "charlie"),
        ("s4", "delta"),
    ]:
        _insert(conn, sha, f"fix {word}")
    conn.execute('DELETE FROM "commit" WHERE sha = ?', ("s2",))  # rowid gap
    conn.commit()
    conn.close()
    db_engine._reset_engine()
    command.upgrade(alembic_config(), "head")
    db_engine._reset_engine()
    conn = sqlite3.connect(_db)
    try:
        yield conn
    finally:
        conn.close()


def test_migration_indexes_existing_rows_across_a_rowid_gap(
    migrated: sqlite3.Connection,
) -> None:
    assert _ok(migrated)
    names = {
        r[0]
        for r in migrated.execute("SELECT name FROM sqlite_master WHERE type='trigger'")
    }
    assert set(COMMIT_FTS_TRIGGERS) <= names
    for sha, word in [("s1", "alpha"), ("s3", "charlie"), ("s4", "delta")]:
        assert _match(migrated, word) == [sha]
    assert _match(migrated, "bravo") == []


def test_an_interrupted_migration_can_run_again(_db: Path) -> None:
    # SQLite commits each CREATE on its own. A migration that stopped during
    # the rebuild left the table and the three triggers with an empty index
    # and the old revision; the next upgrade then failed on "table commit_fts
    # already exists", at every start of the project.
    command.upgrade(alembic_config(), PARENT)
    db_engine._reset_engine()
    conn = sqlite3.connect(_db)
    for sha, word in [("s1", "alpha"), ("s2", "bravo"), ("s3", "charlie")]:
        _insert(conn, sha, f"fix {word}")
    conn.commit()
    for statement in COMMIT_FTS_STATEMENTS[:-1]:  # all but the rebuild
        conn.execute(statement)
    conn.commit()
    assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [
        (PARENT,)
    ]
    assert _match(conn, "alpha") == []  # the index is empty
    conn.close()

    command.upgrade(alembic_config(), "head")
    db_engine._reset_engine()

    conn = sqlite3.connect(_db)
    try:
        assert _ok(conn)
        for sha, word in [("s1", "alpha"), ("s2", "bravo"), ("s3", "charlie")]:
            assert _match(conn, word) == [sha]
        names = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")
        }
        assert set(COMMIT_FTS_TRIGGERS) <= names
        _insert(conn, "s4", "fix delta")  # the triggers work
        assert _match(conn, "delta") == ["s4"]
    finally:
        conn.close()


def test_trigger_round_trip(migrated: sqlite3.Connection) -> None:
    c = migrated
    _insert(c, "s5", "fix echo", "foxtrot body")
    assert _ok(c) and _match(c, "echo") == ["s5"] and _match(c, "foxtrot") == ["s5"]

    c.execute('UPDATE "commit" SET subject = ? WHERE sha = ?', ("fix golf", "s5"))
    assert _ok(c) and _match(c, "golf") == ["s5"] and _match(c, "echo") == []

    c.execute('UPDATE "commit" SET body = ? WHERE sha = ?', ("hotel body", "s5"))
    assert _ok(c) and _match(c, "hotel") == ["s5"] and _match(c, "foxtrot") == []

    c.execute(
        'UPDATE "commit" SET llm_description = ? WHERE sha = ?', ("india text", "s5")
    )
    assert _ok(c) and _match(c, "india") == ["s5"]

    c.execute('UPDATE "commit" SET llm_description = NULL WHERE sha = ?', ("s5",))
    assert _ok(c) and _match(c, "india") == []

    c.execute('DELETE FROM "commit" WHERE sha = ?', ("s5",))
    assert _ok(c) and _match(c, "golf") == []


def test_on_conflict_upsert_keeps_the_index_in_step(
    migrated: sqlite3.Connection,
) -> None:
    c = migrated
    c.execute(
        'INSERT INTO "commit" (sha, parent_shas, author_name, author_email, '
        "authored_at, committed_at, subject, body, files_changed, insertions, "
        "deletions, scanned_at, refactor_score, on_default_branch) VALUES "
        "('s1', '', 'a', 'a@x', 'x', 'x', 'fix juliet', 'b', 0, 0, 0, 'x', 0, 1) ON CONFLICT(sha) DO UPDATE SET subject = excluded.subject"
    )
    assert _ok(c)
    assert _match(c, "juliet") == ["s1"]
    assert _match(c, "alpha") == []


def test_a_damaged_index_fails_the_check_and_rebuild_repairs_it(
    migrated: sqlite3.Connection,
) -> None:
    c = migrated
    for name in COMMIT_FTS_TRIGGERS:
        c.execute(f"DROP TRIGGER {name}")
    c.execute('DELETE FROM "commit" WHERE sha = ?', ("s3",))
    c.commit()
    assert not _ok(c)
    rebuild_commit_fts(c)
    c.commit()
    assert _ok(c)
    assert _match(c, "charlie") == []


def test_scan_end_repairs_a_damaged_index(
    _db: Path, migrated: sqlite3.Connection
) -> None:
    c = migrated
    for name in COMMIT_FTS_TRIGGERS:
        c.execute(f"DROP TRIGGER {name}")
    c.execute('DELETE FROM "commit" WHERE sha = ?', ("s3",))
    c.commit()
    assert not _ok(c)
    c.rollback()  # release the write lock the check opened
    repair_commit_fts()
    assert _ok(c)


def test_scan_end_skips_when_the_table_is_missing(_db: Path) -> None:
    command.upgrade(alembic_config(), PARENT)
    db_engine._reset_engine()
    repair_commit_fts()  # no table: no raise
    conn = sqlite3.connect(_db)
    try:
        assert not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'commit_fts'"
        ).fetchone()
    finally:
        conn.close()


def test_downgrade_drops_triggers_and_table(
    _db: Path, migrated: sqlite3.Connection
) -> None:
    migrated.close()
    db_engine._reset_engine()
    command.downgrade(alembic_config(), PARENT)
    conn = sqlite3.connect(_db)
    try:
        left = conn.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE 'commit_fts%'"
        ).fetchall()
    finally:
        conn.close()
    assert left == []


def test_no_code_writes_commit_with_replace() -> None:
    """REPLACE fires no delete trigger (5.1 rule 2); none may touch ``commit``."""
    needles = ("INSERT OR REPLACE", "OR REPLACE", "prefix_with(")
    hits = []
    for path in _SRC.rglob("*.py"):
        if path.name == "search_index.py":
            continue
        for n, line in enumerate(path.read_text().splitlines(), 1):
            if any(k in line for k in needles) and "REPLACE" in line.upper():
                hits.append(f"{path.relative_to(_SRC)}:{n}: {line.strip()}")
    assert hits == []
