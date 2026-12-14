"""The ``whygraph_rationale_brief`` MCP tool.

Gathers the historical evidence for a code chunk (reusing
:func:`whygraph.mcp.evidence.collect_evidence`), optionally enriches it
with the target symbol's CodeGraph context, and asks the configured LLM to
synthesize a structured rationale card.
"""

from __future__ import annotations

import contextvars
import dataclasses
import functools
import json
import logging
import re
import threading
import time
from collections.abc import Callable, Collection, Sequence
from pathlib import Path
from typing import Annotated, Any, Literal, TypedDict

import anyio.from_thread
from mcp.server.fastmcp import Context, FastMCP
from pydantic import Field
from sqlmodel import col, select

from whygraph.analyze import AnalyzeError, RationaleGenerator, card_bundle_for
from whygraph.analyze.card_bundle import (
    DEFAULT_LEVEL,
    LEVELS,
    LINE_LEVEL_SOURCES,
    CardBundle,
)
from whygraph.core import get_config
from whygraph.core.context import current_project
from whygraph.core.remote import RemoteError, RemoteProject, platform_block
from whygraph.core.usage import BUDGET_EXCEEDED, budget_message, usage_blocked
from whygraph.db import get_session
from whygraph.db.models import Commit, CommitFileChange, PullRequest
from whygraph.services.codegraph import CodeGraph, CodeGraphError, SymbolContext
from whygraph.services.git import GitError, Repository
from whygraph.services.llm import LlmError

from whygraph.analyze import CommitEvidence, Rationale

from .descriptions import (
    RATIONALE_BRIEF_ANNOTATIONS,
    RATIONALE_BRIEF_DESCRIPTION,
)
from .notes import NoteView, notes_for_target
from .plans import attach_linked_plans, card_plan_shas, guarded_plans_for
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
from .evidence import (
    DescribeOutcome,
    EvidenceResult,
    ReviewScope,
    _clip,
    _db_key,
    _linked_issues,
    _linked_prs,
    _spawn,
    _stop_event,
    backfill_evidence_descriptions,
    blame_target,
    collect_evidence,
    collect_evidence_result,
    evidence_dicts,
    pushed_target,
    review_scope,
    shape_evidence_item,
    split_by_push_status,
)
from .path_history import current_branch_scope, resolve_path_aliases
from .history_search import (
    SEARCH_BODY_CHARS,
    SEARCH_DESCRIPTION_CHARS,
    SEARCH_PAYLOAD_BUDGET,
)
from .rationale_depth import (
    FAST_INTENTS,
    INTENTS,
    SERVED_CACHED,
    SERVED_KEPT,
    DepthResolution,
    Intent,
    OfferedDepth,
    deeper,
    depth_block,
    effective_ceiling,
    resolve_for_target,
)
from .rationale_cache import (
    CONTEXT_REFRESH_COMMITS,
    AcceptSubset,
    CachedCard,
    _now_iso,
    _when,
    depth_of,
    level_of,
    lookup_card,
    lookup_exact,
    lookup_overlapping,
    ring0_fingerprint,
    store_cached,
    update_deferred,
)

_log = logging.getLogger(__name__)

PROGRESS_STEPS = 3
"""The rationale tool's progress steps: evidence, describing, generating."""

COMPLETIONS_MAX = 2
"""Background completions of partial cards running at once, process-wide."""

CARD_RETRY_COOLDOWN_SEC = 600
"""Seconds before a partial card's completion is attempted again (plan 49 I17)."""

_CompletionKey = tuple[Path, str, int, int, str, str | None, int | None]
"""``(db_key, path, line_start, line_end, provider, model, depth)``: one card of one project.

``depth`` is the **row's** (``None`` for a legacy row), never the requested one.
"""

_completions_lock = threading.Lock()
_completions_running: set[_CompletionKey] = set()
_completion_attempts: dict[_CompletionKey, float] = {}

GENERATIONS_MAX = 3
"""Background card generations running at once, process-wide (plan 81 section 4.2)."""

GENERATIONS_PENDING_MAX = 32
"""Generation jobs registered at once (running or queued); above it a start is ``busy``."""

GENERATIONS_PER_ORG_MAX = 8
"""Generation jobs one org may have registered at once (the platform's ``owner_max``)."""

_GENERATION_TICK_SEC = 0.5
"""How often a queued job wakes up to see its project's stop event."""

_GENERATION_FAILURE_CODE = "provider_error"
"""The error code a failed background generation is remembered with."""

CARD_WAIT_SEC = 10
"""Seconds a fast-intent card miss waits for its card (plan 81 D1); read at call time."""

FALLBACK_COMMITS_MAX = 8
"""The most commits a card-less answer carries (``commits``)."""

STALE_ADDED_MAX = 3
"""The most new Ring 0 commits a row may lack and still be served at once (plan 81 D4)."""

_generations_lock = threading.Lock()
_generations: dict[tuple[_CompletionKey, str], "_Generation"] = {}
"""The registry, keyed by ``(key, ring0 fingerprint)``: jobs of the same lines and
depth over other Ring 0 commits coexist, and only a caller with the same Ring 0
joins one."""
_generation_failures: dict[tuple[_CompletionKey, str], tuple[float, str]] = {}
_generation_slots: threading.BoundedSemaphore | None = None


def _symbol_context(target: Target) -> SymbolContext | None:
    """CodeGraph context for ``target``, or ``None``.

    Only symbol-name targets carry graph context; a path/line target has no
    symbol to resolve. A missing or broken CodeGraph DB degrades to
    ``None`` rather than failing the whole rationale.
    """
    if target.qualified_name is None:
        return None
    try:
        with CodeGraph.for_repository(
            repo_root(), codegraph_db=get_config().codegraph_db
        ) as graph:
            return graph.context(target.qualified_name)
    except CodeGraphError:
        return None


CARD_EVIDENCE_REFS = 5
"""Commits a card cites under ``evidence`` (newest first)."""


class _RationaleItemRefRequired(TypedDict):
    kind: Literal["commit", "pr", "issue"]
    id: str


class RationaleItemRef(_RationaleItemRefRequired, total=False):
    """A source one card item names (:meth:`whygraph.analyze.ItemRef.as_dict`).

    ``kind`` is ``"commit"``, ``"pr"`` or ``"issue"``; ``id`` the commit's
    full SHA or the PR's or issue's number as a string; ``url`` the PR's or
    issue's ``html_url``, present only when known.
    """

    url: str


class _RationaleItemRequired(TypedDict):
    text: str
    basis: Literal["quoted", "cited", "inferred", "unknown"]
    refs: list[RationaleItemRef]


class RationaleItem(_RationaleItemRequired, total=False):
    """One ``constraints`` / ``risks`` item (:meth:`whygraph.analyze.Item.as_dict`).

    ``basis`` ``"quoted"``: a named source holds ``quote``; ``"cited"``: a
    named source is in the evidence but holds no quote; ``"inferred"``: no
    source is named, so the item is the model's reading of the diffs;
    ``"unknown"``: the card predates sources. ``quote`` is present only for
    ``"quoted"``.
    """

    quote: str


class RationaleDepth(TypedDict):
    """The card's ``depth`` (plan 62 section 14.3).

    ``requested`` is what the caller or the project asked for (``"auto"``
    or a level); ``resolved`` the level of the card returned; ``reason`` a
    short sentence saying why (:func:`~whygraph.mcp.rationale_depth.depth_block`).
    """

    requested: str
    resolved: str
    reason: str


class RationaleDeeper(TypedDict):
    """The card's ``deeper``: the next level and what it would add for this target.

    ``level`` is the next level's name; ``adds`` one sentence
    (:func:`~whygraph.mcp.rationale_depth.deeper`).
    """

    level: str
    adds: str


class _RationaleCardRequired(TypedDict):
    target: dict[str, Any]


class RationaleCard(_RationaleCardRequired, total=False):
    """The ``whygraph_rationale_brief`` result, for FastMCP's output schema.

    A card carries every key but ``status``; a ``cached_only`` miss is
    ``{"status": "not_cached", "target"}``; a ``cached_only`` card adds
    ``match`` (``"exact"`` / ``"overlap"``), ``stale`` (the target's own
    lines got new commits), ``context_stale`` and, for an overlap,
    ``card_range``; a project linked to a platform gets the
    platform's card (no ``evidence`` / ``generated``) plus ``platform``.
    Everything but ``target`` is therefore optional.

    ``partial`` says the card was built while ``describing`` evidence
    commits still had no description; ``completing`` that a background job
    will store a newer card for this target (a completion of a partial
    card, plan 49 section 4.3, or a generation job, plan 81 section 4.2).
    Every card carries all three, a cached one too; a linked card has them
    only when its platform sends them.

    ``status`` is therefore absent on a card, and otherwise one of:

    - ``"not_cached"``: a ``cached_only`` miss;
    - ``"no_evidence"``: the MCP tool's answer for code with no commits but
      with confirmed notes;
    - ``"generating"``: a miss of a fast intent (``edit``, ``refactor``,
      ``delete``) whose card was not ready inside the bounded wait (plan 81
      section 4.3); ``completing`` true when a job goes on to store it,
      false when the project was removed meanwhile;
    - ``"not_generated"``: a fast-intent miss that started no job,
      ``reason`` ``"busy"`` (too many jobs) or ``"failed_recently"`` (a
      job for these commits failed inside the cooldown, with its
      ``error_code``).

    The two card-less statuses carry ``target``, ``completing``, ``commits``
    (the card's commits, Ring 0 first, compact as in
    ``whygraph_evidence_for`` plus a cut ``body``; see
    :func:`card_commits`) and ``commits_omitted``, and never ``evidence``.

    A fast-intent read (no ``cached_only``) may also get a cached card at
    once (plan 81 section 4.6) with ``stale``: ``true`` when the target's
    own lines got 1 to 3 new commits since the card was written, which
    ``changed_since`` lists (the same shape as ``commits``); ``false`` when
    the card is shallower than asked for or its context went stale (its
    ``depth`` block and ``context_stale`` say which). Either way
    ``completing`` says whether a regeneration was started. Any other card
    built here without ``cached_only`` has neither key.

    ``notes`` (confirmed project notes, member-written data) is
    attached by the registered MCP tool only, on every non-linked outcome;
    the Explorer, Chat and the ``/api/v1`` response never carry it.
    ``plans`` (plan refs, compact) is attached by the MCP tool and the
    Explorer's rationale routes, never cached and never fed to the card
    prompt.

    ``coverage`` (plan 62 section 13.4) says what the card's prompt left
    out - ``full_prs_demoted``, ``threads_lost``, ``trimmed``,
    ``descriptions_missing``, ``line_commits``, ``context_commits``,
    ``context_omitted`` - and is present on a card generated since the
    cache stores it (a legacy row has none). A card generated since plan 62 section 14.2a adds
    ``source``: ``"included"`` (the draft prompt held the target's source),
    ``"omitted"`` (longer than the draft's limit) or ``"unavailable"`` (its
    lines could not be read).

    ``context_stale`` (plan 62 section 13.5) says one or two commits touched
    the target's file (not its lines) since the card was written; three or
    more regenerate it. Every local card carries it.

    ``depth`` (:class:`RationaleDepth`, plan 62 section 14.4) says which
    level the card is and why; ``deeper`` (:class:`RationaleDeeper` or
    ``None`` at the ceiling, or when the next level would add nothing) what
    the next level would add. A card served by the MCP tool, Chat, the
    Explorer's Generate and ``/api/v1`` carries both (a linked card only
    when its platform sends them); a ``not_cached`` miss carries neither.
    """

    status: str
    purpose: str
    why: str
    constraints: list[RationaleItem]
    tradeoffs: list[str]
    risks: list[RationaleItem]
    model: str
    provider: str
    cached_at: str
    evidence_count: dict[str, int]
    evidence: list[dict[str, Any]]
    generated: bool
    partial: bool
    describing: int
    completing: bool
    match: str
    stale: bool
    card_range: dict[str, int]
    platform: dict[str, Any]
    notes: list[NoteView]
    plans: list[dict[str, Any]]
    coverage: dict[str, Any]
    context_stale: bool
    depth: RationaleDepth
    deeper: RationaleDeeper | None
    commits: list[dict[str, Any]]
    commits_omitted: int
    changed_since: list[dict[str, Any]]
    reason: str
    error_code: str


def card_evidence_refs(evidence: list[CommitEvidence]) -> list[dict]:
    """The commits a card cites: SHA, subject and PR / issue links, newest first.

    Derived at response time from ``evidence``, so the cache row is
    unchanged. Lets a planner cite "PR #847" without an evidence call.

    Parameters
    ----------
    evidence : list[CommitEvidence]
        The target's evidence, newest first.

    Returns
    -------
    list[dict]
        At most :data:`CARD_EVIDENCE_REFS` items
        ``{"sha", "subject", "pull_requests": [{"number", "html_url"}],
        "issues": [{"number", "html_url"}]}``.
    """
    return [
        {
            "sha": item.commit.sha,
            "subject": item.commit.subject,
            "pull_requests": [
                {"number": pr.number, "html_url": pr.html_url}
                for pr in item.pull_requests
            ],
            "issues": [
                {"number": issue.number, "html_url": issue.html_url}
                for issue in item.issues
            ],
        }
        for item in evidence[:CARD_EVIDENCE_REFS]
    ]


