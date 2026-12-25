"""The search over what was said in pull requests and issues (plan 84).

Behind Chat's ``find_discussions``. It reads ``discussion_doc`` and its
``discussion_fts`` index (:mod:`whygraph.db.discussion_index`): one row for
each title, description, conversation comment, review summary and
review-thread comment the GitHub crawl stored. Comments by bots are not
stored as docs, so they are not searched.

One statement ranks every row that matches **any** word by BM25, keeps each
item's best row as its ``hit``, and marks an item ``all`` when every word is
somewhere in it, in any of its parts. The filters and the limit apply to
items: a pull request with 60 matching comments takes one place.

A search never fails on a damaged index: a plain substring search answers
then, with ``search.fallback = "index_error"``. The query is never logged,
and a database error is logged by its class name only, because its text
holds the statement and its parameters.

The module is portal-free, as :mod:`whygraph.mcp.search` is.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DatabaseError

from whygraph.core.utils import LIKE_ESCAPE_CHAR, like_escape
from whygraph.db import get_session

from .errors import WhyGraphError
from .resources import (
    _DB_UNSCANNED_MESSAGE,
    _clamp_since_days,
    _forge_data_as_of,
    _freshness_warning,
)
from .search import (
    FALLBACK_INDEX_ERROR,
    MATCH_ALL,
    MODE_KEYWORD,
    fts_query,
    parse_query,
)

_log = logging.getLogger(__name__)

KINDS: tuple[str, ...] = ("pr", "issue")
"""The values of the ``kind`` filter."""

STATES: tuple[str, ...] = ("open", "closed", "merged")
"""The values of the ``state`` filter. ``closed`` means closed and not merged."""

DEFAULT_LIMIT = 8
MAX_LIMIT = 25

ROW_BUDGET_CHARS = 10_000
"""The most characters the compact JSON of ``results`` has."""

SNIPPET_CHARS = 300
"""A snippet's length. FTS5 bounds a snippet in tokens, not in characters."""

_SNIPPET_TOKENS = 24
_TITLE_WEIGHT = 4.0
_TEXT_WEIGHT = 1.0

_ITEMS = """items AS (
  SELECT 'pr' AS kind, number, title, author, updated_at, labels,
         CASE WHEN merged_at IS NOT NULL THEN 'merged' ELSE lower(state) END AS state
  FROM pull_request
  UNION ALL
  SELECT 'issue', number, title, author, updated_at, labels, lower(state) FROM issue)"""

_FILTERS = """  AND (:kind  IS NULL OR k.kind = :kind)
  AND (:state IS NULL OR i.state = :state)
  AND (:since IS NULL OR i.updated_at >= :since)"""

_COLUMNS = """k.kind, k.number, i.title, i.state, i.author, i.updated_at, i.labels,
       k.part, k.author AS hit_author, k.created_at, k.path, k.parts, k.s"""

_TERM_SET = """t{n} AS (SELECT DISTINCT d.kind, d.number
  FROM discussion_fts JOIN discussion_doc d ON d.id = discussion_fts.rowid
  WHERE discussion_fts MATCH :t{n})"""

# bm25() cannot be used with GROUP BY, so the hits are materialized first.
_FTS_STATEMENT = """WITH hits AS MATERIALIZED (
  SELECT d.id, d.kind, d.number, d.part, d.author, d.created_at, d.path,
         bm25(discussion_fts, {title_weight}, {text_weight}) AS r,
         snippet(discussion_fts, -1, '', '', ' ... ', {tokens}) AS s
  FROM discussion_fts JOIN discussion_doc d ON d.id = discussion_fts.rowid
  WHERE discussion_fts MATCH :any),
{term_sets},
allset AS ({intersect}),
ranked AS (
  SELECT h.*,
         row_number() OVER (PARTITION BY h.kind, h.number ORDER BY h.r, h.id) AS rn,
         count(*)     OVER (PARTITION BY h.kind, h.number) AS parts
  FROM hits h),
{items}
SELECT {columns},
       CASE WHEN a.number IS NULL THEN 'some' ELSE 'all' END AS match
FROM ranked k
JOIN items i ON i.kind = k.kind AND i.number = k.number
LEFT JOIN allset a ON a.kind = k.kind AND a.number = k.number
WHERE k.rn = 1
{filters}
ORDER BY (a.number IS NULL), k.r, i.updated_at DESC, k.kind, k.number
LIMIT :limit"""

# The fallback: every word in one text part, newest item first.
_LIKE_STATEMENT = """WITH hits AS (
  SELECT d.id, d.kind, d.number, d.part, d.author, d.created_at, d.path,
         CASE WHEN d.part = 'title' THEN d.title ELSE d.text END AS s
  FROM discussion_doc d
  WHERE {like}),
ranked AS (
  SELECT h.*,
         row_number() OVER (PARTITION BY h.kind, h.number ORDER BY h.id) AS rn,
         count(*)     OVER (PARTITION BY h.kind, h.number) AS parts
  FROM hits h),
{items}
SELECT {columns}, 'all' AS match
FROM ranked k
JOIN items i ON i.kind = k.kind AND i.number = k.number
WHERE k.rn = 1
{filters}
ORDER BY i.updated_at DESC, k.kind, k.number
LIMIT :limit"""

