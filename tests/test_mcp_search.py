"""The ranked keyword search behind Chat's ``find_changes`` (plan 75, step 3)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import whygraph.core as core
import whygraph.db.engine as db_engine
from whygraph.core.config import Config
from whygraph.mcp.resources import (
    _FIND_CHANGES_PAYLOAD_BUDGET,
    _find_changes_resource,
)
from whygraph.mcp.search import fts_query, parse_query

OLD = "2020-01-01T00:00:00+00:00"


@pytest.fixture
def search_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """An empty project database at head, bound as the current config."""
    from alembic import command

    from whygraph.db.bootstrap import alembic_config

    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    monkeypatch.chdir(root)
    monkeypatch.setattr(core, "_config", Config(whygraph_db=root / "wg.db"))
    db_engine._reset_engine()
    try:
        command.upgrade(alembic_config(), "head")
        yield root
    finally:
        db_engine._reset_engine()
        core._reset_config()


def _add(rows: list[dict]) -> None:
    """Insert commits; a row is ``sha`` plus any of the optional fields."""
    from whygraph.db import get_session
    from whygraph.db.models import Commit, CommitFileChange

    with get_session() as session:
        for number, row in enumerate(rows):
            when = row.get("at") or f"2026-07-{(number % 27) + 1:02d}T00:00:00+00:00"
            session.add(
                Commit(
                    sha=row["sha"],
                    parent_shas="",
                    author_name="dev",
                    author_email="dev@example.com",
                    authored_at=when,
                    committed_at=when,
                    subject=row.get("subject", "a change"),
                    body=row.get("body", ""),
                    files_changed=1,
                    insertions=1,
                    deletions=0,
                    scanned_at="2026-07-30T00:00:00+00:00",
                    llm_description=row.get("description"),
                    on_default_branch=row.get("on_main", 1),
                )
            )
            if "path" in row:
                session.add(
                    CommitFileChange(
                        commit_sha=row["sha"],
                        path=row["path"],
                        change_type="M",
                        lines_added=1,
                        lines_deleted=0,
                    )
                )
        session.commit()


def _found(**kwargs) -> list[tuple[str, str | None]]:
    result = _find_changes_resource(**kwargs)
    return [(c["sha"], c.get("match")) for c in result["commits"]]


# --- the query builder -------------------------------------------------


@pytest.mark.parametrize(
    "hostile",
    ["it's", "-x", "col:x", "a AND", '"unbalanced', "NEAR(a b)", "x*", "(a OR b)"],
)
def test_hostile_text_is_a_plain_word_not_fts_syntax(search_db, hostile: str) -> None:
    _add([{"sha": "one", "description": "it's a col x fix"}])
    result = _find_changes_resource(query=hostile)
    assert "error" not in result
    assert result["search"] == {"mode": "keyword"}


def test_fts_query_quotes_every_term_and_doubles_quotes() -> None:
    assert fts_query(["fix", "it's", 'a"b']) == '"fix"* AND "it\'s"* AND "a""b"*'
    assert fts_query(["id", "fix"], operator="OR") == '"id" OR "fix"*'
    assert fts_query(["session token"]) == '"session token"'
    assert fts_query(["-", "__"]) is None


def test_parse_query_phrases_stopwords_and_the_word_cap() -> None:
    parsed = parse_query('fix the "session token" - now')
    assert parsed.like_terms == ("fix", "the", "session token", "-", "now")
    assert parsed.fts_terms == ("fix", "session token", "now")
    assert parse_query("the of").fts_terms == ("the", "of")
    long = parse_query(" ".join(f"word{n}" for n in range(14)))
    assert len(long.fts_terms) == 12 and long.words_dropped == 2
    assert len(long.like_terms) == 14
    assert parse_query("  ").like_terms == ()


# --- the tiers ---------------------------------------------------------


def test_three_tiers_in_order_with_their_match_values(search_db) -> None:
    _add(
        [
            {"sha": "partial", "subject": "reload button moved", "at": "2026-07-09"},
            {"sha": "substring", "subject": "presession reload", "at": "2026-07-08"},
            {
                "sha": "full",
                "description": "The session token is cleared on reload.",
                "at": "2026-07-01",
            },
            {"sha": "none", "subject": "unrelated work"},
        ]
    )
    assert _found(query="session reload") == [
        ("full", "all"),
        ("substring", "all"),
        ("partial", "some"),
    ]


def test_a_missing_word_returns_partial_matches_not_nothing(search_db) -> None:
    _add([{"sha": "one", "description": "The dropdown resets."}])
    result = _find_changes_resource(query="dropdown zzzunknown")
    assert [(c["sha"], c["match"]) for c in result["commits"]] == [("one", "some")]
    assert result["ranking"] == "relevance"


def test_a_stray_dash_does_not_change_the_full_text_rows(search_db) -> None:
    _add(
        [
            {"sha": "a", "description": "Fix the session store."},
            {"sha": "b", "subject": "session fix for login"},
        ]
    )
    assert _found(query="fix - session") == _found(query="fix session")


def test_a_quoted_phrase_stays_one_phrase(search_db) -> None:
    _add(
        [
            {"sha": "adjacent", "description": "Clear the session token."},
            {"sha": "apart", "description": "A token for the session."},
        ]
    )
    assert _found(query='"session token"') == [("adjacent", "all")]
    assert {sha for sha, _ in _found(query="session token")} == {"adjacent", "apart"}


def test_a_stopword_only_query_still_searches(search_db) -> None:
    _add([{"sha": "one", "description": "This is the start of it."}])
    assert _found(query="the of") == [("one", "all")]


def test_ties_inside_a_tier_go_to_the_newest(search_db) -> None:
    _add(
        [
            {"sha": "older", "subject": "cache warmup", "at": "2026-03-01"},
            {"sha": "newer", "subject": "cache warmup", "at": "2026-04-01"},
        ]
    )
    assert _found(query="cache warmup") == [("newer", "all"), ("older", "all")]


def test_a_description_match_beats_a_newer_substring_match(search_db) -> None:
    _add(
        [
            {
                "sha": "old-description",
                "description": "Retry the upload when the network drops.",
                "at": "2025-01-01",
            },
            {
                "sha": "new-substring",
                "subject": "preupload retryable",
                "at": "2026-07-01",
            },
        ]
    )
    assert _found(query="upload retry") == [
        ("old-description", "all"),
        ("new-substring", "all"),
    ]


# --- the filter set comes first ----------------------------------------


def test_off_branch_rows_never_push_a_default_branch_row_out(search_db) -> None:
    _add(
        [
            {
                "sha": f"off{n}",
                "subject": "dropdown reset",
                "description": "dropdown reset dropdown reset",
                "on_main": 0,
            }
            for n in range(20)
        ]
        + [{"sha": "main", "description": "A long text that names the dropdown once."}]
    )
    assert _found(query="dropdown", limit=1) == [("main", "all")]


def test_partial_matches_fill_the_list_when_full_matches_are_off_branch(
    search_db,
) -> None:
    _add(
        [
            {"sha": f"off{n}", "subject": "dropdown reset", "on_main": 0}
            for n in range(5)
        ]
        + [{"sha": "main", "subject": "dropdown moved"}]
    )
    assert _found(query="dropdown reset") == [("main", "some")]


def _tier_rows(prefix: str, path: str, at: str | None = None) -> list[dict]:
    extra = {"at": at} if at else {}
    return [
        {
            "sha": f"{prefix}-full",
            "description": "session reload",
            "path": path,
            **extra,
        },
        {"sha": f"{prefix}-sub", "subject": "presession reload", "path": path, **extra},
        {"sha": f"{prefix}-part", "subject": "reload only", "path": path, **extra},
    ]


def test_the_path_filter_applies_to_every_tier(search_db) -> None:
    _add(_tier_rows("in", "src/ui/a.ts") + _tier_rows("out", "docs/a.md"))
    assert _found(query="session reload", path="src/ui") == [
        ("in-full", "all"),
        ("in-sub", "all"),
        ("in-part", "some"),
    ]


def test_the_area_filter_applies_to_every_tier(search_db) -> None:
    _add(_tier_rows("in", "src/ui/a.ts") + _tier_rows("out", "docs/a.md"))
    found = _found(
        query="session reload", area="ui", area_predicates=[("src/ui/%", None)]
    )
    assert [sha for sha, _ in found] == ["in-full", "in-sub", "in-part"]


def test_the_date_filter_applies_to_every_tier(search_db) -> None:
    recent = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    _add(_tier_rows("in", "a.py", recent) + _tier_rows("out", "a.py", OLD))
    assert [sha for sha, _ in _found(query="session reload", since_days=30)] == [
        "in-full",
        "in-sub",
        "in-part",
    ]


def test_a_search_without_words_keeps_the_newest_first_order(search_db) -> None:
    _add(
        [
            {"sha": "first", "path": "src/a.py", "at": "2026-01-01"},
            {"sha": "second", "path": "src/a.py", "at": "2026-02-01"},
        ]
    )
    result = _find_changes_resource(path="src")
    assert [c["sha"] for c in result["commits"]] == ["second", "first"]
    assert "ranking" not in result and "search" not in result
    assert "match" not in result["commits"][0]


# --- the result shape --------------------------------------------------


def test_withheld_names_the_rows_that_the_budget_cut(search_db) -> None:
    _add(
        [
            {
                "sha": f"{n:040d}",
                "subject": f"vanish fix number {n}",
                "description": "Sessions vanish. " + ("detail " * 400),
            }
            for n in range(15)
        ]
    )
    result = _find_changes_resource(query="vanish")
    raw = json.dumps(result)
    assert json.loads(raw) == result
    assert len(json.dumps(result["commits"])) <= _FIND_CHANGES_PAYLOAD_BUDGET
    assert len(raw) < 30_000
    delivered = [c["sha"] for c in result["commits"]]
    withheld = [w["sha"] for w in result["withheld"]]
    assert len(delivered) + len(withheld) == 15
    assert set(delivered) | set(withheld) == {f"{n:040d}" for n in range(15)}
    assert result["omitted"] == len(withheld)
    assert set(result["withheld"][0]) == {"sha", "subject", "match"}
    assert "get_commit" in result["note"]


def test_a_long_query_reports_the_dropped_words(search_db) -> None:
    _add([{"sha": "one", "description": "word0 word1"}])
    result = _find_changes_resource(query=" ".join(f"word{n}" for n in range(14)))
    assert result["words_dropped"] == 2
    assert result["commits"][0]["match"] == "some"


def test_a_damaged_index_answers_with_the_substring_search(search_db, caplog) -> None:
    from sqlalchemy import text

    from whygraph.db import get_engine

    _add(
        [
            {"sha": "older", "description": "The dropdown resets.", "at": "2026-01-01"},
            {"sha": "newer", "subject": "dropdown again", "at": "2026-02-01"},
            {"sha": "partial", "subject": "reset only"},
        ]
    )
    with get_engine().begin() as conn:
        conn.execute(text("DROP TABLE commit_fts_data"))
    result = _find_changes_resource(query="dropdown")
    assert [c["sha"] for c in result["commits"]] == ["newer", "older"]
    assert result["ranking"] == "recency"
    assert result["search"] == {"mode": "keyword", "fallback": "index_error"}
    assert "full-text index" in caplog.text