def _format_response(
    target: Target,
    rationale: Rationale,
    evidence: list[CommitEvidence],
    cached_at: str,
    *,
    generated: bool | None = None,
    partial: bool = False,
    describing: int = 0,
    completing: bool = False,
    context_stale: bool | None = None,
) -> dict:
    """Shape the MCP response payload around a (fresh or cached) rationale.

    ``generated`` ``None`` (Explorer, Chat's cached read, the ``/api/v1``
    wire shape) leaves out ``evidence`` and ``generated``; the MCP tool
    passes a bool and gets both. ``partial``, ``describing`` and
    ``completing`` are always emitted (plan 49 section 4.3). Each
    constraint and risk is an object ``{"text", "basis", "refs"}`` plus
    ``"quote"`` when it has one (:meth:`whygraph.analyze.Item.as_dict`).
    ``coverage`` is added when the rationale carries one (a card generated
    now; see :class:`RationaleCard`). ``evidence`` is what the card
    includes - a card's bundle items (:func:`_card_items`, at the row's
    level for a cached card) - for the counts and refs. ``context_stale``
    is added when given.
    """
    card = {
        "target": target_dict(target),
        "purpose": rationale.purpose,
        "why": rationale.why,
        "constraints": [item.as_dict() for item in rationale.constraints],
        "tradeoffs": list(rationale.tradeoffs),
        "risks": [item.as_dict() for item in rationale.risks],
        "model": rationale.model,
        "provider": rationale.provider,
        "cached_at": cached_at,
        "evidence_count": {
            "commits": len(evidence),
            # One PR (and the issues it closes) spans several commits: count
            # each number once, not once per commit.
            "prs": len({pr.number for item in evidence for pr in item.pull_requests}),
            "issues": len({i.number for item in evidence for i in item.issues}),
        },
        "partial": partial,
        "describing": describing,
        "completing": completing,
    }
    coverage = getattr(rationale, "coverage", None)
    if coverage is not None:
        card["coverage"] = coverage.as_dict()
    if context_stale is not None:
        card["context_stale"] = context_stale
    if generated is not None:
        card["evidence"] = card_evidence_refs(evidence)
        card["generated"] = generated
    return card


def _card_items(
    evidence: list[CommitEvidence], level: str = DEFAULT_LEVEL
) -> list[CommitEvidence]:
    """The commits a card at ``level`` over ``evidence`` includes (Ring 0 then Ring 1)."""
    return list(card_bundle_for(evidence, get_config().rationale, level).items)


def _rendered_context(bundle: CardBundle, rationale: Rationale) -> str:
    """The space-joined Ring 1 SHAs the card's prompt rendered (its ``context_shas``)."""
    coverage = getattr(rationale, "coverage", None)
    omitted = coverage.omitted_shas if coverage is not None else frozenset()
    return " ".join(
        item.commit.sha for item in bundle.ring1 if item.commit.sha not in omitted
    )


def _completion_evidence(
    evidence: list[CommitEvidence], context_shas: str
) -> list[CommitEvidence]:
    """The current Ring 0 plus the row's stored context commits, newest first.

    A completion regenerates the card with the context it was written with
    (plan 62 section 13.5), so a Ring 1 change never shows up there. A
    stored context commit that has left the current evidence is rebuilt from
    the DB with its linked PRs and issues (as ``area``); one no longer in
    the DB is dropped.
    """
    stored = context_shas.split()
    ring0 = [i for i in evidence if i.source in LINE_LEVEL_SOURCES]
    present = {
        i.commit.sha: i
        for i in evidence
        if i.source not in LINE_LEVEL_SOURCES and i.commit.sha in stored
    }
    rebuilt: list[CommitEvidence] = []
    missing = [sha for sha in stored if sha not in present]
    if missing:
        with get_session() as session:
            for sha in missing:
                commit = session.get(Commit, sha)
                if commit is None:
                    continue
                prs: list[PullRequest] = _linked_prs(session, sha)
                rebuilt.append(
                    CommitEvidence(
                        commit,
                        tuple(prs),
                        tuple(_linked_issues(session, prs)),
                        source="area",
                    )
                )
            session.expunge_all()
    items = [*ring0, *present.values(), *rebuilt]
    items.sort(key=lambda item: item.commit.committed_at or "", reverse=True)
    return items


_TERMINAL_REASON = "this commit's diff cannot be described for this file"


def _missing_reasons(outcome: DescribeOutcome) -> dict[str, str]:
    """Why each undescribed bundle commit has no description (plan 62 R25)."""
    reasons = {sha: "not generated yet" for sha in outcome.waiting}
    reasons.update({sha: _TERMINAL_REASON for sha in outcome.terminal})
    return reasons


class NoEvidenceError(WhyGraphError):
    """A rationale was asked for lines that map to no scanned commit."""


class RationaleGenerationError(WhyGraphError):
    """The LLM could not generate a card; ``__cause__`` is the ``AnalyzeError`` / ``LlmError``."""


_GENERATION_NOT_PERMITTED_MESSAGE = (
    "no rationale card is cached for this target, and your role on this "
    "project (viewer) cannot generate one; ask a contributor or admin"
)

ORG_SUSPENDED = "org_suspended"
"""The ``llm_block`` (and error code) of a suspended org's project (plan 59 D6)."""

_ORG_SUSPENDED_MESSAGE = (
    "no rationale card is cached for this target, and none can be generated "
    "while this organization is suspended"
)


class GenerationNotPermitted(WhyGraphError):
    """A card is not cached and the caller may not generate one.

    Raised by :func:`rationale_card` on a cache miss when the bound
    project context has ``llm_allowed`` false - a project viewer (M2f-1
    plan section 4.6) or an exhausted hard-stopped budget (M2f-2 plan
    section 4.7) or a suspended org's project (plan 59 section 4.5) - or
    when the bound usage sink reports a budget exhausted mid-request,
    before anything is spent or any budget is charged.

    Parameters
    ----------
    message : str, optional
        The message; each ``reason`` has its own default.
    reason : str, optional
        ``"role"`` (the default, a viewer), ``"budget_exceeded"`` or
        ``"org_suspended"``; the last two are also the error's ``code``.
    scope : str, optional
        With ``"budget_exceeded"``: ``"org"``, ``"project"`` or ``"member"``.

    Attributes
    ----------
    reason : str
        As passed.
    scope : str or None
        As passed.
    """

    def __init__(
        self,
        message: str | None = None,
        *,
        reason: str = "role",
        scope: str | None = None,
    ) -> None:
        if message is None:
            if reason == BUDGET_EXCEEDED:
                message = (
                    "no rationale card is cached for this target, and "
                    + budget_message(scope)
                )
            elif reason == ORG_SUSPENDED:
                message = _ORG_SUSPENDED_MESSAGE
            else:
                message = _GENERATION_NOT_PERMITTED_MESSAGE
        super().__init__(
            message,
            code=reason
            if reason in (BUDGET_EXCEEDED, ORG_SUSPENDED)
            else "generation_not_permitted",
        )
        self.reason = reason
        self.scope = scope


_NO_EVIDENCE_MESSAGE = (
    "no historical evidence for this target — the lines map to no "
    "scanned commit. Scan from the WhyGraph portal to populate the "
    "database."
)

_NOT_PUSHED_MESSAGE = (
    "no pushed history for this target — its lines are uncommitted or on "
    "commits no `origin/*` ref holds yet, and a linked project's rationale "
    "is generated on the platform. Push the commits, then ask again; "
    "`whygraph_evidence_for` meanwhile labels each line's push status."
)


def linked_rationale(
    remote: RemoteProject,
    target: Target,
    *,
    intent: str | None = None,
    depth: str | None = None,
    cached_only: bool | None = None,
) -> dict:
    """``whygraph_rationale_brief``'s answer for a project linked to a platform.

    The note-free card: :func:`_linked_rationale` without its ``sendable``.
    The registered tool attaches the platform's notes itself.
    """
    return _linked_rationale(
        remote, target, intent=intent, depth=depth, cached_only=cached_only
    )[0]


def _linked_rationale(
    remote: RemoteProject,
    target: Target,
    *,
    intent: str | None = None,
    depth: str | None = None,
    cached_only: bool | None = None,
) -> tuple[dict, Target | None]:
    """The linked card and the target its request sent (``sendable``).

    The card is built, cached and paid for **on the platform** (M2e plan
    section 4.5), so every checkout of the repository shares one cache row:
    nothing here reads the local rationale cache or calls an LLM. Only the
    pushed hunks are sent, and with none there is no request at all. The
    depth is resolved on the platform, with its settings (plan 62 section
    14.5).

    Parameters
    ----------
    remote : RemoteProject
        The project's platform.
    target : Target
        The locally resolved target.
    intent, depth, cached_only : optional
        Passed to the platform as they are; one that predates depth levels
        gets none of them (:meth:`RemoteProject.rationale`).

    Returns
    -------
    tuple[dict, Target]
        The platform's card and the ``sendable`` target the request was
        made for. The card is the platform's plus a ``platform`` block. Its ``target`` is
        the platform's own range for the symbol, which is what the card
        describes. ``plans`` (symbol scope, from the platform) when any;
        ``platform.plans = "unsupported"`` on an older platform. For a fast
        intent the platform may answer ``generating`` / ``not_generated``
        (plan 81 section 4.8), relayed card-less with its ``commits``, or a
        card served at once with ``stale`` and ``changed_since``; whether
        it waits is the platform project's ``force_full_cards``, never this
        portal's.

    Raises
    ------
    NoEvidenceError
        Nothing about this target may leave the machine yet.
    WhyGraphError
        The platform could not be reached, or refused.
    """
    repo = Repository(repo_root())
    split = split_by_push_status(repo, blame_target(repo, target))
    sendable = pushed_target(repo, target, split)
    if sendable is None:
        raise NoEvidenceError(_NOT_PUSHED_MESSAGE, code="no_evidence")
    try:
        card = remote.rationale(
            sendable,
            split.pushed,
            intent=intent,
            depth=depth,
            cached_only=cached_only,
        )
    except RemoteError as exc:
        raise WhyGraphError(str(exc)) from exc
    result = {**card, "platform": platform_block(remote)}
    if card.get("status") == "not_cached":
        return result, sendable  # as the local tool: no plans on a cached_only miss
    # Plans beside the card (plan 61 section 4.8): only what this call just
    # sent - the pushed hunks' SHAs (first distinct, blame order) and the
    # sendable path; the target only when its path is the asked-for one,
    # since a substituted origin path's range belongs to another file.
    attach_linked_plans(
        result,
        remote,
        [hunk.sha for hunk in split.pushed],
        [sendable.path],
        scope="symbol",
        target=sendable if sendable.path == target.path else None,
    )
    return result, sendable


def _partial_fields(row: CachedCard) -> dict[str, Any]:
    """``partial`` and ``describing`` of a cache row (``deferred_shas`` empty is final)."""
    deferred = row.deferred_shas.split()
    return {"partial": bool(deferred), "describing": len(deferred)}


def _may_spend() -> bool:
    """Whether the bound caller may cause LLM spend now (role and hard-stopped budget)."""
    ctx = current_project()
    if ctx is not None and not ctx.llm_allowed:
        return False
    return usage_blocked() is None


_FULL_SHA = re.compile(r"[0-9a-f]{40}")
"""A full lower-case commit SHA."""


def _head_sha() -> str:
    """The bound checkout's ``HEAD`` commit SHA, or ``""`` when it cannot be read."""
    try:
        head = Repository(repo_root()).head_commit()
    except Exception:  # noqa: BLE001 - fail closed: no built_head, no subset rule
        return ""
    return head if head and _FULL_SHA.fullmatch(head) else ""


def _evidence_head(evidence_head: str | None) -> str:
    """The caller's ``evidence_head``, or ``HEAD`` read now when it passed none.

    A caller that collected the evidence with
    :func:`~whygraph.mcp.evidence.collect_evidence_result` passes the
    ``HEAD`` read before its blame (``""`` when that read failed, which
    keeps it ``""``). A caller that passes ``None`` (``/api/v1``, a test)
    gets the late read of before.
    """
    return _head_sha() if evidence_head is None else evidence_head


def _built_head(evidence_head: str) -> str:
    """``evidence_head`` when ``HEAD`` is still that commit at store time, else ``""``.

    A card stores the commit its evidence was taken at (plan 81 section 4.5,
    condition 6). When ``HEAD`` moved between the evidence and the store
    (a job queued for a while, a long completion), the row's Ring 0 may not
    match any one commit, so it stores ``""`` and the subset rule never
    applies to it.
    """
    if not evidence_head:
        return ""
    return evidence_head if _head_sha() == evidence_head else ""


SUBSET_REMOVED_MAX = 20
"""The most Ring 0 SHAs a row may have lost and still be a subset hit (plan 81, 4.5)."""


def subset_same_symbol(target: Target, card: CachedCard) -> bool:
    """Condition 1 of the subset rule: ``target`` names the row's symbol.

    A ``path:lines`` target never qualifies: an uncommitted insert above
    the range shifts other code into it (plan 81 section 4.5).

    Parameters
    ----------
    target : Target
        The request's target.
    card : CachedCard
        The cache row.

    Returns
    -------
    bool
        ``True`` when ``target`` has a ``qualified_name`` equal to the row's.
    """
    return (
        target.qualified_name is not None
        and card.qualified_name == target.qualified_name
    )


