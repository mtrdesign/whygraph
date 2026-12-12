"""Measure how well the history search finds the commit that answers a question.

The Chat tool ``find_changes`` searches a project's commits by their text. This
script asks it a fixed list of questions on one WhyGraph project database and
counts how often a commit that answers the question comes back, and where. It
exists to compare search *arms* on the same questions, with the same rules:
``like`` (the old substring search, newest first, read only from a frozen
baseline file), ``bm25`` (the live ranked search of the code under test),
two other tier orders of the same building blocks, ``bm25_safe`` (the old
substring set first) and ``bm25-or`` (any word first), ``hybrid`` (the live
semantic mode: the keyword list fused with the nearest commit vectors) and
``vector`` (those vectors alone).

Deliberately **not** pytest and never in CI: it reads a real project database
that is not in this repository, and its vector arms call a paid provider. It is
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
``--sweep`` does the same for the two fusion knobs of ``hybrid`` (the constant
``k`` and the vector weight, four settings), and reads the test halves for the
tune winner, the shipped setting and the textbook setting (k = 60, weight 1)
only. The **gate B** block, printed when ``bm25`` and ``hybrid`` ran, reads the
test halves against acceptance criterion 8: the paired wins and losses of
``hybrid`` against ``bm25`` on hit@5.

Without ``--fusion`` the ``hybrid`` arm and the gate B block run at the two
constants that ``whygraph.mcp.search`` ships (``RRF_K``, ``VECTOR_WEIGHT``):
the script changes neither, and the header line names the setting that ran.

The vector arms
---------------
``vector`` and ``hybrid`` need a vector for every commit and every question.
They run on a temporary copy of ``--db`` whose ``[search]`` is the semantic
mode on ``--embed-provider`` / ``--embed-model``. The copy is embedded by the
real ``sync_embeddings()`` and the questions in batches; the provider's key is
read from its environment variable (``OPENAI_API_KEY`` for ``openai``). The
calls are priced from ``portal/prices.json`` before the first one (commit text
bytes / 4 as tokens, plus the questions) and refused above ``--max-usd``.

``--vectors`` names a cache file outside the repository. The first run saves
every vector row and every question vector to it; a later run loads them into
its copy and sends only what the file lacks, so a rerun on the same database
and questions calls no provider and needs no key. Without a key and without a
complete cache the two arms are skipped with one line, and the other arms run.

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

    # the vector arms and the gate B block (paid on the first run only)
    OPENAI_API_KEY=... uv run python scripts/search_eval.py --db COPY.db \
      --golden GOLDEN.json --baseline BASELINE.json --vectors SCRATCH/vectors.npz \
      --arms like,bm25,vector,hybrid

    # the fusion sweep: tune halves, then winner, shipped and textbook on test
    uv run python scripts/search_eval.py --db COPY.db --golden GOLDEN.json \
      --vectors SCRATCH/vectors.npz --sweep

    # `hybrid` at another fusion setting (k, vector weight), and gate B on it
    uv run python scripts/search_eval.py --db COPY.db --golden GOLDEN.json \
      --vectors SCRATCH/vectors.npz --arms bm25,hybrid --fusion 10,2

Adding an arm
-------------
An arm is a function ``(queries, run) -> {query id: Found}`` in :data:`ARMS`.
:func:`each_question` turns a function of one question into an arm, and
:func:`variant_arm` turns a ranking function into one. The ``chat-query``
variant rewrites the question (a model's own search words): it maps the test
queries first and then calls the same keyword arms.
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

GATE_B_MARGIN = 3
"""Criterion 8: paired wins minus losses of ``hybrid`` against ``bm25`` on
hit@5, over the reworded golden questions plus the low-overlap issues queries
of the test halves."""

GATE_B_GOLDEN_NET_LOSS = 1
"""Criterion 8: the most net losses (lost minus won) on hit@5 over the whole
golden test half."""

SWEEP_K = (10, 60)
SWEEP_WEIGHT = (1.0, 2.0)
"""The fusion sweep of plan 75: four settings of ``k`` and the vector weight."""

VECTOR_ARMS = ("vector", "hybrid")
"""The arms that read commit vectors and embed the question."""

EMBED_ENV_VARS: dict[str, str | None] = {
    "openai": "OPENAI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "ollama": None,
}
"""Where the key of each embedding provider is read from; Ollama needs none."""

QUERY_BATCH = 64
"""How many questions one query-embed call of the eval sends."""

EVAL_EMBED_TIMEOUT_SEC = 30.0
"""The timeout of one query-embed call of the eval (not of the search)."""

VECTOR_CACHE_VERSION = 1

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


@dataclass(frozen=True)
class Fusion:
    """The two knobs of the ``hybrid`` arm's reciprocal rank fusion.

    Attributes
    ----------
    k : int
        The constant of the fusion (``whygraph.mcp.search.RRF_K``).
    weight : float
        What a rank in the vector list counts
        (``whygraph.mcp.search.VECTOR_WEIGHT``).
    """

    k: int
    weight: float

    @property
    def label(self) -> str:
        """``k=60 weight=1``."""
        return f"k={self.k} weight={self.weight:g}"


TEXTBOOK_FUSION = Fusion(60, 1.0)
"""The usual setting of reciprocal rank fusion: the sweep's fixed reference
row. It is not what the code ships; :func:`shipped_fusion` reads that."""


def shipped_fusion() -> Fusion:
    """The fusion setting of the code under test, read from its two constants.

    Call it outside :func:`semantic_mode`, which changes the constants for
    the length of a run at another setting.
    """
    from whygraph.mcp import search

    return Fusion(search.RRF_K, search.VECTOR_WEIGHT)


@dataclass(frozen=True)
class EmbedTarget:
    """The embedding model of the vector arms.

    Attributes
    ----------
    provider, model : str
        What ``[search]`` names for the run.
    price_in : float or None
        USD per million input tokens, used only when
        ``portal/prices.json`` has no row for the model.
    """

    provider: str = "openai"
    model: str = "text-embedding-3-small"
    price_in: float | None = None

    @property
    def label(self) -> str:
        return f"{self.provider}:{self.model}"


@dataclass
class VectorState:
    """What :func:`prepare_vectors` leaves for the vector arms.

    Attributes
    ----------
    target : EmbedTarget
        The embedding model.
    space : str
        The space key of the stored vectors.
    queries : dict
        ``{query key: vector}`` for every question of the run
        (:func:`query_key`).
    report : dict
        The counts of the preparation, for the printed line and the JSON.
    """

    target: EmbedTarget
    space: str
    queries: dict
    report: dict


@dataclass
class Run:
    """What an arm may need beyond the queries."""

    db: Path
    baseline: dict[str, Found] | None = None
    vectors: Path | None = None
    max_usd: float = 0.05
    setting: Setting = field(default_factory=Setting)
    embed: EmbedTarget = field(default_factory=EmbedTarget)
    fusion: Fusion | None = None
    """``None``: the constants that ``whygraph.mcp.search`` ships, untouched."""
    semantic: VectorState | None = None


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


def bound_project(db: Path, embed: EmbedTarget | None = None):
    """Bind a project whose WhyGraph database is ``db``, as the portal does.

    The same call shape as ``scripts/eval_tool_choice.py``: the search code
    finds its database through the bound context, never through ``cwd``.
    With ``embed`` the bound ``[search]`` is the semantic mode on that model;
    without it the search is in keyword mode.
    """
    from whygraph.core import Config
    from whygraph.core.config import SearchConfig
    from whygraph.core.context import ProjectContext, use_project

    config = dc_replace(Config.defaults(), whygraph_db=db)
    if embed is not None:
        search = SearchConfig(
            mode="semantic", provider=embed.provider, model=embed.model
        )
        config = dc_replace(config, search=search)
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


# ---- the vector arms (eval only around the real semantic path) ------------
#
# `hybrid` is the semantic mode of the code under test: the real
# `_find_changes_resource` under a bound `[search]` in semantic mode. `vector`
# is the same call with the keyword list ignored, so only the vector ranking
# inside the filters is left. Both run on a temporary copy of the database,
# because the vectors are rows of `commit_embedding` and `--db` is never
# written.
#
# The commits are embedded by the real `sync_embeddings()`. The questions are
# embedded before the arms run, in batches, and the search's own query embed
# (`whygraph.mcp.search._embed_query`) is then answered from those vectors: a
# provider timeout in the middle of an arm would otherwise turn some of its
# rows into the keyword arm's. Everything a provider returned is kept in the
# `--vectors` file, so a second run sends nothing that the file holds.
#
# This path was written without a provider key at hand: the self-test drives
# it with a fake client, and the calls go through the repository's embedding
# port, whose adapters have their own tests.


class VectorArmsSkipped(Refusal):
    """The vector arms cannot run; the other arms of the run still can."""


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


def query_key(target: EmbedTarget, question: str) -> str:
    """The cache key of a question's vector: provider, model and the text sent."""
    from whygraph.mcp import search

    text = search.query_text(question)
    return hashlib.sha256(
        f"{target.provider}\n{target.model}\n{text}".encode()
    ).hexdigest()


