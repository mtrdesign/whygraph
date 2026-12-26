"""Tests for :mod:`whygraph.db.forge_links` and its two migrations."""

from __future__ import annotations

import json
import sqlite3
import time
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
    add_mentions,
    commit_mention_texts,
    issue_mention_texts,
    mentioned_numbers,
    pr_commit_rows,
    pr_mention_texts,
    rebuild_mentions,
    rebuild_pr_commits,
    replace_mentions,
    replace_pr_commits,
)

PARENT = "e2a6c4f91b37"
REVISION = "a7d3f1c9b5e2"
MENTIONS = "c4f1a8e2d6b9"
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


# ---- mentioned_numbers (appendix A of plan 85) -----------------------------

_REPO = ("acme", "rocket")
_GH = "https://github.com/"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Fixes #12", [12]),
        ("(#12)", [12]),
        ("see #12, #13", [12, 13]),
        ("#12 at a line start\n#13 too", [12, 13]),
        ("ends with #12.", [12]),
        (f"{_GH}Acme/Rocket/pull/5", [5]),
        (f"{_GH}acme/rocket/pull/5#discussion_r123", [5]),
        (f"{_GH}acme/rocket/pull/5/files", [5]),
        (f"{_GH}acme/rocket/issues/8?x=1", [8]),
        ("owner/other#12", []),
        ("acme/rocket#12", []),
        ("&#12;", []),
        ("# 12", []),
        ("##12", []),
        ("#12abc", []),
        ("#12-foo", []),
        ("#12_x", []),
        ("#00ff00", []),
        ("#1a2b3c", []),
        ("#0", []),
        ("https://example.com/a?x=#77", []),
        (f"{_GH}acme/rocket/issues/8x", []),
        (f"{_GH}acme/rocket-old/issues/8", []),
        ("a `#7` span", []),
        ("a ``one ` and #7`` span", []),
        ("~~~\n#7\n~~~", []),
        ("```python\n#7\n```", []),
        ("> ```\n> #7\n> ```", []),
        ("````\n```\n#7\n```\n````", []),
        ("```\n#7", []),
        ("one ` #5", [5]),
        ("#99999999999999999999", []),
        ("#" + "1" * 5_000, []),
        (f"[#9]({_GH}other/repo/pull/3)", [9]),
    ],
)
def test_the_mention_rule(text: str, expected: list[int]) -> None:
    assert mentioned_numbers([text], repo=_REPO) == expected


def test_a_closed_fence_ends_the_stripping() -> None:
    text = "#1\n```\n#2\n```\n#3"
    assert mentioned_numbers([text], repo=_REPO) == [1, 3]


@pytest.mark.parametrize("digits", [20, 5_000])
def test_a_long_number_in_a_url_gives_none(digits: int) -> None:
    text = f"{_GH}acme/rocket/pull/" + "1" * digits
    assert mentioned_numbers([text], repo=_REPO) == []


def test_numbers_come_in_text_order_and_once() -> None:
    texts = [f"#3 then {_GH}acme/rocket/pull/1 then #2", "#1 #4 #3", "", None]
    assert mentioned_numbers(texts, repo=_REPO) == [3, 1, 2, 4]


def test_at_most_50_numbers() -> None:
    texts = [" ".join(f"#{n}" for n in range(1, 41)), "#41 " * 2]
    texts.append(" ".join(f"#{n}" for n in range(42, 90)))
    assert mentioned_numbers(texts, repo=_REPO) == list(range(1, 51))


def test_own_is_dropped_and_does_not_count_to_the_cap() -> None:
    text = " ".join(f"#{n}" for n in range(1, 61))
    numbers = mentioned_numbers([text], repo=_REPO, own=2)
    assert numbers == [1, *range(3, 52)]


def test_without_a_repo_only_the_hash_form_is_read() -> None:
    text = f"{_GH}acme/rocket/pull/5 and #6"
    assert mentioned_numbers([text], repo=None) == [6]


def test_the_url_match_ignores_letter_case() -> None:
    text = "HTTPS://WWW.GitHub.com/ACME/ROCKET/Issues/5"
    assert mentioned_numbers([text], repo=_REPO) == [5]
    assert mentioned_numbers([text.lower()], repo=("Acme", "Rocket")) == [5]


def test_the_repo_name_is_not_a_pattern() -> None:
    text = f"{_GH}acme/rocketxio/pull/5"
    assert mentioned_numbers([text], repo=("acme", "rocket.io")) == []


def test_a_text_is_read_up_to_20_000_characters() -> None:
    assert mentioned_numbers(["x" * 19_990 + " #5 "], repo=None) == [5]
    assert mentioned_numbers(["x" * 20_000 + " #5", "#6"], repo=None) == [6]


