"""Tests for the WhyGraph MCP read-only resources.

Each test seeds an isolated WhyGraph DB via ``whygraph_db_initialized``
and exercises a single resource. Happy-path tests call the resource
functions directly (they're plain Python — same convention as the
evidence-tool tests) and one registration test reads through
``mcp.read_resource`` to confirm the URI binding, mime type, and
JSON-encoding round-trip work end to end.
"""

from __future__ import annotations

import asyncio
import json
import math
from pathlib import Path

import pytest

from whygraph.db import get_session
from whygraph.db.forge_links import rebuild_mentions, rebuild_pr_commits
from whygraph.db.models import Author, Commit, Issue, PRIssueLink, PullRequest
from whygraph.mcp.errors import WhyGraphError
from whygraph.mcp.resources import (
    _clipped_entries,
    _commit_resource,
    _conversation_entries,
    _issue_resource,
    _pr_resource,
    _repo_overview_resource,
)


# ---- row builders --------------------------------------------------------


def _db_commit(
    sha: str,
    *,
    subject: str = "a change",
    committed_at: str = "2026-01-01T00:00:00+00:00",
    authored_at: str | None = None,
    parent_shas: str = "",
    author_name: str = "Test User",
    author_email: str = "tester@example.com",
    body: str = "Some body.",
    llm_description: str | None = "Mechanical diff summary.",
    files_changed: int = 1,
    insertions: int = 1,
    deletions: int = 0,
    scanned_at: str = "2026-05-01T00:00:00+00:00",
    refactor_score: int = 0,
) -> Commit:
    row = Commit(
        sha=sha,
        parent_shas=parent_shas,
        author_name=author_name,
        author_email=author_email,
        authored_at=authored_at or committed_at,
        committed_at=committed_at,
        subject=subject,
        body=body,
        files_changed=files_changed,
        insertions=insertions,
        deletions=deletions,
        scanned_at=scanned_at,
        llm_description=llm_description,
    )
    row.refactor_score = refactor_score
    return row


def _db_pr(
    *,
    number: int,
    merge_commit_sha: str | None = None,
    commit_titles: str = "[]",
    comments: str = "[]",
    labels: str = '["enhancement"]',
    head_sha: str = "headsha",
    fetched_at: str = "2026-02-02T00:00:00+00:00",
    body: str | None = "PR body.",
) -> PullRequest:
    return PullRequest(
        number=number,
        title="A pull request",
        body=body,
        state="merged",
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-02-01T00:00:00+00:00",
        merged_at="2026-02-01T00:00:00+00:00",
        merge_commit_sha=merge_commit_sha,
        head_sha=head_sha,
        base_ref="main",
        author="octocat",
        html_url=f"https://example.com/pr/{number}",
        labels=labels,
        fetched_at=fetched_at,
        commit_titles=commit_titles,
        comments=comments,
    )


def _db_issue(
    *,
    number: int,
    labels: str = '["bug"]',
    fetched_at: str = "2026-02-02T00:00:00+00:00",
) -> Issue:
    return Issue(
        number=number,
        title="An issue",
        body="Issue body.",
        state="closed",
        created_at="2025-12-01T00:00:00+00:00",
        updated_at="2026-02-01T00:00:00+00:00",
        author="reporter",
        html_url=f"https://example.com/issue/{number}",
        labels=labels,
        fetched_at=fetched_at,
    )


# ---- registration / discoverability --------------------------------------


def test_resources_registered() -> None:
    """The four resources are reachable through the live FastMCP server."""
    from whygraph.mcp.server import mcp

    concrete = asyncio.run(mcp.list_resources())
    templates = asyncio.run(mcp.list_resource_templates())

    assert {r.name for r in concrete} == {"whygraph_repo_overview"}
    assert {t.uriTemplate for t in templates} == {
        "whygraph://commit/{sha}",
        "whygraph://pr/{number}",
        "whygraph://issue/{number}",
        "whygraph://note/{id}",
        "whygraph://plan/{stem}",
        "whygraph://plan/{stem}/section/{n}",
    }


def test_repo_overview_round_trips_through_mcp(
    whygraph_db_initialized: Path,
) -> None:
    """Reading via ``mcp.read_resource`` returns JSON content with the
    declared mime type — confirms the full FastMCP pipeline is wired up."""
    from whygraph.mcp.server import mcp

    contents = list(asyncio.run(mcp.read_resource("whygraph://repo/overview")))
    assert len(contents) == 1
    assert contents[0].mime_type == "application/json"
    payload = json.loads(contents[0].content)
    assert payload["counts"]["commits"] == 0