def subset_removed_reachable(
    removed: Collection[str], repo: Repository | None = None
) -> bool:
    """Condition 5 of the subset rule: every removed Ring 0 SHA is in ``HEAD``'s history.

    A removed SHA whose ``commit`` row is off the default branch
    (``on_default_branch == 0``) and that pull requests contain (a squash
    unit's feature-branch commit, a ``pr-origin`` item) stands for the
    ``merge_commit_sha`` of each such pull request that has one; none
    fails. Then one ``git rev-list --max-count=1 <shas...> --not HEAD``
    (:meth:`~whygraph.services.git.Repository.reachable_from_head`) must
    print nothing. Every doubt fails: more than :data:`SUBSET_REMOVED_MAX`
    SHAs, a SHA with no ``commit`` row, and any git error.

    Parameters
    ----------
    removed : Collection[str]
        The stored Ring 0 SHAs the current evidence no longer has
        (:meth:`~whygraph.mcp.rationale_cache.CachedCard.ring0_delta`).
    repo : Repository, optional
        The checkout; default the bound project's (:func:`repo_root`).

    Returns
    -------
    bool
        ``True`` when every SHA (or its merge commit) is ``HEAD`` or an
        ancestor of it; ``True`` for an empty ``removed``.
    """
    if len(removed) > SUBSET_REMOVED_MAX:
        return False
    if not removed:
        return True
    tested: set[str] = set()
    with get_session() as session:
        for sha in removed:
            commit = session.get(Commit, sha)
            if commit is None:
                return False
            if commit.on_default_branch == 0:
                prs = _linked_prs(session, sha)
                if prs:
                    merges = {pr.merge_commit_sha for pr in prs if pr.merge_commit_sha}
                    if not merges:
                        return False
                    tested.update(merges)
                    continue
            tested.add(sha)
    try:
        return (repo or Repository(repo_root())).reachable_from_head(sorted(tested))
    except GitError:
        return False


def _path_aliases(target: Target) -> set[str]:
    """The target file's rename aliases, current-branch scope (conditions 3 and 6)."""
    with get_session() as session:
        return resolve_path_aliases(
            session, target.path, current_branch=current_branch_scope()
        )


def _no_newer_path_commits(card: CachedCard, aliases: set[str]) -> bool:
    """Condition 3's second half: no commit of the target's file was scanned after the card.

    The file's rename ``aliases`` select the ``commit_file_change`` rows;
    any joined ``commit`` whose ``scanned_at`` is later than the row's
    ``cached_at`` fails, as does a time that does not parse (on either
    side).
    """
    built = _when(card.cached_at)
    if built is None:
        return False
    with get_session() as session:
        scanned = session.exec(
            select(Commit.scanned_at)
            .join(CommitFileChange, col(CommitFileChange.commit_sha) == col(Commit.sha))
            .where(col(CommitFileChange.path).in_(aliases))
            .distinct()
        ).all()
    for value in scanned:
        at = _when(value)
        if at is None or at > built:
            return False
    return True


def _file_unchanged_since_built(
    card: CachedCard, head: str, aliases: set[str], repo: Repository
) -> bool:
    """Condition 6: the file is the same in the row's ``built_head`` and ``HEAD``.

    So every Ring 0 difference comes from the working tree. A row without a
    full ``built_head`` (old, imported, or ``HEAD`` moved before its store),
    a commit git does not know and any other git error fail.
    """
    if not _FULL_SHA.fullmatch(card.built_head) or not aliases:
        return False
    try:
        return repo.unchanged_between(card.built_head, head, sorted(aliases))
    except GitError:
        return False


def _subset_holds(
    target: Target,
    evidence: Sequence[CommitEvidence],
    card: CachedCard,
    repo: Repository,
    head: str,
) -> bool:
    """The row-dependent conditions (1, 3's second half, 5, 6) and the subset itself."""
    if not subset_same_symbol(target, card):
        return False
    if not _FULL_SHA.fullmatch(card.built_head):
        return False
    delta = card.ring0_delta(evidence)
    if delta is None:
        return False
    added, removed = delta
    if added or not removed or len(removed) > SUBSET_REMOVED_MAX:
        return False
    aliases = _path_aliases(target)
    if not _no_newer_path_commits(card, aliases):
        return False
    if not _file_unchanged_since_built(card, head, aliases, repo):
        return False
    return subset_removed_reachable(removed, repo)


def subset_acceptor(target: Target, result: EvidenceResult) -> AcceptSubset | None:
    """The subset rule (plan 81 section 4.5, D3) for one read of ``target``.

    A row whose stored Ring 0 is a strict superset of the current one
    (``added`` empty, ``removed`` not empty,
    :meth:`~whygraph.mcp.rationale_cache.CachedCard.ring0_delta`) is a
    hit only when all of these hold; any doubt is a miss, as before:

    1. ``target`` names a symbol equal to the row's
       (:func:`subset_same_symbol`);
    2. the blame has an uncommitted hunk and no unscanned commit
       (``result.uncommitted`` and an empty ``result.unknown``);
    3. ``HEAD`` is the bound project's last scanned head, and no commit of
       the target's file (rename aliases included) was scanned after the
       row's ``cached_at``;
    4. the current Ring 0 is not empty;
    5. every removed SHA is in ``HEAD``'s history
       (:func:`subset_removed_reachable`), at most
       :data:`SUBSET_REMOVED_MAX` of them;
    6. the row has a ``built_head`` (the commit its evidence was taken at)
       and the file, under the same rename aliases, is identical in that
       commit and ``HEAD``, so every Ring 0 difference comes from the
       working tree.

    Conditions 2 to 4 and the head check are read here, once; the rest is
    tested per row by the returned callable, which remembers its verdict
    per row for the read.

    Parameters
    ----------
    target : Target
        The request's target.
    result : EvidenceResult
        :func:`~whygraph.mcp.evidence.collect_evidence_result` of ``target``.

    Returns
    -------
    callable or None
        The ``accept_subset`` of
        :func:`~whygraph.mcp.rationale_cache.lookup_card`, or ``None`` when
        the rule cannot apply to this read (no symbol, nothing uncommitted,
        an unscanned commit, an empty Ring 0, no bound project or scanned
        head, a linked project, or ``HEAD`` past the last scan).
    """
    if target.qualified_name is None:
        return None
    if not result.uncommitted or result.unknown:
        return None
    evidence = list(result.evidence)
    if not any(i.source in LINE_LEVEL_SOURCES for i in evidence):
        return None
    ctx = current_project()
    if ctx is None or ctx.remote is not None or ctx.scanned_head is None:
        return None
    try:
        scanned = ctx.scanned_head()
    except Exception:  # noqa: BLE001 - fail closed: the read goes on without the rule
        _log.debug("scanned head unreadable; no subset rule", exc_info=True)
        return None
    repo = Repository(repo_root())
    if not scanned or not _FULL_SHA.fullmatch(scanned):
        return None
    if repo.head_commit() != scanned:
        return None
    verdicts: dict[tuple[str | None, str, str, str, str], bool] = {}

    def accept(card: CachedCard) -> bool:
        key = (
            card.qualified_name,
            card.cached_at,
            card.evidence_fingerprint,
            card.ring0_shas,
            card.built_head,
        )
        if key not in verdicts:
            verdicts[key] = _subset_holds(target, evidence, card, repo, scanned)
        return verdicts[key]

    return accept


def _subset_hit(card: CachedCard, evidence: Sequence[CommitEvidence]) -> bool:
    """Whether a lookup hit was served by the subset rule (its Ring 0 differs)."""
    return card.depth is not None and card.evidence_fingerprint != ring0_fingerprint(
        evidence
    )


def _reset_completions() -> None:
    """Forget every running completion, generation job and cooldown (the test seam).

    Called beside ``drain_describes``. The generation semaphore is built
    again on next use, so a changed :data:`GENERATIONS_MAX` applies and a
    stranded job keeps no permit into the next test.
    """
    global _generation_slots
    with _completions_lock:
        _completions_running.clear()
        _completion_attempts.clear()
    with _generations_lock:
        _generations.clear()
        _generation_failures.clear()
        _generation_slots = None


def _thread_inputs(
    scope: ReviewScope | None, target_range: tuple[int, int] | None
) -> dict[str, Any]:
    """The generator's review-thread arguments; all ``None`` without a scope (fail closed)."""
    if scope is None or target_range is None:
        return {"paths": None, "file_lines": None, "target_range": None}
    return {
        "paths": scope.paths,
        "file_lines": scope.current_lines,
        "target_range": target_range,
    }


def _local_review_scope(target: Target) -> ReviewScope:
    """The review-thread scope of a local target: its file under :func:`repo_root`."""
    with get_session() as session:
        return review_scope(session, repo_root(), target.path)


def _start_completion(
    target: Target,
    evidence: list[CommitEvidence],
    provider: str,
    model: str | None,
    allow_description: Callable[[], bool] | None,
    before_generate: Callable[[], None] | None,
    *,
    depth: int | None,
    review_scope: ReviewScope | None = None,
    target_range: tuple[int, int] | None = None,
    evidence_head: str = "",
    stop: threading.Event | None = None,
) -> bool:
    """Start completing a partial card in the background, unless one may not start.

    The running set and the last-attempt map are keyed by
    ``(db_key, path, line_start, line_end, provider, model, depth)``, so two
    projects with the same path never share a completion or a cooldown.
    State is in memory: a restart drops a running completion and the card
    stays partial until a later hit.

    Parameters
    ----------
    target : Target
        The card's target (its path and range key the cache).
    evidence : list[CommitEvidence]
        The request's evidence; its SHAs fingerprint the row.
    provider : str
        The cache's provider tag.
    model : str or None
        The cache's pinned model.
    allow_description : callable or None
        The description budget, passed to the backfill.
    before_generate : callable or None
        The card budget, called before the card is generated again.
    depth : int or None
        The **row's** depth (``None`` for a legacy row): the completion
        regenerates the card at the row's level, never the requested one.
    review_scope : ReviewScope or None, optional
        The request's review-thread scope, reused by the completion (see
        :func:`rationale_card`); ``None`` keeps threads out of the card.
    target_range : tuple[int, int] or None, optional
        The target's line range in ``review_scope.current_lines``.
    evidence_head : str, optional
        The ``HEAD`` commit ``evidence`` was taken at (:func:`_head_sha`);
        stored as the row's ``built_head`` only if ``HEAD`` has not moved
        by the store (:func:`_built_head`).
    stop : threading.Event or None, optional
        The stop event the completion watches: a generation job passes the
        one it was started with, so a project removed since its start is
        seen. ``None`` (default) takes the project's current event.

    Returns
    -------
    bool
        ``True`` when a completion is now running for this card (started
        here, or already running); ``False`` when :data:`COMPLETIONS_MAX`
        are running or the last attempt was under
        :data:`CARD_RETRY_COOLDOWN_SEC` ago.
    """
    db_key = _db_key()
    key: _CompletionKey = (
        db_key,
        target.path,
        target.line_start,
        target.line_end,
        provider,
        model,
        depth,
    )
    now = time.monotonic()
    with _completions_lock:
        if key in _completions_running:
            return True
        if len(_completions_running) >= COMPLETIONS_MAX:
            return False
        last = _completion_attempts.get(key)
        if last is not None and now - last < CARD_RETRY_COOLDOWN_SEC:
            return False
        for old, at in list(_completion_attempts.items()):
            if now - at >= CARD_RETRY_COOLDOWN_SEC:
                del _completion_attempts[old]
        _completion_attempts[key] = now
        _completions_running.add(key)
    # Taken now: once the project is removed its event is replaced, and the
    # completion must see the one that was set.
    if stop is None:
        stop = _stop_event(db_key)

    def run() -> None:
        try:
            _complete_partial(
                target,
                evidence,
                provider,
                model,
                allow_description=allow_description,
                before_generate=before_generate,
                stop=stop,
                depth=depth,
                review_scope=review_scope,
                target_range=target_range,
                evidence_head=evidence_head,
            )
        finally:
            with _completions_lock:
                _completions_running.discard(key)

    try:
        _spawn(run)
    except BaseException:
        with _completions_lock:
            _completions_running.discard(key)
        raise
    return True


def _fresh_evidence(evidence: list[CommitEvidence]) -> list[CommitEvidence]:
    """``evidence`` over fresh, detached ``Commit`` rows (same PRs, issues and source).

    The completion thread then shares no commit row with the response
    being serialized, and sees descriptions written since the request.
    """
    with get_session() as session:
        rows = {
            sha: session.get(Commit, sha) for sha in {i.commit.sha for i in evidence}
        }
        session.expunge_all()
    return [
        dataclasses.replace(item, commit=rows[item.commit.sha])
        for item in evidence
        if rows.get(item.commit.sha) is not None
    ]


def _same_row(row: CachedCard | None, seen: CachedCard) -> bool:
    """Whether ``row`` is still the row ``seen`` was read from."""
    return row is not None and (
        row.cached_at,
        row.evidence_fingerprint,
        row.deferred_shas,
    ) == (seen.cached_at, seen.evidence_fingerprint, seen.deferred_shas)


