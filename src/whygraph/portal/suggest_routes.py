"""The Suggest notes card over REST: ``/api/projects/{slug}/note-suggestions`` (plan 72 section 6.6).

Two routers, mounted by :mod:`whygraph.portal.app` beside the purpose
routers with ``linked_guard("Suggested notes")``:

- :data:`suggest_read_router` (``project.read``): ``GET`` - the card's state;
- :data:`suggest_write_router` (``project.scan_full``, usage source
  ``explorer``): ``POST`` - one run, on the provider and model the body
  names (plan 79; the ``[analyze]`` model when it names none), and
  ``GET /estimate`` - what a run on a chosen model would cost.

A run is two bounded, non-retrying model calls (extract, then judge) in the
portal process, in the request's worker thread. It copies
:mod:`whygraph.portal.purpose_routes` in order: the role and linked guards
(the mount), the throttle, the per-project single-flight (:data:`_RUNNING`,
project **ids**) and the portal-wide cap (:data:`_SLOTS`), the runner claim,
the budget, the key, the pending cap, the sources (read from the database
and from git objects at ``HEAD``; no checkout lock is needed, as for the
purpose), the calls, the proposals
(:func:`whygraph.mcp.notes.propose_suggestions`, which also writes the
``ok`` run row), the audit. No database session is open during a model call.

``_record`` writes ``failed``, ``blocked`` and ``no_input`` rows only. An
``unchanged`` answer, a ``409`` and a guard refusal write nothing. Audit
records carry ids, enums, the model and token counts - never a source or a
note text.
"""

from __future__ import annotations

import json
import threading
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy import delete
from sqlmodel import col, select

from whygraph.analyze.exceptions import AnalyzeError
from whygraph.analyze.note_candidates import (
    SuggestInvalid,
    cap,
    collect,
    fit_budget,
    read_fingerprints,
    rendered_size,
)
from whygraph.analyze.note_suggestions import (
    PROMPT_VERSION,
    extract,
    judge,
    judge_context,
    source_counts,
    to_suggestions,
)
from whygraph.core.config import ConfigError
from whygraph.core.usage import BUDGET_EXCEEDED, budget_message, usage_blocked
from whygraph.db.engine import get_session as project_session
from whygraph.db.models.note_suggest_run import NoteSuggestRun
from whygraph.db.models.pull_request import PullRequest
from whygraph.mcp import notes
from whygraph.mcp.rationale import GenerationNotPermitted
from whygraph.serve.errors import ServeError, WhyGraphError
from whygraph.services.git import Repository
from whygraph.services.llm import LlmError

from .area_suggest_routes import _check_model, _check_provider, _estimate_choice
from .authz import Action, OrgAccess, project_allowed
from .deps import BoundProject, bound_project, current_org, portal_state
from .estimate import suggest_estimate
from .notes_routes import _mapped, _uid
from .purpose_routes import _audit, _now, _run_cost, _show_cost
from .routes import _missing_key, _provider_key_missing
from .runner import ProjectBusy

suggest_read_router = APIRouter()
"""``GET``; mounted under ``project_db_access(PROJECT_READ)``."""

suggest_write_router = APIRouter()
"""``POST``; mounted under ``project_db_access(PROJECT_SCAN_FULL, usage_source="explorer")``."""

RUNS_KEPT = 50
"""Newest ``failed``, ``blocked`` and ``no_input`` rows kept per project; ``ok`` rows are never pruned."""

PENDING_MAX = 10
"""Waiting suggestions that block a new run (``409 suggestions_pending``)."""

MAX_CONCURRENT = 2
"""Runs at once, portal-wide: each holds a threadpool thread for minutes."""

SLOT_WAIT_SEC = 5.0
"""How long a run waits for a free slot before ``409 busy``."""

USER_LIMIT = 10
"""Run requests per member and org per hour (``429 throttled`` past it)."""

PROJECT_LIMIT = 20
"""Run requests per project per hour."""

_RUNNING: set[int] = set()
"""Project ids with a run in flight (the single-flight set)."""

_RUNNING_LOCK = threading.Lock()

_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT)
"""The portal-wide cap on runs in flight."""


