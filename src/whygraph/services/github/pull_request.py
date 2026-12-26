"""In-memory value objects for a parsed GitHub pull request.

Exposes :class:`PullRequest` and its embedded :class:`Comment`, plus
the per-node parser that produces them from a GitHub GraphQL response.
The parser lives here (not in the :mod:`PullRequests` collection) so
that "what one pull-request node looks like" is owned by the class
that represents it — same pattern :class:`Commit.from_git_log` follows
on the git side.
"""

from __future__ import annotations

from dataclasses import dataclass

from whygraph.core.code_anchor import Anchor, anchor_from_diff_hunk
from whygraph.services.git import CommitSummary


def _nodes(node: dict, key: str) -> list[dict]:
    """Return ``node[key].nodes`` without the null entries."""
    return [n for n in ((node.get(key) or {}).get("nodes")) or [] if n]


def _is_bot(author: dict) -> bool:
    """Return whether a GraphQL ``author`` node is a bot (exact, never a heuristic)."""
    login = author.get("login") or ""
    return author.get("__typename") == "Bot" or "[bot]" in login.lower()


@dataclass(frozen=True, slots=True)
class Comment:
    """A comment on a pull request or issue.

    Attributes
    ----------
    author : str or None
        GitHub login of the commenter; ``None`` for deleted users.
    body : str
        Markdown body of the comment.
    created_at : str
        ISO 8601 timestamp of comment creation.
    bot : bool
        Whether the author is a bot (``__typename == "Bot"`` or a
        ``[bot]`` login). A parse-time flag the crawler uses to decide
        what to store.
    minimized : bool
        Whether GitHub hides the comment (``isMinimized``).
    association : str or None
        GitHub's ``authorAssociation`` (``OWNER``, ``NONE``, ...); ``None``
        when the query did not ask for it.
    id : str or None
        GitHub's node id. Tells the comments of two overlapping pages
        apart; never stored.
    """

    author: str | None
    body: str
    created_at: str
    bot: bool = False
    minimized: bool = False
    association: str | None = None
    id: str | None = None

    @classmethod
    def from_graphql_node(cls, node: dict) -> "Comment":
        """Build a :class:`Comment` from a GitHub GraphQL ``comment`` node.

        Expects ``author { __typename login }``, ``body``, ``createdAt``
        and ``isMinimized``.
        Missing fields degrade to ``None`` (author) or ``""`` (body,
        timestamp) to match the underlying GraphQL nullability.
        """
        author = node.get("author") or {}
        return cls(
            author=author.get("login"),
            body=node.get("body") or "",
            created_at=node.get("createdAt") or "",
            bot=_is_bot(author),
            minimized=bool(node.get("isMinimized")),
            association=node.get("authorAssociation"),
            id=node.get("id"),
        )


@dataclass(frozen=True, slots=True)
class Review:
    """One reviewer's latest opinionated review of a pull request.

    Attributes
    ----------
    author : str or None
        GitHub login of the reviewer; ``None`` for deleted users.
    state : str
        ``APPROVED``, ``CHANGES_REQUESTED``, ``DISMISSED`` or ``COMMENTED``.
    submitted_at : str
        ISO 8601 timestamp of the review.
    body : str
        Markdown body of the review summary; ``""`` when empty.
    bot : bool
        Whether the reviewer is a bot (see :attr:`Comment.bot`).
    minimized : bool
        Whether GitHub hides the review (``isMinimized``).
    association : str or None
        GitHub's ``authorAssociation`` of the reviewer.
    """

    author: str | None
    state: str
    submitted_at: str
    body: str = ""
    bot: bool = False
    minimized: bool = False
    association: str | None = None


@dataclass(frozen=True, slots=True)
class ReviewThread:
    """One inline review thread on a pull request.

    Attributes
    ----------
    path : str
        File the thread is attached to.
    original_line : int or None
        Line the first comment was made on; ``None`` for file-level threads.
    resolved, outdated : bool
        GitHub's ``isResolved`` / ``isOutdated``.
    anchor : Anchor or None
        Content anchor derived from the first comment's ``diffHunk``
        (``core.code_anchor``); ``None`` for file-level and deleted-line
        threads. The raw hunk is never stored.
    comments : tuple[Comment, ...]
        The thread's comments (first 10), oldest first.
    comments_total : int
        GitHub's comment count for the thread.
    id : str or None
        GitHub's node id. Tells the threads of two pages apart; never stored.
    """

    path: str
    original_line: int | None
    resolved: bool
    outdated: bool
    anchor: Anchor | None
    comments: tuple[Comment, ...]
    comments_total: int
    id: str | None = None

    @classmethod
    def from_graphql_node(cls, node: dict) -> "ReviewThread":
        """Build a :class:`ReviewThread` from a ``reviewThreads`` node.

        Expects ``path``, ``originalLine``, ``isResolved``, ``isOutdated``,
        ``subjectType``, ``diffSide`` and ``comments { totalCount nodes }``
        where the first comment also carries ``diffHunk``.

        Parameters
        ----------
        node : dict
            One node of ``pullRequest.reviewThreads``.

        Returns
        -------
        ReviewThread
            The parsed thread.
        """
        conn = node.get("comments") or {}
        nodes = [c for c in conn.get("nodes") or [] if c]
        anchor = None
        if (
            nodes
            and node.get("subjectType") == "LINE"
            and node.get("diffSide") == "RIGHT"
        ):
            anchor = anchor_from_diff_hunk(nodes[0].get("diffHunk") or "")
        return cls(
            id=node.get("id"),
            path=node.get("path") or "",
            original_line=node.get("originalLine"),
            resolved=bool(node.get("isResolved")),
            outdated=bool(node.get("isOutdated")),
            anchor=anchor,
            comments=tuple(Comment.from_graphql_node(c) for c in nodes),
            comments_total=int(conn.get("totalCount") or len(nodes)),
        )