def _complete_partial(
    target: Target,
    evidence: list[CommitEvidence],
    provider: str,
    model: str | None,
    *,
    allow_description: Callable[[], bool] | None,
    before_generate: Callable[[], None] | None,
    stop: threading.Event,
    depth: int | None = None,
    review_scope: ReviewScope | None = None,
    target_range: tuple[int, int] | None = None,
    evidence_head: str = "",
) -> None:
    """Describe a partial card's deferred commits, then regenerate it once (plan 49 section 4.3).

    Runs on its own daemon thread (:func:`_start_completion`). One
    describe worker and no wall: background work holds at most
    :data:`GENERATIONS_MAX` + :data:`COMPLETIONS_MAX` (5) of the process's
    8 describe slots, plus one per generation job whose describe ran past
    its 20 s wall and finishes on its own thread. The card is
    generated again, and ``before_generate`` charged, only when a
    deferred commit gained a description and the row has not moved since
    it was read; a commit still waiting leaves the row partial with the
    commits that wait. Nothing is read or written once ``stop`` is set
    (the project was removed or the portal is stopping). Any failure is
    logged and leaves the row partial.

    The completion keeps the row's key and depth (plan 62 section 13.5): it
    regenerates at the row's level with the current Ring 0 plus the row's
    stored context commits (:func:`_completion_evidence`); a legacy row is
    regenerated from the whole evidence, as before, and stored as a
    ``medium`` row.

    Parameters
    ----------
    target, evidence, provider, model
        As for :func:`_start_completion`.
    allow_description : callable or None
        The description budget.
    before_generate : callable or None
        The card budget; a refusal leaves the row partial.
    stop : threading.Event
        The project's stop event, taken when the completion started.
    depth : int or None, optional
        The row's depth when the completion started; a row whose depth has
        changed since is left alone.
    review_scope, target_range : optional
        As for :func:`_start_completion`: computed once at request time.
    evidence_head : str, optional
        As for :func:`_start_completion`.
    """
    try:
        if stop.is_set():
            return
        seen = lookup_exact(target, provider, model)
        if (
            seen is None
            or not seen.deferred_shas
            or seen.depth != depth
            or seen.is_stale(evidence)
        ):
            return
        deferred = frozenset(seen.deferred_shas.split())
        basis = (
            evidence
            if seen.depth is None
            else _completion_evidence(evidence, seen.context_shas)
        )
        fresh = _fresh_evidence(basis)
        if stop.is_set():
            return
        config = get_config()
        level = seen.level
        bundle = card_bundle_for(fresh, config.rationale, level)
        items = list(bundle.items)
        outcome = backfill_evidence_descriptions(
            items,
            target_path=target.path,
            allow=allow_description,
            max_commits=len(items),
            wall_sec=None,
            workers=1,
        )
        if stop.is_set():
            return
        # Only the row's deferred commits count: a context commit the card
        # left out never holds it partial.
        waiting = outcome.waiting & deferred
        if waiting:
            update_deferred(
                target,
                provider,
                model,
                seen=seen,
                deferred_shas=" ".join(sorted(waiting)),
            )
            return
        if not deferred - outcome.terminal:
            # Nothing gained: every deferred commit can never be described.
            update_deferred(target, provider, model, seen=seen, deferred_shas="")
            return
        if not _same_row(lookup_exact(target, provider, model), seen):
            return
        if usage_blocked() is not None:
            return
        if before_generate is not None:
            before_generate()
        rationale = RationaleGenerator.from_config(config).generate(
            fresh,
            symbol_context=_symbol_context(target),
            subject=target.qualified_name or target.path,
            bundle=bundle,
            missing_descriptions=_missing_reasons(outcome),
            target_path=target.path,
            **_thread_inputs(review_scope, target_range),
        )
        if stop.is_set():
            return
        # The fingerprint is over SHAs only: the request's evidence is the row's.
        store_cached(
            target,
            evidence,
            rationale,
            provider,
            model,
            deferred_shas="",
            only_if=seen,
            seen=seen,
            depth=depth_of(level),
            context_shas=_rendered_context(bundle, rationale),
            built_head=_built_head(evidence_head),
        )
    except Exception as exc:  # noqa: BLE001 - the row stays partial
        _log.warning(
            "completing the partial rationale card of %s:%d-%d failed: %s",
            target.path,
            target.line_start,
            target.line_end,
            exc,
        )


def _lifted_level(
    level: str, seen: CachedCard | None, evidence: list[CommitEvidence]
) -> str:
    """``level``, or the level of a deeper ``seen`` row whose Ring 0 still matches.

    A deeper row of the same lines (only its context went stale) is rebuilt
    at its own depth, max(requested, row depth), so it is never replaced by
    a shallower card (plan 62 section 13.5). No side effects.
    """
    if (
        seen is not None
        and seen.depth is not None
        and seen.depth > depth_of(level)
        and not seen.is_stale(evidence)
    ):
        return level_of(seen.depth)
    return level


REFUSED = "refused"
"""A generation job's outcome: the starter's ``before_generate`` raised; nothing ran."""

STOPPED = "stopped"
"""A generation job's outcome: the project's stop event ended it; nothing was stored."""


@dataclasses.dataclass(frozen=True, slots=True)
class Generated:
    """A generation job's outcome: it generated a card (plan 81 section 4.2).

    No evidence item travels here: each waiter formats the card with its own
    evidence, target and depth resolution.

    Attributes
    ----------
    rationale : Rationale
        The generated card.
    level : str
        The level it was built at (after the lift).
    cached_at : str
        The stored row's ``cached_at``, or now when a deeper card of the same
        lines landed meanwhile and this one was not stored.
    waiting : tuple[str, ...]
        The sorted SHAs still without a description (the row's deferred
        SHAs); empty for a final card.
    completing : bool
        Whether a background completion was started for it.
    lifted : bool
        Whether ``level`` is deeper than the level the starter asked for,
        because a deeper row of the same lines was kept.
    """

    rationale: Rationale
    level: str
    cached_at: str
    waiting: tuple[str, ...]
    completing: bool
    lifted: bool


@dataclasses.dataclass(frozen=True, slots=True)
class Hit:
    """A generation job's outcome: its own lookup found a card, so no LLM was called.

    Attributes
    ----------
    row : CachedCard
        The hit, with ``context_stale`` set.
    """

    row: CachedCard


@dataclasses.dataclass(eq=False)
class _Generation:
    """One background card generation: its key, state and outcome (plan 81 section 4.2).

    ``outcome`` is set once, before ``done``: a :class:`Generated`, a
    :class:`Hit`, :data:`REFUSED`, :data:`STOPPED` or an exception (read it
    only through :func:`_waiter_error`). ``running`` (it holds a permit of
    the generation semaphore) is read and written under the registry lock.
    ``phase`` is 1 while queued or looking up, 2 while describing
    ``describing`` commits, 3 while generating (``describing`` keeps the
    count, so a waiter that wakes late knows step 2 ran). ``fingerprint`` is the
    Ring 0 fingerprint of the starter's evidence: with ``key`` it is the
    job's registry entry (:attr:`slot`) and its failure key.
    """

    key: _CompletionKey
    fingerprint: str
    stop: threading.Event
    requested_depth: int
    owner: int | None = None
    done: threading.Event = dataclasses.field(default_factory=threading.Event)
    running: bool = False
    phase: int = 1
    describing: int = 0
    outcome: Any = None

    def set_phase(self, phase: int, describing: int = 0) -> None:
        """Enter ``phase`` (``describing`` is written first, so a waiter reads both)."""
        self.describing = describing
        self.phase = phase

    @property
    def slot(self) -> tuple[_CompletionKey, str]:
        """The job's registry key: ``(key, fingerprint)``."""
        return self.key, self.fingerprint


def _generation_key(
    target: Target, provider: str, model: str | None, level: str
) -> _CompletionKey:
    """The registry and cooldown key of a card of ``target`` at ``level`` in the bound project."""
    return (
        _db_key(),
        target.path,
        target.line_start,
        target.line_end,
        provider,
        model,
        depth_of(level),
    )


def _covers(job: _Generation, key: _CompletionKey, fingerprint: str) -> bool:
    """Whether ``job`` builds the card a caller of ``key`` over Ring 0 ``fingerprint`` wants.

    Same lines, provider and model, at least as deep, and the same Ring 0:
    a caller whose evidence differs (a commit on the lines scanned since,
    another teammate's pushed hunks) never gets another evidence's card.
    """
    return (
        job.fingerprint == fingerprint
        and job.key[:6] == key[:6]
        and job.key[6] is not None
        and key[6] is not None
        and job.key[6] >= key[6]
    )


def _running_generation(key: _CompletionKey, fingerprint: str) -> _Generation | None:
    """A running job of the same lines, provider, model and Ring 0, at least as deep.

    What a blocking caller joins (plan 81 section 4.3 step 6); a job that is
    still queued is never returned.

    Parameters
    ----------
    key : _CompletionKey
        :func:`_generation_key` of the caller's card.
    fingerprint : str
        :func:`~whygraph.mcp.rationale_cache.ring0_fingerprint` of the
        caller's evidence; only a job of the same Ring 0 is returned.

    Returns
    -------
    _Generation or None
        The job, or ``None``.
    """
    with _generations_lock:
        for job in _generations.values():
            if job.running and _covers(job, key, fingerprint):
                return job
    return None


def _prune_failures(now: float) -> None:
    """Drop every failure entry older than :data:`CARD_RETRY_COOLDOWN_SEC` (under the lock)."""
    for entry, (at, _code) in list(_generation_failures.items()):
        if now - at >= CARD_RETRY_COOLDOWN_SEC:
            del _generation_failures[entry]


def _recent_failure(key: _CompletionKey, fingerprint: str) -> str | None:
    """The error code of a background generation that failed inside the cooldown.

    Parameters
    ----------
    key : _CompletionKey
        :func:`_generation_key` of the card.
    fingerprint : str
        :func:`~whygraph.mcp.rationale_cache.ring0_fingerprint` of the
        caller's evidence: a failure of other lines' commits does not count.

    Returns
    -------
    str or None
        The code (``provider_error``), or ``None`` when no failure of
        ``(key, fingerprint)`` is younger than
        :data:`CARD_RETRY_COOLDOWN_SEC`. Older entries are pruned.
    """
    with _generations_lock:
        _prune_failures(time.monotonic())
        entry = _generation_failures.get((key, fingerprint))
    return None if entry is None else entry[1]


def _waiter_error(exc: BaseException) -> WhyGraphError:
    """A new exception for a waiter to raise from a job's exception outcome.

    The stored object is never raised again (one exception object in
    several threads, plan 81 section 4.2).

    Parameters
    ----------
    exc : BaseException
        The job's outcome.

    Returns
    -------
    WhyGraphError
        A new :class:`GenerationNotPermitted` with the same reason and scope
        for a stored one; otherwise a new :class:`RationaleGenerationError`
        chained from ``exc``, as the inline path builds it (code
        ``provider_error`` for an ``AnalyzeError`` / ``LlmError``, else the
        stored error's code, if any).
    """
    if isinstance(exc, GenerationNotPermitted):
        return GenerationNotPermitted(str(exc), reason=exc.reason, scope=exc.scope)
    code = (
        _GENERATION_FAILURE_CODE
        if isinstance(exc, (AnalyzeError, LlmError))
        else getattr(exc, "code", None)
    )
    return RationaleGenerationError.wrap("rationale generation failed", exc, code=code)


def _drop_generation(job: _Generation) -> None:
    """Remove ``job`` from the registry if its entry still holds this job."""
    with _generations_lock:
        if _generations.get(job.slot) is job:
            del _generations[job.slot]


def _generation_permits() -> threading.BoundedSemaphore:
    """The semaphore of :data:`GENERATIONS_MAX`, built on first use after a reset."""
    global _generation_slots
    with _generations_lock:
        if _generation_slots is None:
            _generation_slots = threading.BoundedSemaphore(GENERATIONS_MAX)
        return _generation_slots


def _start_generation(
    target: Target,
    evidence: list[CommitEvidence],
    provider: str,
    model: str | None,
    level: str,
    seen: CachedCard | None,
    *,
    before_generate: Callable[[], None] | None,
    min_depth: str,
    allow_description: Callable[[], bool] | None,
    review_scope: ReviewScope | None,
    target_range: tuple[int, int] | None,
    owner: int | None = None,
    owner_max: int | None = None,
    evidence_head: str = "",
) -> tuple[_Generation, bool] | None:
    """Start a background generation of ``target``'s card, or join one (plan 81 section 4.2).

    Runs on the caller's thread. The job itself runs on a tracked daemon
    thread under a copy of the caller's context (its project, usage sink and
    budget), so it may outlive the request, as a completion does.

    Parameters
    ----------
    target : Target
        The card's target (its path and range key the cache).
    evidence : list[CommitEvidence]
        The request's evidence; the job works on fresh copies of its rows.
    provider : str
        The cache's provider tag.
    model : str or None
        The cache's pinned model.
    level : str
        The level the caller wants the card at.
    seen : CachedCard or None
        The row the caller's lookup rejected; a deeper one whose Ring 0
        still matches lifts the level (:func:`_lifted_level`).
    before_generate : callable or None
        The card budget: called once, by a starter only, after admission.
    min_depth : str
        The shallowest level the caller accepts, for the job's own lookup.
    allow_description : callable or None
        The description budget, passed to the backfill.
    review_scope : ReviewScope or None
        The request's review-thread scope.
    target_range : tuple[int, int] or None
        The target's line range in ``review_scope.current_lines``.
    owner : int, optional
        Who the job counts against (the platform's org id).
    owner_max : int, optional
        How many registered jobs ``owner`` may have; ``None`` is no limit.

    Returns
    -------
    tuple[_Generation, bool] or None
        The job and whether this call started it (``False``: it joined a
        job of the same lines, provider, model and Ring 0 fingerprint, at
        least as deep;
        ``before_generate`` is not called then). ``None`` (``busy``) when
        :data:`GENERATIONS_PENDING_MAX` jobs are registered or ``owner``
        has ``owner_max``.

    Raises
    ------
    Exception
        Whatever ``before_generate`` raised (joiners then see
        :data:`REFUSED`), or a failure to start the thread. Either way the
        job is out of the registry and ``done`` is set.
    """
    requested_depth = depth_of(level)
    level = _lifted_level(level, seen, evidence)
    key = _generation_key(target, provider, model, level)
    fingerprint = ring0_fingerprint(evidence)
    # Taken now: once the project is removed its event is replaced, and the
    # job must see the one that was set.
    stop = _stop_event(key[0])
    with _generations_lock:
        for job in _generations.values():
            if _covers(job, key, fingerprint):
                return job, False
        if len(_generations) >= GENERATIONS_PENDING_MAX:
            return None
        if owner is not None and owner_max is not None:
            if sum(1 for j in _generations.values() if j.owner == owner) >= owner_max:
                return None
        job = _Generation(
            key=key,
            fingerprint=fingerprint,
            stop=stop,
            requested_depth=requested_depth,
            owner=owner,
        )
        _generations[job.slot] = job
    if before_generate is not None:
        try:
            before_generate()
        except BaseException:
            _drop_generation(job)
            job.outcome = REFUSED
            job.done.set()
            raise
    run = functools.partial(
        _run_generation,
        job,
        target,
        evidence,
        provider,
        model,
        level,
        before_generate=before_generate,
        min_depth=min_depth,
        allow_description=allow_description,
        review_scope=review_scope,
        target_range=target_range,
        evidence_head=evidence_head,
    )
    try:
        _spawn(run)
    except BaseException as exc:
        _drop_generation(job)
        job.outcome = exc
        job.done.set()
        raise
    return job, True


