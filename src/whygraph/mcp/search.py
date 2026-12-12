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

The semantic mode
-----------------
With ``[search].mode = "semantic"`` (:func:`semantic_ranked`) the query is
embedded once and compared with the stored vectors of the commits **inside the
same filter set**, so a commit that the filters exclude is never a candidate.
The :data:`VECTOR_CANDIDATES` nearest commits and the first
:data:`KEYWORD_CANDIDATES` rows of the keyword list are merged by reciprocal
rank fusion. A row that only the vectors found says ``match: "semantic"``.

The semantic mode never fails a search. With no usable provider or key, while
less than :data:`MIN_COVERAGE` of the default branch has a row in the current
space, over a hard-stopped budget, on a timeout and on any other provider
error, the keyword list answers and the result names the reason
(:data:`SEMANTIC_FALLBACKS`). The one provider call of a search is
:func:`_embed_query`, recorded with :func:`~whygraph.core.usage.record_usage`
(task ``embed``).
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Callable, Sequence

import numpy as np
from sqlalchemy import func, literal_column, or_, table, text
from sqlalchemy.exc import DatabaseError
from sqlmodel import Session, col, select

from whygraph.analyze.embeddings import coverage, load_vectors, space_key
from whygraph.core import get_config
from whygraph.core.context import current_project
from whygraph.core.usage import record_usage, usage_blocked
from whygraph.core.utils import LIKE_ESCAPE_CHAR, like_escape
from whygraph.db.models import Commit
from whygraph.services.llm import LlmAuthError, LlmError, LlmKeyMissing
from whygraph.services.llm.embedding import (
    EMBED_NOT_CONFIGURED,
    EMBED_UNREACHABLE,
    make_embedding_client,
)

_log = logging.getLogger(__name__)

MAX_FTS_TERMS = 12
"""The most terms a full-text expression takes; the rest are reported as dropped."""

MIN_PREFIX_CHARS = 3
"""A term gets a prefix ``*`` only from this length, so ``id`` does not match ``idle``."""

BM25_WEIGHTS = (3.0, 1.0, 2.0)
"""BM25 column weights for ``subject``, ``body`` and ``llm_description``."""

MATCH_ALL = "all"
MATCH_SOME = "some"
MATCH_SEMANTIC = "semantic"
"""``match`` of a row that only the vectors found."""

FALLBACK_INDEX_ERROR = "index_error"

MODE_KEYWORD = "keyword"
MODE_SEMANTIC = "semantic"

# Chosen by the gate B sweep of plan 75 (2026-12-12; k in {10, 60} x vector
# weight in {1, 2}, on the tune halves of the eval): k = 10 with weight 2 found
# 124 of 157 tune queries in the first five, against 118 for the textbook
# k = 60 with weight 1, and 127 against 120 of 161 on the held-out halves.
RRF_K = 10
"""The constant ``k`` of reciprocal rank fusion: a row scores ``1 / (k + rank)``."""

VECTOR_WEIGHT = 2.0
"""What a rank in the vector list counts, against 1.0 for the keyword list."""

VECTOR_CANDIDATES = 50
"""How many nearest commits, inside the filters, the vector list holds."""

KEYWORD_CANDIDATES = 50
"""How many rows of the keyword list the fusion reads."""

MIN_COVERAGE = 0.9
"""The share of the default branch that must have a row before the vectors rank.

Counted as ``(embedded + failed) / total``. Below it the nearest vectors are
only the nearest of the part that is embedded, and they would take the first
places of every result; the keyword list answers instead (``indexing``).
"""

VECTOR_CHUNK = 500
"""How many commits :func:`vector_ranked` reads and scores at a time."""

QUERY_TIMEOUT_SEC = 3.0
"""The timeout of the one provider call of a semantic search; no retries."""

QUERY_MAX_CHARS = 2_000
"""Where the query text is cut before it is embedded."""

QUERY_SUBJECT = "search-query"
"""The usage ledger's ``subject`` for a query embed (never the query text)."""

FALLBACK_NO_KEY = "no_key"
FALLBACK_INDEXING = "indexing"
FALLBACK_BUDGET = "budget"
FALLBACK_TIMEOUT = "timeout"
FALLBACK_PROVIDER_ERROR = "provider_error"
FALLBACK_NOT_PERMITTED = "not_permitted"