def embed_price(target: EmbedTarget) -> float:
    """USD per million input tokens of the embedding model.

    From ``portal/prices.json``; from ``--embed-price-in`` only when the
    table has no row for the model.

    Raises
    ------
    Refusal
        The model has no bundled price and no ``--embed-price-in``.
    """
    from whygraph.portal.prices import NO_OVERRIDES, price_for

    priced = price_for(
        target.provider, target.model, NO_OVERRIDES, custom_endpoint=False
    )
    if priced is not None:
        return float(priced[0].input)
    if target.price_in is not None:
        return target.price_in
    raise Refusal(
        f"{target.label} has no price in portal/prices.json, so the embedding "
        "calls cannot be priced; pass --embed-price-in USD_PER_MILLION. "
        "Nothing was sent"
    )


def embed_estimate(document_bytes: int, query_bytes: int, rate_in: float) -> float:
    """Price the embedding calls in USD, before any is sent.

    Four UTF-8 bytes count as one token; ``rate_in`` is USD per million
    input tokens. An embedding has no output tokens.
    """
    return (document_bytes + query_bytes) / 4 * rate_in / 1e6


def pending_documents(session, space: str, prefix: str) -> tuple[int, int]:
    """The commits that a sync would send now: how many, and their bytes.

    The same rule as the sync's own pick: a default-branch commit whose
    current text hashes to another value than its stored row (or that has no
    row), unless the text is empty. ``_text_hash`` is the sync's private
    hash, used on purpose so that the estimate and the sync agree.
    """
    from sqlmodel import col, select

    from whygraph.analyze import embeddings
    from whygraph.db.models import Commit, CommitEmbedding

    stored = dict(
        session.exec(
            select(CommitEmbedding.sha, CommitEmbedding.text_hash).where(
                col(CommitEmbedding.model) == space
            )
        ).all()
    )
    linked = embeddings.linked_pr_titles(session)
    count = size = 0
    commits = session.exec(select(Commit).where(col(Commit.on_default_branch) == 1))
    for commit in commits:
        text = embeddings.embed_text(session, commit, linked=linked)
        sent = prefix + text
        if not text or stored.get(commit.sha) == embeddings._text_hash(space, sent):
            continue
        count += 1
        size += len(sent.encode("utf-8"))
    return count, size


def read_vector_cache(path: Path, space: str) -> dict:
    """Load the ``--vectors`` file, or start an empty cache.

    Returns
    -------
    dict
        ``rows``: a list of ``(sha, text_hash, status, dims, vector)`` with
        ``vector`` ``None`` for a rejected row; ``queries``: ``{query key:
        vector}``.

    Raises
    ------
    Refusal
        The file is unreadable, or it was written for another vector space.
    """
    import numpy as np

    empty = {"rows": [], "queries": {}}
    if not path.exists():
        return empty
    try:
        with np.load(path, allow_pickle=False) as stored:
            meta = json.loads(str(stored["meta"]))
            arrays = {name: stored[name] for name in stored.files if name != "meta"}
    except (OSError, ValueError, KeyError) as exc:
        raise Refusal(f"cannot read --vectors {path}: {exc}") from exc
    if meta.get("version") != VECTOR_CACHE_VERSION or meta.get("space") != space:
        raise Refusal(
            f"--vectors {path} was written for another embedding model "
            f"({meta.get('space')}); pass a new file"
        )
    rows = [
        (
            str(sha),
            str(text_hash),
            str(status),
            int(dims),
            vector[: int(dims)].astype("<f4") if int(dims) else None,
        )
        for sha, text_hash, status, dims, vector in zip(
            arrays["row_sha"],
            arrays["row_hash"],
            arrays["row_status"],
            arrays["row_dims"],
            arrays["row_vectors"],
            strict=True,
        )
    ]
    queries = {
        str(key): vector.astype("<f4")
        for key, vector in zip(
            arrays["query_key"], arrays["query_vectors"], strict=True
        )
    }
    return {"rows": rows, "queries": queries}


def write_vector_cache(path: Path, space: str, rows: list, queries: dict) -> None:
    """Write the cache through a rename, so a stopped run leaves a whole file.

    ``rows`` and ``queries`` have the shapes of :func:`read_vector_cache`.
    """
    import numpy as np

    width = max(
        [dims for _sha, _hash, _status, dims, _vector in rows]
        + [len(vector) for vector in queries.values()]
        + [1]
    )
    matrix = np.zeros((len(rows), width), dtype="<f4")
    for at, (_sha, _hash, _status, dims, vector) in enumerate(rows):
        if vector is not None:
            matrix[at, :dims] = vector
    keys = sorted(queries)
    asked = np.zeros((len(keys), width), dtype="<f4")
    for at, key in enumerate(keys):
        asked[at, : len(queries[key])] = queries[key]
    scratch = path.with_name(path.name + ".tmp")
    with scratch.open("wb") as handle:
        np.savez(
            handle,
            meta=np.array(
                json.dumps({"version": VECTOR_CACHE_VERSION, "space": space})
            ),
            row_sha=np.array([row[0] for row in rows], dtype=str),
            row_hash=np.array([row[1] for row in rows], dtype=str),
            row_status=np.array([row[2] for row in rows], dtype=str),
            row_dims=np.array([row[3] for row in rows], dtype=np.int32),
            row_vectors=matrix,
            query_key=np.array(keys, dtype=str),
            query_vectors=asked,
        )
    scratch.replace(path)


class _CountingClient:
    """An embedding client that counts the provider calls of the eval."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.provider = inner.provider
        self.model = inner.model
        self.calls = 0

    def embed(self, texts, *, purpose, timeout=None, max_retries=None):
        self.calls += 1
        return self.inner.embed(
            texts, purpose=purpose, timeout=timeout, max_retries=max_retries
        )


class _CachedQueries:
    """Answers the search's query embed from the prepared vectors; no network."""

    def __init__(self, state: VectorState) -> None:
        self.state = state
        self.provider = state.target.provider
        self.model = state.target.model

    def embed(self, texts, *, purpose, timeout=None, max_retries=None):
        import numpy as np

        from whygraph.services.llm.embedding import EmbeddingResponse

        vectors = []
        for text in texts:
            vector = self.state.queries.get(query_key(self.state.target, text))
            if vector is None:
                raise Refusal(
                    "a question has no prepared vector; the vector arms embed "
                    "every question before they run"
                )
            vectors.append(vector)
        return EmbeddingResponse(
            vectors=np.asarray(vectors, dtype=np.float32), model=self.model
        )


def _stored_rows(session, space: str) -> list:
    """Every row of ``space`` in the copy, in the cache's row shape."""
    import numpy as np
    from sqlmodel import col, select

    from whygraph.db.models import CommitEmbedding

    rows = session.exec(
        select(
            CommitEmbedding.sha,
            CommitEmbedding.text_hash,
            CommitEmbedding.status,
            CommitEmbedding.dims,
            CommitEmbedding.vector,
        )
        .where(col(CommitEmbedding.model) == space)
        .order_by(col(CommitEmbedding.sha))
    ).all()
    return [
        (
            sha,
            text_hash,
            status,
            dims if blob else 0,
            np.frombuffer(blob, dtype="<f4") if blob else None,
        )
        for sha, text_hash, status, dims, blob in rows
    ]