def _run_generation(
    job: _Generation,
    target: Target,
    evidence: list[CommitEvidence],
    provider: str,
    model: str | None,
    level: str,
    *,
    before_generate: Callable[[], None] | None,
    min_depth: str,
    allow_description: Callable[[], bool] | None,
    review_scope: ReviewScope | None,
    target_range: tuple[int, int] | None,
    evidence_head: str = "",
) -> None:
    """The body of a generation job (plan 81 section 4.2, steps 1-8).

    Waits for a permit of :data:`GENERATIONS_MAX`, looks the card up again
    (a hit ends the job without an LLM call), lifts the level once more
    with the row that lookup saw, describes the bundle's commits (one
    worker, the usual wall), generates and stores the card as the inline
    miss path does, and starts a completion for a partial card. An
    ``AnalyzeError`` / ``LlmError`` is remembered for
    :data:`CARD_RETRY_COOLDOWN_SEC` under ``(key, ring0 fingerprint)``.
    Nothing is stored once the project's stop event is set. Every path
    ends with an outcome, the job out of the registry and ``done`` set.
    """
    stop = job.stop
    permits = _generation_permits()
    try:
        while not permits.acquire(timeout=_GENERATION_TICK_SEC):
            if stop.is_set():
                return
        with _generations_lock:
            job.running = True
        if stop.is_set():
            return
        found = lookup_card(target, evidence, provider, model, min_depth=min_depth)
        if found.card is not None:
            job.outcome = Hit(found.card)
            return
        seen = found.seen
        level = _lifted_level(level, seen, evidence)
        fresh = _fresh_evidence(evidence)
        if stop.is_set():
            return
        config = get_config()
        bundle = card_bundle_for(fresh, config.rationale, level)
        items = list(bundle.items)
        outcome = backfill_evidence_descriptions(
            items,
            target_path=target.path,
            allow=allow_description,
            max_commits=len(items),
            workers=1,
            on_start=lambda k: job.set_phase(2, k),
        )
        blocked = usage_blocked()
        if blocked is not None:
            job.outcome = GenerationNotPermitted(reason=BUDGET_EXCEEDED, scope=blocked)
            return
        if stop.is_set():
            return
        job.set_phase(3, job.describing)
        rationale = RationaleGenerator.from_config(config).generate(
            fresh,
            symbol_context=_symbol_context(target),
            subject=target.qualified_name or target.path,
            bundle=bundle,
            missing_descriptions=_missing_reasons(outcome),
            target_path=target.path,
            **_thread_inputs(review_scope, target_range),
        )
        if stop.is_set():
            return
        # A context commit the prompt left out is not waited for (plan 62
        # section 13.4). The fingerprint is over SHAs only: the request's
        # evidence is the row's.
        coverage = getattr(rationale, "coverage", None)
        omitted = coverage.omitted_shas if coverage is not None else frozenset()
        waiting = sorted(outcome.waiting - omitted)
        cached_at = store_cached(
            target,
            evidence,
            rationale,
            provider,
            model,
            deferred_shas=" ".join(waiting),
            seen=seen,
            depth=depth_of(level),
            context_shas=_rendered_context(bundle, rationale),
            built_head=_built_head(evidence_head),
        )
        with _generations_lock:
            _generation_failures.pop((job.key, job.fingerprint), None)
        _drop_generation(job)
        if cached_at is None:
            # A deeper card of the same lines landed meanwhile: it stays.
            cached_at = _now_iso()
            completing = False
        else:
            # A stop since the store (the project removed): no completion,
            # and one started now watches this job's event, never a new one.
            completing = (
                bool(waiting)
                and not stop.is_set()
                and _may_spend()
                and _start_completion(
                    target,
                    evidence,
                    provider,
                    model,
                    allow_description,
                    before_generate,
                    depth=depth_of(level),
                    review_scope=review_scope,
                    target_range=target_range,
                    evidence_head=evidence_head,
                    stop=stop,
                )
            )
        job.outcome = Generated(
            rationale=rationale,
            level=level,
            cached_at=cached_at,
            waiting=tuple(waiting),
            completing=completing,
            lifted=depth_of(level) > job.requested_depth,
        )
    except (AnalyzeError, LlmError) as exc:
        _log.warning(
            "generating the rationale card of %s:%d-%d failed: %s",
            target.path,
            target.line_start,
            target.line_end,
            exc,
        )
        now = time.monotonic()
        with _generations_lock:
            _prune_failures(now)
            _generation_failures[(job.key, job.fingerprint)] = (
                now,
                _GENERATION_FAILURE_CODE,
            )
        job.outcome = exc
    except Exception as exc:  # noqa: BLE001 - the waiter raises it as its own error
        _log.warning(
            "generating the rationale card of %s:%d-%d failed: %s",
            target.path,
            target.line_start,
            target.line_end,
            exc,
        )
        job.outcome = exc
    finally:
        _drop_generation(job)
        with _generations_lock:
            held = job.running
            job.running = False
        if held:
            permits.release()
        if job.outcome is None:
            job.outcome = STOPPED
        job.done.set()


def _cached_only_card(
    target: Target,
    evidence: list[CommitEvidence],
    provider: str,
    pinned_model: str | None,
    *,
    mark_generated: bool,
) -> tuple[dict, str] | None:
    """The looser lookup behind ``cached_only``: a stale or overlapping card.

    Reads only the cache and git - no LLM call, no backfill, no store.
    The exact key's row is returned whatever its fingerprint (``stale``
    when the target's own lines got new commits since, the Ring 0 check;
    ``context_stale`` when other commits touched the file, counted apart);
    without one, the best row of the same file whose range overlaps
    ``target`` (:func:`~whygraph.mcp.rationale_cache.lookup_overlapping`),
    whose ``stale`` and ``context_stale`` are checked against the evidence
    of its own range.

    Returns
    -------
    tuple[dict, str] or None
        The card plus ``match``, ``stale``, ``context_stale`` and (overlap)
        ``card_range``, and the row's level; ``None`` when no row matches.
        ``partial`` / ``describing`` come from the row; nothing is started
        to complete it. Counts and refs are over the bundle at the row's
        level.
    """
    generated = False if mark_generated else None
    row = lookup_exact(target, provider, pinned_model)
    if row is not None:
        card = _format_response(
            target,
            row.rationale,
            _card_items(evidence, row.level),
            row.cached_at,
            generated=generated,
            context_stale=row.context_newer(evidence) > 0,
            **_partial_fields(row),
        )
        return {**card, "match": "exact", "stale": row.is_stale(evidence)}, row.level
    row = lookup_overlapping(target, provider, pinned_model)
    if row is None:
        return None
    card_target = Target(
        path=target.path,
        line_start=row.line_start,
        line_end=row.line_end,
        qualified_name=row.qualified_name,
    )
    try:
        card_evidence = collect_evidence(card_target, limit=20)
    except WhyGraphError:
        # The card's range no longer blames (the file shrank past it):
        # its lines certainly changed since.
        card_evidence = []
    card = _format_response(
        target,
        row.rationale,
        _card_items(card_evidence, row.level) if card_evidence else [],
        row.cached_at,
        generated=generated,
        context_stale=bool(card_evidence) and row.context_newer(card_evidence) > 0,
        **_partial_fields(row),
    )
    return {
        **card,
        "match": "overlap",
        "stale": row.is_stale(card_evidence),
        "card_range": {"line_start": row.line_start, "line_end": row.line_end},
    }, row.level


def _with_depth(
    card: dict,
    resolution: DepthResolution | None,
    level: str,
    evidence: list[CommitEvidence],
    served: str = SERVED_CACHED,
) -> dict:
    """``card`` plus ``depth`` and ``deeper`` (plan 62 section 14.4); as is without a resolution."""
    if resolution is None:
        return card
    ceiling = effective_ceiling(get_config().rationale)
    return {
        **card,
        "depth": depth_block(resolution, level, served),
        "deeper": deeper(level, ceiling, evidence),
    }


def card_wait_for(intent: str | None) -> float | None:
    """How long a card miss of ``intent`` may wait before the card-less answer.

    Plan 81 section 3: computed by the MCP tool for a local project (and by
    the platform's card route for a request that accepts a card-less
    answer), then passed to :func:`rationale_card` as ``wait_sec``.

    Parameters
    ----------
    intent : str or None
        The caller's intent.

    Returns
    -------
    float or None
        :data:`CARD_WAIT_SEC` (read now) for an intent in
        :data:`~whygraph.mcp.rationale_depth.FAST_INTENTS` while the bound
        project's ``[rationale].force_full_cards`` is false; otherwise
        ``None``: the caller waits for the full card.
    """
    if intent not in FAST_INTENTS or get_config().rationale.force_full_cards:
        return None
    return float(CARD_WAIT_SEC)


def _compact_len(value: object) -> int:
    """Characters of ``value`` as compact JSON."""
    return len(json.dumps(value, separators=(",", ":"), default=str))


def card_commits(items: Sequence[CommitEvidence]) -> tuple[list[dict[str, Any]], int]:
    """The commits of a card-less answer, in the order given, inside the size caps.

    Each item is the compact shape of ``whygraph_evidence_for``
    (:func:`~whygraph.mcp.evidence.shape_evidence_item` over
    :func:`~whygraph.mcp.evidence.evidence_dicts`, so its clips and dropped
    fields carry over) plus ``body``: ``llm_description`` cut at
    :data:`~whygraph.mcp.history_search.SEARCH_DESCRIPTION_CHARS`, the
    commit message's ``body`` at
    :data:`~whygraph.mcp.history_search.SEARCH_BODY_CHARS` (``None`` when
    empty). Items are added in order, at most :data:`FALLBACK_COMMITS_MAX`,
    until the next one would take the compact JSON of the list past
    :data:`~whygraph.mcp.history_search.SEARCH_PAYLOAD_BUDGET`.

    Parameters
    ----------
    items : Sequence[CommitEvidence]
        The commits, in answer order (a card's bundle: Ring 0, then Ring 1).

    Returns
    -------
    tuple[list[dict], int]
        The shaped commits and how many of ``items`` were left out.
    """
    head = list(items[:FALLBACK_COMMITS_MAX])
    commits: list[dict[str, Any]] = []
    spent = 2  # the list's brackets
    for entry, item in zip(evidence_dicts(head, None), head):
        row = shape_evidence_item(
            {**entry, "lines": [list(r) for r in item.lines or ()] or None}
        )
        row["llm_description"] = _clip(row["llm_description"], SEARCH_DESCRIPTION_CHARS)
        body = (entry["commit"].get("body") or "").strip()
        row["body"] = _clip(body, SEARCH_BODY_CHARS) if body else None
        cost = _compact_len(row) + (1 if commits else 0)
        if spent + cost > SEARCH_PAYLOAD_BUDGET:
            break
        commits.append(row)
        spent += cost
    return commits, len(items) - len(commits)


def _fallback_answer(
    target: Target,
    evidence: list[CommitEvidence],
    level: str,
    status: str,
    *,
    completing: bool,
    reason: str | None = None,
    error_code: str | None = None,
) -> dict:
    """The card-less answer of a fast-intent miss (plan 81 section 4.3).

    ``{"status", "target", "completing", "reason"?, "error_code"?,
    "commits", "commits_omitted"}``; ``commits`` are the bundle's at
    ``level`` (:func:`card_commits` over :func:`_card_items`).
    """
    answer: dict[str, Any] = {
        "status": status,
        "target": target_dict(target),
        "completing": completing,
    }
    if reason is not None:
        answer["reason"] = reason
    if error_code is not None:
        answer["error_code"] = error_code
    commits, omitted = card_commits(_card_items(evidence, level))
    answer["commits"] = commits
    answer["commits_omitted"] = omitted
    return answer


def _relay_phase(
    job: _Generation,
    sent: set[int],
    progress: Callable[[int, str], None] | None,
) -> None:
    """Send the progress steps ``job`` has reached and ``sent`` lacks, from this thread.

    Step 2 only when the job describes any commit, as on the inline path.
    The job itself never gets ``progress``: the MCP channel works only on
    the request's worker thread.
    """
    if progress is None:
        return
    phase = job.phase
    describing = job.describing
    if phase >= 2 and describing and 2 not in sent:
        sent.add(2)
        progress(2, f"describing {describing} commits")
    if phase >= 3 and 3 not in sent:
        sent.add(3)
        progress(3, "generating card")


def _await_generation(
    job: _Generation,
    deadline: float | None,
    progress: Callable[[int, str], None] | None,
) -> Literal["done", "stopped", "timeout"]:
    """Wait for ``job`` in ticks of :data:`_GENERATION_TICK_SEC`, relaying its progress.

    Returns ``"done"`` once its outcome is set, ``"stopped"`` as soon as
    the project's stop event is set (without waiting for a provider call to
    return), and ``"timeout"`` at ``deadline`` (``None``: no limit).
    """
    sent: set[int] = set()
    while True:
        _relay_phase(job, sent, progress)
        if job.done.is_set():
            return "done"
        if job.stop.is_set():
            return "stopped"
        tick = _GENERATION_TICK_SEC
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "timeout"
            tick = min(remaining, tick)
        job.done.wait(tick)


