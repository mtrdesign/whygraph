"""The ranked search behind Chat's ``find_changes`` (plan 75, steps 3 and 9).

The semantic tests use no network: fixed vectors are written straight into
``commit_embedding`` and a fake embedding client answers the query embed.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest

import whygraph.core as core
import whygraph.db.engine as db_engine
from whygraph.core.config import Config
from whygraph.core.context import ProjectContext, use_project
from whygraph.core.usage import UsageRecord, UsageScope, use_usage_sink
from whygraph.mcp import search
from whygraph.mcp.resources import (
    _FIND_CHANGES_PAYLOAD_BUDGET,
    _find_changes_resource,
)
from whygraph.mcp.search import fts_query, parse_query
from whygraph.services.llm import LlmAuthError, LlmError, LlmKeyMissing
from whygraph.services.llm.embedding import (
    EMBED_RATE_LIMITED,
    EMBED_UNREACHABLE,
    EmbeddingClient,
    EmbeddingResponse,
)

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


def _long_rows(count: int = 15) -> None:
    _add(
        [
            {
                "sha": f"{n:040d}",
                "subject": f"vanish fix number {n}",
                "body": "The reason. " + ("why " * 300) if n % 2 else "",
                "description": "Sessions vanish. " + ("detail " * 400),
            }
            for n in range(count)
        ]
    )


def test_the_new_parameters_keep_the_chat_result_byte_identical(search_db) -> None:
    # Plan 76: the defaults are the old constants, so Chat's result does not
    # change by one byte, with and without a `withheld` list.
    _long_rows()
    _add([{"sha": "short", "subject": "a short vanish fix"}])
    for query in ("vanish", "short vanish"):
        before = json.dumps(_find_changes_resource(query=query), default=str)
        after = json.dumps(
            _find_changes_resource(
                query=query,
                payload_budget=_FIND_CHANGES_PAYLOAD_BUDGET,
                description_chars=None,
                body_chars=None,
                fetch_with="get_commit",
            ),
            default=str,
        )
        assert after == before
    assert "body" not in _find_changes_resource(query="vanish")["commits"][0]


def test_a_smaller_budget_keeps_the_rows_inside_it(search_db) -> None:
    _long_rows()
    result = _find_changes_resource(
        query="vanish",
        limit=20,
        payload_budget=10_000,
        description_chars=600,
        body_chars=400,
        fetch_with="`git show <sha>`",
    )
    assert json.loads(json.dumps(result)) == result
    assert len(json.dumps(result["commits"])) <= 10_000
    assert len(result["withheld"]) <= result["omitted"]
    assert result["count"] + result["omitted"] == 15
    for row in result["commits"]:
        assert len(row["llm_description"]) <= 603
        if "body" in row:
            assert len(row["body"]) <= 403
    with_body = [r for r in result["commits"] if int(r["sha"]) % 2]
    without_body = [r for r in result["commits"] if not int(r["sha"]) % 2]
    assert with_body and all(r["body"].startswith("The reason.") for r in with_body)
    assert without_body and all("body" not in r for r in without_body)
    assert "`git show <sha>`" in result["note"] and "get_commit" not in result["note"]


def test_the_note_without_withheld_names_the_fetch_hint(search_db) -> None:
    # Without a query nothing is ranked, so the cut rows are only counted.
    _add([{"sha": f"p{n}", "path": "src/a.py"} for n in range(3)])
    result = _find_changes_resource(
        path="src", payload_budget=1, fetch_with="`git show <sha>`"
    )
    assert result["count"] == 1 and "withheld" not in result
    assert "`git show <sha>`" in result["note"]
    assert "get_commit" not in result["note"]


def test_the_query_is_in_no_log_record(search_db, caplog) -> None:
    import logging

    caplog.set_level(logging.DEBUG)
    _add([{"sha": "one", "subject": "zebra crossing"}])
    _find_changes_resource(query="zebra crossing secretword")
    assert "secretword" not in caplog.text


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
    # Only the class names: a SQLAlchemy error's text holds the statement
    # and its parameters, and so the caller's words.
    assert "DatabaseError" in caplog.text or "OperationalError" in caplog.text
    assert "dropdown" not in caplog.text and "MATCH" not in caplog.text


def test_a_nul_in_the_query_is_dropped_and_the_search_runs(search_db, caplog) -> None:
    _add(
        [
            {"sha": "hit", "subject": "session token cleared"},
            {"sha": "miss", "subject": "unrelated work"},
        ]
    )
    assert parse_query("session\x00 to\x00ken \x00").fts_terms == ("session", "token")
    for query in ("session\x00 token", '"session\x00 token"', "\x00session to\x00ken"):
        result = _find_changes_resource(query=query)
        assert [c["sha"] for c in result["commits"]] == ["hit"]
        assert result["search"] == {"mode": "keyword"}
    assert "full-text index" not in caplog.text


# --- the semantic mode (plan 75, step 9) -------------------------------

SPACE = "openai|default|text-embedding-3-small"
QUERY_VECTOR = [1.0, 0.0, 0.0, 0.0]


class FakeEmbedder(EmbeddingClient):
    """An embedding client with no network: one fixed query vector."""

    provider = "openai"

    def __init__(self) -> None:
        super().__init__(model="text-embedding-3-small")
        self.calls: list[list[str]] = []
        self.options: list[tuple[str, float | None, int | None]] = []
        self.fail: BaseException | None = None
        self.vector = QUERY_VECTOR

    def embed(self, texts, *, purpose, timeout=None, max_retries=None):  # noqa: ANN001, ANN201
        self.calls.append(list(texts))
        self.options.append((purpose, timeout, max_retries))
        if self.fail is not None:
            raise self.fail
        return EmbeddingResponse(
            vectors=np.asarray([self.vector], dtype=np.float32),
            model="text-embedding-3-small-served",
            input_tokens=7,
        )


class CaptureSink:
    """A usage sink that keeps the records; ``blocked`` stops the spend."""

    def __init__(self, blocked: str | None = None) -> None:
        self.scope = UsageScope(source="chat")
        self.records: list[UsageRecord] = []
        self.blocked = blocked

    def record(self, rec: UsageRecord) -> None:
        self.records.append(rec)

    def blocked_scope(self) -> str | None:
        return self.blocked


def _semantic_config(root: Path, search_table: dict | None = None) -> Config:
    table = {"mode": "semantic", "provider": "openai"}
    return Config.from_dict(
        {
            "whygraph_db": str(root / "wg.db"),
            "search": table if search_table is None else search_table,
        },
        root,
    )


TEST_RRF_K = 60
TEST_VECTOR_WEIGHT = 1.0
"""The fusion setting of the tests below, whatever the code ships with.