SEMANTIC_FALLBACKS: tuple[str, ...] = (
    FALLBACK_NO_KEY,
    FALLBACK_INDEXING,
    FALLBACK_BUDGET,
    FALLBACK_TIMEOUT,
    FALLBACK_PROVIDER_ERROR,
    FALLBACK_NOT_PERMITTED,
)
"""Why a search in semantic mode answered with the keyword list.

``no_key``: ``[search]`` names no usable provider or model, the key is missing
or the provider refused it. ``indexing``: no commit has a vector in the
current space yet, or less than :data:`MIN_COVERAGE` of the default branch has
a row in it. ``budget``: an exhausted hard-stopped budget. ``timeout``:
the provider did not answer in :data:`QUERY_TIMEOUT_SEC` or could not be
reached. ``provider_error``: any other failure of the query embed.
``not_permitted``: the caller may not spend (a viewer, a suspended org); a
caller whose hard-stopped budget is exhausted gets ``budget`` instead. Neither
embeds the query or starts a sync.
"""

_MISSING_VECTOR_SQL = text(
    'SELECT 1 FROM "commit" c LEFT JOIN commit_embedding e '
    "ON e.sha = c.sha AND e.model = :space_key "
    "WHERE c.on_default_branch = 1 AND e.sha IS NULL LIMIT 1"
)
"""Whether a default-branch commit has no row in the space (the sync trigger)."""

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


Keyword = Callable[..., KeywordResult]
"""The call shape of :func:`keyword_ranked`, as :func:`semantic_ranked` takes it."""


@dataclass
class SemanticResult:
    """The ordered result of :func:`semantic_ranked`.

    Attributes
    ----------
    rows : list of tuple
        ``(sha, match)`` pairs, best first, without duplicates. ``match`` is
        ``"all"``, ``"some"`` or ``"semantic"``.
    mode : str
        ``"semantic"`` when the vectors took part, ``"keyword"`` when the
        keyword list answered alone.
    fallback : str or None
        One of :data:`SEMANTIC_FALLBACKS` with ``mode`` ``"keyword"``, else
        ``None``.
    coverage : tuple of int or None
        ``(embedded, total)``: default-branch commits with a vector in the
        current space, and all of them. ``None`` when no space is known.
    keyword_fallback : str or None
        :data:`FALLBACK_INDEX_ERROR` when the full-text index could not be
        read and the substring tier stood in for the keyword list.
    """

    rows: list[tuple[str, str]] = field(default_factory=list)
    mode: str = MODE_SEMANTIC
    fallback: str | None = None
    coverage: tuple[int, int] | None = None
    keyword_fallback: str | None = None

    @property
    def by_recency(self) -> bool:
        """Whether the rows are the substring tier alone, newest first."""
        return self.mode == MODE_KEYWORD and self.keyword_fallback is not None

    def search_block(self) -> dict:
        """The ``search`` block of a result.

        Returns
        -------
        dict
            ``{"mode": "semantic", "coverage": {"embedded", "total"}}`` for a
            fused result; ``{"mode": "keyword", "fallback": <reason>}`` plus
            ``coverage`` when it is known for a fallback. Both carry
            ``"keyword_fallback": "index_error"`` when the full-text index
            could not be read.
        """
        block: dict = {"mode": self.mode}
        if self.fallback is not None:
            block["fallback"] = self.fallback
        if self.coverage is not None:
            embedded, total = self.coverage
            block["coverage"] = {"embedded": embedded, "total": total}
        if self.keyword_fallback is not None:
            block["keyword_fallback"] = self.keyword_fallback
        return block


def parse_query(query: str | None) -> ParsedQuery:
    """Split a query into substring terms and full-text terms.

    Parameters
    ----------
    query : str or None
        The caller's text. A ``"quoted span"`` stays one phrase. NUL
        characters are removed.

    Returns
    -------
    ParsedQuery
        Empty when ``query`` holds no term.
    """
    like_terms: list[str] = []
    # A NUL ends the text for SQLite: the full-text parser then sees an open
    # quote, and a LIKE pattern is cut short. It is never part of a word.
    for phrase, word in _TOKEN.findall((query or "").replace("\x00", "")):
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
            _log_index_error(exc)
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
            _log_index_error(exc)
            fallback = FALLBACK_INDEX_ERROR
            rows = [row for row in rows if row[1] == MATCH_ALL]
    return KeywordResult(rows=rows, fallback=fallback)