# ---- commit resource -----------------------------------------------------


def test_commit_resource_via_merge_commit_sha(
    whygraph_db_initialized: Path,
) -> None:
    sha = "a" * 40
    with get_session() as session:
        session.add(_db_commit(sha))
        session.add(_db_pr(number=5, merge_commit_sha=sha))
        session.flush()
        rebuild_pr_commits(session.connection())

    result = _commit_resource(sha)

    assert result["commit"]["sha"] == sha
    assert result["commit"]["refactor_score"] == 0
    assert [pr["number"] for pr in result["linked_prs"]] == [5]
    pr = result["linked_prs"][0]
    # Heavy JSON blobs must be omitted from nested PR views.
    assert "commit_titles" not in pr
    assert "comments" not in pr
    assert pr["labels"] == ["enhancement"]


def test_commit_resource_via_commit_titles_match(
    whygraph_db_initialized: Path,
) -> None:
    sha = "b" * 40
    commit_titles_blob = json.dumps([{"oid": sha, "messageHeadline": "x"}])
    with get_session() as session:
        session.add(_db_commit(sha))
        # No merge_commit_sha / head_sha match — only commit_titles ties them.
        session.add(_db_pr(number=7, commit_titles=commit_titles_blob))
        session.flush()
        rebuild_pr_commits(session.connection())

    result = _commit_resource(sha)
    assert [pr["number"] for pr in result["linked_prs"]] == [7]


def test_commit_resource_not_found(whygraph_db_initialized: Path) -> None:
    assert _commit_resource("deadbeef") == {
        "error": "not_found",
        "sha": "deadbeef",
    }


# ---- pr resource ---------------------------------------------------------


def test_pr_resource_includes_full_blobs(
    whygraph_db_initialized: Path,
) -> None:
    """A direct PR read decodes ``commit_titles`` and ``comments`` as lists."""
    commit_titles = json.dumps([{"oid": "c" * 40, "messageHeadline": "first"}])
    comments = json.dumps([{"author": "alice", "body": "lgtm"}])
    with get_session() as session:
        session.add(_db_pr(number=42, commit_titles=commit_titles, comments=comments))

    result = _pr_resource(42)
    pr = result["pull_request"]
    assert pr["number"] == 42
    assert pr["commit_titles"] == [{"oid": "c" * 40, "messageHeadline": "first"}]
    assert pr["comments"] == [{"author": "alice", "body": "lgtm"}]
    assert result["closing_issues"] == []


def test_pr_resource_caps_comments(whygraph_db_initialized: Path) -> None:
    """80 comments come back as the first 5 and the newest 45, with ``omitted``."""
    comments = [{"author": "a", "body": f"c{i}"} for i in range(80)]
    comments[0]["body"] = "x" * 4100
    with get_session() as session:
        session.add(_db_pr(number=43, comments=json.dumps(comments)))

    pr = _pr_resource(43)["pull_request"]
    assert [c["body"] for c in pr["comments"][1:]] == [
        f"c{i}" for i in [*range(1, 5), *range(35, 80)]
    ]
    assert pr["comments"][0]["body"] == "x" * 4000 + "..."
    assert pr["omitted"] == {
        "comments": 30,
        "comment_chars": 100,
        "review_summaries": 0,
        "review_comments": 0,
        "review_comment_chars": 0,
    }


def _bodies(*sizes: int) -> list[dict]:
    """Entries whose body starts with its position and has the given length."""
    return [{"body": f"{i:03d}".ljust(n, "x")} for i, n in enumerate(sizes)]


def _positions(entries: list) -> list[int]:
    return [int(e["body"][:3]) for e in entries]


def test_conversation_entries_keeps_all_that_fit() -> None:
    entries = [{"body": "a", "trusted": True}, "odd", {"body": None}]
    assert _conversation_entries(entries, 50, 1000) == (
        [{"body": "a"}, "odd", {"body": None}],
        0,
    )