@pytest.mark.parametrize(
    "text",
    [
        "`" * 200_000,
        "#" * 20_000,
        "~" * 20_000,
        ">" * 20_000,
        "`a``b```" * 2_500,
        "".join("`" * n + " " for n in range(1, 200)),
        "```\n" * 5_000,
        "#1" * 10_000,
        "http://" + "a" * 20_000,
        _GH + "acme/rocket/pull/" * 1_200,
    ],
    ids=[
        "backticks",
        "hashes",
        "tildes",
        "quotes",
        "mixed-runs",
        "unmatched-spans",
        "fences",
        "hash-digits",
        "long-url",
        "repeated-url",
    ],
)
def test_hostile_input_is_parsed_quickly(text: str) -> None:
    started = time.perf_counter()
    mentioned_numbers([text], repo=_REPO)
    assert time.perf_counter() - started < 1.0


# ---- the texts that are read ----------------------------------------------


def _bodies(*bodies: str) -> str:
    return json.dumps([{"author": "a", "body": body} for body in bodies])


def test_the_texts_of_a_pull_request() -> None:
    threads = json.dumps(
        [{"path": "p", "comments": [{"body": "t1"}, {"body": "t2"}]}, {"comments": []}]
    )
    assert pr_mention_texts(
        body="b",
        comments=_bodies("c1", "c2"),
        review_summaries=_bodies("r"),
        review_threads=threads,
    ) == ["b", "c1", "c2", "r", "t1", "t2"]


def test_the_texts_of_an_issue_and_a_commit() -> None:
    assert issue_mention_texts(body="b", comments=_bodies("c")) == ["b", "c"]
    assert commit_mention_texts(subject="s", body="b") == ["s", "b"]
    assert issue_mention_texts(body=None, comments="[]") == []
    assert commit_mention_texts(subject="s", body="") == ["s"]


@pytest.mark.parametrize(
    "stored",
    [None, "", "not json", "{}", "1", '"#1"', "[1]", '[{"body": 5}]', "[{}]"],
)
def test_malformed_stored_json_gives_no_text(stored: str | None) -> None:
    assert (
        pr_mention_texts(
            body=None,
            comments=stored,
            review_summaries=stored,
            review_threads=stored,
        )
        == []
    )
    assert (
        pr_mention_texts(
            body=None,
            comments=None,
            review_summaries=None,
            review_threads='[{"comments": 5}, {"comments": "x"}, {"comments": [1]}]',
        )
        == []
    )


# ---- mention writes --------------------------------------------------------


def _mentions(conn: sqlite3.Connection) -> list[tuple[str, str, int]]:
    return conn.execute(
        "SELECT src_kind, src_ref, dst_number FROM forge_mention "
        "ORDER BY src_kind, src_ref, dst_number"
    ).fetchall()


def test_replace_mentions_replaces_one_sources_rows(_db: Path) -> None:
    _upgrade("head")
    with Session(db_engine.get_engine()) as session:
        replace_mentions(session, "pr", "1", [2, 3])
        replace_mentions(session, "issue", "1", [4])
        replace_mentions(session, "pr", "5", [6])
        replace_mentions(session, "pr", "1", [7])
        replace_mentions(session, "pr", "5", [])
        session.commit()
    conn = sqlite3.connect(_db)
    assert _mentions(conn) == [("issue", "1", 4), ("pr", "1", 7)]
    conn.close()


def test_add_mentions_ignores_an_existing_row(_db: Path) -> None:
    _upgrade("head")
    with Session(db_engine.get_engine()) as session:
        add_mentions(session, "commit", "abc", [1, 2])
        add_mentions(session, "commit", "abc", [2, 3])
        add_mentions(session, "commit", "def", [])
        session.commit()
    conn = sqlite3.connect(_db)
    assert _mentions(conn) == [
        ("commit", "abc", 1),
        ("commit", "abc", 2),
        ("commit", "abc", 3),
    ]
    conn.close()


# ---- the forge_mention migration ------------------------------------------


def _insert(conn: sqlite3.Connection, table: str, row: dict) -> None:
    names = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    conn.execute(
        f'INSERT INTO "{table}" ({names}) VALUES ({marks})', tuple(row.values())
    )


def _insert_issue(conn: sqlite3.Connection, number: int, **columns) -> None:
    row = {
        "number": number,
        "title": f"Issue {number} #900",
        "state": "open",
        "created_at": "2026-01-01",
        "updated_at": "2026-01-03",
        "html_url": "u",
        "labels": "[]",
        "fetched_at": "x",
    }
    _insert(conn, "issue", row | columns)


def _insert_commit(
    conn: sqlite3.Connection, sha: str, subject: str, body: str = ""
) -> None:
    _insert(
        conn,
        "commit",
        {
            "sha": sha,
            "parent_shas": "",
            "author_name": "a",
            "author_email": "a@x",
            "authored_at": "2026-01-01",
            "committed_at": "2026-01-01",
            "subject": subject,
            "body": body,
            "files_changed": 0,
            "insertions": 0,
            "deletions": 0,
            "scanned_at": "x",
        },
    )


def _crawled(conn: sqlite3.Connection, kind: str, repo: str) -> None:
    _insert(
        conn,
        "forge_crawl_state",
        {"kind": kind, "repo": repo, "crawled_at": "x"},
    )


