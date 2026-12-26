"""Reusable, lazy view of every pull request in a GitHub repository.

Exposes :class:`PullRequests` — a :class:`collections.abc.Collection`
of :class:`PullRequest` bound to one ``owner/name`` pair. Each
``len(prs)`` and ``for pr in prs`` re-issues a fresh ``gh api graphql``
call, so the collection is safe to iterate more than once and cheap to
size up-front (the count comes from ``repository.pullRequests.totalCount``,
which is a single small request).

Mirrors :class:`whygraph.services.git.Commits` on the github side.
Per-node parsing lives on :class:`PullRequest` (``from_graphql_node``);
this module owns only the outer concerns: query strings, pagination,
and the ``totalCount`` count query.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Collection, Iterator, Sequence
from enum import Enum
from typing import NamedTuple

from whygraph.core import Shell, ShellError

from .commands import (
    GhApiGraphqlCmd,
    floor_for,
    forbidden_under,
    is_gateway_timeout,
    paginate_graphql,
    parse_github_ts,
    tolerated_data,
)
from .exceptions import GitHubError
from .pull_request import PullRequest, ReviewThread
from .token import GH_TOKEN_ENV, token_env

_log = logging.getLogger(__name__)

_CI_FIELD = "        statusCheckRollup { state }\n"
"""The CI state of the PR's head commit; not every token may read it."""

_PR_FIELDS = (
    """\
        number title body state isDraft url
        createdAt updatedAt closedAt mergedAt
        mergeCommit { oid }
        headRefOid headRefName baseRefName
        author { __typename login }
        authorAssociation
        labels(first: 20) { nodes { name } }
        commits(first: 250) {
          nodes {
            commit {
              oid
              messageHeadline
              author {
                name
                email
                user { login }
              }
            }
          }
        }
        closingIssuesReferences(first: 50) { nodes { number } }
        comments(first: 100) {
          totalCount
          nodes { id author { __typename login } authorAssociation body createdAt isMinimized }
        }
        newestComments: comments(last: 80) {
          nodes { id author { __typename login } authorAssociation body createdAt isMinimized }
        }
        milestone { number }
        assignees(first: 10) { nodes { login } }
        reviewDecision
        latestOpinionatedReviews(first: 10) {
          nodes { author { login } state submittedAt }
        }
        reviewRequests(first: 10) {
          nodes { requestedReviewer { ... on User { login } ... on Bot { login } } }
        }
        reviews(first: 5, states: [APPROVED, CHANGES_REQUESTED, COMMENTED, DISMISSED]) {
          nodes { author { login } submittedAt }
        }
        reviewSummaries: reviews(last: 30, states: [APPROVED, CHANGES_REQUESTED, COMMENTED, DISMISSED]) {
          nodes { author { __typename login } authorAssociation state body submittedAt isMinimized }
        }
        reviewThreads { totalCount }
        files(first: 100) { nodes { path } }
        additions deletions changedFiles
        mergeable
"""
    + _CI_FIELD
)


PR_PAGE_SIZES = (50, 25, 10, 5)
"""Page sizes of the PR list query, tried in turn on a 502 / 504."""


def _list_query(size: int = PR_PAGE_SIZES[0], fields: str = _PR_FIELDS) -> str:
    """Return the full PR listing query for a page of ``size`` PRs."""
    return (
        f"""
query($owner: String!, $name: String!, $cursor: String) {{
  repository(owner: $owner, name: $name) {{
    pullRequests(
      first: {size}
      after: $cursor
      states: [OPEN, CLOSED, MERGED]
      orderBy: {{field: UPDATED_AT, direction: DESC}}
    ) {{
      pageInfo {{ hasNextPage endCursor }}
      nodes {{
"""
        + fields
        + """      }
    }
  }
}
"""
    )


_UPDATES_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(
      first: 100
      after: $cursor
      states: [OPEN, CLOSED, MERGED]
      orderBy: {field: UPDATED_AT, direction: DESC}
    ) {
      pageInfo { hasNextPage endCursor }
      nodes { number updatedAt }
    }
  }
}
"""

CI_STATE_REFUSAL = "statusCheckRollup"
"""The name :attr:`PullRequests.refused` holds when CI state may not be read."""

_OPTIONAL_FIELDS = ("reviewRequests", CI_STATE_REFUSAL)

_TOLERATE = forbidden_under(*_OPTIONAL_FIELDS)
"""What an installation token may lack the permission for is not a failure: a
team review request, and the CI state."""

DETAILS_BATCH = 20
"""PRs per details request.