def prepare_vectors(
    run: Run,
    queries: list[Query],
    environ: Mapping[str, str],
    make_client: Callable[[object], object] | None = None,
) -> VectorState:
    """Give the temporary copy its vectors and embed the questions.

    In order: load the ``--vectors`` cache into the copy's
    ``commit_embedding``; count what is still missing (the commits a sync
    would send, the questions with no cached vector); price that and refuse
    above ``--max-usd``; run the real ``sync_embeddings()`` and embed the
    missing questions; write the cache. With a complete cache nothing is
    sent and no key is needed.

    Parameters
    ----------
    run : Run
        ``run.db`` must be the temporary copy, never ``--db`` itself.
    queries : list of Query
        Every query that a vector arm will be asked.
    environ : mapping
        Where the provider's key is looked for (``os.environ``).
    make_client : callable, optional
        ``(config) -> embedding client``; the repository's
        ``make_embedding_client`` by default. The self-test passes a fake.

    Returns
    -------
    VectorState
        What the vector arms read.

    Raises
    ------
    VectorArmsSkipped
        ``--vectors`` was not given, or a call is needed and the provider's
        key is not in the environment.
    Refusal
        The cache belongs to another model, the model has no price, the
        estimate is above ``--max-usd``, or a provider call failed.
    """
    import numpy as np
    from sqlmodel import select

    from whygraph.analyze import embeddings
    from whygraph.core import get_config
    from whygraph.db import get_session
    from whygraph.db.models import Commit, CommitEmbedding
    from whygraph.mcp import search
    from whygraph.services.llm import LlmError
    from whygraph.services.llm.embedding import (
        embedding_prefix,
        make_embedding_client,
    )

    target = run.embed
    if run.vectors is None:
        raise VectorArmsSkipped(
            "--vectors was not given: pass the cache file of the vector arms"
        )
    build = make_client or make_embedding_client
    with bound_project(run.db, target):
        config = get_config()
        try:
            space = embeddings.space_key(config)
        except LlmError as exc:
            raise Refusal(f"--embed-provider / --embed-model: {exc}") from exc
        cache = read_vector_cache(run.vectors, space)
        with get_session() as session:
            known = set(session.exec(select(Commit.sha)).all())
            for sha, text_hash, status, dims, vector in cache["rows"]:
                if sha in known:
                    session.merge(
                        CommitEmbedding(
                            sha=sha,
                            model=space,
                            dims=dims,
                            text_hash=text_hash,
                            vector=None if vector is None else vector.tobytes(),
                            status=status,
                            embedded_at="2026-01-01T00:00:00+00:00",
                        )
                    )
        prefix = embedding_prefix(target.provider, target.model, "document")
        with get_session() as session:
            documents, document_bytes = pending_documents(session, space, prefix)
        texts = {
            query_key(target, query.question): search.query_text(query.question)
            for query in queries
        }
        todo = {key: text for key, text in texts.items() if key not in cache["queries"]}
        report = {
            "space": space,
            "rows_cached": len(cache["rows"]),
            "rows_embedded": 0,
            "queries_cached": len(texts) - len(todo),
            "queries_embedded": 0,
            "provider_calls": 0,
            "estimate_usd": 0.0,
        }
        if documents or todo:
            query_bytes = sum(len(text.encode("utf-8")) for text in todo.values())
            env_var = EMBED_ENV_VARS.get(target.provider)
            if env_var is not None and not environ.get(env_var, "").strip():
                try:
                    cost = embed_estimate(
                        document_bytes, query_bytes, embed_price(target)
                    )
                    priced = f", priced at ${cost:.4f}"
                except Refusal:
                    priced = ""
                raise VectorArmsSkipped(
                    f"{env_var} is not set, and --vectors {run.vectors} lacks "
                    f"{documents} commit vector(s) and {len(todo)} question "
                    f"vector(s){priced}"
                )
            estimate = embed_estimate(document_bytes, query_bytes, embed_price(target))
            refuse_over_budget(estimate, run.max_usd)
            client = _CountingClient(build(config))
            if documents:
                real = embeddings.make_embedding_client
                embeddings.make_embedding_client = lambda config=None, **_: client
                try:
                    synced = embeddings.sync_embeddings()
                finally:
                    embeddings.make_embedding_client = real
                if synced.stop is not None or synced.error not in (
                    None,
                    embeddings.ERROR_INPUT_REJECTED,
                ):
                    raise Refusal(
                        "the embedding sync of the copy stopped: "
                        f"{synced.stop or synced.error}; the vector arms did not run"
                    )
                report["rows_embedded"] = synced.embedded
                with get_session() as session:
                    write_vector_cache(
                        run.vectors,
                        space,
                        _stored_rows(session, space),
                        cache["queries"],
                    )
            keys = sorted(todo)
            for start in range(0, len(keys), QUERY_BATCH):
                batch = keys[start : start + QUERY_BATCH]
                try:
                    response = client.embed(
                        [todo[key] for key in batch],
                        purpose="query",
                        timeout=EVAL_EMBED_TIMEOUT_SEC,
                    )
                except LlmError as exc:
                    raise Refusal(f"a question embed failed: {exc}") from exc
                for key, vector in zip(batch, response.vectors, strict=True):
                    cache["queries"][key] = np.asarray(vector, dtype="<f4")
            with get_session() as session:
                write_vector_cache(
                    run.vectors, space, _stored_rows(session, space), cache["queries"]
                )
            report.update(
                queries_embedded=len(todo),
                provider_calls=client.calls,
                estimate_usd=estimate,
            )
        with get_session() as session:
            embedded, failed, total = embeddings.coverage(session, space)
        report["coverage"] = {"embedded": embedded, "failed": failed, "total": total}
    return VectorState(
        target=target,
        space=space,
        queries={key: cache["queries"][key] for key in texts},
        report=report,
    )


def print_vectors(report: dict) -> None:
    """One line: where the vectors came from and what the run sent."""
    cover = report["coverage"]
    print(
        f"vectors: space {report['space']}; {cover['embedded']} of "
        f"{cover['total']} default-branch commits have a vector "
        f"({cover['failed']} refused); {report['rows_cached']} row(s) from the "
        f"cache, {report['rows_embedded']} embedded now; "
        f"{report['queries_cached']} question vector(s) from the cache, "
        f"{report['queries_embedded']} embedded now; "
        f"{report['provider_calls']} provider call(s), priced at "
        f"${report['estimate_usd']:.4f} before the first"
    )


@contextlib.contextmanager
def semantic_mode(run: Run):
    """Run the real resource in semantic mode on the prepared vectors.

    For its duration: the bound ``[search]`` is semantic on the run's model;
    the search's query embed is answered from the prepared vectors; the two
    fusion constants of ``whygraph.mcp.search`` are the run's
    :class:`Fusion`, or stay as shipped when the run names none; and a search
    that falls back to keyword mode ends the run, because its rows would be
    the keyword arm's. Everything is put back afterwards.

    Raises
    ------
    Refusal
        The vectors were not prepared, or a search fell back.
    """
    from whygraph.mcp import resources, search

    state = run.semantic
    if state is None:
        raise Refusal(
            "the `vector` and `hybrid` arms need the prepared vectors: pass "
            "--vectors (and the provider's key for what the file lacks)"
        )
    real_client, real_ranked = search.make_embedding_client, resources.semantic_ranked
    real_fusion = (search.RRF_K, search.VECTOR_WEIGHT)

    def checked(*args, **kwargs):
        result = real_ranked(*args, **kwargs)
        if result.mode != search.MODE_SEMANTIC:
            raise Refusal(
                f"a vector arm fell back to keyword mode ({result.fallback}); "
                "its numbers would not be the arm's"
            )
        return result

    search.make_embedding_client = lambda config=None, **_: _CachedQueries(state)
    resources.semantic_ranked = checked
    if run.fusion is not None:
        search.RRF_K, search.VECTOR_WEIGHT = run.fusion.k, run.fusion.weight
    try:
        with bound_project(run.db, state.target):
            yield
    finally:
        search.make_embedding_client = real_client
        resources.semantic_ranked = real_ranked
        search.RRF_K, search.VECTOR_WEIGHT = real_fusion


def no_keywords(session, parsed, conditions, *, want, pr_title_shas=frozenset()):
    """The ``vector`` arm's keyword list: empty, so only the vectors rank."""
    from whygraph.mcp import search

    return search.KeywordResult()


def arm_hybrid(queries: list[Query], run: Run) -> dict[str, Found]:
    """The semantic mode of the code under test.

    At the fusion constants that the code ships, unless the run names
    another setting (``--fusion``, the sweep).
    """
    with semantic_mode(run):
        return each_question(search_resource)(queries, run)


