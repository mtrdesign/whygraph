"""GitHubCrawler - pull a repository's PRs and issues from GitHub.

Reads the pull requests and issues exposed by
:class:`whygraph.services.github.GitHubClient` into the ``pullrequest``
and ``issue`` tables, one row per number. PR ``closing_issue_numbers``
are flattened into ``prissuelink`` rows under ``link_kind='closes'``.
Milestones are few: every crawl re-lists all of them into the ``milestone``
table and deletes the ones GitHub no longer has (kind ``"milestone"`` keeps
a state row too, but its watermark is never used to filter).
Releases are one request for the newest ones; rows are only added or updated,
never deleted, and a failed read leaves them (and their state row, kind
``"release"``) as they were without failing the crawl.
At most hourly, a crawl also re-reads the open PRs its listing did not return
(the sweep, kind ``"open_sweep"``): a resolved review thread, a finished check
or a new merge conflict does not move ``updatedAt``.

Each kind keeps a ``forge_crawl_state`` row (the repository and the
newest ``updatedAt`` seen). With a matching row the crawl is
*incremental*: it asks GitHub only for items updated since that mark,
re-reads and rewrites every PR that listing returns (some discussion edits
do not move ``updatedAt``), and rewrites only issues that changed. Without
a matching row (first crawl, another repository, a database written by the
old insert-only crawler, or a row stored below :data:`FORGE_FIELDS_VERSION`)
it is a *full walk*, newest-first; the last case also rewrites rows whose
``updatedAt`` is unchanged, once.

:meth:`GitHubCrawler.work` runs in three phases so SQLite's write lock is
never held across the network: (a) read the state in a short session,
(b) drain GitHub with no session open, (c) write rows in chunked
transactions and the state rows last, in a transaction of their own. A
crawl that fails anywhere leaves the state unchanged, so the next one
re-lists the same items.

After the state is saved, a resumable **thread pass** fetches the review
threads of PRs that have any and are not synced yet, newest first, writing
each batch in its own short transaction and stopping at a rate-limit
floor; the next crawl resumes it. Its stops and errors never fail the crawl.
Last, a short **second read** asks again for the merge states that were
``UNKNOWN``, because GitHub works them out only after the first question.

What is stored follows plan 62's R19: bot and minimized comments are not
stored, except a review thread's opener (kept, flagged and clipped, as
context for a human reply).

Every written PR and issue also gets its search rows in ``discussion_doc``
(:mod:`whygraph.db.discussion_index`), in the same transaction. They are
derived data: a failed write of them never fails the crawl
(:class:`_DocIndex`), and the scan's end repairs the index.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from typing import NamedTuple, TypeVar

from rich.progress import Progress
from sqlalchemy.exc import DatabaseError
from sqlmodel import col, delete, select, update

from whygraph.db import get_session
from whygraph.db.discussion_index import issue_docs, pr_docs, replace_docs
from whygraph.db.forge_links import (
    issue_mention_texts,
    mentioned_numbers,
    pr_commit_rows,
    pr_mention_texts,
    replace_mentions,
    replace_pr_commits,
)
from whygraph.db.models.forge_crawl_state import ForgeCrawlState
from whygraph.db.models.issue import Issue as IssueRow
from whygraph.db.models.milestone import Milestone as MilestoneRow
from whygraph.db.models.pr_issue_link import PRIssueLink
from whygraph.db.models.pull_request import PullRequest as PullRequestRow
from whygraph.db.models.release import Release as ReleaseRow
from whygraph.services.github import GitHubClient, GitHubError
from whygraph.services.github.commands import parse_github_ts
from whygraph.services.github.issue import Issue as IssueDC
from whygraph.services.github.milestones import Milestone as MilestoneDC
from whygraph.services.github.pull_request import Comment as CommentDC
from whygraph.services.github.pull_request import PullRequest as PullRequestDC
from whygraph.services.github.pull_request import Review as ReviewDC
from whygraph.services.github.pull_request import ReviewThread as ReviewThreadDC
from whygraph.services.github.pull_requests import THREAD_BATCH, MergeState
from whygraph.services.github.releases import Release as ReleaseDC

from .crawler import Crawler

_log = logging.getLogger(__name__)

_T = TypeVar("_T")

WRITE_CHUNK = 500

FORGE_FIELDS_VERSION = 4
"""Version of the fields the crawl stores (``forge_crawl_state.fields_version``).

A kind stored below it is walked in full and every row rewritten once,
bypassing the ``updated_at`` equality skip, so a database written before
the phase 2 fields (milestone, assignees, reviews, PR files, ...) is
backfilled by one scan. Bump it whenever a crawl must re-read old rows.