def _log_index_error(exc: DatabaseError) -> None:
    """Warn that the full-text index could not be read.

    Only the two class names: the text of a SQLAlchemy error holds the
    statement and its parameters, and so the caller's query.
    """
    _log.warning(
        "find changes: the full-text index is unreadable (%s: %s)",
        type(exc).__name__,
        type(getattr(exc, "orig", None)).__name__,
    )


def _commit_table_missing(exc: DatabaseError) -> bool:
    """Whether the error is an unscanned database, not a damaged index."""
    message = str(getattr(exc, "orig", exc)).lower()
    return "no such table" in message and "commit_fts" not in message


# ---- the semantic mode -------------------------------------------------


def _embed_query(query_text: str) -> np.ndarray:
    """Embed a search query with the bound project's embedding client.

    One provider call with a timeout of :data:`QUERY_TIMEOUT_SEC` and no
    retries, recorded right after it returns under the usage sink that the
    caller bound (in Chat, the turn's member sink). A call that the provider
    answered with a vector that cannot be used is recorded too, before its
    error is raised.

    Returns
    -------
    numpy.ndarray
        The L2-normalised ``float32`` query vector, one dimension.

    Raises
    ------
    whygraph.services.llm.LlmError
        On any provider failure, and when the answer is not one vector.
    """
    client = make_embedding_client(get_config())
    started = time.monotonic()
    try:
        response = client.embed(
            [query_text], purpose="query", timeout=QUERY_TIMEOUT_SEC, max_retries=0
        )
    except LlmError as exc:
        # The provider answered, but its vector cannot be used: the call is
        # metered all the same (`billed`, see the embedding port).
        response = getattr(exc, "billed", None)
        if response is None:
            raise
        record_usage(
            "embed",
            response,
            provider=client.provider,
            model_requested=client.model,
            subject=QUERY_SUBJECT,
            started=started,
        )
        raise
    record_usage(
        "embed",
        response,
        provider=client.provider,
        model_requested=client.model,
        subject=QUERY_SUBJECT,
        started=started,
    )
    vectors = np.asarray(response.vectors, dtype=np.float32)
    if vectors.ndim != 2 or vectors.shape[0] != 1 or not vectors.shape[1]:
        raise LlmError(f"{client.provider} embeddings error: malformed response")
    return vectors[0]


def query_text(query: str) -> str:
    """The text of a query as it is embedded: one line, cut at a fixed length.

    Parameters
    ----------
    query : str
        The caller's text.

    Returns
    -------
    str
        ``query`` with every run of whitespace as one space, cut at
        :data:`QUERY_MAX_CHARS` characters.
    """
    return " ".join(query.split())[:QUERY_MAX_CHARS]


def _embed_fallback(exc: BaseException) -> str:
    """The fallback reason of a failed query embed; never its text."""
    if isinstance(exc, (LlmKeyMissing, LlmAuthError)):
        return FALLBACK_NO_KEY
    code = getattr(exc, "code", None)
    if code == EMBED_NOT_CONFIGURED:
        return FALLBACK_NO_KEY
    if code == EMBED_UNREACHABLE:
        return FALLBACK_TIMEOUT
    return FALLBACK_PROVIDER_ERROR


def vector_ranked(
    session: Session,
    space: str,
    query_vector: np.ndarray,
    conditions: Sequence,
    *,
    count: int = VECTOR_CANDIDATES,
) -> tuple[list[str], dict[str, str]]:
    """The commits nearest to a query vector, inside the caller's filters.

    Only the commits that pass ``conditions`` are read and scored, so the
    ``count`` nearest are the nearest **inside** the filter set: a closer
    vector outside it cannot take a place. The vectors are read and scored
    :data:`VECTOR_CHUNK` commits at a time and only the best ``count`` are
    kept, so the memory in use does not grow with the history.

    Parameters
    ----------
    session : Session
        An open session on the project database.
    space : str
        The space key of the query vector
        (:func:`whygraph.analyze.embeddings.space_key`).
    query_vector : numpy.ndarray
        The L2-normalised query vector.
    conditions : sequence
        The filter set as SQLAlchemy clauses on ``commit``, as
        :func:`keyword_ranked` takes it.
    count : int, optional
        How many commits to return.

    Returns
    -------
    tuple
        ``(shas, authored_at)``: the SHAs, nearest first (ties to the newest,
        then by SHA), and the ``authored_at`` of every commit inside the
        filters, by SHA.
    """
    authored_at = dict(
        session.exec(select(Commit.sha, Commit.authored_at).where(*conditions)).all()
    )
    if not authored_at or count <= 0:
        return [], authored_at
    query = query_vector.astype(np.float32, copy=False)
    dims = int(query.shape[0])
    inside = sorted(authored_at)
    # The best `count` so far, as (sha, score). The full matrix is never
    # built: one chunk of vectors is in memory at a time.
    best: list[tuple[str, float]] = []
    for start in range(0, len(inside), VECTOR_CHUNK):
        shas, matrix = load_vectors(
            session, space, inside[start : start + VECTOR_CHUNK], dims=dims
        )
        if not shas:
            continue
        scores = matrix @ query
        best.extend(
            (sha, float(score))
            for sha, score in zip(shas, scores)
            if np.isfinite(score)  # a damaged row never ranks
        )
        # Stable sorts, the last key first: SHA, newest, score. A tie at the
        # cut is therefore decided by the newest rule, in every chunk.
        best.sort(key=lambda row: row[0])
        best.sort(key=lambda row: authored_at.get(row[0]) or "", reverse=True)
        best.sort(key=lambda row: row[1], reverse=True)
        del best[count:]
    return [sha for sha, _score in best], authored_at