def arm_vector(queries: list[Query], run: Run) -> dict[str, Found]:
    """The vector ranking alone, inside the filters (eval only).

    The real semantic path with an empty keyword list: every row is one of
    the nearest commits, in the order of the vectors.
    """
    with semantic_mode(run), ranking(no_keywords):
        return each_question(search_resource)(queries, run)


ARMS: dict[str, Arm] = {
    "like": arm_like,
    "bm25": arm_bm25,
    "bm25_safe": variant_arm(ranked_safe),
    "bm25-or": variant_arm(ranked_or),
    "vector": arm_vector,
    "hybrid": arm_hybrid,
}
"""The arms that exist: ``like`` (frozen baseline), ``bm25`` (live code), the
two eval-only tier orders, ``vector`` (eval only) and ``hybrid`` (the live
semantic mode)."""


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
    default: object = DEFAULT_SETTING,
) -> list[dict]:
    """Measure settings on one half of the sets; no other query is searched.

    ``default`` is the setting that comes first on an exact tie (the fusion
    sweep passes its own).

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
            lines[at]["setting"] != default,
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
        ``arms``: for each other keyword arm the six counts, the result of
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
        # Criterion 1 is about keyword mode; gate B judges the vector arms.
        if arm == "like" or arm in VECTOR_ARMS:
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


# ---- the fusion sweep -----------------------------------------------------


def fusion_settings() -> list[Fusion]:
    """The four settings of the sweep, in a fixed order."""
    return [Fusion(k, weight) for k in SWEEP_K for weight in SWEEP_WEIGHT]


def fusion_arm(setting: Fusion) -> Arm:
    """The ``hybrid`` arm at one fusion setting."""

    def arm(queries: list[Query], run: Run) -> dict[str, Found]:
        return arm_hybrid(queries, dc_replace(run, fusion=setting))

    return arm


def parse_fusion(text: str | None) -> Fusion | None:
    """``K,WEIGHT`` as a fusion setting; ``None`` (as shipped) without a text."""
    if text is None:
        return None
    try:
        k_text, weight_text = text.split(",")
        setting = Fusion(int(k_text), float(weight_text))
    except ValueError as exc:
        raise Refusal(f"--fusion {text!r}: pass two numbers, k,weight") from exc
    if setting.k <= 0 or setting.weight <= 0:
        raise Refusal(f"--fusion {text!r}: both numbers must be above zero")
    return setting


def _fusion_marks(setting: Fusion, roles: dict[str, Fusion]) -> str:
    """``  <- shipped, textbook`` for the roles that ``setting`` holds."""
    names = [name for name, held in roles.items() if held == setting]
    return f"  <- {', '.join(names)}" if names else ""


def print_sweep(
    lines: list[dict], split: str, roles: dict[str, Fusion], ranked: bool = True
) -> None:
    """Print one line for each fusion setting: hit@5 and MRR by set and pooled.

    ``roles`` names the settings to mark (``shipped``, ``textbook``, and
    ``tune winner`` in the test table).
    """
    names = list(lines[0]["numbers"])
    heads = "  ".join(f"{f'{name}-{split} hit@5':<17}  {'MRR':>5}" for name in names)
    print(f"{'rank':>4}  {'k':>3}  {'weight':>6}  {heads}")
    for place, line in enumerate(lines, start=1):
        setting = line["setting"]
        print(
            f"{place if ranked else '-':>4}  {setting.k:>3}  {setting.weight:>6g}  "
            f"{_grid_cells(line['numbers'], names)}{_fusion_marks(setting, roles)}"
        )


def run_sweep(
    sets: dict[str, list[Query]],
    run: Run,
    arm_for: Callable[[Fusion], Arm] = fusion_arm,
    shipped: Fusion | None = None,
) -> dict:
    """The sweep: every setting on the tune halves, up to three on the test halves.

    The tune halves are searched at the four settings of the sweep, and at the
    shipped setting when it is not one of them. The test halves are searched
    only after the winner is chosen, for the tune winner, the shipped setting
    (the two constants of ``whygraph.mcp.search``; ``shipped`` overrides the
    read, for the self-test) and the textbook setting, which is the fixed
    reference row. Two rows when two of the three are the same setting. No
    other setting reads a test query. Each setting changes the two constants
    for its own run (:func:`semantic_mode`), which puts them back.
    """
    shipped = shipped_fusion() if shipped is None else shipped
    roles = {"shipped": shipped, "textbook": TEXTBOOK_FUSION}
    settings = fusion_settings()
    if shipped not in settings:
        settings.append(shipped)
    # On an exact tie the shipped setting comes first: a tie is no reason
    # to change it.
    tune = grid_measure(sets, run, settings, "tune", arm_for, default=shipped)
    sizes = ", ".join(f"{name} {row['n']}" for name, row in tune[0]["numbers"].items())
    print(
        f"\n== sweep: {len(settings)} fusion settings on the tune halves ({sizes}) =="
    )
    print("sorted by pooled hit@5, then pooled MRR")
    print_sweep(tune, "tune", roles)
    winner = tune[0]["setting"]
    rank_of = {line["setting"]: at for at, line in enumerate(tune, 1)}
    print(
        f"\ntune winner: {winner.label}; the shipped setting ({shipped.label}) "
        f"is at rank {rank_of[shipped]} of {len(tune)}; the textbook setting "
        f"({TEXTBOOK_FUSION.label}) is at rank {rank_of[TEXTBOOK_FUSION]}"
    )
    report = {
        "tune": _grid_json(tune),
        "winner": asdict(winner),
        "shipped": asdict(shipped),
        "shipped_rank": rank_of[shipped],
        "textbook_rank": rank_of[TEXTBOOK_FUSION],
    }
    chosen = list(dict.fromkeys([winner, shipped, TEXTBOOK_FUSION]))
    test = grid_measure(sets, run, chosen, "test", arm_for, default=shipped)
    by_setting = {line["setting"]: line["numbers"] for line in test}
    print(
        "\n== sweep: the test halves; the tune winner, the shipped setting and "
        "the textbook setting only =="
    )
    print_sweep(
        [{"setting": s, "numbers": by_setting[s]} for s in chosen],
        "test",
        {"tune winner": winner, **roles},
        ranked=False,
    )
    report["test"] = _grid_json(test)
    if winner == shipped:
        print("the tune winner is the shipped setting: nothing to change")
        report["winner_is_better"] = False
    else:
        better = grid_verdict(by_setting[winner], by_setting[shipped])
        report["winner_is_better"] = better
        print(
            f"on the test halves the winner is "
            f"{'better than' if better else 'NOT better than'} the shipped "
            "setting (hit@5 not lower on any set and higher on one; or equal "
            "hit@5 and a higher MRR on every set)"
        )
    return report


# ---- gate B ---------------------------------------------------------------


def sign_test(won: int, lost: int) -> float:
    """The exact two-sided sign-test p-value of ``won`` against ``lost``.

    Under the null hypothesis a query that differs is a win or a loss with
    equal chance, so the smaller count follows a binomial of ``won + lost``
    trials at one half. Ties (both, neither) are left out. ``1.0`` when no
    query differs.
    """
    trials = won + lost
    if trials == 0:
        return 1.0
    tail = sum(math.comb(trials, hits) for hits in range(min(won, lost) + 1))
    return min(1.0, 2 * tail / 2**trials)


def criterion_8(*, won: int, lost: int, golden_won: int, golden_lost: int) -> dict:
    """Acceptance criterion 8 of plan 75 from four counts of the test halves.

    Parameters
    ----------
    won, lost : int
        Queries that only ``hybrid``, or only ``bm25``, answers in the first
        five rows, over the reworded golden questions plus the low-overlap
        issues queries.
    golden_won, golden_lost : int
        The same two counts over the whole golden test half.

    Returns
    -------
    dict
        ``difference`` (won minus lost), ``golden_net_loss`` (lost minus won
        on the golden test half), ``p_value`` (:func:`sign_test`, for
        information), the checks ``ok_margin`` and ``ok_golden``, and
        ``meets`` (both).
    """
    difference = won - lost
    net_loss = golden_lost - golden_won
    checks = {
        "ok_margin": difference >= GATE_B_MARGIN,
        "ok_golden": net_loss <= GATE_B_GOLDEN_NET_LOSS,
    }
    return {
        "difference": difference,
        "golden_net_loss": net_loss,
        "p_value": sign_test(won, lost),
        **checks,
        "meets": all(checks.values()),
    }


GATE_B_GROUPS = (
    ("golden", "subject/test"),
    ("golden", "reworded/test"),
    ("golden", "undescribed/test"),
    ("golden", "test"),
    ("issues", "low-overlap/test"),
    ("issues", "test"),
)
"""The groups of the gate B block's table: per type, test halves only."""