20 x (250 commits + 180 comments + 100 files + 50 refs + 20 labels + up
to 55 reviews and review requests) stays far under GitHub's 500k-node
limit; a 502 / 504 halves it (see :data:`MIN_DETAILS_BATCH`).
"""

MIN_DETAILS_BATCH = 2
"""Smallest details batch a 502 / 504 halves down to (20, 10, 5, 2)."""

MERGE_STATE_BATCH = 100
"""PRs per request of :meth:`PullRequests.merge_states` (1 point each)."""

_COUNT_QUERY = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: [OPEN, CLOSED, MERGED]) {
      totalCount
    }
  }
}
"""

THREAD_PAGE = 20
"""Review threads per page."""

MIN_THREAD_PAGE = 5
"""Smallest follow-up page: a 502 / 504 halves it (20, 10, 5)."""

THREAD_MAX_PER_PR = 100
"""Review threads read of one PR, in GitHub's order."""

_THREAD_FIELDS = """\
        number
        reviewThreads(first: 20) {
          totalCount
          pageInfo { hasNextPage endCursor }
          nodes { id path originalLine isResolved isOutdated subjectType diffSide
            comments(first: 10) { totalCount nodes { author { __typename login } authorAssociation body createdAt isMinimized diffHunk } } }
        }
"""
"""Fields of the thread pass: a page of 20 threads, 10 comments each.

Only the first comment's ``diffHunk`` is used (the anchor,
:meth:`ReviewThread.from_graphql_node`); the others are discarded at
parse. The rest of a longer PR is read page by page, up to
:data:`THREAD_MAX_PER_PR`; the list pass's ``reviewThreads { totalCount }``
reports what lies past that.
"""

THREAD_BATCH = 5
"""PRs per thread-pass request; a 502 / 504 halves it down to 1 (5, 2, 1).

5, not 10, because ``diffHunk`` adds bytes (measured on 5 heavy biome
PRs: 1 point, about 711 KB, 2.5 s per batch).
"""


def _is_missing_alias(error: object) -> bool:
    """Whether one GraphQL error says that a ``prN`` alias cannot be resolved.

    A deleted PR makes ``gh`` exit non-zero with ``data`` holding a null
    alias and a ``NOT_FOUND`` error whose ``path`` is exactly
    ``["repository", "prN"]``.
    """
    return (
        isinstance(error, dict)
        and error.get("type") == "NOT_FOUND"
        and isinstance(error.get("path"), list)
        and len(error["path"]) == 2
        and error["path"][0] == "repository"
        and str(error["path"][1]).startswith("pr")
    )


def _not_found(payload: dict) -> bool:
    """Tolerate a batch whose only errors are unresolvable ``prN`` aliases.

    Any other error, or a mix, is not tolerated.
    """
    errors = payload.get("errors")
    return (
        isinstance(payload.get("data"), dict)
        and isinstance(errors, list)
        and bool(errors)
        and all(_is_missing_alias(e) for e in errors)
    )


ThreadResult = tuple[int, tuple[ReviewThread, ...] | None]
"""One thread-pass result: a PR number and its threads (``None`` = not found)."""


class MergeState(NamedTuple):
    """The merge state of one PR, as :meth:`PullRequests.merge_states` reads it.

    Attributes
    ----------
    number : int
        The PR number.
    state : str
        ``open``, ``closed`` or ``merged``.
    mergeable : str or None
        ``MERGEABLE``, ``CONFLICTING``, or ``UNKNOWN`` while GitHub still
        works it out.
    head_sha : str or None
        The head commit the answer is about.
    """

    number: int
    state: str
    mergeable: str | None
    head_sha: str | None


class _Outcome(Enum):
    """How reading the rest of one PR's threads ended without a result."""

    STOPPED = "the rate-limit floor"
    SKIPPED = "a page timed out at the smallest size"


