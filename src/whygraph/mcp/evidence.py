"""The ``whygraph_evidence_for`` MCP tool and its evidence collector.

The collector combines five signals: line-blame at HEAD, line-blame
after walking past refactor-heavy commits, line-blame against a rename
predecessor at its pre-rename location, per-line attribution back to a
squash-merged PR's original commits, and area-history from the
``commit_file_change`` index. Each commit is tagged with a ``source``
label so the rationale generator can weight precision vs coverage.
:mod:`whygraph.mcp.rationale` reuses :func:`collect_evidence`; the tool
itself serializes the bundle to JSON.
"""

from __future__ import annotations

import contextvars
import json
import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Literal, TypedDict, TypeVar

from mcp.server.fastmcp import FastMCP
from pydantic import Field
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, col, select

from whygraph.analyze import CommitEvidence
from whygraph.core.code_anchor import anchor_status
from whygraph.core.config import RationaleConfig
from whygraph.core.context import current_project
from whygraph.core.remote import RemoteError, RemoteProject, platform_block
from whygraph.core.safe_paths import UnsafePathError, check_inside
from whygraph.core.usage import usage_blocked
from whygraph.db import get_session
from whygraph.db.models import Commit, CommitFileChange, Issue, PRIssueLink, PullRequest
from whygraph.scan.refactor_score import BORING_THRESHOLD
from whygraph.services.git import BlameHunk, GitError, Repository

from .descriptions import (
    EVIDENCE_FOR_ANNOTATIONS,
    EVIDENCE_FOR_DESCRIPTION,
)
from .structured import structured
from .errors import WhyGraphError, log_tool_errors
from .targets import (
    PathInput,
    QualifiedNameInput,
    Target,
    repo_root,
    resolve_target,
    target_dict,
)

# Cap on how many rounds of "blame returned a boring commit; ignore it
# and try again" the collector will run. Each round is one extra git
# blame invocation, so the bound keeps query latency predictable on
# pathological refactor chains.
_MAX_BORING_HOPS = 3

# Source ordering for dedupe — a SHA that surfaces from multiple paths
# is kept with the strongest source label only. ``blame`` beats every
# other label; ``area`` is the weakest. ``pr-origin`` sits just below
# ``blame`` (0.5): a real authoring commit reached through the squash is
# high-precision, but a direct HEAD blame hit is still preferred.
_SOURCE_PRIORITY = {
    "blame": 0,
    "pr-origin": 0.5,
    "blame-walked": 1,
    "predecessor-blame": 2,
    "area": 3,
}

# The sources that attribute the target's own lines (everything but "area");
# :func:`_keep_origin` keeps these over area history.
_LINE_LEVEL_SOURCES = frozenset(
    {"blame", "pr-origin", "blame-walked", "predecessor-blame"}
)

_T = TypeVar("_T")

_log = logging.getLogger(__name__)

# "Not passed" for :func:`_rename_events_for`'s ``current_branch``, where
# ``None`` already means "the default branch only".
_UNSET = object()

BACKFILL_WALL_SEC = 20
"""Wall-clock seconds one call may spend describing commits (plan section 5.4).

Checked before each description, so a call starts no new LLM request past it;
the commits it leaves are counted in the result's ``describing``.
"""

MAX_BACKFILL_PER_CALL = 5
"""Commits one call may describe with an LLM, newest first (plan section 5.4)."""

_DESCRIBE_SLOTS = threading.BoundedSemaphore(8)
"""Process-wide cap on ``describe()`` calls running at once (plan 49 section 4.1)."""

_WAIT_TICK_SEC = 1.0
"""How often a wait for a claim or a slot wakes up to see a stop or the wall."""

_claims: set[tuple[Path, str, str | None]] = set()
_claims_cond = threading.Condition()
_stop_lock = threading.Lock()
_stop_events: dict[Path, threading.Event] = {}
_threads_lock = threading.Lock()
_threads: set[threading.Thread] = set()

Detail = Literal["compact", "full"]
"""How much of each evidence item an MCP tool returns (plan section 5.4, U8)."""

PROSE_BODY_MAX_CHARS = 4000
"""Characters of a PR or issue body a ``detail="full"`` result keeps.

The rest is cut (marked with ``...``) and counted in that entry's
``omitted.body_chars``. Commit bodies are not capped.
"""

PR_COMMENTS_MAX = 50
"""Entries of one discussion list an agent-facing PR or issue keeps.

The scan stores GitHub's first 100 conversation comments; the
``whygraph://pr/{n}`` resource keeps the first 50. The same number bounds
a PR's review summaries and its review-thread comments (in total), and an
issue's comments, in :func:`_pr_dict` / :func:`_issue_dict` and the
resources.
"""

ANCHOR_FILE_MAX_BYTES = 2 * 1024 * 1024
"""Largest file :func:`review_scope` reads to check review-thread anchors."""

DISCUSSION_RESPONSE_MAX_CHARS = 262_144
"""Characters of discussion bodies one response carries (plan 62 R18).

:func:`evidence_dicts` fills the PRs' ``review_summaries`` /
``review_threads`` and the issues' ``comments`` in item order until this
many body characters are used; later PRs and issues get empty lists (their
integer totals stay). Keeps a 50-item ``/api/v1`` answer well under the
linked client's response cap.
"""

_BINARY_SNIFF_BYTES = 8192
"""A NUL byte in this many leading bytes marks a file as binary."""


class _EvidenceToolRequired(TypedDict):
    target: dict[str, Any]
    evidence: list[dict[str, Any]]
    describing: int


class EvidenceToolResult(_EvidenceToolRequired, total=False):
    """The ``whygraph_evidence_for`` result, for FastMCP's output schema.

    ``evidence`` items are the ``compact`` or ``full`` shape of
    :func:`shape_evidence_item`; ``pull_requests`` / ``issues`` are the
    ``detail="full"`` prose maps of :func:`shape_evidence`; ``platform``
    is set for a linked project. (Optional keys use ``total=False``:
    ``NotRequired`` is lost to the string annotations
    ``from __future__ import annotations`` makes.)
    """

    pull_requests: dict[str, dict[str, Any]]
    issues: dict[str, dict[str, Any]]
    platform: dict[str, Any]


@dataclass
class EvidenceResult:
    """What :func:`evidence_from_hunks` found for a set of blamed hunks.

    Attributes
    ----------
    evidence : list[CommitEvidence]
        The evidence bundle, newest first and capped - what
        :func:`collect_evidence` returns.
    unknown : list[BlameHunk]
        The given (``"blame"``-label) hunks whose SHA is not in the
        WhyGraph DB, once per SHA, in input order. Uncommitted hunks are
        never listed; walked, predecessor and PR-origin SHAs missing from
        the DB are dropped silently.
    uncommitted : bool
        Whether any of the given hunks is uncommitted (working-tree lines
        no commit owns yet). The subset rule of plan 81 section 4.5 needs it.
    head : str
        The ``HEAD`` commit SHA read just before the blame
        (:func:`collect_evidence_result`); ``""`` when it could not be read
        or the hunks came from elsewhere.
    """

    evidence: list[CommitEvidence] = field(default_factory=list)
    unknown: list[BlameHunk] = field(default_factory=list)
    uncommitted: bool = False
    head: str = ""


class _Blamer:
    """The blame calls of one evidence run: one ignore-revs file, one budget.

    ``.git-blame-ignore-revs`` is resolved (with ``check_inside``) once,
    here, and passed to every blame. ``budget`` caps the number of blame
    calls; :meth:`blame` returns ``None`` once it is spent.
    """

    def __init__(self, repo: Repository, *, budget: int | None = None) -> None:
        self.repo = repo
        self.ignore_revs_file: Path | None = repo.blame_ignore_revs_file()
        self.remaining = budget

    def blame(self, path: str, **kwargs: object) -> tuple[BlameHunk, ...] | None:
        """Run one blame, or return ``None`` when the budget is spent."""
        if self.remaining is not None:
            if self.remaining <= 0:
                return None
            self.remaining -= 1
        return self.repo.blame(
            path,
            ignore_revs_file=self.ignore_revs_file,
            **kwargs,  # type: ignore[arg-type]
        )


def _json_list(raw: str | None) -> list:
    """Decode a JSON-encoded list column; empty list on anything malformed."""
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return []
    return parsed if isinstance(parsed, list) else []


def _commit_titles_contain_oid(raw: str, sha: str) -> bool:
    """Return whether ``raw`` (a PR's ``commit_titles`` JSON) lists ``sha``.

    Compares the ``oid`` of each entry exactly — a substring scan of the
    JSON blob could false-match a SHA appearing in another field.
    """
    for entry in _json_list(raw):
        if isinstance(entry, dict) and entry.get("oid") == sha:
            return True
    return False


def _linked_prs(session: Session, sha: str) -> list[PullRequest]:
    """Pull requests that contain commit ``sha``.

    A PR contains the commit when its ``merge_commit_sha`` or ``head_sha``
    matches, or when the commit appears in the PR's ``commit_titles``. The
    ``LIKE`` only narrows candidates in SQL; ``_commit_titles_contain_oid``
    confirms the match by parsing the JSON.
    """
    stmt = select(PullRequest).where(
        (col(PullRequest.merge_commit_sha) == sha)
        | (col(PullRequest.head_sha) == sha)
        | (col(PullRequest.commit_titles).like(f"%{sha}%"))
    )
    matched = [
        pr
        for pr in session.exec(stmt).all()
        if pr.merge_commit_sha == sha
        or pr.head_sha == sha
        or _commit_titles_contain_oid(pr.commit_titles, sha)
    ]
    return sorted(matched, key=lambda pr: pr.number)


def _linked_issues(session: Session, prs: list[PullRequest]) -> list[Issue]:
    """Issues closed by any PR in ``prs`` (via ``pr_issue_link``)."""
    if not prs:
        return []
    numbers = [pr.number for pr in prs]
    link_stmt = select(PRIssueLink.issue_number).where(
        col(PRIssueLink.pr_number).in_(numbers),
        PRIssueLink.link_kind == "closes",
    )
    issue_numbers = sorted(set(session.exec(link_stmt).all()))
    if not issue_numbers:
        return []
    issues = session.exec(
        select(Issue).where(col(Issue.number).in_(issue_numbers))
    ).all()
    return sorted(issues, key=lambda issue: issue.number)


def collect_evidence(target: Target, *, limit: int = 20) -> list[CommitEvidence]:
    """Gather the historical evidence bundle for a code chunk.

    The ``evidence`` of :func:`collect_evidence_result`, for the callers
    that need only the list.

    The collector combines four signals, each tagged with the
    :attr:`CommitEvidence.source` label that describes how it was
    discovered:

    1. ``"blame"`` — line-level attribution from the target's current
       range. The primary signal.
    2. ``"pr-origin"`` — when a blamed line lands on a squash-merged PR's
       commit that Stage 1 enriched, the same range is re-blamed at the
       PR's ``head_sha`` so each line maps back to the original
       feature-branch commit that authored it.
    3. ``"blame-walked"`` — line-level attribution surfaced by walking
       past refactor-heavy commits (scored at scan time). Each round
       runs blame again with ``--ignore-rev`` for every boring SHA seen
       so far; bounded by :data:`_MAX_BORING_HOPS`.
    4. ``"predecessor-blame"`` — for every rename event in the target
       path's lineage (``commit_file_change`` rows with ``change_type``
       ``"R"``), blame the predecessor file at the rename commit's
       parent so authorship for code that has been moved across files
       still surfaces.
    5. ``"area"`` — drawn from the ``commit_file_change`` index for the
       target's path and every rename ancestor. Used to fill the cap
       when the line-blame signals are thin.

    SHAs that appear under multiple labels are kept once at the strongest
    label (see :data:`_SOURCE_PRIORITY`). The final list is sorted newest
    first and capped at ``limit``; past ``limit`` line-level commits the cut
    keeps every ``blame`` commit and the oldest dated one first (see
    :func:`evidence_from_hunks`).

    Parameters
    ----------
    target : Target
        The resolved code chunk.
    limit : int, optional
        Cap on the number of commits returned, newest first (default 20).

    Returns
    -------
    list[CommitEvidence]
        One entry per owning, scanned commit, newest first.

    Raises
    ------
    WhyGraphError
        If ``git blame`` fails, or the WhyGraph DB is missing/unscanned.
    """
    return collect_evidence_result(target, limit=limit).evidence