def gate_b(report_sets: dict, arm: str = "hybrid", base: str = "bm25") -> dict | None:
    """The gate B numbers of ``arm`` against ``base``, test halves only.

    Parameters
    ----------
    report_sets : dict
        ``{set name: evaluate(...)}`` with the sets ``golden`` and ``issues``
        and both arms.
    arm, base : str
        The arm that is read and the arm it is paired against.

    Returns
    -------
    dict or None
        ``None`` when a set, an arm or a test half is missing. Otherwise the
        four counts of :func:`criterion_8`, its result, and ``groups``: for
        each group of :data:`GATE_B_GROUPS` that has a query, its size, both
        arms' hit@5 and the paired won and lost.
    """
    golden, issues = report_sets.get("golden"), report_sets.get("issues")
    if golden is None or issues is None:
        return None
    try:
        pairs = {
            "golden": golden["paired"][arm][base],
            "issues": issues["paired"][arm][base],
        }
    except KeyError:
        return None
    if "test" not in pairs["golden"] or "test" not in pairs["issues"]:
        return None
    summaries = {"golden": golden["summary"], "issues": issues["summary"]}
    groups_: dict[str, dict] = {}
    for set_name, group in GATE_B_GROUPS:
        if group not in pairs[set_name]:
            continue
        hit5 = pairs[set_name][group]["hit5"]
        groups_[f"{set_name} {group}"] = {
            "n": summaries[set_name][arm][group]["n"],
            base: summaries[set_name][base][group]["hit5"],
            arm: summaries[set_name][arm][group]["hit5"],
            "won": hit5["won"],
            "lost": hit5["lost"],
        }
    nothing = {"won": 0, "lost": 0}
    reworded = groups_.get("golden reworded/test", nothing)
    low = groups_.get("issues low-overlap/test", nothing)
    whole = groups_["golden test"]
    counts = {
        "won": reworded["won"] + low["won"],
        "lost": reworded["lost"] + low["lost"],
        "golden_won": whole["won"],
        "golden_lost": whole["lost"],
    }
    return {
        "arm": arm,
        "base": base,
        **counts,
        **criterion_8(**counts),
        "groups": groups_,
    }