class SuggestBody(BaseModel):
    """The ``POST`` body: the model the user chose; both empty means the ``[analyze]`` model."""

    provider: str = ""
    model: str = ""


# ---------------------------------------------------------------------------
# Single-flight
# ---------------------------------------------------------------------------


def _claim(project_id: int) -> bool:
    """Mark a run in flight for the project; ``False`` if one already is."""
    with _RUNNING_LOCK:
        if project_id in _RUNNING:
            return False
        _RUNNING.add(project_id)
        return True


def _release(project_id: int) -> None:
    with _RUNNING_LOCK:
        _RUNNING.discard(project_id)


def is_running(project_id: int) -> bool:
    """Whether a run is in flight for ``project_id`` (this process).

    Parameters
    ----------
    project_id : int
        ``projects.id``.

    Returns
    -------
    bool
        ``True`` while a ``POST`` for the project is past the single-flight
        check and has not returned.
    """
    with _RUNNING_LOCK:
        return project_id in _RUNNING


# ---------------------------------------------------------------------------
# Run rows
# ---------------------------------------------------------------------------


def _prune() -> None:
    """Keep the newest :data:`RUNS_KEPT` rows that are not ``ok``; never touch an ``ok`` row."""
    with project_session() as session:
        newest = (
            select(NoteSuggestRun.id)
            .where(col(NoteSuggestRun.status) != "ok")
            .order_by(col(NoteSuggestRun.id).desc())
            .limit(RUNS_KEPT)
        )
        session.exec(  # type: ignore[call-overload]
            delete(NoteSuggestRun).where(
                col(NoteSuggestRun.status) != "ok",
                col(NoteSuggestRun.id).not_in(newest),
            )
        )
        session.commit()


def _record(**values: Any) -> int:
    """Write one ``failed``, ``blocked`` or ``no_input`` row, prune, and return its id."""
    with project_session() as session:
        row = NoteSuggestRun(finished_at=_now(), **values)
        session.add(row)
        session.commit()
        session.refresh(row)
        run_id = int(row.id or 0)
    _prune()
    return run_id


def _last_run() -> NoteSuggestRun | None:
    with project_session() as session:
        row = session.exec(
            select(NoteSuggestRun).order_by(col(NoteSuggestRun.id).desc())
        ).first()
        if row is not None:
            session.expunge(row)
        return row


# ---------------------------------------------------------------------------
# The body
# ---------------------------------------------------------------------------


def _run_view(
    request: Request, project: BoundProject, run: NoteSuggestRun | None
) -> dict | None:
    if run is None:
        return None
    try:
        sources = json.loads(run.sources) if run.sources else {}
    except ValueError:
        sources = {}
    return {
        "id": run.id,
        "status": run.status,
        "proposed": run.proposed,
        "finished_at": run.finished_at,
        "provider": run.provider,
        "model": run.model,
        "tokens_in": run.tokens_in,
        "tokens_out": run.tokens_out,
        "sources": sources if isinstance(sources, dict) else {},
        "instructions_cut": bool(run.instructions_cut),
        "error_code": run.error_code,
        "cost_usd": _run_cost(request, project, run) if _show_cost(project) else None,
    }


def _github_state() -> tuple[bool, int]:
    """Whether any pull request is stored, and how many merged ones wait for a scan.

    A merged pull request waits when its author's trust is not stored yet, or
    its review threads were counted and not yet synced.
    """
    with project_session() as session:
        has_any = session.exec(select(PullRequest.number).limit(1)).first() is not None
        waiting = session.exec(
            select(PullRequest.number).where(
                col(PullRequest.merged_at).is_not(None),
                col(PullRequest.author_trusted).is_(None)
                | (
                    (col(PullRequest.review_threads_total) > 0)
                    & (col(PullRequest.review_threads_synced) == 0)
                ),
            )
        ).all()
    return has_any, len(waiting)


def _estimate(request: Request, project: BoundProject) -> dict:
    """The ``scan-estimate``-shaped estimate of one run, with ``missing_key``."""
    config = project.ctx.config
    body = suggest_estimate(
        config, overrides=portal_state(request).prices.for_org(project.org_id)
    )
    body["missing_key"] = _missing_key(config, ("analyze",))
    if not _show_cost(project):
        body.update(cost=None, tokens=None, cost_hidden=True)
    return body