def collect_evidence_result(target: Target, *, limit: int = 20) -> EvidenceResult:
    """The evidence bundle of a code chunk, with what its blame left out.

    :func:`collect_evidence`'s run, returning the whole
    :class:`EvidenceResult`: the evidence, the blamed SHAs the WhyGraph DB
    does not know (``unknown``), whether the working tree has uncommitted
    lines in the range (``uncommitted``) and the ``HEAD`` commit read just
    before the blame (``head``). The rationale cache's subset rule (plan 81
    section 4.5) reads the last three: a card stores ``head`` as its
    ``built_head`` only while ``HEAD`` is still that commit.

    Parameters
    ----------
    target : Target
        The resolved code chunk.
    limit : int, optional
        Cap on the number of commits, newest first (default 20).

    Returns
    -------
    EvidenceResult
        As :func:`evidence_from_hunks` returns it for the working-tree blame,
        with ``head`` set.

    Raises
    ------
    WhyGraphError
        If ``git blame`` fails, or the WhyGraph DB is missing/unscanned.
    """
    repo = Repository(repo_root())
    # Read before the blame: a HEAD that is still this commit when a card
    # is stored means the blame ran on it (or on its working tree).
    head = repo.head_commit() or ""
    try:
        try:
            initial = repo.blame(target.path, target.line_start, target.line_end)
        except GitError as exc:
            raise WhyGraphError.wrap("git blame failed", exc, code="blame_failed")
        result = evidence_from_hunks(repo, target, initial, limit=limit)
        result.head = head
        return result
    except OperationalError as exc:
        raise WhyGraphError(
            "WhyGraph DB is missing or unscanned — scan from the WhyGraph portal first"
        ) from exc


def evidence_from_hunks(
    repo: Repository,
    target: Target,
    hunks: Sequence[BlameHunk],
    *,
    limit: int = 20,
    git_budget: int | None = None,
) -> EvidenceResult:
    """The evidence bundle for already-blamed hunks of ``target``.

    The DB-dependent half of :func:`collect_evidence`: walk-past,
    predecessor-blame, squash-PR attribution, the commit / PR / issue join
    and the area-history fill, without blaming the working tree. Every
    git call runs against commit objects (each hunk's
    :attr:`BlameHunk.origins` at its own SHA), so a server clone answers
    for a developer's checkout.

    Parameters
    ----------
    repo : Repository
        The repository holding the hunks' commits.
    target : Target
        The code chunk the hunks were blamed from. Its path and range are
        reused by predecessor-blame and squash-PR attribution, and by the
        walk-past of a hunk without origins.
    hunks : Sequence[BlameHunk]
        The blame of ``target`` (uncommitted hunks are skipped).
    limit : int, optional
        Cap on the number of commits returned, newest first (default 20).
        When the line-level commits (every source but ``area``) exceed it,
        the kept ones are every ``blame`` commit (newest first, up to
        ``limit``), then the oldest dated line-level commit, then the newest
        of the rest; at ``limit`` 1 the newest is kept.
    git_budget : int or None, optional
        Cap on the number of blame calls this run may make; ``None``
        (default) means no cap. Calls past it are skipped: hunks stay
        unwalked, and further predecessor / squash blames do not run.

    Returns
    -------
    EvidenceResult
        The evidence, plus the given hunks whose SHA the DB does not know
        and whether any given hunk is uncommitted.

    Raises
    ------
    sqlalchemy.exc.OperationalError
        If the WhyGraph DB is missing or unscanned (:func:`collect_evidence`
        translates it).
    """
    initial = tuple(hunks)
    blamer = _Blamer(repo, budget=git_budget)
    walked_hunks, _boring = _walk_past_boring(
        repo, target, initial_hunks=initial, blamer=blamer
    )
    predecessor_hunks = _predecessor_blame(repo, target, blamer=blamer)

    base_labeled: list[tuple[BlameHunk, str]] = (
        [(h, "blame") for h in initial]
        + [(h, "blame-walked") for h in walked_hunks]
        + [(h, "predecessor-blame") for h in predecessor_hunks]
    )
    # SHAs the queried lines actually blamed to — the candidates for being
    # an enriched squash's merge_commit_sha.
    blame_shas = {h.sha for h, _ in base_labeled if not h.is_uncommitted}

    by_sha: dict[str, CommitEvidence] = {}
    unknown: dict[str, BlameHunk] = {}
    with get_session() as session:
        # Per-line squash attribution: re-blame at each enriched squash PR's
        # head_sha so origin commits surface with the existing dedupe /
        # priority / cap machinery (no special-casing past the label).
        origin_hunks = _attribute_squash_origins(
            repo, target, blame_shas=blame_shas, session=session, blamer=blamer
        )
        labeled_hunks = base_labeled + [(h, "pr-origin") for h in origin_hunks]
        for hunk, source in labeled_hunks:
            if hunk.is_uncommitted:
                continue
            commit = session.get(Commit, hunk.sha)
            if commit is None:
                if source == "blame":
                    unknown.setdefault(hunk.sha, hunk)
                continue
            if not _should_replace(by_sha.get(hunk.sha), source):
                continue
            prs = _linked_prs(session, hunk.sha)
            issues = _linked_issues(session, prs)
            by_sha[hunk.sha] = CommitEvidence(
                commit,
                tuple(prs),
                tuple(issues),
                source=source,
                lines=hunk_lines(hunk) if source == "blame" else None,
            )
        # Detach so the loaded columns remain readable after the
        # session closes.
        session.expunge_all()

    items = list(by_sha.values())
    remaining = limit - len(items)
    if remaining > 0:
        from .path_history import area_history_commits

        extras = area_history_commits(
            target.path,
            limit=remaining,
            exclude_shas=set(by_sha),
        )
        items.extend(extras)

    items.sort(key=lambda item: item.commit.committed_at or "", reverse=True)
    kept = _keep_origin(
        items,
        limit,
        source_of=lambda item: item.source,
        is_dated=lambda item: bool(item.commit.committed_at),
        line_level=_LINE_LEVEL_SOURCES,
    )
    return EvidenceResult(
        evidence=kept,
        unknown=list(unknown.values()),
        uncommitted=any(h.is_uncommitted for h in initial),
    )


def _keep_origin(
    ordered: list[_T],
    limit: int,
    *,
    source_of: Callable[[_T], str | None],
    is_dated: Callable[[_T], bool],
    line_level: Collection[str],
) -> list[_T]:
    """Cut newest-first ``ordered`` to ``limit``, keeping the lines' origin.

    Line-level items always come first: at or under ``limit`` of them, all
    are kept and the other items (area history) fill only the remaining
    slots, newest first. Past ``limit``, the kept items are every ``blame``
    item (newest first, up to ``limit``), then the oldest dated line-level
    item, then the newest remaining line-level items; at ``limit`` 1 the
    newest line-level item. Returned in ``ordered``'s order.
    """
    if limit < 1:
        return ordered[:limit]
    line = [i for i, item in enumerate(ordered) if source_of(item) in line_level]
    if len(line) <= limit:
        line_set = set(line)
        rest = [i for i in range(len(ordered)) if i not in line_set]
        return [ordered[i] for i in sorted([*line, *rest[: limit - len(line)]])]
    if limit == 1:
        return [ordered[line[0]]]
    kept = [i for i in line if source_of(ordered[i]) == "blame"][:limit]
    if len(kept) < limit:
        oldest = next((i for i in reversed(line) if is_dated(ordered[i])), None)
        if oldest is not None and oldest not in kept:
            kept.append(oldest)
    for i in line:
        if len(kept) >= limit:
            break
        if i not in kept:
            kept.append(i)
    return [ordered[i] for i in sorted(kept)]


def _should_replace(existing: CommitEvidence | None, new_source: str) -> bool:
    """Whether a newly-discovered source supersedes a SHA we've already kept."""
    if existing is None:
        return True
    return _SOURCE_PRIORITY.get(new_source, 99) < _SOURCE_PRIORITY.get(
        existing.source, 99
    )


def _walk_past_boring(
    repo: Repository,
    target: Target,
    *,
    initial_hunks: tuple[BlameHunk, ...],
    blamer: _Blamer | None = None,
) -> tuple[list[BlameHunk], set[str]]:
    """Blame refactor-heavy hunks past their own commit, up to a cap.

    Returns the set of hunks that *appeared only after* a boring commit
    was ignored, along with the set of boring SHAs we ended up walking
    past. Used by :func:`evidence_from_hunks` to tag those hunks
    ``source="blame-walked"``.

    Each hop blames every boring hunk at its own SHA - per origin path,
    the hunk's line ranges on that path - with every boring SHA seen so
    far ignored, so no working tree is needed. A hunk git refuses to
    blame keeps its lines (the walk goes on with the others); a spent
    ``blamer`` budget leaves the remaining hunks unwalked. New hunks are
    merged by SHA before the next hop, and each inherits the first
    ``final_start`` of the boring hunk(s) it came from, which keeps the
    first-appearance order of a working-tree re-blame.
    """
    if blamer is None:
        blamer = _Blamer(repo)
    seen_shas = {h.sha for h in initial_hunks if not h.is_uncommitted}
    boring_shas = _boring_shas_in(seen_shas)
    if not boring_shas:
        return [], set()

    walked: list[BlameHunk] = []
    ignored = set(boring_shas)
    frontier = [
        (h, _first_final_start(h))
        for h in initial_hunks
        if not h.is_uncommitted and h.sha in boring_shas
    ]
    for _ in range(_MAX_BORING_HOPS):
        found: dict[str, tuple[BlameHunk, int]] = {}
        spent = False
        for hunk, order_key in frontier:
            hunks = _blame_hunk_at_its_sha(blamer, target, hunk, ignored)
            if hunks is None:
                spent = True
                break
            for new in hunks:
                if new.is_uncommitted or new.sha in seen_shas:
                    continue
                prior = found.get(new.sha)
                if prior is None:
                    found[new.sha] = (new, order_key)
                else:
                    found[new.sha] = (
                        _merge_hunks(prior[0], new),
                        min(prior[1], order_key),
                    )
        # sorted() is stable: ties keep first-appearance order.
        new_walked = sorted(found.values(), key=lambda pair: pair[1])
        walked.extend(h for h, _ in new_walked)
        seen_shas.update(found)
        if spent:
            break
        new_boring = _boring_shas_in(set(found)) - ignored
        if not new_boring:
            break
        ignored.update(new_boring)
        frontier = [(h, key) for h, key in new_walked if h.sha in new_boring]
    return walked, ignored


