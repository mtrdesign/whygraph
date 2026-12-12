"""Measure how well the history search finds the commit that answers a question.

The Chat tool ``find_changes`` searches a project's commits by their text. This
script asks it a fixed list of questions on one WhyGraph project database and
counts how often a commit that answers the question comes back, and where. It
exists to compare search *arms* on the same questions, with the same rules:
``like`` (the old substring search, newest first, read only from a frozen
baseline file) and ``bm25`` (the live ranked search of the code under test).
Later steps add ``bm25_safe``, ``bm25-or``, ``vector`` and ``hybrid``.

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

Adding an arm
-------------
An arm is a function ``(queries, run) -> {query id: Found}`` in :data:`ARMS`.
:func:`each_question` turns a function of one question into an arm. A variant
that rewrites the question (a model's own search words) maps the queries first
and then calls the same arms.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import tempfile
import urllib.parse
from dataclasses import asdict, dataclass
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


@dataclass
class Run:
    """What an arm may need beyond the queries."""

    db: Path
    baseline: dict[str, Found] | None = None
    vectors: Path | None = None
    max_usd: float = 0.05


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


arm_bm25 = each_question(search_resource)
"""The ranked search of the code under test (three tiers inside the filters)."""

ARMS: dict[str, Arm] = {"like": arm_like, "bm25": arm_bm25}
"""The arms that exist: ``like`` (frozen baseline) and ``bm25`` (live code).
Later steps add ``bm25_safe``, ``bm25-or``, ``vector`` and ``hybrid`` here."""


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


# ---- the run --------------------------------------------------------------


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
    arms = parse_arms(
        args.arms or ("like,bm25" if args.baseline is not None else "bm25")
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

    run = Run(db=db, vectors=args.vectors, max_usd=args.max_usd)
    every = [query for queries in sets.values() for query in queries]
    if args.baseline is not None:
        run.baseline = read_baseline(args.baseline, stamp, every)
    live = [arm for arm in arms if arm != "like"]
    if live:
        with live_copy(db) as (live_db, how):
            run.db = live_db
            results = run_sets(sets, arms, run)
    else:
        how = "no live arm"
        results = run_sets(sets, arms, run)

    like_from = "the frozen baseline" if "like" in arms else "-"
    print(
        f"database: {stamp['commits']} commits, {len(on_default)} on the default "
        f"branch, newest {stamp['newest_authored_at']}; `like` from {like_from}; "
        f"live arms ran on {how}"
    )
    report = {"database": stamp, "arms": arms, "sets": {}}
    for set_name, queries in sets.items():
        numbers = evaluate(set_name, queries, results[set_name])
        print_set(set_name, queries, numbers)
        report["sets"][set_name] = numbers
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
        db = Path(folder) / "whygraph.db"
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
        help="refuse a run priced above this (the `like` and `bm25` arms cost nothing)",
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
