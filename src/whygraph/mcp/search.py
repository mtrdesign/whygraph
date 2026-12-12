"""Ranked keyword search over the commit history (the Chat ``find_changes`` read).

The search runs in three tiers, each **inside** the caller's filter set (the
default branch, a path with its rename aliases, an area, a date cutoff), so a
commit that the filters exclude can never fill the list or push a visible row
out of it:

1. the full-text index, every term (``AND``), ordered by BM25;
2. the substring search this module replaced (one ``LIKE`` for each raw term,
   ``AND``-ed, plus the commits of pull requests whose title holds every term),
   newest first, so a word inside ``sessionStore`` is still found;
3. the full-text index, any term (``OR``), ordered by BM25, only while the list
   is shorter than the caller asked for.

Rows of tiers 1 and 2 hold every word (``match: "all"``); rows of tier 3 hold
some (``match: "some"``).

Notes
-----
The index is ``commit_fts`` (:mod:`whygraph.db.search_index`), an FTS5
external-content table that triggers keep in step with ``commit``. Query text
reaches SQL only as a bound parameter, and every term is quoted, so no FTS5
query syntax passes through from a caller.

A damaged or missing index never fails a search: the full-text tiers are
skipped, tier 2 answers alone, and the result says ``fallback: "index_error"``.
The read path never rebuilds the index; the scan child does.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Sequence

from sqlalchemy import func, literal_column, or_, table, text
from sqlalchemy.exc import DatabaseError
from sqlmodel import Session, col, select

from whygraph.core.utils import LIKE_ESCAPE_CHAR, like_escape
from whygraph.db.models import Commit

_log = logging.getLogger(__name__)

MAX_FTS_TERMS = 12
"""The most terms a full-text expression takes; the rest are reported as dropped."""

MIN_PREFIX_CHARS = 3
"""A term gets a prefix ``*`` only from this length, so ``id`` does not match ``idle``."""

BM25_WEIGHTS = (3.0, 1.0, 2.0)
"""BM25 column weights for ``subject``, ``body`` and ``llm_description``."""

MATCH_ALL = "all"
MATCH_SOME = "some"

FALLBACK_INDEX_ERROR = "index_error"

_FTS = table("commit_fts")
_TOKEN = re.compile(r'"([^"]*)"|(\S+)')

STOPWORDS = frozenset(
    """
    a about after all also am an and any are as at be because been before being
    but by can could did do does doing for from had has have having how i if in
    into is it its just me more most my no nor not of on once only or other our
    out over own same she he should so some such than that the their them then
    there these they this those through to too under until up very was we were
    what when where which while who whom why will with would you your
    """.split()
)
"""English function words left out of the full-text terms (never out of tier 2)."""


@dataclass(frozen=True)
class ParsedQuery:
    """A search query split for the two kinds of matching.

    Attributes
    ----------
    like_terms : tuple of str
        The raw terms for the substring tier: whitespace-separated words as
        typed, and each ``"quoted span"`` as one term.
    fts_terms : tuple of str
        The terms for the full-text tiers: ``like_terms`` without stopwords and
        without terms that hold no letter or digit, cut at
        :data:`MAX_FTS_TERMS`. A term with whitespace is a phrase.
    words_dropped : int
        How many full-text terms the cut removed.
    """

    like_terms: tuple[str, ...] = ()
    fts_terms: tuple[str, ...] = ()
    words_dropped: int = 0


@dataclass
class KeywordResult:
    """The ordered result of :func:`keyword_ranked`.

    Attributes
    ----------
    rows : list of tuple
        ``(sha, match)`` pairs, best first, without duplicates.
    fallback : str or None
        :data:`FALLBACK_INDEX_ERROR` when the index could not be read and the
        substring tier answered alone, newest first.
    """

    rows: list[tuple[str, str]] = field(default_factory=list)
    fallback: str | None = None


def parse_query(query: str | None) -> ParsedQuery:
    """Split a query into substring terms and full-text terms.

    Parameters
    ----------
    query : str or None
        The caller's text. A ``"quoted span"`` stays one phrase.

    Returns
    -------
    ParsedQuery
        Empty when ``query`` holds no term.
    """
    like_terms: list[str] = []
    for phrase, word in _TOKEN.findall(query or ""):
        term = " ".join(phrase.split()) if phrase else word
        if term:
            like_terms.append(term)
    searchable = [t for t in like_terms if any(ch.isalnum() for ch in t)]
    kept = [t for t in searchable if t.lower() not in STOPWORDS]
    if not kept:
        # A query of stopwords only still searches by its own words.
        kept = searchable
    return ParsedQuery(
        like_terms=tuple(like_terms),
        fts_terms=tuple(kept[:MAX_FTS_TERMS]),
        words_dropped=max(0, len(kept) - MAX_FTS_TERMS),
    )


def fts_query(
    terms: Sequence[str], *, operator: str = "AND", prefix: bool = True
) -> str | None:
    """Build a safe FTS5 ``MATCH`` expression from terms.

    Every term is quoted and its ``"`` doubled, so the result holds no FTS5
    syntax that a caller wrote: ``it's``, ``-x``, ``col:x`` and ``a AND`` are
    plain words. Pass the result as a bound parameter.

    Parameters
    ----------
    terms : sequence of str
        Words and phrases (a term with whitespace is a phrase).
    operator : {"AND", "OR"}
        How the terms are joined.
    prefix : bool, optional
        Add a prefix ``*`` to single words of :data:`MIN_PREFIX_CHARS` or more
        characters. A phrase never gets one.

    Returns
    -------
    str or None
        The expression, or ``None`` when no term is left.
    """
    parts: list[str] = []
    for term in terms:
        if not any(ch.isalnum() for ch in term):
            continue
        quoted = '"' + term.replace('"', '""') + '"'
        is_phrase = any(ch.isspace() for ch in term)
        if prefix and not is_phrase and len(term) >= MIN_PREFIX_CHARS:
            quoted += "*"
        parts.append(quoted)
    if not parts:
        return None
    return f" {operator} ".join(parts)


def like_all_terms(terms: Sequence[str]):
    """The substring clause: every term in the description, subject or body."""
    clauses = []
    for term in terms:
        pattern = f"%{like_escape(term)}%"
        clauses.append(
            func.coalesce(col(Commit.llm_description), "").like(
                pattern, escape=LIKE_ESCAPE_CHAR
            )
            | func.coalesce(col(Commit.subject), "").like(
                pattern, escape=LIKE_ESCAPE_CHAR
            )
            | func.coalesce(col(Commit.body), "").like(pattern, escape=LIKE_ESCAPE_CHAR)
        )
    return clauses


def _fts_tier(
    session: Session,
    expression: str,
    conditions: Sequence,
    count: int,
    weights: Sequence[float],
) -> list[str]:
    """SHAs that match ``expression`` inside the filters, by BM25 then newest."""
    rank = "bm25(commit_fts, {})".format(", ".join(f"{float(w)!r}" for w in weights))
    stmt = (
        select(Commit.sha)
        .select_from(Commit)
        .join(
            _FTS,
            literal_column("commit_fts.rowid") == literal_column('"commit".rowid'),
        )
        .where(text("commit_fts MATCH :fts_expression"))
        .where(*conditions)
        # bm25() is smaller for a better match.
        .order_by(text(rank), col(Commit.authored_at).desc())
        .limit(count)
    )
    return list(session.exec(stmt, params={"fts_expression": expression}).all())


def _like_tier(
    session: Session,
    terms: Sequence[str],
    conditions: Sequence,
    pr_title_shas: frozenset[str] | set[str],
) -> list[str]:
    """SHAs of the substring search inside the filters, newest first."""
    own_text = like_all_terms(terms)
    if not own_text:
        return []
    matches = [*own_text]
    clause = matches[0]
    for extra in matches[1:]:
        clause = clause & extra
    if pr_title_shas:
        clause = or_(clause, col(Commit.sha).in_(sorted(pr_title_shas)))
    stmt = (
        select(Commit.sha)
        .where(clause)
        .where(*conditions)
        .order_by(col(Commit.authored_at).desc(), col(Commit.sha))
    )
    return list(session.exec(stmt).all())


def keyword_ranked(
    session: Session,
    parsed: ParsedQuery,
    conditions: Sequence,
    *,
    want: int,
    pr_title_shas: frozenset[str] | set[str] = frozenset(),
    weights: Sequence[float] = BM25_WEIGHTS,
    prefix: bool = True,
) -> KeywordResult:
    """Rank the commits that match a query, inside the caller's filters.

    Parameters
    ----------
    session : Session
        An open session on the project database.
    parsed : ParsedQuery
        The query, from :func:`parse_query`; it must hold a term.
    conditions : sequence
        The filter set as SQLAlchemy clauses on ``commit`` (the default branch,
        the path, the area, the cutoff). Every tier applies all of them before
        it ranks or counts.
    want : int
        How many rows the caller can use. Tier 3 runs only while the list is
        shorter than this.
    pr_title_shas : set of str, optional
        Commits of the pull requests whose title holds every raw term; they
        join tier 2. Passed in because the commit-to-PR link is not this
        module's.
    weights : sequence of float, optional
        BM25 column weights (subject, body, description).
    prefix : bool, optional
        Whether single words match by prefix in the full-text tiers.

    Returns
    -------
    KeywordResult
        The ordered ``(sha, match)`` pairs. With a damaged or missing index,
        tier 2 alone and ``fallback`` set.
    """
    rows: list[tuple[str, str]] = []
    seen: set[str] = set()

    def take(shas: Sequence[str], match: str) -> None:
        for sha in shas:
            if sha not in seen:
                seen.add(sha)
                rows.append((sha, match))

    every = fts_query(parsed.fts_terms, operator="AND", prefix=prefix)
    fallback: str | None = None
    if every is not None:
        try:
            take(_fts_tier(session, every, conditions, want, weights), MATCH_ALL)
        except DatabaseError as exc:
            if _commit_table_missing(exc):
                raise
            _log.warning("find changes: the full-text index is unreadable: %s", exc)
            fallback = FALLBACK_INDEX_ERROR
            rows.clear()
            seen.clear()

    take(
        _like_tier(session, parsed.like_terms, conditions, pr_title_shas),
        MATCH_ALL,
    )

    if fallback is None and every is not None and len(rows) < want:
        some = fts_query(parsed.fts_terms, operator="OR", prefix=prefix)
        try:
            take(
                _fts_tier(session, some, conditions, want + len(seen), weights),
                MATCH_SOME,
            )
        except DatabaseError as exc:
            _log.warning("find changes: the full-text index is unreadable: %s", exc)
            fallback = FALLBACK_INDEX_ERROR
            rows = [row for row in rows if row[1] == MATCH_ALL]
    return KeywordResult(rows=rows, fallback=fallback)


def _commit_table_missing(exc: DatabaseError) -> bool:
    """Whether the error is an unscanned database, not a damaged index."""
    message = str(getattr(exc, "orig", exc)).lower()
    return "no such table" in message and "commit_fts" not in message