def _first_final_start(hunk: BlameHunk) -> int:
    """The first blamed-file line ``hunk`` owns (``0`` without origins)."""
    return min((o.final_start for o in hunk.origins), default=0)


def _blame_hunk_at_its_sha(
    blamer: _Blamer, target: Target, hunk: BlameHunk, ignored: set[str]
) -> list[BlameHunk] | None:
    """Blame ``hunk``'s lines at ``hunk.sha`` with ``ignored`` walked past.

    One blame per origin path, with that path's ranges. A hunk without
    origins falls back to ``target``'s path and range. Returns ``[]`` when
    git refuses any of the calls (the hunk stays unwalked), ``None`` when
    the budget runs out.
    """
    ignore_revs = tuple(sorted(ignored))
    by_path: dict[str, list[tuple[int, int]]] = {}
    for origin in hunk.origins:
        by_path.setdefault(origin.path, []).append((origin.start, origin.end))
    if not by_path:
        by_path[target.path] = [(target.line_start, target.line_end)]
    out: list[BlameHunk] = []
    for path, ranges in by_path.items():
        try:
            hunks = blamer.blame(
                path,
                ranges=_normalize_ranges(ranges),
                rev=hunk.sha,
                ignore_revs=ignore_revs,
            )
        except (GitError, OSError):
            # Walk-past is best-effort: if git refuses the call (e.g. an
            # ignored SHA can't be resolved), or the ``-L`` list is too long
            # for the OS (ARG_MAX), this hunk keeps its lines and the walk
            # goes on with the others.
            return []
        if hunks is None:
            return None
        out.extend(hunks)
    return out