def _job_card(
    outcome: Generated | Hit,
    target: Target,
    evidence: list[CommitEvidence],
    *,
    started: bool,
    mark_generated: bool,
    resolution: DepthResolution | None,
) -> dict:
    """The card of a finished job, formatted with this caller's own evidence and target.

    ``generated`` is true only for the call that started the job. A
    :class:`Generated` card says "built to keep the deeper card" only when
    the job lifted its level; a :class:`Hit` is served as the hit branch
    serves a row, and nothing is started for it.
    """
    if isinstance(outcome, Hit):
        row = outcome.row
        card = _format_response(
            target,
            row.rationale,
            _card_items(evidence, row.level),
            row.cached_at,
            generated=False if mark_generated else None,
            completing=False,
            # The job's lookup judged the row by the starter's evidence: the
            # same Ring 0, but the context ring may differ.
            context_stale=row.context_newer(evidence) > 0,
            **_partial_fields(row),
        )
        return _with_depth(card, resolution, row.level, evidence)
    card = _format_response(
        target,
        outcome.rationale,
        _card_items(evidence, outcome.level),
        outcome.cached_at,
        generated=started if mark_generated else None,
        partial=bool(outcome.waiting),
        describing=len(outcome.waiting),
        completing=outcome.completing,
        context_stale=False,
    )
    return _with_depth(
        card,
        resolution,
        outcome.level,
        evidence,
        SERVED_KEPT if outcome.lifted else SERVED_CACHED,
    )


def _waited_card(
    target: Target,
    evidence: list[CommitEvidence],
    provider: str,
    model: str | None,
    level: str,
    seen: CachedCard | None,
    *,
    wait_sec: float,
    before_generate: Callable[[], None] | None,
    allow_description: Callable[[], bool] | None,
    min_depth: str,
    review_scope: ReviewScope | None,
    target_range: tuple[int, int] | None,
    owner: int | None,
    owner_max: int | None,
    progress: Callable[[int, str], None] | None,
    mark_generated: bool,
    resolution: DepthResolution | None,
    evidence_head: str = "",
) -> dict:
    """Step 7 of plan 81 section 4.3: the bounded wait of a fast-intent miss.

    ``level`` is the requested (pre-lift) level. A recent failure of these
    commits answers ``not_generated`` / ``failed_recently``; a full
    registry ``not_generated`` / ``busy``. Otherwise a job is started or
    joined and waited for until ``wait_sec`` has passed: its card is
    returned, its error raised as a new one (:func:`_waiter_error`), and a
    timeout answers ``generating`` with ``completing: true`` (a stop of
    the project: ``completing: false``). A joiner whose starter was refused
    starts its own job, under its own ``before_generate``. An exception
    from ``before_generate`` propagates.
    """
    lifted = _lifted_level(level, seen, evidence)
    code = _recent_failure(
        _generation_key(target, provider, model, lifted), ring0_fingerprint(evidence)
    )
    if code is not None:
        return _fallback_answer(
            target,
            evidence,
            lifted,
            "not_generated",
            completing=False,
            reason="failed_recently",
            error_code=code,
        )
    deadline = time.monotonic() + wait_sec
    while True:
        begun = _start_generation(
            target,
            evidence,
            provider,
            model,
            level,
            seen,
            before_generate=before_generate,
            min_depth=min_depth,
            allow_description=allow_description,
            review_scope=review_scope,
            target_range=target_range,
            owner=owner,
            owner_max=owner_max,
            evidence_head=evidence_head,
        )
        if begun is None:
            return _fallback_answer(
                target,
                evidence,
                lifted,
                "not_generated",
                completing=False,
                reason="busy",
            )
        job, started = begun
        state = _await_generation(job, deadline, progress)
        if state != "done":
            return _fallback_answer(
                target,
                evidence,
                lifted,
                "generating",
                completing=state == "timeout",
            )
        outcome = job.outcome
        if outcome == REFUSED:
            continue  # the starter's budget refused it; this caller's decides now
        break
    if outcome == STOPPED:
        return _fallback_answer(
            target, evidence, lifted, "generating", completing=False
        )
    if isinstance(outcome, BaseException):
        raise _waiter_error(outcome)
    return _job_card(
        outcome,
        target,
        evidence,
        started=started,
        mark_generated=mark_generated,
        resolution=resolution,
    )


def _joined_card(
    job: _Generation,
    target: Target,
    evidence: list[CommitEvidence],
    *,
    progress: Callable[[int, str], None] | None,
    mark_generated: bool,
    resolution: DepthResolution | None,
) -> dict | None:
    """Step 6 of plan 81 section 4.3: a blocking caller waits on a running job.

    No time limit; the project's stop event raises at once. ``None`` when
    the job was refused before it ran: the caller then runs its own inline
    path.

    Raises
    ------
    WhyGraphError
        The project was removed meanwhile.
    RationaleGenerationError, GenerationNotPermitted
        The job failed (:func:`_waiter_error`).
    """
    if _await_generation(job, None, progress) == "stopped":
        raise WhyGraphError("the project was removed")
    outcome = job.outcome
    if outcome == STOPPED:
        raise WhyGraphError("the project was removed")
    if outcome == REFUSED:
        return None
    if isinstance(outcome, BaseException):
        raise _waiter_error(outcome)
    return _job_card(
        outcome,
        target,
        evidence,
        started=False,
        mark_generated=mark_generated,
        resolution=resolution,
    )


def _grown_items(
    target: Target,
    evidence: list[CommitEvidence],
    seen: CachedCard,
    need: int,
    *,
    followed: bool,
) -> list[CommitEvidence] | None:
    """The new Ring 0 items of a grown row (plan 81 section 4.6, D4), or ``None``.

    Only the row that was at the key (never one the lookup just followed
    there), at least ``need`` deep, whose trusted stored Ring 0
    (:meth:`~whygraph.mcp.rationale_cache.CachedCard.ring0_delta`) lacks 1
    to :data:`STALE_ADDED_MAX` current SHAs. A row that also lost SHAs
    qualifies only for a symbol target of its own symbol
    (:func:`subset_same_symbol`) whose lost SHAs are all in ``HEAD``'s
    history (:func:`subset_removed_reachable`). Any doubt is ``None``.
    """
    if followed or seen.depth is None or seen.depth < need:
        return None
    delta = seen.ring0_delta(evidence)
    if delta is None:
        return None
    added, removed = delta
    if not 1 <= len(added) <= STALE_ADDED_MAX:
        return None
    if removed:
        if not subset_same_symbol(target, seen):
            return None
        try:
            if not subset_removed_reachable(removed):
                return None
        except Exception:  # noqa: BLE001 - fail closed: the miss path decides
            _log.debug("removed Ring 0 SHAs unreadable; not served", exc_info=True)
            return None
    items: list[CommitEvidence] = []
    taken: set[str] = set()
    for item in evidence:
        sha = item.commit.sha
        if item.source in LINE_LEVEL_SOURCES and sha in added and sha not in taken:
            taken.add(sha)
            items.append(item)
    return items


def _regenerate_served(
    target: Target,
    evidence: list[CommitEvidence],
    provider: str,
    model: str | None,
    level: str,
    seen: CachedCard,
    *,
    before_generate: Callable[[], None] | None,
    allow_description: Callable[[], bool] | None,
    min_depth: str,
    review_scope: ReviewScope | None,
    target_range: tuple[int, int] | None,
    owner: int | None,
    owner_max: int | None,
    evidence_head: str | None = None,
) -> bool:
    """Start or join the regeneration of a row served at once; whether one runs.

    ``False``, with nothing started, when the caller may not spend
    (:func:`_may_spend`), a job of these commits failed inside the cooldown
    (:func:`_recent_failure`), the registry is full, or
    :func:`_start_generation` raises (a ``before_generate`` refusal; on a
    platform an API error): the served card then says ``completing: false``.
    ``evidence_head`` is as for :func:`rationale_card`.
    """
    if not _may_spend():
        return False
    lifted = _lifted_level(level, seen, evidence)
    key = _generation_key(target, provider, model, lifted)
    if _recent_failure(key, ring0_fingerprint(evidence)) is not None:
        return False
    try:
        begun = _start_generation(
            target,
            evidence,
            provider,
            model,
            level,
            seen,
            before_generate=before_generate,
            min_depth=min_depth,
            allow_description=allow_description,
            review_scope=review_scope,
            target_range=target_range,
            owner=owner,
            owner_max=owner_max,
            evidence_head=_evidence_head(evidence_head),
        )
    except Exception as exc:  # noqa: BLE001 - the served card says completing: false
        _log.info(
            "the served rationale card of %s:%d-%d is not regenerated: %s",
            target.path,
            target.line_start,
            target.line_end,
            exc,
        )
        return False
    return begun is not None


def _served_at_once(
    target: Target,
    evidence: list[CommitEvidence],
    provider: str,
    model: str | None,
    level: str,
    seen: CachedCard | None,
    *,
    followed: bool,
    min_depth: str,
    before_generate: Callable[[], None] | None,
    allow_description: Callable[[], bool] | None,
    review_scope: ReviewScope | None,
    target_range: tuple[int, int] | None,
    owner: int | None,
    owner_max: int | None,
    mark_generated: bool,
    resolution: DepthResolution | None,
    note: Callable[[str], None] | None,
    evidence_head: str | None = None,
) -> dict | None:
    """Step 3 of plan 81 section 4.3: the rejected row ``seen``, served at once (4.6).

    For a fast intent only. Two kinds of row qualify; a legacy row never does:

    - **grown** (D4, :func:`_grown_items`): served with ``stale: true`` and
      ``changed_since``, the new Ring 0 commits in the shape of
      :func:`card_commits`;
    - **shallow or context-stale** (D11): an exact or followed row whose
      fingerprint is the current Ring 0 and that missed only because it is
      shallower than ``min_depth`` or has :data:`CONTEXT_REFRESH_COMMITS`
      or more newer context commits; served as it is (its own ``depth``
      block and ``context_stale``) with ``stale: false``.

    Either way one regeneration is started or joined
    (:func:`_regenerate_served`), and ``completing`` says whether it was. A
    partial row keeps ``partial`` / ``describing`` and starts no completion
    (the regeneration replaces it). ``level`` is the requested (pre-lift)
    level. ``None`` when ``seen`` qualifies for neither: the miss path goes on.
    """
    if seen is None or seen.depth is None:
        return None
    need = depth_of(min_depth)
    changed: list[CommitEvidence] | None = None
    if seen.evidence_fingerprint == ring0_fingerprint(evidence):
        if (
            seen.depth >= need
            and seen.context_newer(evidence) < CONTEXT_REFRESH_COMMITS
        ):
            return None  # not a miss on depth or context
    else:
        changed = _grown_items(target, evidence, seen, need, followed=followed)
        if changed is None:
            return None
    completing = _regenerate_served(
        target,
        evidence,
        provider,
        model,
        level,
        seen,
        before_generate=before_generate,
        allow_description=allow_description,
        min_depth=min_depth,
        review_scope=review_scope,
        target_range=target_range,
        owner=owner,
        owner_max=owner_max,
        evidence_head=evidence_head,
    )
    card = _format_response(
        target,
        seen.rationale,
        _card_items(evidence, seen.level),
        seen.cached_at,
        generated=False if mark_generated else None,
        completing=completing,
        context_stale=seen.context_newer(evidence) > 0,
        **_partial_fields(seen),
    )
    card = _with_depth(card, resolution, seen.level, evidence)
    card["stale"] = changed is not None
    if changed is not None:
        card["changed_since"] = card_commits(changed)[0]
    else:
        _card_read_detail.set("shallow_served")
    if note is not None:
        note(
            "rationale cache hit (" + ("shallow" if changed is None else "stale") + ")"
        )
    return card


