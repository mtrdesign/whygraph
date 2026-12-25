"""The search behind Chat's ``find_discussions`` (plan 84, section 5.3)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import whygraph.core as core
import whygraph.db.engine as db_engine
from whygraph.core.config import Config
from whygraph.db import get_session
from whygraph.db.discussion_index import issue_docs, pr_docs, replace_docs
from whygraph.mcp.discussion_search import (
    ROW_BUDGET_CHARS,
    SNIPPET_CHARS,
    find_discussions_resource,
)
from whygraph.mcp.errors import WhyGraphError


def _stamp(days_ago: float = 0) -> str:
    moment = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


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


def _cm(body: str, author: str = "ann", **more) -> dict:
    return {"author": author, "body": body, "created_at": _stamp(3), **more}


def _pr(number: int, **columns) -> None:
    """Store one pull request and its docs, as the crawl does."""
    row = {
        "number": number,
        "title": f"PR {number}",
        "body": None,
        "state": "open",
        "created_at": _stamp(30),
        "updated_at": _stamp(2),
        "merged_at": None,
        "head_sha": "h",
        "base_ref": "main",
        "author": "dev",
        "html_url": "u",
        "labels": "[]",
        "fetched_at": "x",
        "comments": [],
        "review_summaries": [],
        "review_threads": [],
    } | columns
    for key in ("comments", "review_summaries", "review_threads"):
        row[key] = json.dumps(row[key])
    with get_session() as session:
        conn = session.connection()
        conn.exec_driver_sql(
            f"INSERT INTO pull_request ({', '.join(row)}) "
            f"VALUES ({', '.join('?' for _ in row)})",
            tuple(row.values()),
        )
        docs = pr_docs(
            **{
                k: row[k]
                for k in (
                    "number",
                    "title",
                    "body",
                    "author",
                    "created_at",
                    "comments",
                    "review_summaries",
                    "review_threads",
                )
            }
        )
        replace_docs(session, "pr", number, docs)


def _issue(number: int, **columns) -> None:
    row = {
        "number": number,
        "title": f"Issue {number}",
        "body": None,
        "state": "open",
        "created_at": _stamp(30),
        "updated_at": _stamp(2),
        "author": "bob",
        "html_url": "u",
        "labels": "[]",
        "fetched_at": "x",
        "comments": [],
    } | columns
    row["comments"] = json.dumps(row["comments"])
    with get_session() as session:
        conn = session.connection()
        conn.exec_driver_sql(
            f"INSERT INTO issue ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
            tuple(row.values()),
        )
        docs = issue_docs(
            **{
                k: row[k]
                for k in ("number", "title", "body", "author", "created_at", "comments")
            }
        )
        replace_docs(session, "issue", number, docs)


def _crawled(days_ago: float = 0) -> None:
    with get_session() as session:
        for kind in ("pull_request", "issue"):
            session.connection().exec_driver_sql(
                "INSERT INTO forge_crawl_state (kind, repo, watermark, crawled_at, "
                "fields_version) VALUES (?, 'acme/widgets', NULL, ?, 3)",
                (
                    kind,
                    (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat(),
                ),
            )


def _numbers(result: dict) -> list[tuple[str, int]]:
    return [(r["kind"], r["number"]) for r in result["results"]]


# ---------------------------------------------------------------------------
# What a hit is
# ---------------------------------------------------------------------------


def test_words_only_in_a_review_thread_find_the_pr(search_db: Path) -> None:
    """Criterion 1."""
    _crawled()
    _pr(
        12,
        title="Tune the client",
        labels='["perf"]',
        review_threads=[
            {
                "path": "src/client/retry.py",
                "comments": [
                    _cm("why not exponential backoff with jitter here?", "rev")
                ],
            }
        ],
    )
    _pr(13, title="Unrelated")

    result = find_discussions_resource("exponential jitter")

    assert set(result) == {"query", "results", "search", "forge_data_as_of", "omitted"}
    assert result["query"] == "exponential jitter"
    assert result["search"] == {"mode": "keyword"}
    assert result["omitted"] == 0 and result["forge_data_as_of"]
    (row,) = result["results"]
    assert list(row) == [
        "kind",
        "number",
        "title",
        "state",
        "author",
        "updated_at",
        "labels",
        "match",
        "parts_matched",
        "hit",
    ]
    assert (row["kind"], row["number"], row["title"]) == ("pr", 12, "Tune the client")
    assert (row["state"], row["author"], row["labels"]) == ("open", "dev", ["perf"])
    assert (row["match"], row["parts_matched"]) == ("all", 1)
    hit = row["hit"]
    assert (hit["part"], hit["author"], hit["path"]) == (
        "thread",
        "rev",
        "src/client/retry.py",
    )
    assert "exponential backoff" in hit["snippet"] and hit["created_at"]


def test_words_split_over_title_and_comment_are_a_full_match(search_db: Path) -> None:
    """Criterion 2: ``all`` is decided for the item, not for one text part."""
    _pr(1, title="Rework the scheduler", comments=[_cm("this affects pagination too")])
    _pr(2, title="Scheduler docs")
    _issue(3, title="pagination is slow")

    result = find_discussions_resource("scheduler pagination")

    assert _numbers(result)[0] == ("pr", 1)
    by_item = {(r["kind"], r["number"]): r for r in result["results"]}
    assert by_item[("pr", 1)]["match"] == "all"
    assert by_item[("pr", 1)]["parts_matched"] == 2  # the title row and the comment
    assert by_item[("pr", 2)]["match"] == "some"
    assert by_item[("issue", 3)]["match"] == "some"


def test_a_pr_with_many_matching_comments_takes_one_place(search_db: Path) -> None:
    """Criterion 3: the limit counts items."""
    _pr(100, comments=[_cm(f"flamingo remark {n}") for n in range(60)])
    for number in range(1, 11):
        _pr(number, comments=[_cm("one flamingo remark")])

    result = find_discussions_resource("flamingo", limit=8)

    items = _numbers(result)
    assert len(items) == 8 and len(set(items)) == 8
    busy = [r for r in find_discussions_resource("flamingo", limit=25)["results"]]
    assert next(r for r in busy if r["number"] == 100)["parts_matched"] == 60


def test_bot_and_minimized_text_is_never_a_hit(search_db: Path) -> None:
    """Criterion 4."""
    _pr(
        1,
        comments=[_cm("hidden pelican", minimized=True)],
        review_threads=[
            {
                "path": "a.py",
                "comments": [
                    _cm(
                        "automated pelican notice", "linter", bot=True, minimized=False
                    ),
                    _cm("a human reply"),
                ],
            }
        ],
    )

    assert find_discussions_resource("pelican")["results"] == []
    assert _numbers(find_discussions_resource("human reply")) == [("pr", 1)]


def test_a_title_match_ranks_above_a_passing_comment(search_db: Path) -> None:
    """The title has its own row, so a long description does not bury it."""
    _pr(1, title="Add the ocelot cache", body=" ".join(["filler"] * 800))
    _pr(2, title="Other work", comments=[_cm("ocelot, by the way, " + "word " * 40)])

    result = find_discussions_resource("ocelot")

    assert _numbers(result) == [("pr", 1), ("pr", 2)]
    assert result["results"][0]["hit"]["part"] == "title"
    assert result["results"][0]["hit"]["snippet"] == "Add the ocelot cache"
    assert "path" not in result["results"][0]["hit"]


def test_a_merged_pr_reports_merged_and_an_issue_its_own_state(
    search_db: Path,
) -> None:
    _pr(1, title="lynx one", state="closed", merged_at=_stamp(1))
    _pr(2, title="lynx two", state="closed")
    _pr(3, title="lynx three")
    _issue(4, title="lynx four", state="closed")

    states = {
        (r["kind"], r["number"]): r["state"]
        for r in find_discussions_resource("lynx")["results"]
    }
    assert states == {
        ("pr", 1): "merged",
        ("pr", 2): "closed",
        ("pr", 3): "open",
        ("issue", 4): "closed",
    }


# ---------------------------------------------------------------------------
# Filters, limits and budgets
# ---------------------------------------------------------------------------


def test_the_filters(search_db: Path) -> None:
    _pr(1, title="lynx one", state="closed", merged_at=_stamp(1))
    _pr(2, title="lynx two", state="closed")
    _pr(3, title="lynx three", updated_at=_stamp(400))
    _issue(4, title="lynx four", state="closed")
    _issue(5, title="lynx five")

    def found(**kw) -> set:
        return set(_numbers(find_discussions_resource("lynx", **kw)))

    assert found(kind="pr") == {("pr", 1), ("pr", 2), ("pr", 3)}
    assert found(kind="issue") == {("issue", 4), ("issue", 5)}
    assert found(state="merged") == {("pr", 1)}
    assert found(state="closed") == {("pr", 2), ("issue", 4)}  # not the merged one
    assert found(state="open") == {("pr", 3), ("issue", 5)}
    assert found(kind="issue", state="closed") == {("issue", 4)}
    assert ("pr", 3) not in found(since_days=30)
    assert ("pr", 3) in found(since_days=500)
    assert found(kind="PR", state="Open") == {("pr", 3)}  # case is forgiven


@pytest.mark.parametrize(
    "kwargs",
    [{"kind": "commit"}, {"state": "draft"}, {"kind": "issue", "state": "merged"}],
)
def test_a_bad_argument_is_an_error_result(search_db: Path, kwargs: dict) -> None:
    _pr(1, title="lynx")
    result = find_discussions_resource("lynx", **kwargs)
    assert set(result) == {"error"}


@pytest.mark.parametrize("query", [None, "", "   ", "!!! ---", '""'])
def test_a_query_without_a_search_word_is_an_error_result(
    search_db: Path, query: str | None
) -> None:
    assert set(find_discussions_resource(query)) == {"error"}


def test_the_limit_is_clamped(search_db: Path) -> None:
    for number in range(1, 41):
        _pr(number, title=f"heron {number}")

    assert len(find_discussions_resource("heron")["results"]) == 8  # the default
    assert len(find_discussions_resource("heron", limit=0)["results"]) == 1
    many = find_discussions_resource("heron", limit=500)
    assert len(many["results"]) + many["omitted"] == 25


def test_rows_past_the_budget_are_counted_as_omitted(search_db: Path) -> None:
    for number in range(1, 26):
        _pr(
            number,
            title="T" * 250,
            labels=json.dumps([f"label-{n}" * 6 for n in range(8)]),
            comments=[_cm("ibis " + "context " * 60)],
        )

    result = find_discussions_resource("ibis", limit=25)

    assert result["omitted"] > 0
    assert len(result["results"]) + result["omitted"] == 25
    assert len(json.dumps(result["results"])) <= ROW_BUDGET_CHARS


def test_words_past_the_cap_are_reported(search_db: Path) -> None:
    _pr(1, title="w0 w1 w2 w3 w4 w5 w6 w7 w8 w9 w10 w11 w12 w13")

    result = find_discussions_resource(" ".join(f"w{n}" for n in range(14)))

    assert result["words_dropped"] == 2
    assert _numbers(result) == [("pr", 1)]
    assert "words_dropped" not in find_discussions_resource("w1")


def test_a_snippet_is_plain_and_at_most_300_characters(search_db: Path) -> None:
    url = "https://example.test/" + "a" * 80
    _pr(1, comments=[_cm(f"see toucan\n\n{' '.join([url] * 30)}\n  and more")])

    snippet = find_discussions_resource("toucan")["results"][0]["hit"]["snippet"]

    assert len(snippet) <= SNIPPET_CHARS
    assert "\n" not in snippet and "  " not in snippet
    assert "toucan" in snippet


def test_an_fts_operator_in_the_query_is_a_word(search_db: Path) -> None:
    _pr(1, title="puffin OR penguin")
    _pr(2, title="only a puffin")

    result = find_discussions_resource('puffin NOT penguin title:x "')

    assert ("pr", 1) in _numbers(result) and ("pr", 2) in _numbers(result)
    assert find_discussions_resource("NEAR(")["results"] == []


def test_a_quoted_span_is_one_phrase(search_db: Path) -> None:
    _pr(1, comments=[_cm("the retry budget is too small")])
    _pr(2, comments=[_cm("budget for the retry")])

    assert _numbers(find_discussions_resource('"retry budget"')) == [("pr", 1)]


# ---------------------------------------------------------------------------
# The data date
# ---------------------------------------------------------------------------


def test_the_data_date_and_the_warning(search_db: Path) -> None:
    _pr(1, title="lynx")
    without = find_discussions_resource("lynx")
    assert without["forge_data_as_of"] is None
    assert "No GitHub crawl is recorded" in without["freshness_warning"]

    _crawled(days_ago=3)
    old = find_discussions_resource("lynx")
    assert old["forge_data_as_of"] and "3 days old" in old["freshness_warning"]


def test_fresh_data_carries_no_warning(search_db: Path) -> None:
    _crawled()
    _pr(1, title="lynx")
    assert "freshness_warning" not in find_discussions_resource("lynx")


# ---------------------------------------------------------------------------
# A damaged or missing index
# ---------------------------------------------------------------------------


def _drop_fts(root: Path) -> None:
    db_engine._reset_engine()
    conn = sqlite3.connect(root / "wg.db")
    conn.execute("DROP TABLE discussion_fts")
    conn.commit()
    conn.close()


def test_a_dropped_index_falls_back_to_a_substring_search(
    search_db: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Criterion 7: the tool still answers, and logs no word of the query."""
    _pr(
        1,
        title="Old one",
        updated_at=_stamp(9),
        comments=[_cm("the gannet migration " * 30)],
    )
    _pr(2, title="gannet migration plan", updated_at=_stamp(1))
    _pr(3, title="gannet only")
    _issue(4, title="closed gannet migration", state="closed")
    _drop_fts(search_db)

    with caplog.at_level("DEBUG"):
        result = find_discussions_resource("gannet migration")

    assert result["search"] == {"mode": "keyword", "fallback": "index_error"}
    # Every word in one text part, newest item first; all of them "all".
    assert _numbers(result) == [("pr", 2), ("issue", 4), ("pr", 1)]
    assert {r["match"] for r in result["results"]} == {"all"}
    first, _, last = result["results"]
    assert (first["hit"]["part"], first["hit"]["snippet"]) == (
        "title",
        "gannet migration plan",
    )
    assert last["hit"]["part"] == "comment" and last["parts_matched"] == 1
    assert len(last["hit"]["snippet"]) <= SNIPPET_CHARS
    assert "find discussions: the full-text index is unreadable" in caplog.text
    assert "gannet" not in caplog.text and "migration" not in caplog.text

    closed = find_discussions_resource("gannet migration", state="closed")
    assert _numbers(closed) == [("issue", 4)]


def test_the_fallback_treats_a_like_wildcard_as_text(search_db: Path) -> None:
    _pr(1, title="100% done")
    _pr(2, title="100 percent done")
    _drop_fts(search_db)

    assert _numbers(find_discussions_resource("100%")) == [("pr", 1)]


def test_an_unscanned_database_raises_the_unscanned_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    sqlite3.connect(root / "empty.db").close()  # a file with no table
    monkeypatch.setattr(core, "_config", Config(whygraph_db=root / "empty.db"))
    db_engine._reset_engine()
    try:
        with caplog.at_level("WARNING"), pytest.raises(WhyGraphError) as raised:
            find_discussions_resource("gannet")
    finally:
        db_engine._reset_engine()
        core._reset_config()
    assert "missing or unscanned" in str(raised.value)
    assert raised.value.__cause__ is None  # the cause holds the statement
    assert caplog.text == ""