def _normalize_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Sort ``ranges`` and merge overlapping or adjacent ones."""
    merged: list[tuple[int, int]] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _merge_hunks(first: BlameHunk, other: BlameHunk) -> BlameHunk:
    """One hunk for a SHA two blames returned: lines summed, origins unioned."""
    origins = first.origins + tuple(o for o in other.origins if o not in first.origins)
    return BlameHunk(
        sha=first.sha,
        lines_owned=first.lines_owned + other.lines_owned,
        author_name=first.author_name or other.author_name,
        author_email=first.author_email or other.author_email,
        summary=first.summary or other.summary,
        committed_at=first.committed_at or other.committed_at,
        origins=origins,
    )


def _boring_shas_in(shas: set[str]) -> set[str]:
    """Return the subset of ``shas`` whose ``refactor_score`` is boring.

    Restricted to default-branch commits (``on_default_branch == 1``):
    refactor-walk is a main-walk-only notion, and recovered PR-origin
    commits (``0``) must never drive a walk-past — they carry no
    ``commit_file_change`` rows and default ``refactor_score=0``, so the
    guard is belt-and-suspenders against a future broad consumer.
    """
    if not shas:
        return set()
    with get_session() as session:
        rows = session.exec(
            select(Commit.sha)
            .where(col(Commit.sha).in_(shas))
            .where(col(Commit.refactor_score) >= BORING_THRESHOLD)
            .where(col(Commit.on_default_branch) == 1)
        ).all()
    return set(rows)


def _predecessor_blame(
    repo: Repository, target: Target, *, blamer: _Blamer | None = None
) -> list[BlameHunk]:
    """Blame ``target``'s line range inside every rename predecessor.

    For each rename event in the target's lineage, this re-runs blame
    against the predecessor file as it existed at the rename commit's
    parent. The line range is reused as-is — when the predecessor file
    was too short for the range, git errors out and the event is
    skipped (predecessor-blame is best-effort signal, not a strict
    guarantee). A spent ``blamer`` budget stops it.
    """
    if blamer is None:
        blamer = _Blamer(repo)
    out: list[BlameHunk] = []
    for rename_commit_sha, predecessor_path in _rename_events_for(target.path):
        parent_sha = _first_parent_of(rename_commit_sha)
        if parent_sha is None:
            continue
        try:
            hunks = blamer.blame(
                predecessor_path,
                line_start=target.line_start,
                line_end=target.line_end,
                rev=parent_sha,
            )
        except GitError:
            continue
        if hunks is None:
            break
        out.extend(h for h in hunks if not h.is_uncommitted)
    return out


def reachable_shas_for_file(
    repo: Repository,
    path: str,
    *,
    blamer: _Blamer | None = None,
    rev: str = "HEAD",
    timeout: int | None = None,
) -> set[str]:
    """Every commit that still owns a line of ``path``: whole-file blame at ``rev``.

    The scan-time half of the collector's ``"blame"`` rule (plan 49
    section 5.2): a range blame of the same file can only return SHAs from
    this set. It blames the commit, never the working tree, with the
    collector's flags and ``.git-blame-ignore-revs`` (through ``blamer``).

    Parameters
    ----------
    repo : Repository
        The repository to blame in.
    path : str
        The file, relative to the repository root.
    blamer : _Blamer or None, optional
        The blame calls' shared ignore-revs file; ``None`` (default) makes
        one for this call. It must have no budget.
    rev : str, optional
        The commit to blame (default ``"HEAD"``). A caller that resolved
        ``HEAD`` once passes that SHA, so a moving ``HEAD`` cannot mix two
        states in one pass.
    timeout : int or None, optional
        Seconds the blame may take; ``None`` (default) uses the shell's
        default.

    Returns
    -------
    set[str]
        The owning SHAs; empty for an empty file.

    Raises
    ------
    GitError
        If ``git blame`` fails or times out, or ``blamer``'s budget is spent.
    """
    if blamer is None:
        blamer = _Blamer(repo)
    hunks = blamer.blame(path, whole_file=True, rev=rev, timeout=timeout)
    if hunks is None:
        raise GitError("the blame budget is spent")
    return {h.sha for h in hunks if not h.is_uncommitted}


def predecessor_shas(
    repo: Repository,
    rename_sha: str,
    pred_path: str,
    *,
    blamer: _Blamer | None = None,
    timeout: int | None = None,
) -> set[str]:
    """Every commit owning a line of a rename's predecessor, at the rename's first parent.

    The scan-time half of the collector's ``"predecessor-blame"`` rule
    (plan 49 section 5.2): the **whole** predecessor is blamed, so the set
    covers any target range, including one longer than the renamed file.
    Query-time :func:`_predecessor_blame` keeps blaming only the target's
    range.

    Parameters
    ----------
    repo : Repository
        The repository to blame in.
    rename_sha : str
        The commit that renamed (or copied) the file, as
        :func:`_rename_events_for` returns it.
    pred_path : str
        The path before the rename.
    blamer : _Blamer or None, optional
        The blame calls' shared ignore-revs file; ``None`` (default) makes
        one for this call. It must have no budget.
    timeout : int or None, optional
        Seconds the blame may take; ``None`` (default) uses the shell's
        default.

    Returns
    -------
    set[str]
        The owning SHAs; empty when the rename commit is unknown to the
        WhyGraph DB or has no parent.

    Raises
    ------
    GitError
        If ``git blame`` fails (the predecessor is missing at the parent,
        say) or times out, or ``blamer``'s budget is spent.
    """
    parent_sha = _first_parent_of(rename_sha)
    if parent_sha is None:
        return set()
    if blamer is None:
        blamer = _Blamer(repo)
    hunks = blamer.blame(pred_path, whole_file=True, rev=parent_sha, timeout=timeout)
    if hunks is None:
        raise GitError("the blame budget is spent")
    return {h.sha for h in hunks if not h.is_uncommitted}


def _enriched_squash_prs_for(
    session: Session, blame_shas: set[str]
) -> list[PullRequest]:
    """Squash PRs in ``blame_shas`` that have recovered origin commits.

    A PR qualifies when its ``merge_commit_sha`` is one of the blamed SHAs
    (so the queried lines land on its squash commit) **and** at least one
    of its ``commit_titles`` oids exists in ``commit`` as an origin row
    (``on_default_branch == 0``) — i.e. Stage 1 actually enriched it, so
    ``head_sha``'s objects are local and a re-blame there will resolve.
    This gate-agnostic predicate covers exactly the PRs the enricher
    recovered, whether they were gated as file-bulk or commit-rich.
    """
    if not blame_shas:
        return []
    prs = session.exec(
        select(PullRequest).where(col(PullRequest.merge_commit_sha).in_(blame_shas))
    ).all()
    enriched: list[PullRequest] = []
    for pr in prs:
        oids = [
            entry["oid"]
            for entry in _json_list(pr.commit_titles)
            if isinstance(entry, dict) and entry.get("oid")
        ]
        if not oids:
            continue
        has_origin = session.exec(
            select(Commit.sha)
            .where(col(Commit.sha).in_(oids))
            .where(col(Commit.on_default_branch) == 0)
            .limit(1)
        ).first()
        if has_origin is not None:
            enriched.append(pr)
    return enriched


def _attribute_squash_origins(
    repo: Repository,
    target: Target,
    *,
    blame_shas: set[str],
    session: Session,
    blamer: _Blamer | None = None,
) -> list[BlameHunk]:
    """Re-blame the target range at each enriched squash PR's ``head_sha``.

    When a blamed line lands on a squash ``merge_commit_sha``, the squash
    tree equals the PR's ``head_sha`` tree for that file, so blaming the
    same range at ``head_sha`` maps each line back to the original
    feature-branch commit that authored it — the same mechanism
    predecessor-blame uses with ``rev=parent_sha``. Best-effort: a
    squash-vs-head mismatch or absent object skips that PR (mirrors
    :func:`_predecessor_blame`'s per-event ``GitError`` swallow), leaving
    the PR-level Stage 1 evidence untouched. A spent ``blamer`` budget
    stops it.
    """
    if blamer is None:
        blamer = _Blamer(repo)
    out: list[BlameHunk] = []
    for pr in _enriched_squash_prs_for(session, blame_shas):
        try:
            hunks = blamer.blame(
                target.path,
                line_start=target.line_start,
                line_end=target.line_end,
                rev=pr.head_sha,
            )
        except GitError:
            continue
        if hunks is None:
            break
        out.extend(h for h in hunks if not h.is_uncommitted)
    return out


def _rename_events_for(
    path: str, *, current_branch: str | None | object = _UNSET
) -> list[tuple[str, str]]:
    """Return ``(rename_commit_sha, predecessor_path)`` for every rename in path's lineage.

    ``current_branch`` is the alias scope (:func:`~.path_history.branch_scope`);
    left unset it is resolved here, so a pass over many paths resolves it
    once and passes it in.
    """
    # Lazy import: path_history reuses _linked_prs / _linked_issues from
    # this module, so eager imports would create a cycle.
    from .path_history import branch_scope, current_branch_scope, resolve_path_aliases

    if current_branch is _UNSET:
        current_branch = current_branch_scope()
    assert current_branch is None or isinstance(current_branch, str)
    out: list[tuple[str, str]] = []
    with get_session() as session:
        aliases = resolve_path_aliases(session, path, current_branch=current_branch)
        if not aliases:
            return []
        rows = session.exec(
            select(CommitFileChange.commit_sha, CommitFileChange.renamed_from)
            .join(Commit, col(Commit.sha) == col(CommitFileChange.commit_sha))
            .where(col(CommitFileChange.path).in_(aliases))
            .where(col(CommitFileChange.change_type).in_(("R", "C")))
            .where(col(CommitFileChange.renamed_from).is_not(None))
            .where(branch_scope(current_branch))
        ).all()
    for row in rows:
        sha = row[0]
        predecessor = row[1]
        if sha and predecessor:
            out.append((sha, predecessor))
    return out


def _first_parent_of(sha: str) -> str | None:
    """First parent SHA of a scanned commit, or ``None`` if it's a root."""
    with get_session() as session:
        commit = session.get(Commit, sha)
        if commit is None:
            return None
        parents = commit.parent_shas.split() if commit.parent_shas else []
    return parents[0] if parents else None


@dataclass(frozen=True, slots=True)
class DescribeOutcome:
    """What one :func:`backfill_evidence_descriptions` call did (plan 49 section 4.1).

    Attributes
    ----------
    described : int
        Descriptions written or applied by this call: new LLM descriptions,
        stored text another caller wrote meanwhile, and cached per-file
        descriptions of bulk commits.
    terminal : frozenset[str]
        SHAs that can never get a description: an empty diff, a bulk commit
        that did not touch the target path, a commit whose objects cannot
        be diffed. They cost no LLM call and never count as waiting.
    waiting : frozenset[str]
        SHAs still undescribed for any other reason: the bound, the wall,
        a refusal (budget, claim, slot, ``allow()``), a gate that stopped
        the call, or a failed describe.
    """

    described: int
    terminal: frozenset[str]
    waiting: frozenset[str]

    @property
    def left(self) -> int:
        """How many commits are still waiting: an MCP result's ``describing``."""
        return len(self.waiting)


class _DescribeRefused(Exception):
    """The guard refused an LLM call; the commit is always classified waiting."""


class _AlreadyDescribed(Exception):
    """The stored text appeared meanwhile; ``text`` is copied onto the local row."""

    def __init__(self, text: str) -> None:
        super().__init__("already described")
        self.text = text


def _db_key() -> Path:
    """The bound project's WhyGraph DB path, resolved (``db/engine.py``'s key)."""
    from whygraph.core import get_config

    db = get_config().whygraph_db
    return Path(db).resolve() if db is not None else Path()


def _stop_event(db_key: Path) -> threading.Event:
    """The stop event of one project DB, created on first use."""
    with _stop_lock:
        event = _stop_events.get(db_key)
        if event is None:
            event = _stop_events[db_key] = threading.Event()
        return event


def stop_describes(db_path: Path) -> None:
    """Stop every describe running for one project DB.

    Sets that DB's stop event and forgets it, so a later call (a re-added
    project) gets a fresh one. A worker sees the event before it pulls the
    next commit, and a describe that returns after it is not written.

    Parameters
    ----------
    db_path : Path
        The project's WhyGraph DB file (resolved before lookup).
    """
    with _stop_lock:
        event = _stop_events.pop(Path(db_path).resolve(), None)
    if event is not None:
        event.set()


def stop_all_describes() -> None:
    """Stop every describe of every project (the portal's shutdown)."""
    with _stop_lock:
        events = list(_stop_events.values())
        _stop_events.clear()
    for event in events:
        event.set()


def _spawn(fn: Callable[[], None]) -> threading.Thread:
    """Start ``fn`` on a tracked daemon thread under a copy of this context."""
    ctx = contextvars.copy_context()

    def run() -> None:
        try:
            ctx.run(fn)
        finally:
            with _threads_lock:
                _threads.discard(thread)

    thread = threading.Thread(target=run, name="whygraph-describe", daemon=True)
    # Start under the lock: drain_describes snapshots _threads under it, and
    # joining a tracked thread before its start() raises RuntimeError.
    with _threads_lock:
        _threads.add(thread)
        thread.start()
    return thread


def drain_describes(timeout: float | None = None) -> bool:
    """Join every tracked describe thread, then clear the claims.

    The test seam: a background thread must not outlive the DB it writes.

    Parameters
    ----------
    timeout : float, optional
        Seconds to wait in all. ``None`` (default) waits for every thread.

    Returns
    -------
    bool
        Whether every tracked thread finished.
    """
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        with _threads_lock:
            threads = list(_threads)
        if not threads:
            break
        for thread in threads:
            thread.join(
                None if deadline is None else max(0.0, deadline - time.monotonic())
            )
        if deadline is not None and time.monotonic() >= deadline:
            break
    with _claims_cond:
        _claims.clear()
        _claims_cond.notify_all()
    with _threads_lock:
        return not _threads


class _Run:
    """The shared state of one backfill call: queue, bound, wall and results."""

    def __init__(
        self,
        pending: list[tuple[Commit, bool]],
        *,
        target_path: str,
        allow: Callable[[], bool] | None,
        max_commits: int,
        deadline: float | None,
        stop: threading.Event,
        db_key: Path,
    ) -> None:
        self.lock = threading.Lock()
        self.queue = deque(pending)
        self.target_path = target_path
        self.allow = allow
        self.max_commits = max_commits
        self.deadline = deadline
        self.stop = stop
        self.db_key = db_key
        self.started = 0
        self.auth_failed = False
        self.described: set[str] = set()
        self.terminal: set[str] = set()

    def wait_sec(self) -> float:
        """One tick of a wait, or :class:`_DescribeRefused` once stopped or walled."""
        if self.stop.is_set():
            raise _DescribeRefused("stopped")
        if self.deadline is None:
            return _WAIT_TICK_SEC
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise _DescribeRefused("wall")
        return min(_WAIT_TICK_SEC, left)

    def next(self) -> tuple[Commit, bool] | None:
        """The next commit to work on, or ``None`` once the call must stop pulling."""
        with self.lock:
            if (
                not self.queue
                or self.started >= self.max_commits
                or self.auth_failed
                or self.stop.is_set()
                or (self.deadline is not None and time.monotonic() >= self.deadline)
            ):
                return None
            return self.queue.popleft()

    def record(self, sha: str, kind: str) -> None:
        """Record one commit's class (``waiting`` needs nothing recorded)."""
        with self.lock:
            if kind == "described":
                self.described.add(sha)
            elif kind == "terminal":
                self.terminal.add(sha)

    def outcome(self, everything: frozenset[str], applied: int) -> DescribeOutcome:
        """A snapshot: whatever has not finished by now counts as waiting."""
        with self.lock:
            described = frozenset(self.described)
            terminal = frozenset(self.terminal)
        return DescribeOutcome(
            described=applied + len(described),
            terminal=terminal,
            waiting=everything - described - terminal,
        )


class _GuardedDescriptor:
    """The descriptor a worker hands to ``backfill_*``: every LLM call passes here.

    ``backfill_*`` call :meth:`describe` only after their own empty-diff
    check, so a terminal commit never reaches the guard. The worker calls
    :meth:`release` after ``backfill_*`` returned, so the claim covers the
    DB write.
    """

    def __init__(self, run: _Run, inner: Any, sha: str, path: str | None) -> None:
        self._run = run
        self._inner = inner
        self._sha = sha
        self._path = path
        self._claim: tuple[Path, str, str | None] | None = None
        self._slot: threading.BoundedSemaphore | None = None

    def describe(self, diff: str, *, subject: str | None = None) -> Any:
        """Guard, then describe; raises :class:`_DescribeRefused` or :class:`_AlreadyDescribed`."""
        run = self._run
        with run.lock:
            if run.started >= run.max_commits:
                raise _DescribeRefused("bound")
        if usage_blocked() is not None:
            raise _DescribeRefused("budget")
        self._take_claim()
        text = self._stored_text()
        if text is not None:
            raise _AlreadyDescribed(text)
        self._take_slot()
        with run.lock:
            if run.started >= run.max_commits:
                raise _DescribeRefused("bound")
            if run.allow is not None and not run.allow():
                raise _DescribeRefused("allow")
            run.started += 1
        description = self._inner.describe(diff, subject=subject)
        if run.stop.is_set():
            raise _DescribeRefused("stopped")
        return description

    def _take_claim(self) -> None:
        key = (self._run.db_key, self._sha, self._path)
        with _claims_cond:
            while key in _claims:
                _claims_cond.wait(self._run.wait_sec())
            _claims.add(key)
            self._claim = key

    def _take_slot(self) -> None:
        slots = _DESCRIBE_SLOTS
        while not slots.acquire(timeout=self._run.wait_sec()):
            pass
        self._slot = slots

    def _stored_text(self) -> str | None:
        """The text stored meanwhile: the commit's, or a bulk commit's per-file one."""
        if self._path is not None:
            return _cached_file_description(self._sha, self._path)
        with get_session() as session:
            row = session.get(Commit, self._sha)
            return None if row is None else row.llm_description

    def release(self) -> None:
        """Release the slot and the claim, if taken."""
        if self._slot is not None:
            self._slot.release()
            self._slot = None
        if self._claim is not None:
            with _claims_cond:
                _claims.discard(self._claim)
                _claims_cond.notify_all()
            self._claim = None


def _describe_worker(run: _Run, inner: Any, repository: Repository) -> None:
    """One worker: pull commits newest first until the call must stop."""
    from whygraph.analyze import backfill_commit_description, backfill_file_description

    while (entry := run.next()) is not None:
        commit, bulk = entry
        guard = _GuardedDescriptor(
            run, inner, commit.sha, run.target_path if bulk else None
        )
        try:
            kind = _describe_one(
                run,
                commit,
                bulk,
                guard,
                repository,
                backfill_commit_description,
                backfill_file_description,
            )
        finally:
            guard.release()
        run.record(commit.sha, kind)


def _describe_one(
    run: _Run,
    commit: Commit,
    bulk: bool,
    guard: _GuardedDescriptor,
    repository: Repository,
    describe_commit: Callable[..., bool],
    describe_file: Callable[..., str | None],
) -> str:
    """Describe one commit; its class: ``described``, ``terminal`` or ``waiting``."""
    from whygraph.scan.analyze_crawler import _auth_failure

    try:
        if not bulk:
            done = describe_commit(commit, repository=repository, descriptor=guard)
            return "described" if done else "terminal"
        text = describe_file(
            commit, run.target_path, repository=repository, descriptor=guard
        )
    except _AlreadyDescribed as exc:
        # In-memory override for this request (bulk: the per-file text).
        commit.llm_description = exc.text
        return "described"
    except _DescribeRefused:
        return "waiting"
    except GitError as exc:
        _log.info("lazy description skipped for %s: %s", commit.sha[:12], exc)
        return "terminal"
    except Exception as exc:  # noqa: BLE001 - one bad commit must not poison the call
        if _auth_failure(exc) is not None:
            # Rejected credentials fail every call the same way: stop pulling.
            with run.lock:
                run.auth_failed = True
        _log.warning(
            "lazy LLM description backfill failed for %s: %s", commit.sha[:12], exc
        )
        return "waiting"
    if text is None:
        # The bulk commit did not touch the target path: the stub stays.
        return "terminal"
    # In-memory override for this request: the serializer and the rationale
    # prompt read commit.llm_description; the DB row keeps its bulk stub.
    commit.llm_description = text
    return "described"


def backfill_evidence_descriptions(
    items: list[CommitEvidence],
    *,
    target_path: str,
    allow: Callable[[], bool] | None = None,
    max_commits: int = MAX_BACKFILL_PER_CALL,
    wall_sec: float | None = BACKFILL_WALL_SEC,
    workers: int | None = None,
    on_start: Callable[[int], None] | None = None,
) -> DescribeOutcome:
    """Lazily backfill ``llm_description`` for the commits in ``items``, bounded.

    The MCP tools that consume the evidence call this once they're sure
    they actually need the description text — :func:`whygraph_evidence_for`
    before serializing, :func:`whygraph.mcp.rationale.whygraph_rationale_brief`
    only on a rationale-cache miss. Putting the call site in the tools (not
    in :func:`collect_evidence`) keeps the rationale-cache path free of LLM
    cost when it hits.

    Two regimes, split on the commit's file count
    (``analyze.large_commit_file_count``):

    * **Normal commits** — described whole-diff via
      :func:`~whygraph.analyze.backfill_commit_description` when their
      ``llm_description`` is still ``NULL``.
    * **Bulk commits** (imports / squash merges) — never described
      whole-diff. Instead the slice for ``target_path`` is described via
      :func:`~whygraph.analyze.backfill_file_description` (cached on the
      ``commit_file_change`` row) and written onto the in-memory commit's
      ``llm_description`` *for this request only*, so both the evidence
      serializer and the rationale prompt see the file-specific text
      while the DB ``commit`` row keeps its stub. If the bulk commit did
      not touch ``target_path`` (e.g. a rename predecessor), the stub is
      left in place. An already cached per-file description is applied
      without an LLM call and does not count against the bound.

    The commits are described by up to ``workers`` daemon threads pulling
    from one newest-first queue, each under its own copy of the caller's
    context. At most ``max_commits`` LLM calls start and none after
    ``wall_sec`` seconds; the caller waits for the workers until the wall
    and counts whatever has not finished as waiting. A describe already
    running finishes on its thread and is persisted and metered.

    Every LLM call passes a guard: the bound, the hard-stopped budget
    (:func:`~whygraph.core.usage.usage_blocked`), a claim per
    ``(db, sha, path)`` so two callers never describe the same commit
    twice, a re-read of the stored text, a process-wide cap of 8 running
    describes, and ``allow()`` last. A refusal leaves the commit waiting.

    Silently degrades when the configured analyze provider is unavailable —
    the commit keeps whatever ``llm_description`` it already had (a stub for
    bulk commits, ``None`` otherwise) and downstream consumers already gate
    on truthiness.

    Parameters
    ----------
    items : list[CommitEvidence]
        The evidence bundle whose descriptions to fill in, newest first.
    target_path : str
        The path the caller resolved the target to — the file used to
        slice bulk commits' diffs. For blame / blame-walked / area
        evidence this is the file the queried lines live in.
    allow : callable, optional
        A budget (the platform's org limit for agent requests): called
        once per commit just before its LLM call, after every other check,
        and that commit stays waiting when it returns ``False``. ``None``
        (default) describes everything the bound lets through.
    max_commits : int, optional
        How many LLM calls this call may start. Default
        :data:`MAX_BACKFILL_PER_CALL`; ``0`` describes none and only
        counts them (a tool's ``describe=False``).
    wall_sec : float or None, optional
        No description starts once this many seconds have passed since
        the call started describing, and the caller returns then. Default
        :data:`BACKFILL_WALL_SEC`; ``None`` means no wall (a background
        completion only).
    workers : int, optional
        How many describes run at once. ``None`` (default) uses
        ``analyze.max_workers``.
    on_start : callable, optional
        Called once, on the calling thread, with the number of commits
        this call is about to describe, before any worker starts, only
        when that number is positive (the rationale tool's progress step).

    Returns
    -------
    DescribeOutcome
        What was described, what can never be, and what is still waiting:
        ``outcome.left`` is what an MCP result reports as ``describing``.

    Notes
    -----
    Describes nothing when the bound project context has ``llm_allowed``
    false (a project viewer's portal request, M2f-1 plan section 4.6): a
    viewer never causes LLM spend, so every pending commit is waiting.
    A describe stops at the guard once the bound usage sink reports an
    exhausted hard-stopped budget (M2f-2 plan section 4.7).
    """
    from whygraph.core import get_config

    config = get_config()
    threshold = config.analyze.large_commit_file_count
    pending: list[tuple[Commit, bool]] = []
    applied = 0
    for item in items:
        commit = item.commit
        if commit.files_changed > threshold:
            cached = _cached_file_description(commit.sha, target_path)
            if cached is not None:
                # In-memory override for this request (see the docstring).
                commit.llm_description = cached
                applied += 1
            else:
                pending.append((commit, True))
        elif commit.llm_description is None:
            pending.append((commit, False))
    everything = frozenset(commit.sha for commit, _bulk in pending)
    unstarted = DescribeOutcome(
        described=applied, terminal=frozenset(), waiting=everything
    )
    if not pending:
        return unstarted
    ctx = current_project()
    if max_commits <= 0 or (ctx is not None and not ctx.llm_allowed):
        return unstarted
    # Lazy imports mirror the pattern in `whygraph.scan.child`
    # and keep the module's import-time surface free of analyze/LLM deps.
    from whygraph.analyze import LlmDescriptor
    from whygraph.services.llm import LlmError

    try:
        descriptor = LlmDescriptor.from_config(config)
    except LlmError as exc:
        _log.debug("skipping lazy LLM description backfill: %s", exc)
        return unstarted

    repository = Repository(repo_root())
    if on_start is not None:
        on_start(min(len(pending), max_commits))
    db_key = _db_key()
    run = _Run(
        pending,
        target_path=target_path,
        allow=allow,
        max_commits=max_commits,
        deadline=None if wall_sec is None else time.monotonic() + wall_sec,
        stop=_stop_event(db_key),
        db_key=db_key,
    )
    size = min(len(pending), max_commits, workers or config.analyze.max_workers)
    threads = [
        _spawn(lambda: _describe_worker(run, descriptor, repository))
        for _ in range(max(1, size))
    ]
    for thread in threads:
        thread.join(
            None if run.deadline is None else max(0.0, run.deadline - time.monotonic())
        )
    outcome = run.outcome(everything, applied)
    if outcome.waiting:
        _log.info("lazy LLM description backfill bounded: %d left", outcome.left)
    return outcome


def _cached_file_description(sha: str, path: str) -> str | None:
    """The stored per-file description of ``(sha, path)``, if any."""
    with get_session() as session:
        return session.exec(
            select(CommitFileChange.llm_description).where(
                CommitFileChange.commit_sha == sha,
                CommitFileChange.path == path,
            )
        ).first()


def _commit_dict(commit: Commit) -> dict:
    """Serialize a scanned commit to a JSON-ready dict.

    Notes
    -----
    ``llm_description`` leads deliberately. It is generated from the diff
    alone — the developer's commit message is never shown to that generator
    (see :meth:`whygraph.analyze.LlmDescriptor.describe`) — so it is the
    reliable account of what changed, while ``subject`` / ``body`` are human
    prose that may be terse, stale, or wrong. An agent anchors on the field it
    reads first, and for years that was ``subject``. The key **set** is
    unchanged, so this is not a contract change for the MCP tools.
    """
    return {
        "sha": commit.sha,
        "llm_description": commit.llm_description,
        "subject": commit.subject,
        "body": commit.body,
        "author_name": commit.author_name,
        "author_email": commit.author_email,
        "committed_at": commit.committed_at,
    }


@dataclass(frozen=True)
class ReviewScope:
    """Which review threads a response carries, and the file to check them on.

    Attributes
    ----------
    paths : frozenset[str]
        The target file and its rename aliases: a stored thread is in
        scope when its ``path`` is one of these exactly.
    current_lines : tuple[str, ...] or None
        The target file's current lines (split on ``"\\n"`` only, so line
        numbers match ``git blame``'s); ``()`` for a missing file and
        ``None`` when it could not be read (unsafe path, too large,
        binary, or a read error).
    """

    paths: frozenset[str]
    current_lines: tuple[str, ...] | None


def _current_file_lines(root: Path, path: str) -> tuple[str, ...] | None:
    """``path``'s lines under ``root`` for anchor checks (see :class:`ReviewScope`)."""
    try:
        file = check_inside(root, path)
    except UnsafePathError:
        return None
    try:
        with file.open("rb") as handle:
            data = handle.read(ANCHOR_FILE_MAX_BYTES + 1)
    except (FileNotFoundError, NotADirectoryError):
        return ()
    except OSError:
        return None
    if len(data) > ANCHOR_FILE_MAX_BYTES or b"\0" in data[:_BINARY_SNIFF_BYTES]:
        return None
    return tuple(data.decode("utf-8", errors="replace").split("\n"))


def review_scope(
    session: Session, root: Path, path: str, *, include_renames: bool = True
) -> ReviewScope:
    """The review-thread scope of one file target, computed once per request.

    Parameters
    ----------
    session : Session
        An open WhyGraph session (for the rename walk).
    root : Path
        The checkout the request blames under: ``repo_root()`` locally, the
        project's clone on the platform. The file is read only through
        :func:`~whygraph.core.safe_paths.check_inside`.
    path : str
        The target's file path, relative to ``root``.
    include_renames : bool, optional
        When ``True`` (default), threads on the file's earlier names (the
        default branch's renames, plus the current branch's) are in scope
        too; ``False`` keeps the exact path only.

    Returns
    -------
    ReviewScope
        The paths and the file's current lines (at most
        :data:`ANCHOR_FILE_MAX_BYTES`, decoded as UTF-8 with replacement).
    """
    paths = frozenset({path})
    if include_renames:
        # Lazy import: path_history reuses _linked_prs / _linked_issues from
        # this module, so an eager import would create a cycle.
        from .path_history import current_branch_scope, resolve_path_aliases

        aliases = resolve_path_aliases(
            session, path, current_branch=current_branch_scope()
        )
        paths = frozenset(aliases) or paths
    return ReviewScope(paths=paths, current_lines=_current_file_lines(root, path))


def _dict_entries(raw: str | None) -> list[dict]:
    """The dict entries of a JSON-list column (anything else dropped)."""
    return [entry for entry in _json_list(raw) if isinstance(entry, dict)]


def _without_trusted(entry: dict) -> dict:
    """``entry`` without the stored ``trusted`` flag (never sent to an agent)."""
    return {k: v for k, v in entry.items() if k != "trusted"}


def _bounded_bodies(entries: Sequence[dict], limit: int) -> list[dict]:
    """The first ``limit`` entries, each body clipped to :data:`PROSE_BODY_MAX_CHARS`."""
    return [
        {
            **_without_trusted(entry),
            "body": _clip(entry.get("body"), PROSE_BODY_MAX_CHARS),
        }
        for entry in entries[:limit]
    ]


def _thread_current(thread: dict, lines: tuple[str, ...] | None) -> bool | None:
    """Whether a stored thread's anchor occurs exactly once in ``lines`` (R22)."""
    anchor = thread.get("anchor")
    anchor_lines = anchor.get("lines") if isinstance(anchor, dict) else None
    if not anchor_lines or not isinstance(anchor_lines, list):
        return None
    return anchor_status(anchor_lines, lines)


def _scoped_threads(
    stored: Sequence[dict], scope: ReviewScope
) -> tuple[list[dict], int]:
    """The in-scope threads in the wire shape, and how many are elsewhere.

    At most :data:`PR_COMMENTS_MAX` comments in total, each clipped to
    :data:`PROSE_BODY_MAX_CHARS`; once they are used up, later threads are
    left out. The stored ``anchor`` is not emitted; ``current`` is.
    """
    inside = [t for t in stored if t.get("path") in scope.paths]
    out: list[dict] = []
    room = PR_COMMENTS_MAX
    for thread in inside:
        if room <= 0:
            break
        comments = [c for c in thread.get("comments") or [] if isinstance(c, dict)]
        kept = _bounded_bodies(comments, room)
        room -= len(kept)
        total = thread.get("comments_total")
        out.append(
            {
                "path": thread.get("path"),
                "original_line": thread.get("original_line"),
                "resolved": thread.get("resolved"),
                "outdated": thread.get("outdated"),
                "current": _thread_current(thread, scope.current_lines),
                "comments": kept,
                "comments_total": total if isinstance(total, int) else len(comments),
            }
        )
    return out, len(stored) - len(inside)


def _pr_dict(pr: PullRequest, scope: ReviewScope | None = None) -> dict:
    """Serialize a pull request to a JSON-ready dict.

    Parameters
    ----------
    pr : PullRequest
        The row.
    scope : ReviewScope or None, optional
        Which review threads to emit. ``None`` (default) emits none
        (``review_threads`` ``[]``, ``review_threads_elsewhere`` ``0``).

    Returns
    -------
    dict
        The existing keys, then always, in this order: ``review_summaries``
        (as stored), ``review_threads`` (the stored threads whose ``path``
        is in ``scope.paths``, each with ``current``: ``True`` when the
        code it was written about occurs exactly once in today's file,
        ``False`` when it is gone, ``None`` when it occurs several times or
        the thread or the file has no anchor / lines; the stored ``anchor``
        is not emitted), ``review_threads_elsewhere`` (stored threads on
        other paths) and ``review_threads_total`` (GitHub's count, or the
        stored list's length on a row not re-crawled yet; never ``None``).

    Notes
    -----
    ``commit_titles`` and ``comments`` are emitted **uncapped**: the
    consumer of ``whygraph_evidence_for`` is an agent that can handle the
    full lists. The review discussion is **bounded per PR**: at most
    :data:`PR_COMMENTS_MAX` review summaries and :data:`PR_COMMENTS_MAX`
    thread comments in total, each body clipped to
    :data:`PROSE_BODY_MAX_CHARS`; :func:`evidence_dicts` also caps it per
    response. The size caps in :class:`RationaleConfig` apply only to the
    LLM *rationale prompt* (see ``analyze.rationale_generator._format_pr``)
    and the ``detail="full"`` prose, not to this raw output.
    """
    stored = _dict_entries(pr.review_threads)
    threads, elsewhere = ([], 0) if scope is None else _scoped_threads(stored, scope)
    total = pr.review_threads_total
    return {
        "number": pr.number,
        "title": pr.title,
        "body": pr.body,
        "state": pr.state,
        "merged_at": pr.merged_at,
        "author": pr.author,
        "html_url": pr.html_url,
        "labels": _json_list(pr.labels),
        "commit_titles": _json_list(pr.commit_titles),
        "comments": [
            _without_trusted(c) if isinstance(c, dict) else c
            for c in _json_list(pr.comments)
        ],
        "review_summaries": _bounded_bodies(
            _dict_entries(pr.review_summaries), PR_COMMENTS_MAX
        ),
        "review_threads": threads,
        "review_threads_elsewhere": elsewhere,
        "review_threads_total": len(stored) if total is None else total,
    }


def _issue_dict(issue: Issue) -> dict:
    """Serialize an issue to a JSON-ready dict.

    ``comments`` holds the stored comments (at most
    :data:`PR_COMMENTS_MAX`, bodies clipped to :data:`PROSE_BODY_MAX_CHARS`);
    ``comments_total`` is GitHub's count (it includes comments the crawl did
    not store), or the stored list's length on a row not re-crawled yet.
    """
    comments = _dict_entries(issue.comments)
    total = issue.comments_total
    return {
        "number": issue.number,
        "title": issue.title,
        "body": issue.body,
        "state": issue.state,
        "author": issue.author,
        "html_url": issue.html_url,
        "labels": _json_list(issue.labels),
        "comments": _bounded_bodies(comments, PR_COMMENTS_MAX),
        "comments_total": len(comments) if total is None else total,
    }


def hunk_lines(hunk: BlameHunk) -> tuple[tuple[int, int], ...] | None:
    """The working-tree line ranges ``hunk`` owns, merged and sorted.

    Read off ``hunk.origins`` (``final_start`` plus the range length);
    ``None`` for a hunk without origins.
    """
    spans = sorted(
        (o.final_start, o.final_start + (o.end - o.start)) for o in hunk.origins
    )
    if not spans:
        return None
    merged = [spans[0]]
    for start, end in spans[1:]:
        if start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return tuple(merged)


def _evidence_dict(item: CommitEvidence, scope: ReviewScope | None = None) -> dict:
    """Serialize one :class:`CommitEvidence` to a JSON-ready dict.

    ``scope`` selects the PRs' review threads (see :func:`_pr_dict`). A
    response of several items is built with :func:`evidence_dicts`, which
    also fills each PR's and issue's discussion only once.
    """
    return {
        "commit": _commit_dict(item.commit),
        "pull_requests": [_pr_dict(pr, scope) for pr in item.pull_requests],
        "issues": [_issue_dict(issue) for issue in item.issues],
        "source": item.source,
    }


_PR_DISCUSSION_KEYS = ("review_summaries", "review_threads")
"""A PR's list keys :func:`evidence_dicts` fills once per response."""

_ISSUE_DISCUSSION_KEYS = ("comments",)
"""An issue's list keys :func:`evidence_dicts` fills once per response."""


def _body_chars(entry: dict) -> int:
    """Characters of an entry's ``body`` (0 for a non-string)."""
    body = entry.get("body")
    return len(body) if isinstance(body, str) else 0


def _within_budget(entry: dict, keys: Sequence[str], room: int) -> int:
    """Trim ``entry``'s list ``keys`` in place to ``room`` body characters.

    Entries are kept in order until one does not fit; from then on every
    list is emptied (a thread keeps the comments that fit, and is dropped
    when none did). Returns the room left, ``-1`` once the budget is spent.
    """
    for key in keys:
        kept: list[dict] = []
        for value in entry.get(key) or []:
            if room < 0:
                break
            if key != "review_threads":
                size = _body_chars(value)
                if size > room:
                    room = -1
                    break
                kept.append(value)
                room -= size
                continue
            comments: list[dict] = []
            for comment in value.get("comments") or []:
                size = _body_chars(comment)
                if size > room:
                    room = -1
                    break
                comments.append(comment)
                room -= size
            if comments or not value.get("comments"):
                kept.append({**value, "comments": comments})
        entry[key] = kept
    return room


def evidence_dicts(
    items: Sequence[CommitEvidence], scope: ReviewScope | None
) -> list[dict]:
    """Serialize a response's evidence items, each discussion once.

    Parameters
    ----------
    items : Sequence[CommitEvidence]
        The bundle, in response order.
    scope : ReviewScope or None
        The review-thread scope of the target file (:func:`review_scope`);
        ``None`` emits no threads.

    Returns
    -------
    list[dict]
        One :func:`_evidence_dict` per item, except that (a) a PR's
        ``review_summaries`` / ``review_threads`` and an issue's
        ``comments`` are filled only on that PR's or issue's first
        occurrence and are ``[]`` on repeats (the integer keys are always
        filled; a PR's existing ``comments`` key is unchanged), and (b) the
        bodies in those lists are capped at
        :data:`DISCUSSION_RESPONSE_MAX_CHARS` per response, filled in item
        order: once spent, later PRs and issues get empty lists with their
        totals kept (plan 62 R18).
    """
    room = DISCUSSION_RESPONSE_MAX_CHARS
    first_prs: dict[int, dict] = {}
    seen_issues: set[int] = set()
    out: list[dict] = []
    for item in items:
        prs: list[dict] = []
        for pr in item.pull_requests:
            first = first_prs.get(pr.number)
            if first is None:
                entry = _pr_dict(pr, scope)
                room = _within_budget(entry, _PR_DISCUSSION_KEYS, room)
                first_prs[pr.number] = entry
            else:
                # A repeat: no thread or anchor work, the counts of the first.
                entry = _pr_dict(pr)
                entry["review_summaries"] = []
                for key in ("review_threads_elsewhere", "review_threads_total"):
                    entry[key] = first[key]
            prs.append(entry)
        issues: list[dict] = []
        for issue in item.issues:
            entry = _issue_dict(issue)
            if issue.number in seen_issues:
                entry["comments"] = []
            else:
                seen_issues.add(issue.number)
                room = _within_budget(entry, _ISSUE_DISCUSSION_KEYS, room)
            issues.append(entry)
        out.append(
            {
                "commit": _commit_dict(item.commit),
                "pull_requests": prs,
                "issues": issues,
                "source": item.source,
            }
        )
    return out


# ---------------------------------------------------------------------------
# The MCP item shapes (plan section 5.4): compact by default, full on request
# ---------------------------------------------------------------------------


def _link_ref(kind: str, entry: dict) -> dict:
    """A PR or issue as a compact link: number, title, URL and its resource."""
    number = entry.get("number")
    return {
        "number": number,
        "title": entry.get("title"),
        "html_url": entry.get("html_url"),
        "resource": f"whygraph://{kind}/{number}",
    }


def _clip(text: object, max_chars: int) -> object:
    """``text`` cut to ``max_chars`` (marked with ``...``); non-strings unchanged."""
    if isinstance(text, str) and len(text) > max_chars:
        return text[:max_chars] + "..."
    return text


def _body_overflow(body: object) -> int:
    """Characters of ``body`` past :data:`PROSE_BODY_MAX_CHARS` (0 for a non-string)."""
    if isinstance(body, str):
        return max(0, len(body) - PROSE_BODY_MAX_CHARS)
    return 0


def _dicts(values: object) -> list[dict]:
    """The dict entries of a wire list (``[]`` for a missing or odd value)."""
    if not isinstance(values, list):
        return []
    return [value for value in values if isinstance(value, dict)]


def _capped_comments(entries: list[dict], caps: RationaleConfig) -> list[dict]:
    """The first ``pr_discussion_max_comments``, clipped to ``pr_comment_max_chars``."""
    return [
        {**c, "body": _clip(c.get("body"), caps.pr_comment_max_chars)}
        for c in entries[: caps.pr_discussion_max_comments]
    ]


def _capped_threads(threads: list[dict], caps: RationaleConfig) -> tuple[list, int]:
    """Threads with their comments up to ``pr_discussion_max_comments`` in total.

    Each comment is clipped to ``pr_comment_max_chars``; a thread left with
    no comment once the cap is used up is dropped. Returns the threads and
    how many comments the cap cut.
    """
    room = caps.pr_discussion_max_comments
    out: list[dict] = []
    cut = 0
    for thread in threads:
        comments = _dicts(thread.get("comments"))
        kept = comments[: max(0, room)]
        room -= len(kept)
        cut += len(comments) - len(kept)
        if kept or not comments:
            out.append(
                {
                    **thread,
                    "comments": [
                        {**c, "body": _clip(c.get("body"), caps.pr_comment_max_chars)}
                        for c in kept
                    ],
                }
            )
    return out, cut


def _pr_prose(pr: dict, caps: RationaleConfig) -> dict:
    """One PR's ``full`` entry: capped body and discussion, the roster, ``omitted``.

    ``text`` holds the body, the first ``pr_discussion_max_comments``
    conversation comments and review summaries, and the in-scope review
    threads with up to ``pr_discussion_max_comments`` comments in total,
    every comment clipped to ``pr_comment_max_chars``. ``omitted`` (only
    when anything was left out) counts what those caps cut and the review
    threads on other files (``review_threads_elsewhere``).
    """
    comments = _dicts(pr.get("comments"))
    summaries = _dicts(pr.get("review_summaries"))
    threads, thread_cut = _capped_threads(_dicts(pr.get("review_threads")), caps)
    titles = list(pr.get("commit_titles") or [])
    body = pr.get("body")
    out: dict = {
        "text": {
            "body": _clip(body, PROSE_BODY_MAX_CHARS),
            "comments": _capped_comments(comments, caps),
            "review_summaries": _capped_comments(summaries, caps),
            "review_threads": threads,
        },
        "commit_titles": titles[: caps.pr_roster_max_commits],
    }
    elsewhere = pr.get("review_threads_elsewhere")
    omitted = {
        "comments": len(comments) - len(out["text"]["comments"]),
        "commit_titles": len(titles) - len(out["commit_titles"]),
        "body_chars": _body_overflow(body),
        "review_summaries": len(summaries) - len(out["text"]["review_summaries"]),
        "review_comments": thread_cut,
        "review_threads_elsewhere": elsewhere if isinstance(elsewhere, int) else 0,
    }
    if any(omitted.values()):
        out["omitted"] = omitted
    return out


def _issue_prose(issue: dict, caps: RationaleConfig) -> dict:
    """One issue's ``full`` entry: capped body and comments, ``omitted`` when cut.

    ``text.comments`` holds the first ``pr_discussion_max_comments``
    comments, each clipped to ``pr_comment_max_chars``.
    """
    body = issue.get("body")
    comments = _dicts(issue.get("comments"))
    kept = _capped_comments(comments, caps)
    out: dict = {"text": {"body": _clip(body, PROSE_BODY_MAX_CHARS), "comments": kept}}
    omitted = {
        "body_chars": _body_overflow(body),
        "comments": len(comments) - len(kept),
    }
    if any(omitted.values()):
        out["omitted"] = omitted
    return out


def _discussion_size(entry: dict) -> int:
    """How much discussion a PR's or issue's copy carries (see :func:`shape_evidence`)."""
    return sum(
        len(value) if isinstance(value, list) else 0
        for value in (
            entry.get("review_summaries"),
            entry.get("review_threads"),
            entry.get("comments"),
        )
    )


def shape_evidence_item(item: dict, detail: Detail = "compact") -> dict:
    """One evidence item in the shape the MCP tools return.

    Parameters
    ----------
    item : dict
        An item in the nested shape of :func:`_evidence_dict` (the
        ``/api/v1`` wire shape, also what the Explorer reads), optionally
        with ``lines`` and ``push_status``. Missing keys read as ``None``,
        so an older platform's answer still shapes.
    detail : {"compact", "full"}, optional
        ``"compact"`` (default): ``sha``, ``llm_description``,
        ``subject``, ``author``, ``date``, ``lines``, ``source`` and the
        linked PRs and issues as ``{number, title, html_url, resource}``.
        ``"full"`` adds the commit ``body`` under ``text``; the PR and
        issue prose is not on the item but in the top-level maps
        :func:`shape_evidence` builds, once per number.

    Returns
    -------
    dict
        The shaped item; ``push_status`` is kept when the input has one.
    """
    commit = item.get("commit") or {}
    out = {
        "sha": commit.get("sha"),
        "llm_description": commit.get("llm_description"),
        "subject": commit.get("subject"),
        "author": commit.get("author_name"),
        "date": commit.get("committed_at"),
        "lines": item.get("lines"),
        "source": item.get("source"),
    }
    if "push_status" in item:
        out["push_status"] = item["push_status"]
    out["pull_requests"] = [
        _link_ref("pr", pr) for pr in item.get("pull_requests") or []
    ]
    out["issues"] = [_link_ref("issue", issue) for issue in item.get("issues") or []]
    if detail == "full":
        out["text"] = {"body": commit.get("body")}
    return out


def shape_evidence(items: list[dict], detail: Detail = "compact") -> dict:
    """Evidence items in the shape the MCP tools return, PR / issue prose once.

    Parameters
    ----------
    items : list of dict
        Items in the nested shape :func:`shape_evidence_item` takes.
    detail : {"compact", "full"}, optional
        ``"compact"`` (default) returns only ``evidence``. ``"full"`` also
        returns ``pull_requests`` and ``issues``: maps keyed by the number
        as a string, one entry per PR or issue however many items link it
        (the copy with the most discussion wins, the first on a tie: a
        response fills a discussion once, and a linked project's merge
        re-sorts items). A PR entry holds the untrusted prose under
        ``text`` (its ``body`` clipped to :data:`PROSE_BODY_MAX_CHARS`; its
        first ``pr_discussion_max_comments`` comments and review summaries
        and its in-scope review threads with that many comments in total,
        each clipped to ``pr_comment_max_chars``), its first
        ``pr_roster_max_commits`` ``commit_titles`` and, when anything was
        left out, ``omitted`` (``comments``, ``commit_titles``,
        ``body_chars``, ``review_summaries``, ``review_comments``,
        ``review_threads_elsewhere``); an issue entry holds ``text.body``
        and ``text.comments`` (capped the same way) and ``omitted``
        (``body_chars``, ``comments``) when cut.

    Returns
    -------
    dict
        ``{"evidence": [...]}``, plus ``pull_requests`` and ``issues`` for
        ``"full"``.
    """
    out: dict = {"evidence": [shape_evidence_item(i, detail) for i in items]}
    if detail != "full":
        return out
    from whygraph.core import get_config

    caps = get_config().rationale
    prs: dict[str, tuple[int, dict]] = {}
    issues: dict[str, tuple[int, dict]] = {}
    for item in items:
        for kind, best in (("pull_requests", prs), ("issues", issues)):
            for entry in item.get(kind) or []:
                key = str(entry.get("number"))
                size = _discussion_size(entry)
                if key not in best or size > best[key][0]:
                    best[key] = (size, entry)
    out["pull_requests"] = {key: _pr_prose(pr, caps) for key, (_, pr) in prs.items()}
    out["issues"] = {
        key: _issue_prose(issue, caps) for key, (_, issue) in issues.items()
    }
    return out


# ---------------------------------------------------------------------------
# Linked projects: the platform answers for the pushed SHAs
# ---------------------------------------------------------------------------

PUSH_UNCOMMITTED = "uncommitted"
"""The lines are not committed yet, so no SHA exists to ask about."""

PUSH_NOT_PUSHED = "not_pushed"
"""The owning commit is in this checkout only - no ``origin/*`` ref holds it."""

PUSH_NOT_ON_DEFAULT = "not_on_default_branch"
"""The owning commit is pushed, but not on the branch the platform scans."""

PUSH_PENDING_SCAN = "pending_scan"
"""Pushed and on the default branch, but the platform has not scanned it yet."""

LOCAL_SOURCE = "local"
"""The ``source`` of an evidence item built from blame alone (no platform row)."""

_EPOCH = datetime.min.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class PushSplit:
    """Blame hunks divided by what a platform can be told about them.

    Nothing a platform is not already holding may leave the machine (M2e
    plan section 0.2 #8), so only :attr:`pushed` is ever sent.

    Attributes
    ----------
    pushed : tuple[BlameHunk, ...]
        Committed hunks some ``origin/*`` ref contains, in blame order -
        the ones the platform may be asked about.
    on_default : frozenset[str]
        Which of those SHAs the default-branch remote ref contains. A
        pushed SHA the platform does not know is ``pending_scan`` when it
        is on the default branch and ``not_on_default_branch`` otherwise.
    local : tuple[tuple[BlameHunk, str], ...]
        The hunks that stay here, each with its ``push_status``
        (:data:`PUSH_UNCOMMITTED` or :data:`PUSH_NOT_PUSHED`), in blame
        order.
    """

    pushed: tuple[BlameHunk, ...] = ()
    on_default: frozenset[str] = frozenset()
    local: tuple[tuple[BlameHunk, str], ...] = ()


def default_remote_refs(repo: Repository) -> tuple[str, ...]:
    """The full remote-tracking refs of ``repo``'s default branch.

    :attr:`Repository.default_branch_refs` answers in full refnames, local
    branches (``refs/heads/*``) included. Only the remote-tracking entries
    are kept: a local branch says nothing about what has been pushed.

    Returns
    -------
    tuple[str, ...]
        ``("refs/remotes/origin/main",)``, or empty when the default
        branch does not resolve (the caller must read that as "cannot
        judge", never as "off the default branch").
    """
    return tuple(r for r in repo.default_branch_refs if r.startswith("refs/remotes/"))


def split_by_push_status(repo: Repository, hunks: Sequence[BlameHunk]) -> PushSplit:
    """Classify blamed ``hunks`` by whether the platform can see them.

    Purely local: the ``origin/*`` refs as the last fetch left them, never
    a network call (M2e plan section 0.1 #2 - no fetch on demand).

    Parameters
    ----------
    repo : Repository
        The developer's checkout.
    hunks : Sequence[BlameHunk]
        A working-tree blame of the target.

    Returns
    -------
    PushSplit
        The sendable hunks, which of them are on the default branch, and
        the ones that stay local with their labels.

    Notes
    -----
    When the default branch does not resolve (:func:`default_remote_refs`
    is empty) every pushed hunk counts as on-default, so an unknown SHA
    reads as ``pending_scan`` rather than being mislabelled as living on
    another branch.
    """
    default = set(default_remote_refs(repo))
    pushed: list[BlameHunk] = []
    on_default: set[str] = set()
    local: list[tuple[BlameHunk, str]] = []
    for hunk in hunks:
        if hunk.is_uncommitted:
            local.append((hunk, PUSH_UNCOMMITTED))
            continue
        refs = repo.remote_refs_containing(hunk.sha)
        if not refs:
            local.append((hunk, PUSH_NOT_PUSHED))
            continue
        pushed.append(hunk)
        if not default or default & set(refs):
            on_default.add(hunk.sha)
    return PushSplit(tuple(pushed), frozenset(on_default), tuple(local))


def path_tracked_at(repo: Repository, path: str, revs: Sequence[str]) -> bool:
    """Whether ``path`` is tracked at any of ``revs``.

    Parameters
    ----------
    repo : Repository
        The checkout.
    path : str
        A repository-relative path.
    revs : Sequence[str]
        Revisions known to be pushed (a remote-tracking ref, or a pushed
        commit SHA).

    Returns
    -------
    bool
        ``True`` as soon as one of them tracks it; ``False`` for none, for
        no revisions at all, or when ``git`` fails.
    """
    for rev in revs:
        try:
            if repo.tracked_paths(rev, path):
                return True
        except GitError:
            return False
    return False


def pushed_target(repo: Repository, target: Target, split: PushSplit) -> Target | None:
    """``target`` reduced to what may be sent to the platform.

    Two fields are privileged. The **path** goes only when it is tracked
    at a pushed revision; when it is not (a file renamed or added locally
    and not pushed) the path of a pushed hunk's own origin takes its place,
    because that path exists in a commit the platform already holds. The
    **qualified name** goes only when the target's first line - the symbol's
    declaration - blames to a pushed SHA.

    Parameters
    ----------
    repo : Repository
        The checkout.
    target : Target
        The locally resolved target.
    split : PushSplit
        Its classified hunks.

    Returns
    -------
    Target or None
        The target to send, or ``None`` when nothing may be sent (no
        pushed hunk, or no pushed path to name it by) - in which case no
        request is made at all.
    """
    if not split.pushed:
        return None
    path = _pushed_path(repo, target.path, split)
    if path is None:
        return None
    return Target(
        path=path,
        line_start=target.line_start,
        line_end=target.line_end,
        qualified_name=(
            target.qualified_name if _declaration_pushed(target, split) else None
        ),
    )


def _pushed_path(repo: Repository, path: str, split: PushSplit) -> str | None:
    """``path`` when a pushed rev tracks it, else a pushed hunk's origin path."""
    revs = [*default_remote_refs(repo)[:1], split.pushed[0].sha]
    if path_tracked_at(repo, path, revs):
        return path
    for hunk in split.pushed:
        for origin in hunk.origins:
            return origin.path
    return None


def _declaration_pushed(target: Target, split: PushSplit) -> bool:
    """Whether ``target``'s first line is owned by a pushed commit.

    Read off the blame that produced ``split``: an origin range starting at
    working-tree line ``final_start`` covers as many lines as it spans at
    its own commit. A target with no name, or a line no pushed origin
    claims, answers ``False`` - the conservative direction.
    """
    if target.qualified_name is None:
        return False
    line = target.line_start
    for hunk in split.pushed:
        for origin in hunk.origins:
            if (
                origin.final_start
                <= line
                <= origin.final_start + (origin.end - origin.start)
            ):
                return True
    return False


def local_push_status(repo: Repository, sha: str) -> str | None:
    """Why the platform could not answer for ``sha``, judged locally.

    Parameters
    ----------
    repo : Repository
        The checkout.
    sha : str
        A full commit SHA.

    Returns
    -------
    str or None
        One of :data:`PUSH_NOT_PUSHED`, :data:`PUSH_PENDING_SCAN`,
        :data:`PUSH_NOT_ON_DEFAULT`, or ``None`` when the commit is not in
        this checkout either.
    """
    if not repo.has_commit(sha):
        return None
    refs = repo.remote_refs_containing(sha)
    if not refs:
        return PUSH_NOT_PUSHED
    default = set(default_remote_refs(repo))
    if not default or default & set(refs):
        return PUSH_PENDING_SCAN
    return PUSH_NOT_ON_DEFAULT


def local_evidence_dict(hunk: BlameHunk, push_status: str) -> dict:
    """An evidence item built from blame alone, for a SHA the platform lacks.

    Parameters
    ----------
    hunk : BlameHunk
        The blamed hunk (its porcelain metadata is all there is).
    push_status : str
        Why the platform has nothing for it.

    Returns
    -------
    dict
        The shape of :func:`_evidence_dict` with ``source: "local"``, a
        null ``llm_description`` (nothing generated it) and no PRs or
        issues (those live in the platform's database), plus
        ``push_status``.
    """
    return {
        "commit": {
            "sha": hunk.sha,
            "llm_description": None,
            "subject": hunk.summary or "",
            "body": "",
            "author_name": hunk.author_name,
            "author_email": hunk.author_email,
            "committed_at": hunk.committed_at,
        },
        "pull_requests": [],
        "issues": [],
        "source": LOCAL_SOURCE,
        "lines": [list(r) for r in hunk_lines(hunk) or ()] or None,
        "push_status": push_status,
    }


def _parsed_time(value: object) -> datetime:
    """``value`` as an aware datetime; the epoch floor for anything unusable.

    The two sides time-stamp differently - the platform's rows carry
    ``git``'s ``%cI`` with the committer's offset, a blame hunk carries UTC -
    so the merged list must sort on parsed instants, not on strings.
    """
    if not isinstance(value, str) or not value:
        return _EPOCH
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return _EPOCH
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def merge_linked_evidence(
    platform_items: Sequence[dict],
    unknown_shas: Sequence[str],
    split: PushSplit,
    *,
    limit: int,
) -> list[dict]:
    """Merge a platform's evidence with the locally labelled hunks.

    Parameters
    ----------
    platform_items : Sequence[dict]
        What the platform answered (empty when it was not asked, or could
        not be reached).
    unknown_shas : Sequence[str]
        The sent SHAs it has no row for.
    split : PushSplit
        The classification the request was built from.
    limit : int
        Cap on the merged list.

    Returns
    -------
    list[dict]
        Newest first by parsed timestamp, one entry per SHA - a platform
        item always beats a locally built one - capped at ``limit``. As in
        :func:`evidence_from_hunks`, line-level items (``local`` counts as
        one) come first and ``area`` items fill only the remaining slots;
        past ``limit`` line-level items the cut keeps the lines' origin.
    """
    by_sha: dict[str, dict] = {}
    for item in platform_items:
        sha = (item.get("commit") or {}).get("sha")
        if isinstance(sha, str) and sha not in by_sha:
            by_sha[sha] = item
    pushed = {hunk.sha: hunk for hunk in split.pushed}
    for sha in unknown_shas:
        hunk = pushed.get(sha)
        if hunk is None or sha in by_sha:
            continue
        by_sha[sha] = local_evidence_dict(
            hunk,
            PUSH_PENDING_SCAN if sha in split.on_default else PUSH_NOT_ON_DEFAULT,
        )
    for hunk, push_status in split.local:
        by_sha.setdefault(hunk.sha, local_evidence_dict(hunk, push_status))
    for hunk in (*split.pushed, *(h for h, _ in split.local)):
        item = by_sha.get(hunk.sha)
        if item is not None and "lines" not in item:
            item["lines"] = [list(r) for r in hunk_lines(hunk) or ()] or None
    items = sorted(
        by_sha.values(),
        key=lambda item: _parsed_time((item.get("commit") or {}).get("committed_at")),
        reverse=True,
    )
    return _keep_origin(
        items,
        limit,
        source_of=lambda item: item.get("source"),
        is_dated=lambda item: (
            _parsed_time((item.get("commit") or {}).get("committed_at")) != _EPOCH
        ),
        line_level=_LINE_LEVEL_SOURCES | {LOCAL_SOURCE},
    )


def blame_target(repo: Repository, target: Target) -> tuple[BlameHunk, ...]:
    """Blame ``target``'s range in the working tree, as a tool error on failure."""
    try:
        return repo.blame(target.path, target.line_start, target.line_end)
    except GitError as exc:
        raise WhyGraphError.wrap("git blame failed", exc, code="blame_failed")


def linked_evidence(remote: RemoteProject, target: Target, *, limit: int) -> dict:
    """``whygraph_evidence_for``'s answer for a project linked to a platform.

    Blames the working tree here, sends only the pushed hunks, and labels
    everything the platform could not account for with its
    ``push_status``. Never opens a local WhyGraph database, never
    backfills a description and never touches the rationale cache - a
    linked project has none of the three.

    Parameters
    ----------
    remote : RemoteProject
        The project's platform.
    target : Target
        The resolved target.
    limit : int
        Cap on the evidence items.

    Returns
    -------
    dict
        ``{"target", "evidence", "describing", "platform"}`` with items in
        the nested shape; ``describing`` is always ``0`` (descriptions
        are the platform's). ``platform.answered`` is ``False`` when the
        platform did not account for the pushed hunks (nothing pushed to
        ask about, or the call failed offline / revoked / removed), so
        the ``pending_scan`` / ``not_on_default_branch`` labels are local
        guesses.
    """
    repo = Repository(repo_root())
    split = split_by_push_status(repo, blame_target(repo, target))
    sendable = pushed_target(repo, target, split)
    items: list[dict] = []
    unknown: list[str] = [hunk.sha for hunk in split.pushed]
    answered = False
    if sendable is not None:
        try:
            items, unknown = remote.evidence(sendable, split.pushed, limit)
            answered = True
        except RemoteError:
            # Offline, revoked or removed: the agent still gets blame, with
            # every pushed SHA labelled from the local refs.
            items, unknown = [], [hunk.sha for hunk in split.pushed]
    return {
        "target": target_dict(target),
        "evidence": merge_linked_evidence(items, unknown, split, limit=limit),
        "describing": 0,
        "platform": {**platform_block(remote), "answered": answered},
    }


def evidence_payload(
    path: str | None = None,
    line_start: int | None = None,
    line_end: int | None = None,
    qualified_name: str | None = None,
    limit: int = 20,
    describe: bool = True,
) -> dict:
    """Historical evidence for a chunk of code, items in the nested shape.

    The body of :func:`whygraph_evidence_for` before its items are shaped,
    and what the Explorer's Evidence tab reads (``item.commit.sha``).

    Parameters
    ----------
    path, line_start, line_end, qualified_name
        The target (see :func:`~whygraph.mcp.targets.resolve_target`).
    limit : int, optional
        Cap on the evidence items. Default 20.
    describe : bool, optional
        Backfill missing commit descriptions, bounded by
        :data:`MAX_BACKFILL_PER_CALL` / :data:`BACKFILL_WALL_SEC`
        (default). ``False`` never calls an LLM.

    Returns
    -------
    dict
        ``{"target", "evidence", "describing"}``: items in the
        :func:`evidence_dicts` shape (review threads scoped to the target's
        file and its rename aliases) plus ``lines``; ``describing`` counts
        the commits still waiting for a description (the bound, a refusal,
        a failure, or ``describe=False``), never one that cannot get one. A project linked to a WhyGraph platform is
        answered by :func:`linked_evidence`, which adds a ``platform``
        block.

    Raises
    ------
    WhyGraphError
        A bad ``limit`` or target, or a failing blame.
    """
    _log.debug(
        "whygraph_evidence_for called: path=%r line_start=%r line_end=%r "
        "qualified_name=%r limit=%d",
        path,
        line_start,
        line_end,
        qualified_name,
        limit,
    )
    if limit < 1:
        raise WhyGraphError("limit must be >= 1")
    target = resolve_target(
        path=path,
        line_start=line_start,
        line_end=line_end,
        qualified_name=qualified_name,
    )
    ctx = current_project()
    if ctx is not None and ctx.remote is not None:
        return linked_evidence(ctx.remote, target, limit=limit)
    evidence = collect_evidence(target, limit=limit)
    describing = backfill_evidence_descriptions(
        evidence,
        target_path=target.path,
        max_commits=MAX_BACKFILL_PER_CALL if describe else 0,
    ).left
    with get_session() as session:
        scope = review_scope(session, repo_root(), target.path)
    return {
        "target": target_dict(target),
        "evidence": [
            {**entry, "lines": [list(r) for r in item.lines or ()] or None}
            for entry, item in zip(evidence_dicts(evidence, scope), evidence)
        ],
        "describing": describing,
    }


def whygraph_evidence_for(
    path: PathInput = None,
    line_start: int | None = None,
    line_end: int | None = None,
    qualified_name: QualifiedNameInput = None,
    limit: Annotated[int, Field(ge=1, le=100)] = 10,
    detail: Detail = "compact",
    describe: bool = True,
) -> EvidenceToolResult:
    """MCP tool — historical evidence for a chunk of code.

    See :data:`~whygraph.mcp.descriptions.EVIDENCE_FOR_DESCRIPTION` for the agent-facing summary.

    :func:`evidence_payload` with its items passed through
    :func:`shape_evidence` at ``detail``. For a project linked to a
    WhyGraph platform the answer comes from :func:`linked_evidence`
    instead, and carries a ``platform`` block.
    """
    result = evidence_payload(
        path=path,
        line_start=line_start,
        line_end=line_end,
        qualified_name=qualified_name,
        limit=limit,
        describe=describe,
    )
    return {**result, **shape_evidence(result["evidence"], detail)}


def register(mcp: FastMCP) -> None:
    """Attach the evidence tool to an MCP server."""
    mcp.tool(
        name="whygraph_evidence_for",
        title=EVIDENCE_FOR_ANNOTATIONS.title,
        description=EVIDENCE_FOR_DESCRIPTION,
        annotations=EVIDENCE_FOR_ANNOTATIONS,
    )(log_tool_errors(structured(EvidenceToolResult)(whygraph_evidence_for)))
