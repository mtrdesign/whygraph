"""Tests for the forge field migrations of plan 85 (sections 5.4 and 5.8)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command

from whygraph import core
from whygraph.core.config import Config
from whygraph.db import engine as db_engine
from whygraph.db.bootstrap import alembic_config

RELEASED = "b7e2a94c1d58"  # the head of 2.16.0
PARENT = "c4f1a8e2d6b9"
REVISION = "f6b2d9e4a1c8"
ADDED = {
    "pull_request": {"mergeable", "ci_state"},
    "issue": {"author_trusted"},
    "forge_crawl_state": {"refused"},
}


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


def _upgrade(revision: str) -> None:
    command.upgrade(alembic_config(), revision)
    db_engine._reset_engine()


def _run(db: Path, sql: str) -> list[tuple]:
    conn = sqlite3.connect(db)
    try:
        rows = conn.execute(sql).fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


def _columns(db: Path, table: str) -> set[str]:
    return {row[1] for row in _run(db, f"PRAGMA table_info({table})")}


def _seed(db: Path) -> None:
    _run(
        db,
        "INSERT INTO pull_request (number, title, body, state, created_at, "
        "updated_at, head_sha, base_ref, html_url, labels, fetched_at) VALUES "
        "(1, 'one', 'see #2', 'open', 't', 't', 'abc', 'main', 'u', '[]', 't')",
    )
    _run(
        db,
        "INSERT INTO issue (number, title, state, created_at, updated_at, "
        "html_url, labels, fetched_at) VALUES "
        "(2, 'two', 'open', 't', 't', 'u', '[]', 't')",
    )
    _run(
        db,
        "INSERT INTO forge_crawl_state (kind, repo, crawled_at, fields_version) "
        "VALUES ('pull_request', 'acme/rocket', 't', 3)",
    )


def test_a_released_database_upgrades_to_the_head_with_its_rows(_db: Path) -> None:
    _upgrade(RELEASED)
    _seed(_db)

    _upgrade("head")

    assert _run(_db, "SELECT title, mergeable, ci_state FROM pull_request") == [
        ("one", None, None)
    ]
    assert _run(_db, "SELECT author_trusted FROM issue") == [(None,)]
    # The old version stays, so the next crawl reads every row again.
    assert _run(_db, "SELECT fields_version, refused FROM forge_crawl_state") == [
        (3, None)
    ]
    assert _run(_db, "SELECT sha, role FROM pr_commit") == [("abc", "head")]
    assert _run(_db, "SELECT src_ref, dst_number FROM forge_mention") == [("1", 2)]
    assert _run(_db, "SELECT count(*) FROM release") == [(0,)]


def test_an_interrupted_upgrade_can_run_again(_db: Path) -> None:
    _upgrade(PARENT)
    _seed(_db)
    _run(_db, "ALTER TABLE pull_request ADD COLUMN mergeable TEXT")
    _run(_db, "CREATE TABLE release (tag_name TEXT)")

    _upgrade(REVISION)

    for table, names in ADDED.items():
        assert names <= _columns(_db, table)
    assert "body" in _columns(_db, "release")


def test_the_upgrade_downgrades(_db: Path) -> None:
    _upgrade(REVISION)
    command.downgrade(alembic_config(), PARENT)
    db_engine._reset_engine()
    for table, names in ADDED.items():
        assert not names & _columns(_db, table)
    assert _columns(_db, "release") == set()


def test_only_the_long_pull_requests_become_due(_db: Path) -> None:
    _upgrade(REVISION)
    for number, total, synced in ((1, 21, 1), (2, 20, 1), (3, 45, 0), (4, "NULL", 1)):
        _run(
            _db,
            "INSERT INTO pull_request (number, title, state, created_at, "
            "updated_at, head_sha, base_ref, html_url, labels, fetched_at, "
            "review_threads_total, review_threads_synced, review_threads) VALUES "
            f"({number}, 't', 'open', 't', 't', 'h', 'main', 'u', '[]', 't', "
            f"{total}, {synced}, '[1]')",
        )

    _upgrade("a9c3e7f1b5d4")

    assert _run(
        _db,
        "SELECT number, review_threads_synced, review_threads FROM pull_request "
        "ORDER BY number",
    ) == [(1, 0, "[1]"), (2, 1, "[1]"), (3, 0, "[1]"), (4, 1, "[1]")]