def _seed_mentions(db: Path, kind: str | None = "pull_request") -> None:
    conn = sqlite3.connect(db)
    url = f"{_GH}Acme/Rocket/issues/"
    _insert_pr(
        conn,
        1,
        title="PR 1 #900",
        body=f"#1 closes {url}10",
        comments=_bodies("#11"),
        review_summaries=_bodies("#12"),
        review_threads=json.dumps([{"comments": [{"body": "#13"}]}]),
    )
    _insert_pr(conn, 2, comments="not json")
    _insert_issue(conn, 3, body="#3 #14", comments=_bodies(f"{url}15"))
    _insert_commit(conn, "abc", "Fix (#16)", f"see {url}17")
    if kind:
        _crawled(conn, kind, "acme/rocket")
    conn.commit()
    conn.close()


_HASH_ONLY = [
    ("commit", "abc", 16),
    ("issue", "3", 14),
    ("pr", "1", 11),
    ("pr", "1", 12),
    ("pr", "1", 13),
]
_WITH_URLS = sorted(
    [*_HASH_ONLY, ("commit", "abc", 17), ("issue", "3", 15), ("pr", "1", 10)]
)


@pytest.mark.parametrize(
    ("kind", "expected"),
    [("pull_request", _WITH_URLS), ("issue", _WITH_URLS), (None, _HASH_ONLY)],
)
def test_the_mention_migration_fills_all_three_sources(
    _db: Path, kind: str | None, expected: list
) -> None:
    _upgrade(REVISION)
    _seed_mentions(_db, kind)
    _upgrade(MENTIONS)
    conn = sqlite3.connect(_db)
    try:
        assert _mentions(conn) == expected
        indexes = conn.execute("PRAGMA index_list(forge_mention)").fetchall()
        assert "ix_forge_mention_dst" in [r[1] for r in indexes]
    finally:
        conn.close()


def test_the_pull_request_crawl_state_names_the_repo_first(_db: Path) -> None:
    _upgrade(REVISION)
    conn = sqlite3.connect(_db)
    _insert_commit(conn, "abc", f"{_GH}acme/rocket/pull/5 {_GH}old/name/pull/6")
    _crawled(conn, "issue", "old/name")
    _crawled(conn, "pull_request", "acme/rocket")
    conn.commit()
    conn.close()
    _upgrade(MENTIONS)
    conn = sqlite3.connect(_db)
    try:
        assert _mentions(conn) == [("commit", "abc", 5)]
    finally:
        conn.close()


def test_rebuild_mentions_reads_every_chunk_and_drops_stale_rows(_db: Path) -> None:
    _upgrade("head")
    conn = sqlite3.connect(_db)
    conn.execute("INSERT INTO forge_mention VALUES ('pr', '99999', 1)")
    for n in range(1, 1202):
        _insert_pr(conn, n, body="#5000")
        _insert_issue(conn, 2000 + n, body="#5000")
        _insert_commit(conn, f"sha{n:05d}", "#5000")
    conn.commit()
    conn.close()
    with db_engine.get_engine().begin() as connection:
        rebuild_mentions(connection)
    conn = sqlite3.connect(_db)
    counts = conn.execute(
        "SELECT src_kind, COUNT(*) FROM forge_mention GROUP BY src_kind "
        "ORDER BY src_kind"
    ).fetchall()
    conn.close()
    assert counts == [("commit", 1201), ("issue", 1201), ("pr", 1201)]


def test_the_mention_migration_needs_no_model_column(_db: Path) -> None:
    name = f"migrations/versions/{MENTIONS}_add_forge_mention.py"
    source = (_SRC / "db" / name).read_text()
    assert "whygraph.db.models" not in source and "from .models" not in source
    _upgrade(REVISION)
    _seed_mentions(_db)
    conn = sqlite3.connect(_db)
    conn.execute("ALTER TABLE pull_request DROP COLUMN author_trusted")
    conn.commit()
    conn.close()
    _upgrade(MENTIONS)
    conn = sqlite3.connect(_db)
    try:
        assert _mentions(conn) == _WITH_URLS
    finally:
        conn.close()


def test_an_interrupted_mention_migration_can_run_again(_db: Path) -> None:
    _upgrade(REVISION)
    _seed_mentions(_db)
    conn = sqlite3.connect(_db)
    # What a run that stopped during the fill leaves at the old revision.
    conn.execute(
        "CREATE TABLE forge_mention (src_kind TEXT NOT NULL, src_ref TEXT NOT NULL, "
        "dst_number INTEGER NOT NULL, PRIMARY KEY (src_kind, src_ref, dst_number))"
    )
    conn.execute("CREATE INDEX ix_forge_mention_dst ON forge_mention (dst_number)")
    conn.execute("INSERT INTO forge_mention VALUES ('pr', '99', 1)")
    conn.commit()
    conn.close()
    _upgrade("head")
    conn = sqlite3.connect(_db)
    try:
        assert _mentions(conn) == _WITH_URLS
    finally:
        conn.close()


def test_the_mention_migration_downgrades(_db: Path) -> None:
    _upgrade("head")
    command.downgrade(alembic_config(), REVISION)
    db_engine._reset_engine()
    conn = sqlite3.connect(_db)
    try:
        left = conn.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE '%forge_mention%'"
        ).fetchall()
    finally:
        conn.close()
    assert left == []
