"""``services/codegraph/state.py``: CodeGraph's recorded ``index_state`` (plan 65)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from whygraph.services.codegraph import index_state, index_unfinished


def _db(root: Path, state: str | None, *, table: bool = True) -> Path:
    db = root / ".codegraph" / "codegraph.db"
    db.parent.mkdir(exist_ok=True)
    conn = sqlite3.connect(db)
    try:
        if table:
            conn.execute("CREATE TABLE project_metadata (key TEXT, value TEXT)")
            if state is not None:
                conn.execute(
                    "INSERT INTO project_metadata VALUES ('index_state', ?)", (state,)
                )
        else:
            conn.execute("CREATE TABLE other (x)")
        conn.commit()
    finally:
        conn.close()
    return db


@pytest.mark.parametrize(
    ("state", "unfinished"),
    [("complete", False), ("partial", False), ("indexing", True), ("failed", True)],
)
def test_the_recorded_state(tmp_path: Path, state: str, unfinished: bool) -> None:
    _db(tmp_path, state)
    assert index_state(tmp_path) == state
    assert index_unfinished(tmp_path) is unfinished


def test_unknown_is_not_unfinished(tmp_path: Path) -> None:
    _db(tmp_path, None)  # table, no key
    assert index_state(tmp_path) is None and index_unfinished(tmp_path) is False


def test_no_table_and_no_file(tmp_path: Path) -> None:
    assert index_state(tmp_path) is None
    _db(tmp_path, None, table=False)
    assert index_state(tmp_path) is None and index_unfinished(tmp_path) is False


def test_a_symlinked_codegraph_dir_is_not_read(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _db(elsewhere, "indexing")
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".codegraph").symlink_to(elsewhere / ".codegraph")
    assert index_state(root) is None and index_unfinished(root) is False


def test_a_corrupt_file_is_none(tmp_path: Path) -> None:
    db = tmp_path / ".codegraph" / "codegraph.db"
    db.parent.mkdir()
    db.write_bytes(b"not a database" * 100)
    assert index_state(tmp_path) is None
