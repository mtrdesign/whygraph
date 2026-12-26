"""In-memory value object for a parsed GitHub issue.

Exposes :class:`Issue` plus the per-node parser that produces it from
a GitHub GraphQL response. GitHub's GraphQL schema separates issues
from pull requests (unlike the REST ``/issues`` endpoint, which mixes
them), so this module deals only with true issues.
"""

from __future__ import annotations

from dataclasses import dataclass

from .pull_request import Comment, _is_bot, _nodes


@dataclass(frozen=True, slots=True)
class Issue:
    """A GitHub issue (excludes pull requests — those have their own type).

    Attributes
    ----------
    number : int
        Issue number within the repository.
    title : str
        Issue title.
    body : str or None
        Markdown body; ``None`` if empty.
    state : str
        Lowercased state: ``"open"`` or ``"closed"``.
    created_at, updated_at : str
        ISO 8601 timestamps.
    closed_at : str or None
        ISO 8601 timestamp; ``None`` while open.
    author : str or None
        Login of the issue author; ``None`` for deleted users.
    html_url : str
        Browser URL.
    labels : tuple[str, ...]
        Label names applied to the issue.
    milestone : int or None
        Milestone number, ``None`` when the issue has none.
    assignees : tuple[str, ...]
        Logins of the assignees (first 10).
    state_reason : str or None
        ``COMPLETED``, ``NOT_PLANNED``, ``REOPENED`` or ``None``.
    comments : tuple[Comment, ...]
        The first 100 comments, oldest first.
    comments_total : int
        GitHub's comment count.
    newest_comments : tuple[Comment, ...]
        The newest 80 comments, oldest first; for an issue with fewer
        comments they overlap with ``comments``.
    association : str or None
        GitHub's ``authorAssociation`` of the issue author.
    author_bot : bool
        Whether the issue author is a bot (see :attr:`Comment.bot`).
    """

    number: int
    title: str
    body: str | None
    state: str
    created_at: str
    updated_at: str
    closed_at: str | None
    author: str | None
    html_url: str
    labels: tuple[str, ...]
    milestone: int | None = None
    assignees: tuple[str, ...] = ()
    state_reason: str | None = None
    comments: tuple[Comment, ...] = ()
    comments_total: int = 0
    newest_comments: tuple[Comment, ...] = ()
    association: str | None = None
    author_bot: bool = False

    @classmethod
    def from_graphql_node(cls, node: dict) -> "Issue":
        """Parse one GraphQL issue node into an :class:`Issue`.

        Expects the shape produced by the query in
        :mod:`whygraph.services.github.issues`: ``number``, ``title``,
        ``body``, ``state``, ``createdAt``, ``updatedAt``, ``closedAt``,
        ``author { __typename login }``, ``url``, and ``labels.nodes`` each
        carrying ``name``.

        Parameters
        ----------
        node : dict
            One issue node from the ``repository.issues`` connection.

        Returns
        -------
        Issue
            The parsed issue.
        """
        author = node.get("author") or {}
        label_nodes = ((node.get("labels") or {}).get("nodes")) or []
        assignee_nodes = ((node.get("assignees") or {}).get("nodes")) or []
        comment_conn = node.get("comments") or {}
        comment_nodes = [c for c in comment_conn.get("nodes") or [] if c]
        return cls(
            number=int(node["number"]),
            title=node.get("title", ""),
            body=node.get("body"),
            state=str(node.get("state", "")).lower(),
            created_at=node["createdAt"],
            updated_at=node["updatedAt"],
            closed_at=node.get("closedAt"),
            author=author.get("login") if author else None,
            html_url=node["url"],
            labels=tuple(lbl["name"] for lbl in label_nodes if lbl.get("name")),
            milestone=(node.get("milestone") or {}).get("number"),
            assignees=tuple(a["login"] for a in assignee_nodes if a and a.get("login")),
            state_reason=node.get("stateReason"),
            comments=tuple(Comment.from_graphql_node(c) for c in comment_nodes),
            comments_total=int(comment_conn.get("totalCount") or 0),
            newest_comments=tuple(
                Comment.from_graphql_node(c) for c in _nodes(node, "newestComments")
            ),
            association=node.get("authorAssociation"),
            author_bot=_is_bot(author),
        )