def _body(request: Request, project: BoundProject) -> dict:
    """The section 7.2 body of ``GET`` (and of ``POST``, which adds ``unchanged``)."""
    with _mapped():
        pending = notes.pending_suggestions()
    has_github_data, stale_prs = _github_state()
    return {
        "running": is_running(project.id),
        "pending": pending,
        "can_suggest": project_allowed(project.role, Action.PROJECT_SCAN_FULL)
        and project.ctx.llm_allowed,
        "has_github_data": has_github_data,
        "stale_prs": stale_prs,
        "estimate": _estimate(request, project),
        "last_run": _run_view(request, project, _last_run()),
    }


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@suggest_read_router.get("")
def get_suggestions(request: Request) -> dict:
    """The Suggest notes card's state (plan 72 section 7.2).

    Returns
    -------
    dict
        ``running``, ``pending`` (suggested notes waiting for review),
        ``can_suggest``, ``has_github_data``, ``stale_prs`` (merged pull
        requests that wait for the next GitHub scan), ``estimate``
        (``missing_key``; ``cost`` / ``tokens`` ``None`` and ``cost_hidden``
        without ``project.usage``) and ``last_run`` (``None`` before any run;
        ``cost_usd`` is ``None`` without ``project.usage``).
    """
    return _body(request, bound_project(request))


def _throttle(request: Request, project: BoundProject, access: OrgAccess) -> None:
    """Count one request for the member and the project, or ``429 throttled``."""
    retry = portal_state(request).note_suggest.hit_all(
        [
            (("u", access.org_id, access.user_id), USER_LIMIT),
            (("p", project.id), PROJECT_LIMIT),
        ]
    )
    if retry is not None:
        raise ServeError(
            429,
            f"too many suggestion runs; try again in {retry} seconds",
            code="throttled",
        )


class _Spent:
    """The tokens of the calls made so far in one run."""

    def __init__(self) -> None:
        self.tokens_in: int | None = None
        self.tokens_out: int | None = None

    def add(self, tokens_in: int | None, tokens_out: int | None) -> None:
        if tokens_in is not None:
            self.tokens_in = (self.tokens_in or 0) + tokens_in
        if tokens_out is not None:
            self.tokens_out = (self.tokens_out or 0) + tokens_out

    def fields(self) -> dict[str, int | None]:
        return {"tokens_in": self.tokens_in, "tokens_out": self.tokens_out}


def _check_budget(
    request: Request,
    access: OrgAccess,
    project: BoundProject,
    started_at: str,
    run: dict[str, Any],
    spent: _Spent | None = None,
) -> None:
    """``llm_allowed``, then the bound sink's budget (``rationale_card``'s order).

    A refusal writes a ``blocked`` run row, then raises the
    :class:`~whygraph.mcp.rationale.GenerationNotPermitted` every spending
    surface shares. With ``spent`` (a check between the two calls) the row
    carries the tokens of the first call and the refusal is audited.
    """
    ctx = project.ctx
    reason, scope = None, None
    if not ctx.llm_allowed:
        reason, scope = ctx.llm_block or "role", ctx.llm_block_scope
    else:
        blocked = usage_blocked()
        if blocked is not None:
            reason, scope = BUDGET_EXCEEDED, blocked
    if reason is None:
        return
    tokens = spent.fields() if spent is not None else {}
    run_id = _record(
        started_at=started_at,
        status="blocked",
        error_code=reason,
        **{**run, **tokens},
    )
    if spent is not None:
        _audit(
            "notes_suggested",
            request,
            access,
            project,
            run_id=run_id,
            status="blocked",
            provider=run.get("provider"),
            model=run.get("model"),
            count=0,
            **tokens,
        )
    raise GenerationNotPermitted(
        "no notes were suggested: " + budget_message(scope)
        if reason == BUDGET_EXCEEDED
        else "you may not suggest notes here",
        reason=reason,
        scope=scope,
    )