def fuse(
    keyword_rows: Sequence[tuple[str, str]],
    vector_shas: Sequence[str],
    authored_at: dict[str, str] | None = None,
) -> list[tuple[str, str]]:
    """Merge the keyword list and the vector list by reciprocal rank fusion.

    A row scores ``1 / (RRF_K + rank)`` for its place in the keyword list plus
    ``VECTOR_WEIGHT / (RRF_K + rank)`` for its place in the vector list, with
    ranks from 1. A tie keeps the keyword order, then goes to the newest.

    Parameters
    ----------
    keyword_rows : sequence of tuple
        ``(sha, match)`` pairs of the keyword list, best first.
    vector_shas : sequence of str
        The SHAs of the vector list, nearest first.
    authored_at : dict, optional
        ``authored_at`` by SHA, for the tie between two rows that only the
        vectors found.

    Returns
    -------
    list of tuple
        ``(sha, match)`` pairs, best first. A row of the keyword list keeps
        its ``match``; a row that only the vectors found gets
        :data:`MATCH_SEMANTIC`.
    """
    when = authored_at or {}
    match_of: dict[str, str] = {}
    keyword_rank: dict[str, int] = {}
    score: dict[str, float] = {}
    for rank, (sha, match) in enumerate(keyword_rows, start=1):
        if sha in keyword_rank:
            continue
        keyword_rank[sha] = rank
        match_of[sha] = match
        score[sha] = 1.0 / (RRF_K + rank)
    seen: set[str] = set()
    for rank, sha in enumerate(vector_shas, start=1):
        if sha in seen:
            continue
        seen.add(sha)
        match_of.setdefault(sha, MATCH_SEMANTIC)
        score[sha] = score.get(sha, 0.0) + VECTOR_WEIGHT / (RRF_K + rank)
    # Stable sorts, the last key first: SHA, newest, keyword order, score.
    order = sorted(score)
    order.sort(key=lambda sha: when.get(sha) or "", reverse=True)
    last = len(keyword_rank) + 1
    order.sort(key=lambda sha: keyword_rank.get(sha, last))
    order.sort(key=lambda sha: score[sha], reverse=True)
    return [(sha, match_of[sha]) for sha in order]


def _request_sync_if_behind(session: Session, space: str) -> None:
    """Ask for an embedding sync when a default-branch commit has no vector.

    The check is one anti-join; only the sync compares text hashes. The
    request goes through the project context's ``request_embed_sync`` seam,
    is never awaited, and never fails the search.
    """
    project = current_project()
    request = getattr(project, "request_embed_sync", None)
    if request is None:
        return
    try:
        behind = session.exec(
            _MISSING_VECTOR_SQL,  # type: ignore[call-overload]
            params={"space_key": space},
        ).first()
        if behind is not None:
            request()
    except Exception as exc:  # noqa: BLE001 -- a trigger never fails a search
        _log.warning(
            "find changes: could not request an embedding sync (%s)",
            type(exc).__name__,
        )