_MISSING_TABLE = re.compile(
    r"no such table: (?:main\.)?(?:discussion_doc|pull_request|issue)\b"
)


def find_discussions_resource(
    query: str | None,
    *,
    kind: str | None = None,
    state: str | None = None,
    since_days: int | None = None,
    limit: int | None = None,
) -> dict:
    """Search pull requests and issues by what was said in them.

    Parameters
    ----------
    query : str
        The words to search for. A ``"quoted span"`` is one phrase. It is
        never logged.
    kind : {"pr", "issue"}, optional
        Only pull requests, or only issues.
    state : {"open", "closed", "merged"}, optional
        Only items in that state. A merged pull request is ``merged``, so
        ``closed`` means closed and not merged. ``merged`` with
        ``kind="issue"`` is an error result.
    since_days : int, optional
        Only items updated in the last that many days (1 to 3650).
    limit : int, optional
        The most items to return: 8 by default, at most 25.

    Returns
    -------
    dict
        ``{"query", "results", "search", "forge_data_as_of", "omitted"}``,
        plus ``"words_dropped"`` when the query held more words than the
        search uses, and ``"freshness_warning"`` when the GitHub data is
        old or missing. Each result is one item: ``kind``, ``number``,
        ``title``, ``state``, ``author``, ``updated_at``, ``labels``,
        ``match`` (``"all"`` when every word is somewhere in the item,
        else ``"some"``), ``parts_matched`` (how many of its text parts
        match a word) and ``hit``, its best part: ``part`` (``title``,
        ``body``, ``comment``, ``review`` or ``thread``), ``author``,
        ``created_at``, ``snippet`` (plain text, at most
        :data:`SNIPPET_CHARS`), and ``path`` for a thread hit.
        ``search`` is ``{"mode": "keyword"}``, with ``"fallback":
        "index_error"`` when the index could not be read and a substring
        search answered. ``omitted`` counts the items that matched within
        the limit but did not fit :data:`ROW_BUDGET_CHARS`. A bad argument
        or a query without a search word gives ``{"error": ...}``.

    Raises
    ------
    WhyGraphError
        The project database is missing or was never scanned.
    """
    _log.debug(
        "find discussions: has_query=%s kind=%r state=%r limit=%r",
        bool(query),
        kind,
        state,
        limit,
    )
    kind = (kind or "").strip().lower() or None
    state = (state or "").strip().lower() or None
    if kind is not None and kind not in KINDS:
        return {"error": "`kind` is `pr` or `issue`."}
    if state is not None and state not in STATES:
        return {"error": "`state` is `open`, `closed` or `merged`."}
    if state == "merged" and kind == "issue":
        return {"error": "an issue is never `merged`: use `open` or `closed`."}
    parsed = parse_query(query)
    if not parsed.fts_terms:
        return {
            "error": (
                "pass `query`: the words to look for in pull request and "
                "issue titles, descriptions, comments and reviews."
            )
        }
    limit = max(1, min(DEFAULT_LIMIT if limit is None else int(limit), MAX_LIMIT))
    since_days = _clamp_since_days(since_days)
    params: dict[str, Any] = {
        "kind": kind,
        "state": state,
        "since": _cutoff(since_days),
        "limit": limit,
    }
    terms = parsed.fts_terms
    fallback: str | None = None
    try:
        try:
            with get_session() as session:
                rows = _fts_rows(session, terms, params)
        except DatabaseError as exc:
            if _table_missing(exc):
                raise
            fallback = FALLBACK_INDEX_ERROR
            with get_session() as session:
                rows = _like_rows(session, terms, params)
            # After the fallback answered: on a database that was never
            # scanned it fails too, and that is not a damaged index.
            _log_index_error(exc)
        with get_session() as session:
            forge_as_of = _forge_data_as_of(session)
    except DatabaseError as exc:
        if _table_missing(exc):
            raise WhyGraphError(_DB_UNSCANNED_MESSAGE) from None
        _log_index_error(exc)
        return {"error": "the discussion search could not read the project database."}

    results: list[dict] = []
    spent = 0
    for row in rows:
        result = _result(row, terms, plain=fallback is not None)
        cost = len(json.dumps(result, default=str))
        if results and spent + cost > ROW_BUDGET_CHARS:
            break
        results.append(result)
        spent += cost

    out: dict[str, Any] = {
        "query": query,
        "results": results,
        "search": {
            "mode": MODE_KEYWORD,
            **({"fallback": fallback} if fallback else {}),
        },
    }
    if parsed.words_dropped:
        out["words_dropped"] = parsed.words_dropped
    out["forge_data_as_of"] = forge_as_of
    warning = _freshness_warning(forge_as_of, datetime.now(timezone.utc))
    if warning:
        out["freshness_warning"] = warning
    out["omitted"] = len(rows) - len(results)
    return out