def test_conversation_entries_stops_the_newest_run_at_the_budget() -> None:
    """A big entry ends the walk: no older small one is taken past it."""
    entries = _bodies(*[100] * 7, 100, 11_000, 900, 900)
    kept, _ = _conversation_entries(entries, 50, 20_000)
    assert _positions(kept) == [0, 1, 2, 3, 4, 9, 10]
    # The budget bounds the count too, even under the count limit.
    kept, _ = _conversation_entries(_bodies(*[900] * 100), 50, 4000)
    assert _positions(kept) == [*range(5), *range(92, 100)]


def test_conversation_entries_always_keeps_the_head_and_the_newest() -> None:
    entries = _bodies(*[5000] * 10)
    kept, clipped = _conversation_entries(entries, 50, 4000)
    assert _positions(kept) == [0, 1, 2, 3, 4, 9]
    assert clipped == 6 * 1000
    assert all(len(e["body"]) == 4003 for e in kept)


@pytest.mark.parametrize("limit", [0, 3, 5, 6])
@pytest.mark.parametrize("count", [2, 5, 6, 30])
def test_entry_helpers_at_small_limits(limit: int, count: int) -> None:
    entries = _bodies(*[10] * count)

    first, _ = _clipped_entries(entries, limit, 1000)
    assert _positions(first) == list(range(min(limit, count)))

    kept, _ = _conversation_entries(entries, limit, 1000)
    positions = _positions(kept)
    assert len(positions) == min(limit, count) == len(set(positions))
    if limit > 5 and count > limit:
        assert positions == [0, 1, 2, 3, 4, count - 1]


def test_pr_resource_no_omitted_when_small(whygraph_db_initialized: Path) -> None:
    with get_session() as session:
        session.add(_db_pr(number=44, comments=json.dumps([{"body": "ok"}])))
    assert "omitted" not in _pr_resource(44)["pull_request"]


def test_pr_resource_closing_issues(whygraph_db_initialized: Path) -> None:
    with get_session() as session:
        session.add(_db_pr(number=11))
        session.add(_db_issue(number=99))
        session.add(_db_issue(number=100))
        session.add(PRIssueLink(pr_number=11, issue_number=99, link_kind="closes"))
        session.add(PRIssueLink(pr_number=11, issue_number=100, link_kind="closes"))

    result = _pr_resource(11)
    assert [issue["number"] for issue in result["closing_issues"]] == [99, 100]
    assert result["closing_issues"][0]["labels"] == ["bug"]


def test_pr_resource_link_kind_other_than_closes_is_ignored(
    whygraph_db_initialized: Path,
) -> None:
    with get_session() as session:
        session.add(_db_pr(number=12))
        session.add(_db_issue(number=200))
        session.add(PRIssueLink(pr_number=12, issue_number=200, link_kind="mentions"))

    result = _pr_resource(12)
    assert result["closing_issues"] == []


def test_pr_resource_not_found(whygraph_db_initialized: Path) -> None:
    assert _pr_resource(404) == {"error": "not_found", "number": 404}


# ---- issue resource ------------------------------------------------------


def test_issue_resource_closing_prs(whygraph_db_initialized: Path) -> None:
    with get_session() as session:
        session.add(_db_issue(number=55))
        session.add(_db_pr(number=21))
        session.add(_db_pr(number=22))
        session.add(PRIssueLink(pr_number=21, issue_number=55, link_kind="closes"))
        session.add(PRIssueLink(pr_number=22, issue_number=55, link_kind="closes"))

    result = _issue_resource(55)
    assert result["issue"]["number"] == 55
    assert [pr["number"] for pr in result["closing_prs"]] == [21, 22]
    # Nested PR views drop the heavy blobs.
    assert "commit_titles" not in result["closing_prs"][0]
    assert "comments" not in result["closing_prs"][0]


def _review_thread(path: str, *bodies: str, bot_opener: bool = False) -> dict:
    """A stored review thread (plan 62 section 5), anchor included."""
    comments = [
        {"author": "jane", "body": body, "created_at": "2026-01-02T00:00:00Z"}
        for body in bodies
    ]
    if bot_opener and comments:
        comments[0] = {
            **comments[0],
            "author": "copilot",
            "bot": True,
            "minimized": False,
        }
    return {
        "path": path,
        "original_line": 4,
        "anchor": {"lines": ["return compute_the_value(x)"], "added": True},
        "resolved": True,
        "outdated": False,
        "comments": comments,
        "comments_total": len(comments),
    }


