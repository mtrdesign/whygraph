"""Tests for :mod:`whygraph.scan.github_crawler` (incremental GitHub crawl)."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from rich.progress import Progress
from sqlmodel import select

from whygraph.db import get_session
from whygraph.db.models import (
    ForgeCrawlState,
    Issue,
    Milestone,
    PRIssueLink,
    PullRequest,
    Release,
)
from whygraph.scan import github_crawler
from whygraph.scan.github_crawler import GitHubCrawler
from whygraph.services.git import CommitSummary
from whygraph.services.github import GitHubError
from whygraph.services.github.issue import Issue as IssueDC
from whygraph.services.github.milestones import Milestone as MilestoneDC
from whygraph.services.github.releases import Release as ReleaseDC
from whygraph.core.code_anchor import Anchor
from whygraph.services.github.pull_request import Comment, Review, ReviewThread
from whygraph.services.github.pull_request import PullRequest as PullRequestDC
from whygraph.services.github.pull_requests import MergeState

T0 = "2026-10-01T10:00:00Z"
T1 = "2026-10-02T10:00:00Z"
T2 = "2026-10-03T10:00:00Z"
T3 = "2026-10-04T10:00:00Z"


def pr_dc(number: int, updated_at: str = T0, **kw) -> PullRequestDC:
    base = dict(
        number=number,
        title=f"PR {number}",
        body="body",
        state="open",
        draft=False,
        created_at=T0,
        updated_at=updated_at,
        closed_at=None,
        merged_at=None,
        merge_commit_sha=None,
        head_sha=f"head{number}",
        head_ref="feature",
        base_ref="main",
        author="dev",
        html_url=f"https://example.test/pr/{number}",
        labels=(),
        commits=(),
        closing_issue_numbers=(),
        comments=(),
    )
    base.update(kw)
    return PullRequestDC(**base)


def issue_dc(number: int, updated_at: str = T0, **kw) -> IssueDC:
    base = dict(
        number=number,
        title=f"Issue {number}",
        body="body",
        state="open",
        created_at=T0,
        updated_at=updated_at,
        closed_at=None,
        author="dev",
        html_url=f"https://example.test/issues/{number}",
        labels=(),
    )
    base.update(kw)
    return IssueDC(**base)


class FakeThreadPass:
    """A ``ThreadPass`` stand-in: yields results, then stops, fails or ends.

    ``threads`` maps a PR number to its threads (``None`` = not found); a
    number missing from it is not fetched. ``stop_after`` stops at the
    floor after that many PRs; ``fail_after`` raises ``GitHubError`` then.
    ``on_fetch`` runs before each PR is yielded (the network moment).
    """

    def __init__(
        self,
        numbers,
        threads,
        *,
        stop_after=None,
        fail_after=None,
        skip=(),
        on_fetch=None,
    ) -> None:
        self.stopped = False
        self.pending: tuple[int, ...] = ()
        self.skipped: tuple[int, ...] = tuple(n for n in numbers if n in skip)
        self.remaining = None
        self.reset_at = None
        self._items = self._run(
            [n for n in numbers if n not in skip],
            threads,
            stop_after,
            fail_after,
            on_fetch,
        )

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._items)

    def _run(self, numbers, threads, stop_after, fail_after, on_fetch):
        for i, n in enumerate(numbers):
            if stop_after is not None and i >= stop_after:
                self.stopped = True
                self.pending = tuple(numbers[i:])
                return
            if fail_after is not None and i >= fail_after:
                raise GitHubError("thread batch failed")
            if on_fetch is not None:
                on_fetch(n)
            yield n, threads.get(n, ())


class FakePRs:
    def __init__(self, prs: list[PullRequestDC]) -> None:
        self.prs = prs  # newest-first
        self.refused: set[str] = set()
        self.len_calls = 0
        self.iter_calls = 0
        self.since_marks: list[str] = []
        self.by_numbers_calls: list[list[int]] = []
        self.sweep_calls: list[list[int]] = []
        self.sweep_fails_after: int | None = None
        self.listing_override: list[tuple[int, str]] | None = None
        self.on_by_numbers = None
        self.threads: dict[int, tuple[ReviewThread, ...] | None] = {}
        self.thread_calls: list[tuple[list[int], int]] = []
        self.thread_pass_kw: dict = {}
        self.merge_calls: list[list[int]] = []
        # One dict of answers per round; a PR without one stays unknown.
        self.merge_rounds: list[dict[int, MergeState]] = []
        self.merge_error: GitHubError | None = None

    def __len__(self) -> int:
        self.len_calls += 1
        return len(self.prs)

    def __iter__(self):
        self.iter_calls += 1
        return iter(list(self.prs))

    def updates_since(self, mark: str):
        self.since_marks.append(mark)
        if self.listing_override is not None:
            return iter(self.listing_override)
        return iter([(p.number, p.updated_at) for p in self.prs])

    def by_numbers(self, numbers, *, skip_missing=False):
        if skip_missing:
            return self._sweep(list(numbers))
        self.by_numbers_calls.append(list(numbers))
        if self.on_by_numbers is not None:
            return self.on_by_numbers(self, list(numbers))
        return iter([p for p in self.prs if p.number in numbers])

    def _sweep(self, numbers):
        if numbers:  # an empty list sends no request
            self.sweep_calls.append(numbers)
        by_number = {p.number: p for p in self.prs}
        for i, n in enumerate(numbers):
            if self.sweep_fails_after is not None and i >= self.sweep_fails_after:
                raise GitHubError("sweep failed")
            if n in by_number:
                yield by_number[n]

    def merge_states(self, numbers):
        self.merge_calls.append(list(numbers))
        answers = self.merge_rounds.pop(0) if self.merge_rounds else {}
        for n in numbers:
            if n in answers:
                yield answers[n]
            elif self.merge_error is None:
                yield MergeState(n, "open", "UNKNOWN", None)
        if self.merge_error is not None:
            raise self.merge_error

    def review_threads(self, numbers, *, point_floor):
        self.thread_calls.append((list(numbers), point_floor))
        return FakeThreadPass(list(numbers), self.threads, **self.thread_pass_kw)


class FakeIssues:
    def __init__(self, issues: list[IssueDC]) -> None:
        self.issues = issues
        self.len_calls = 0
        self.iter_calls = 0
        self.since_marks: list[str] = []
        self.on_since = None

    def __len__(self) -> int:
        self.len_calls += 1
        return len(self.issues)

    def __iter__(self):
        self.iter_calls += 1
        return iter(list(self.issues))

    def updated_since(self, mark: str):
        self.since_marks.append(mark)
        if self.on_since is not None:
            return self.on_since(self)
        return iter(list(self.issues))


class FakeMilestones:
    def __init__(self, milestones: list[MilestoneDC]) -> None:
        self.milestones = milestones
        self.iter_calls = 0

    def __iter__(self):
        self.iter_calls += 1
        return iter(list(self.milestones))


class FakeReleases:
    def __init__(self, releases: list[ReleaseDC]) -> None:
        self.releases = releases
        self.error: GitHubError | None = None

    def __iter__(self):
        if self.error is not None:
            raise self.error
        return iter(list(self.releases))


class FakeClient:
    def __init__(
        self,
        prs=(),
        issues=(),
        owner="Acme",
        name="Widgets",
        milestones=(),
        private=False,
        releases=(),
    ) -> None:
        self.releases = FakeReleases(list(releases))
        self.private = private
        self.milestones = FakeMilestones(list(milestones))
        self.owner = owner
        self.name = name
        self.pull_requests = FakePRs(list(prs))
        self.issues = FakeIssues(list(issues))

    def is_private(self) -> bool:
        if isinstance(self.private, Exception):
            raise self.private
        return self.private


@pytest.fixture(autouse=True)
def _auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "whygraph.scan.github_crawler.GitHubClient.check_auth",
        staticmethod(lambda env=None: None),
    )


@pytest.fixture(autouse=True)
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The waits before a second read of merge states, none of them real."""
    slept: list[float] = []
    monkeypatch.setattr(github_crawler.time, "sleep", slept.append)
    return slept


def crawl(client: FakeClient) -> GitHubCrawler:
    c = GitHubCrawler(Progress(), client=client)
    c.run()
    return c


def states() -> dict[str, ForgeCrawlState]:
    with get_session() as session:
        rows = session.exec(select(ForgeCrawlState)).all()
        return {r.kind: ForgeCrawlState(**r.model_dump()) for r in rows}


def snapshot() -> dict:
    with get_session() as session:
        return {
            "prs": sorted(
                (r.number, r.updated_at, r.state, r.fetched_at)
                for r in session.exec(select(PullRequest)).all()
            ),
            "issues": sorted(
                (r.number, r.updated_at, r.state, r.fetched_at)
                for r in session.exec(select(Issue)).all()
            ),
            "links": sorted(
                (r.pr_number, r.issue_number)
                for r in session.exec(select(PRIssueLink)).all()
            ),
            "state": sorted(
                (r.kind, r.repo, r.watermark, r.crawled_at)
                for r in session.exec(select(ForgeCrawlState)).all()
            ),
        }


