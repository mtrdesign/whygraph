"""The ``whygraph_search_history`` MCP tool (plan 76).

Every other WhyGraph tool needs an identifier the agent already knows: a
symbol, a line range or a path. This one takes a topic in behaviour words,
"was a response cache tried before", and answers with the ranked commits of
the default branch, through the same search as Chat's ``find_changes``
(:func:`whygraph.mcp.resources._find_changes_resource`): ranked keyword
search for every project, fused with the vectors where the project chose
semantic search. It also finds a commit that removed or reverted a
behaviour, which blame cannot see because no line of it is left.

The result is smaller than Chat's: fewer rows, cut descriptions, and the
start of each commit message, which holds the reason a description written
from the diff cannot give.
"""

from __future__ import annotations

import logging
from typing import Annotated, Any, TypedDict

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from whygraph.core.context import current_project
from whygraph.core.remote import RemoteError, RemoteProject, platform_block
from whygraph.services.git import GitError, Repository

from .descriptions import SEARCH_HISTORY_ANNOTATIONS, SEARCH_HISTORY_DESCRIPTION
from .errors import WhyGraphError, log_tool_errors
from .evidence import default_remote_refs, path_tracked_at
from .notes import refuse_secret_text
from .resources import _find_changes_resource
from .search import parse_query
from .structured import structured
from .targets import repo_root

_log = logging.getLogger(__name__)

SEARCH_LIMIT_DEFAULT = 8
"""Rows returned when the caller names no ``limit``."""

SEARCH_LIMIT_MAX = 20
"""The most rows a caller may ask for."""

SEARCH_PAYLOAD_BUDGET = 10_000
"""The character budget of the compact JSON of ``commits``."""

SEARCH_DESCRIPTION_CHARS = 600
"""Where a row's ``llm_description`` is cut."""

SEARCH_BODY_CHARS = 400
"""Where a row's ``body`` (the commit message after the subject) is cut."""

SEARCH_QUERY_MAX = 500
"""The longest query, in characters."""

SEARCH_FETCH_WITH = "`git show <sha>` or the resource `whygraph://commit/{sha}`"
"""How the result's note tells an agent to fetch one commit."""

_RESULT_KEYS = (
    "query",
    "path",
    "count",
    "commits",
    "ranking",
    "search",
    "omitted",
    "withheld",
    "note",
    "words_dropped",
    "platform",
)
_ROW_KEYS = (
    "sha",
    "match",
    "subject",
    "llm_description",
    "body",
    "authored_at",
    "linked_prs",
    "matched_paths",
)
_WITHHELD_KEYS = ("sha", "subject", "match")


class _SearchHistoryRequired(TypedDict):
    query: str
    count: int
    commits: list[dict[str, Any]]


class SearchHistoryResult(_SearchHistoryRequired, total=False):
    """The ``whygraph_search_history`` result, for FastMCP's output schema.

    ``ranking`` and ``search`` are there whenever a search ran; ``path``
    echoes the filter; ``omitted`` counts the rows the budget cut and
    ``withheld`` names the first of them; ``platform`` is set for a linked
    project.
    """

    path: str
    ranking: str
    search: dict[str, Any]
    omitted: int
    withheld: list[dict[str, Any]]
    note: str
    words_dropped: int
    platform: dict[str, Any]


def checked_query(query: str) -> str:
    """Return ``query`` stripped, or refuse it before anything is searched or sent.

    Parameters
    ----------
    query : str
        The caller's text.

    Returns
    -------
    str
        The stripped query.

    Raises
    ------
    WhyGraphError
        An empty query, a query without a search word (``""`` is two quote
        characters and no word), or one that holds a token or a key. The
        message never echoes the query.
    """
    query = (query or "").strip()
    if not query:
        raise WhyGraphError("query is required")
    if not parse_query(query).like_terms:
        raise WhyGraphError("query holds no search words")
    try:
        refuse_secret_text(query)
    except WhyGraphError:
        raise WhyGraphError(
            "a search query must not contain a token or credential; remove it and retry"
        ) from None
    return query


_RESULT_TYPES: dict[str, type | tuple[type, ...]] = {
    "path": str,
    "ranking": str,
    "search": dict,
    "omitted": int,
    "withheld": list,
    "note": str,
    "words_dropped": int,
}
"""The type of each optional result key; a value of another type is dropped."""


def _project(value: Any, keys: tuple[str, ...]) -> dict[str, Any]:
    """The listed keys of a dict whose values are not ``None``."""
    return {k: value[k] for k in keys if k in value and value[k] is not None}


def shape_result(raw: Any, limit: int) -> dict:
    """Keep the keys of the tool's result, for the local answer and the platform's.

    Parameters
    ----------
    raw : dict
        A search result: :func:`_find_changes_resource`'s, or the reply of
        the platform's ``/search`` route.
    limit : int
        The caller's row limit; a longer ``commits`` list is cut to it.

    Returns
    -------
    dict
        The known keys only, without ``None`` values or an optional value of
        another type; each row and each
        ``withheld`` entry with its known keys only; ``count`` the length
        of ``commits``.

    Raises
    ------
    WhyGraphError
        ``query``, ``count`` or ``commits`` is missing or of the wrong type.
    """
    if (
        not isinstance(raw, dict)
        or not isinstance(raw.get("query"), str)
        or not isinstance(raw.get("count"), int)
        or not isinstance(raw.get("commits"), list)
        or not all(isinstance(row, dict) for row in raw["commits"])
    ):
        raise WhyGraphError("the platform's reply is not the expected shape")
    result = {
        key: value
        for key, value in _project(raw, _RESULT_KEYS).items()
        if isinstance(value, _RESULT_TYPES.get(key, object))
    }
    result["commits"] = [_project(row, _ROW_KEYS) for row in raw["commits"][:limit]]
    result["count"] = len(result["commits"])
    if isinstance(result.get("withheld"), list):
        result["withheld"] = [
            _project(entry, _WITHHELD_KEYS)
            for entry in result["withheld"]
            if isinstance(entry, dict)
        ]
    return result