def test_pr_resource_drops_the_stored_trusted_flag(
    whygraph_db_initialized: Path,
) -> None:
    with get_session() as session:
        pr = _db_pr(
            number=47,
            comments=json.dumps([{"author": "a", "body": "c", "trusted": True}]),
        )
        pr.review_summaries = json.dumps(
            [{"author": "o", "state": "APPROVED", "body": "ok", "trusted": False}]
        )
        thread = _review_thread("a.py", "q?")
        thread["comments"][0]["trusted"] = True
        pr.review_threads = json.dumps([thread])
        session.add(pr)

    payload = _pr_resource(47)["pull_request"]

    assert payload["comments"][0]["body"] == "c"
    assert payload["review_summaries"][0]["body"] == "ok"
    assert payload["review_threads"][0]["comments"][0]["body"] == "q?"
    assert "trusted" not in json.dumps(payload)


def test_pr_resource_review_discussion_before_comments(
    whygraph_db_initialized: Path,
) -> None:
    """Summaries and every file's threads, no anchor, ahead of ``comments``."""
    with get_session() as session:
        pr = _db_pr(number=46, comments=json.dumps([{"author": "a", "body": "c"}]))
        pr.review_summaries = json.dumps(
            [{"author": "omar", "state": "APPROVED", "body": "ok", "submitted_at": "t"}]
        )
        pr.review_threads = json.dumps(
            [
                _review_thread("a.py", "q?", "because", bot_opener=True),
                _review_thread("b.py", "other file"),
            ]
        )
        session.add(pr)

    payload = _pr_resource(46)["pull_request"]

    keys = list(payload)
    assert keys[-4:] == [
        "commit_titles",
        "review_summaries",
        "review_threads",
        "comments",
    ]
    assert payload["review_summaries"][0]["body"] == "ok"
    threads = payload["review_threads"]
    assert [t["path"] for t in threads] == ["a.py", "b.py"]
    assert all("anchor" not in t and "current" not in t for t in threads)
    opener = threads[0]["comments"][0]
    assert opener["bot"] is True and opener["minimized"] is False
    assert "bot" not in threads[0]["comments"][1]
    assert "omitted" not in payload


def test_pr_resource_caps_review_discussion(whygraph_db_initialized: Path) -> None:
    from whygraph.mcp.resources import PR_COMMENTS_MAX

    long = "r" * 1010
    with get_session() as session:
        pr = _db_pr(number=47)
        pr.review_summaries = json.dumps(
            [{"author": "o", "body": long}] + [{"author": "o", "body": "s"}] * 59
        )
        pr.review_threads = json.dumps(
            [_review_thread("a.py", long, *["c"] * 9)]
            + [_review_thread("a.py", *["c"] * 10) for _ in range(5)]
        )
        session.add(pr)

    payload = _pr_resource(47)["pull_request"]

    assert len(payload["review_summaries"]) == PR_COMMENTS_MAX
    assert payload["review_summaries"][0]["body"] == "r" * 1000 + "..."
    per_thread = [len(t["comments"]) for t in payload["review_threads"]]
    assert per_thread == [10, 10, 10, 10, 10]
    assert payload["review_threads"][0]["comments"][0]["body"] == "r" * 1000 + "..."
    assert payload["omitted"] == {
        "comments": 0,
        "comment_chars": 0,
        "review_summaries": 10,
        "review_comments": 10,
        "review_comment_chars": 20,
    }


def test_issue_resource_carries_comments_and_nested_stays_compact(
    whygraph_db_initialized: Path,
) -> None:
    comments = [{"author": "a", "body": "x" * 1005}] + [
        {"author": "b", "body": "y"}
    ] * 59
    with get_session() as session:
        issue = _db_issue(number=56)
        issue.comments = json.dumps(comments)
        session.add(issue)
        session.add(_db_pr(number=23))
        session.add(PRIssueLink(pr_number=23, issue_number=56, link_kind="closes"))

    direct = _issue_resource(56)["issue"]
    nested = _pr_resource(23)["closing_issues"][0]

    assert len(direct["comments"]) == 50
    assert direct["comments"][0]["body"] == "x" * 1000 + "..."
    assert direct["omitted"] == {"comments": 10, "comment_chars": 5}
    assert nested["number"] == 56
    assert "comments" not in nested and "omitted" not in nested