class ThreadPass(Iterator[ThreadResult]):
    """One run of the review-thread pass, iterated batch by batch.

    Returned by :meth:`PullRequests.review_threads`. Iterating sends
    aliased ``pullRequest(number:)`` requests of :data:`THREAD_BATCH`
    PRs and yields ``(number, threads)`` per PR, only when that PR is
    complete (or holds :data:`THREAD_MAX_PER_PR` threads). Of one batch, the
    PRs that fit on the first page come first, in the order asked; then the
    longer ones, each paged to its end by requests of its own. So a stop or
    an error on a long PR never loses the others of its batch. The outcome is
    read from the attributes **after** iteration ends, normally or by a raised
    :class:`GitHubError`.

    Parameters
    ----------
    prs : PullRequests
        The repository's collection (its shell, owner and name).
    numbers : Sequence[int]
        PR numbers to fetch.
    point_floor : int
        Rate-limit points to leave unspent (see Notes).

    Attributes
    ----------
    stopped : bool
        ``True`` when the pass stopped at the rate-limit floor; no error
        is raised for it.
    pending : tuple[int, ...]
        PRs not yielded because of that stop (empty otherwise): a PR it cut
        in the middle of its pages, the longer ones after it in the batch,
        then the rest in the order asked.
    skipped : tuple[int, ...]
        PRs that still failed with a 502 / 504 alone, or whose next page
        did at :data:`MIN_THREAD_PAGE` threads; skipped for this run (each logged), to be retried by the next one.
    remaining : int or None
        ``rateLimit.remaining`` of the last response that carried it.
    reset_at : str or None
        ``rateLimit.resetAt`` of that response.

    Notes
    -----
    Before each request after the first, the pass stops when the last
    response's ``remaining`` is below ``point_floor`` (no extra request:
    every request also asks ``rateLimit { cost remaining resetAt }``).
    A ``NOT_FOUND`` alias (a deleted PR) yields ``None`` for that PR; a
    502 / 504 halves the batch down to 1 (a follow-up page: its size, down
    to :data:`MIN_THREAD_PAGE`) and then skips that PR; any
    other failure raises :class:`GitHubError` after the PRs already
    yielded.
    """

    def __init__(
        self, prs: PullRequests, numbers: Sequence[int], point_floor: int
    ) -> None:
        self.stopped = False
        self.pending: tuple[int, ...] = ()
        self.skipped: tuple[int, ...] = ()
        self.remaining: int | None = None
        self.reset_at: str | None = None
        self._items = self._run(prs, [int(n) for n in numbers], point_floor)

    def __next__(self) -> ThreadResult:
        return next(self._items)

    def _run(
        self, prs: PullRequests, pending: list[int], point_floor: int
    ) -> Iterator[ThreadResult]:
        """Drive the batches; see the class docstring for the rules."""
        size = THREAD_BATCH
        skipped: list[int] = []
        while pending:
            if self._below(point_floor):
                self._stop(pending, point_floor)
                return
            batch, rest = pending[:size], pending[size:]
            try:
                data = prs._threads(batch)
            except ShellError as exc:
                data = tolerated_data(exc, _not_found)
                if data is not None:
                    pass
                elif is_gateway_timeout(exc) and size > 1:
                    size = max(size // 2, 1)
                    continue
                elif is_gateway_timeout(exc):
                    _log.warning(
                        "Review threads of PR #%d timed out alone; skipped for "
                        "this run",
                        batch[0],
                    )
                    skipped.append(batch[0])
                    self.skipped = tuple(skipped)
                    pending = rest
                    continue
                else:
                    detail = exc.stderr.strip() or exc.stdout.strip()
                    raise GitHubError(f"gh api graphql failed: {detail}") from exc
            self._note_rate_limit(data)
            results, cursors = _parse_thread_batch(data, batch)
            pending = rest
            yield from (r for r in results if r[0] not in cursors)
            long = [(n, threads or ()) for n, threads in results if n in cursors]
            for i, (n, threads) in enumerate(long):
                whole = self._read_rest(prs, n, threads, cursors[n], point_floor)
                if whole is _Outcome.STOPPED:
                    self._stop([m for m, _ in long[i:]] + pending, point_floor)
                    return
                if whole is _Outcome.SKIPPED:
                    skipped.append(n)
                    self.skipped = tuple(skipped)
                    continue
                yield n, whole

    def _read_rest(
        self,
        prs: PullRequests,
        number: int,
        first: tuple[ReviewThread, ...],
        cursor: str | None,
        point_floor: int,
    ) -> tuple[ReviewThread, ...] | None | _Outcome:
        """Read the pages after ``first`` of one PR; ``None`` = it is gone now.

        GitHub does not document the order of threads as stable, so a thread
        that shows up on two pages is kept once, by its id.
        """
        threads = list(first)
        seen = {t.id for t in first}
        size = THREAD_PAGE
        while cursor is not None and len(threads) < THREAD_MAX_PER_PR:
            if self._below(point_floor):
                return _Outcome.STOPPED
            try:
                data = prs._more_threads(number, size, cursor)
            except ShellError as exc:
                data = tolerated_data(exc, _not_found)
                if data is not None:
                    pass
                elif is_gateway_timeout(exc) and size > MIN_THREAD_PAGE:
                    size = max(size // 2, MIN_THREAD_PAGE)
                    continue
                elif is_gateway_timeout(exc):
                    _log.warning(
                        "A page of PR #%d's review threads timed out; skipped "
                        "for this run",
                        number,
                    )
                    return _Outcome.SKIPPED
                else:
                    detail = exc.stderr.strip() or exc.stdout.strip()
                    raise GitHubError(f"gh api graphql failed: {detail}") from exc
            self._note_rate_limit(data)
            [(_, page)], cursors = _parse_thread_batch(data, [number])
            if page is None:
                return None
            threads += [t for t in page if t.id is None or t.id not in seen]
            seen.update(t.id for t in page)
            cursor = cursors.get(number)
        return tuple(threads[:THREAD_MAX_PER_PR])

    def _below(self, point_floor: int) -> bool:
        """Whether the last answer left fewer points than ``point_floor``."""
        return self.remaining is not None and self.remaining < point_floor

    def _stop(self, pending: list[int], point_floor: int) -> None:
        """Record a stop at the rate-limit floor."""
        self.stopped = True
        self.pending = tuple(pending)
        _log.info(
            "Thread pass stopped at the rate-limit floor "
            "(%s < %d points left, reset %s); %d PR(s) pending",
            self.remaining,
            point_floor,
            self.reset_at,
            len(pending),
        )

    def _note_rate_limit(self, data: dict) -> None:
        """Record ``rateLimit`` from a response, when it carries one."""
        limit = data.get("rateLimit")
        if not isinstance(limit, dict):
            return
        try:
            self.remaining = int(limit["remaining"])
        except (KeyError, TypeError, ValueError):
            return
        self.reset_at = limit.get("resetAt")


def _parse_thread_batch(
    data: dict, batch: Sequence[int]
) -> tuple[list[ThreadResult], dict[int, str]]:
    """Parse one thread-pass response for ``batch``, all or nothing.

    Returns the results, and the cursor of the next page for each PR that has
    one.

    Raises
    ------
    GitHubError
        If ``repository``, an alias or a found PR's ``reviewThreads`` is
        missing or malformed; nothing of the batch is yielded then.
    """
    repo = data.get("repository")
    if not isinstance(repo, dict):
        raise GitHubError("GraphQL response missing repository")
    results: list[ThreadResult] = []
    cursors: dict[int, str] = {}
    for n in batch:
        alias = f"pr{n}"
        if alias not in repo:
            raise GitHubError(f"GraphQL response missing repository.{alias}")
        node = repo[alias]
        if node is None:
            results.append((n, None))
            continue
        conn = node.get("reviewThreads") if isinstance(node, dict) else None
        if not isinstance(conn, dict):
            raise GitHubError(f"GraphQL response missing {alias}.reviewThreads")
        threads = tuple(
            ReviewThread.from_graphql_node(t) for t in conn.get("nodes") or [] if t
        )
        results.append((n, threads))
        page_info = conn.get("pageInfo") or {}
        if page_info.get("hasNextPage") and page_info.get("endCursor"):
            cursors[n] = page_info["endCursor"]
    return results, cursors


class PullRequests(Collection[PullRequest]):
    """All pull requests in a repository, as a reusable :class:`Collection`.

    The collection is bound to one ``owner/name`` pair. Each ``__len__``
    and ``__iter__`` call re-issues a fresh ``gh api graphql`` request;
    repositories are assumed static for the duration of a scan, so the
    count is cached on the instance after the first call.

    No filters (state, label, author, date range) are exposed yet — add
    them when a second caller actually needs one.

    The canonical entry point is
    :attr:`whygraph.services.github.GitHubClient.pull_requests`. Direct
    construction is supported for callers that already hold an
    ``owner/name`` pair.

    Parameters
    ----------
    owner : str
        Repository owner (user or organization).
    name : str
        Repository name (without the ``.git`` suffix).
    shell : Shell, optional
        Override the subprocess wrapper used to run ``gh``. Defaults to
        a fresh :class:`Shell` per instance.

    Attributes
    ----------
    owner : str
        Repository owner.
    name : str
        Repository name.
    refused : set[str]
        The optional fields GitHub refused to this token so far
        (``"reviewRequests"``, :data:`CI_STATE_REFUSAL`). After the first
        refusal of the CI state no further request asks for it.

    Raises
    ------
    GitHubError
        From :meth:`__len__` or :meth:`__iter__` if ``gh`` fails, the
        response is malformed, or GitHub reports GraphQL errors.
    """

    def __init__(
        self,
        owner: str,
        name: str,
        *,
        shell: Shell | None = None,
    ) -> None:
        self.owner = owner
        self.name = name
        self._shell = shell or Shell()
        self._len_cache: int | None = None
        self.refused: set[str] = set()

    def _fields(self) -> str:
        """The PR fields to ask for: without the CI state once it was refused."""
        if CI_STATE_REFUSAL in self.refused:
            return _PR_FIELDS.replace(_CI_FIELD, "")
        return _PR_FIELDS

    def _tolerate(self, payload: dict) -> bool:
        """:data:`_TOLERATE`, and remember which fields were refused."""
        if not _TOLERATE(payload):
            return False
        for error in payload["errors"]:
            self.refused.update(f for f in _OPTIONAL_FIELDS if f in error["path"])
        return True

    def _tolerate_missing(self, payload: dict) -> bool:
        """:meth:`_tolerate`, with unresolvable ``prN`` aliases allowed beside it."""
        errors = payload.get("errors")
        if not isinstance(errors, list) or not isinstance(payload.get("data"), dict):
            return False
        others = [e for e in errors if not _is_missing_alias(e)]
        if not others:
            return bool(errors)
        return self._tolerate({**payload, "errors": others})

    def _drop_ci_state(self, exc: ShellError) -> bool:
        """Whether to send a failed request again without the CI state.

        The safety net for a refusal of another shape than the one
        :data:`_TOLERATE` knows: an optional field never fails a crawl.
        ``True`` at most once.
        """
        if CI_STATE_REFUSAL in self.refused:
            return False
        try:
            errors = json.dumps(json.loads(exc.stdout).get("errors"))
        except (AttributeError, TypeError, ValueError):
            errors = ""
        # Only the errors: the answer's data names the field in every node.
        if CI_STATE_REFUSAL not in errors and CI_STATE_REFUSAL not in exc.stderr:
            return False
        _log.warning("GitHub did not answer with the CI state; asking without it")
        self.refused.add(CI_STATE_REFUSAL)
        return True

    def __repr__(self) -> str:
        return f"PullRequests(owner={self.owner!r}, name={self.name!r})"

    def __len__(self) -> int:
        if self._len_cache is None:
            data = self._shell.run(
                GhApiGraphqlCmd(
                    _COUNT_QUERY,
                    {"owner": self.owner, "name": self.name},
                ),
                env=token_env(GH_TOKEN_ENV),
            )
            try:
                self._len_cache = int(data["repository"]["pullRequests"]["totalCount"])
            except (KeyError, TypeError, ValueError) as exc:
                raise GitHubError(
                    "GraphQL response missing repository.pullRequests.totalCount"
                ) from exc
        return self._len_cache

    def __iter__(self) -> Iterator[PullRequest]:
        for node in paginate_graphql(
            self._shell,
            query="",
            path=("repository", "pullRequests"),
            variables={"owner": self.owner, "name": self.name},
            query_for_size=lambda size: _list_query(size, self._fields()),
            tolerate=self._tolerate,
            page_sizes=PR_PAGE_SIZES,
            retry=self._drop_ci_state,
        ):
            yield PullRequest.from_graphql_node(node)

    def updates_since(self, watermark: str) -> Iterator[tuple[int, str]]:
        """Yield ``(number, updatedAt)`` of PRs updated since ``watermark``.

        Lists PRs newest-update first, light (``number updatedAt`` only),
        and stops paginating at the first node older than ``watermark``
        minus the lookback.

        Parameters
        ----------
        watermark : str
            A stored GitHub timestamp (``2026-10-26T12:00:00Z``).

        Yields
        ------
        tuple[int, str]
            The PR number and its ``updatedAt`` as GitHub sent it.

        Raises
        ------
        GitHubError
            If ``gh`` fails or the response is malformed.
        """
        floor = floor_for(watermark)
        for node in paginate_graphql(
            self._shell,
            query=_UPDATES_QUERY,
            path=("repository", "pullRequests"),
            variables={"owner": self.owner, "name": self.name},
        ):
            if parse_github_ts(node["updatedAt"]) < floor:
                return
            yield int(node["number"]), node["updatedAt"]

    def by_numbers(
        self, numbers: Sequence[int], *, skip_missing: bool = False
    ) -> Iterator[PullRequest]:
        """Yield the full details of the given PRs, in the order asked.

        Sends :data:`DETAILS_BATCH` PRs per request as aliased
        ``pullRequest(number:)`` fields. An empty sequence sends nothing.

        Parameters
        ----------
        numbers : Sequence[int]
            PR numbers to fetch.
        skip_missing : bool
            Skip a number GitHub cannot resolve (a deleted PR) instead of
            failing. Default ``False``.

        Yields
        ------
        PullRequest
            One per number; a null alias is skipped.

        Raises
        ------
        GitHubError
            If ``gh`` fails (including a number GitHub cannot resolve,
            which makes ``gh`` exit non-zero, unless ``skip_missing``) or
            the response is malformed.
        """
        tolerate = self._tolerate_missing if skip_missing else self._tolerate
        pending = [int(n) for n in numbers]
        size = DETAILS_BATCH
        while pending:
            batch, rest = pending[:size], pending[size:]
            try:
                data = self._details(batch)
            except ShellError as exc:
                data = tolerated_data(exc, tolerate)
                if data is not None:
                    pass
                elif is_gateway_timeout(exc) and size > MIN_DETAILS_BATCH:
                    size = max(size // 2, MIN_DETAILS_BATCH)
                    continue
                elif self._drop_ci_state(exc):
                    continue
                else:
                    detail = exc.stderr.strip() or exc.stdout.strip()
                    raise GitHubError(f"gh api graphql failed: {detail}") from exc
            pending = rest
            repo = (data or {}).get("repository") or {}
            for n in batch:
                node = repo.get(f"pr{n}")
                if node is not None:
                    yield PullRequest.from_graphql_node(node)

    def _details(self, batch: Sequence[int]) -> dict:
        """Run one aliased details request for ``batch``."""
        fields = self._fields()
        aliases = "".join(
            f"    pr{n}: pullRequest(number: {n}) {{\n{fields}    }}\n" for n in batch
        )
        query = (
            "query($owner: String!, $name: String!) {\n"
            "  repository(owner: $owner, name: $name) {\n"
            f"{aliases}  }}\n}}\n"
        )
        return self._shell.run(
            GhApiGraphqlCmd(query, {"owner": self.owner, "name": self.name}),
            env=token_env(GH_TOKEN_ENV),
        )

    def merge_states(self, numbers: Sequence[int]) -> Iterator[MergeState]:
        """Yield only the merge state of the given PRs, in the order asked.

        GitHub works out ``mergeable`` after somebody asks for it, so a PR
        that answered ``UNKNOWN`` is asked again through this light query,
        :data:`MERGE_STATE_BATCH` PRs per request. An empty sequence sends
        nothing.

        Parameters
        ----------
        numbers : Sequence[int]
            PR numbers to ask for.

        Yields
        ------
        MergeState
            One per number; a PR GitHub cannot resolve (deleted) is skipped.

        Raises
        ------
        GitHubError
            If ``gh`` fails for another reason than a deleted PR.
        """
        for start in range(0, len(numbers), MERGE_STATE_BATCH):
            batch = numbers[start : start + MERGE_STATE_BATCH]
            aliases = "".join(
                f"    pr{n}: pullRequest(number: {n}) "
                "{ state mergeable headRefOid }\n"
                for n in batch
            )
            query = (
                "query($owner: String!, $name: String!) {\n"
                "  repository(owner: $owner, name: $name) {\n"
                f"{aliases}  }}\n}}\n"
            )
            try:
                data = self._shell.run(
                    GhApiGraphqlCmd(query, {"owner": self.owner, "name": self.name}),
                    env=token_env(GH_TOKEN_ENV),
                )
            except ShellError as exc:
                data = tolerated_data(exc, _not_found)
                if data is None:
                    detail = exc.stderr.strip() or exc.stdout.strip()
                    raise GitHubError(f"gh api graphql failed: {detail}") from exc
            repo = (data or {}).get("repository") or {}
            for n in batch:
                node = repo.get(f"pr{n}")
                if node is not None:
                    yield MergeState(
                        number=n,
                        state=str(node.get("state") or "").lower(),
                        mergeable=node.get("mergeable"),
                        head_sha=node.get("headRefOid"),
                    )

    def review_threads(self, numbers: Sequence[int], *, point_floor: int) -> ThreadPass:
        """Fetch the review threads of each given PR (the thread pass).

        Sends :data:`THREAD_BATCH` PRs per request as aliased
        ``pullRequest(number:)`` fields, each request also asking
        ``rateLimit``. An empty sequence sends nothing. Nothing is sent
        until the result is iterated.

        Parameters
        ----------
        numbers : Sequence[int]
            PR numbers to fetch, in the order wanted (see
            :class:`ThreadPass` for where a long PR departs from it).
        point_floor : int
            Stop, without error, before a request when the previous
            response left fewer rate-limit points than this.

        Returns
        -------
        ThreadPass
            An iterator of ``(number, threads)`` per PR, ``threads`` being
            ``None`` for a PR GitHub cannot resolve (deleted). After
            iteration, :attr:`ThreadPass.stopped` / ``pending`` report a
            floor stop and :attr:`ThreadPass.skipped` the PRs that timed
            out alone.

        Raises
        ------
        GitHubError
            While iterating, on any failure other than a tolerated
            ``NOT_FOUND`` alias or a 502 / 504, after the PRs already
            yielded.
        """
        return ThreadPass(self, numbers, point_floor)

    def _threads(self, batch: Sequence[int]) -> dict:
        """Run one aliased thread-pass request for ``batch``."""
        aliases = "".join(
            f"    pr{n}: pullRequest(number: {n}) {{\n{_THREAD_FIELDS}    }}\n"
            for n in batch
        )
        query = (
            "query($owner: String!, $name: String!) {\n"
            "  rateLimit { cost remaining resetAt }\n"
            "  repository(owner: $owner, name: $name) {\n"
            f"{aliases}  }}\n}}\n"
        )
        return self._shell.run(
            GhApiGraphqlCmd(query, {"owner": self.owner, "name": self.name}),
            env=token_env(GH_TOKEN_ENV),
        )

    def _more_threads(self, number: int, size: int, cursor: str) -> dict:
        """Ask for one more page of a PR's threads, in the shape of a batch of one."""
        fields = _THREAD_FIELDS.replace(
            f"reviewThreads(first: {THREAD_PAGE})",
            f"reviewThreads(first: {size}, after: $cursor)",
        )
        query = (
            "query($owner: String!, $name: String!, $cursor: String!) {\n"
            "  rateLimit { cost remaining resetAt }\n"
            "  repository(owner: $owner, name: $name) {\n"
            f"    pr{number}: pullRequest(number: {number}) {{\n{fields}    }}\n"
            "  }\n}\n"
        )
        return self._shell.run(
            GhApiGraphqlCmd(
                query, {"owner": self.owner, "name": self.name, "cursor": cursor}
            ),
            env=token_env(GH_TOKEN_ENV),
        )

    def __contains__(self, item: object) -> bool:
        if not isinstance(item, PullRequest):
            return False
        return any(pr.number == item.number for pr in self)