1: milestone, assignees, reviews, PR files and line counts.
2: review summaries, thread totals, issue comments, comment totals; bot and
minimized comments no longer stored (R19).
3: ``trusted`` on stored PR comments, review summaries and thread comments of
humans, and ``pull_request.author_trusted`` (plan 72).
4: the newest comments beside the first ones, ``mergeable`` and ``ci_state`` of
a PR, ``trusted`` on issue comments and ``issue.author_trusted`` (plan 85).
"""

COMMENTS_PAGE = 100
"""Comments of the first page. An item with no more is stored whole."""

COMMENTS_HEAD = 20
"""Human comments kept from the start of a longer conversation, before the
newest 80. Not lower than ``[rationale].pr_discussion_max_comments``' default:
a rationale card reads that many from the start."""

THREAD_PASS_POINT_FLOOR = 1000
"""Rate-limit points the thread pass leaves unspent (20 % of an hourly budget).

Kept for the installation's other projects and the next forge run; the
pass stops below it and the next crawl resumes.
"""

TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
"""``authorAssociation`` values trusted in a public repository (plan 72, 5.3)."""

OPEN_SWEEP_INTERVAL_SEC = 60 * 60
"""Least time between two sweeps of the open PRs, by the crawls' own times."""

OPEN_SWEEP_MAX = 300
"""Open PRs one sweep re-reads, the longest unread first."""

MERGE_STATE_WAIT_SEC = 5
"""Seconds GitHub gets to work out the merge states before they are read again.
On four public repositories every state was known at the first check, after 3."""

MERGE_STATE_ROUNDS = 2
"""Most times one crawl asks again for the merge states that are unknown."""

RELEASE_BODY_STORE_CHARS = 20_000
"""Characters kept of a release's notes."""

BOT_OPENER_STORE_CHARS = 300
"""Characters kept of a bot or minimized review-thread opener's body (R19)."""


class _State(NamedTuple):
    """Plain copy of a ``forge_crawl_state`` row (ORM rows expire on commit)."""

    repo: str
    watermark: str | None
    fields_version: int = 0
    refused: str | None = None