def _keys_before(payload: dict, key: str) -> list[str]:
    keys = list(payload)
    return keys[keys.index(key) - 2 : keys.index(key)]


def test_mentions_both_ways_and_key_order(whygraph_db_initialized: Path) -> None:
    """Plan 85 criterion 5: a PR body, a thread comment and a commit message."""
    own, other = "a" * 40, "b" * 40
    with get_session() as session:
        session.add(_db_issue(number=60))
        session.add(_db_pr(number=61, body="Part of #60, see #99999."))
        threaded = _db_pr(
            number=62,
            body=None,
            commit_titles=json.dumps([{"oid": own, "messageHeadline": "h"}]),
        )
        threaded.review_threads = json.dumps(
            [_review_thread("a.py", "is this #60?", "see #61 and #62")]
        )
        session.add(threaded)
        session.add(_db_commit(own, subject="squash (#62)", body="Fixes #60"))
        session.add(_db_commit(other, subject="follow up", body="Refs #60, #62"))
        session.flush()
        rebuild_pr_commits(session.connection())
        rebuild_mentions(session.connection())

    issue = _issue_resource(60)["issue"]
    assert issue["mentions"] == []
    assert issue["mentioned_by"][:2] == [
        {"kind": "pr", "number": 62, "title": "A pull request", "state": "merged"},
        {"kind": "pr", "number": 61, "title": "A pull request", "state": "merged"},
    ]
    # Commits follow; an issue has no commits of its own to leave out.
    assert sorted(m["sha"] for m in issue["mentioned_by"][2:]) == [own, other]
    assert _keys_before(issue, "comments") == ["mentions", "mentioned_by"]

    pr = _pr_resource(62)["pull_request"]
    assert [(m["kind"], m["number"]) for m in pr["mentions"]] == [
        ("pr", 61),
        ("issue", 60),
    ]
    # Its own commit names it and is left out.
    assert pr["mentioned_by"] == [
        {"kind": "commit", "sha": other, "subject": "follow up"}
    ]
    assert _keys_before(pr, "commit_titles") == ["mentions", "mentioned_by"]

    # A number with no stored row is left out.
    assert [m["number"] for m in _pr_resource(61)["pull_request"]["mentions"]] == [60]


def test_mentions_are_empty_lists_and_nested_items_have_none(
    whygraph_db_initialized: Path,
) -> None:
    with get_session() as session:
        session.add(_db_issue(number=70))
        session.add(_db_pr(number=71))
        session.add(PRIssueLink(pr_number=71, issue_number=70, link_kind="closes"))

    pr = _pr_resource(71)
    issue = _issue_resource(70)

    for item in (pr["pull_request"], issue["issue"]):
        assert item["mentions"] == [] and item["mentioned_by"] == []
    for item in (pr["closing_issues"][0], issue["closing_prs"][0]):
        assert "mentions" not in item and "mentioned_by" not in item


def test_mentioned_by_clips_a_long_commit_subject(
    whygraph_db_initialized: Path,
) -> None:
    with get_session() as session:
        session.add(_db_issue(number=95))
        session.add(_db_commit("d" * 40, subject="s" * 500, body="#95"))
        session.flush()
        rebuild_mentions(session.connection())

    (entry,) = _issue_resource(95)["issue"]["mentioned_by"]
    assert entry["subject"] == "s" * 200 + "..."


def test_mentions_cap_order_and_missing_numbers(
    whygraph_db_initialized: Path,
) -> None:
    """At most 20, highest number first, then commits newest first."""
    with get_session() as session:
        # #500-#504 are named and not stored: they take no place under the cap.
        named = [*range(500, 505), *range(100, 125), 80]
        session.add(_db_pr(number=80, body=" ".join(f"#{n}" for n in named)))
        for n in range(100, 125):
            session.add(_db_issue(number=n))
        session.add(_db_issue(number=90))
        for n in range(200, 218):
            session.add(_db_pr(number=n, body="#90"))
        # The newest instant is written with an offset that sorts lower as text.
        for n, when in enumerate(
            [
                "2026-01-01T00:00:00+00:00",
                "2026-03-01T23:00:00+00:00",
                "2026-03-02T01:00:00+00:00",
                "2026-03-01T22:00:00-05:00",
            ]
        ):
            session.add(_db_commit(str(n) * 40, committed_at=when, body="#90"))
        session.flush()
        rebuild_mentions(session.connection())

    mentions = _pr_resource(80)["pull_request"]["mentions"]
    assert [m["number"] for m in mentions] == list(range(124, 104, -1))

    mentioned_by = _issue_resource(90)["issue"]["mentioned_by"]
    assert len(mentioned_by) == 20
    assert [m["number"] for m in mentioned_by[:18]] == list(range(217, 199, -1))
    assert [m["sha"][0] for m in mentioned_by[18:]] == ["3", "2"]