def rationale_card(
    target: Target,
    evidence: list[CommitEvidence],
    *,
    before_generate: Callable[[], None] | None = None,
    allow_description: Callable[[], bool] | None = None,
    force_refresh: bool = False,
    cached_only: bool = False,
    mark_generated: bool = False,
    progress: Callable[[int, str], None] | None = None,
    note: Callable[[str], None] | None = None,
    review_scope: ReviewScope | None = None,
    target_range: tuple[int, int] | None = None,
    level: str = DEFAULT_LEVEL,
    resolution: DepthResolution | None = None,
    wait_sec: float | None = None,
    owner: int | None = None,
    owner_max: int | None = None,
    accept_subset: AcceptSubset | None = None,
    evidence_head: str | None = None,
) -> dict:
    """The rationale card of ``target`` from ``evidence``: cached, or generated and cached.

    The half of :func:`whygraph_rationale_brief` after the target is
    resolved and its evidence collected, shared with the platform's
    ``POST /api/v1/projects/{slug}/rationale``.

    Parameters
    ----------
    target : Target
        The resolved code chunk (its path and range key the cache).
    evidence : list[CommitEvidence]
        Its evidence (the SHAs fingerprint the cache row).
    before_generate : callable, optional
        Called on a cache miss before anything is spent (the platform's
        org card budget raises from it), and by a background completion
        before it generates the card again.
    allow_description : callable, optional
        The description backfill's budget (see
        :func:`~whygraph.mcp.evidence.backfill_evidence_descriptions`).
    force_refresh : bool, default False
        Skip the cache lookup and generate a new card (still stored, and
        still subject to the generation gates and ``before_generate``). A
        deeper row of the same lines is regenerated at its own depth, never
        replaced by a shallower card.
    cached_only : bool, default False
        Never generate: a hit gets ``match: "exact"`` and ``stale: false``;
        on a miss, return the key's row even with a stale fingerprint
        (``stale: true``) or the best overlapping row of the same file
        (``match: "overlap"`` plus ``card_range``, see
        :func:`_cached_only_card`), and otherwise
        ``{"status": "not_cached", "target"}`` - no generation gate, no
        backfill, no LLM call. Ignored with ``force_refresh``.
    mark_generated : bool, default False
        Add ``evidence`` (:func:`card_evidence_refs`) and ``generated`` to
        the card (the MCP tool's shape; ``/api/v1`` leaves them out).
    progress : callable, optional
        Called as ``progress(step, message)`` for step 2 ("describing k
        commits", only when the backfill describes any) and step 3
        ("generating card") of :data:`PROGRESS_STEPS` on a cache miss.
    note : callable, optional
        Called with a one-line cache hit / miss message.
    review_scope : ReviewScope, optional
        The target file's review-thread scope (its rename aliases and
        current lines), computed once by the caller at request time and
        reused by a background completion. ``None`` (default) keeps review
        threads out of the card (fail closed).
    target_range : tuple[int, int], optional
        The target's line range in ``review_scope.current_lines``; ``None``
        keeps review threads out too.
    level : str, optional
        The depth level the card is wanted at
        (:data:`~whygraph.analyze.card_bundle.LEVELS`); default
        :data:`~whygraph.analyze.card_bundle.DEFAULT_LEVEL`. A cached card
        at least as deep is served; a generated card is built at it (or at a
        deeper row's level, see Notes).
    resolution : DepthResolution, optional
        The resolver's answer
        (:func:`~whygraph.mcp.rationale_depth.resolve_for_target`, run by
        the caller before this lookup). When given it replaces ``level``
        with its ``resolved`` level, accepts a cached card of any depth for
        ``any_cached_depth``, and the card gains ``depth`` and ``deeper``
        (a ``not_cached`` miss does not). The caller passes its
        ``cached_only`` as ``cached_only``.
    wait_sec : float, optional
        Set (by :func:`card_wait_for`) for a fast intent: a miss is built by
        a background job (:func:`_start_generation`) and waited for at most
        this long, then answered without a card (plan 81 section 4.3).
        ``None`` (default) waits for the full card: such a caller joins a
        running job of these lines at least as deep, else generates inline
        as before. Ignored with ``force_refresh`` and ``cached_only``.
    owner, owner_max : optional
        Passed to :func:`_start_generation`: who the job counts against and
        how many jobs that owner may have.
    accept_subset : callable, optional
        The subset rule of this read (:func:`subset_acceptor`), passed to
        the lookup. A hit it accepts is served with ``stale: false`` and
        starts no completion, so nothing rewrites the row with the smaller
        Ring 0; the ``card read`` log line says ``hit_subset``. ``None``
        (default; ``/api/v1`` and background jobs) leaves the lookup as
        before.
    evidence_head : str, optional
        The ``HEAD`` commit read before ``evidence`` was blamed
        (:attr:`~whygraph.mcp.evidence.EvidenceResult.head`). A card stores
        it as its ``built_head`` only if ``HEAD`` is still that commit at
        store time (plan 81 section 4.5, condition 6); ``""`` stores none.
        ``None`` (default) reads ``HEAD`` here, after the lookup.

    Returns
    -------
    dict
        The card (:func:`_format_response`), with ``context_stale``. A card
        generated while evidence commits still lacked a description is
        stored with them as its deferred SHAs and returned ``partial`` with
        ``describing`` set; a hit on such a card is served at once, and
        either case starts a background completion (``completing``) when
        the caller may spend (:func:`_start_completion`). A ``cached_only``
        call starts nothing. A generated card that could not be stored
        (a deeper card of the same lines landed meanwhile,
        :func:`~whygraph.mcp.rationale_cache.store_cached`) is served as is
        and starts nothing. With ``wait_sec`` a miss may instead answer
        without a card (:func:`_fallback_answer`): ``status``
        ``"generating"`` (the wait ran out, ``completing: true``, or the
        project was removed, ``completing: false``) or ``"not_generated"``
        (``reason`` ``"busy"``, or ``"failed_recently"`` with its
        ``error_code``), each with ``commits`` and ``commits_omitted``.
        Before that, a rejected row that grew by 1 to
        :data:`STALE_ADDED_MAX` Ring 0 commits, or that missed only on
        depth or context, is served at once with ``stale`` (and, when
        grown, ``changed_since``) and one regeneration (:func:`_served_at_once`).

    Notes
    -----
    The lookup (:func:`~whygraph.mcp.rationale_cache.lookup_card`) accepts
    a row at least as deep as the requested level and may move a row of the
    same symbol to the target's range. A miss on a deeper row whose Ring 0
    still matches (only its context went stale) regenerates at that row's
    depth. Counts and refs of a hit come from the bundle at the row's level.

    Raises
    ------
    ValueError
        ``level`` is not a known level.
    NoEvidenceError
        ``evidence`` is empty.
    GenerationNotPermitted
        A cache miss while the bound project context has ``llm_allowed``
        false (``reason`` from its ``llm_block``) or while the bound usage
        sink reports an exhausted hard-stopped budget
        (``reason="budget_exceeded"``) - raised before ``before_generate``,
        so no budget is charged. With ``wait_sec``, a row served at once is
        returned instead, with ``completing: false``.
    RationaleGenerationError
        The generator failed (also a background job this call waited for).
    WhyGraphError
        A blocking call's joined job was ended by the project's removal.
    """
    if not evidence:
        raise NoEvidenceError(_NO_EVIDENCE_MESSAGE, code="no_evidence")

    min_depth = level
    if resolution is not None:
        level = min_depth = resolution.resolved
        if resolution.any_cached_depth:
            min_depth = LEVELS[0]
    depth_of(level)  # an unknown level raises before anything is read
    config = get_config()
    provider, pinned_model = config.cache_identity("rationale")
    cached: CachedCard | None = None
    followed = False
    if force_refresh:
        # The row this card replaces: a deeper one of the same lines is
        # regenerated at its own depth below, never overwritten shallower.
        seen = lookup_exact(target, provider, pinned_model)
    else:
        found = lookup_card(
            target,
            evidence,
            provider,
            pinned_model,
            min_depth=min_depth,
            accept_subset=accept_subset,
        )
        cached, seen, followed = found.card, found.seen, found.followed
    if cached is not None:
        if note is not None:
            note("rationale cache hit")
        fields = _partial_fields(cached)
        completing = False
        if _subset_hit(cached, evidence):
            # Plan 81 section 4.5: a completion would store the smaller
            # Ring 0, so the row stays partial until the edits land.
            _card_read_detail.set("hit_subset")
        elif fields["partial"] and not cached_only and _may_spend():
            # Served at once: a partial-card hit never waits for an LLM call.
            completing = _start_completion(
                target,
                evidence,
                provider,
                pinned_model,
                allow_description,
                before_generate,
                depth=cached.depth,
                review_scope=review_scope,
                target_range=target_range,
                evidence_head=_evidence_head(evidence_head),
            )
        card = _format_response(
            target,
            cached.rationale,
            _card_items(evidence, cached.level),
            cached.cached_at,
            generated=False if mark_generated else None,
            completing=completing,
            context_stale=cached.context_stale,
            **fields,
        )
        card = _with_depth(card, resolution, cached.level, evidence)
        return {**card, "match": "exact", "stale": False} if cached_only else card
    if cached_only and not force_refresh:
        loose = _cached_only_card(
            target, evidence, provider, pinned_model, mark_generated=mark_generated
        )
        if note is not None:
            note(
                "rationale cache miss"
                if loose is None
                else f"rationale cache hit ({loose[0]['match']}"
                + (", stale)" if loose[0]["stale"] else ")")
            )
        if loose is None:
            return {"status": "not_cached", "target": target_dict(target)}
        return _with_depth(loose[0], resolution, loose[1], evidence)
    if wait_sec is not None and not force_refresh:
        # Plan 81 section 4.3 step 3: a grown or shallow row is served at
        # once, before the refusals (a caller that may not spend gets it
        # with completing: false).
        served = _served_at_once(
            target,
            evidence,
            provider,
            pinned_model,
            level,
            seen,
            followed=followed,
            min_depth=min_depth,
            before_generate=before_generate,
            allow_description=allow_description,
            review_scope=review_scope,
            target_range=target_range,
            owner=owner,
            owner_max=owner_max,
            mark_generated=mark_generated,
            resolution=resolution,
            note=note,
            evidence_head=evidence_head,
        )
        if served is not None:
            return served
    if note is not None:
        note("rationale cache " + ("bypassed" if force_refresh else "miss"))

    ctx = current_project()
    if ctx is not None and not ctx.llm_allowed:
        raise GenerationNotPermitted(
            reason=ctx.llm_block or "role", scope=ctx.llm_block_scope
        )
    # A budget exhausted during this request (a chat tool's card after the
    # turn's earlier rounds spent it): the bound sink knows, the context not.
    blocked = usage_blocked()
    if blocked is not None:
        raise GenerationNotPermitted(reason=BUDGET_EXCEEDED, scope=blocked)
    # The HEAD the caller's evidence was taken at (plan 81 section 4.5,
    # condition 6): stored only if it is still HEAD when the card is stored.
    head = _evidence_head(evidence_head)
    if wait_sec is not None and not force_refresh:
        return _waited_card(
            target,
            evidence,
            provider,
            pinned_model,
            level,
            seen,
            wait_sec=wait_sec,
            before_generate=before_generate,
            allow_description=allow_description,
            min_depth=min_depth,
            review_scope=review_scope,
            target_range=target_range,
            owner=owner,
            owner_max=owner_max,
            progress=progress,
            mark_generated=mark_generated,
            resolution=resolution,
            evidence_head=head,
        )
    level = _lifted_level(level, seen, evidence)
    if not force_refresh:
        # A blocking caller joins a running job of these lines at least as
        # deep; a queued one is not joined (its re-lookup finds this card).
        job = _running_generation(
            _generation_key(target, provider, pinned_model, level),
            ring0_fingerprint(evidence),
        )
        if job is not None:
            card = _joined_card(
                job,
                target,
                evidence,
                progress=progress,
                mark_generated=mark_generated,
                resolution=resolution,
            )
            if card is not None:
                return card
    if before_generate is not None:
        before_generate()
    # What the card includes (plan 62 section 13.4), chosen before anything
    # is described: only these commits are described, rendered and counted.
    bundle = card_bundle_for(evidence, config.rationale, level)
    items = list(bundle.items)
    # Cache miss — lazily backfill any bundle commit whose `llm_description`
    # is NULL (e.g. after a `--skip-analyze` scan) so the
    # rationale prompt sees the richer per-commit summaries. Bulk commits
    # are described per-file against the target's path instead. The cache
    # fingerprint is sha256-over-sorted-SHAs, so backfilling here does
    # not affect cache keys. A card may describe every commit it includes
    # (never one it leaves out); the wall still bounds the wait, and what
    # it leaves waiting is stored as the card's deferred SHAs and completed
    # in the background.
    outcome = backfill_evidence_descriptions(
        items,
        target_path=target.path,
        allow=allow_description,
        max_commits=len(items),
        on_start=(
            None
            if progress is None
            else lambda k: progress(2, f"describing {k} commits")
        ),
    )

    if progress is not None:
        progress(3, "generating card")
    try:
        rationale = RationaleGenerator.from_config(config).generate(
            evidence,
            symbol_context=_symbol_context(target),
            subject=target.qualified_name or target.path,
            bundle=bundle,
            missing_descriptions=_missing_reasons(outcome),
            target_path=target.path,
            **_thread_inputs(review_scope, target_range),
        )
    except (AnalyzeError, LlmError) as exc:
        raise RationaleGenerationError.wrap(
            "rationale generation failed", exc, code="provider_error"
        )

    # A context commit the prompt left out (its budget, the prompt cap) is
    # not waited for (plan 62 section 13.4).
    coverage = getattr(rationale, "coverage", None)
    omitted = coverage.omitted_shas if coverage is not None else frozenset()
    waiting = sorted(outcome.waiting - omitted)
    cached_at = store_cached(
        target,
        evidence,
        rationale,
        provider,
        pinned_model,
        deferred_shas=" ".join(waiting),
        seen=seen,
        depth=depth_of(level),
        context_shas=_rendered_context(bundle, rationale),
        built_head=_built_head(head),
    )
    if cached_at is None:
        # A deeper card of the same lines landed meanwhile: it stays, this
        # request serves its own card and completes nothing.
        cached_at = _now_iso()
        completing = False
    else:
        completing = (
            bool(waiting)
            and _may_spend()
            and _start_completion(
                target,
                evidence,
                provider,
                pinned_model,
                allow_description,
                before_generate,
                depth=depth_of(level),
                review_scope=review_scope,
                target_range=target_range,
                evidence_head=head,
            )
        )
    card = _format_response(
        target,
        rationale,
        items,
        cached_at,
        generated=True if mark_generated else None,
        partial=bool(waiting),
        describing=len(waiting),
        completing=completing,
        context_stale=False,
    )
    return _with_depth(card, resolution, level, evidence, SERVED_KEPT)


def _client_channel(
    ctx: Context | None,
) -> tuple[Callable[[int, str], None] | None, Callable[[str], None] | None]:
    """The progress and log senders for one MCP request, from its worker thread.

    The tool body runs on a worker thread (:func:`~whygraph.mcp.server.offload`),
    so each send hops back to the event loop with
    :func:`anyio.from_thread.run`. Progress goes through
    ``session.send_progress_notification`` with ``related_request_id`` -
    never ``ctx.report_progress``, which omits it, so the stateless HTTP
    transport would route the notification to a GET stream that does not
    exist and drop it. A failed send is logged and never fails the call.

    Returns
    -------
    tuple
        ``(progress, note)``: ``progress`` is ``None`` without a context
        or without a client ``progressToken``; ``note`` (``ctx.info``) is
        ``None`` without a context.
    """
    if ctx is None:
        return None, None
    try:
        request = ctx.request_context
    except ValueError:
        return None, None
    request_id = ctx.request_id

    def _send(fn: Callable[[], object]) -> None:
        try:
            anyio.from_thread.run(fn)
        except Exception as exc:  # noqa: BLE001 - a lost notification is not an error
            _log.debug("MCP notification not sent: %s", exc)

    def note(message: str) -> None:
        _send(functools.partial(ctx.info, message))

    token = request.meta.progressToken if request.meta else None
    if token is None:
        return None, note

    def progress(step: int, message: str) -> None:
        _send(
            functools.partial(
                request.session.send_progress_notification,
                token,
                float(step),
                float(PROGRESS_STEPS),
                message,
                related_request_id=request_id,
            )
        )

    return progress, note