def fresh_client() -> FakeClient:
    return FakeClient(
        prs=[pr_dc(9, T2), pr_dc(5, T1), pr_dc(1, T0)],
        issues=[issue_dc(12, T2), issue_dc(3, T0)],
    )


def test_first_crawl_walks_everything(whygraph_db_initialized: Path) -> None:
    client = fresh_client()
    c = crawl(client)

    assert c.error is None
    assert c.summary == "3 PRs · 2 issues · 0 milestones"
    assert (client.pull_requests.len_calls, client.pull_requests.iter_calls) == (1, 1)
    assert (client.issues.len_calls, client.issues.iter_calls) == (1, 1)
    assert client.pull_requests.since_marks == []
    assert client.pull_requests.by_numbers_calls == []
    assert client.issues.since_marks == []
    s = states()
    assert s["pull_request"].watermark == T2
    assert s["pull_request"].repo == "acme/widgets"
    assert s["issue"].watermark == T2
    snap = snapshot()
    assert [p[0] for p in snap["prs"]] == [1, 5, 9]
    assert [i[0] for i in snap["issues"]] == [3, 12]


def test_second_crawl_with_nothing_changed(whygraph_db_initialized: Path) -> None:
    client = fresh_client()
    crawl(client)
    before = snapshot()
    client.pull_requests.len_calls = client.issues.len_calls = 0

    c = crawl(client)

    assert c.error is None
    assert client.pull_requests.since_marks == [T2]
    assert client.issues.since_marks == [T2]
    # every listed PR is re-read and rewritten (plan 62, risk 3a)
    assert client.pull_requests.by_numbers_calls == [[9, 5, 1]]
    assert client.pull_requests.len_calls == client.issues.len_calls == 0
    assert (
        c.summary == "0 new · 3 updated PRs · 0 new · 0 updated issues · 0 milestones"
    )
    after = snapshot()
    assert [p[:3] for p in after["prs"]] == [p[:3] for p in before["prs"]]
    assert all(a[3] != b[3] for a, b in zip(after["prs"], before["prs"]))
    assert after["issues"] == before["issues"]


def test_changed_prs_are_requested_and_rewritten(
    whygraph_db_initialized: Path,
) -> None:
    client = fresh_client()
    crawl(client)
    client.pull_requests.prs = [
        pr_dc(
            9,
            T3,
            state="closed",
            merged_at=T3,
            closed_at=T3,
            comments=(Comment(author="a", body="lgtm", created_at=T3),),
        ),
        pr_dc(5, T3),
        pr_dc(1, T0),
    ]

    c = crawl(client)

    assert c.error is None
    assert sorted(client.pull_requests.by_numbers_calls[0]) == [1, 5, 9]
    assert (
        c.summary == "0 new · 3 updated PRs · 0 new · 0 updated issues · 0 milestones"
    )
    with get_session() as session:
        row = session.get(PullRequest, 9)
        assert row.state == "closed"
        assert row.merged_at == T3
        assert "lgtm" in row.comments
        assert row.updated_at == T3
        unchanged = session.get(PullRequest, 1)
        assert unchanged.updated_at == T0
    assert states()["pull_request"].watermark == T3


def test_ac_1a_exact_numbers(whygraph_db_initialized: Path) -> None:
    client = fresh_client()
    crawl(client)
    client.pull_requests.prs = [pr_dc(5, T3), pr_dc(9, T3), pr_dc(1, T0)]
    client.pull_requests.listing_override = [(5, T3), (9, T3), (1, T0)]
    crawl(client)
    # every listed number, in listing order, unchanged ones included
    assert client.pull_requests.by_numbers_calls == [[5, 9, 1]]


def test_closing_links_replaced_and_deduplicated(
    whygraph_db_initialized: Path,
) -> None:
    client = FakeClient(
        prs=[
            pr_dc(9, T2, closing_issue_numbers=(12, 12)),
            pr_dc(5, T1, closing_issue_numbers=(3, 4)),
            pr_dc(1, T0, closing_issue_numbers=(7,)),
        ]
    )
    crawl(client)
    with get_session() as session:
        links = {
            (r.pr_number, r.issue_number) for r in session.exec(select(PRIssueLink))
        }
    assert links == {(9, 12), (5, 3), (5, 4), (1, 7)}

    client.pull_requests.prs = [
        pr_dc(5, T3, closing_issue_numbers=(4, 20, 20)),
        pr_dc(9, T2, closing_issue_numbers=(12, 12)),
        pr_dc(1, T0, closing_issue_numbers=(7,)),
    ]
    crawl(client)
    with get_session() as session:
        links = {
            (r.pr_number, r.issue_number) for r in session.exec(select(PRIssueLink))
        }
    assert links == {(9, 12), (5, 4), (5, 20), (1, 7)}


def test_duplicate_numbers_first_sighting_wins(
    whygraph_db_initialized: Path,
) -> None:
    # full walk
    client = FakeClient(
        prs=[pr_dc(5, T2, title="first"), pr_dc(5, T1, title="second")],
        issues=[issue_dc(3, T2, title="first"), issue_dc(3, T1, title="second")],
    )
    c = crawl(client)
    assert c.error is None
    with get_session() as session:
        assert session.get(PullRequest, 5).title == "first"
        assert session.get(Issue, 3).title == "first"

    # incremental listing: each listed number requested once
    client.pull_requests.prs = [pr_dc(5, T3, title="newer")]
    client.pull_requests.listing_override = [(5, T3), (5, T3)]
    c = crawl(client)
    assert c.error is None
    assert client.pull_requests.by_numbers_calls == [[5]]
    with get_session() as session:
        assert session.get(PullRequest, 5).title == "newer"


def test_changed_issue_updated_and_lookback_issue_not_rewritten(
    whygraph_db_initialized: Path,
) -> None:
    client = fresh_client()
    crawl(client)
    before = {i[0]: i for i in snapshot()["issues"]}
    client.issues.issues = [
        issue_dc(3, T3, state="closed", closed_at=T3),
        issue_dc(12, T2),  # lookback item: equal updated_at
    ]

    c = crawl(client)

    # the listed PRs are rewritten; issues keep the equality skip
    assert (
        c.summary == "0 new · 3 updated PRs · 0 new · 1 updated issues · 0 milestones"
    )
    after = {i[0]: i for i in snapshot()["issues"]}
    assert after[3][1:3] == (T3, "closed")
    assert after[12] == before[12]


def test_pr_watermark_comes_from_the_listing(whygraph_db_initialized: Path) -> None:
    client = fresh_client()
    crawl(client)
    client.pull_requests.prs = [pr_dc(5, "2026-10-05T10:00:00Z")]  # details: T2'
    client.pull_requests.listing_override = [(5, T3), (9, T2)]

    crawl(client)

    assert states()["pull_request"].watermark == T3


def test_failure_mid_drain_changes_nothing(whygraph_db_initialized: Path) -> None:
    client = fresh_client()
    crawl(client)
    before = snapshot()
    client.pull_requests.prs = [pr_dc(5, T3), pr_dc(9, T2), pr_dc(1, T0)]

    def boom(fake, numbers):
        yield fake.prs[0]
        raise GitHubError("page 2 failed")

    client.pull_requests.on_by_numbers = boom
    c = crawl(client)
    assert isinstance(c.error, GitHubError)
    assert snapshot() == before

    client.pull_requests.on_by_numbers = None
    client.issues.issues = [issue_dc(3, T3)]

    def bad_issues(fake):
        yield fake.issues[0]
        raise GitHubError("issues page 2 failed")

    client.issues.on_since = bad_issues
    c = crawl(client)
    assert isinstance(c.error, GitHubError)
    assert snapshot() == before