@dataclass(frozen=True, slots=True)
class PullRequest:
    """A GitHub pull request with embedded commits, labels, and comments.

    The ``state`` field collapses GitHub's ``MERGED`` and ``CLOSED`` into
    ``"closed"`` — use :attr:`merged_at` to distinguish.

    Attributes
    ----------
    number : int
        PR number within the repository.
    title : str
        Title of the PR.
    body : str or None
        Markdown body; ``None`` if empty.
    state : str
        Lowercased state: ``"open"`` or ``"closed"``.
    draft : bool
        Whether the PR is in draft mode.
    created_at, updated_at : str
        ISO 8601 timestamps.
    closed_at, merged_at : str or None
        ISO 8601 timestamps, ``None`` until the event occurs.
    merge_commit_sha : str or None
        SHA of the merge commit, set only after merge.
    head_sha : str
        SHA of the PR's HEAD commit.
    head_ref : str or None
        Name of the head branch (``None`` if the branch was deleted).
    base_ref : str
        Name of the base branch.
    author : str or None
        Login of the PR author; ``None`` for deleted users.
    association : str or None
        GitHub's ``authorAssociation`` of the PR author.
    author_bot : bool
        Whether the PR author is a bot (see :attr:`Comment.bot`).
    html_url : str
        Browser URL.
    labels : tuple[str, ...]
        Label names applied to the PR.
    commits : tuple[CommitSummary, ...]
        Commits in the PR (capped server-side at 250).
    closing_issue_numbers : tuple[int, ...]
        Issue numbers this PR claims to close.
    comments : tuple[Comment, ...]
        The first 100 issue-style comments on the PR, oldest first.
    newest_comments : tuple[Comment, ...]
        The newest 80 of them, oldest first; for a PR with fewer comments
        the two overlap.
    milestone : int or None
        Milestone number, ``None`` when the PR has none.
    assignees : tuple[str, ...]
        Logins of the assignees (first 10).
    review_decision : str or None
        GitHub's ``reviewDecision`` (``APPROVED``, ``CHANGES_REQUESTED``,
        ``REVIEW_REQUIRED``); ``None`` when no review is required.
    latest_reviews : tuple[Review, ...]
        The latest opinionated review per reviewer (first 10).
    review_requests : tuple[str, ...]
        Logins of requested reviewers that are users or bots. Team
        requests are not queried, so they never appear.
    first_review_at : str or None
        Earliest submitted review by someone other than the author
        (pending reviews excluded), among the first 5 reviews.
    files : tuple[str, ...]
        Paths of the changed files (first 100).
    additions, deletions, changed_files : int or None
        GitHub's size counters.
    mergeable : str or None
        GitHub's ``mergeable``: ``MERGEABLE``, ``CONFLICTING`` or
        ``UNKNOWN`` (GitHub has not computed it yet).
    ci_state : str or None
        The combined state of the head commit's checks and statuses
        (``SUCCESS``, ``FAILURE``, ``PENDING``, ``ERROR``, ``EXPECTED``);
        ``None`` when it has none, or when the token may not read them.
    """

    number: int
    title: str
    body: str | None
    state: str
    draft: bool
    created_at: str
    updated_at: str
    closed_at: str | None
    merged_at: str | None
    merge_commit_sha: str | None
    head_sha: str
    head_ref: str | None
    base_ref: str
    author: str | None
    html_url: str
    labels: tuple[str, ...]
    commits: tuple[CommitSummary, ...]
    closing_issue_numbers: tuple[int, ...]
    comments: tuple[Comment, ...]
    milestone: int | None = None
    assignees: tuple[str, ...] = ()
    review_decision: str | None = None
    latest_reviews: tuple[Review, ...] = ()
    review_requests: tuple[str, ...] = ()
    first_review_at: str | None = None
    files: tuple[str, ...] = ()
    additions: int | None = None
    deletions: int | None = None
    changed_files: int | None = None
    review_summaries: tuple[Review, ...] = ()
    review_threads_total: int = 0
    comments_total: int = 0
    association: str | None = None
    author_bot: bool = False
    newest_comments: tuple[Comment, ...] = ()
    mergeable: str | None = None
    ci_state: str | None = None

    @classmethod
    def from_graphql_node(cls, node: dict) -> "PullRequest":
        """Parse one GraphQL pull-request node into a :class:`PullRequest`.

        Expects the shape produced by the query in
        :mod:`whygraph.services.github.pull_requests`: ``commits.nodes``
        entries each wrap a ``commit`` block (parsed by
        :meth:`CommitSummary.from_graphql_node`), ``labels.nodes`` carry
        ``name``, ``closingIssuesReferences.nodes`` carry ``number``,
        and ``comments.nodes`` follow :meth:`Comment.from_graphql_node`.
        The review, assignee, milestone and file fields degrade to their
        defaults when absent; a null ``reviewRequests`` node (one
        GitHub refused to show) is dropped.

        Parameters
        ----------
        node : dict
            One pull-request node from the ``repository.pullRequests``
            connection.

        Returns
        -------
        PullRequest
            The parsed pull request.
        """
        merge_commit = node.get("mergeCommit") or {}
        author = node.get("author") or {}
        label_nodes = ((node.get("labels") or {}).get("nodes")) or []
        commit_nodes = ((node.get("commits") or {}).get("nodes")) or []
        closing_nodes = ((node.get("closingIssuesReferences") or {}).get("nodes")) or []
        comment_nodes = ((node.get("comments") or {}).get("nodes")) or []

        assignee_nodes = _nodes(node, "assignees")
        review_nodes = _nodes(node, "latestOpinionatedReviews")
        request_nodes = _nodes(node, "reviewRequests")
        first_nodes = _nodes(node, "reviews")
        file_nodes = _nodes(node, "files")
        summary_nodes = _nodes(node, "reviewSummaries")
        milestone = node.get("milestone") or {}
        pr_author = author.get("login") if author else None
        submitted = [
            r["submittedAt"]
            for r in first_nodes
            if r.get("submittedAt")
            and ((r.get("author") or {}).get("login")) != pr_author
        ]

        state_raw = str(node.get("state", "")).lower()
        # GraphQL distinguishes MERGED; collapse to CLOSED — merged-ness is
        # preserved via merged_at.
        state = "closed" if state_raw == "merged" else state_raw

        return cls(
            number=int(node["number"]),
            title=node.get("title", ""),
            body=node.get("body"),
            state=state,
            draft=bool(node.get("isDraft", False)),
            created_at=node["createdAt"],
            updated_at=node["updatedAt"],
            closed_at=node.get("closedAt"),
            merged_at=node.get("mergedAt"),
            merge_commit_sha=merge_commit.get("oid"),
            head_sha=node.get("headRefOid") or "",
            head_ref=node.get("headRefName"),
            base_ref=node.get("baseRefName") or "main",
            author=author.get("login") if author else None,
            html_url=node["url"],
            labels=tuple(lbl["name"] for lbl in label_nodes if lbl.get("name")),
            commits=tuple(
                CommitSummary.from_graphql_node(c["commit"])
                for c in commit_nodes
                if c.get("commit")
            ),
            closing_issue_numbers=tuple(int(n["number"]) for n in closing_nodes),
            comments=tuple(Comment.from_graphql_node(c) for c in comment_nodes),
            milestone=milestone.get("number"),
            assignees=tuple(a["login"] for a in assignee_nodes if a.get("login")),
            review_decision=node.get("reviewDecision"),
            latest_reviews=tuple(
                Review(
                    author=(r.get("author") or {}).get("login"),
                    state=r.get("state") or "",
                    submitted_at=r.get("submittedAt") or "",
                )
                for r in review_nodes
            ),
            review_requests=tuple(
                login
                for r in request_nodes
                if (login := (r.get("requestedReviewer") or {}).get("login"))
            ),
            first_review_at=min(submitted) if submitted else None,
            files=tuple(f["path"] for f in file_nodes if f.get("path")),
            additions=node.get("additions"),
            deletions=node.get("deletions"),
            changed_files=node.get("changedFiles"),
            review_summaries=tuple(
                Review(
                    author=(r.get("author") or {}).get("login"),
                    state=r.get("state") or "",
                    submitted_at=r.get("submittedAt") or "",
                    body=r["body"],
                    bot=_is_bot(r.get("author") or {}),
                    minimized=bool(r.get("isMinimized")),
                    association=r.get("authorAssociation"),
                )
                for r in summary_nodes
                if (r.get("body") or "").strip()
            ),
            review_threads_total=int(
                (node.get("reviewThreads") or {}).get("totalCount") or 0
            ),
            comments_total=int((node.get("comments") or {}).get("totalCount") or 0),
            association=node.get("authorAssociation"),
            author_bot=_is_bot(author),
            newest_comments=tuple(
                Comment.from_graphql_node(c) for c in _nodes(node, "newestComments")
            ),
            mergeable=node.get("mergeable"),
            ci_state=(node.get("statusCheckRollup") or {}).get("state"),
        )