@suggest_write_router.get("/estimate")
def suggest_estimate_for(
    request: Request, provider: str | None = None, model: str | None = None
) -> dict:
    """What one run would cost, at most, on a chosen model (plan 79).

    Parameters
    ----------
    provider, model : str, optional
        The model to price. Without either, the project's resolved
        ``[analyze]`` model. With only ``provider``, that provider's default
        model.

    Returns
    -------
    dict
        The ``scan-estimate``-shaped body with ``missing_key`` (the provider
        name when it has no stored key, else ``None``); ``cost`` / ``tokens``
        ``None`` and ``cost_hidden`` without ``project.usage``.

    Raises
    ------
    ServeError
        ``422 bad_provider`` / ``422 bad_model``.
    """
    project = bound_project(request)
    config = project.ctx.config
    provider, model = _estimate_choice(config, provider, model)
    body = suggest_estimate(
        config,
        provider=provider,
        model=model,
        overrides=portal_state(request).prices.for_org(project.org_id),
    )
    body["missing_key"] = (
        provider if provider and _provider_key_missing(config, provider) else None
    )
    if not _show_cost(project):
        body.update(cost=None, tokens=None, cost_hidden=True)
    return body


@suggest_write_router.post("")
def suggest_notes(
    request: Request,
    body: SuggestBody | None = None,
    access: OrgAccess = Depends(current_org),
) -> dict:
    """Run **Suggest notes**: up to two model calls, up to ten proposed notes (plan 72).

    Parameters
    ----------
    body : SuggestBody, optional
        The provider and model to use for both calls. Empty or missing: the
        project's ``[analyze]`` model.

    Returns
    -------
    dict
        The ``GET`` body plus ``unchanged``: ``True`` when no source is left
        to read (no call, no run row, no usage).

    Raises
    ------
    ServeError
        ``422 bad_provider`` / ``422 bad_model``; ``429 throttled``;
        ``409 suggest_in_progress`` (one at a time per
        project); ``409 busy`` (two runs already going portal-wide for
        :data:`SLOT_WAIT_SEC`, or the project is being removed);
        ``409 no_llm_key``; ``409 suggestions_pending`` (ten waiting);
        ``422 suggest_no_input`` (no source and no earlier run; no call);
        ``502 suggest_invalid`` (an answer failed validation; not retried);
        ``502 provider_error``.
    GenerationNotPermitted
        ``403 budget_exceeded`` when a hard-stopped budget covers a call.
    """
    project = bound_project(request)
    state = portal_state(request)
    provider: str | None = None
    model: str | None = None
    if body is not None and (body.provider or body.model):
        provider = _check_provider(body.provider)
        model = _check_model(body.model)
    _throttle(request, project, access)
    if not _claim(project.id):
        raise ServeError(
            409,
            "notes are already being suggested for this project",
            code="suggest_in_progress",
        )
    try:
        if not _SLOTS.acquire(timeout=SLOT_WAIT_SEC):
            raise ServeError(
                409,
                "notes are being suggested for other projects; try again shortly",
                code="busy",
            )
        try:
            with state.runner.claim_project(project.id):
                unchanged = _run(request, access, project, provider, model)
        except ProjectBusy as exc:
            raise ServeError(409, str(exc), code="busy") from exc
        finally:
            _SLOTS.release()
    finally:
        _release(project.id)
    answer = _body(request, project)
    answer["unchanged"] = unchanged
    return answer