def test_no_reader_returns_an_issue_trust_flag(whygraph_db_initialized: Path) -> None:
    from whygraph.mcp.evidence import _issue_dict

    issue = _db_issue(number=97)
    issue.author_trusted = 1
    issue.comments = json.dumps(
        [{"author": "a", "body": "b", "created_at": "t", "trusted": True}]
    )
    assert "trusted" not in json.dumps(_issue_dict(issue))
    with get_session() as session:
        session.add(issue)
    assert "trusted" not in json.dumps(_issue_resource(97))


def test_issue_resource_not_found(whygraph_db_initialized: Path) -> None:
    assert _issue_resource(404) == {"error": "not_found", "number": 404}


# ---- repo overview -------------------------------------------------------


def test_repo_overview_empty_db(whygraph_db_initialized: Path) -> None:
    result = _repo_overview_resource()
    assert result["counts"] == {
        "commits": 0,
        "pull_requests": 0,
        "issues": 0,
        "pr_issue_links": 0,
    }
    assert result["commit_date_range"] == {
        "earliest_authored_at": None,
        "latest_authored_at": None,
    }
    assert result["scan_freshness"] == {
        "latest_scanned_at": None,
        "latest_pr_fetched_at": None,
        "latest_issue_fetched_at": None,
    }
    assert result["llm_description_coverage"] == {
        "total_commits": 0,
        "described": 0,
        "fraction": 0.0,
    }
    assert result["top_contributors"] == []


def test_repo_overview_populated(whygraph_db_initialized: Path) -> None:
    with get_session() as session:
        session.add(
            _db_commit(
                "a" * 40,
                authored_at="2026-01-01T00:00:00+00:00",
                committed_at="2026-01-01T00:00:00+00:00",
                scanned_at="2026-05-26T00:00:00+00:00",
                author_name="Alice",
                author_email="alice@example.com",
            )
        )
        session.add(
            _db_commit(
                "b" * 40,
                authored_at="2026-02-01T00:00:00+00:00",
                committed_at="2026-02-01T00:00:00+00:00",
                scanned_at="2026-05-26T00:00:00+00:00",
                author_name="Alice",
                author_email="alice@example.com",
                llm_description=None,
            )
        )
        session.add(
            _db_commit(
                "c" * 40,
                authored_at="2026-03-01T00:00:00+00:00",
                committed_at="2026-03-01T00:00:00+00:00",
                scanned_at="2026-05-26T00:00:00+00:00",
                author_name="Bob",
                author_email="bob@example.com",
            )
        )
        session.add(
            _db_pr(
                number=1,
                merge_commit_sha="c" * 40,
                fetched_at="2026-05-25T00:00:00+00:00",
            )
        )
        session.add(_db_issue(number=1, fetched_at="2026-05-24T00:00:00+00:00"))
        session.add(PRIssueLink(pr_number=1, issue_number=1, link_kind="closes"))

    result = _repo_overview_resource()

    assert result["counts"] == {
        "commits": 3,
        "pull_requests": 1,
        "issues": 1,
        "pr_issue_links": 1,
    }
    assert result["commit_date_range"] == {
        "earliest_authored_at": "2026-01-01T00:00:00+00:00",
        "latest_authored_at": "2026-03-01T00:00:00+00:00",
    }
    assert result["scan_freshness"] == {
        "latest_scanned_at": "2026-05-26T00:00:00+00:00",
        "latest_pr_fetched_at": "2026-05-25T00:00:00+00:00",
        "latest_issue_fetched_at": "2026-05-24T00:00:00+00:00",
    }
    assert result["llm_description_coverage"]["total_commits"] == 3
    assert result["llm_description_coverage"]["described"] == 2
    assert math.isclose(result["llm_description_coverage"]["fraction"], 2 / 3)
    # Alice has 2 commits and ranks first; Bob has 1.
    assert result["top_contributors"] == [
        {
            "author_name": "Alice",
            "author_email": "alice@example.com",
            "commit_count": 2,
        },
        {
            "author_name": "Bob",
            "author_email": "bob@example.com",
            "commit_count": 1,
        },
    ]