INTENT_HELP = (
    "The task the card is for. Under the project's auto depth it picks the "
    "level: explain or review -> low (the lines' own commits); plan, edit, "
    "refactor or delete -> medium (plus nearby commits to the file). One "
    "level up for a symbol with many callers, one down near the budget "
    "limit, never above medium. review also "
    "accepts a cached card of any depth and makes cached_only default to "
    "true. edit, refactor or delete may return `status: generating` after "
    "about 10 s. Omit when none fits."
)
"""The ``intent`` input's description (the tool's ``inputSchema``)."""

DEPTH_HELP = (
    "A level instead of auto: low or medium (see intent). Capped at "
    "the project's ceiling, never refused. Omit unless the card's `deeper` "
    "says the next level adds what the task needs."
)
"""The ``depth`` input's description (the tool's ``inputSchema``)."""

IntentInput = Annotated[Intent | None, Field(description=INTENT_HELP)]
"""The tool's optional ``intent`` (plan 62 section 14.4)."""

DepthInput = Annotated[OfferedDepth | None, Field(description=DEPTH_HELP)]
"""The tool's optional ``depth``: ``low`` or ``medium``; any other value is refused."""


def whygraph_rationale_brief(
    path: str | None = None,
    line_start: int | None = None,
    line_end: int | None = None,
    qualified_name: str | None = None,
    force_refresh: bool = False,
    cached_only: bool | None = None,
    intent: str | None = None,
    depth: str | None = None,
    ctx: Context | None = None,
) -> RationaleCard:
    """MCP tool — a rationale card for a chunk of code.

    See :data:`~whygraph.mcp.descriptions.RATIONALE_BRIEF_DESCRIPTION` for the agent-facing summary.

    A previously generated card is returned from the SQLite-backed cache
    (see :mod:`whygraph.mcp.rationale_cache`) when the same target,
    provider, model, and evidence fingerprint are all unchanged.
    ``force_refresh=True`` skips that lookup and generates (and stores) a
    new card. ``cached_only=True`` never generates: it also accepts the
    key's card with a stale fingerprint (``stale: true``) or the card of
    an overlapping range (``match: "overlap"``, ``card_range``), and
    returns ``{"status": "not_cached", "target"}`` only when there is
    none (a linked project sends it to its platform; one that predates
    depth levels ignores it). ``None`` (the default) means ``True`` for
    ``intent="review"`` and ``False`` otherwise.

    ``intent`` (one of :data:`~whygraph.mcp.rationale_depth.INTENTS`) and
    ``depth`` (a level) choose the card's depth through
    :func:`~whygraph.mcp.rationale_depth.resolve_for_target`, before the
    cache lookup (plan 62 section 14.3); the card reports it as ``depth``
    and what the next level would add as ``deeper``. A ``depth`` above the
    project's ceiling is capped; one that is not a level is refused by the
    input schema.

    The card carries the top
    :data:`CARD_EVIDENCE_REFS` commits as ``evidence`` and ``generated``
    (whether this call paid for it).

    For a project linked to a WhyGraph platform the card comes from
    :func:`linked_rationale` instead, out of the platform's shared cache.

    ``ctx`` is injected by FastMCP (never part of the input schema): with a
    client ``progressToken`` the call reports :data:`PROGRESS_STEPS` steps
    - "evidence collected (n commits)", "describing k commits" and
    "generating card" (the last two on a cache miss only) - and logs the
    cache hit or miss through ``ctx.info``.
    """
    progress, note = _client_channel(ctx)
    target = resolve_target(
        path=path,
        line_start=line_start,
        line_end=line_end,
        qualified_name=qualified_name,
    )
    ctx = current_project()
    if ctx is not None and ctx.remote is not None:
        return linked_rationale(
            ctx.remote, target, intent=intent, depth=depth, cached_only=cached_only
        )
    return _brief(
        target,
        force_refresh=force_refresh,
        cached_only=cached_only,
        intent=intent,
        depth=depth,
        progress=progress,
        note=note,
    )


def _brief(
    target: Target,
    *,
    force_refresh: bool,
    cached_only: bool | None,
    progress: Callable[[int, str], None] | None,
    note: Callable[[str], None] | None,
    evidence: list[CommitEvidence] | None = None,
    intent: str | None = None,
    depth: str | None = None,
    wait_sec: float | None = None,
    accept_subset: AcceptSubset | None = None,
    evidence_head: str | None = None,
) -> RationaleCard:
    """The non-linked half of :func:`whygraph_rationale_brief`.

    Parameters
    ----------
    target : Target
        The resolved target.
    force_refresh : bool
        As for :func:`whygraph_rationale_brief`.
    cached_only : bool or None
        As for :func:`whygraph_rationale_brief`.
    progress, note : callable or None
        The client channel from :func:`_client_channel`.
    evidence : list of CommitEvidence or None
        ``collect_evidence(target, limit=20)`` when the caller already
        has it (so plans and the card share one list); collected here
        otherwise (:func:`collect_evidence_result`, which also builds
        ``accept_subset``).
    intent, depth : str or None, optional
        As for :func:`whygraph_rationale_brief`; resolved here, after the
        evidence and before the cache lookup.
    wait_sec : float or None, optional
        Passed to :func:`rationale_card`; only the registered tool sets it
        (:func:`card_wait_for`).
    accept_subset : callable or None, optional
        Passed to :func:`rationale_card` (:func:`subset_acceptor` of the
        caller's evidence); built here when ``evidence`` is collected here.
    evidence_head : str or None, optional
        Passed to :func:`rationale_card`: the ``HEAD`` read before the
        caller's blame; taken from the evidence result when ``evidence``
        is collected here.

    Returns
    -------
    RationaleCard
        The card, the ``cached_only`` card or the ``not_cached`` miss.

    Raises
    ------
    NoEvidenceError
        The target has no commits.
    """
    if evidence is None:
        result = collect_evidence_result(target, limit=20)
        evidence = result.evidence
        accept_subset = subset_acceptor(target, result)
        evidence_head = result.head
    if progress is not None:
        progress(1, f"evidence collected ({len(evidence)} commits)")
    # No evidence raises in rationale_card before anything is resolved.
    resolution = (
        resolve_for_target(
            target, evidence, intent=intent, depth=depth, cached_only=cached_only
        )
        if evidence
        else None
    )
    # Local blame reads the working tree, so the anchors are checked on it.
    return rationale_card(
        target,
        evidence,
        force_refresh=force_refresh,
        cached_only=resolution.cached_only if resolution is not None else False,
        resolution=resolution,
        mark_generated=True,
        progress=progress,
        note=note,
        review_scope=_local_review_scope(target),
        target_range=(target.line_start, target.line_end),
        wait_sec=wait_sec,
        accept_subset=accept_subset,
        evidence_head=evidence_head,
    )


CARD_OUTCOMES: tuple[str, ...] = (
    "hit",
    "hit_subset",
    "stale_served",
    "shallow_served",
    "generated",
    "generated_partial",
    "generating",
    "not_generated",
    "not_cached",
    "no_evidence",
    "linked",
    "error",
)
"""The outcome words of the ``card read`` log line (plan 81, 4.1)."""

_card_read_detail: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "whygraph_card_read_detail", default=None
)
"""Outcome the card cannot show (``hit_subset``, ``shallow_served``).

:func:`rationale_card` may set it during a read; the registered tool reads and
resets it, so it never leaks into the next call.
"""


def card_read_outcome(answer: dict[str, Any], *, linked: bool = False) -> str:
    """Name the outcome of one card read for the log line.

    Parameters
    ----------
    answer : dict
        The tool's answer.
    linked : bool, optional
        Whether the bound project is linked to a platform.

    Returns
    -------
    str
        One of :data:`CARD_OUTCOMES` (never ``error``).
    """
    status = answer.get("status")
    if status in ("not_cached", "no_evidence", "generating", "not_generated"):
        return str(status)
    if linked:
        return "stale_served" if answer.get("stale") else "linked"
    if answer.get("generated"):
        return "generated_partial" if answer.get("partial") else "generated"
    detail = _card_read_detail.get()
    if detail in CARD_OUTCOMES:
        return str(detail)
    return "stale_served" if answer.get("stale") else "hit"


def _rationale_brief_tool(
    path: PathInput = None,
    line_start: int | None = None,
    line_end: int | None = None,
    qualified_name: QualifiedNameInput = None,
    force_refresh: bool = False,
    cached_only: bool | None = None,
    intent: IntentInput = None,
    depth: DepthInput = None,
    ctx: Context | None = None,
) -> RationaleCard:
    """The registered ``whygraph_rationale_brief``; logs one ``card read`` line.

    Runs :func:`_rationale_brief_read` and writes one ``INFO`` line,
    ``card read outcome=<word> intent=<word|none> ms=<int>``, never a path,
    SHA or argument. Signature and answer are those of the read.
    """
    started = time.monotonic()
    token = _card_read_detail.set(None)
    outcome = "error"
    try:
        answer = _rationale_brief_read(
            path=path,
            line_start=line_start,
            line_end=line_end,
            qualified_name=qualified_name,
            force_refresh=force_refresh,
            cached_only=cached_only,
            intent=intent,
            depth=depth,
            ctx=ctx,
        )
        project = current_project()
        outcome = card_read_outcome(
            answer,  # type: ignore[arg-type]
            linked=project is not None and project.remote is not None,
        )
        return answer
    finally:
        _card_read_detail.reset(token)
        _log.info(
            "card read outcome=%s intent=%s ms=%d",
            outcome,
            intent if intent in INTENTS else "none",
            int((time.monotonic() - started) * 1000),
        )


def _rationale_brief_read(
    path: str | None = None,
    line_start: int | None = None,
    line_end: int | None = None,
    qualified_name: str | None = None,
    force_refresh: bool = False,
    cached_only: bool | None = None,
    intent: IntentInput = None,
    depth: DepthInput = None,
    ctx: Context | None = None,
) -> RationaleCard:
    """The registered ``whygraph_rationale_brief``: the card plus ``notes``.

    Same signature and behaviour as :func:`whygraph_rationale_brief` (its
    ``intent`` and ``depth`` carry their guidance in the input schema,
    :data:`INTENT_HELP` and :data:`DEPTH_HELP`; input validation refuses a
    level that is not offered), then
    every non-linked outcome gains the target's confirmed notes (data the
    members wrote, never fed into the card). A linked project gets the
    platform's card plus the platform's notes. Code with no commits raises
    ``no_evidence`` as before, unless confirmed notes exist, in which case
    ``{"status": "no_evidence", "target", "notes"}`` is returned. The same
    holds for ``plans`` (compact pointers to the committed plans that
    built the code, never fed to the card, omitted when empty or on a
    ``cached_only`` miss). For a fast intent a local miss waits at most
    :data:`CARD_WAIT_SEC` (:func:`card_wait_for`) and may answer
    ``generating`` or ``not_generated``, also with notes and plans.
    """
    progress, note = _client_channel(ctx)
    target = resolve_target(
        path=path,
        line_start=line_start,
        line_end=line_end,
        qualified_name=qualified_name,
    )
    project = current_project()
    if project is not None and project.remote is not None:
        from .notes_linked import linked_notes

        remote = project.remote
        repo = Repository(repo_root())
        try:
            linked_card, sendable = _linked_rationale(
                remote, target, intent=intent, depth=depth, cached_only=cached_only
            )
        except NoEvidenceError:
            found, _ = linked_notes(remote, repo, target, None)
            if not found:
                raise
            return {
                "status": "no_evidence",
                "target": target_dict(target),
                "notes": found,
                "platform": platform_block(remote),
            }
        found, supported = linked_notes(remote, repo, target, sendable)
        if found:
            linked_card["notes"] = found
        if not supported:
            linked_card.setdefault("platform", platform_block(remote))["notes"] = (
                "unsupported"
            )
        return linked_card  # type: ignore[return-value]
    notes = notes_for_target(target)
    result = collect_evidence_result(target, limit=20)
    evidence = result.evidence
    plans = guarded_plans_for(
        card_plan_shas(evidence), [target.path], target=target, scope="symbol"
    )
    try:
        card = _brief(
            target,
            force_refresh=force_refresh,
            cached_only=cached_only,
            intent=intent,
            depth=depth,
            progress=progress,
            note=note,
            evidence=evidence,
            wait_sec=card_wait_for(intent),
            accept_subset=subset_acceptor(target, result),
            evidence_head=result.head,
        )
    except NoEvidenceError:
        if not notes and not plans:
            raise
        reply: RationaleCard = {
            "status": "no_evidence",
            "target": target_dict(target),
        }
        if notes:
            reply["notes"] = notes
        if plans:
            reply["plans"] = plans
        return reply
    if notes:
        card["notes"] = notes
    if plans and card.get("status") != "not_cached":
        card["plans"] = plans
    return card


def register(mcp: FastMCP) -> None:
    """Attach the rationale tool to an MCP server."""
    mcp.tool(
        name="whygraph_rationale_brief",
        title=RATIONALE_BRIEF_ANNOTATIONS.title,
        description=RATIONALE_BRIEF_DESCRIPTION,
        annotations=RATIONALE_BRIEF_ANNOTATIONS,
    )(log_tool_errors(structured(RationaleCard)(_rationale_brief_tool)))