def test_failure_after_first_chunk_keeps_state(
    whygraph_db_initialized: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = FakeClient(prs=[pr_dc(1, T0)], issues=[issue_dc(1, T0)])
    crawl(client)
    state_before = snapshot()["state"]
    client.pull_requests.prs = [pr_dc(n, T3) for n in (11, 12, 13, 14)]
    client.pull_requests.listing_override = [(n, T3) for n in (11, 12, 13, 14)]

    monkeypatch.setattr(github_crawler, "WRITE_CHUNK", 2)
    real = github_crawler._upsert_prs
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("disk full")
        return real(*args, **kwargs)

    monkeypatch.setattr(github_crawler, "_upsert_prs", flaky)
    c = crawl(client)

    assert isinstance(c.error, RuntimeError)
    snap = snapshot()
    assert [p[0] for p in snap["prs"]] == [1, 11, 12]
    assert snap["state"] == state_before


def test_other_repo_state_forces_full_walk(whygraph_db_initialized: Path) -> None:
    client = fresh_client()
    crawl(client)
    other = FakeClient(
        prs=[pr_dc(5, T3, title="renamed")],
        issues=[issue_dc(3, T3)],
        owner="Other",
        name="Repo",
    )

    c = crawl(other)

    assert c.error is None
    assert (other.pull_requests.len_calls, other.pull_requests.iter_calls) == (1, 1)
    assert other.pull_requests.since_marks == []
    assert states()["pull_request"].repo == "other/repo"
    with get_session() as session:
        assert session.get(PullRequest, 5).title == "renamed"


def test_rows_without_state_get_full_walk(whygraph_db_initialized: Path) -> None:
    client = fresh_client()
    crawl(client)
    with get_session() as session:
        for row in session.exec(select(ForgeCrawlState)).all():
            session.delete(row)
    client.pull_requests.prs = [pr_dc(5, T3, title="fresh"), pr_dc(1, T0)]
    client.pull_requests.len_calls = 0

    c = crawl(client)

    assert c.error is None
    assert client.pull_requests.len_calls == 1
    assert client.pull_requests.since_marks == []
    with get_session() as session:
        assert session.get(PullRequest, 5).title == "fresh"
    assert states()["pull_request"].repo == "acme/widgets"


def test_lock_not_held_while_draining(whygraph_db_initialized: Path) -> None:
    client = fresh_client()
    crawl(client)
    client.pull_requests.prs = [pr_dc(5, T3), pr_dc(9, T2), pr_dc(1, T0)]
    db_path = whygraph_db_initialized
    outcome: dict[str, object] = {}

    def by_numbers(fake, numbers):
        yield fake.prs[0]
        conn = sqlite3.connect(db_path, timeout=1)
        try:
            conn.execute(
                'INSERT INTO "commit" (sha, parent_shas, author_name, author_email, '
                "authored_at, committed_at, subject, body, files_changed, insertions, "
                "deletions, scanned_at, on_default_branch) VALUES "
                "('abc', '', 'n', 'e', 'a', 'c', 's', 'b', 1, 1, 0, 'x', 1)"
            )
            conn.commit()
            outcome["ok"] = True
        except sqlite3.OperationalError as exc:
            outcome["ok"] = str(exc)
        finally:
            conn.close()

    client.pull_requests.on_by_numbers = by_numbers
    c = crawl(client)

    assert c.error is None
    assert outcome == {"ok": True}


def test_empty_repository_stores_null_watermark(
    whygraph_db_initialized: Path,
) -> None:
    client = FakeClient()
    c = crawl(client)
    assert c.error is None
    s = states()
    assert s["pull_request"].watermark is None
    assert s["issue"].watermark is None

    client.pull_requests.len_calls = client.issues.len_calls = 0
    client.pull_requests.iter_calls = client.issues.iter_calls = 0
    c = crawl(client)

    assert c.error is None
    assert client.pull_requests.iter_calls == client.issues.iter_calls == 1
    assert client.pull_requests.len_calls == client.issues.len_calls == 0
    assert client.pull_requests.since_marks == []


def test_forge_fields_round_trip(whygraph_db_initialized: Path) -> None:
    client = FakeClient(
        prs=[
            pr_dc(
                1,
                milestone=3,
                assignees=("ann",),
                review_decision="APPROVED",
                latest_reviews=(Review("bob", "APPROVED", T1),),
                review_requests=("cy",),
                first_review_at=T1,
                files=("a.py", "b/c.py"),
                additions=5,
                deletions=2,
                changed_files=2,
                comments=(Comment("ann", "why this", T1),),
                comments_total=1,
                review_summaries=(Review("bob", "APPROVED", T1, body="ship it"),),
            )
        ],
        issues=[
            issue_dc(
                2,
                milestone=4,
                assignees=("ann",),
                state_reason="COMPLETED",
                comments=(Comment("cy", "repro steps", T1),),
                comments_total=3,
            )
        ],
    )
    crawl(client)
    with get_session() as session:
        pr, issue = session.get(PullRequest, 1), session.get(Issue, 2)
        assert (pr.milestone, pr.review_decision, pr.first_review_at) == (
            3,
            "APPROVED",
            T1,
        )
        assert json.loads(pr.assignees) == ["ann"]
        assert json.loads(pr.review_requests) == ["cy"]
        assert json.loads(pr.files) == ["a.py", "b/c.py"]
        assert json.loads(pr.latest_reviews) == [
            {"author": "bob", "state": "APPROVED", "submitted_at": T1}
        ]
        assert (pr.additions, pr.deletions, pr.changed_files) == (5, 2, 2)
        assert json.loads(pr.comments) == [
            {"author": "ann", "body": "why this", "created_at": T1, "trusted": False}
        ]
        assert json.loads(pr.review_summaries) == [
            {
                "author": "bob",
                "state": "APPROVED",
                "body": "ship it",
                "submitted_at": T1,
                "trusted": False,
            }
        ]
        assert (pr.comments_total, pr.review_threads_total) == (1, 0)
        assert (json.loads(pr.review_threads), pr.review_threads_synced) == ([], 1)
        assert (issue.milestone, issue.state_reason) == (4, "COMPLETED")
        assert json.loads(issue.assignees) == ["ann"]
        assert json.loads(issue.comments) == [
            {"author": "cy", "body": "repro steps", "created_at": T1, "trusted": False}
        ]
        assert issue.comments_total == 3


def test_old_fields_version_backfills_once_past_the_updated_at_skip(
    whygraph_db_initialized: Path,
) -> None:
    client = fresh_client()
    crawl(client)
    with get_session() as session:
        for row in session.exec(select(ForgeCrawlState)).all():
            row.fields_version = 0
            session.add(row)
    client.pull_requests.prs = [
        pr_dc(p.number, p.updated_at, files=("x.py",)) for p in client.pull_requests.prs
    ]
    client.pull_requests.len_calls = 0

    crawl(client)

    assert client.pull_requests.len_calls == 1  # a full walk, not an incremental
    assert client.pull_requests.since_marks == []
    with get_session() as session:
        assert json.loads(session.get(PullRequest, 5).files) == ["x.py"]
    assert {s.fields_version for s in states().values()} == {
        github_crawler.FORGE_FIELDS_VERSION
    }

    client.pull_requests.len_calls = 0
    crawl(client)  # now current: incremental again
    assert client.pull_requests.len_calls == 0
    assert client.pull_requests.since_marks


def ms_dc(number: int, **kw) -> MilestoneDC:
    base = dict(
        number=number,
        title=f"M{number}",
        description=None,
        state="open",
        due_on=None,
        closed_at=None,
        updated_at=T0,
        progress_pct=50.0,
        html_url=f"https://example.test/milestone/{number}",
    )
    base.update(kw)
    return MilestoneDC(**base)


def test_milestones_are_relisted_and_absent_ones_deleted(
    whygraph_db_initialized: Path,
) -> None:
    client = FakeClient(milestones=[ms_dc(1), ms_dc(2, state="closed")])
    c = crawl(client)
    assert c.error is None
    assert c.summary == "0 PRs · 0 issues · 2 milestones"
    with get_session() as session:
        rows = {m.number: m.model_dump() for m in session.exec(select(Milestone)).all()}
    assert set(rows) == {1, 2}
    assert rows[1]["progress_pct"] == 50.0 and rows[2]["state"] == "closed"
    assert states()["milestone"].repo == "acme/widgets"

    client.milestones.milestones = [ms_dc(2, title="renamed", progress_pct=100.0)]
    c = crawl(client)
    assert c.error is None
    assert client.milestones.iter_calls == 2  # a full re-list each crawl
    with get_session() as session:
        rows = {m.number: m.model_dump() for m in session.exec(select(Milestone)).all()}
    assert set(rows) == {2}
    assert rows[2]["title"] == "renamed" and rows[2]["progress_pct"] == 100.0

    client.milestones.milestones = []
    crawl(client)
    with get_session() as session:
        assert session.exec(select(Milestone)).all() == []


def rel_dc(tag: str, **kw) -> ReleaseDC:
    base = dict(
        tag_name=tag,
        name=f"Release {tag}",
        body="notes",
        published_at=T1,
        prerelease=False,
        author="ann",
        html_url=f"https://example.test/releases/{tag}",
    )
    base.update(kw)
    return ReleaseDC(**base)


def release_rows() -> dict[str, dict]:
    with get_session() as session:
        return {r.tag_name: r.model_dump() for r in session.exec(select(Release)).all()}


def test_releases_are_added_and_updated_but_never_deleted(
    whygraph_db_initialized: Path,
) -> None:
    long = "x" * (github_crawler.RELEASE_BODY_STORE_CHARS + 1)
    client = FakeClient(releases=[rel_dc("v1", body=long), rel_dc("v2", body=None)])
    c = crawl(client)
    assert c.error is None
    assert c.summary == "0 PRs · 0 issues · 0 milestones"
    rows = release_rows()
    assert len(rows["v1"]["body"]) == github_crawler.RELEASE_BODY_STORE_CHARS
    assert rows["v2"]["body"] is None and rows["v2"]["prerelease"] == 0
    assert states()["release"].repo == "acme/widgets"

    client.releases.releases = [rel_dc("v2", name="renamed", prerelease=True)]
    assert crawl(client).error is None
    rows = release_rows()
    assert set(rows) == {"v1", "v2"}
    assert rows["v2"]["name"] == "renamed" and rows["v2"]["prerelease"] == 1


def test_a_failed_release_read_leaves_the_crawl_ok(
    whygraph_db_initialized: Path,
) -> None:
    client = FakeClient([pr_dc(1)], releases=[rel_dc("v1")])
    crawl(client)
    before, state = release_rows(), states()["release"].model_dump()

    client.releases.error = GitHubError("boom")
    c = crawl(client)
    assert c.error is None
    assert c.summary.endswith("0 milestones · releases: failed")
    assert release_rows() == before
    assert states()["release"].model_dump() == state


# ---------------------------------------------------------------------------
# Plan 62: forge fields version 2, ingest rules (R19), the thread pass
# ---------------------------------------------------------------------------


def cm(author: str, body: str = "a human reply", **kw) -> Comment:
    return Comment(author, body, T1, **kw)


def thread(*comments: Comment, path: str = "a.py", anchor=None, total=None):
    return ReviewThread(
        path=path,
        original_line=7,
        resolved=False,
        outdated=False,
        anchor=anchor,
        comments=tuple(comments),
        comments_total=len(comments) if total is None else total,
    )


def pr_row(number: int) -> PullRequest:
    with get_session() as session:
        return PullRequest(**session.get(PullRequest, number).model_dump())


def _listed(oid: str) -> CommitSummary:
    return CommitSummary(oid, "x", None, None, None)


def pr_commit_table() -> list[tuple[int, str, str]]:
    with get_session() as session:
        rows = session.connection().exec_driver_sql(
            "SELECT pr_number, sha, role FROM pr_commit ORDER BY pr_number, sha, role"
        )
        return [tuple(row) for row in rows.all()]


def test_the_crawl_writes_pr_commit_for_new_and_updated_prs(
    whygraph_db_initialized: Path,
) -> None:
    client = FakeClient(
        [pr_dc(1, T0, commits=(_listed("a"),), head_sha="a"), pr_dc(2, T0)]
    )
    crawl(client)
    assert pr_commit_table() == [
        (1, "a", "commit"),
        (1, "a", "head"),
        (2, "head2", "head"),
    ]

    client.pull_requests.prs = [
        pr_dc(
            1,
            T1,
            commits=(_listed("b"),),
            head_sha="b",
            merge_commit_sha="m",
        ),
        pr_dc(2, T0),
    ]
    crawl(client)
    assert pr_commit_table() == [
        (1, "b", "commit"),
        (1, "b", "head"),
        (1, "m", "merge"),
        (2, "head2", "head"),
    ]


def test_v1_state_forces_full_walk_and_rewrite(whygraph_db_initialized: Path) -> None:
    client = fresh_client()
    crawl(client)
    with get_session() as session:
        for row in session.exec(select(ForgeCrawlState)).all():
            row.fields_version = 1
            session.add(row)
    client.pull_requests.prs = [
        pr_dc(
            p.number,
            p.updated_at,
            comments=(cm("ann"), cm("codecov", "coverage 90%", bot=True)),
        )
        for p in client.pull_requests.prs
    ]
    client.issues.issues = [
        issue_dc(i.number, i.updated_at, comments=(cm("cy"),), comments_total=1)
        for i in client.issues.issues
    ]
    client.pull_requests.len_calls = client.issues.len_calls = 0

    c = crawl(client)

    assert c.error is None
    assert client.pull_requests.len_calls == client.issues.len_calls == 1
    assert client.pull_requests.since_marks == client.issues.since_marks == []
    for n in (1, 5, 9):
        assert [x["author"] for x in json.loads(pr_row(n).comments)] == ["ann"]
    with get_session() as session:
        assert json.loads(session.get(Issue, 3).comments)[0]["author"] == "cy"
    assert {s.fields_version for s in states().values()} == {4}

    client.pull_requests.len_calls = 0
    crawl(client)  # v2: incremental again
    assert client.pull_requests.len_calls == 0
    assert client.pull_requests.since_marks == [T2]


def test_ingest_rules_conversation_comments_and_summaries(
    whygraph_db_initialized: Path,
) -> None:
    client = FakeClient(
        prs=[
            pr_dc(
                4,
                author="dependabot",  # a bot-authored PR keeps its row
                comments=(
                    cm("ann", "human"),
                    cm("dependabot", "@dependabot rebase", bot=True),
                    cm("bob", "hidden", minimized=True),
                    cm("cy", "human too"),
                ),
                comments_total=7,
                review_summaries=(
                    Review("bob", "APPROVED", T1, body="lgtm"),
                    Review(
                        "coderabbitai", "COMMENTED", T1, body="walkthrough", bot=True
                    ),
                    Review("cy", "COMMENTED", T1, body="spam", minimized=True),
                ),
            )
        ],
        issues=[
            issue_dc(
                8,
                comments=(
                    cm("ann", "same here"),
                    cm("github-actions", "stale", bot=True),
                    cm("bob", "off-topic", minimized=True),
                ),
                comments_total=3,
            )
        ],
    )
    c = crawl(client)

    assert c.error is None
    row = pr_row(4)
    assert row.author == "dependabot"
    assert json.loads(row.comments) == [
        {"author": "ann", "body": "human", "created_at": T1, "trusted": False},
        {"author": "cy", "body": "human too", "created_at": T1, "trusted": False},
    ]
    assert row.comments_total == 7
    assert json.loads(row.review_summaries) == [
        {
            "author": "bob",
            "state": "APPROVED",
            "body": "lgtm",
            "submitted_at": T1,
            "trusted": False,
        }
    ]
    with get_session() as session:
        issue = session.get(Issue, 8)
        assert json.loads(issue.comments) == [
            {"author": "ann", "body": "same here", "created_at": T1, "trusted": False}
        ]
        assert issue.comments_total == 3


def test_ingest_rules_review_threads(whygraph_db_initialized: Path) -> None:
    long = "x" * 1000
    anchor = Anchor(
        lines=("if attempts > MAX:", "raise RetryError(attempts)"), added=True
    )
    client = FakeClient(prs=[pr_dc(3, review_threads_total=6)])
    client.pull_requests.threads[3] = (
        # human opener; the bot reply is dropped, flags only on the opener
        thread(
            cm("ann", "why 3?"),
            cm("copilot", "suggestion", bot=True),
            cm("dev", "rate limit"),
            anchor=anchor,
            total=14,
        ),
        # bot opener a human answered: kept, flagged, clipped
        thread(cm("copilot", long, bot=True), cm("dev", "not realistic, because")),
        # bot-only thread: dropped
        thread(cm("copilot", "nit", bot=True), cm("codecov", "ok", bot=True)),
        # minimized human opener with a human reply: kept, flagged, clipped
        thread(cm("bob", long, minimized=True), cm("dev", "answered")),
        # no human, non-minimized comment: dropped
        thread(cm("bob", "hidden", minimized=True), cm("copilot", "x", bot=True)),
        # the only human comment beyond the first 10 fetched: dropped (accepted)
        thread(cm("copilot", "first", bot=True), total=12),
    )

    c = crawl(client)

    assert c.error is None
    assert c.summary.endswith(" · threads: 1 PRs synced")
    row = pr_row(3)
    assert row.review_threads_synced == 1
    stored = json.loads(row.review_threads)
    assert len(stored) == 3
    first, bot_opened, hidden_opened = stored
    assert first == {
        "path": "a.py",
        "original_line": 7,
        "anchor": {
            "lines": ["if attempts > MAX:", "raise RetryError(attempts)"],
            "added": True,
        },
        "resolved": False,
        "outdated": False,
        "comments": [
            {
                "author": "ann",
                "body": "why 3?",
                "created_at": T1,
                "bot": False,
                "minimized": False,
                "trusted": False,
            },
            {
                "author": "dev",
                "body": "rate limit",
                "created_at": T1,
                "trusted": False,
            },
        ],
        "comments_total": 14,
    }
    assert bot_opened["anchor"] is None
    assert bot_opened["comments"][0] == {
        "author": "copilot",
        "body": "x" * github_crawler.BOT_OPENER_STORE_CHARS,
        "created_at": T1,
        "bot": True,
        "minimized": False,
    }
    assert bot_opened["comments"][1] == {
        "author": "dev",
        "body": "not realistic, because",
        "created_at": T1,
        "trusted": False,
    }
    assert hidden_opened["comments"][0]["minimized"] is True
    assert hidden_opened["comments"][0]["bot"] is False
    assert len(hidden_opened["comments"][0]["body"]) == 300
    assert (
        "diffHunk" not in row.review_threads and "diff_hunk" not in row.review_threads
    )


def test_upsert_keeps_stored_threads_and_resets_sync_only_with_threads(
    whygraph_db_initialized: Path,
) -> None:
    client = FakeClient(prs=[pr_dc(9, T1, review_threads_total=1), pr_dc(5, T0)])
    client.pull_requests.threads[9] = (thread(cm("dev", "because")),)
    crawl(client)
    assert pr_row(9).review_threads_synced == 1
    assert pr_row(5).review_threads_synced == 1  # no threads: nothing to fetch
    kept = pr_row(9).review_threads
    assert json.loads(kept)[0]["comments"][0]["body"] == "because"

    # PR 9 changes; the thread pass fails, so the upsert alone is visible
    client.pull_requests.prs = [pr_dc(9, T2, title="edited", review_threads_total=1)]
    client.pull_requests.thread_pass_kw = {"fail_after": 0}
    c = crawl(client)
    assert c.error is None
    assert c.summary.endswith(
        " · threads: 0 PRs synced · thread pass stopped: thread batch failed"
    )
    row = pr_row(9)
    assert (row.title, row.review_threads, row.review_threads_synced) == (
        "edited",
        kept,
        0,
    )

    # GitHub now reports no threads: cleared and synced, no fetch
    client.pull_requests.prs = [pr_dc(9, T3, review_threads_total=0)]
    client.pull_requests.thread_calls.clear()
    crawl(client)
    row = pr_row(9)
    assert (json.loads(row.review_threads), row.review_threads_synced) == ([], 1)
    assert client.pull_requests.thread_calls == []

    # a new row with threads starts unsynced
    client.pull_requests.prs = [pr_dc(11, T3, review_threads_total=2)]
    client.pull_requests.thread_pass_kw = {"stop_after": 0}
    c = crawl(client)
    assert c.summary.endswith(" · threads: 0 PRs synced · 1 PRs pending (rate limit)")
    assert (pr_row(11).review_threads, pr_row(11).review_threads_synced) == ("[]", 0)


def test_thread_pass_newest_first_resumes_after_a_stop(
    whygraph_db_initialized: Path,
) -> None:
    stamps = {n: f"2026-10-{10 + n:02d}T10:00:00Z" for n in range(1, 8)}
    client = FakeClient(
        prs=[pr_dc(n, stamps[n], review_threads_total=1) for n in (3, 7, 1, 5, 2, 6, 4)]
    )
    client.pull_requests.threads = {n: (thread(cm("dev", f"pr {n}")),) for n in stamps}
    client.pull_requests.thread_pass_kw = {"stop_after": 3}

    c = crawl(client)

    assert c.error is None
    assert client.pull_requests.thread_calls == [([7, 6, 5, 4, 3, 2, 1], 1000)]
    assert c.summary.endswith(" · threads: 3 PRs synced · 4 PRs pending (rate limit)")
    assert {n for n in stamps if pr_row(n).review_threads_synced} == {7, 6, 5}
    assert states()["pull_request"].fields_version == 4  # the main crawl is saved

    # next crawl: nothing re-listed, the pass resumes with the pending PRs only
    client.pull_requests.listing_override = []
    client.pull_requests.thread_pass_kw = {}
    c = crawl(client)
    assert client.pull_requests.thread_calls[1] == ([4, 3, 2, 1], 1000)
    assert c.summary.endswith(" · threads: 4 PRs synced")
    for n in stamps:
        row = pr_row(n)
        assert row.review_threads_synced == 1
        assert json.loads(row.review_threads)[0]["comments"][0]["body"] == f"pr {n}"

    client.pull_requests.listing_override = []
    c = crawl(client)  # all synced: no thread request, no suffix
    assert len(client.pull_requests.thread_calls) == 2
    assert "threads" not in c.summary


def test_thread_pass_writes_per_batch_with_no_session_open(
    whygraph_db_initialized: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(github_crawler, "THREAD_BATCH", 2)
    db_path = whygraph_db_initialized
    client = FakeClient(
        prs=[
            pr_dc(n, f"2026-10-1{n}T10:00:00Z", review_threads_total=1)
            for n in (1, 2, 3, 4, 5)
        ]
    )
    seen: list[tuple[int, int, object]] = []

    def on_fetch(number: int) -> None:
        conn = sqlite3.connect(db_path, timeout=1)
        try:
            synced = conn.execute(
                "SELECT COUNT(*) FROM pull_request WHERE review_threads_synced = 1"
            ).fetchone()[0]
            conn.execute("UPDATE tag SET subject = 'x' WHERE 0")  # takes the lock
            conn.commit()
            seen.append((number, synced, True))
        except sqlite3.OperationalError as exc:
            seen.append((number, -1, str(exc)))
        finally:
            conn.close()

    client.pull_requests.thread_pass_kw = {"fail_after": 3, "on_fetch": on_fetch}

    c = crawl(client)

    assert c.error is None  # a thread-pass error never fails the crawl
    # PRs 5, 4 are written together before 3 is fetched; 3 is flushed at the end
    assert seen == [(5, 0, True), (4, 0, True), (3, 2, True)]
    assert {n for n in range(1, 6) if pr_row(n).review_threads_synced} == {5, 4, 3}
    assert c.summary.endswith(
        " · threads: 3 PRs synced · thread pass stopped: thread batch failed"
    )


def test_thread_pass_not_found_and_skipped(whygraph_db_initialized: Path) -> None:
    client = FakeClient(prs=[pr_dc(n, T1, review_threads_total=2) for n in (1, 2, 3)])
    client.pull_requests.threads = {1: None, 2: (thread(cm("dev")),)}
    client.pull_requests.thread_pass_kw = {"skip": (3,)}

    c = crawl(client)

    assert c.error is None
    assert (pr_row(1).review_threads, pr_row(1).review_threads_synced) == ("[]", 1)
    assert pr_row(2).review_threads_synced == 1
    assert (pr_row(3).review_threads, pr_row(3).review_threads_synced) == ("[]", 0)
    assert c.summary.endswith(" · threads: 2 PRs synced")


# ---------------------------------------------------------------------------
# Plan 72: forge fields version 3, who is trusted
# ---------------------------------------------------------------------------


def trust_client(private: bool, association: str | None, **pr_kw) -> FakeClient:
    c = Comment("ann", "a human reply", T1, association=association)
    review = Review("bob", "APPROVED", T1, body="lgtm", association=association)
    return FakeClient(
        prs=[
            pr_dc(
                3,
                association=association,
                comments=(c,),
                review_summaries=(review,),
                review_threads_total=1,
                **pr_kw,
            )
        ],
        issues=[issue_dc(8, comments=(c,), comments_total=1, association=association)],
        private=private,
    )


def trusted_flags(row: PullRequest) -> list:
    return [
        [x["trusted"] for x in json.loads(row.comments)],
        [x["trusted"] for x in json.loads(row.review_summaries)],
    ]


@pytest.mark.parametrize(
    ("private", "association", "trusted"),
    [
        (True, "NONE", True),
        (True, None, True),
        (False, "NONE", False),
        (False, "CONTRIBUTOR", False),
        (False, "FIRST_TIME_CONTRIBUTOR", False),
        (False, None, False),
        (False, "MEMBER", True),
        (False, "OWNER", True),
        (False, "COLLABORATOR", True),
    ],
)
def test_trust_follows_visibility_and_association(
    whygraph_db_initialized: Path, private: bool, association: str | None, trusted: bool
) -> None:
    client = trust_client(private, association)
    client.pull_requests.threads = {3: (thread(cm("opener", association=association)),)}

    assert crawl(client).error is None

    row = pr_row(3)
    assert row.author_trusted == int(trusted)
    assert trusted_flags(row) == [[trusted], [trusted]]
    stored = json.loads(row.review_threads)
    assert stored[0]["comments"][0]["trusted"] is trusted


def test_trust_of_thread_replies_and_a_bot_opener(
    whygraph_db_initialized: Path,
) -> None:
    client = FakeClient(prs=[pr_dc(3, review_threads_total=2)], private=False)
    client.pull_requests.threads = {
        3: (
            thread(
                cm("owner", association="OWNER"),
                cm("stranger", association="NONE"),
                cm("dev", association="MEMBER"),
            ),
            thread(cm("bot", "automated", bot=True), cm("ann", association="MEMBER")),
        )
    }

    crawl(client)

    first, second = json.loads(pr_row(3).review_threads)
    assert [c["trusted"] for c in first["comments"]] == [True, False, True]
    assert "trusted" not in second["comments"][0]
    assert second["comments"][1]["trusted"] is True


@pytest.mark.parametrize("private", [True, False])
def test_a_bot_pr_is_never_trusted(
    whygraph_db_initialized: Path, private: bool
) -> None:
    client = FakeClient(
        prs=[pr_dc(4, author="dependabot", association="MEMBER", author_bot=True)],
        private=private,
    )

    crawl(client)

    assert pr_row(4).author_trusted == 0


def issue_row(number: int) -> Issue:
    with get_session() as session:
        return Issue(**session.get(Issue, number).model_dump())


@pytest.mark.parametrize(
    ("private", "association", "trusted"),
    [(True, "NONE", True), (False, "NONE", False), (False, "MEMBER", True)],
)
def test_issue_rows_follow_the_same_trust_rule(
    whygraph_db_initialized: Path, private: bool, association: str, trusted: bool
) -> None:
    crawl(trust_client(private, association))

    row = issue_row(8)
    assert row.author_trusted == int(trusted)
    assert json.loads(row.comments) == [
        {
            "author": "ann",
            "body": "a human reply",
            "created_at": T1,
            "trusted": trusted,
        }
    ]


def test_a_bot_issue_is_never_trusted(whygraph_db_initialized: Path) -> None:
    crawl(FakeClient(issues=[issue_dc(8, author="ci", author_bot=True)], private=True))

    assert issue_row(8).author_trusted == 0


def test_fields_version_2_forces_the_full_walk_and_rewrites_old_rows(
    whygraph_db_initialized: Path,
) -> None:
    client = trust_client(False, "MEMBER")
    crawl(client)
    with get_session() as session:
        for state in session.exec(select(ForgeCrawlState)).all():
            state.fields_version = 2
            session.add(state)
        row = session.get(PullRequest, 3)
        row.author_trusted = None
        row.comments = json.dumps([{"author": "ann", "body": "old", "created_at": T1}])
        session.add(row)
    client.pull_requests.len_calls = 0

    crawl(client)

    assert client.pull_requests.len_calls == 1
    assert client.pull_requests.since_marks == []
    row = pr_row(3)
    assert row.author_trusted == 1
    assert trusted_flags(row) == [[True], [True]]
    assert {s.fields_version for s in states().values()} == {4}


def test_a_failed_visibility_query_changes_nothing(
    whygraph_db_initialized: Path,
) -> None:
    client = fresh_client()
    crawl(client)
    before = snapshot()
    client.pull_requests.prs = [pr_dc(5, T3), pr_dc(9, T2), pr_dc(1, T0)]
    client.private = GitHubError("visibility failed")
    client.pull_requests.iter_calls = client.pull_requests.len_calls = 0

    c = crawl(client)

    assert isinstance(c.error, GitHubError)
    assert snapshot() == before
    assert client.pull_requests.by_numbers_calls == []
    assert client.pull_requests.thread_calls == []


# ---------------------------------------------------------------------------
# Plan 85: forge fields version 4
# ---------------------------------------------------------------------------


def conversation(total: int, *, bots: tuple[int, ...] = ()) -> dict:
    """``comments`` / ``newest_comments`` / ``comments_total`` as GitHub answers."""
    every = [
        Comment("ann", f"c{i}", T1, bot=i in bots, id=f"id{i}") for i in range(total)
    ]
    return {
        "comments": tuple(every[:100]),
        "newest_comments": tuple(every[-80:]),
        "comments_total": total,
    }


def stored_numbers(row) -> list[int]:
    return [int(c["body"][1:]) for c in json.loads(row.comments)]


@pytest.mark.parametrize(
    ("total", "expected"),
    [
        (100, list(range(100))),
        (101, [*range(20), *range(21, 101)]),
        (150, [*range(20), *range(70, 150)]),
    ],
)
def test_a_long_conversation_keeps_the_first_20_and_the_newest_80(
    whygraph_db_initialized: Path, total: int, expected: list[int]
) -> None:
    kw = conversation(total)
    crawl(FakeClient(prs=[pr_dc(1, **kw)], issues=[issue_dc(2, **kw)]))

    assert stored_numbers(pr_row(1)) == expected
    assert stored_numbers(issue_row(2)) == expected
    # What a rationale card reads is the same as before.
    assert stored_numbers(pr_row(1))[:20] == list(range(20))
    assert set(json.loads(pr_row(1).comments)[0]) == {
        "author",
        "body",
        "created_at",
        "trusted",
    }


def test_the_first_20_are_human_comments_without_duplicates(
    whygraph_db_initialized: Path,
) -> None:
    """Bots push the head into the range the newest page also holds."""
    bots = tuple(range(0, 60))
    crawl(FakeClient(prs=[pr_dc(1, **conversation(130, bots=bots))]))

    # The head is 60..79; the newest page starts at 50.
    assert stored_numbers(pr_row(1)) == list(range(60, 130))


@pytest.mark.parametrize(
    ("answer", "stored"),
    [
        ("MERGEABLE", "mergeable"),
        ("CONFLICTING", "conflicting"),
        ("UNKNOWN", None),
        (None, None),
    ],
)
def test_the_merge_state_of_an_open_pr(
    whygraph_db_initialized: Path, answer: str | None, stored: str | None
) -> None:
    crawl(FakeClient(prs=[pr_dc(1, mergeable=answer)]))
    assert pr_row(1).mergeable == stored


def test_an_unknown_merge_state_keeps_the_value_of_the_same_head(
    whygraph_db_initialized: Path,
) -> None:
    client = FakeClient(prs=[pr_dc(1, mergeable="CONFLICTING", head_sha="a")])
    crawl(client)

    client.pull_requests.prs = [pr_dc(1, T1, mergeable="UNKNOWN", head_sha="a")]
    crawl(client)
    assert pr_row(1).mergeable == "conflicting"

    client.pull_requests.prs = [pr_dc(1, T2, mergeable="UNKNOWN", head_sha="b")]
    crawl(client)
    assert pr_row(1).mergeable is None


def test_an_unknown_merge_state_is_read_again(
    whygraph_db_initialized: Path, waits: list[float]
) -> None:
    client = FakeClient(
        prs=[
            pr_dc(1, mergeable="UNKNOWN", head_sha="a"),
            pr_dc(2, mergeable="MERGEABLE", head_sha="b"),
            pr_dc(3, mergeable="UNKNOWN", head_sha="c"),
        ]
    )
    client.pull_requests.merge_rounds = [
        {1: MergeState(1, "open", "CONFLICTING", "a")},
        {3: MergeState(3, "open", "MERGEABLE", "c")},
    ]
    c = crawl(client)

    # The second round asks only for what is still unknown.
    assert client.pull_requests.merge_calls == [[1, 3], [3]]
    assert waits == [github_crawler.MERGE_STATE_WAIT_SEC] * 2
    assert [pr_row(n).mergeable for n in (1, 2, 3)] == [
        "conflicting",
        "mergeable",
        "mergeable",
    ]
    assert c.summary.endswith(" · merge state: 2 PRs read again")


def test_no_unknown_merge_state_means_no_wait(
    whygraph_db_initialized: Path, waits: list[float]
) -> None:
    client = FakeClient(
        prs=[
            pr_dc(1, mergeable="MERGEABLE"),
            pr_dc(2, state="merged", mergeable="UNKNOWN"),
        ]
    )
    c = crawl(client)
    assert (client.pull_requests.merge_calls, waits) == ([], [])
    assert "merge state" not in c.summary


def test_the_second_read_gives_up_after_its_rounds(
    whygraph_db_initialized: Path,
) -> None:
    client = FakeClient(prs=[pr_dc(1, mergeable="UNKNOWN")])
    c = crawl(client)
    assert client.pull_requests.merge_calls == [[1], [1]]
    assert pr_row(1).mergeable is None
    assert " · merge state: 0 PRs read again · 1 still unknown" in c.summary


@pytest.mark.parametrize(
    "answer",
    [
        MergeState(1, "open", "CONFLICTING", "pushed-since"),
        MergeState(1, "merged", "MERGEABLE", "a"),
    ],
)
def test_the_second_read_leaves_a_pr_that_moved(
    whygraph_db_initialized: Path, answer: MergeState
) -> None:
    client = FakeClient(prs=[pr_dc(1, mergeable="UNKNOWN", head_sha="a")])
    client.pull_requests.merge_rounds = [{1: answer}]
    crawl(client)
    assert client.pull_requests.merge_calls == [[1]]
    assert pr_row(1).mergeable is None


def test_a_failed_second_read_keeps_what_it_read(
    whygraph_db_initialized: Path,
) -> None:
    client = FakeClient(
        prs=[
            pr_dc(1, mergeable="UNKNOWN", head_sha="a"),
            pr_dc(2, mergeable="UNKNOWN", head_sha="b"),
        ]
    )
    client.pull_requests.merge_rounds = [{1: MergeState(1, "open", "MERGEABLE", "a")}]
    client.pull_requests.merge_error = GitHubError("boom")
    c = crawl(client)
    assert c.error is None
    assert (pr_row(1).mergeable, pr_row(2).mergeable) == ("mergeable", None)
    assert "merge state: 1 PRs read again · merge state stopped: boom" in c.summary
    assert client.pull_requests.merge_calls == [[1, 2]]


def test_a_closed_pr_has_no_merge_state(whygraph_db_initialized: Path) -> None:
    client = FakeClient(prs=[pr_dc(1, mergeable="MERGEABLE", head_sha="a")])
    crawl(client)
    for answer in ("MERGEABLE", "UNKNOWN"):
        client.pull_requests.prs = [
            pr_dc(1, T1, state="closed", mergeable=answer, head_sha="a")
        ]
        crawl(client)
        assert pr_row(1).mergeable is None


def test_the_ci_state_and_its_refusal_are_stored(
    whygraph_db_initialized: Path,
) -> None:
    client = FakeClient(prs=[pr_dc(1, ci_state="FAILURE"), pr_dc(2)])
    crawl(client)
    assert (pr_row(1).ci_state, pr_row(2).ci_state) == ("failure", None)
    assert states()["pull_request"].refused == "[]"
    assert states()["issue"].refused is None

    client.pull_requests.refused = {"statusCheckRollup"}
    client.pull_requests.prs = [pr_dc(1, T1), pr_dc(2)]
    crawl(client)
    assert pr_row(1).ci_state is None
    assert states()["pull_request"].refused == '["statusCheckRollup"]'

    # A crawl that read no pull request learned nothing: the list stays.
    client.pull_requests.refused = set()
    client.pull_requests.listing_override = []
    crawl(client)
    assert states()["pull_request"].refused == '["statusCheckRollup"]'


def test_every_thread_the_pass_yields_is_stored(whygraph_db_initialized: Path) -> None:
    client = FakeClient(prs=[pr_dc(1, review_threads_total=150)])
    client.pull_requests.threads = {
        1: tuple(thread(cm("bob", f"t{i}")) for i in range(100))
    }
    crawl(client)
    row = pr_row(1)
    assert len(json.loads(row.review_threads)) == 100
    assert (row.review_threads_total, row.review_threads_synced) == (150, 1)


# ---------------------------------------------------------------------------
# Plan 85: the sweep of the open pull requests
# ---------------------------------------------------------------------------


def age_sweep(minutes: int, repo: str | None = None) -> None:
    """Move the last sweep ``minutes`` into the past."""
    past = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    with get_session() as session:
        state = session.get(ForgeCrawlState, "open_sweep")
        state.crawled_at = past.isoformat()
        state.repo = repo or state.repo
        session.add(state)


def sweep_client(*prs: PullRequestDC) -> FakeClient:
    """A crawled client whose next listing returns no pull request."""
    client = FakeClient(prs=list(prs))
    crawl(client)
    assert client.pull_requests.sweep_calls == []
    client.pull_requests.listing_override = []
    return client


def test_a_sweep_sees_what_does_not_move_updated_at(
    whygraph_db_initialized: Path,
) -> None:
    open_thread = thread(cm("bob", "please change"))
    client = FakeClient(
        prs=[
            pr_dc(1, review_threads_total=1, ci_state="PENDING"),
            pr_dc(2, state="closed"),
        ]
    )
    client.pull_requests.threads = {1: (open_thread,)}
    crawl(client)
    assert json.loads(pr_row(1).review_threads)[0]["resolved"] is False

    client.pull_requests.listing_override = []
    client.pull_requests.prs = [
        pr_dc(1, review_threads_total=1, ci_state="FAILURE", mergeable="CONFLICTING")
    ]
    client.pull_requests.threads = {1: (replace(open_thread, resolved=True),)}
    # Not due inside the hour: neither the sweep nor the threads.
    c = crawl(client)
    assert client.pull_requests.sweep_calls == []
    assert "sweep" not in c.summary

    age_sweep(61)
    c = crawl(client)

    assert c.error is None
    assert client.pull_requests.sweep_calls == [[1]]
    assert " · sweep: 1 open PRs" in c.summary
    row = pr_row(1)
    assert (row.ci_state, row.mergeable) == ("failure", "conflicting")
    assert json.loads(row.review_threads)[0]["resolved"] is True

    # Stamped: the next crawl is not due again.
    crawl(client)
    assert client.pull_requests.sweep_calls == [[1]]


def test_a_full_walk_stamps_the_sweep_without_running_it(
    whygraph_db_initialized: Path,
) -> None:
    crawl(FakeClient(prs=[pr_dc(1)]))
    stamps = states()
    assert stamps["open_sweep"].crawled_at == stamps["pull_request"].crawled_at
    assert stamps["open_sweep"].repo == "acme/widgets"


def test_the_sweep_leaves_out_what_the_crawl_has_read(
    whygraph_db_initialized: Path,
) -> None:
    client = sweep_client(pr_dc(3), pr_dc(2), pr_dc(1))
    client.pull_requests.listing_override = [(2, T0)]
    age_sweep(61)
    crawl(client)
    assert client.pull_requests.by_numbers_calls == [[2]]
    assert client.pull_requests.sweep_calls == [[1, 3]]


def test_a_capped_sweep_rotates(
    whygraph_db_initialized: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(github_crawler, "OPEN_SWEEP_MAX", 2)
    client = sweep_client(pr_dc(3), pr_dc(2), pr_dc(1))
    age_sweep(61)
    c = crawl(client)
    assert " · sweep: 2 open PRs · 1 not swept (cap)" in c.summary
    age_sweep(61)
    crawl(client)
    assert client.pull_requests.sweep_calls == [[1, 2], [3, 1]]


def test_a_failed_sweep_keeps_what_it_read_and_is_tried_again(
    whygraph_db_initialized: Path,
) -> None:
    client = sweep_client(pr_dc(2), pr_dc(1))
    client.pull_requests.prs = [
        pr_dc(2, ci_state="SUCCESS"),
        pr_dc(1, ci_state="SUCCESS"),
    ]
    age_sweep(61)
    before = states()["open_sweep"].crawled_at
    client.pull_requests.sweep_fails_after = 1

    c = crawl(client)

    assert c.error is None
    assert "sweep: 1 open PRs · sweep stopped: sweep failed" in c.summary
    assert (pr_row(1).ci_state, pr_row(2).ci_state) == ("success", None)
    assert states()["open_sweep"].crawled_at == before

    client.pull_requests.sweep_fails_after = None
    crawl(client)
    assert pr_row(2).ci_state == "success"
    assert states()["open_sweep"].crawled_at > before


def test_a_failed_write_of_the_sweep_does_not_fail_the_crawl(
    whygraph_db_initialized: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = sweep_client(pr_dc(1))
    age_sweep(61)
    before = states()["open_sweep"].crawled_at

    def broken(*args, **kw):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(github_crawler, "_upsert_prs", broken)
    c = crawl(client)

    assert c.error is None
    assert "sweep stopped: database is locked" in c.summary
    assert states()["open_sweep"].crawled_at == before


def test_a_deleted_pr_and_an_empty_sweep_are_complete(
    whygraph_db_initialized: Path,
) -> None:
    client = sweep_client(pr_dc(1))
    client.pull_requests.prs = []
    age_sweep(61)
    before = states()["open_sweep"].crawled_at

    c = crawl(client)

    assert client.pull_requests.sweep_calls == [[1]]
    assert "sweep" not in c.summary
    assert states()["open_sweep"].crawled_at > before
    assert pr_row(1).state == "open"


def test_the_sweep_holds_no_session_across_the_network(
    whygraph_db_initialized: Path,
) -> None:
    client = sweep_client(pr_dc(1))
    age_sweep(61)
    plain = client.pull_requests._sweep

    def writes_beside(numbers):
        # Another writer gets through at once while the network is read.
        conn = sqlite3.connect(whygraph_db_initialized, timeout=0)
        conn.execute("BEGIN IMMEDIATE")
        conn.rollback()
        conn.close()
        yield from plain(numbers)

    client.pull_requests._sweep = writes_beside
    assert " · sweep: 1 open PRs" in crawl(client).summary


def test_a_swept_pr_gets_the_second_read(whygraph_db_initialized: Path) -> None:
    client = sweep_client(pr_dc(1, mergeable="MERGEABLE", head_sha="a"))
    client.pull_requests.prs = [pr_dc(1, mergeable="UNKNOWN", head_sha="a")]
    client.pull_requests.merge_rounds = [{1: MergeState(1, "open", "CONFLICTING", "a")}]
    age_sweep(61)
    crawl(client)
    assert client.pull_requests.merge_calls == [[1]]
    assert pr_row(1).mergeable == "conflicting"


def test_the_sweep_records_a_refusal(whygraph_db_initialized: Path) -> None:
    client = sweep_client(pr_dc(1))
    assert states()["pull_request"].refused == "[]"
    age_sweep(61)
    client.pull_requests.refused = {"statusCheckRollup"}
    crawl(client)
    assert states()["pull_request"].refused == '["statusCheckRollup"]'


# ---------------------------------------------------------------------------
# The search rows in discussion_doc (plan 84, section 5.2)
# ---------------------------------------------------------------------------


def docs(kind: str, number: int) -> list[tuple]:
    """``(part, idx, author, path, title, text)`` of one item, in stored order."""
    with get_session() as session:
        rows = session.connection().exec_driver_sql(
            "SELECT part, idx, author, path, title, text FROM discussion_doc "
            "WHERE kind = ? AND number = ? ORDER BY id",
            (kind, number),
        )
        return [tuple(r) for r in rows.all()]


def doc_ids(kind: str, number: int) -> list[int]:
    with get_session() as session:
        rows = session.connection().exec_driver_sql(
            "SELECT id FROM discussion_doc WHERE kind = ? AND number = ? ORDER BY id",
            (kind, number),
        )
        return [r[0] for r in rows.all()]


def matches(word: str) -> list[tuple[str, int, str]]:
    with get_session() as session:
        rows = session.connection().exec_driver_sql(
            "SELECT d.kind, d.number, d.part FROM discussion_fts "
            "JOIN discussion_doc d ON d.id = discussion_fts.rowid "
            "WHERE discussion_fts MATCH ? ORDER BY d.kind, d.number, d.id",
            (f'"{word}"',),
        )
        return [tuple(r) for r in rows.all()]


def test_a_new_pr_and_a_new_issue_get_their_docs(whygraph_db_initialized: Path) -> None:
    client = FakeClient(
        prs=[
            pr_dc(
                9,
                T1,
                title="Add the cache",
                body="why we cache",
                comments=(cm("ann", "first comment"), cm("bot", "noise", bot=True)),
                review_summaries=(Review("rev", "APPROVED", T1, body="looks right"),),
            ),
            pr_dc(5, T0, body=""),
        ],
        issues=[issue_dc(3, T0, comments=(cm("bob", "same here"),))],
    )

    c = crawl(client)

    assert c.error is None and c.docs_failed is False
    assert docs("pr", 9) == [
        ("title", 0, "dev", None, "Add the cache", ""),
        ("body", 0, "dev", None, "", "why we cache"),
        ("comment", 0, "ann", None, "", "first comment"),
        ("review", 0, "rev", None, "", "looks right"),
    ]
    assert docs("pr", 5) == [("title", 0, "dev", None, "PR 5", "")]
    assert docs("issue", 3) == [
        ("title", 0, "dev", None, "Issue 3", ""),
        ("body", 0, "dev", None, "", "body"),
        ("comment", 0, "bob", None, "", "same here"),
    ]
    assert matches("noise") == []  # a bot's comment is not stored, so not indexed


def test_the_thread_pass_adds_thread_docs_and_an_update_keeps_them(
    whygraph_db_initialized: Path,
) -> None:
    client = FakeClient(prs=[pr_dc(9, T1, review_threads_total=1)])
    client.pull_requests.threads[9] = (
        thread(
            cm("linter", "automated remark", bot=True),
            cm("ann", "because of the retry budget"),
            path="src/retry.py",
        ),
    )
    crawl(client)
    assert docs("pr", 9)[-1] == (
        "thread",
        0,
        "ann",
        "src/retry.py",
        "",
        "because of the retry budget",
    )
    assert matches("budget") == [("pr", 9, "thread")]
    assert matches("automated") == []  # the bot opener is stored, never indexed

    # The PR is edited and the thread pass fails: the kept threads stay indexed.
    client.pull_requests.prs = [pr_dc(9, T2, title="renamed", review_threads_total=1)]
    client.pull_requests.thread_pass_kw = {"fail_after": 0}
    c = crawl(client)
    assert c.error is None
    assert docs("pr", 9)[0] == ("title", 0, "dev", None, "renamed", "")
    assert matches("budget") == [("pr", 9, "thread")]
    assert matches("renamed") == [("pr", 9, "title")]


def test_an_updated_item_is_found_by_its_new_words_only(
    whygraph_db_initialized: Path,
) -> None:
    client = FakeClient(
        prs=[pr_dc(9, T1, comments=(cm("ann", "the zebra plan"),))],
        issues=[issue_dc(3, T0, body="about walrus")],
    )
    crawl(client)
    assert matches("zebra") == [("pr", 9, "comment")]
    assert matches("walrus") == [("issue", 3, "body")]

    client.pull_requests.prs = [pr_dc(9, T2, comments=(cm("ann", "the giraffe plan"),))]
    client.issues.issues = [issue_dc(3, T2, body="about narwhal")]
    crawl(client)

    assert matches("giraffe") == [("pr", 9, "comment")] and matches("zebra") == []
    assert matches("narwhal") == [("issue", 3, "body")] and matches("walrus") == []


def test_a_reread_without_a_text_change_writes_no_doc_row(
    whygraph_db_initialized: Path,
) -> None:
    """An incremental crawl rewrites every listed PR; its docs are left alone."""
    client = FakeClient(prs=[pr_dc(9, T1, comments=(cm("ann", "stable text"),))])
    crawl(client)
    before = doc_ids("pr", 9)

    client.pull_requests.prs = [
        pr_dc(9, T2, labels=("bug",), comments=(cm("ann", "stable text"),))
    ]
    crawl(client)

    assert pr_row(9).updated_at == T2  # the row was rewritten
    assert doc_ids("pr", 9) == before  # same rowids: no delete, no insert


def test_a_dropped_index_does_not_fail_the_crawl(
    whygraph_db_initialized: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The docs are derived data: the PR and issue rows are still stored."""
    conn = sqlite3.connect(whygraph_db_initialized)
    conn.execute("DROP TABLE discussion_fts")  # the triggers now fail every write
    conn.commit()
    conn.close()
    client = FakeClient(
        prs=[pr_dc(n, T1, body="secretword in a body") for n in (9, 5, 1)],
        issues=[issue_dc(3, T0)],
    )

    with caplog.at_level("WARNING"):
        c = crawl(client)

    assert c.error is None
    assert c.docs_failed is True
    snap = snapshot()
    assert [p[0] for p in snap["prs"]] == [1, 5, 9]
    assert [i[0] for i in snap["issues"]] == [3]
    assert states()["pull_request"].repo == "acme/widgets"
    assert "could not write the discussion index (OperationalError)" in caplog.text
    assert caplog.text.count("could not write the discussion index") == 1
    # Neither the statement nor a parameter: they hold the discussion's text.
    assert "secretword" not in caplog.text and "INSERT" not in caplog.text


# ---- forge_mention (plan 85, 5.2) -----------------------------------------


def mention_table() -> list[tuple[str, str, int]]:
    with get_session() as session:
        rows = session.connection().exec_driver_sql(
            "SELECT src_kind, src_ref, dst_number FROM forge_mention "
            "ORDER BY src_kind, src_ref, dst_number"
        )
        return [tuple(row) for row in rows.all()]


def clear_mentions() -> None:
    with get_session() as session:
        session.connection().exec_driver_sql("DELETE FROM forge_mention")


# The fake client is Acme/Widgets; the URL's letter case differs.
_URL = "https://github.com/acme/widgets/issues/"
_OTHER = "https://github.com/acme/other/issues/99"


def test_the_crawl_writes_mentions_for_new_and_updated_prs(
    whygraph_db_initialized: Path,
) -> None:
    pr = pr_dc(
        1,
        T0,
        title="not read #90",
        body=f"#1 is me, see #2 and {_URL}3 not {_OTHER}",
        comments=(cm("dev", "#4"), cm("ci[bot]", "#91", bot=True)),
        review_summaries=(Review("dev", "APPROVED", T0, body="#5"),),
    )
    client = FakeClient(prs=[pr])
    crawl(client)
    assert mention_table() == [("pr", "1", n) for n in (2, 3, 4, 5)]

    client.pull_requests.prs = [pr_dc(1, T1, body="now #6")]
    crawl(client)
    assert mention_table() == [("pr", "1", 6)]


def test_the_thread_pass_adds_thread_mentions_and_keeps_the_others(
    whygraph_db_initialized: Path,
) -> None:
    client = FakeClient(prs=[pr_dc(1, T0, body="#2", review_threads_total=1)])
    client.pull_requests.threads = {1: (thread(cm("dev", f"#3 {_URL}4")),)}
    crawl(client)
    assert mention_table() == [("pr", "1", n) for n in (2, 3, 4)]

    # A re-read keeps the stored threads, so their mentions stay too.
    client.pull_requests.prs = [pr_dc(1, T1, body="#5", review_threads_total=1)]
    client.pull_requests.thread_pass_kw = {"stop_after": 0}
    crawl(client)
    assert mention_table() == [("pr", "1", n) for n in (3, 4, 5)]


def test_the_crawl_writes_issue_mentions_and_skips_an_unchanged_issue(
    whygraph_db_initialized: Path,
) -> None:
    body = f"#7 is me, {_URL}8 not {_OTHER}"
    issue = issue_dc(7, T0, title="#90", body=body, comments=(cm("dev", "#9"),))
    client = FakeClient(issues=[issue])
    crawl(client)
    assert mention_table() == [("issue", "7", 8), ("issue", "7", 9)]

    clear_mentions()
    crawl(client)
    assert mention_table() == []

    client.issues.issues = [issue_dc(7, T1, body="#10")]
    crawl(client)
    assert mention_table() == [("issue", "7", 10)]
