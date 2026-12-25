"""Tests for :mod:`whygraph.db.forge_links` and the ``add_pr_commit`` migration."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from sqlmodel import Session

from whygraph import core
from whygraph.core.config import Config
from whygraph.db import engine as db_engine
from whygraph.db.bootstrap import alembic_config
from whygraph.db.forge_links import (
    pr_commit_rows,
    rebuild_pr_commits,
    replace_pr_commits,
)

PARENT = "e2a6c4f91b37"
REVISION = "a7d3f1c9b5e2"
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


def _titles(*oids: str) -> str:
    return json.dumps([{"oid": oid, "headline": "h"} for oid in oids])


def _upgrade(revision: str) -> None:
    command.upgrade(alembic_config(), revision)
    db_engine._reset_engine()


def _insert_pr(conn: sqlite3.Connection, number: int, **columns) -> None:
    row = {
        "number": number,
        "title": f"PR {number}",
        "state": "open",
        "created_at": "2026-01-01",
        "updated_at": "2026-01-03",
        "head_sha": "",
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


def _rows(conn: sqlite3.Connection) -> list[tuple[int, str, str]]:
    return conn.execute(
        "SELECT pr_number, sha, role FROM pr_commit ORDER BY pr_number, sha, role"
    ).fetchall()


def _seed(db: Path) -> None:
    conn = sqlite3.connect(db)
    _insert_pr(conn, 1, commit_titles=_titles("a", "b"), head_sha="b")
    _insert_pr(conn, 2, commit_titles=_titles("c"), merge_commit_sha="m")
    conn.commit()
    conn.close()


_SEEDED = [
    (1, "a", "commit"),
    (1, "b", "commit"),
    (1, "b", "head"),
    (2, "c", "commit"),
    (2, "m", "merge"),
]


# ---- pr_commit_rows ------------------------------------------------------


def test_the_three_roles() -> None:
    rows = pr_commit_rows(
        commit_titles=_titles("a", "b"), merge_commit_sha="b", head_sha="b"
    )
    assert sorted(rows) == [
        ("a", "commit"),
        ("b", "commit"),
        ("b", "head"),
        ("b", "merge"),
    ]


@pytest.mark.parametrize("head", ["", None])
def test_an_empty_sha_is_skipped(head: str | None) -> None:
    assert (
        pr_commit_rows(commit_titles="[]", merge_commit_sha=None, head_sha=head) == []
    )


@pytest.mark.parametrize(
    "stored", [None, "", "not json", "{}", "1", '{"oid": "a"}', "[[1]]"]
)
def test_malformed_commit_titles_give_no_rows(stored: str | None) -> None:
    assert (
        pr_commit_rows(commit_titles=stored, merge_commit_sha=None, head_sha=None) == []
    )


def test_a_malformed_entry_is_ignored_and_a_repeated_sha_gives_one_row() -> None:
    stored = json.dumps(
        ["a string", 7, {}, {"oid": ""}, {"oid": 5}, {"oid": "a"}, {"oid": "a"}]
    )
    assert pr_commit_rows(
        commit_titles=stored, merge_commit_sha=None, head_sha=None
    ) == [("a", "commit")]


# ---- writes ---------------------------------------------------------------


def test_replace_pr_commits_replaces_one_prs_rows(_db: Path) -> None:
    _upgrade("head")
    with Session(db_engine.get_engine()) as session:
        replace_pr_commits(session, 1, [("a", "commit"), ("b", "head")])
        replace_pr_commits(session, 2, [("a", "commit")])
        replace_pr_commits(session, 1, [("c", "merge")])
        session.commit()
    conn = sqlite3.connect(_db)
    assert _rows(conn) == [(1, "c", "merge"), (2, "a", "commit")]
    conn.close()
    with Session(db_engine.get_engine()) as session:
        replace_pr_commits(session, 1, [])
        session.commit()
    conn = sqlite3.connect(_db)
    assert _rows(conn) == [(2, "a", "commit")]
    conn.close()


def test_rebuild_reads_every_pr_and_drops_stale_rows(_db: Path) -> None:
    _upgrade("head")
    conn = sqlite3.connect(_db)
    conn.execute("INSERT INTO pr_commit VALUES (99, 'stale', 'commit')")
    # More than one chunk of 500.
    for number in range(1, 1202):
        _insert_pr(conn, number, commit_titles="[]", head_sha=f"h{number}")
    conn.commit()
    conn.close()
    with db_engine.get_engine().begin() as connection:
        rebuild_pr_commits(connection)
    conn = sqlite3.connect(_db)
    assert [r[0] for r in _rows(conn)] == list(range(1, 1202))
    conn.close()


# ---- the migration --------------------------------------------------------


def test_the_migration_fills_from_the_stored_rows(_db: Path) -> None:
    _upgrade(PARENT)
    _seed(_db)
    _upgrade(REVISION)
    conn = sqlite3.connect(_db)
    try:
        assert _rows(conn) == _SEEDED
        indexes = conn.execute("PRAGMA index_list(pr_commit)").fetchall()
        assert "ix_pr_commit_sha" in [r[1] for r in indexes]
    finally:
        conn.close()


def test_the_migration_needs_no_model_column(_db: Path) -> None:
    """A later release adds model columns the tables of this revision lack."""
    for name in (
        "forge_links.py",
        f"migrations/versions/{REVISION}_add_pr_commit.py",
    ):
        source = (_SRC / "db" / name).read_text()
        assert "whygraph.db.models" not in source and "from .models" not in source
    _upgrade(PARENT)
    _seed(_db)
    conn = sqlite3.connect(_db)
    conn.execute("ALTER TABLE pull_request DROP COLUMN author_trusted")
    conn.commit()
    conn.close()
    _upgrade(REVISION)
    conn = sqlite3.connect(_db)
    try:
        assert _rows(conn) == _SEEDED
    finally:
        conn.close()


def test_an_interrupted_migration_can_run_again(_db: Path) -> None:
    _upgrade(PARENT)
    _seed(_db)
    conn = sqlite3.connect(_db)
    # What a run that stopped during the fill leaves at the old revision.
    conn.execute(
        "CREATE TABLE pr_commit (pr_number INTEGER NOT NULL, sha TEXT NOT NULL, "
        "role TEXT NOT NULL, PRIMARY KEY (pr_number, sha, role))"
    )
    conn.execute("CREATE INDEX ix_pr_commit_sha ON pr_commit (sha)")
    conn.execute("INSERT INTO pr_commit VALUES (99, 'stale', 'commit')")
    conn.commit()
    conn.close()
    _upgrade("head")
    conn = sqlite3.connect(_db)
    try:
        assert _rows(conn) == _SEEDED
    finally:
        conn.close()


def test_the_migration_downgrades(_db: Path) -> None:
    _upgrade("head")
    command.downgrade(alembic_config(), PARENT)
    db_engine._reset_engine()
    conn = sqlite3.connect(_db)
    try:
        left = conn.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE '%pr_commit%'"
        ).fetchall()
    finally:
        conn.close()
    assert left == []