def _run(
    request: Request,
    access: OrgAccess,
    project: BoundProject,
    provider: str | None,
    model: str | None,
) -> bool:
    """The guarded part of a run; ``True`` when no source was left to read.

    ``provider`` and ``model`` are the validated choice, or ``None`` for the
    ``[analyze]`` model.
    """
    uid = _uid(request)
    config = project.ctx.config
    run: dict[str, Any] = {"requested_by": uid or "", "prompt_version": PROMPT_VERSION}
    _check_budget(request, access, project, _now(), run)
    if provider is None or model is None:
        try:
            # What was asked for: the read list is keyed on it (plan 5.7).
            provider, model = config.model_for("analyze")
        except ConfigError as exc:
            raise ServeError(
                502, "no model is set for the analyze task", code="provider_error"
            ) from exc
    run["provider"], run["model"] = provider, model
    if _provider_key_missing(config, provider):
        raise ServeError(
            409,
            f"no stored key for the {provider} provider",
            code="no_llm_key",
        )
    with _mapped():
        if notes.pending_suggestions() >= PENDING_MAX:
            raise ServeError(
                409,
                f"{PENDING_MAX} suggested notes are waiting for review",
                code="suggestions_pending",
            )
        used = notes.suggestion_fingerprints()
        read = notes.read_fingerprints(run["provider"], run["model"], PROMPT_VERSION)
    git = Repository(project.root)
    with project_session() as session:
        found = collect(session, git, used=used, read=read, config=config)
        has_ok_run = (
            session.exec(
                select(NoteSuggestRun.id)
                .where(col(NoteSuggestRun.status) == "ok")
                .limit(1)
            ).first()
            is not None
        )
    sent = fit_budget(found.items)
    if not sent:
        if has_ok_run or found.skipped_used or found.skipped_read:
            return True
        _record(
            started_at=_now(), status="no_input", error_code="suggest_no_input", **run
        )
        raise ServeError(
            422,
            "no review thread, merged pull request, revert, fix or rule document "
            "to suggest notes from",
            code="suggest_no_input",
        )
    run["input_bytes"] = sum(rendered_size(c) for c in sent)
    run["sources"] = json.dumps(source_counts(sent))
    started_at = _now()
    spent = _Spent()
    try:
        extraction = extract(sent, found, config=config, provider=provider, model=model)
        spent.add(extraction.tokens_in, extraction.tokens_out)
        rules = extraction.rules
        instructions_cut = False
        if rules:
            _check_budget(request, access, project, started_at, run, spent)
            with project_session() as session:
                context = judge_context(rules, sent, found, session, git)
            instructions_cut = context.instructions_cut
            judgement = judge(
                rules, context, config=config, provider=provider, model=model
            )
            spent.add(judgement.tokens_in, judgement.tokens_out)
        proposed = cap(rules, found.tree)
        lost = [r for r in rules if r.passed and not r.proposed]
        with _mapped():
            run_id, views = notes.propose_suggestions(
                to_suggestions(proposed),
                actor_uid=uid,
                run=notes.SuggestionRun(
                    started_at=started_at,
                    input_bytes=run["input_bytes"],
                    prompt_version=PROMPT_VERSION,
                    read_sources=tuple(read_fingerprints(sent, lost)),
                    instructions_cut=instructions_cut,
                    sources=source_counts(sent),
                    provider=run["provider"],
                    model=run["model"],
                    **spent.fields(),
                ),
            )
    except GenerationNotPermitted:
        raise
    except SuggestInvalid as exc:
        spent.add(exc.tokens_in, exc.tokens_out)
        _failed(request, access, project, run, spent, started_at, "suggest_invalid")
        raise ServeError(
            502,
            "the model's answer could not be used; no notes were saved",
            code="suggest_invalid",
        ) from exc
    except (LlmError, AnalyzeError, ConfigError, TimeoutError, OSError) as exc:
        _failed(request, access, project, run, spent, started_at, "provider_error")
        raise ServeError(
            502,
            f"the model provider call failed ({type(exc).__name__})",
            code="provider_error",
        ) from exc
    except WhyGraphError as exc:
        _failed(
            request, access, project, run, spent, started_at, exc.code or "note_state"
        )
        raise
    _prune()
    _audit(
        "notes_suggested",
        request,
        access,
        project,
        run_id=run_id,
        status="ok",
        provider=run["provider"],
        model=run["model"],
        count=len(views),
        **spent.fields(),
    )
    return False


def _failed(
    request: Request,
    access: OrgAccess,
    project: BoundProject,
    run: dict[str, Any],
    spent: _Spent,
    started_at: str,
    error_code: str,
) -> None:
    """Record and audit a run whose model call was made and failed."""
    run_id = _record(
        started_at=started_at,
        status="failed",
        error_code=error_code,
        **{**run, **spent.fields()},
    )
    _audit(
        "notes_suggested",
        request,
        access,
        project,
        run_id=run_id,
        status="failed",
        provider=run.get("provider"),
        model=run.get("model"),
        count=0,
        **spent.fields(),
    )


__all__ = [
    "MAX_CONCURRENT",
    "PENDING_MAX",
    "RUNS_KEPT",
    "SLOT_WAIT_SEC",
    "is_running",
    "suggest_read_router",
    "suggest_write_router",
]