def test_top_contributors_ignores_a_populated_author_table(
    whygraph_db_initialized: Path,
) -> None:
    """``top_contributors`` stays ``Commit``-based even once author identity
    resolution has run, so this resource's output does not change under a
    scan that populates ``author``."""
    with get_session() as session:
        session.add(
            _db_commit(
                "a" * 40,
                authored_at="2026-01-01T00:00:00+00:00",
                author_name="Alice",
                author_email="alice@example.com",
            )
        )
        session.add(
            _db_commit(
                "b" * 40,
                authored_at="2026-02-01T00:00:00+00:00",
                author_name="Bob",
                author_email="bob@example.com",
            )
        )
        # A resolved identity that (wrongly, for this fixture) claims both
        # addresses — if the resource ever consulted `author`, one row would
        # collapse the two contributors and this assertion would fail.
        session.add(
            Author(
                id=1,
                primary_login="alice",
                primary_name="Alice",
                primary_email="alice@example.com",
                emails=json.dumps(["alice@example.com", "bob@example.com"]),
                logins=json.dumps(["alice"]),
                names=json.dumps(["Alice", "Bob"]),
                commit_count=2,
            )
        )

    result = _repo_overview_resource()

    assert result["top_contributors"] == [
        {
            "author_name": "Alice",
            "author_email": "alice@example.com",
            "commit_count": 1,
        },
        {"author_name": "Bob", "author_email": "bob@example.com", "commit_count": 1},
    ]


def test_resource_errors_on_uninitialized_db(whygraph_db: Path) -> None:
    """Every resource raises ``WhyGraphError`` when the DB hasn't been migrated.

    Uses ``whygraph_db`` (not ``whygraph_db_initialized``) so the tables
    don't exist — SQLAlchemy will raise ``OperationalError``, which the
    resource bodies translate into the actionable WhyGraph error.
    """
    with pytest.raises(WhyGraphError, match="scan from the WhyGraph portal first"):
        _repo_overview_resource()
    with pytest.raises(WhyGraphError, match="scan from the WhyGraph portal first"):
        _commit_resource("a" * 40)
    with pytest.raises(WhyGraphError, match="scan from the WhyGraph portal first"):
        _pr_resource(1)
    with pytest.raises(WhyGraphError, match="scan from the WhyGraph portal first"):
        _issue_resource(1)


# ---- freshness -----------------------------------------------------------


def test_repo_overview_freshness_without_a_portal_row(
    whygraph_db_initialized: Path, temp_git_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(temp_git_repo)
    fresh = _repo_overview_resource()["freshness"]
    assert set(fresh) == {
        "head",
        "last_scanned_head",
        "commits_behind",
        "codegraph_indexed",
    }
    assert fresh["last_scanned_head"] is None and fresh["commits_behind"] is None
    assert fresh["codegraph_indexed"] is False


def test_repo_overview_freshness_counts_commits_behind(
    whygraph_db_initialized: Path, temp_git_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    from whygraph.core import get_config
    from whygraph.core.context import ProjectContext, use_project

    monkeypatch.chdir(temp_git_repo)

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=temp_git_repo,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    scanned = git("rev-parse", "HEAD")
    (temp_git_repo / "more.txt").write_text("x")
    git("add", "more.txt")
    git("-c", "user.name=t", "-c", "user.email=t@e", "commit", "-m", "more")
    head = git("rev-parse", "HEAD")
    (temp_git_repo / ".codegraph").mkdir()
    (temp_git_repo / ".codegraph" / "codegraph.db").write_bytes(b"")

    config = get_config()

    def bound(value: str | None) -> ProjectContext:
        return ProjectContext(
            slug="demo",
            root=temp_git_repo,
            config=config,
            scanned_head=lambda: value,
        )

    with use_project(bound(scanned)):
        behind = _repo_overview_resource()["freshness"]
    assert behind == {
        "head": head,
        "last_scanned_head": scanned,
        "commits_behind": 1,
        "codegraph_indexed": True,
    }
    with use_project(bound(head)):
        assert _repo_overview_resource()["freshness"]["commits_behind"] == 0
