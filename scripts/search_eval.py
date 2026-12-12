"""Measure how well the history search finds the commit that answers a question.

The Chat tool ``find_changes`` searches a project's commits by their text. This
script asks it a fixed list of questions on one WhyGraph project database and
counts how often a commit that answers the question comes back, and where. It
exists to compare search *arms* on the same questions, with the same rules:
``like`` (the old substring search, newest first, read only from a frozen
baseline file), ``bm25`` (the live ranked search of the code under test) and
two other tier orders of the same building blocks, ``bm25_safe`` (the old
substring set first) and ``bm25-or`` (any word first). Later steps add
``vector`` and ``hybrid``.

Deliberately **not** pytest and never in CI: it reads a real project database
that is not in this repository, and its later arms call a paid provider. It is
committed because it is the only measure of search quality. ``--self-test`` is
the one offline mode; it runs on the synthetic ``search_eval_fixture.json``.

What it measures
----------------
Two sets of queries:

* **golden**: hand-written questions from ``--golden``. Each entry has ``id``,
  ``question``, ``answers`` (full SHAs; any of them is a hit), ``type``
  (``subject``, ``reworded``, ``undescribed`` or ``no_answer``) and ``split``
  (``tune`` or ``test``). A ``no_answer`` question is reported but never counts
  in a rate.
* **issues**: built from the database at run time, with nothing stored. Each
  issue linked through ``pr_issue_link`` to a pull request with a commit on the
  default branch is one query: the issue title is the question and those
  commits are the answers. Nobody writes these questions, so they carry no
  author bias. The **low-overlap** bucket holds the queries with less than half
  of their content words in the answers' subjects and pull request titles. The
  set is split into ``tune`` and ``test`` by a hash of the issue number.

For each arm, set and group the script prints:

* ``hit@5``: an answer is among the first five ranked rows.
* ``delivered``: an answer is in the rows that the tool returns. The tool stops
  adding rows at a character budget, so fewer than 15 rows reach the model.
* ``first15``: an answer is in the first 15 ranked rows, cut or not (for
  information only).
* ``MRR``: the mean of 1 / rank of the first answer in those 15 rows.
* ``empty``: the share of queries with no row at all.
* ``rows``: the average number of delivered rows.

Each rate has a 95% Wilson interval. Every arm except ``like`` also gets paired
counts against ``like`` and ``bm25`` (won, lost, both, neither).

Every live arm calls the real ``_find_changes_resource``. An arm with another
order replaces, for its own run, the one ranking function that the resource
calls (:func:`ranking`); the filters, the row shape, the character budget and
the ``withheld`` list stay the real code, so ``delivered`` means the same in
every arm.

One tuning rule
---------------
Every knob is chosen on the ``tune`` halves; a gate reads only the ``test``
halves. ``--grid`` runs the BM25 column weights and the prefix switch on the
tune halves, and reads the test halves for two settings only: the tune winner
and the default. The **gate A** block at the end of a normal run reads the test
halves of ``like`` and every live arm against acceptance criterion 1.

The database is never written
-----------------------------
The script opens ``--db`` read-only for its own reads. The search code reads
through WhyGraph's engine, which opens the file for writing but only reads. The
script refuses a file that is not in WAL mode (the engine would switch it), and
compares the file's SHA-256 before and after the run. SQLite can create or
remove the empty ``-wal`` and ``-shm`` files beside it; the database file
itself stays byte for byte the same.

The frozen baseline
-------------------
The ``like`` arm is the substring search that the code no longer holds: the
live call is the ranked search now. Its results were written once, with this
script at the commit "Plan 75 step 1", into a baseline file (every query's
results, with the database's commit count and newest ``authored_at``).
``--baseline`` makes the ``like`` arm read that file and call no code. The file
is refused when the database or a question differs from the stored ones, and
``--write-baseline`` is refused: no live code can write a ``like`` baseline
any more.

Usage
-----
Every path is an argument; none has a default::

    uv run python scripts/search_eval.py --self-test

    # the live ranked search alone
    uv run python scripts/search_eval.py --db COPY.db --golden GOLDEN.json

    # with `like` from the frozen file (--arms defaults to like,bm25)
    uv run python scripts/search_eval.py --db COPY.db --golden GOLDEN.json \\
      --baseline BASELINE.json --json-out RESULTS.json

    # every tier order, and the gate A block
    uv run python scripts/search_eval.py --db COPY.db --golden GOLDEN.json \
      --baseline BASELINE.json --arms like,bm25,bm25_safe,bm25-or

    # other BM25 column weights (subject, body, description) for `bm25`
    uv run python scripts/search_eval.py --db COPY.db --golden GOLDEN.json \
      --weights 5,1,2 --no-prefix

    # the weight grid: tune halves, then the winner and the default on test
    uv run python scripts/search_eval.py --db COPY.db --golden GOLDEN.json --grid

    # the model's own search words (paid; skipped without a key)
    OPENROUTER_API_KEY=... uv run python scripts/search_eval.py --db COPY.db \
      --golden GOLDEN.json --chat-provider openrouter --chat-model VENDOR/MODEL \
      --chat-cache SCRATCH/chat-queries.json

Adding an arm
-------------
An arm is a function ``(queries, run) -> {query id: Found}`` in :data:`ARMS`.
:func:`each_question` turns a function of one question into an arm, and
:func:`variant_arm` turns a ranking function into one. The ``chat-query``
variant rewrites the question (a model's own search words): it maps the test
queries first and then calls the same arms.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import math
import os
import re
import sqlite3
import sys
import tempfile
import urllib.parse
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from dataclasses import replace as dc_replace
from pathlib import Path
from typing import Callable

SEED = 75
"""The fixed seed of the tune / test split. A change moves every query."""

HIT_AT = 5
FIRST = 15
Z95 = 1.959963984540054

GOLDEN_TYPES = ("subject", "reworded", "undescribed", "no_answer")
SPLITS = ("tune", "test")
PAIR_BASES = ("like", "bm25")
"""The arms that every other arm is paired against, when they ran."""

GATE_HIT5_POINTS = 15
"""Criterion 1: hit@5 on the golden test half, in points above ``like``."""

GATE_GOLDEN_LOST = 1
"""Criterion 1: the most golden test questions lost against ``like``."""

GATE_ISSUES_LOST_PERCENT = 5
"""Criterion 1: the most of ``like``'s hits lost on the issues test half."""

GRID_SUBJECT = (2.0, 3.0, 5.0, 10.0)
GRID_BODY = (0.5, 1.0)
GRID_DESCRIPTION = (1.0, 2.0)
"""The weight grid of plan 75: 16 weight triples, each with prefix on and off."""

CHAT_QUERY_MAX_TOKENS = 1000
"""The output cap of one ``chat-query`` call, and what the estimate prices."""

CHAT_QUERY_TOOL = "find_changes"

FIXTURE = Path(__file__).with_name("search_eval_fixture.json")

STOPWORDS = frozenset(
    """
    about above after again all also and any are because been before being below
    between both but can cannot could did does doing down during each few for from
    further had has have having her here hers him his how into its itself just
    more most not now off once only other our ours out over own same she should
    some such than that the their theirs them then there these they this those
    through too under until very was were what when where which while who whom why
    will with would you your yours
    """.split()
)
"""A small English stopword list for the content-word overlap."""

_WORD = re.compile(r"[^\W\d_]{3,}")
_FULL_SHA = re.compile(r"[0-9a-f]{40}")


class Refusal(Exception):
    """The run cannot go on as asked. ``main`` prints it and exits 2."""


@dataclass(frozen=True)
class Query:
    """One question of a set.

    Attributes
    ----------
    id : str
        Stable across runs: ``golden:<id>`` or ``issues:<issue number>``.
    question : str
        The text sent to the search, as written.
    answers : frozenset of str
        Full SHAs; a result holding any of them is a hit. Empty for
        ``no_answer``.
    type : str
        A golden type, or ``issue``.
    split : str
        ``tune`` or ``test``.
    low_overlap : bool
        Only for the issues set: less than half of the question's content
        words are in the answers' subjects and pull request titles.
    """

    id: str
    question: str
    answers: frozenset[str]
    type: str
    split: str
    low_overlap: bool = False


@dataclass(frozen=True)
class Found:
    """What one arm returned for one query; the shape every arm shares.

    Attributes
    ----------
    delivered : tuple of str
        The SHAs of the rows that the tool returned, in order.
    ranked : tuple of str
        The first :data:`FIRST` ranked SHAs, cut by the budget or not.
        ``delivered`` is its head.
    rows : int
        The number of delivered rows.
    """

    delivered: tuple[str, ...]
    ranked: tuple[str, ...]
    rows: int


@dataclass(frozen=True)
class Setting:
    """The two knobs of the ``bm25`` arm.

    Attributes
    ----------
    weights : tuple of float
        BM25 column weights: subject, body, description.
    prefix : bool
        Whether a single word matches by prefix in the full-text tiers.
    """

    weights: tuple[float, float, float] = (3.0, 1.0, 2.0)
    prefix: bool = True

    @property
    def label(self) -> str:
        """``3,1,2 prefix`` or ``3,1,2 no-prefix``."""
        numbers = ",".join(f"{weight:g}" for weight in self.weights)
        return f"{numbers} {'prefix' if self.prefix else 'no-prefix'}"


DEFAULT_SETTING = Setting()
"""The plan's start, and what the code under test holds (the self-test
compares it with ``whygraph.mcp.search.BM25_WEIGHTS``)."""


@dataclass
class Run:
    """What an arm may need beyond the queries."""

    db: Path
    baseline: dict[str, Found] | None = None
    vectors: Path | None = None
    max_usd: float = 0.05
    setting: Setting = field(default_factory=Setting)


Arm = Callable[[list[Query], Run], dict[str, Found]]


# ---- the database (read-only) ---------------------------------------------


def open_read_only(db: Path) -> sqlite3.Connection:
    """Open ``db`` with ``mode=ro``: SQLite refuses every write on it."""
    return sqlite3.connect(f"file:{urllib.parse.quote(str(db))}?mode=ro", uri=True)


def refuse_unsafe_db(db: Path) -> None:
    """Refuse a file that a read through WhyGraph's engine would change.

    The engine runs ``PRAGMA journal_mode = WAL`` on every connection. On a
    WAL file that is a no-op; on any other file it rewrites the header.
    """
    if not db.is_file():
        raise Refusal(f"--db {db} is not a file")
    with db.open("rb") as handle:
        header = handle.read(20)
    if not header.startswith(b"SQLite format 3\x00"):
        raise Refusal(f"--db {db} is not a SQLite database")
    if header[18:20] != b"\x02\x02":
        raise Refusal(
            f"--db {db} is not in WAL journal mode, so the engine would rewrite "
            "its header. Pass a WhyGraph project database (or a `.backup` of one)."
        )