def _cutoff(since_days: int | None) -> str | None:
    """The oldest ``updated_at`` of the window, in GitHub's own text form."""
    if since_days is None:
        return None
    moment = datetime.now(timezone.utc) - timedelta(days=since_days)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _fts_rows(session: Any, terms: tuple[str, ...], params: dict) -> list:
    """The ranked items, one row each, from the index."""
    binds = dict(params)
    binds["any"] = fts_query(terms, operator="OR")
    names = []
    for n, term in enumerate(terms):
        binds[f"t{n}"] = fts_query((term,))
        names.append(f"t{n}")
    statement = _FTS_STATEMENT.format(
        title_weight=_TITLE_WEIGHT,
        text_weight=_TEXT_WEIGHT,
        tokens=_SNIPPET_TOKENS,
        term_sets=",\n".join(_TERM_SET.format(n=n) for n in range(len(terms))),
        intersect=" INTERSECT ".join(
            f"SELECT kind, number FROM {name}" for name in names
        ),
        items=_ITEMS,
        columns=_COLUMNS,
        filters=_FILTERS,
    )
    return list(session.execute(text(statement), binds).all())


def _like_rows(session: Any, terms: tuple[str, ...], params: dict) -> list:
    """The fallback's items: every term in one text part, newest first."""
    binds = dict(params)
    clauses = []
    for n, term in enumerate(terms):
        binds[f"p{n}"] = f"%{like_escape(term)}%"
        clauses.append(
            f"(d.title LIKE :p{n} ESCAPE '{LIKE_ESCAPE_CHAR}' "
            f"OR d.text LIKE :p{n} ESCAPE '{LIKE_ESCAPE_CHAR}')"
        )
    statement = _LIKE_STATEMENT.format(
        like=" AND ".join(clauses), items=_ITEMS, columns=_COLUMNS, filters=_FILTERS
    )
    return list(session.execute(text(statement), binds).all())


def _result(row: Any, terms: tuple[str, ...], *, plain: bool) -> dict:
    """One result row. ``plain`` cuts the snippet here, around the first term."""
    hit: dict[str, Any] = {
        "part": row.part,
        "author": row.hit_author,
        "created_at": row.created_at,
    }
    if row.part == "thread" and row.path:
        hit["path"] = row.path
    hit["snippet"] = _around(row.s, terms) if plain else _one_line(row.s)
    return {
        "kind": row.kind,
        "number": row.number,
        "title": row.title,
        "state": row.state,
        "author": row.author,
        "updated_at": row.updated_at,
        "labels": _labels(row.labels),
        "match": row.match if not plain else MATCH_ALL,
        "parts_matched": int(row.parts),
        "hit": hit,
    }


def _labels(stored: Any) -> list[str]:
    try:
        value = json.loads(stored) if isinstance(stored, str) else stored
    except ValueError:
        return []
    return (
        [label for label in value if isinstance(label, str)]
        if isinstance(value, list)
        else []
    )


def _one_line(value: Any) -> str:
    """Whitespace collapsed, clipped to :data:`SNIPPET_CHARS`."""
    flat = " ".join(str(value or "").split())
    if len(flat) <= SNIPPET_CHARS:
        return flat
    return flat[: SNIPPET_CHARS - 4].rstrip() + " ..."


def _around(value: Any, terms: tuple[str, ...]) -> str:
    """A window of the text around the first term, for the fallback."""
    flat = " ".join(str(value or "").split())
    lowered = flat.lower()
    at = min(
        (found for term in terms if (found := lowered.find(term.lower())) >= 0),
        default=0,
    )
    start = max(0, at - SNIPPET_CHARS // 3)
    return ("... " if start else "") + _one_line(flat[start:])[: SNIPPET_CHARS - 4]


def _table_missing(exc: DatabaseError) -> bool:
    """Whether the error is an unscanned database, not a damaged index.

    An own check: the one of the commit search treats every missing table
    but ``commit_fts`` as unscanned, which would hide a dropped
    ``discussion_fts``.
    """
    message = str(getattr(exc, "orig", exc)).lower()
    return bool(_MISSING_TABLE.search(message)) or "unable to open" in message


def _log_index_error(exc: DatabaseError) -> None:
    """Warn that the discussion index could not be read.

    Only the two class names: the text of a SQLAlchemy error holds the
    statement and its parameters, and so the caller's query.
    """
    _log.warning(
        "find discussions: the full-text index is unreadable (%s: %s)",
        type(exc).__name__,
        type(getattr(exc, "orig", None)).__name__,
    )


__all__ = [
    "DEFAULT_LIMIT",
    "KINDS",
    "MAX_LIMIT",
    "ROW_BUDGET_CHARS",
    "SNIPPET_CHARS",
    "STATES",
    "find_discussions_resource",
]