def print_gate_b(gate: dict, fusion: Fusion, fusion_from: str) -> None:
    """Print the gate B block: the table by type, the two sums, the verdict.

    ``fusion`` is the setting that the arm ran at and ``fusion_from`` where
    it came from (the shipped constants, or ``--fusion``).
    """
    arm, base = gate["arm"], gate["base"]
    print("\n== gate B: criterion 8, the test halves only ==")
    print(
        f"criterion 8: `{arm}` against `{base}` on hit@5: won minus lost at "
        f"least +{GATE_B_MARGIN} over the reworded golden questions plus the "
        f"low-overlap issues queries; at most {GATE_B_GOLDEN_NET_LOSS} net "
        f"loss over the golden test half. `{arm}` fusion: {fusion.label} "
        f"({fusion_from})"
    )
    width = max(len(name) for name in gate["groups"])
    print(
        f"{'group':<{width}}  {'n':>4}  {f'{base} hit@5':>12}  "
        f"{f'{arm} hit@5':>12}  {'won':>4}  {'lost':>4}"
    )
    for name, row in gate["groups"].items():
        print(
            f"{name:<{width}}  {row['n']:>4}  {row[base]:>12}  {row[arm]:>12}  "
            f"{row['won']:>4}  {row['lost']:>4}"
        )
    print(
        f"reworded golden + low-overlap issues: won {gate['won']}, lost "
        f"{gate['lost']}, difference {gate['difference']:+d} (the gate needs "
        f"+{GATE_B_MARGIN} or more); exact two-sided sign test p = "
        f"{gate['p_value']:.4f} (for information)"
    )
    print(
        f"golden test half: won {gate['golden_won']}, lost {gate['golden_lost']}, "
        f"net loss {gate['golden_net_loss']} (the gate allows at most "
        f"{GATE_B_GOLDEN_NET_LOSS})"
    )
    labels = {"ok_margin": "won minus lost", "ok_golden": "golden net loss"}
    missed = [label for key, label in labels.items() if not gate[key]]
    verdict = "MET" if gate["meets"] else f"NOT MET ({', '.join(missed)})"
    print(f"gate B: {verdict}")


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
def live_copy(db: Path, always_copy: bool = False):
    """Give the live arms a database at the current schema.

    The ranked search reads ``commit_fts``. A frozen database from before that
    table is never upgraded in place: when the schema is not at head, the file
    is copied with SQLite's backup API (read-only source) into a temporary
    directory, the copy is upgraded, and it is deleted afterwards.
    ``always_copy`` makes the copy even at head: the vector arms write
    ``commit_embedding``, and ``--db`` is never written.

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
    if current == head and not always_copy:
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
        how = (
            "a temporary copy (already at head)"
            if current == head
            else f"a temporary copy upgraded to head ({current} -> {head})"
        )
        try:
            yield copy, how
        finally:
            dispose_engine(copy)


def run_sets(sets: dict[str, list[Query]], arms: list[str], run: Run) -> dict:
    """Run every arm on every set under the bound project."""
    with bound_project(run.db):
        return {
            set_name: {arm: ARMS[arm](queries, run) for arm in arms}
            for set_name, queries in sets.items()
        }


def run_eval(
    args: argparse.Namespace,
    *,
    environ: Mapping[str, str] | None = None,
    make_embed_client: Callable[[object], object] | None = None,
) -> int:
    """The normal mode: build the sets, run the arms, print the tables.

    ``environ`` (``os.environ`` by default) is where the embedding provider's
    key is looked for, and ``make_embed_client`` builds the embedding client
    of the vector arms; the self-test passes both, so it never reaches a
    provider.
    """
    environ = os.environ if environ is None else environ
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
    if args.sweep and (
        args.grid or args.arms or args.weights or args.no_prefix or args.fusion
    ):
        raise Refusal(
            "--sweep runs the `hybrid` arm at its own fusion settings: pass it "
            "without --grid, --arms, --weights, --no-prefix and --fusion"
        )
    arms = parse_arms(
        args.arms or ("like,bm25" if args.baseline is not None else "bm25")
    )
    setting = Setting(parse_weights(args.weights), not args.no_prefix)
    fusion = parse_fusion(args.fusion)
    # What `hybrid` runs at, for the header, the gate B block and the JSON:
    # the code's own constants unless --fusion names another setting.
    ran_fusion = fusion if fusion is not None else shipped_fusion()
    fusion_from = "--fusion" if fusion is not None else "the shipped constants"
    embed = EmbedTarget(args.embed_provider, args.embed_model, args.embed_price_in)
    if embed.provider not in EMBED_ENV_VARS:
        raise Refusal(
            f"--embed-provider {embed.provider!r} is not an embedding provider; "
            f"available: {', '.join(EMBED_ENV_VARS)}"
        )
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

    run = Run(
        db=db,
        vectors=args.vectors,
        max_usd=args.max_usd,
        setting=setting,
        embed=embed,
        fusion=fusion,
    )
    every = [query for queries in sets.values() for query in queries]
    described = (
        f"database: {stamp['commits']} commits, {len(on_default)} on the default "
        f"branch, newest {stamp['newest_authored_at']}"
    )
    if args.grid:
        with live_copy(db) as (live_db, how):
            run.db = live_db
            print(f"{described}; the grid ran on {how}")
            report = {"database": stamp, "grid": run_grid(sets, run)}
    elif args.sweep:
        with live_copy(db, always_copy=True) as (live_db, how):
            run.db = live_db
            run.semantic = prepare_vectors(run, every, environ, make_embed_client)
            print(f"{described}; the sweep ran on {how}")
            print_vectors(run.semantic.report)
            report = {
                "database": stamp,
                "vectors": run.semantic.report,
                "sweep": run_sweep(sets, run),
            }
    else:
        if args.baseline is not None:
            run.baseline = read_baseline(args.baseline, stamp, every)
        live = [arm for arm in arms if arm != "like"]
        chat = None
        vectors_skipped = None
        if live:
            wanted = [arm for arm in arms if arm in VECTOR_ARMS]
            with live_copy(db, always_copy=bool(wanted)) as (live_db, how):
                run.db = live_db
                if wanted:
                    try:
                        run.semantic = prepare_vectors(
                            run, every, environ, make_embed_client
                        )
                    except VectorArmsSkipped as exc:
                        vectors_skipped = str(exc)
                        arms = [arm for arm in arms if arm not in VECTOR_ARMS]
                        live = [arm for arm in live if arm not in VECTOR_ARMS]
                        if not arms:
                            raise Refusal(
                                f"the vector arms cannot run ({exc}) and no "
                                "other arm was asked for"
                            ) from exc
                results = run_sets(sets, arms, run)
                # The model's own words are new texts with no prepared vector,
                # so the variant is scored in the keyword arms only.
                worded = [arm for arm in live if arm not in VECTOR_ARMS]
                if skip_chat is None and worded:
                    target = ChatTarget(
                        args.chat_provider, args.chat_model, args.chat_cache
                    )
                    chat = chat_query_variant(sets, worded, run, results, target)
                elif not worded:
                    skip_chat = skip_chat or "no keyword arm ran"
        else:
            how = "no live arm"
            results = run_sets(sets, arms, run)
            skip_chat = skip_chat or "no live arm ran"

        like_from = "the frozen baseline" if "like" in arms else "-"
        print(
            f"{described}; `like` from {like_from}; live arms ran on {how}; "
            f"`bm25` setting: {setting.label}; `hybrid` fusion: "
            f"{ran_fusion.label} ({fusion_from})"
        )
        if vectors_skipped is not None:
            print(f"vector arms: skipped ({vectors_skipped})")
        if run.semantic is not None:
            print_vectors(run.semantic.report)
        if chat is None:
            print(f"chat-query: skipped ({skip_chat})")
        report = {
            "database": stamp,
            "arms": arms,
            "setting": asdict(setting),
            "fusion": {**asdict(ran_fusion), "from": fusion_from},
            "sets": {},
        }
        if run.semantic is not None:
            report["vectors"] = run.semantic.report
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
        if "bm25" in arms and "hybrid" in arms:
            gate = gate_b(report["sets"])
            if gate is None:
                print("\ngate B: not read (it needs --golden and both test halves)")
            else:
                print_gate_b(gate, ran_fusion, fusion_from)
                report["gate_b"] = gate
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


class _FakeEmbedClient:
    """Stands in for an embedding provider: the fixture's vectors, calls counted.

    A commit's text starts with its subject, which names its vector; a
    question's text names its own. Any other text gets the fixture's
    ``other`` vector of its kind.
    """

    provider = "openai"
    model = "text-embedding-3-small"

    def __init__(self, fixture: dict) -> None:
        vectors = fixture["vectors"]
        self.documents = {
            row["subject"]: vectors["commits"].get(row["key"], vectors["other_commit"])
            for row in fixture["commits"]
        }
        self.questions = {
            " ".join(entry["question"].split()): vectors["questions"][entry["id"]]
            for entry in fixture["questions"]
            if entry["id"] in vectors["questions"]
        }
        self.other_question = vectors["other_question"]
        self.calls: list[tuple[str, int]] = []

    def embed(self, texts, *, purpose, timeout=None, max_retries=None):
        import numpy as np

        from whygraph.services.llm.embedding import EmbeddingResponse

        self.calls.append((purpose, len(texts)))
        if purpose == "document":
            rows = [self.documents[text.split("\n", 1)[0]] for text in texts]
        else:
            rows = [self.questions.get(text, self.other_question) for text in texts]
        matrix = np.asarray(rows, dtype=np.float32)
        matrix /= np.linalg.norm(matrix, axis=1, keepdims=True)
        return EmbeddingResponse(vectors=matrix, model=self.model)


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


def _self_test_vectors(check: _Checks, fixture: dict, ctx: dict) -> None:
    """The checks of the vector arms, the cache, the sweep and gate B."""
    from whygraph.mcp import resources, search

    db, folder, sets, run = ctx["db"], ctx["folder"], ctx["sets"], ctx["run"]
    key_of = {_fixture_sha(row["key"]): row["key"] for row in fixture["commits"]}
    every = [query for queries in sets.values() for query in queries]
    keyed = {"OPENAI_API_KEY": "self-test"}
    cache = folder / "vectors.npz"
    real_client, real_ranked = search.make_embedding_client, resources.semantic_ranked

    def no_client(_config):
        raise SystemExit("self-test FAILED: an embedding client was built")

    # The numbers, on values known by hand.
    shipped = shipped_fusion()
    check.equal(
        "the shipped fusion is read from the code",
        (shipped.k, shipped.weight),
        (search.RRF_K, search.VECTOR_WEIGHT),
    )
    check.equal("the textbook fusion", TEXTBOOK_FUSION, Fusion(60, 1.0))
    check.equal("no --fusion names no setting", parse_fusion(None), None)
    check.equal("a run names no setting", Run(db=db).fusion, None)
    check.equal("parse_fusion", parse_fusion("10,2"), Fusion(10, 2.0))
    check.refused("one fusion number", lambda: parse_fusion("10"))
    check.refused("a zero fusion weight", lambda: parse_fusion("10,0"))
    check.equal(
        "fusion settings",
        fusion_settings(),
        [Fusion(10, 1.0), Fusion(10, 2.0), Fusion(60, 1.0), Fusion(60, 2.0)],
    )
    check.equal("embed estimate", embed_estimate(3_000_000, 1_000_000, 0.02), 0.02)
    for won, lost, want in ((5, 0, 0.0625), (0, 5, 0.0625), (3, 1, 0.625)):
        check.equal(f"sign test {won}-{lost}", sign_test(won, lost), want)
    check.equal("sign test 8-2", sign_test(8, 2), 0.109375)
    check.equal("sign test 4-4", sign_test(4, 4), 1.0)
    check.equal("sign test 0-0", sign_test(0, 0), 1.0)
    limits = {"won": 4, "lost": 1, "golden_won": 0, "golden_lost": 1}
    met = criterion_8(**limits)
    check.equal(
        "criterion 8 at its limits",
        (met["difference"], met["golden_net_loss"], met["p_value"], met["meets"]),
        (3, 1, 0.375, True),
    )
    for key, value, part in (("won", 3, "ok_margin"), ("golden_lost", 2, "ok_golden")):
        missed = criterion_8(**{**limits, key: value})
        check.equal(
            f"criterion 8 with {key} = {value}",
            (
                missed["meets"],
                [name for name in ("ok_margin", "ok_golden") if not missed[name]],
            ),
            (False, [part]),
        )

    with live_copy(db, always_copy=True) as (copy, how):
        check.equal(
            "a copy at head",
            (copy != db, how),
            (True, "a temporary copy (already at head)"),
        )
        first = dc_replace(run, db=copy, vectors=cache)

        # Every refusal comes before a client exists.
        check.refused(
            "a vector arm without vectors",
            lambda: arm_hybrid(sets["golden"][:1], first),
        )
        check.refused(
            "no --vectors",
            lambda: prepare_vectors(
                dc_replace(first, vectors=None), every, keyed, no_client
            ),
        )
        try:
            prepare_vectors(first, every, {}, no_client)
            reason = "no skip"
        except VectorArmsSkipped as exc:
            reason = str(exc)
        check.equal(
            "no key and no cache",
            reason,
            f"OPENAI_API_KEY is not set, and --vectors {cache} lacks 29 commit "
            "vector(s) and 12 question vector(s), priced at $0.0000",
        )
        check.refused(
            "vector arms over budget",
            lambda: prepare_vectors(
                dc_replace(first, max_usd=0.0), every, keyed, no_client
            ),
        )
        unpriced = EmbedTarget("openai", "no-such-model")
        check.refused(
            "an unpriced model",
            lambda: prepare_vectors(
                dc_replace(first, embed=unpriced), every, keyed, no_client
            ),
        )
        check.equal(
            "--embed-price-in for an unpriced model",
            embed_price(dc_replace(unpriced, price_in=0.5)),
            0.5,
        )
        check.equal("no cache after a refusal", cache.exists(), False)

        # The first run: one sync of the copy, one batch of questions.
        fake = _FakeEmbedClient(fixture)
        first.semantic = prepare_vectors(first, every, keyed, lambda _config: fake)
        report = first.semantic.report
        check.equal(
            "first run",
            {key: report[key] for key in report if key != "estimate_usd"},
            {
                "space": "openai|default|text-embedding-3-small",
                "rows_cached": 0,
                "rows_embedded": 29,
                "queries_cached": 0,
                "queries_embedded": 12,
                "provider_calls": 2,
                "coverage": {"embedded": 29, "failed": 0, "total": 29},
            },
        )
        check.equal("first run: calls", fake.calls, [("document", 29), ("query", 12)])
        check.equal(
            "first run: priced before the calls",
            0 < report["estimate_usd"] < 0.001,
            True,
        )
        check.equal("cache written", cache.exists(), True)

        # The two arms on fixed vectors. The fixture's `hybrid` rows are those
        # of the textbook setting, whatever the code ships.
        textbook = dc_replace(first, fusion=TEXTBOOK_FUSION)
        with bound_project(copy):
            for entry in fixture["vector_arms"]:
                probe = Query(
                    "probe", entry["question"], frozenset(), "subject", "tune"
                )
                found = arm_vector([probe], first)["probe"]
                check.equal(
                    f"vector: {entry['question']}",
                    " ".join(key_of[sha] for sha in found.ranked[:4]),
                    entry["vector"],
                )
                with semantic_mode(textbook):
                    rows = _ranked_matches(entry["question"])
                check.equal(
                    f"hybrid: {entry['question']}",
                    " ".join(f"{key_of[sha]}:{match}" for sha, match in rows[:5]),
                    entry["hybrid"],
                )
            with semantic_mode(first), ranking(no_keywords):
                rows = _ranked_matches(fixture["vector_arms"][0]["question"])
            check.equal(
                "vector: every row is a vector row",
                {match for _sha, match in rows},
                {search.MATCH_SEMANTIC},
            )
            other = fixture["fusion"]
            setting = Fusion(other["k"], float(other["weight"]))
            with semantic_mode(dc_replace(first, fusion=setting)):
                check.equal(
                    "fusion constants during a run",
                    (search.RRF_K, search.VECTOR_WEIGHT),
                    (setting.k, setting.weight),
                )
                rows = _ranked_matches(other["question"])
            check.equal(
                f"hybrid at {setting.label}",
                " ".join(f"{key_of[sha]}:{match}" for sha, match in rows[:5]),
                other["hybrid"],
            )
            # A run that names no setting runs at the code's two constants:
            # change them, and the arm's rows follow.
            at_textbook = next(
                entry["hybrid"]
                for entry in fixture["vector_arms"]
                if entry["question"] == other["question"]
            )
            try:
                for values, want in (
                    ((setting.k, setting.weight), other["hybrid"]),
                    ((TEXTBOOK_FUSION.k, TEXTBOOK_FUSION.weight), at_textbook),
                ):
                    search.RRF_K, search.VECTOR_WEIGHT = values
                    check.equal(
                        f"shipped_fusion at {values}", shipped_fusion(), Fusion(*values)
                    )
                    with semantic_mode(first):
                        check.equal(
                            f"no setting leaves the constants at {values}",
                            (search.RRF_K, search.VECTOR_WEIGHT),
                            values,
                        )
                        rows = _ranked_matches(other["question"])
                    check.equal(
                        f"hybrid follows the code's constants {values}",
                        " ".join(f"{key_of[sha]}:{match}" for sha, match in rows[:5]),
                        want,
                    )
            finally:
                search.RRF_K, search.VECTOR_WEIGHT = shipped.k, shipped.weight
            another = dc_replace(
                first.semantic, target=EmbedTarget("openai", "text-embedding-3-large")
            )
            check.refused(
                "a fallback inside a vector arm",
                lambda: arm_hybrid(
                    sets["golden"][:1], dc_replace(first, semantic=another)
                ),
            )
        check.equal(
            "the search is put back",
            (
                search.RRF_K,
                search.VECTOR_WEIGHT,
                search.make_embedding_client is real_client,
                resources.semantic_ranked is real_ranked,
            ),
            (shipped.k, shipped.weight, True, True),
        )
        names = ["bm25", "vector", "hybrid"]
        results = run_sets(sets, names, textbook)
        numbers = {name: evaluate(name, sets[name], results[name]) for name in sets}
        check.equal(
            "hit@5 of the vector arms",
            {
                name: {
                    arm: numbers[name]["summary"][arm]["all"]["hit5"]
                    for arm in VECTOR_ARMS
                }
                for name in sets
            },
            fixture["vector_hit5"],
        )

        # The sweep: every setting reads the tune halves; the test halves are
        # read for the winner, the shipped setting and the textbook setting.
        split_by_id = {query.id: query.split for query in every}
        asked: list[tuple[Fusion, str]] = []

        def spy(setting: Fusion) -> Arm:
            inner = fusion_arm(setting)

            def arm(queries: list[Query], run_: Run) -> dict[str, Found]:
                asked.extend((setting, split_by_id[query.id]) for query in queries)
                return inner(queries, run_)

            return arm

        def swept(shipped_as: Fusion) -> tuple[dict, str]:
            asked.clear()
            with contextlib.redirect_stdout(io.StringIO()) as out:
                report = run_sweep(sets, first, spy, shipped=shipped_as)
            return report, out.getvalue()

        def read(split: str) -> set[Fusion]:
            return {setting for setting, half_ in asked if half_ == split}

        want = fixture["sweep"]
        shipped_as = Fusion(**want["shipped"])
        sweep, printed = swept(shipped_as)
        winner = Fusion(**sweep["winner"])
        check.equal("sweep: the numbers", {key: sweep[key] for key in want}, want)
        check.equal(
            "sweep: every setting on the tune halves",
            read("tune"),
            set(fusion_settings()),
        )
        check.equal(
            "sweep: three settings on the test halves",
            read("test"),
            {winner, shipped_as, TEXTBOOK_FUSION},
        )
        check.equal(
            "sweep: no test number in the tune lines",
            {line["numbers"]["pooled"]["n"] for line in sweep["tune"]},
            {sum(q.split == "tune" and q.type != "no_answer" for q in every)},
        )
        pooled = [line["numbers"]["pooled"]["hit5"] for line in sweep["tune"]]
        check.equal("sweep: best first", pooled, sorted(pooled, reverse=True))
        check.equal(
            "sweep: the marks",
            [
                printed.count(mark)
                for mark in ("<- shipped", "<- textbook", "<- tune winner", "default")
            ],
            [2, 2, 1, 0],
        )
        check.equal(
            "sweep: the winner against the shipped setting",
            (sweep["winner_is_better"], "than the shipped setting" in printed),
            (False, True),
        )
        sweep, printed = swept(TEXTBOOK_FUSION)
        check.equal(
            "sweep: shipped is the textbook setting",
            (
                read("test"),
                printed.count("<- shipped, textbook"),
                sweep["shipped_rank"],
            ),
            ({winner, TEXTBOOK_FUSION}, 2, sweep["textbook_rank"]),
        )
        sweep, printed = swept(winner)
        check.equal(
            "sweep: shipped is the tune winner",
            (
                read("test"),
                printed.count("<- tune winner, shipped"),
                "the tune winner is the shipped setting" in printed,
                sweep["winner_is_better"],
            ),
            ({winner, TEXTBOOK_FUSION}, 1, True, False),
        )
        outside = Fusion(30, 1.5)
        sweep, printed = swept(outside)
        check.equal(
            "sweep: a shipped setting outside the four is measured too",
            (read("tune"), read("test"), len(sweep["tune"])),
            (
                {*fusion_settings(), outside},
                {Fusion(**sweep["winner"]), outside, TEXTBOOK_FUSION},
                5,
            ),
        )
        check.equal(
            "sweep: the constants are put back",
            (search.RRF_K, search.VECTOR_WEIGHT),
            (shipped.k, shipped.weight),
        )

    # Gate B: on the fixture's own rows, then on made-up rows.
    gate = gate_b(numbers)
    check.equal(
        "gate B of the fixture",
        {
            key: gate[key]
            for key in ("won", "lost", "golden_won", "golden_lost", "meets")
        },
        {"won": 0, "lost": 0, "golden_won": 0, "golden_lost": 0, "meets": False},
    )
    check.equal(
        "gate B groups",
        list(gate["groups"]),
        [f"{set_name} {group}" for set_name, group in GATE_B_GROUPS],
    )
    nothing = Found((), (), 0)

    def made_up(base_misses: tuple[str, ...], arm_misses: tuple[str, ...]) -> dict:
        rows = {
            name: {
                "bm25": {
                    **results[name]["bm25"],
                    **{
                        key: nothing
                        for key in base_misses
                        if key in results[name]["bm25"]
                    },
                },
                "hybrid": {
                    **results[name]["bm25"],
                    **{
                        key: nothing
                        for key in arm_misses
                        if key in results[name]["bm25"]
                    },
                },
            }
            for name in sets
        }
        return gate_b({name: evaluate(name, sets[name], rows[name]) for name in sets})

    # q06 is the reworded test question and issue 19 the low-overlap test query.
    better = made_up(("golden:q06", "issues:19"), ())
    check.equal(
        "gate B: two wins",
        {
            key: better[key]
            for key in ("won", "lost", "difference", "golden_net_loss", "p_value")
        },
        {"won": 2, "lost": 0, "difference": 2, "golden_net_loss": -1, "p_value": 0.5},
    )
    check.equal(
        "gate B: two wins are not three",
        (better["ok_margin"], better["ok_golden"], better["meets"]),
        (False, True, False),
    )
    worse = made_up((), ("golden:q02", "golden:q08", "issues:19"))
    check.equal(
        "gate B: losses",
        {
            key: worse[key]
            for key in ("won", "lost", "difference", "golden_net_loss", "ok_golden")
        },
        {
            "won": 0,
            "lost": 1,
            "difference": -1,
            "golden_net_loss": 2,
            "ok_golden": False,
        },
    )
    check.equal(
        "gate B: a tune query is never read",
        made_up(("golden:q05", "golden:q07"), ())["won"],
        0,
    )
    with contextlib.redirect_stdout(io.StringIO()) as out:
        print_gate_b(worse, TEXTBOOK_FUSION, "--fusion")
    check.equal(
        "gate B line",
        "gate B: NOT MET (won minus lost, golden net loss)" in out.getvalue(),
        True,
    )
    check.equal("gate B without golden", gate_b({"issues": numbers["issues"]}), None)
    check.equal(
        "gate B without hybrid",
        gate_b(
            {
                name: evaluate(name, sets[name], {"bm25": results[name]["bm25"]})
                for name in sets
            }
        ),
        None,
    )

    # The rerun: a new copy, the cache, no key and no client.
    with live_copy(db, always_copy=True) as (copy, _how):
        second = dc_replace(run, db=copy, vectors=cache, fusion=TEXTBOOK_FUSION)
        second.semantic = prepare_vectors(second, every, {}, no_client)
        report = second.semantic.report
        check.equal(
            "rerun: nothing is sent",
            {
                key: report[key]
                for key in (
                    "rows_cached",
                    "rows_embedded",
                    "queries_cached",
                    "queries_embedded",
                    "provider_calls",
                    "estimate_usd",
                )
            },
            {
                "rows_cached": 29,
                "rows_embedded": 0,
                "queries_cached": 12,
                "queries_embedded": 0,
                "provider_calls": 0,
                "estimate_usd": 0.0,
            },
        )
        check.equal(
            "rerun: the same rows",
            run_sets(sets, list(VECTOR_ARMS), second),
            {name: {arm: results[name][arm] for arm in VECTOR_ARMS} for name in sets},
        )
        extra = Query(
            "extra", "a question nobody asked before", frozenset(), "subject", "tune"
        )
        try:
            prepare_vectors(second, [*every, extra], {}, no_client)
            reason = "no skip"
        except VectorArmsSkipped as exc:
            reason = str(exc)
        check.equal(
            "rerun: a new question needs the key",
            "lacks 0 commit vector(s) and 1 question vector(s)" in reason,
            True,
        )
    check.refused(
        "another model's cache",
        lambda: read_vector_cache(cache, "openai|default|text-embedding-3-large"),
    )
    check.equal(
        "no scratch file left", cache.with_name(cache.name + ".tmp").exists(), False
    )

    # Whole runs: the arms and gate B from the cache, the skip line, the sweep.
    def whole(*extra_args: str, vectors: Path = cache) -> tuple[int, str]:
        argv = ["--db", str(db), "--golden", str(folder / "golden.json")]
        argv += ["--vectors", str(vectors), *extra_args]
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = run_eval(
                build_parser().parse_args(argv), environ={}, make_embed_client=no_client
            )
        return code, out.getvalue()

    baseline = ["--baseline", str(ctx["baseline_path"])]
    code, printed = whole(*baseline, "--arms", "like,bm25,vector,hybrid")
    check.equal("a whole run with the vector arms", code, 0)
    for label, line in (
        ("copy", "live arms ran on a temporary copy (already at head)"),
        ("the setting that ran", f"fusion: {shipped.label} (the shipped constants)"),
        ("vectors line", "29 row(s) from the cache, 0 embedded now"),
        ("no call", "0 provider call(s)"),
        ("pairs against bm25", "hybrid against bm25"),
        ("gate A block", "== gate A: criterion 1, the test halves only =="),
        ("gate B block", "== gate B: criterion 8, the test halves only =="),
    ):
        check.equal(f"a whole run with the vector arms: {label}", line in printed, True)
    check.equal(
        "a whole run with the vector arms: the header and gate B name the setting",
        printed.count(f"`hybrid` fusion: {shipped.label} (the shipped constants)"),
        2,
    )
    code, printed = whole(
        *baseline, "--arms", "like,bm25,hybrid", vectors=folder / "none.npz"
    )
    check.equal("a whole run without key and cache", code, 0)
    for label, line, want in (
        ("skip line", "vector arms: skipped (OPENAI_API_KEY is not set", True),
        ("the other arms ran", "== gate A: criterion 1, the test halves only ==", True),
        ("no gate B", "== gate B", False),
        ("no hybrid rows", "hybrid against bm25", False),
    ):
        check.equal(
            f"a whole run without key and cache: {label}", line in printed, want
        )
    check.refused(
        "only vector arms, and they cannot run",
        lambda: whole("--arms", "vector,hybrid", vectors=folder / "none.npz"),
    )
    code, printed = whole("--arms", "bm25,hybrid", "--fusion", "60,1")
    check.equal(
        "a whole run with --fusion",
        (
            code,
            printed.count("`hybrid` fusion: k=60 weight=1 (--fusion)"),
            "gate B: NOT MET (won minus lost)" in printed,
        ),
        (0, 2, True),
    )
    code, printed = whole("--sweep")
    check.equal(
        "a whole sweep",
        (
            code,
            f"tune winner: k=10 weight=2; the shipped setting ({shipped.label})"
            in printed,
            "the textbook setting (k=60 weight=1) is at rank " in printed,
        ),
        (0, True, True),
    )
    check.refused("--sweep with --arms", lambda: whole("--sweep", "--arms", "hybrid"))
    check.refused(
        "--sweep without key and cache",
        lambda: whole("--sweep", vectors=folder / "none.npz"),
    )
    check.refused(
        "an unknown embedding provider",
        lambda: whole("--arms", "hybrid", "--embed-provider", "anthropic"),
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
            _self_test_vectors(
                check,
                fixture,
                {
                    "db": db,
                    "folder": Path(folder),
                    "sets": sets,
                    "run": run,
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
        "--vectors",
        type=Path,
        help="the cache file of the vector arms (.npz, outside the repository): "
        "written on the first run, read on the next ones",
    )
    parser.add_argument(
        "--embed-provider",
        default="openai",
        help="the embedding provider of the vector arms (default openai); its "
        "key is read from that provider's environment variable",
    )
    parser.add_argument(
        "--embed-model",
        default="text-embedding-3-small",
        help="the embedding model of the vector arms (default text-embedding-3-small)",
    )
    parser.add_argument(
        "--embed-price-in",
        type=float,
        default=None,
        metavar="USD_PER_MILLION",
        help="the input price of the embedding model, used only when "
        "portal/prices.json has no row for it",
    )
    parser.add_argument(
        "--fusion",
        default=None,
        metavar="K,WEIGHT",
        help="the fusion constant and the vector weight of the `hybrid` arm "
        "(default: the two constants that whygraph.mcp.search ships)",
    )
    parser.add_argument(
        "--sweep",
        action="store_true",
        help="run the `hybrid` arm at four fusion settings on the tune halves, "
        "then the winner, the shipped setting and the textbook setting (k=60, "
        "weight 1) on the test halves",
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
        help="refuse a run priced above this (default 0.05; the keyword arms "
        "cost nothing)",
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