def _chunks(items: list[_T], size: int) -> Iterator[list[_T]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _is_full(state: _State | None, repo: str) -> bool:
    return state is None or state.repo != repo or _is_stale(state)


def _is_stale(state: _State | None) -> bool:
    """Whether ``state`` was written before :data:`FORGE_FIELDS_VERSION`."""
    return state is not None and state.fields_version < FORGE_FIELDS_VERSION


def _incremental(state: _State | None, repo: str) -> bool:
    return not _is_full(state, repo) and state.watermark is not None


def _sweep_due(state: ForgeCrawlState | None, repo: str, now: str) -> bool:
    """Whether the last sweep of ``repo`` is an interval older than ``now``."""
    if state is None or state.repo != repo:
        return True
    age = datetime.fromisoformat(now) - datetime.fromisoformat(state.crawled_at)
    return age >= timedelta(seconds=OPEN_SWEEP_INTERVAL_SEC)


class _DocIndex:
    """Writes the search rows of one crawl's PRs and issues.

    The rows in ``discussion_doc`` are derived data, so a write of them
    that fails must not fail the crawl. SQLite rolls back the failed
    statement alone: the PR and issue rows of the same transaction are
    still committed. After the first failure no more docs are written in
    this crawl, and :attr:`failed` tells the scan to check the whole index
    at its end.

    Attributes
    ----------
    failed : bool
        Whether a write failed.
    """

    def __init__(self) -> None:
        self.failed = False

    def pr(self, session, row: PullRequestRow) -> None:
        """Write the docs of a PR row about to be stored."""
        self._write(
            session,
            "pr",
            row.number,
            lambda: pr_docs(
                number=row.number,
                title=row.title,
                body=row.body,
                author=row.author,
                created_at=row.created_at,
                comments=row.comments,
                review_summaries=row.review_summaries,
                review_threads=row.review_threads,
            ),
        )

    def issue(self, session, row: IssueRow) -> None:
        """Write the docs of an issue row about to be stored."""
        self._write(
            session,
            "issue",
            row.number,
            lambda: issue_docs(
                number=row.number,
                title=row.title,
                body=row.body,
                author=row.author,
                created_at=row.created_at,
                comments=row.comments,
            ),
        )

    def _write(self, session, kind: str, number: int, build) -> None:
        if self.failed:
            return
        try:
            replace_docs(session, kind, number, build())
        except DatabaseError as exc:
            # The class name only: the error's text holds the statement and
            # its parameters, which are the discussion's text.
            self.failed = True
            _log.warning(
                "could not write the discussion index (%s); the scan's end rebuilds it",
                type(exc).__name__,
            )


class GitHubCrawler(Crawler):
    """Crawl the repository's pull requests and issues, incrementally.

    A kind with no matching ``forge_crawl_state`` row is walked in full
    (sized by a ``totalCount`` query); an empty-repository row walks the
    first page again; otherwise only what changed since the stored
    watermark is fetched and only changed rows are written. See the
    module docstring for the fetch-then-write order.

    :class:`GitHubClient.check_auth` runs at the top of :meth:`work`
    so a missing or unauthenticated ``gh`` CLI surfaces as
    :class:`whygraph.services.github.GitHubError` before any pagination
    starts. The base class captures the exception into :attr:`error`
    without affecting any sibling crawler in the same scan.

    Parameters
    ----------
    progress : rich.progress.Progress
        Shared Progress instance owned by the orchestrator.
    client : GitHubClient
        The GitHub client to read PRs and issues through. Typically
        constructed via :meth:`GitHubClient.for_repository`.

    Attributes
    ----------
    docs_failed : bool
        Whether a write of the search rows (``discussion_doc``) failed in
        this crawl. The crawl itself goes on; the scan then runs the full
        check of the discussion index at its end.
    """

    def __init__(self, progress: Progress, *, client: GitHubClient) -> None:
        super().__init__("github", progress, total=None)
        self._client = client
        self._docs = _DocIndex()
        self._merge_unknown: list[int] = []

    @property
    def docs_failed(self) -> bool:
        return self._docs.failed

    def work(self) -> None:
        GitHubClient.check_auth()
        repo = f"{self._client.owner}/{self._client.name}".lower()

        # (a) short read session, no writes. Copy to plain values: get_session()
        # commits (expiring ORM objects) and closes.
        with get_session() as session:
            states = {
                s.kind: _State(
                    repo=s.repo,
                    watermark=s.watermark,
                    fields_version=s.fields_version,
                    refused=s.refused,
                )
                for s in session.exec(select(ForgeCrawlState)).all()
            }
            stored_prs = dict(
                session.exec(
                    select(PullRequestRow.number, PullRequestRow.updated_at)
                ).all()
            )
            stored_issues = dict(
                session.exec(select(IssueRow.number, IssueRow.updated_at)).all()
            )

        # (b) drain the network with NO session open
        private = self._client.is_private()
        pr_state, issue_state = states.get("pull_request"), states.get("issue")
        full_pr, full_issue = _is_full(pr_state, repo), _is_full(issue_state, repo)
        # An incremental PR run rewrites every PR the listing returns, not only
        # those whose updatedAt moved: some discussion edits (review-thread
        # comment edits, bursts of reviews) do not move it (plan 62, risk 3a).
        # Issues keep the equality skip.
        force_pr = _is_stale(pr_state) or _incremental(pr_state, repo)
        force_issue = _is_stale(issue_state)
        if full_pr or full_issue:
            self.set_total(
                (len(self._client.pull_requests) if full_pr else 0)
                + (len(self._client.issues) if full_issue else 0)
            )
        prs, pr_marks = self._drain_prs(pr_state, repo)
        self._merge_unknown = [p.number for p in prs if _merge_state_unknown(p)]
        issues = self._drain(self._iter_issues(issue_state, repo))
        issue_marks = [i.updated_at for i in issues]
        milestones = self._drain(iter(self._client.milestones))
        milestone_marks = [m.updated_at for m in milestones]
        releases: list[ReleaseDC] | None
        try:
            releases = list(self._client.releases)
        except GitHubError as exc:
            _log.warning("could not read the releases: %s", exc)
            releases = None

        # (c) rows in short chunked transactions, then the state last
        fetched_at = datetime.now(timezone.utc).isoformat()
        forge_repo = (self._client.owner, self._client.name)
        pr_new = pr_upd = is_new = is_upd = 0
        for chunk in _chunks(prs, WRITE_CHUNK):
            with get_session() as session:
                n, u = _upsert_prs(
                    session,
                    chunk,
                    stored=stored_prs,
                    fetched_at=fetched_at,
                    force=force_pr,
                    private=private,
                    docs=self._docs,
                    repo=forge_repo,
                )
            pr_new, pr_upd = pr_new + n, pr_upd + u
        for chunk in _chunks(issues, WRITE_CHUNK):
            with get_session() as session:
                n, u = _upsert_issues(
                    session,
                    chunk,
                    stored=stored_issues,
                    fetched_at=fetched_at,
                    force=force_issue,
                    private=private,
                    docs=self._docs,
                    repo=forge_repo,
                )
            is_new, is_upd = is_new + n, is_upd + u
        with get_session() as session:
            _replace_milestones(session, milestones, fetched_at=fetched_at)
        if releases is not None:
            with get_session() as session:
                _upsert_releases(session, releases, fetched_at=fetched_at)
        with get_session() as session:
            _save_state(
                session,
                "pull_request",
                repo,
                pr_marks,
                pr_state,
                fetched_at,
                # A crawl that read no PR learned nothing about refusals.
                refused=sorted(self._client.pull_requests.refused) if prs else None,
            )
            _save_state(session, "issue", repo, issue_marks, issue_state, fetched_at)
            _save_state(
                session,
                "milestone",
                repo,
                milestone_marks,
                states.get("milestone"),
                fetched_at,
            )
            if releases is not None:
                _save_state(
                    session,
                    "release",
                    repo,
                    [r.published_at for r in releases if r.published_at],
                    states.get("release"),
                    fetched_at,
                )

        self.set_total(len(prs) + len(issues) + len(milestones))
        if full_pr and full_issue:
            self.summary = (
                f"{len(prs)} PRs · {len(issues)} issues · {len(milestones)} milestones"
            )
        else:
            self.summary = (
                f"{pr_new} new · {pr_upd} updated PRs · "
                f"{is_new} new · {is_upd} updated issues · "
                f"{len(milestones)} milestones"
            )
        if releases is None:
            self.summary += " · releases: failed"
        self.summary += self._open_sweep(
            repo,
            private,
            read={p.number for p in prs},
            full=not _incremental(pr_state, repo),
            fetched_at=fetched_at,
        )
        self.summary += self._thread_pass(private)
        self.summary += self._merge_state_pass()

    def _open_sweep(
        self,
        repo: str,
        private: bool,
        *,
        read: set[int],
        full: bool,
        fetched_at: str,
    ) -> str:
        """Re-read the stored open PRs this crawl did not read; return a summary suffix.

        Runs at most every :data:`OPEN_SWEEP_INTERVAL_SEC`, after the main
        crawl's rows and state are saved. At most :data:`OPEN_SWEEP_MAX` PRs,
        the longest unread first, so a project with more rotates through them.
        The network is drained with no session open. A failure never fails
        the crawl: what was read is still written, and the sweep's
        ``forge_crawl_state`` row keeps its old time, so the next crawl tries
        again.

        Parameters
        ----------
        repo : str
            ``owner/name``, case-folded.
        private : bool
            The repository's visibility, read once at the start of the crawl.
        read : set[int]
            The PRs this crawl has just read.
        full : bool
            Whether this crawl walked every PR; then there is nothing to
            sweep, and only the time is stored.
        fetched_at : str
            This crawl's time, which decides whether the sweep is due.

        Returns
        -------
        str
            ``""`` when the sweep was not due or had nothing to read, else
            ``" · sweep: N open PRs"``, plus ``" · M not swept (cap)"`` or
            ``" · sweep stopped: <error>"``.
        """
        prs: list[PullRequestDC] = []
        left = 0
        error: Exception | None = None
        try:
            with get_session() as session:
                state = session.get(ForgeCrawlState, "open_sweep")
                if not full and not _sweep_due(state, repo, fetched_at):
                    return ""
                stored = (
                    []
                    if full
                    else session.exec(
                        select(PullRequestRow.number, PullRequestRow.updated_at)
                        .where(PullRequestRow.state == "open")
                        .order_by(PullRequestRow.fetched_at, PullRequestRow.number)
                    ).all()
                )
            due = {n: updated for n, updated in stored if n not in read}
            numbers = list(due)[:OPEN_SWEEP_MAX]
            left = len(due) - len(numbers)
            try:
                for pr in self._client.pull_requests.by_numbers(
                    numbers, skip_missing=True
                ):
                    prs.append(pr)
            except Exception as exc:  # noqa: BLE001 - keep what was read so far
                error = exc
            self._merge_unknown += [p.number for p in prs if _merge_state_unknown(p)]
            for chunk in _chunks(prs, WRITE_CHUNK):
                with get_session() as session:
                    _upsert_prs(
                        session,
                        chunk,
                        stored=due,
                        fetched_at=fetched_at,
                        force=True,
                        private=private,
                        docs=self._docs,
                        repo=(self._client.owner, self._client.name),
                    )
            with get_session() as session:
                if prs:
                    pr_state = session.get(ForgeCrawlState, "pull_request")
                    if pr_state is not None:
                        pr_state.refused = json.dumps(
                            sorted(self._client.pull_requests.refused)
                        )
                if error is None:
                    _save_state(session, "open_sweep", repo, [], None, fetched_at)
        except Exception as exc:  # noqa: BLE001 - the sweep never fails the crawl
            error = error or exc
        if error is not None:
            _log.warning("the sweep of the open pull requests stopped: %s", error)
            return f" · sweep: {len(prs)} open PRs · sweep stopped: {error}"
        if not prs:
            return ""
        suffix = f" · sweep: {len(prs)} open PRs"
        return suffix + (f" · {left} not swept (cap)" if left else "")

    def _thread_pass(self, private: bool) -> str:
        """Fetch and store review threads of unsynced PRs; return a summary suffix.

        Runs after the main crawl's rows and state are saved. Selects PRs
        with ``review_threads_total > 0`` and ``review_threads_synced = 0``,
        newest ``updated_at`` first, and drains
        :meth:`PullRequests.review_threads` with no session open; the
        results are written in groups of :data:`THREAD_BATCH`, each in its
        own short transaction, between the iterator's network requests, and
        a PR is yielded only when all its threads (at most 100) are read, so
        a stop never writes a partial PR. A floor stop or a :class:`GitHubError` ends the
        pass without failing the crawl (what was yielded is still written);
        skipped PRs (a 502 / 504 alone) stay unsynced for the next crawl.

        Parameters
        ----------
        private : bool
            The repository's visibility, read once at the start of the crawl.

        Returns
        -------
        str
            ``""`` when no PR was due, else ``" · threads: N PRs synced"``
            plus ``" · M PRs pending (rate limit)"`` or
            ``" · thread pass stopped: <error>"`` when it stopped.
        """
        forge_repo = (self._client.owner, self._client.name)
        with get_session() as session:
            numbers = list(
                session.exec(
                    select(PullRequestRow.number)
                    .where(
                        col(PullRequestRow.review_threads_total) > 0,
                        PullRequestRow.review_threads_synced == 0,
                    )
                    .order_by(
                        col(PullRequestRow.updated_at).desc(),
                        col(PullRequestRow.number).desc(),
                    )
                ).all()
            )
        if not numbers:
            return ""
        run = self._client.pull_requests.review_threads(
            numbers, point_floor=THREAD_PASS_POINT_FLOOR
        )
        synced = 0
        error: Exception | None = None
        batch: list[tuple[int, tuple[ReviewThreadDC, ...] | None]] = []
        try:
            for result in run:
                batch.append(result)
                if len(batch) >= THREAD_BATCH:
                    synced += _write_threads(
                        batch, private, self._docs, repo=forge_repo
                    )
                    batch = []
        except Exception as exc:  # noqa: BLE001 - the thread pass never fails the crawl
            error = exc
        if batch:
            synced += _write_threads(batch, private, self._docs, repo=forge_repo)
        suffix = f" · threads: {synced} PRs synced"
        if error is not None:
            suffix += f" · thread pass stopped: {error}"
        elif run.stopped:
            suffix += f" · {len(run.pending)} PRs pending (rate limit)"
        return suffix

    def _merge_state_pass(self) -> str:
        """Ask again for the merge states this crawl read as unknown.

        GitHub works out ``mergeable`` only after somebody asks, so the
        crawl's own read is what starts it. Runs last, waits
        :data:`MERGE_STATE_WAIT_SEC` before each of at most
        :data:`MERGE_STATE_ROUNDS` rounds, and ends early once every state is
        known. No session is open during a wait or a request. A failure never
        fails the crawl: what was read is still written, and the rest stays as
        it was until a later crawl or sweep.

        Returns
        -------
        str
            ``""`` when no state was unknown, else ``" · merge state: N PRs
            read again"``, plus ``" · M still unknown"`` or
            ``" · merge state stopped: <error>"``.
        """
        pending = self._merge_unknown
        if not pending:
            return ""
        written = 0
        error: Exception | None = None
        for _ in range(MERGE_STATE_ROUNDS):
            time.sleep(MERGE_STATE_WAIT_SEC)
            answers: list[MergeState] = []
            try:
                for answer in self._client.pull_requests.merge_states(pending):
                    answers.append(answer)
            except Exception as exc:  # noqa: BLE001 - keep what was read so far
                error = exc
            known = [
                a
                for a in answers
                if a.state == "open" and a.mergeable not in (None, "UNKNOWN")
            ]
            try:
                for chunk in _chunks(known, WRITE_CHUNK):
                    with get_session() as session:
                        _write_merge_states(session, chunk)
                    written += len(chunk)
            except Exception as exc:  # noqa: BLE001 - never fails the crawl
                error = error or exc
            if error is not None:
                _log.warning("the second read of merge states stopped: %s", error)
                break
            pending = [
                a.number
                for a in answers
                if a.state == "open" and a.mergeable == "UNKNOWN"
            ]
            if not pending:
                break
        suffix = f" · merge state: {written} PRs read again"
        if error is not None:
            return f"{suffix} · merge state stopped: {error}"
        return suffix + (f" · {len(pending)} still unknown" if pending else "")

    def _drain(self, items: Iterator[_T]) -> list[_T]:
        """Collect ``items``, keeping the first per ``number``; advance per kept item."""
        kept: dict[int, _T] = {}
        for item in items:
            number = item.number  # type: ignore[attr-defined]
            if number not in kept:
                kept[number] = item
                self.advance(1)
        return list(kept.values())

    def _iter_issues(self, state: _State | None, repo: str) -> Iterator[IssueDC]:
        if _incremental(state, repo):
            return self._client.issues.updated_since(state.watermark)
        return iter(self._client.issues)

    def _drain_prs(
        self, state: _State | None, repo: str
    ) -> tuple[list[PullRequestDC], list[str]]:
        """Fetch the PRs to write and the ``updatedAt`` candidates for the mark."""
        if not _incremental(state, repo):
            prs = self._drain(iter(self._client.pull_requests))
            return prs, [p.updated_at for p in prs]
        listing: dict[int, str] = {}
        for number, updated_at in self._client.pull_requests.updates_since(
            state.watermark
        ):
            listing.setdefault(number, updated_at)
        # Re-read every listed PR, not only those whose updatedAt changed: the
        # listing is already bounded by the lookback, and edits that do not
        # move updatedAt (review-thread comments) are then still picked up
        # (plan 62, risk 3a).
        prs = self._drain(self._client.pull_requests.by_numbers(list(listing)))
        return prs, list(listing.values())


def _upsert_prs(
    session,
    prs: list[PullRequestDC],
    *,
    stored: dict[int, str],
    fetched_at: str,
    private: bool,
    force: bool = False,
    docs: _DocIndex | None = None,
    repo: tuple[str, str] | None = None,
) -> tuple[int, int]:
    """Write new and changed PRs; return ``(new, updated)``.

    Equal rows are skipped unless ``force`` (a fields backfill, or an
    incremental run, rewrites them). The thread pass owns
    ``review_threads``: an updated row keeps the stored threads (a transient
    row would carry the ``'[]'`` default), and every written row gets the
    sync flag from :func:`_set_thread_sync`. Every written row also gets
    its search rows through ``docs``, the kept threads included, and its
    ``forge_mention`` rows; ``repo`` is ``(owner, name)`` for the URLs there.
    """
    docs = docs or _DocIndex()
    new = updated = 0
    for pr in prs:
        if pr.number not in stored:
            row = _set_thread_sync(
                _pr_to_row(pr, fetched_at=fetched_at, private=private)
            )
            session.add(row)
            docs.pr(session, row)
            new += 1
        elif not force and stored[pr.number] == pr.updated_at:
            continue
        else:
            row = _pr_to_row(pr, fetched_at=fetched_at, private=private)
            existing = session.get(PullRequestRow, pr.number)
            if existing is not None:
                row.review_threads = existing.review_threads
                if _merge_state_unknown(pr) and existing.head_sha == row.head_sha:
                    row.mergeable = existing.mergeable
            session.merge(_set_thread_sync(row))
            docs.pr(session, row)
            session.exec(
                delete(PRIssueLink).where(
                    PRIssueLink.pr_number == pr.number,
                    PRIssueLink.link_kind == "closes",
                )
            )
            updated += 1
        replace_pr_commits(
            session,
            pr.number,
            pr_commit_rows(
                commit_titles=row.commit_titles,
                merge_commit_sha=row.merge_commit_sha,
                head_sha=row.head_sha,
            ),
        )
        _write_pr_mentions(session, row, repo)
        for issue_number in dict.fromkeys(pr.closing_issue_numbers):
            session.add(
                PRIssueLink(
                    pr_number=pr.number,
                    issue_number=issue_number,
                    link_kind="closes",
                )
            )
    return new, updated


def _write_pr_mentions(
    session, row: PullRequestRow, repo: tuple[str, str] | None
) -> None:
    """Replace a PR's ``forge_mention`` rows from the row as it is stored."""
    texts = pr_mention_texts(
        body=row.body,
        comments=row.comments,
        review_summaries=row.review_summaries,
        review_threads=row.review_threads,
    )
    numbers = mentioned_numbers(texts, repo=repo, own=row.number)
    replace_mentions(session, "pr", str(row.number), numbers)


def _write_issue_mentions(session, row: IssueRow, repo: tuple[str, str] | None) -> None:
    """Replace an issue's ``forge_mention`` rows from the row as it is stored."""
    texts = issue_mention_texts(body=row.body, comments=row.comments)
    numbers = mentioned_numbers(texts, repo=repo, own=row.number)
    replace_mentions(session, "issue", str(row.number), numbers)


def _set_thread_sync(row: PullRequestRow) -> PullRequestRow:
    """Set the thread-sync state of a PR row about to be written; return it.

    A PR with threads on GitHub is due for the thread pass again
    (``review_threads_synced = 0``; its stored threads stay until the pass
    replaces them); one without has nothing to fetch, so its threads are
    cleared and it counts as synced.
    """
    if row.review_threads_total:
        row.review_threads_synced = 0
    else:
        row.review_threads = "[]"
        row.review_threads_synced = 1
    return row


def _write_threads(
    results: list[tuple[int, tuple[ReviewThreadDC, ...] | None]],
    private: bool,
    docs: _DocIndex | None = None,
    repo: tuple[str, str] | None = None,
) -> int:
    """Store one group of thread-pass results in one transaction; return the count.

    A not-found PR (``None``) is stored with no threads; either way the row
    is marked synced. A PR whose row is gone is skipped. The row's search
    rows are written again through ``docs``, with the new threads, and so are
    its ``forge_mention`` rows.
    """
    docs = docs or _DocIndex()
    written = 0
    with get_session() as session:
        for number, threads in results:
            row = session.get(PullRequestRow, number)
            if row is None:
                continue
            row.review_threads = json.dumps(_stored_threads(threads or (), private))
            row.review_threads_synced = 1
            session.add(row)
            docs.pr(session, row)
            _write_pr_mentions(session, row, repo)
            written += 1
    return written


def _upsert_issues(
    session,
    issues: list[IssueDC],
    *,
    stored: dict[int, str],
    fetched_at: str,
    private: bool,
    force: bool = False,
    docs: _DocIndex | None = None,
    repo: tuple[str, str] | None = None,
) -> tuple[int, int]:
    """Write new and changed issues; return ``(new, updated)``.

    ``force`` rewrites rows whose ``updated_at`` is unchanged (a fields backfill).
    Every written row also gets its search rows through ``docs`` and its
    ``forge_mention`` rows; ``repo`` is ``(owner, name)`` for the URLs there.
    """
    docs = docs or _DocIndex()
    new = updated = 0
    for issue in issues:
        if issue.number not in stored:
            row = _issue_to_row(issue, fetched_at=fetched_at, private=private)
            session.add(row)
            docs.issue(session, row)
            _write_issue_mentions(session, row, repo)
            new += 1
        elif force or stored[issue.number] != issue.updated_at:
            row = _issue_to_row(issue, fetched_at=fetched_at, private=private)
            session.merge(row)
            docs.issue(session, row)
            _write_issue_mentions(session, row, repo)
            updated += 1
    return new, updated


def _replace_milestones(
    session, milestones: list[MilestoneDC], *, fetched_at: str
) -> None:
    """Store the full milestone listing and delete the rows it no longer has."""
    numbers = [m.number for m in milestones]
    session.exec(delete(MilestoneRow).where(col(MilestoneRow.number).not_in(numbers)))
    for m in milestones:
        session.merge(
            MilestoneRow(
                number=m.number,
                title=m.title,
                description=m.description,
                state=m.state,
                due_on=m.due_on,
                closed_at=m.closed_at,
                updated_at=m.updated_at,
                progress_pct=m.progress_pct,
                html_url=m.html_url,
                fetched_at=fetched_at,
            )
        )


def _upsert_releases(session, releases: list[ReleaseDC], *, fetched_at: str) -> None:
    """Add or update the listed releases; a row the listing lacks stays."""
    for r in releases:
        session.merge(
            ReleaseRow(
                tag_name=r.tag_name,
                name=r.name,
                body=None if r.body is None else r.body[:RELEASE_BODY_STORE_CHARS],
                published_at=r.published_at,
                prerelease=1 if r.prerelease else 0,
                author=r.author,
                html_url=r.html_url,
                fetched_at=fetched_at,
            )
        )


def _save_state(
    session,
    kind: str,
    repo: str,
    marks: list[str],
    previous: _State | None,
    now: str,
    refused: list[str] | None = None,
) -> None:
    """Store the new watermark: the newest of ``marks`` and the previous mark.

    ``refused`` (the optional fields GitHub refused) replaces the stored
    list; ``None`` keeps it, for the same repository.
    """
    candidates = list(marks)
    if previous is not None and previous.repo == repo and previous.watermark:
        candidates.append(previous.watermark)
    watermark = max(candidates, key=parse_github_ts) if candidates else None
    kept_refused = previous.refused if previous and previous.repo == repo else None
    session.merge(
        ForgeCrawlState(
            kind=kind,
            repo=repo,
            watermark=watermark,
            crawled_at=now,
            fields_version=FORGE_FIELDS_VERSION,
            refused=kept_refused if refused is None else json.dumps(refused),
        )
    )


def _pr_to_row(dc: PullRequestDC, *, fetched_at: str, private: bool) -> PullRequestRow:
    return PullRequestRow(
        number=dc.number,
        title=dc.title,
        body=dc.body,
        state=dc.state,
        draft=1 if dc.draft else 0,
        created_at=dc.created_at,
        updated_at=dc.updated_at,
        closed_at=dc.closed_at,
        merged_at=dc.merged_at,
        merge_commit_sha=dc.merge_commit_sha,
        head_sha=dc.head_sha,
        head_ref=dc.head_ref,
        base_ref=dc.base_ref,
        author=dc.author,
        html_url=dc.html_url,
        labels=json.dumps(list(dc.labels)),
        fetched_at=fetched_at,
        commit_titles=json.dumps(
            [
                {
                    "oid": c.oid,
                    "headline": c.headline,
                    "author_login": c.author_login,
                    "author_name": c.author_name,
                    "author_email": c.author_email,
                }
                for c in dc.commits
            ]
        ),
        comments=json.dumps(_stored_comments(_kept_comments(dc), private)),
        milestone=dc.milestone,
        assignees=json.dumps(list(dc.assignees)),
        review_decision=dc.review_decision,
        latest_reviews=json.dumps(
            [
                {"author": r.author, "state": r.state, "submitted_at": r.submitted_at}
                for r in dc.latest_reviews
            ]
        ),
        review_requests=json.dumps(list(dc.review_requests)),
        first_review_at=dc.first_review_at,
        files=json.dumps(list(dc.files)),
        additions=dc.additions,
        deletions=dc.deletions,
        changed_files=dc.changed_files,
        review_summaries=json.dumps(_stored_summaries(dc.review_summaries, private)),
        review_threads_total=dc.review_threads_total,
        comments_total=dc.comments_total,
        author_trusted=1
        if not dc.author_bot and _is_trusted(dc.association, private)
        else 0,
        mergeable=(
            dc.mergeable.lower()
            if dc.mergeable and dc.state == "open" and not _merge_state_unknown(dc)
            else None
        ),
        ci_state=dc.ci_state.lower() if dc.ci_state else None,
    )


def _write_merge_states(session, answers: list[MergeState]) -> None:
    """Store merge states on the open rows that still have the answer's head.

    A PR pushed to since the crawl read it keeps its row: the next crawl
    reads it whole.
    """
    for answer in answers:
        session.exec(
            update(PullRequestRow)
            .where(
                col(PullRequestRow.number) == answer.number,
                col(PullRequestRow.state) == "open",
                col(PullRequestRow.head_sha) == answer.head_sha,
            )
            .values(mergeable=answer.mergeable.lower())
        )


def _merge_state_unknown(dc: PullRequestDC) -> bool:
    """Whether GitHub has not computed an open PR's merge state yet."""
    return dc.state == "open" and dc.mergeable == "UNKNOWN"


def _issue_to_row(dc: IssueDC, *, fetched_at: str, private: bool) -> IssueRow:
    return IssueRow(
        number=dc.number,
        title=dc.title,
        body=dc.body,
        state=dc.state,
        created_at=dc.created_at,
        updated_at=dc.updated_at,
        closed_at=dc.closed_at,
        author=dc.author,
        html_url=dc.html_url,
        labels=json.dumps(list(dc.labels)),
        fetched_at=fetched_at,
        milestone=dc.milestone,
        assignees=json.dumps(list(dc.assignees)),
        state_reason=dc.state_reason,
        comments=json.dumps(_stored_comments(_kept_comments(dc), private)),
        comments_total=dc.comments_total,
        author_trusted=1
        if not dc.author_bot and _is_trusted(dc.association, private)
        else 0,
    )


def _is_human(c: CommentDC | ReviewDC) -> bool:
    """Whether a parsed comment or review is stored (neither bot nor minimized)."""
    return not c.bot and not c.minimized


def _is_trusted(association: str | None, private: bool) -> bool:
    """Whether a human writer is trusted (plan 72, 5.3); a bot never is."""
    return private or association in TRUSTED_ASSOCIATIONS


def _kept_comments(dc: PullRequestDC | IssueDC) -> tuple[CommentDC, ...]:
    """The conversation comments to store, oldest first.

    All of them while the first page holds the whole conversation. Else the
    first :data:`COMMENTS_HEAD` human ones and then the newest page, without
    those already taken: what lies between is not stored.
    """
    if dc.comments_total <= COMMENTS_PAGE:
        return dc.comments
    head = [c for c in dc.comments if _is_human(c)][:COMMENTS_HEAD]
    taken = {c.id for c in head}
    return (*head, *(c for c in dc.newest_comments if c.id not in taken))


def _stored_comments(comments: tuple[CommentDC, ...], private: bool) -> list[dict]:
    """Conversation comments (PR or issue) as stored: human, non-minimized only.

    Stored without ``bot`` / ``minimized`` keys (R19), with ``trusted``.
    """
    return [
        {
            "author": c.author,
            "body": c.body,
            "created_at": c.created_at,
            "trusted": _is_trusted(c.association, private),
        }
        for c in comments
        if _is_human(c)
    ]


def _stored_summaries(reviews: tuple[ReviewDC, ...], private: bool) -> list[dict]:
    """Review summaries as stored: human, non-minimized only, with ``trusted``."""
    return [
        {
            "author": r.author,
            "state": r.state,
            "body": r.body,
            "submitted_at": r.submitted_at,
            "trusted": _is_trusted(r.association, private),
        }
        for r in reviews
        if _is_human(r)
    ]


def _stored_threads(threads: tuple[ReviewThreadDC, ...], private: bool) -> list[dict]:
    """Review threads as stored (R19).

    Bot and minimized comments are dropped except the opener, and a thread
    with no human, non-minimized comment among those fetched (the first
    10) is not stored. The opener always carries ``bot`` and ``minimized``;
    a bot or minimized opener's body is clipped to
    :data:`BOT_OPENER_STORE_CHARS`. Other comments carry no flags;
    human comments carry ``trusted``. The anchor is stored as
    ``{"lines": [...], "added": bool}`` or ``None``; no raw diff hunk is stored.
    """
    stored: list[dict] = []
    for t in threads:
        if not t.comments or not any(_is_human(c) for c in t.comments):
            continue
        opener, rest = t.comments[0], t.comments[1:]
        body = (
            opener.body if _is_human(opener) else opener.body[:BOT_OPENER_STORE_CHARS]
        )
        comments = [
            {
                "author": opener.author,
                "body": body,
                "created_at": opener.created_at,
                "bot": opener.bot,
                "minimized": opener.minimized,
            }
            | (
                {}
                if opener.bot
                else {"trusted": _is_trusted(opener.association, private)}
            )
        ]
        comments += _stored_comments(rest, private)
        stored.append(
            {
                "path": t.path,
                "original_line": t.original_line,
                "anchor": (
                    {"lines": list(t.anchor.lines), "added": t.anchor.added}
                    if t.anchor is not None
                    else None
                ),
                "resolved": t.resolved,
                "outdated": t.outdated,
                "comments": comments,
                "comments_total": t.comments_total,
            }
        )
    return stored