The expected orders are worked out by hand for these two values, so the tests
set them and stay true when an eval run moves the shipped constants.
"""


def _set_fusion(
    monkeypatch: pytest.MonkeyPatch,
    k: int = TEST_RRF_K,
    weight: float = TEST_VECTOR_WEIGHT,
) -> None:
    monkeypatch.setattr(search, "RRF_K", k)
    monkeypatch.setattr(search, "VECTOR_WEIGHT", weight)


SHIPPED_MIN_COVERAGE = search.MIN_COVERAGE
"""The coverage the vectors need before they rank, as the code ships it.

``semantic_db`` sets the gate to zero, so the small fixtures below (three
vectors for five commits) still reach the fusion. The tests of the gate put
this value back with ``_shipped_coverage``.
"""


def _shipped_coverage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(search, "MIN_COVERAGE", SHIPPED_MIN_COVERAGE)


@pytest.fixture
def semantic_db(search_db, monkeypatch: pytest.MonkeyPatch):
    """``search_db`` in semantic mode on OpenAI, with a fake embedding client.

    The fusion runs at ``TEST_RRF_K`` and ``TEST_VECTOR_WEIGHT``, and the
    coverage gate is open (``MIN_COVERAGE`` is ``0``).
    """
    fake = FakeEmbedder()
    _set_fusion(monkeypatch)
    monkeypatch.setattr(search, "MIN_COVERAGE", 0.0)
    monkeypatch.setattr(core, "_config", _semantic_config(search_db))
    monkeypatch.setattr(search, "make_embedding_client", lambda config=None: fake)
    fake.root = search_db
    return fake


def _vectors(rows: dict[str, list[float] | None], space: str = SPACE) -> None:
    """Write vectors straight into ``commit_embedding``; ``None`` is rejected."""
    from whygraph.db import get_session
    from whygraph.db.models import CommitEmbedding

    with get_session() as session:
        for sha, values in rows.items():
            vector = None
            if values is not None:
                vector = np.asarray(values, dtype="<f4")
                vector = (vector / np.linalg.norm(vector)).astype("<f4")
            session.add(
                CommitEmbedding(
                    sha=sha,
                    model=space,
                    dims=0 if vector is None else int(vector.shape[0]),
                    text_hash="hash",
                    vector=None if vector is None else vector.tobytes(),
                    status="rejected" if vector is None else "ok",
                    embedded_at="2026-07-30T00:00:00+00:00",
                )
            )
        session.commit()


def _fusion_rows() -> None:
    """Three keyword rows in a known order, and three vectors in another."""
    _add(
        [
            {"sha": "kw-a", "subject": "session reload", "at": "2026-07-09"},
            {"sha": "both", "subject": "session reload", "at": "2026-07-08"},
            {"sha": "kw-b", "subject": "session reload", "at": "2026-07-07"},
            {"sha": "vec", "subject": "state lost after refresh", "at": "2026-07-06"},
            {"sha": "none", "subject": "unrelated work"},
        ]
    )
    _vectors(
        {
            "vec": [1.0, 0.0, 0.0, 0.0],
            "both": [0.9, 0.4, 0.0, 0.0],
            "kw-b": [0.5, 0.8, 0.0, 0.0],
        }
    )


def test_semantic_mode_fuses_the_keyword_and_the_vector_lists(semantic_db) -> None:
    _fusion_rows()
    result = _find_changes_resource(query="session reload")
    # Keyword ranks: kw-a 1, both 2, kw-b 3. Vector ranks: vec 1, both 2,
    # kw-b 3. At the tests' setting (k = 60, weight 1): both 2/62, kw-b 2/63,
    # kw-a and vec 1/61 each, and that tie keeps the keyword row first.
    assert [(c["sha"], c["match"]) for c in result["commits"]] == [
        ("both", "all"),
        ("kw-b", "all"),
        ("kw-a", "all"),
        ("vec", "semantic"),
    ]
    assert result["ranking"] == "relevance"
    assert result["search"] == {
        "mode": "semantic",
        "coverage": {"embedded": 3, "total": 5},
    }
    assert semantic_db.calls == [["session reload"]]


def test_fuse_weighs_the_vector_list_and_breaks_ties_by_keyword_then_newest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keyword = [("a", "all"), ("b", "some")]
    _set_fusion(monkeypatch, 60, 1.0)
    assert search.fuse(keyword, ["c", "b", "d"], {"c": "2026-01-01"}) == [
        ("b", "some"),  # 1/62 + 1/62
        ("a", "all"),  # 1/61, the keyword row of the tie
        ("c", "semantic"),  # 1/61
        ("d", "semantic"),  # 1/63
    ]
    # Two rows that only the vectors found, with the same score: the newest.
    _set_fusion(monkeypatch, 60, 0.0)
    assert search.fuse([], ["old", "new"], {"old": "2025", "new": "2026"}) == [
        ("new", "semantic"),
        ("old", "semantic"),
    ]
    # Another setting gives another order: the two constants are read at
    # each call.
    _set_fusion(monkeypatch, 10, 2.0)
    assert [sha for sha, _ in search.fuse(keyword, ["c", "b", "d"])] == [
        "b",  # 1/12 + 2/12
        "c",  # 2/11
        "d",  # 2/13
        "a",  # 1/11
    ]


def test_the_shipped_fusion_constants() -> None:
    # The gate B sweep of plan 75 (2026-12-12) chose k = 10 with vector weight
    # 2 on the tune halves of the eval. A change here needs a new sweep.
    assert (search.RRF_K, search.VECTOR_WEIGHT) == (10, 2.0)


def test_the_keyword_list_is_built_for_fifty_rows_not_for_the_limit(
    semantic_db,
) -> None:
    _add(
        [
            {"sha": "every", "subject": "session reload"},
            {"sha": "partial", "subject": "reload button moved"},
        ]
    )
    _vectors({"partial": [1.0, 0.0, 0.0, 0.0]})
    # A keyword list built for one row holds `every` alone (the partial
    # matches fill a list only while it is short). `partial` would then be a
    # vector-only row that ties with `every` and loses the tie.
    assert _found(query="session reload", limit=1) == [("partial", "some")]


def test_a_vector_match_under_the_path_beats_sixty_closer_ones_outside(
    semantic_db,
) -> None:
    _add(
        [{"sha": f"out{n:02d}", "path": f"docs/{n}.md"} for n in range(60)]
        + [{"sha": "under", "subject": "another thing", "path": "src/ui/a.ts"}]
    )
    _vectors(
        {f"out{n:02d}": [1.0, 0.0, 0.0, 0.0] for n in range(60)}
        | {"under": [0.2, 1.0, 0.0, 0.0]}
    )
    assert _found(query="vanishing state", path="src/ui") == [("under", "semantic")]
    without_path = _found(query="vanishing state", limit=50)
    assert len(without_path) == 50 and ("under", "semantic") not in without_path


def test_a_vector_row_outside_the_filters_is_never_returned(semantic_db) -> None:
    recent = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    _add(
        [
            {"sha": "in", "path": "src/ui/a.ts", "at": recent},
            {"sha": "outside", "path": "docs/a.md", "at": recent},
            {"sha": "off", "path": "src/ui/b.ts", "on_main": 0, "at": recent},
            {"sha": "old", "path": "src/ui/c.ts", "at": OLD},
        ]
    )
    _vectors(
        {sha: [1.0, 0.0, 0.0, 0.0] for sha in ("outside", "off", "old")}
        | {"in": [0.1, 1.0, 0.0, 0.0]}
    )
    assert _found(query="vanishing state", path="src/ui", since_days=30) == [
        ("in", "semantic")
    ]
    assert _found(
        query="vanishing state", area="ui", area_predicates=[("src/ui/%", None)]
    ) == [("old", "semantic"), ("in", "semantic")]
    everywhere = {sha for sha, _ in _found(query="vanishing state")}
    assert everywhere == {"in", "outside", "old"}  # never the off-branch row


def _half_built_index() -> None:
    """Four default-branch commits: one vector, one refused, two without a row."""
    _add(
        [
            {"sha": "embedded", "subject": "state lost after refresh"},
            {"sha": "refused", "subject": "an empty one"},
            {"sha": "new-words", "description": "The session reload is fixed."},
            {"sha": "new-other", "subject": "unrelated work"},
            {"sha": "off", "subject": "a branch", "on_main": 0},
        ]
    )
    _vectors({"embedded": [1.0, 0.0, 0.0, 0.0], "off": [1.0, 0.0, 0.0, 0.0]})
    _vectors({"refused": None})
    _vectors({"new-other": [1.0, 0.0, 0.0, 0.0]}, space="openai|default|another")


def test_a_half_built_index_reports_its_coverage(
    semantic_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    _half_built_index()
    # With the gate open the vectors rank, and the counts are those of the
    # default branch in the current space: never the off-branch row, the
    # refused row or the row of another space.
    result = _find_changes_resource(query="session reload")
    assert result["search"] == {
        "mode": "semantic",
        "coverage": {"embedded": 1, "total": 4},
    }
    # A commit with no vector yet is found by its words.
    assert [(c["sha"], c["match"]) for c in result["commits"]] == [
        ("new-words", "all"),
        ("embedded", "semantic"),
    ]
    assert len(semantic_db.calls) == 1

    # As shipped, half an index (two rows of four) does not rank: the words
    # answer alone, with the same counts and no second query embed.
    _shipped_coverage(monkeypatch)
    result = _find_changes_resource(query="session reload")
    assert result["search"] == {
        "mode": "keyword",
        "fallback": "indexing",
        "coverage": {"embedded": 1, "total": 4},
    }
    assert [(c["sha"], c["match"]) for c in result["commits"]] == [("new-words", "all")]
    assert len(semantic_db.calls) == 1


def test_the_shipped_minimum_coverage() -> None:
    assert SHIPPED_MIN_COVERAGE == 0.9


def test_a_partial_index_never_puts_its_vectors_above_the_exact_match(
    semantic_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The sync embeds the newest commits first. With 12 of 40 embedded, the
    # nearest vectors are only the nearest of those 12; before the gate they
    # took the first places and the one commit with the words came after.
    _shipped_coverage(monkeypatch)
    _add(
        [
            {
                "sha": f"new{n:02d}",
                "subject": f"unrelated work {n}",
                "at": f"2026-08-{n + 1:02d}T00:00:00+00:00",
            }
            for n in range(12)
        ]
        + [
            {"sha": f"old{n:02d}", "subject": f"older work {n}", "at": OLD}
            for n in range(27)
        ]
        + [{"sha": "exact", "subject": "session reload fixed", "at": OLD}]
    )
    _vectors({f"new{n:02d}": [1.0, 0.1 * n, 0.0, 0.0] for n in range(12)})
    asked: list[str] = []
    with use_project(_bound(semantic_db.root, lambda: asked.append("sync"))):
        result = _find_changes_resource(query="session reload")
    assert [(c["sha"], c["match"]) for c in result["commits"]] == [("exact", "all")]
    assert result["search"] == {
        "mode": "keyword",
        "fallback": "indexing",
        "coverage": {"embedded": 12, "total": 40},
    }
    assert semantic_db.calls == []  # no query embed
    assert asked == ["sync"]  # the sync is still asked to go on


def test_the_vectors_rank_from_ninety_percent_coverage(
    semantic_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    _shipped_coverage(monkeypatch)
    _add(
        [{"sha": f"c{n}", "subject": f"unrelated work {n}"} for n in range(8)]
        + [
            {"sha": "words", "subject": "session reload"},
            {"sha": "meaning", "subject": "state lost after refresh"},
        ]
    )
    _vectors({f"c{n}": [0.0, 1.0, 0.0, 0.0] for n in range(6)})
    _vectors({"meaning": [1.0, 0.0, 0.0, 0.0], "c6": None})
    # Seven vectors and one refused row of ten: 80 percent.
    result = _find_changes_resource(query="session reload")
    assert result["search"] == {
        "mode": "keyword",
        "fallback": "indexing",
        "coverage": {"embedded": 7, "total": 10},
    }
    assert semantic_db.calls == []
    # One more row, and a refused row counts as much as a vector: 90 percent.
    _vectors({"c7": None})
    result = _find_changes_resource(query="session reload", limit=2)
    assert result["search"] == {
        "mode": "semantic",
        "coverage": {"embedded": 7, "total": 10},
    }
    assert [(c["sha"], c["match"]) for c in result["commits"]] == [
        ("words", "all"),
        ("meaning", "semantic"),
    ]
    assert len(semantic_db.calls) == 1


def test_a_filter_set_of_three_chunks_ranks_like_one_pass(search_db) -> None:
    from whygraph.db import get_session
    from whygraph.db.models import CommitEmbedding

    # Whole numbers, so every score is exact and many of them tie: the cut
    # must fall by the newest rule whatever chunk a row came in.
    count = 2 * search.VECTOR_CHUNK + 137
    rng = np.random.default_rng(75)
    values = rng.integers(0, 4, size=(count, 4)).astype("<f4")
    days = rng.integers(1, 28, size=count)
    _add(
        [
            {"sha": f"s{n:05d}", "at": f"2026-07-{days[n]:02d}T00:00:00+00:00"}
            for n in range(count)
        ]
        + [{"sha": "off", "on_main": 0}]
    )
    with get_session() as session:
        for n in range(count):
            if n % 97 == 0:
                continue  # some commits have no vector
            session.add(
                CommitEmbedding(
                    sha=f"s{n:05d}",
                    model=SPACE,
                    dims=4,
                    text_hash="hash",
                    vector=values[n].tobytes(),
                    status="ok",
                    embedded_at="2026-07-30T00:00:00+00:00",
                )
            )
        session.commit()
    query = np.asarray([1.0, 2.0, 0.0, 1.0], dtype=np.float32)
    expected = sorted(
        (n for n in range(count) if n % 97),
        key=lambda n: (-float(values[n] @ query), -int(days[n]), n),
    )
    from whygraph.db.models import Commit

    conditions = [Commit.on_default_branch == 1]
    with get_session() as session:
        for want in (1, 50, search.VECTOR_CHUNK + 3):
            shas, authored_at = search.vector_ranked(
                session, SPACE, query, conditions, count=want
            )
            assert shas == [f"s{n:05d}" for n in expected[:want]]
        assert len(authored_at) == count  # every commit inside the filters


def test_a_vector_of_another_length_is_not_scored(semantic_db) -> None:
    _add([{"sha": "four"}, {"sha": "three"}])
    _vectors({"four": [0.5, 0.5, 0.0, 0.0], "three": [1.0, 0.0, 0.0]})
    assert _found(query="vanishing state") == [("four", "semantic")]


def _tier_fixture() -> list[tuple[str, str]]:
    """The three-tier rows, one vector, and what keyword mode returns."""
    _add(
        [
            {"sha": "partial", "subject": "reload button moved", "at": "2026-07-09"},
            {"sha": "substring", "subject": "presession reload", "at": "2026-07-08"},
            {
                "sha": "full",
                "description": "The session token is cleared on reload.",
                "at": "2026-07-01",
            },
            {"sha": "vec", "subject": "state lost after refresh"},
        ]
    )
    return [("full", "all"), ("substring", "all"), ("partial", "some")]


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (LlmKeyMissing("no key"), "no_key"),
        (LlmAuthError("openai embeddings error: HTTP 401"), "no_key"),
        (LlmError("timed out", code=EMBED_UNREACHABLE), "timeout"),
        (LlmError("openai embeddings error: HTTP 500"), "provider_error"),
        (LlmError("HTTP 429", code=EMBED_RATE_LIMITED), "provider_error"),
        (RuntimeError("anything else"), "provider_error"),
    ],
)
def test_a_failed_query_embed_answers_with_the_keyword_result(
    semantic_db, failure: BaseException, reason: str
) -> None:
    keyword_rows = _tier_fixture()
    _vectors({"vec": [1.0, 0.0, 0.0, 0.0]})
    semantic_db.fail = failure
    result = _find_changes_resource(query="session reload")
    assert [(c["sha"], c["match"]) for c in result["commits"]] == keyword_rows
    assert result["ranking"] == "relevance"
    assert result["search"] == {
        "mode": "keyword",
        "fallback": reason,
        "coverage": {"embedded": 1, "total": 4},
    }
    assert len(semantic_db.calls) == 1


@pytest.mark.parametrize(
    "search_table",
    [
        {"mode": "semantic"},  # no provider
        {"mode": "semantic", "provider": "ollama"},  # no model, no default
    ],
)
def test_an_unusable_search_table_answers_no_key_without_a_call(
    semantic_db, monkeypatch: pytest.MonkeyPatch, search_table: dict
) -> None:
    keyword_rows = _tier_fixture()
    _vectors({"vec": [1.0, 0.0, 0.0, 0.0]})
    monkeypatch.setattr(
        core, "_config", _semantic_config(semantic_db.root, search_table)
    )
    result = _find_changes_resource(query="session reload")
    assert [(c["sha"], c["match"]) for c in result["commits"]] == keyword_rows
    assert result["search"] == {"mode": "keyword", "fallback": "no_key"}
    assert semantic_db.calls == []


def test_no_vector_in_the_space_answers_indexing_without_a_call(semantic_db) -> None:
    keyword_rows = _tier_fixture()
    _vectors({"vec": [1.0, 0.0, 0.0, 0.0]}, space="openai|default|another")
    result = _find_changes_resource(query="session reload")
    assert [(c["sha"], c["match"]) for c in result["commits"]] == keyword_rows
    assert result["search"] == {
        "mode": "keyword",
        "fallback": "indexing",
        "coverage": {"embedded": 0, "total": 4},
    }
    assert semantic_db.calls == []


def test_an_exhausted_budget_answers_budget_without_a_call(semantic_db) -> None:
    keyword_rows = _tier_fixture()
    _vectors({"vec": [1.0, 0.0, 0.0, 0.0]})
    sink = CaptureSink(blocked="project")
    with use_usage_sink(sink):
        result = _find_changes_resource(query="session reload")
    assert [(c["sha"], c["match"]) for c in result["commits"]] == keyword_rows
    assert result["search"] == {
        "mode": "keyword",
        "fallback": "budget",
        "coverage": {"embedded": 1, "total": 4},
    }
    assert semantic_db.calls == [] and sink.records == []


def test_the_query_embed_has_a_three_second_timeout_and_no_retries(
    semantic_db,
) -> None:
    _fusion_rows()
    _find_changes_resource(query="  session   reload ")
    assert semantic_db.calls == [["session reload"]]
    assert semantic_db.options == [("query", 3.0, 0)]


def test_the_query_embed_is_recorded_once_with_the_task_embed(semantic_db) -> None:
    _fusion_rows()
    sink = CaptureSink()
    with use_usage_sink(sink):
        _find_changes_resource(query="session reload")
    assert len(sink.records) == 1
    record = sink.records[0]
    assert record.task == "embed"
    assert (record.provider, record.model_requested) == (
        "openai",
        "text-embedding-3-small",
    )
    assert record.model_served == "text-embedding-3-small-served"
    assert record.input_tokens == 7 and record.output_tokens is None
    assert record.subject == "search-query"  # never the query text


def test_a_failed_query_embed_records_no_usage(semantic_db) -> None:
    _fusion_rows()
    semantic_db.fail = LlmError("timed out", code=EMBED_UNREACHABLE)
    sink = CaptureSink()
    with use_usage_sink(sink):
        _find_changes_resource(query="session reload")
    assert sink.records == []


def test_a_query_embed_that_was_answered_but_is_unusable_is_recorded(
    semantic_db,
) -> None:
    _fusion_rows()
    failure = LlmError("openai embeddings error: malformed response")
    failure.billed = EmbeddingResponse(
        vectors=np.zeros((0, 0), dtype=np.float32),
        model="text-embedding-3-small-served",
        input_tokens=7,
    )
    semantic_db.fail = failure
    sink = CaptureSink()
    with use_usage_sink(sink):
        result = _find_changes_resource(query="session reload")
    assert result["search"]["fallback"] == "provider_error"
    assert len(sink.records) == 1
    record = sink.records[0]
    assert (record.task, record.subject) == ("embed", "search-query")
    assert record.model_served == "text-embedding-3-small-served"
    assert record.input_tokens == 7


def _bound(root: Path, request) -> ProjectContext:  # noqa: ANN001
    return ProjectContext(
        slug="demo",
        root=root,
        config=_semantic_config(root),
        request_embed_sync=request,
    )


def test_a_commit_without_a_vector_requests_a_sync_through_the_seam(
    semantic_db,
) -> None:
    _fusion_rows()  # `kw-a` and `none` have no vector
    asked: list[str] = []
    with use_project(_bound(semantic_db.root, lambda: asked.append("sync"))):
        result = _find_changes_resource(query="session reload")
    assert result["search"]["mode"] == "semantic"
    assert asked == ["sync"]


def test_the_indexing_fallback_requests_a_sync_too(semantic_db) -> None:
    _tier_fixture()
    asked: list[str] = []
    with use_project(_bound(semantic_db.root, lambda: asked.append("sync"))):
        result = _find_changes_resource(query="session reload")
    assert result["search"]["fallback"] == "indexing"
    assert asked == ["sync"]


@pytest.mark.parametrize(
    ("block", "fallback"),
    [
        ("role", "not_permitted"),
        ("org_suspended", "not_permitted"),
        ("budget_exceeded", "budget"),
    ],
)
def test_a_caller_who_may_not_spend_gets_keyword_rows_without_a_call(
    semantic_db, block: str, fallback: str
) -> None:
    # Plan 76: a viewer's search through /api/v1 must not pay for a query
    # embed, and must not start a sync either (not even a System one).
    _fusion_rows()
    asked: list[str] = []
    context = replace(
        _bound(semantic_db.root, lambda: asked.append("sync")),
        llm_allowed=False,
        llm_block=block,
    )
    with use_project(context):
        result = _find_changes_resource(query="session reload")
    assert result["search"] == {"mode": "keyword", "fallback": fallback}
    assert all(c["match"] != "semantic" for c in result["commits"])
    assert semantic_db.calls == [] and asked == []


def test_no_sync_is_requested_when_every_commit_has_a_row(semantic_db) -> None:
    _fusion_rows()
    # A rejected row is a row: only the sync decides when to try it again.
    _vectors({"kw-a": [0.0, 1.0, 0.0, 0.0], "none": None})
    asked: list[str] = []
    with use_project(_bound(semantic_db.root, lambda: asked.append("sync"))):
        result = _find_changes_resource(query="session reload")
    assert result["search"] == {
        "mode": "semantic",
        "coverage": {"embedded": 4, "total": 5},
    }
    assert asked == []


def test_no_sync_is_requested_after_a_provider_failure(semantic_db) -> None:
    _fusion_rows()
    semantic_db.fail = LlmError("timed out", code=EMBED_UNREACHABLE)
    asked: list[str] = []
    with use_project(_bound(semantic_db.root, lambda: asked.append("sync"))):
        result = _find_changes_resource(query="session reload")
    assert result["search"]["fallback"] == "timeout"
    assert asked == []


def test_an_error_from_the_seam_never_fails_the_search(semantic_db, caplog) -> None:
    _fusion_rows()

    def broken() -> None:
        raise RuntimeError("the portal is going down")

    with use_project(_bound(semantic_db.root, broken)):
        result = _find_changes_resource(query="session reload")
    assert [c["sha"] for c in result["commits"]] == ["both", "kw-b", "kw-a", "vec"]
    assert "could not request an embedding sync" in caplog.text
    assert "going down" not in caplog.text


def test_keyword_mode_makes_no_embedding_call(
    search_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    def never(*_args, **_kwargs):  # noqa: ANN002, ANN003, ANN202
        raise AssertionError("keyword mode built an embedding client")

    monkeypatch.setattr(search, "make_embedding_client", never)
    monkeypatch.setattr(search, "space_key", never)
    monkeypatch.setattr(search, "coverage", never)
    _fusion_rows()
    result = _find_changes_resource(query="session reload")
    assert [(c["sha"], c["match"]) for c in result["commits"]] == [
        ("kw-a", "all"),
        ("both", "all"),
        ("kw-b", "all"),
    ]
    assert result["search"] == {"mode": "keyword"}


def test_semantic_mode_without_words_makes_no_embedding_call(semantic_db) -> None:
    _add([{"sha": "one", "path": "src/a.py"}])
    _vectors({"one": [1.0, 0.0, 0.0, 0.0]})
    result = _find_changes_resource(path="src")
    assert [c["sha"] for c in result["commits"]] == ["one"]
    assert "search" not in result and semantic_db.calls == []


def _drop_the_index() -> None:
    from sqlalchemy import text

    from whygraph.db import get_engine

    with get_engine().begin() as conn:
        conn.execute(text("DROP TABLE commit_fts_data"))


def test_a_damaged_index_in_semantic_mode_keeps_the_vectors(semantic_db) -> None:
    _fusion_rows()
    _drop_the_index()
    result = _find_changes_resource(query="session reload")
    # The substring tier stands in for the keyword list, newest first, and
    # the fusion still runs.
    assert [(c["sha"], c["match"]) for c in result["commits"]] == [
        ("both", "all"),
        ("kw-b", "all"),
        ("kw-a", "all"),
        ("vec", "semantic"),
    ]
    assert result["ranking"] == "relevance"
    assert result["search"] == {
        "mode": "semantic",
        "coverage": {"embedded": 3, "total": 5},
        "keyword_fallback": "index_error",
    }


def test_a_damaged_index_and_a_fallback_answer_by_recency(semantic_db) -> None:
    _fusion_rows()
    _drop_the_index()
    semantic_db.fail = LlmError("timed out", code=EMBED_UNREACHABLE)
    result = _find_changes_resource(query="session reload")
    assert [c["sha"] for c in result["commits"]] == ["kw-a", "both", "kw-b"]
    assert result["ranking"] == "recency"
    assert result["search"] == {
        "mode": "keyword",
        "fallback": "timeout",
        "coverage": {"embedded": 3, "total": 5},
        "keyword_fallback": "index_error",
    }