def search_history_payload(query: str, path: str | None, limit: int) -> dict:
    """The local answer: ranked commits of this project's own index.

    The platform's ``POST /api/v1/projects/{slug}/search`` route calls it
    too, so a linked project gets the same result shape.

    Parameters
    ----------
    query : str
        Behaviour words; checked by :func:`checked_query`.
    path : str or None
        A file or directory to search inside; renames are followed.
    limit : int
        The most rows, 1 to :data:`SEARCH_LIMIT_MAX`.

    Returns
    -------
    dict
        The result of :class:`SearchHistoryResult`, without ``platform``.

    Raises
    ------
    WhyGraphError
        A refused query, or an unscanned project.
    """
    query = checked_query(query)
    limit = max(1, min(int(limit), SEARCH_LIMIT_MAX))
    raw = _find_changes_resource(
        query=query,
        path=path,
        limit=limit,
        payload_budget=SEARCH_PAYLOAD_BUDGET,
        description_chars=SEARCH_DESCRIPTION_CHARS,
        body_chars=SEARCH_BODY_CHARS,
        fetch_with=SEARCH_FETCH_WITH,
    )
    if "error" in raw:
        raise WhyGraphError(str(raw["error"]))
    return shape_result(raw, limit)


def linked_search_history(
    remote: RemoteProject, query: str, path: str | None, limit: int
) -> dict:
    """``whygraph_search_history``'s answer for a project linked to a platform.

    A search is a database question, as area history: there is no local
    half, and offline the tool fails with the link error. ``path`` is sent
    only when it is **pushed** - tracked at a remote-tracking ref of the
    default branch, or named by a commit in its history - so a file that
    exists only in this checkout is never named to the platform.

    Parameters
    ----------
    remote : RemoteProject
        The project's platform.
    query, path, limit
        The tool's arguments.

    Returns
    -------
    dict
        The platform's result in the local shape (:func:`shape_result`)
        plus a ``platform`` block; for a path that is not pushed, an empty
        result with a ``note`` and nothing sent.

    Raises
    ------
    WhyGraphError
        A refused query (nothing sent), an unreachable or refusing
        platform, or a reply that is not the expected shape.
    """
    query = checked_query(query)
    path = (path or "").strip().removeprefix("./").rstrip("/") or None
    if path is not None and not _pushed(path):
        return {
            "query": query,
            "path": path,
            "count": 0,
            "commits": [],
            "note": NOT_PUSHED_NOTE,
            "platform": platform_block(remote),
        }
    try:
        reply = remote.search(query, path, limit)
    except RemoteError as exc:
        raise WhyGraphError(str(exc)) from exc
    result = shape_result(reply, limit)
    result["platform"] = platform_block(remote)
    return result


NOT_PUSHED_NOTE = (
    "the path is not in the pushed default branch or its history; nothing was "
    "sent. Search again without `path`."
)
"""The ``note`` of a linked search whose path the platform cannot know."""


def _pushed(path: str) -> bool:
    """Whether the default branch's remote-tracking refs track or once named ``path``."""
    repo = Repository(repo_root())
    refs = default_remote_refs(repo)
    if path_tracked_at(repo, path, refs):
        return True
    for ref in refs:
        try:
            if repo.touched(ref, path):
                return True
        except GitError:
            return False
    return False


def whygraph_search_history(
    query: Annotated[str, Field(max_length=SEARCH_QUERY_MAX)],
    path: str | None = None,
    limit: Annotated[int, Field(ge=1, le=SEARCH_LIMIT_MAX)] = SEARCH_LIMIT_DEFAULT,
) -> SearchHistoryResult:
    """MCP tool - commits of the default branch, ranked for a topic.

    See :data:`~whygraph.mcp.descriptions.SEARCH_HISTORY_DESCRIPTION` for
    the agent-facing summary. A linked project is answered by
    :func:`linked_search_history`, a local one by
    :func:`search_history_payload`.
    """
    _log.debug(
        "whygraph_search_history called: has_path=%s limit=%d", bool(path), limit
    )
    ctx = current_project()
    if ctx is not None and ctx.remote is not None:
        return linked_search_history(ctx.remote, query, path, limit)  # type: ignore[return-value]
    return search_history_payload(query, path, limit)  # type: ignore[return-value]


def register(mcp: FastMCP) -> None:
    """Attach the history search tool to an MCP server."""
    mcp.tool(
        name="whygraph_search_history",
        title=SEARCH_HISTORY_ANNOTATIONS.title,
        description=SEARCH_HISTORY_DESCRIPTION,
        annotations=SEARCH_HISTORY_ANNOTATIONS,
    )(log_tool_errors(structured(SearchHistoryResult)(whygraph_search_history)))