def file_digest(path: Path) -> str:
    """SHA-256 of a file's bytes."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def database_stamp(conn: sqlite3.Connection) -> dict:
    """The two values that tie a baseline file to one database state."""
    commits, newest = conn.execute(
        'SELECT COUNT(*), MAX(authored_at) FROM "commit"'
    ).fetchone()
    return {"commits": commits, "newest_authored_at": newest}


def default_branch_subjects(conn: sqlite3.Connection) -> dict[str, str]:
    """``{sha: subject}`` of every commit on the default branch."""
    return dict(
        conn.execute('SELECT sha, subject FROM "commit" WHERE on_default_branch = 1')
    )


# ---- the two sets ---------------------------------------------------------


def content_words(text: str) -> set[str]:
    """Lower-case words of three or more letters, without stopwords."""
    return {word for word in _WORD.findall(text.lower()) if word not in STOPWORDS}


def split_of(key: str) -> str:
    """``tune`` or ``test`` from a SHA-256 of the seed and ``key``.

    Stable across processes and machines (never Python's ``hash()``). A key
    keeps its half when the set around it changes, so a query never moves
    from the test half to the tune half. The halves are equal on average,
    not exactly.
    """
    digest = hashlib.sha256(f"{SEED}:{key}".encode()).digest()
    return SPLITS[digest[0] % 2]


def golden_queries(entries: list[dict], on_default: dict[str, str]) -> list[Query]:
    """Validate the golden entries and turn them into queries.

    Raises
    ------
    Refusal
        A missing field, an unknown type or split, a repeated id, an answer
        that is not a default-branch commit of this database, or an answer
        count that does not fit the type.
    """
    queries: list[Query] = []
    seen: set[str] = set()
    for entry in entries:
        missing = {"id", "question", "answers", "type", "split"} - entry.keys()
        if missing:
            raise Refusal(f"golden entry {entry.get('id')!r} lacks {sorted(missing)}")
        ident = str(entry["id"])
        if ident in seen:
            raise Refusal(f"golden id {ident!r} is used twice")
        seen.add(ident)
        if entry["type"] not in GOLDEN_TYPES or entry["split"] not in SPLITS:
            raise Refusal(f"golden {ident}: unknown type or split")
        answers = frozenset(entry["answers"])
        if (entry["type"] == "no_answer") != (not answers):
            raise Refusal(f"golden {ident}: only `no_answer` has no answers")
        for sha in sorted(answers):
            if not _FULL_SHA.fullmatch(sha) or sha not in on_default:
                raise Refusal(
                    f"golden {ident}: {sha} is not a default-branch commit "
                    "of this database"
                )
        queries.append(
            Query(
                id=f"golden:{ident}",
                question=entry["question"],
                answers=answers,
                type=entry["type"],
                split=entry["split"],
            )
        )
    return queries


def _pr_shas(merge_sha: str | None, head_sha: str | None, titles: str) -> set[str]:
    """Every commit SHA a pull request row names.

    The same three sources as ``whygraph.mcp.resources._pr_commit_shas``
    (the merge commit, the head commit, the ``commit_titles`` list). Written
    again here on purpose: the answers of the issues set must not move when
    the code under test changes.
    """
    shas = {merge_sha, head_sha}
    try:
        entries = json.loads(titles or "[]")
    except ValueError:
        entries = []
    if isinstance(entries, list):
        shas.update(
            entry["oid"]
            for entry in entries
            if isinstance(entry, dict) and entry.get("oid")
        )
    shas.discard(None)
    return shas


def issues_queries(conn: sqlite3.Connection, on_default: dict[str, str]) -> list[Query]:
    """The ``issues`` set: one query for each issue with a merged answer.

    A pull request counts only when at least one of its commits is on the
    default branch; those commits are the answers. An issue linked to several
    such pull requests gets the union.
    """
    rows = conn.execute(
        "SELECT l.issue_number, i.title, p.title, p.merge_commit_sha, p.head_sha,"
        " p.commit_titles"
        " FROM pr_issue_link AS l"
        " JOIN issue AS i ON i.number = l.issue_number"
        " JOIN pull_request AS p ON p.number = l.pr_number"
        " ORDER BY l.issue_number, l.pr_number"
    ).fetchall()
    titles: dict[int, str] = {}
    answers: dict[int, set[str]] = {}
    pr_titles: dict[int, list[str]] = {}
    for number, title, pr_title, merge_sha, head_sha, commit_titles in rows:
        targets = _pr_shas(merge_sha, head_sha, commit_titles) & on_default.keys()
        if not targets:
            continue
        titles[number] = title
        answers.setdefault(number, set()).update(targets)
        pr_titles.setdefault(number, []).append(pr_title or "")
    queries = []
    for number in sorted(titles):
        words = content_words(titles[number])
        haystack = content_words(
            " ".join(
                [on_default[sha] or "" for sha in sorted(answers[number])]
                + pr_titles[number]
            )
        )
        # A title with no content word is not "low overlap": there is no
        # word to miss.
        low = bool(words) and len(words & haystack) / len(words) < 0.5
        queries.append(
            Query(
                id=f"issues:{number}",
                question=titles[number],
                answers=frozenset(answers[number]),
                type="issue",
                split=split_of(f"issue:{number}"),
                low_overlap=low,
            )
        )
    return queries


# ---- arms -----------------------------------------------------------------


def bound_project(db: Path):
    """Bind a project whose WhyGraph database is ``db``, as the portal does.

    The same call shape as ``scripts/eval_tool_choice.py``: the search code
    finds its database through the bound context, never through ``cwd``.
    """
    from whygraph.core import Config
    from whygraph.core.context import ProjectContext, use_project

    config = dc_replace(Config.defaults(), whygraph_db=db)
    return use_project(
        ProjectContext(slug="search-eval", root=db.parent, config=config)
    )


def search_resource(question: str) -> Found:
    """Ask the real ``_find_changes_resource``, as Chat's handler calls it.

    Only the query is passed: no path, no area, no window and the default
    limit, which is what Chat's ``find_changes`` handler sends for a question
    with no filter.

    Notes
    -----
    Today's result names only the delivered rows and counts the cut ones in
    ``omitted``; it does not name them. So the first :data:`FIRST` ranked
    rows need a second call with the character budget lifted. That changes
    one module constant for the call and copies no query. A result with a
    ``withheld`` list (the cut rows by SHA) is read directly instead.
    """
    from whygraph.mcp import resources

    result = resources._find_changes_resource(query=question)
    delivered = tuple(row["sha"] for row in result.get("commits", []))
    ranked = delivered
    if "withheld" in result:
        ranked += tuple(
            entry["sha"] if isinstance(entry, dict) else entry
            for entry in result["withheld"]
        )
    elif result.get("omitted"):
        budget = resources._FIND_CHANGES_PAYLOAD_BUDGET
        resources._FIND_CHANGES_PAYLOAD_BUDGET = sys.maxsize
        try:
            full = resources._find_changes_resource(query=question)
        finally:
            resources._FIND_CHANGES_PAYLOAD_BUDGET = budget
        ranked = tuple(row["sha"] for row in full.get("commits", []))
    return Found(delivered=delivered, ranked=ranked[:FIRST], rows=len(delivered))


def each_question(search: Callable[[str], Found]) -> Arm:
    """Turn a function of one question into an arm."""

    def arm(queries: list[Query], _run: Run) -> dict[str, Found]:
        return {query.id: search(query.question) for query in queries}

    return arm


def arm_like(queries: list[Query], run: Run) -> dict[str, Found]:
    """The old search: substring ``LIKE``, every word required, newest first.

    Baseline only. The live code is the ranked search now, so the arm reads
    the frozen results of ``--baseline`` and calls nothing.

    Raises
    ------
    Refusal
        No baseline is loaded.
    """
    if run.baseline is None:
        raise Refusal(
            "the `like` arm is baseline-only: the live code is the ranked "
            "search now. Pass --baseline with the file written before that change."
        )
    return {query.id: run.baseline[query.id] for query in queries}


# ---- ranking variants (eval only) -----------------------------------------
#
# The variants below are other tier orders of the search, written for the eval
# and nowhere else. They are built from the real building blocks of
# `whygraph.mcp.search`: `fts_query` and `like_all_terms` (public), and the two
# private tier helpers `_fts_tier` and `_like_tier`, used on purpose so that a
# tier here is the same SQL as the tier of the code under test. A variant has
# no `index_error` fallback: a damaged index fails the eval run.

Ranking = Callable[..., object]
"""The call shape of ``whygraph.mcp.search.keyword_ranked`` as the resource
uses it: ``(session, parsed, conditions, *, want, pr_title_shas)``."""


@contextlib.contextmanager
def ranking(variant: Ranking | None):
    """Run the real resource with another ranking function for a while.

    ``whygraph.mcp.resources`` calls the name ``keyword_ranked``. This replaces
    that one name and puts the real function back afterwards, so the filter
    set, the row shape, the character budget and ``withheld`` stay the real
    code. ``None`` changes nothing.
    """
    from whygraph.mcp import resources

    if variant is None:
        yield
        return
    real = resources.keyword_ranked
    resources.keyword_ranked = variant
    try:
        yield
    finally:
        resources.keyword_ranked = real


def weighted(setting: Setting) -> Ranking | None:
    """The plan's tier order with other weights or without prefix matching.

    The real ``keyword_ranked`` with its own ``weights`` and ``prefix``
    parameters; ``None`` (the real call, untouched) for the default setting.
    ``prefix`` is the code's one switch: it covers both full-text tiers.
    """
    if setting == DEFAULT_SETTING:
        return None

    def variant(session, parsed, conditions, *, want, pr_title_shas=frozenset()):
        from whygraph.mcp import search

        return search.keyword_ranked(
            session,
            parsed,
            conditions,
            want=want,
            pr_title_shas=pr_title_shas,
            weights=setting.weights,
            prefix=setting.prefix,
        )

    return variant


def _substring_clause(parsed, pr_title_shas):
    """The old substring set as one clause, as ``_like_tier`` builds it."""
    from sqlalchemy import and_, or_
    from sqlmodel import col

    from whygraph.db.models import Commit
    from whygraph.mcp import search

    clause = and_(*search.like_all_terms(parsed.like_terms))
    if pr_title_shas:
        clause = or_(clause, col(Commit.sha).in_(sorted(pr_title_shas)))
    return clause


class _Taker:
    """Collect ``(sha, match)`` rows in order, without duplicates."""

    def __init__(self) -> None:
        self.rows: list[tuple[str, str]] = []
        self.seen: set[str] = set()

    def take(self, shas, match: str) -> None:
        for sha in shas:
            if sha not in self.seen:
                self.seen.add(sha)
                self.rows.append((sha, match))


def ranked_safe(session, parsed, conditions, *, want, pr_title_shas=frozenset()):
    """The ``bm25_safe`` order: the old substring set first.

    1. The substring set (every raw term by ``LIKE``, plus the pull request
       title commits), ordered by the BM25 of an ``OR`` ``MATCH`` of the
       query's full-text terms. A row with no full-text score comes last,
       newest first. ``match: "all"``.
    2. The full-text ``AND`` rows that tier 1 does not hold, by BM25.
       ``match: "all"``.
    3. The full-text ``OR`` rows, by BM25. ``match: "some"``.

    The resource reads no row past ``want``, so only the first ``want`` rows
    are in this order, and tiers 2 and 3 run only while the list is shorter.
    """
    from whygraph.mcp import search

    weights = search.BM25_WEIGHTS
    every = search.fts_query(parsed.fts_terms, operator="AND")
    some = search.fts_query(parsed.fts_terms, operator="OR")
    out = _Taker()
    substring = search._like_tier(session, parsed.like_terms, conditions, pr_title_shas)
    if substring and some is not None:
        inside = [*conditions, _substring_clause(parsed, pr_title_shas)]
        out.take(
            search._fts_tier(session, some, inside, want, weights), search.MATCH_ALL
        )
    out.take(substring, search.MATCH_ALL)
    if every is not None and len(out.rows) < want:
        out.take(
            search._fts_tier(session, every, conditions, want + len(out.seen), weights),
            search.MATCH_ALL,
        )
    if some is not None and len(out.rows) < want:
        out.take(
            search._fts_tier(session, some, conditions, want + len(out.seen), weights),
            search.MATCH_SOME,
        )
    return search.KeywordResult(rows=out.rows)


def ranked_or(session, parsed, conditions, *, want, pr_title_shas=frozenset()):
    """The ``bm25-or`` order: any word first.

    1. The full-text ``OR`` rows, by BM25. A row is ``match: "all"`` when the
       full-text ``AND`` set or the substring set holds it, else ``"some"``.
    2. The rows of the substring set that tier 1 does not hold, newest first.
       ``match: "all"``.
    """
    from sqlmodel import col

    from whygraph.db.models import Commit
    from whygraph.mcp import search

    weights = search.BM25_WEIGHTS
    every = search.fts_query(parsed.fts_terms, operator="AND")
    some = search.fts_query(parsed.fts_terms, operator="OR")
    out = _Taker()
    substring = search._like_tier(session, parsed.like_terms, conditions, pr_title_shas)
    if some is not None:
        first = search._fts_tier(session, some, conditions, want, weights)
        holds_all = set(substring)
        if first:
            among = [*conditions, col(Commit.sha).in_(first)]
            holds_all.update(
                search._fts_tier(session, every, among, len(first), weights)
            )
        for sha in first:
            out.take([sha], search.MATCH_ALL if sha in holds_all else search.MATCH_SOME)
    out.take(substring, search.MATCH_ALL)
    return search.KeywordResult(rows=out.rows)


def variant_arm(variant: Ranking | None) -> Arm:
    """Turn a ranking function into an arm of the real resource."""

    live = each_question(search_resource)

    def arm(queries: list[Query], run: Run) -> dict[str, Found]:
        with ranking(variant):
            return live(queries, run)

    return arm


def setting_arm(setting: Setting) -> Arm:
    """The ``bm25`` arm at one setting of its two knobs."""
    return variant_arm(weighted(setting))


def arm_bm25(queries: list[Query], run: Run) -> dict[str, Found]:
    """The ranked search of the code under test (three tiers inside the filters).

    At the default setting it is the live call, untouched. ``--weights`` and
    ``--no-prefix`` pass other values to the same function.
    """
    return setting_arm(run.setting)(queries, run)


ARMS: dict[str, Arm] = {
    "like": arm_like,
    "bm25": arm_bm25,
    "bm25_safe": variant_arm(ranked_safe),
    "bm25-or": variant_arm(ranked_or),
}
"""The arms that exist: ``like`` (frozen baseline), ``bm25`` (live code) and
the two eval-only tier orders. Later steps add ``vector`` and ``hybrid``."""


def refuse_over_budget(estimate_usd: float, max_usd: float) -> None:
    """Refuse a run whose priced estimate is above ``--max-usd``.

    The paid arms call it before their first request. Nothing in the
    ``like`` arm spends.
    """
    if estimate_usd > max_usd:
        raise Refusal(
            f"the run is priced at ${estimate_usd:.4f}, above --max-usd "
            f"${max_usd:.4f}; nothing was sent"
        )


def embedding_key() -> str:
    """The embedding provider's key, for the vector arms only.

    Read from ``OPENAI_API_KEY`` in the environment at the moment an arm
    needs it; no other arm calls this, and the key is never printed.
    """
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key:
        raise Refusal("the vector arms need OPENAI_API_KEY in the environment")
    return key


# ---- the frozen baseline --------------------------------------------------


def _question_hash(question: str) -> str:
    return hashlib.sha256(question.encode()).hexdigest()[:16]


def baseline_payload(stamp: dict, queries: list[Query], found: dict) -> dict:
    """The baseline file's content: one entry for each query, by id."""
    return {
        "version": 1,
        "arm": "like",  # the stored rows are the old search's
        "database": stamp,
        "queries": {
            query.id: {
                "question_sha256": _question_hash(query.question),
                "delivered": list(found[query.id].delivered),
                "ranked": list(found[query.id].ranked),
                "rows": found[query.id].rows,
            }
            for query in queries
        },
    }


def refuse_existing_baseline(path: Path) -> None:
    """Refuse to replace a baseline file: it is frozen once written."""
    if path.exists():
        raise Refusal(f"{path} exists. The baseline is frozen: it is never replaced.")


def write_baseline(path: Path, payload: dict) -> None:
    """Write a new baseline file; an existing one is never replaced."""
    refuse_existing_baseline(path)
    path.write_text(json.dumps(payload, indent=1) + "\n", encoding="utf-8")


def read_baseline(path: Path, stamp: dict, queries: list[Query]) -> dict[str, Found]:
    """Load the frozen ``like`` results for ``queries``.

    Raises
    ------
    Refusal
        The file is missing or unreadable, it was written for another
        database state (commit count or newest ``authored_at``), or it lacks
        a query or holds another question under the same id.
    """
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Refusal(f"cannot read the baseline {path}: {exc}") from exc
    if payload.get("database") != stamp:
        raise Refusal(
            f"the baseline {path} was written for another database state: "
            f"it has {payload.get('database')}, --db has {stamp}"
        )
    stored = payload.get("queries", {})
    found: dict[str, Found] = {}
    for query in queries:
        entry = stored.get(query.id)
        if entry is None:
            raise Refusal(f"the baseline {path} has no query {query.id}")
        if entry.get("question_sha256") != _question_hash(query.question):
            raise Refusal(f"the baseline {path} holds another question as {query.id}")
        found[query.id] = Found(
            delivered=tuple(entry["delivered"]),
            ranked=tuple(entry["ranked"]),
            rows=entry["rows"],
        )
    return found


# ---- numbers --------------------------------------------------------------


@dataclass(frozen=True)
class Score:
    """One query's outcome in one arm."""

    hit5: bool
    delivered: bool
    first15: bool
    rank: int | None
    empty: bool
    rows: int


def score(query: Query, found: Found) -> Score:
    """Score one result against the query's answers.

    ``hit5`` and ``rank`` read the ranked list, so a row in the first five
    that the budget cut still counts for ``hit5``; ``delivered`` is the
    measure of what the model sees.
    """
    rank = next(
        (
            place
            for place, sha in enumerate(found.ranked[:FIRST], start=1)
            if sha in query.answers
        ),
        None,
    )
    return Score(
        hit5=rank is not None and rank <= HIT_AT,
        delivered=any(sha in query.answers for sha in found.delivered),
        first15=rank is not None,
        rank=rank,
        empty=not found.delivered,
        rows=len(found.delivered),
    )


def wilson(hits: int, total: int) -> tuple[float, float] | None:
    """The 95% Wilson score interval of ``hits / total``; ``None`` for no trial."""
    if total <= 0:
        return None
    share = hits / total
    spread = Z95 * Z95 / total
    centre = (share + spread / 2) / (1 + spread)
    half = (Z95 * math.sqrt(share * (1 - share) / total + spread / (4 * total))) / (
        1 + spread
    )
    return max(0.0, centre - half), min(1.0, centre + half)


def summarise(scores: list[Score]) -> dict:
    """Counts and means of one group's scores."""
    total = len(scores)
    return {
        "n": total,
        "hit5": sum(item.hit5 for item in scores),
        "delivered": sum(item.delivered for item in scores),
        "first15": sum(item.first15 for item in scores),
        "empty": sum(item.empty for item in scores),
        "mrr": (
            sum(1 / item.rank for item in scores if item.rank) / total if total else 0.0
        ),
        "rows": sum(item.rows for item in scores) / total if total else 0.0,
    }


def paired(base: list[bool], arm: list[bool]) -> dict[str, int]:
    """Paired outcome counts of an arm against a base arm, query by query."""
    counts = {"won": 0, "lost": 0, "both": 0, "neither": 0}
    for before, after in zip(base, arm, strict=True):
        if before and after:
            counts["both"] += 1
        elif after:
            counts["won"] += 1
        elif before:
            counts["lost"] += 1
        else:
            counts["neither"] += 1
    return counts


def groups(set_name: str, queries: list[Query]) -> list[tuple[str, list[Query]]]:
    """The reported groups of a set, without ``no_answer`` and empty groups."""
    scored = [query for query in queries if query.type != "no_answer"]
    out = [("all", scored)]
    out += [(name, [q for q in scored if q.split == name]) for name in SPLITS]
    if set_name == "golden":
        buckets = [
            (kind, [q for q in scored if q.type == kind])
            for kind in GOLDEN_TYPES
            if kind != "no_answer"
        ]
    else:
        buckets = [("low-overlap", [q for q in scored if q.low_overlap])]
    for name, members in buckets:
        out.append((name, members))
        out += [
            (f"{name}/{half}", [q for q in members if q.split == half])
            for half in SPLITS
        ]
    return [(name, members) for name, members in out if members]


def evaluate(set_name: str, queries: list[Query], results: dict) -> dict:
    """Every number of one set: per-arm summaries, pairs and the query rows.

    Parameters
    ----------
    set_name : str
        ``golden`` or ``issues``.
    queries : list of Query
        The set.
    results : dict
        ``{arm name: {query id: Found}}``.

    Returns
    -------
    dict
        ``summary`` (``{arm: {group: counts}}``), ``paired``
        (``{arm: {base: {group: {measure: counts}}}}``), ``no_answer``
        (``{arm: counts}``) and ``queries`` (one row each, with every arm's
        result).
    """
    scores = {
        arm: {query.id: score(query, found[query.id]) for query in queries}
        for arm, found in results.items()
    }
    grouped = groups(set_name, queries)
    summary = {
        arm: {
            name: summarise([by_id[query.id] for query in members])
            for name, members in grouped
        }
        for arm, by_id in scores.items()
    }
    pairs: dict = {}
    for arm, by_id in scores.items():
        for base in PAIR_BASES:
            if base == arm or base not in scores:
                continue
            pairs.setdefault(arm, {})[base] = {
                name: {
                    measure: paired(
                        [getattr(scores[base][q.id], measure) for q in members],
                        [getattr(by_id[q.id], measure) for q in members],
                    )
                    for measure in ("hit5", "delivered")
                }
                for name, members in grouped
            }
    unanswerable = [query for query in queries if query.type == "no_answer"]
    return {
        "summary": summary,
        "paired": pairs,
        "no_answer": {
            arm: summarise([by_id[query.id] for query in unanswerable])
            for arm, by_id in scores.items()
        },
        "queries": [
            {
                "id": query.id,
                "question": query.question,
                "type": query.type,
                "split": query.split,
                "low_overlap": query.low_overlap,
                "answers": sorted(query.answers),
                "arms": {
                    arm: {
                        **asdict(results[arm][query.id]),
                        **asdict(scores[arm][query.id]),
                    }
                    for arm in results
                },
            }
            for query in queries
        ],
    }


# ---- output ---------------------------------------------------------------


def _rate(hits: int, total: int) -> str:
    low, high = wilson(hits, total) or (0.0, 0.0)
    return f"{100 * hits / total:5.1f}% [{100 * low:4.1f}-{100 * high:5.1f}]"


def print_set(set_name: str, queries: list[Query], numbers: dict) -> None:
    """Print one set's table, its ``no_answer`` line and its paired counts."""
    scored = [query for query in queries if query.type != "no_answer"]
    halves = ", ".join(
        f"{sum(q.split == half for q in scored)} {half}" for half in SPLITS
    )
    print(f"\n== {set_name}: {len(scored)} queries with an answer ({halves}) ==")
    width = max(len(name) for name, _ in groups(set_name, queries))
    arm_width = max(len(arm) for arm in numbers["summary"])
    cell = 20
    print(
        f"{'arm':<{arm_width}}  {'group':<{width}}  {'n':>4}  {'hit@5':<{cell}}  "
        f"{'delivered':<{cell}}  {'first15':<{cell}}  {'MRR':>5}  "
        f"{'empty':<{cell}}  {'rows':>5}"
    )
    for arm, by_group in numbers["summary"].items():
        for name, row in by_group.items():
            total = row["n"]
            print(
                f"{arm:<{arm_width}}  {name:<{width}}  {total:>4}  "
                f"{_rate(row['hit5'], total)}  {_rate(row['delivered'], total)}  "
                f"{_rate(row['first15'], total)}  {row['mrr']:5.3f}  "
                f"{_rate(row['empty'], total)}  {row['rows']:5.1f}"
            )
    for arm, row in numbers["no_answer"].items():
        if row["n"]:
            print(
                f"{arm}: {row['n']} no_answer questions, in no rate above: "
                f"{row['empty']} empty, {row['rows']:.1f} rows on average"
            )
    for arm, bases in numbers["paired"].items():
        for base, by_group in bases.items():
            print(f"\n{arm} against {base} (won / lost / both / neither)")
            print(f"{'group':<{width}}  {'hit@5':<22}  delivered")
            for name, measures in by_group.items():
                cells = [
                    " / ".join(
                        str(measures[measure][key])
                        for key in ("won", "lost", "both", "neither")
                    )
                    for measure in ("hit5", "delivered")
                ]
                print(f"{name:<{width}}  {cells[0]:<22}  {cells[1]}")


# ---- the weight grid ------------------------------------------------------


def grid_settings() -> list[Setting]:
    """The 32 settings of the grid, in a fixed order."""
    return [
        Setting((subject, body, description), prefix)
        for subject in GRID_SUBJECT
        for body in GRID_BODY
        for description in GRID_DESCRIPTION
        for prefix in (True, False)
    ]


def half(sets: dict[str, list[Query]], split: str) -> dict[str, list[Query]]:
    """One half of every set, without the ``no_answer`` questions."""
    return {
        name: [q for q in queries if q.split == split and q.type != "no_answer"]
        for name, queries in sets.items()
    }


def measure(sets: dict[str, list[Query]], run: Run, arm: Arm) -> dict[str, dict]:
    """One arm's counts on each set and on the sets pooled.

    Call it under the bound project. Only the queries passed are searched.
    """
    scores = {}
    for name, queries in sets.items():
        found = arm(queries, run) if queries else {}
        scores[name] = [score(query, found[query.id]) for query in queries]
    numbers = {name: summarise(items) for name, items in scores.items()}
    numbers["pooled"] = summarise([item for items in scores.values() for item in items])
    return numbers


def grid_measure(
    sets: dict[str, list[Query]],
    run: Run,
    settings: list[Setting],
    split: str,
    arm_for: Callable[[Setting], Arm] = setting_arm,
) -> list[dict]:
    """Measure settings on one half of the sets; no other query is searched.

    Returns
    -------
    list of dict
        ``{"setting": Setting, "numbers": {set name or "pooled": counts}}``,
        best first: by pooled hit@5, then by pooled MRR. On an exact tie the
        default setting comes first, then the grid order.
    """
    queries = half(sets, split)
    with bound_project(run.db):
        lines = [
            {"setting": setting, "numbers": measure(queries, run, arm_for(setting))}
            for setting in settings
        ]
    order = sorted(
        range(len(lines)),
        key=lambda at: (
            -lines[at]["numbers"]["pooled"]["hit5"],
            -lines[at]["numbers"]["pooled"]["mrr"],
            lines[at]["setting"] != DEFAULT_SETTING,
            at,
        ),
    )
    return [lines[at] for at in order]


def grid_verdict(winner: dict[str, dict], default: dict[str, dict]) -> bool:
    """Whether the tune winner is better than the default on the test halves.

    Hit@5 first: better when it is not worse on any set and higher on at least
    one. With equal hit@5 on every set: better when the MRR is higher on every
    set. The pooled line is not read.
    """
    names = [name for name in default if name != "pooled"]
    gains = [winner[name]["hit5"] - default[name]["hit5"] for name in names]
    if any(gain < 0 for gain in gains):
        return False
    if any(gain > 0 for gain in gains):
        return True
    return all(winner[name]["mrr"] > default[name]["mrr"] for name in names)


def _grid_cells(numbers: dict[str, dict], names: list[str]) -> str:
    cells = []
    for name in names:
        row = numbers[name]
        share = f"{100 * row['hit5'] / row['n']:.1f}%" if row["n"] else "-"
        hits = f"{row['hit5']}/{row['n']}"
        cells.append(f"{hits:>8} {share:>6}    {row['mrr']:5.3f}")
    return "  ".join(cells)


def print_grid(lines: list[dict], split: str, ranked: bool = True) -> None:
    """Print one line for each setting: hit@5 and MRR by set and pooled.

    ``ranked`` numbers the lines; the test table is not a ranking, so it
    passes ``False``.
    """
    names = list(lines[0]["numbers"])
    heads = "  ".join(f"{f'{name}-{split} hit@5':<17}  {'MRR':>5}" for name in names)
    print(f"{'rank':>4}  {'weights s,b,d':<13}  {'prefix':<9}  {heads}")
    for place, line in enumerate(lines, start=1):
        setting = line["setting"]
        weights = ",".join(f"{weight:g}" for weight in setting.weights)
        mark = "  <- default" if setting == DEFAULT_SETTING else ""
        print(
            f"{place if ranked else '-':>4}  {weights:<13}  "
            f"{'prefix' if setting.prefix else 'no-prefix':<9}  "
            f"{_grid_cells(line['numbers'], names)}{mark}"
        )


def _grid_json(lines: list[dict]) -> list[dict]:
    return [
        {"setting": asdict(line["setting"]), "numbers": line["numbers"]}
        for line in lines
    ]


def run_grid(
    sets: dict[str, list[Query]],
    run: Run,
    arm_for: Callable[[Setting], Arm] = setting_arm,
) -> dict:
    """The grid: every setting on the tune halves, two settings on the test halves.

    The test halves are searched for the tune winner and for the default only,
    after the winner is chosen. No other setting ever reads a test query.
    """
    settings = grid_settings()
    tune = grid_measure(sets, run, settings, "tune", arm_for)
    sizes = ", ".join(f"{name} {row['n']}" for name, row in tune[0]["numbers"].items())
    print(f"\n== grid: {len(settings)} settings on the tune halves ({sizes}) ==")
    print("sorted by pooled hit@5, then pooled MRR")
    print_grid(tune, "tune")
    winner = tune[0]["setting"]
    place = next(
        at for at, line in enumerate(tune, 1) if line["setting"] == DEFAULT_SETTING
    )
    print(
        f"\ntune winner: {winner.label}; the default ({DEFAULT_SETTING.label}) "
        f"is at rank {place} of {len(tune)}"
    )
    report = {"tune": _grid_json(tune), "winner": asdict(winner), "default_rank": place}
    chosen = [winner] if winner == DEFAULT_SETTING else [winner, DEFAULT_SETTING]
    test = grid_measure(sets, run, chosen, "test", arm_for)
    by_setting = {line["setting"]: line["numbers"] for line in test}
    print("\n== grid: the test halves, the winner and the default only ==")
    print_grid(
        [{"setting": s, "numbers": by_setting[s]} for s in chosen], "test", ranked=False
    )
    report["test"] = _grid_json(test)
    if winner == DEFAULT_SETTING:
        print("the tune winner is the default: nothing to compare")
        report["winner_is_better"] = False
    else:
        better = grid_verdict(by_setting[winner], by_setting[DEFAULT_SETTING])
        report["winner_is_better"] = better
        print(
            f"on the test halves the winner is "
            f"{'better than' if better else 'NOT better than'} the default "
            "(hit@5 not lower on any set and higher on one; or equal hit@5 and "
            "a higher MRR on every set)"
        )
    return report


# ---- gate A ---------------------------------------------------------------


def criterion_1(
    *,
    golden_n: int,
    like_hit5: int,
    arm_hit5: int,
    golden_lost: int,
    like_issue_hits: int,
    issues_lost: int,
) -> dict:
    """Acceptance criterion 1 of plan 75 from six counts of the test halves.

    Parameters
    ----------
    golden_n : int
        Golden test questions with an answer.
    like_hit5, arm_hit5 : int
        Hit@5 counts of ``like`` and of the arm on them.
    golden_lost : int
        Golden test questions that ``like`` delivers and the arm does not.
    like_issue_hits : int
        Issues test queries that ``like`` delivers.
    issues_lost : int
        How many of those the arm does not deliver.

    Returns
    -------
    dict
        ``points`` (hit@5 above ``like``), ``lost_percent``, the three checks
        ``ok_hit5``, ``ok_golden_lost``, ``ok_issues_lost`` and ``meets`` (all
        three).
        The checks compare whole numbers, so 15.0 points and 5.0% pass.
    """
    checks = {
        "ok_hit5": golden_n > 0
        and 100 * (arm_hit5 - like_hit5) >= GATE_HIT5_POINTS * golden_n,
        "ok_golden_lost": golden_lost <= GATE_GOLDEN_LOST,
        "ok_issues_lost": 100 * issues_lost
        <= GATE_ISSUES_LOST_PERCENT * like_issue_hits,
    }
    return {
        "points": 100 * (arm_hit5 - like_hit5) / golden_n if golden_n else 0.0,
        "lost_percent": 100 * issues_lost / like_issue_hits if like_issue_hits else 0.0,
        **checks,
        "meets": all(checks.values()),
    }


def _lost_ids(numbers: dict, arm: str) -> list[dict]:
    """The test queries that ``like`` delivers and ``arm`` does not."""
    return [
        {"id": row["id"], "rank": row["arms"][arm]["rank"]}
        for row in numbers["queries"]
        if row["split"] == "test"
        and row["type"] != "no_answer"
        and row["arms"]["like"]["delivered"]
        and not row["arms"][arm]["delivered"]
    ]


def gate_a(report_sets: dict) -> dict | None:
    """The gate A numbers of every arm against ``like``, test halves only.

    Parameters
    ----------
    report_sets : dict
        ``{set name: evaluate(...)}`` with the sets ``golden`` and ``issues``
        and the arm ``like``.

    Returns
    -------
    dict or None
        ``None`` when a set, the ``like`` arm or a test half is missing.
        Otherwise ``golden`` and ``issues`` (the counts of ``like``) and
        ``arms``: for each other arm the six counts, the result of
        :func:`criterion_1` and the ids of the lost queries.
    """
    golden, issues = report_sets.get("golden"), report_sets.get("issues")
    if golden is None or issues is None or "like" not in golden["summary"]:
        return None
    like_golden = golden["summary"]["like"].get("test")
    like_issues = issues["summary"]["like"].get("test")
    if like_golden is None or like_issues is None:
        return None
    arms = {}
    for arm in golden["summary"]:
        if arm == "like":
            continue
        counts = {
            "golden_n": like_golden["n"],
            "like_hit5": like_golden["hit5"],
            "arm_hit5": golden["summary"][arm]["test"]["hit5"],
            "golden_lost": golden["paired"][arm]["like"]["test"]["delivered"]["lost"],
            "like_issue_hits": like_issues["delivered"],
            "issues_lost": issues["paired"][arm]["like"]["test"]["delivered"]["lost"],
        }
        arms[arm] = {
            **counts,
            **criterion_1(**counts),
            "lost": {
                "golden": _lost_ids(golden, arm),
                "issues": _lost_ids(issues, arm),
            },
        }
    return {
        "golden": {"n": like_golden["n"], "like_hit5": like_golden["hit5"]},
        "issues": {"n": like_issues["n"], "like_delivered": like_issues["delivered"]},
        "arms": arms,
    }


def print_gate_a(gate: dict) -> None:
    """Print the gate A block: one line for each arm, then the lost queries."""
    golden, issues = gate["golden"], gate["issues"]
    print("\n== gate A: criterion 1, the test halves only ==")
    print(
        f"criterion 1: golden-test hit@5 at least {GATE_HIT5_POINTS} points above "
        f"`like`; at most {GATE_GOLDEN_LOST} golden-test question lost; at most "
        f"{GATE_ISSUES_LOST_PERCENT}% of `like`'s issues-test hits lost "
        "(lost: on the delivered rows)"
    )
    print(
        f"golden test: {golden['n']} questions, `like` hit@5 {golden['like_hit5']} "
        f"({100 * golden['like_hit5'] / golden['n']:.1f}%); issues test: "
        f"{issues['n']} queries, `like` delivers {issues['like_delivered']}"
    )
    width = max(len(arm) for arm in gate["arms"])
    print(
        f"{'arm':<{width}}  {'golden hit@5':<14}  {'points':>7}  {'golden lost':>11}  "
        f"{'issues lost':>11}  {'of like hits':>12}  criterion 1"
    )
    labels = {
        "ok_hit5": "hit@5",
        "ok_golden_lost": "golden lost",
        "ok_issues_lost": "issues lost",
    }
    for arm, row in gate["arms"].items():
        share = f"{100 * row['arm_hit5'] / golden['n']:.1f}%"
        hits = f"{row['arm_hit5']}/{golden['n']} {share}"
        missed = [label for key, label in labels.items() if not row[key]]
        verdict = "MET" if row["meets"] else f"NOT MET ({', '.join(missed)})"
        print(
            f"{arm:<{width}}  {hits:<14}  "
            f"{row['points']:>+7.1f}  {row['golden_lost']:>11}  "
            f"{row['issues_lost']:>11}  {row['lost_percent']:>11.1f}%  {verdict}"
        )
    print("lost against `like` on the delivered rows (the arm's rank in its first 15):")
    for arm, row in gate["arms"].items():
        for set_name, lost in row["lost"].items():
            names = ", ".join(
                f"{entry['id']} ({entry['rank'] or 'not in 15'})" for entry in lost
            )
            print(f"  {arm} {set_name}: {names or '-'}")


# ---- the chat-query variant -----------------------------------------------
#
# A Chat model does not send the user's question to `find_changes`: it writes
# its own search words. This variant asks a model for those words, one call for
# each test question with the real system prompt and the real tool specs, and
# scores them in every live arm beside the raw question. No gate reads it.
#
# The call path was written without a provider key at hand: the self-test
# drives it with a fake client, and the request goes through the repository's
# own chat port (`whygraph.services.llm.chat`), whose adapters have their own
# tests. It has not been run against a live provider.


@dataclass(frozen=True)
class ChatTarget:
    """The model of the ``chat-query`` variant and its cache file."""

    provider: str
    model: str
    cache: Path

    @property
    def label(self) -> str:
        return f"{self.provider}:{self.model}"


def chat_query_skip(
    provider: str | None, model: str | None, environ: Mapping[str, str]
) -> str | None:
    """Why the ``chat-query`` variant is skipped, or ``None`` when it can run.

    Raises
    ------
    Refusal
        ``provider`` is not one of the chat providers.
    """
    from whygraph.services.llm.chat import CHAT_PROVIDERS, chat_provider_env_var

    if not provider or not model:
        return "--chat-provider and --chat-model were not both given"
    env_var = chat_provider_env_var(provider)
    if env_var is None:
        raise Refusal(
            f"--chat-provider {provider!r} is not a chat provider; "
            f"available: {', '.join(CHAT_PROVIDERS)}"
        )
    if not environ.get(env_var, "").strip():
        return f"{env_var} is not set"
    return None


def chat_query_prompt():
    """The system prompt and tool specs of a real Chat turn, with their size.

    Call it under the bound project. The prompt names the repository after
    the folder of the database, which is the only difference from a turn in
    the portal.

    Returns
    -------
    tuple
        ``(system messages, tool specs, estimated tokens of the specs)``.
    """
    from whygraph.chat.harness import _specs_tokens, build_system_prompt
    from whygraph.chat.tools import ToolRegistry

    registry = ToolRegistry(max_rationale_generations=0)
    system = build_system_prompt(registry)
    return system, registry.specs, _specs_tokens(registry.specs)


def chat_query_estimate(
    questions: list[str],
    system_chars: int,
    specs_tokens: int,
    rate_in: float,
    rate_out: float,
) -> float:
    """Price the calls for ``questions`` in USD, before any is sent.

    Four characters count as one input token, as the Chat harness estimates;
    every call is priced at its full output cap. Rates are USD per million
    tokens.
    """
    tokens_in = sum(
        system_chars / 4 + specs_tokens + len(question) / 4 for question in questions
    )
    tokens_out = len(questions) * CHAT_QUERY_MAX_TOKENS
    return (tokens_in * rate_in + tokens_out * rate_out) / 1e6


def model_query(client, system, tools, question: str) -> dict:
    """One call: the search words the model writes for ``question``.

    Returns
    -------
    dict
        ``query``: the ``query`` argument of the model's first
        ``find_changes`` call in its first round, or ``None`` when it made
        none. Only the words are kept; a path, an area or a window that the
        model added is dropped. ``tools``: the names of the tools it called.
    """
    from whygraph.services.llm.chat import ChatMessage, ChatRequest, ToolCallMade

    request = ChatRequest(
        messages=(*system, ChatMessage(role="user", content=question)),
        tools=tools,
        max_tokens=CHAT_QUERY_MAX_TOKENS,
    )
    called: list[str] = []
    query = None
    for event in client.stream_turn(request):
        if not isinstance(event, ToolCallMade):
            continue
        called.append(event.call.name)
        words = event.call.arguments.get("query")
        if (
            query is None
            and event.call.name == CHAT_QUERY_TOOL
            and isinstance(words, str)
            and words.strip()
        ):
            query = words.strip()
    return {"query": query, "tools": called}


def read_chat_cache(path: Path, label: str, prompt: str) -> dict:
    """Load the cache of one model's search words, or start an empty one.

    Raises
    ------
    Refusal
        The file is unreadable, or it was written for another model or with
        another system prompt or tool text.
    """
    fresh = {"version": 1, "target": label, "prompt_sha256": prompt, "queries": {}}
    if not path.exists():
        return fresh
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Refusal(f"cannot read --chat-cache {path}: {exc}") from exc
    if {key: stored.get(key) for key in ("version", "target", "prompt_sha256")} != {
        key: fresh[key] for key in ("version", "target", "prompt_sha256")
    }:
        raise Refusal(
            f"--chat-cache {path} was written for another model or another "
            "prompt; pass a new file"
        )
    return stored


def write_chat_cache(path: Path, payload: dict) -> None:
    """Write the cache through a rename, so a stopped run leaves a whole file."""
    scratch = path.with_name(path.name + ".tmp")
    scratch.write_text(json.dumps(payload, indent=1) + "\n", encoding="utf-8")
    scratch.replace(path)


def _env_chat_client(provider: str, model: str):
    """A chat client whose key comes from the provider's environment variable."""
    from whygraph.core.config import LlmConfig
    from whygraph.services.llm.chat import make_chat_client

    return make_chat_client(provider, model=model, config=LlmConfig())


def chat_query_words(
    queries: list[Query],
    target: ChatTarget,
    max_usd: float,
    make_client: Callable[[str, str], object] = _env_chat_client,
) -> tuple[dict[str, dict], int, float]:
    """The model's search words for each query: from the cache, else one call.

    The calls still to make are priced from ``portal/prices.json`` and
    refused above ``max_usd`` before a client exists. The cache is written
    after every call.

    Returns
    -------
    tuple
        ``({query id: {"query", "tools"}}, calls made, their estimate in USD)``.

    Raises
    ------
    Refusal
        The model has no bundled price, the estimate is above ``max_usd``,
        or the cache belongs to another model or prompt.
    """
    from whygraph.portal.prices import NO_OVERRIDES, price_for

    system, tools, specs_tokens = chat_query_prompt()
    prompt = hashlib.sha256(
        json.dumps(
            [
                [message.content for message in system],
                [[spec.name, spec.description, spec.parameters] for spec in tools],
            ],
            sort_keys=True,
        ).encode()
    ).hexdigest()
    cache = read_chat_cache(target.cache, target.label, prompt)
    entries = cache["queries"]
    todo = [
        query
        for query in queries
        if entries.get(query.id, {}).get("question_sha256")
        != _question_hash(query.question)
    ]
    estimate = 0.0
    if todo:
        priced = price_for(
            target.provider, target.model, NO_OVERRIDES, custom_endpoint=False
        )
        if priced is None:
            raise Refusal(
                f"{target.label} has no price in portal/prices.json, so the "
                "chat-query calls cannot be priced; nothing was sent"
            )
        estimate = chat_query_estimate(
            [query.question for query in todo],
            sum(len(message.content) for message in system),
            specs_tokens,
            float(priced[0].input),
            float(priced[0].output),
        )
        refuse_over_budget(estimate, max_usd)
        client = make_client(target.provider, target.model)
        for query in todo:
            entries[query.id] = {
                "question_sha256": _question_hash(query.question),
                **model_query(client, system, tools, query.question),
            }
            write_chat_cache(target.cache, cache)
    return {query.id: entries[query.id] for query in queries}, len(todo), estimate


def chat_query_variant(
    sets: dict[str, list[Query]],
    arms: list[str],
    run: Run,
    results: dict,
    target: ChatTarget,
    make_client: Callable[[str, str], object] = _env_chat_client,
) -> dict:
    """Score the model's own search words in every live arm, test halves only.

    A question for which the model wrote no ``find_changes`` query counts as
    a miss with no row. ``like`` has no live code, so it is not in ``arms``.

    Returns
    -------
    dict
        ``target``, ``calls``, ``estimate_usd`` and ``sets``: for each set and
        arm the counts of the raw question (``raw``) and of the model's words
        (``chat_query``), with ``no_query``.
    """
    test = half(sets, "test")
    with bound_project(run.db):
        words, calls, estimate = chat_query_words(
            [query for queries in test.values() for query in queries],
            target,
            run.max_usd,
            make_client,
        )
        report: dict = {
            "target": target.label,
            "calls": calls,
            "estimate_usd": round(estimate, 6),
            "sets": {},
        }
        nothing = Found((), (), 0)
        for name, queries in test.items():
            asked = [
                dc_replace(query, question=words[query.id]["query"])
                for query in queries
                if words[query.id]["query"]
            ]
            report["sets"][name] = {}
            for arm in arms:
                found = ARMS[arm](asked, run)
                report["sets"][name][arm] = {
                    "raw": summarise(
                        [score(q, results[name][arm][q.id]) for q in queries]
                    ),
                    "chat_query": summarise(
                        [score(q, found.get(q.id, nothing)) for q in queries]
                    ),
                    "no_query": len(queries) - len(asked),
                }
    return report


def print_chat_query(report: dict) -> None:
    """Print the model's words beside the raw question, for each set and arm."""
    print(
        f"\n== chat-query: {report['target']}, the test halves "
        f"({report['calls']} calls, estimated ${report['estimate_usd']:.4f}) =="
    )
    print("no gate reads these; a question with no find_changes query is a miss")
    width = max(len(arm) for arms in report["sets"].values() for arm in arms)
    for name, arms in report["sets"].items():
        for arm, row in arms.items():
            for kind in ("raw", "chat_query"):
                numbers = row[kind]
                total = numbers["n"]
                if not total:
                    continue
                print(
                    f"{name:<7} {arm:<{width}}  {kind:<10}  {total:>4}  "
                    f"hit@5 {_rate(numbers['hit5'], total)}  "
                    f"delivered {_rate(numbers['delivered'], total)}  "
                    f"MRR {numbers['mrr']:5.3f}"
                    + (f"  no query: {row['no_query']}" if kind == "chat_query" else "")
                )


# ---- the run --------------------------------------------------------------


def parse_weights(text: str | None) -> tuple[float, float, float]:
    """``S,B,D`` as three positive numbers; the default when ``text`` is ``None``."""
    if text is None:
        return DEFAULT_SETTING.weights
    try:
        subject, body, description = (float(part) for part in text.split(","))
    except ValueError as exc:
        raise Refusal(
            f"--weights {text!r}: pass three numbers, subject,body,description"
        ) from exc
    if min(subject, body, description) <= 0:
        raise Refusal(f"--weights {text!r}: every weight must be above zero")
    return subject, body, description


def parse_arms(text: str) -> list[str]:
    """Split ``--arms`` and refuse a name that has no function yet."""
    names = [name.strip() for name in text.split(",") if name.strip()]
    unknown = [name for name in names if name not in ARMS]
    if unknown or not names:
        raise Refusal(
            f"--arms: unknown or not built yet: {', '.join(unknown) or '(none)'}; "
            f"available: {', '.join(ARMS)}"
        )
    return list(dict.fromkeys(names))


@contextlib.contextmanager
def live_copy(db: Path):
    """Give the live arms a database at the current schema.

    The ranked search reads ``commit_fts``. A frozen database from before that
    table is never upgraded in place: when the schema is not at head, the file
    is copied with SQLite's backup API (read-only source) into a temporary
    directory, the copy is upgraded, and it is deleted afterwards.

    Yields
    ------
    tuple of (Path, str)
        The database the live arms run on and a words describing it.
    """
    from alembic.script import ScriptDirectory

    from whygraph.db.bootstrap import alembic_config

    config = alembic_config()
    head = ScriptDirectory.from_config(config).get_current_head()
    conn = open_read_only(db)
    try:
        row = conn.execute("SELECT version_num FROM alembic_version").fetchone()
        current = row and row[0]
    finally:
        conn.close()
    if current == head:
        yield db, f"--db itself ({db})"
        return

    from alembic import command

    from whygraph.db.engine import dispose_engine

    with tempfile.TemporaryDirectory() as folder:
        copy = Path(folder) / "whygraph.db"
        source = open_read_only(db)
        target = sqlite3.connect(copy)
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
        with bound_project(copy):
            command.upgrade(config, "head")
        try:
            yield copy, f"a temporary copy upgraded to head ({current} -> {head})"
        finally:
            dispose_engine(copy)


def run_sets(sets: dict[str, list[Query]], arms: list[str], run: Run) -> dict:
    """Run every arm on every set under the bound project."""
    with bound_project(run.db):
        return {
            set_name: {arm: ARMS[arm](queries, run) for arm in arms}
            for set_name, queries in sets.items()
        }


def run_eval(args: argparse.Namespace) -> int:
    """The normal mode: build the sets, run the arms, print the tables."""
    if args.db is None:
        raise Refusal("--db is required (or pass --self-test)")
    db = args.db.resolve()
    refuse_unsafe_db(db)
    if args.write_baseline:
        raise Refusal(
            "--write-baseline is refused: the live code is the ranked search, so "
            "no live arm can produce a `like` baseline. The baseline was written "
            'with this script at the commit "Plan 75 step 1" (`git log --oneline`).'
        )
    if args.grid and (args.arms or args.weights or args.no_prefix):
        raise Refusal(
            "--grid runs the `bm25` arm at its own settings: "
            "pass it without --arms, --weights and --no-prefix"
        )
    arms = parse_arms(
        args.arms or ("like,bm25" if args.baseline is not None else "bm25")
    )
    setting = Setting(parse_weights(args.weights), not args.no_prefix)
    skip_chat = chat_query_skip(args.chat_provider, args.chat_model, os.environ)
    if skip_chat is None and args.chat_cache is None and not args.grid:
        raise Refusal(
            "the chat-query variant makes paid calls: pass --chat-cache, a file "
            "outside the repository that keeps the model's answers"
        )
    digest = file_digest(db)

    conn = open_read_only(db)
    try:
        stamp = database_stamp(conn)
        on_default = default_branch_subjects(conn)
        sets: dict[str, list[Query]] = {}
        if args.golden is not None:
            try:
                entries = json.loads(args.golden.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise Refusal(f"cannot read --golden {args.golden}: {exc}") from exc
            sets["golden"] = golden_queries(entries, on_default)
        else:
            print("no --golden: the golden set is skipped")
        sets["issues"] = issues_queries(conn, on_default)
    finally:
        conn.close()

    run = Run(db=db, vectors=args.vectors, max_usd=args.max_usd, setting=setting)
    described = (
        f"database: {stamp['commits']} commits, {len(on_default)} on the default "
        f"branch, newest {stamp['newest_authored_at']}"
    )
    if args.grid:
        with live_copy(db) as (live_db, how):
            run.db = live_db
            print(f"{described}; the grid ran on {how}")
            report = {"database": stamp, "grid": run_grid(sets, run)}
    else:
        every = [query for queries in sets.values() for query in queries]
        if args.baseline is not None:
            run.baseline = read_baseline(args.baseline, stamp, every)
        live = [arm for arm in arms if arm != "like"]
        chat = None
        if live:
            with live_copy(db) as (live_db, how):
                run.db = live_db
                results = run_sets(sets, arms, run)
                if skip_chat is None:
                    target = ChatTarget(
                        args.chat_provider, args.chat_model, args.chat_cache
                    )
                    chat = chat_query_variant(sets, live, run, results, target)
        else:
            how = "no live arm"
            results = run_sets(sets, arms, run)
            skip_chat = skip_chat or "no live arm ran"

        like_from = "the frozen baseline" if "like" in arms else "-"
        print(
            f"{described}; `like` from {like_from}; live arms ran on {how}; "
            f"`bm25` setting: {setting.label}"
        )
        if chat is None:
            print(f"chat-query: skipped ({skip_chat})")
        report = {
            "database": stamp,
            "arms": arms,
            "setting": asdict(setting),
            "sets": {},
        }
        for set_name, queries in sets.items():
            numbers = evaluate(set_name, queries, results[set_name])
            print_set(set_name, queries, numbers)
            report["sets"][set_name] = numbers
        if chat is not None:
            print_chat_query(chat)
            report["chat_query"] = chat
        if "like" in arms and "bm25" in arms:
            gate = gate_a(report["sets"])
            if gate is None:
                print("\ngate A: not read (it needs --golden and both test halves)")
            else:
                print_gate_a(gate)
                report["gate_a"] = gate
    if args.json_out is not None:
        args.json_out.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
        print(f"\nper-query results: {args.json_out}")

    if file_digest(db) != digest:
        print(
            f"! {db} changed during the run; it must never be written", file=sys.stderr
        )
        return 1
    return 0


# ---- the self-test --------------------------------------------------------


def _fixture_sha(key: str) -> str:
    return hashlib.sha1(f"search-eval-fixture:{key}".encode()).hexdigest()  # noqa: S324


def build_fixture_db(db: Path, fixture: dict) -> None:
    """Create ``db`` with the project's own schema and the fixture's rows."""
    from alembic import command

    from whygraph.db import get_session
    from whygraph.db.bootstrap import alembic_config
    from whygraph.db.models import Commit, Issue, PRIssueLink, PullRequest

    with bound_project(db):
        command.upgrade(alembic_config(), "head")
        with get_session() as session:
            for row in fixture["commits"]:
                stamp = f"{row['date']}T12:00:00+00:00"
                text = row.get("description")
                session.add(
                    Commit(
                        sha=_fixture_sha(row["key"]),
                        parent_shas="",
                        author_name="dev",
                        author_email="dev@example.invalid",
                        authored_at=stamp,
                        committed_at=stamp,
                        subject=row["subject"],
                        body=row.get("body", ""),
                        files_changed=1,
                        insertions=1,
                        deletions=0,
                        scanned_at="2026-04-01T00:00:00+00:00",
                        llm_description=text and text * row.get("repeat", 1),
                        on_default_branch=row.get("on_default_branch", 1),
                    )
                )
            for row in fixture["pull_requests"]:
                session.add(
                    PullRequest(
                        number=row["number"],
                        title=row["title"],
                        body="",
                        state="closed",
                        created_at="2026-03-01T00:00:00+00:00",
                        updated_at="2026-03-01T00:00:00+00:00",
                        merged_at="2026-03-01T00:00:00+00:00",
                        merge_commit_sha=_fixture_sha(row["merge_commit"]),
                        head_sha=_fixture_sha(f"head-{row['number']}"),
                        base_ref="main",
                        author="dev",
                        html_url=f"https://example.invalid/pr/{row['number']}",
                        labels="[]",
                        fetched_at="2026-04-01T00:00:00+00:00",
                    )
                )
            for row in fixture["issues"]:
                session.add(
                    Issue(
                        number=row["number"],
                        title=row["title"],
                        state="closed",
                        created_at="2026-03-01T00:00:00+00:00",
                        updated_at="2026-03-01T00:00:00+00:00",
                        html_url=f"https://example.invalid/issue/{row['number']}",
                        labels="[]",
                        fetched_at="2026-04-01T00:00:00+00:00",
                    )
                )
            for row in fixture["links"]:
                session.add(
                    PRIssueLink(
                        pr_number=row["pr"],
                        issue_number=row["issue"],
                        link_kind="closes",
                    )
                )


class _Checks:
    """Count the self-test's checks; the first failure ends the run."""

    def __init__(self) -> None:
        self.passed = 0

    def equal(self, label: str, got: object, want: object) -> None:
        if got != want:
            raise SystemExit(f"self-test FAILED: {label}: got {got!r}, want {want!r}")
        self.passed += 1

    def refused(self, label: str, call: Callable[[], object]) -> None:
        try:
            call()
        except Refusal:
            self.passed += 1
            return
        raise SystemExit(f"self-test FAILED: {label}: no refusal")


def _ranked_matches(question: str) -> list[tuple[str, str]]:
    """``(sha, match)`` of every ranked row of the real resource, in order."""
    from whygraph.mcp import resources

    result = resources._find_changes_resource(query=question)
    return [
        (row["sha"], row["match"])
        for row in [*result.get("commits", []), *result.get("withheld", [])]
    ]


class _FakeChatClient:
    """Stands in for a chat provider: answers from the fixture, records the calls."""

    def __init__(self, replies: dict[str, dict]) -> None:
        self.replies = replies
        self.requests: list = []

    def stream_turn(self, request):
        from whygraph.services.llm.chat import ToolCall, ToolCallMade, TurnDone

        self.requests.append(request)
        question = request.messages[-1].content
        reply = self.replies.get(question, {"tool": CHAT_QUERY_TOOL, "query": question})
        yield ToolCallMade(
            ToolCall(
                id="call-1", name=reply["tool"], arguments={"query": reply["query"]}
            )
        )
        yield TurnDone()


def _self_test_variants(check: _Checks, fixture: dict, ctx: dict) -> None:
    """The checks of the tier orders, the grid, gate A and ``chat-query``."""
    from whygraph.mcp import resources, search

    db, folder, sets, run = ctx["db"], ctx["folder"], ctx["sets"], ctx["run"]
    live, baseline_path = ctx["live"], ctx["baseline_path"]
    key_of = {_fixture_sha(row["key"]): row["key"] for row in fixture["commits"]}

    # The swap: one name, put back even after an error.
    check.equal("default weights", DEFAULT_SETTING.weights, search.BM25_WEIGHTS)
    real = resources.keyword_ranked
    with ranking(ranked_or):
        check.equal("ranking swapped", resources.keyword_ranked, ranked_or)

    def fail_inside() -> None:
        with ranking(ranked_safe):
            raise Refusal("an error inside the swap")

    check.refused("an error inside a swap", fail_inside)
    check.equal("ranking restored", resources.keyword_ranked is real, True)

    # Each tier order: the rows and their `match` values, in order.
    variants = {"bm25": None, "bm25_safe": ranked_safe, "bm25-or": ranked_or}
    with bound_project(db):
        for entry in fixture["arms"]:
            for arm, variant in variants.items():
                with ranking(variant):
                    rows = _ranked_matches(entry["question"])
                check.equal(
                    f"{arm}: {entry['question']}",
                    " ".join(f"{key_of[sha]}:{match}" for sha, match in rows),
                    entry[arm],
                )
        for entry in fixture["settings"]:
            setting = Setting(tuple(entry["weights"]), entry["prefix"])
            with ranking(weighted(setting)):
                rows = _ranked_matches(entry["question"])
            check.equal(
                f"{setting.label}: {entry['question']}",
                " ".join(key_of[sha] for sha, _match in rows),
                entry["order"],
            )
        heavy_subject = Run(db=db, setting=Setting((10.0, 1.0, 2.0), True))
        probe = Query("probe", "timetable", frozenset(), "subject", "tune")
        check.equal(
            "--weights reach the bm25 arm",
            key_of[arm_bm25([probe], heavy_subject)["probe"].ranked[0]],
            "c02",
        )
    check.equal("parse_weights", parse_weights("5,0.5,2"), (5.0, 0.5, 2.0))
    check.refused("two weights", lambda: parse_weights("5,1"))
    check.refused("a zero weight", lambda: parse_weights("0,1,2"))

    # Every arm through the run; `like` is the stored rows of `bm25`.
    names = ["like", "bm25", "bm25_safe", "bm25-or"]
    live_names = names[1:]
    results = run_sets(sets, names, run)
    check.equal(
        "the default bm25 arm is the live call", results["golden"]["bm25"], live
    )
    numbers = {name: evaluate(name, sets[name], results[name]) for name in sets}
    check.equal(
        "pairs of a new arm",
        sorted(numbers["golden"]["paired"]["bm25-or"]),
        sorted(PAIR_BASES),
    )
    check.equal(
        "hit@5 of the arms",
        {arm: numbers["golden"]["summary"][arm]["all"]["hit5"] for arm in live_names},
        fixture["golden_hit5"],
    )

    # Gate A: the arithmetic on made-up counts, then on made-up results.
    limits = {
        "golden_n": 40,
        "like_hit5": 10,
        "arm_hit5": 16,
        "golden_lost": 1,
        "like_issue_hits": 100,
        "issues_lost": 5,
    }
    met = criterion_1(**limits)
    check.equal(
        "criterion 1 at its limits",
        (met["points"], met["lost_percent"], met["meets"]),
        (15.0, 5.0, True),
    )
    parts = ("ok_hit5", "ok_golden_lost", "ok_issues_lost")
    for key, value, part in (
        ("arm_hit5", 15, "ok_hit5"),
        ("golden_lost", 2, "ok_golden_lost"),
        ("issues_lost", 6, "ok_issues_lost"),
    ):
        missed = criterion_1(**{**limits, key: value})
        check.equal(
            f"criterion 1 with {key} = {value}",
            (missed["meets"], [name for name in parts if not missed[name]]),
            (False, [part]),
        )
    nothing = Found((), (), 0)
    worse = {
        name: {
            "like": results[name]["like"],
            "bm25": results[name]["bm25"],
            "worse": {
                **results[name]["bm25"],
                **{key: nothing for key in ("golden:q02", "issues:11")},
            },
        }
        for name in sets
    }
    gate = gate_a({name: evaluate(name, sets[name], worse[name]) for name in sets})
    check.equal(
        "gate A counts",
        {key: gate["arms"]["worse"][key] for key in limits},
        {
            "golden_n": 4,
            "like_hit5": 3,
            "arm_hit5": 2,
            "golden_lost": 1,
            "like_issue_hits": 2,
            "issues_lost": 1,
        },
    )
    check.equal(
        "gate A verdict",
        [gate["arms"]["worse"][key] for key in ("points", "lost_percent", "meets")],
        [-25.0, 50.0, False],
    )
    check.equal(
        "gate A lost ids",
        {
            name: [row["id"] for row in rows]
            for name, rows in gate["arms"]["worse"]["lost"].items()
        },
        {"golden": ["golden:q02"], "issues": ["issues:11"]},
    )
    check.equal("gate A of the same rows", gate["arms"]["bm25"]["golden_lost"], 0)
    with contextlib.redirect_stdout(io.StringIO()) as out:
        print_gate_a(gate)
    check.equal("gate A line", "NOT MET (hit@5, issues lost)" in out.getvalue(), True)
    check.equal("gate A without golden", gate_a({"issues": numbers["issues"]}), None)

    # The grid: every setting reads the tune halves, two read the test halves.
    settings = grid_settings()
    check.equal(
        "grid size",
        (len(settings), len(set(settings)), DEFAULT_SETTING in settings),
        (32, 32, True),
    )
    split_by_id = {
        query.id: query.split for queries in sets.values() for query in queries
    }
    asked: list[tuple[Setting, str]] = []
    best = Setting((10.0, 1.0, 1.0), False)

    def spy(setting: Setting, only: Setting | None = None) -> Arm:
        inner = setting_arm(setting)

        def arm(queries: list[Query], run_: Run) -> dict[str, Found]:
            asked.extend((setting, split_by_id[query.id]) for query in queries)
            if only is not None and setting != only:
                return {query.id: nothing for query in queries}
            return inner(queries, run_)

        return arm

    with contextlib.redirect_stdout(io.StringIO()):
        grid = run_grid(sets, run, spy)
    winner = Setting(**grid["winner"])
    check.equal(
        "grid: every setting on the tune halves",
        len({setting for setting, split in asked if split == "tune"}),
        32,
    )
    check.equal(
        "grid: the test halves for the winner and the default only",
        {setting for setting, split in asked if split == "test"},
        {winner, DEFAULT_SETTING},
    )
    pooled = [line["numbers"]["pooled"]["hit5"] for line in grid["tune"]]
    check.equal("grid: best first", pooled, sorted(pooled, reverse=True))
    check.equal(
        "grid: no test number in the tune lines",
        {line["numbers"]["pooled"]["n"] for line in grid["tune"]},
        {sum(split == "tune" for split in split_by_id.values()) - 0},
    )
    asked.clear()
    with contextlib.redirect_stdout(io.StringIO()) as out:
        rigged = run_grid(sets, run, lambda setting: spy(setting, only=best))
    check.equal(
        "grid: a rigged winner",
        (rigged["winner"], rigged["default_rank"], rigged["winner_is_better"]),
        (asdict(best), 2, True),
    )
    check.equal(
        "grid: two settings on the test halves",
        {setting for setting, split in asked if split == "test"},
        {best, DEFAULT_SETTING},
    )
    check.equal("grid: default marked", out.getvalue().count("<- default"), 2)

    def counts(golden_hit: int, golden_mrr: float, issues_hit: int, issues_mrr: float):
        return {
            "golden": {"hit5": golden_hit, "mrr": golden_mrr},
            "issues": {"hit5": issues_hit, "mrr": issues_mrr},
            "pooled": {"hit5": golden_hit + issues_hit, "mrr": 0.0},
        }

    base = counts(20, 0.5, 60, 0.4)
    for label, other, want in (
        ("one set higher", counts(21, 0.4, 60, 0.3), True),
        ("one set lower", counts(22, 0.9, 59, 0.9), False),
        ("equal hit@5, MRR higher on both", counts(20, 0.6, 60, 0.5), True),
        ("equal hit@5, MRR higher on one", counts(20, 0.6, 60, 0.4), False),
        ("the same numbers", base, False),
    ):
        check.equal(f"verdict: {label}", grid_verdict(other, base), want)

    # chat-query: the skip, the cost check before any call, then a fake model.
    check.equal(
        "chat-query without flags",
        chat_query_skip("openrouter", None, {"OPENROUTER_API_KEY": "k"}),
        "--chat-provider and --chat-model were not both given",
    )
    check.equal(
        "chat-query without a key",
        chat_query_skip("openrouter", "vendor/model", {}),
        "OPENROUTER_API_KEY is not set",
    )
    check.equal(
        "chat-query with a key",
        chat_query_skip("openrouter", "vendor/model", {"OPENROUTER_API_KEY": "k"}),
        None,
    )
    check.refused(
        "an unknown chat provider", lambda: chat_query_skip("ollama", "m", {})
    )
    check.equal(
        "chat-query estimate",
        round(chat_query_estimate(["abcd" * 10], 4000, 500, 1.0, 2.0), 8),
        0.00351,
    )

    def no_client(_provider: str, _model: str):
        raise SystemExit("self-test FAILED: a chat client was built")

    target = ChatTarget("openai", "gpt-4o-mini", folder / "chat-queries.json")
    check.refused(
        "chat-query over budget",
        lambda: chat_query_variant(
            sets, live_names, dc_replace(run, max_usd=0.0), results, target, no_client
        ),
    )
    check.equal("no cache after a refusal", target.cache.exists(), False)
    check.refused(
        "chat-query without a price",
        lambda: chat_query_variant(
            sets,
            live_names,
            run,
            results,
            dc_replace(target, model="no-such-model"),
            no_client,
        ),
    )
    question_of = {entry["id"]: entry["question"] for entry in fixture["questions"]}
    fake = _FakeChatClient(
        {question_of[key]: reply for key, reply in fixture["chat_query"].items()}
    )
    chat = chat_query_variant(sets, live_names, run, results, target, lambda *_: fake)
    check.equal("chat-query calls", (chat["calls"], len(fake.requests)), (6, 6))
    request = fake.requests[0]
    check.equal(
        "chat-query request",
        (
            [message.role for message in request.messages],
            CHAT_QUERY_TOOL in [spec.name for spec in request.tools],
            request.max_tokens,
        ),
        (["system", "system", "user"], True, CHAT_QUERY_MAX_TOKENS),
    )
    row = chat["sets"]["golden"]["bm25"]
    check.equal(
        "chat-query golden",
        {
            "n": row["chat_query"]["n"],
            "raw": row["raw"]["hit5"],
            "chat_query": row["chat_query"]["hit5"],
            "no_query": row["no_query"],
        },
        {"n": 4, "raw": 3, "chat_query": 3, "no_query": 1},
    )
    words = json.loads(target.cache.read_text(encoding="utf-8"))["queries"]
    check.equal(
        "chat-query words",
        (words["golden:q04"]["query"], words["golden:q02"]["query"]),
        (fixture["chat_query"]["q04"]["query"], None),
    )
    again = chat_query_variant(sets, live_names, run, results, target, no_client)
    check.equal(
        "chat-query from the cache", (again["calls"], again["sets"]), (0, chat["sets"])
    )
    check.refused(
        "another model's cache",
        lambda: chat_query_variant(
            sets,
            live_names,
            run,
            results,
            dc_replace(target, model="gpt-4o"),
            no_client,
        ),
    )
    with contextlib.redirect_stdout(io.StringIO()) as out:
        print_chat_query(chat)
    check.equal("chat-query printed", "no query: 1" in out.getvalue(), True)

    # A whole run: every arm, the skip line and the gate A block.
    golden_path = folder / "golden.json"
    golden_path.write_text(json.dumps(ctx["entries"]), encoding="utf-8")
    argv = ["--db", str(db), "--golden", str(golden_path)]
    argv += ["--baseline", str(baseline_path), "--arms", ",".join(names)]
    with contextlib.redirect_stdout(io.StringIO()) as out:
        code = run_eval(build_parser().parse_args([*argv, "--no-prefix"]))
    check.equal("a whole run", code, 0)
    printed = out.getvalue()
    for label, line in (
        ("skip line", "chat-query: skipped (--chat-provider and --chat-model"),
        ("setting in the header", "`bm25` setting: 3,1,2 no-prefix"),
        ("gate A block", "== gate A: criterion 1, the test halves only =="),
        ("pairs against bm25", "bm25-or against bm25"),
    ):
        check.equal(f"a whole run: {label}", line in printed, True)
    check.refused(
        "--grid with --arms",
        lambda: run_eval(build_parser().parse_args([*argv, "--grid"])),
    )


def self_test() -> int:
    """Run the arm and the numbers on the synthetic fixture, offline."""
    from whygraph.db.engine import dispose_engine

    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    check = _Checks()

    # The numbers, on values known by hand.
    low, high = wilson(5, 10)
    check.equal("wilson(5, 10)", (round(low, 4), round(high, 4)), (0.2366, 0.7634))
    low, high = wilson(0, 10)
    check.equal("wilson(0, 10)", (round(low, 4), round(high, 4)), (0.0, 0.2775))
    check.equal("wilson(0, 0)", wilson(0, 0), None)
    check.equal(
        "paired",
        paired([True, True, False, False, False], [True, False, True, True, False]),
        {"won": 2, "lost": 1, "both": 1, "neither": 1},
    )
    check.equal(
        "content_words",
        content_words("Why are the Names garbled in a CSV?"),
        {"names", "garbled", "csv"},
    )
    check.equal(
        "split_of",
        [split_of(f"issue:{n}") for n in (11, 19, 24)],
        ["test", "test", "tune"],
    )
    check.refused("over budget", lambda: refuse_over_budget(0.06, 0.05))
    check.equal("under budget", refuse_over_budget(0.01, 0.05), None)

    with tempfile.TemporaryDirectory() as folder:
        # Resolved, so that a whole run (`run_eval` resolves --db) reads through
        # the same engine and nothing closes the file before the digest check.
        db = Path(folder).resolve() / "whygraph.db"
        try:
            build_fixture_db(db, fixture)
            refuse_unsafe_db(db)
            digest = file_digest(db)
            conn = open_read_only(db)
            try:
                stamp = database_stamp(conn)
                on_default = default_branch_subjects(conn)
                issues = issues_queries(conn, on_default)
            finally:
                conn.close()
            check.equal("stamp", stamp["commits"], len(fixture["commits"]))
            entries = [
                {**entry, "answers": [_fixture_sha(key) for key in entry["answers"]]}
                for entry in fixture["questions"]
            ]
            golden = golden_queries(entries, on_default)
            check.refused(
                "an off-branch answer",
                lambda: golden_queries(
                    [{**entries[0], "answers": [_fixture_sha("c28")]}], on_default
                ),
            )

            # The issues set: the issue of the off-branch pull request is out.
            check.equal(
                "issues set",
                [(q.id, q.low_overlap, sorted(q.answers)) for q in issues],
                [
                    ("issues:11", False, [_fixture_sha("c13")]),
                    ("issues:19", True, [_fixture_sha("c27")]),
                ],
            )

            sets = {"golden": golden, "issues": issues}
            run = Run(db=db)
            check.refused(
                "like without a baseline", lambda: run_sets(sets, ["like"], run)
            )
            results = run_sets(sets, ["bm25"], run)
            live = results["golden"]["bm25"]
            for entry, query in zip(fixture["questions"], golden, strict=True):
                outcome = score(query, live[query.id])
                check.equal(f"{entry['id']} rank", outcome.rank, entry["rank"])
                check.equal(
                    f"{entry['id']} delivered", outcome.delivered, entry["delivered"]
                )
            cut = live["golden:q04"]
            check.equal("budget cut", (cut.rows, len(cut.ranked)), (4, 6))
            check.equal("ranked head", cut.ranked[: cut.rows], cut.delivered)
            with bound_project(db):
                off_branch = search_resource("loyalty points")
            check.equal("off-branch commit", off_branch.delivered, ())

            numbers = evaluate("golden", golden, results["golden"])
            total = numbers["summary"]["bm25"]["all"]
            check.equal(
                "golden counts",
                {key: total[key] for key in ("n", "hit5", "delivered", "first15")},
                {"n": 9, "hit5": 7, "delivered": 6, "first15": 8},
            )
            check.equal("golden empty", total["empty"], 0)
            check.equal("golden MRR", round(total["mrr"], 4), round(26 / 45, 4))
            check.equal("no_answer", numbers["no_answer"]["bm25"]["n"], 1)
            check.equal(
                "groups",
                list(numbers["summary"]["bm25"])[:6],
                ["all", "tune", "test", "subject", "subject/tune", "subject/test"],
            )
            issue_numbers = evaluate("issues", issues, results["issues"])
            check.equal(
                "issues counts",
                issue_numbers["summary"]["bm25"]["all"]["hit5"],
                2,
            )
            check.equal(
                "low-overlap bucket",
                issue_numbers["summary"]["bm25"]["low-overlap"]["n"],
                1,
            )
            other = {"bm25": live, "other": {key: Found((), (), 0) for key in live}}
            pairs = evaluate("golden", golden, other)["paired"]["other"]["bm25"]
            check.equal(
                "paired against bm25",
                pairs["all"]["hit5"],
                {"won": 0, "lost": 7, "both": 0, "neither": 2},
            )

            # The baseline: a round trip, then two refusals. The rows of the
            # live arm stand in for a baseline file's content: the baseline
            # functions do not care which search produced them.
            every = golden + issues
            found = {
                key: row for arm in results.values() for key, row in arm["bm25"].items()
            }
            path = Path(folder) / "baseline.json"
            write_baseline(path, baseline_payload(stamp, every, found))
            check.equal("baseline round trip", read_baseline(path, stamp, every), found)
            run.baseline = read_baseline(path, stamp, every)
            both = run_sets(sets, ["like", "bm25"], run)
            check.equal(
                "like from the baseline",
                {name: arm["like"] for name, arm in both.items()},
                {name: arm["bm25"] for name, arm in results.items()},
            )
            pairs = evaluate("golden", golden, both["golden"])["paired"]["bm25"]["like"]
            check.equal(
                "paired bm25 against like",
                pairs["all"]["hit5"],
                {"won": 0, "lost": 0, "both": 7, "neither": 2},
            )
            check.refused(
                "write-baseline",
                lambda: run_eval(
                    build_parser().parse_args(
                        ["--db", str(db), "--baseline", "x.json", "--write-baseline"]
                    )
                ),
            )
            check.refused("baseline overwrite", lambda: write_baseline(path, {}))
            changed = [dc_replace(golden[0], question="another question")] + golden[1:]
            check.refused(
                "changed question", lambda: read_baseline(path, stamp, changed)
            )
            _self_test_variants(
                check,
                fixture,
                {
                    "db": db,
                    "folder": Path(folder),
                    "sets": sets,
                    "run": run,
                    "live": live,
                    "entries": entries,
                    "baseline_path": path,
                },
            )
            check.equal("database untouched", file_digest(db), digest)

            writer = sqlite3.connect(db)
            writer.execute(
                'INSERT INTO "commit" (sha, parent_shas, author_name, author_email,'
                " authored_at, committed_at, subject, body, files_changed, insertions,"
                " deletions, scanned_at)"
                " SELECT ?, parent_shas, author_name, author_email, ?, ?, 'One more',"
                " '', 1, 1, 0, scanned_at FROM \"commit\" LIMIT 1",
                (
                    _fixture_sha("extra"),
                    "2026-04-02T12:00:00+00:00",
                    "2026-04-02T12:00:00+00:00",
                ),
            )
            writer.commit()
            writer.close()
            conn = open_read_only(db)
            try:
                moved = database_stamp(conn)
            finally:
                conn.close()
            check.refused("changed database", lambda: read_baseline(path, moved, every))
        finally:
            dispose_engine(db)

    print(f"self-test OK ({check.passed} checks)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """The command line. No path has a default."""
    parser = argparse.ArgumentParser(
        description="Measure the history search on one WhyGraph project database.",
    )
    parser.add_argument("--db", type=Path, help="a WhyGraph project SQLite database")
    parser.add_argument("--golden", type=Path, help="the golden questions (JSON)")
    parser.add_argument(
        "--baseline",
        type=Path,
        help="the frozen `like` results (JSON), written before the ranked search",
    )
    parser.add_argument(
        "--write-baseline",
        action="store_true",
        help="refused: the baseline was written at the commit 'Plan 75 step 1'",
    )
    parser.add_argument(
        "--vectors", type=Path, help="the vector cache of the vector arms"
    )
    parser.add_argument(
        "--arms",
        default=None,
        help="comma list; default like,bm25 with --baseline, else bm25; "
        f"available: {', '.join(ARMS)}",
    )
    parser.add_argument(
        "--max-usd",
        type=float,
        default=0.05,
        metavar="USD",
        help="refuse a run priced above this (the keyword arms cost nothing)",
    )
    parser.add_argument(
        "--weights",
        default=None,
        metavar="S,B,D",
        help="BM25 column weights of the `bm25` arm: subject,body,description "
        f"(default {','.join(f'{w:g}' for w in DEFAULT_SETTING.weights)})",
    )
    parser.add_argument(
        "--no-prefix",
        action="store_true",
        help="the `bm25` arm matches whole words only in its full-text tiers",
    )
    parser.add_argument(
        "--grid",
        action="store_true",
        help="run the weight grid on the tune halves, then the winner and the "
        "default on the test halves",
    )
    parser.add_argument(
        "--chat-provider",
        default=None,
        help="the provider of the chat-query variant (no default); its key is "
        "read from that provider's environment variable",
    )
    parser.add_argument(
        "--chat-model", default=None, help="the model of the chat-query variant"
    )
    parser.add_argument(
        "--chat-cache",
        type=Path,
        help="a file outside the repository for the chat-query answers",
    )
    parser.add_argument(
        "--json-out", type=Path, help="write the full per-query results here"
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="run offline on the synthetic fixture and exit",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the eval; ``2`` for a refusal, ``1`` if the database changed."""
    args = build_parser().parse_args(argv)
    try:
        if args.self_test:
            return self_test()
        return run_eval(args)
    except Refusal as exc:
        print(f"! {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