def semantic_ranked(
    session: Session,
    query: str,
    parsed: ParsedQuery,
    conditions: Sequence,
    *,
    want: int,
    pr_title_shas: frozenset[str] | set[str] = frozenset(),
    keyword: Keyword | None = None,
) -> SemanticResult:
    """Rank the commits that answer a query, by its words and by its meaning.

    The semantic mode of the search: the keyword list of
    :func:`keyword_ranked` and the commits nearest to the query's vector,
    both inside the caller's filters, merged by :func:`fuse`. When the
    vectors cannot take part, the keyword list answers as in keyword mode
    and the result names the reason; this function never raises for a
    provider or an index-coverage reason.

    Parameters
    ----------
    session : Session
        An open session on the project database.
    query : str
        The caller's text; it is what the provider embeds.
    parsed : ParsedQuery
        The same query, from :func:`parse_query`; it must hold a term.
    conditions : sequence
        The filter set as SQLAlchemy clauses on ``commit``. The keyword
        tiers and the vector candidates all stay inside it.
    want : int
        How many rows the caller can use.
    pr_title_shas : set of str, optional
        Commits of the pull requests whose title holds every raw term, for
        the keyword list.
    keyword : callable, optional
        The keyword ranking, with the call shape of :func:`keyword_ranked`
        (default). A caller passes its own to rank the words another way.

    Returns
    -------
    SemanticResult
        At most ``want`` rows for a fused result. A fallback holds the rows
        that :func:`keyword_ranked` returns for ``want``.

    Notes
    -----
    In order: a bound project whose caller may not spend answers at once
    (``budget`` for an exhausted budget, otherwise ``not_permitted``),
    resolve the space (``no_key``), count the vectors
    (``indexing`` when there is none, or while ``(embedded + failed) /
    total`` is below :data:`MIN_COVERAGE`; no query embed then), ask the
    budget (``budget``), embed the query
    (``timeout``, ``no_key``, ``provider_error``), score the vectors of the
    commits inside the filters, build the keyword list for
    :data:`KEYWORD_CANDIDATES` rows, fuse. After a fused result and after
    ``indexing``, a commit without a vector starts a sync through the project
    context's ``request_embed_sync``, when the portal set one.
    """
    rank_words = keyword if keyword is not None else keyword_ranked

    def keyword_answer(reason: str, counts: tuple[int, int] | None) -> SemanticResult:
        found = rank_words(
            session, parsed, conditions, want=want, pr_title_shas=pr_title_shas
        )
        return SemanticResult(
            rows=list(found.rows),
            mode=MODE_KEYWORD,
            fallback=reason,
            coverage=counts,
            keyword_fallback=found.fallback,
        )

    ctx = current_project()
    if ctx is not None and ctx.llm_allowed is False:
        # A caller who may not spend starts no spend: no query embed and no
        # sync, which would be charged to System.
        reason = (
            FALLBACK_BUDGET
            if ctx.llm_block == "budget_exceeded"
            else FALLBACK_NOT_PERMITTED
        )
        return keyword_answer(reason, None)
    try:
        space = space_key(get_config())
    except LlmError:
        return keyword_answer(FALLBACK_NO_KEY, None)
    embedded, failed, total = coverage(session, space)
    counts = (embedded, total)
    if not embedded or (embedded + failed) / max(total, 1) < MIN_COVERAGE:
        # A small part of the history has vectors: its nearest rows would
        # take the first places of every result. The words answer alone.
        result = keyword_answer(FALLBACK_INDEXING, counts)
        _request_sync_if_behind(session, space)
        return result
    if usage_blocked() is not None:
        return keyword_answer(FALLBACK_BUDGET, counts)
    try:
        query_vector = _embed_query(query_text(query))
    except Exception as exc:  # noqa: BLE001 -- a fallback never fails the search
        reason = _embed_fallback(exc)
        _log.warning(
            "find changes: the query embed failed, keyword mode answers: "
            "reason=%s (%s)",
            reason,
            type(exc).__name__,
        )
        return keyword_answer(reason, counts)

    nearest, authored_at = vector_ranked(session, space, query_vector, conditions)
    found = rank_words(
        session,
        parsed,
        conditions,
        want=KEYWORD_CANDIDATES,
        pr_title_shas=pr_title_shas,
    )
    fused = fuse(found.rows[:KEYWORD_CANDIDATES], nearest, authored_at)
    _request_sync_if_behind(session, space)
    return SemanticResult(
        rows=fused[:want],
        mode=MODE_SEMANTIC,
        coverage=counts,
        keyword_fallback=found.fallback,
    )
