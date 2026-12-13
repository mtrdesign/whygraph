"""Suggest areas with AI over REST: ``/api/projects/{slug}/areas/ai`` (plan 78 section 4.5).

One router, mounted by :mod:`whygraph.portal.app` with
``project_db_access(PROJECT_CONFIGURE, guard=linked_guard("Areas"),
usage_source="explorer")``:

- ``GET /estimate``: what one run would cost on a chosen (or the default) model;
- ``POST``: one run, a single non-retried model call in the request's worker
  thread. It writes nothing to the project: the answer is a list of checked
  suggestions the user may add to the Areas form.

A run copies :mod:`whygraph.portal.suggest_routes` in order: validation, the
throttle, the per-project single-flight (project **ids**) and the portal-wide
cap, the runner claim, the budget, the key, the sources, the call, the check,
the audit. No database session is open during the model call. A run that made
a call writes one ``areas_suggested`` audit event: ids, enums and counts only,
never an area name, path, label or description.
"""

from __future__ import annotations

import re
import threading
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from whygraph.analyze.area_suggestions import (
    PROMPT_VERSION,
    AreaSuggestInvalid,
    AreaSuggestNoInput,
    check,
    gather,
    suggest,
)
from whygraph.core.config import Config, ConfigError
from whygraph.core.usage import BUDGET_EXCEEDED, budget_message, usage_blocked
from whygraph.db.engine import get_session as project_session
from whygraph.mcp import notes
from whygraph.mcp.rationale import GenerationNotPermitted
from whygraph.serve.errors import ServeError
from whygraph.services.git import Repository
from whygraph.services.llm import LlmClientFactory, LlmError

from .authz import OrgAccess
from .deps import BoundProject, bound_project, current_org, portal_state
from .estimate import area_suggest_estimate
from .notes_routes import _mapped
from .purpose_routes import _audit, _show_cost
from .routes import _provider_key_missing
from .runner import ProjectBusy

area_suggest_router = APIRouter()
"""Both routes; mounted under ``project_db_access(PROJECT_CONFIGURE, usage_source="explorer")``."""

MAX_CONCURRENT = 2
"""Runs at once, portal-wide."""

SLOT_WAIT_SEC = 5.0
"""How long a run waits for a free slot before ``409 busy``."""

USER_LIMIT = 10
"""Run requests per member and org per hour (``429 throttled`` past it)."""

PROJECT_LIMIT = 20
"""Run requests per project per hour."""

_MODEL_RE = re.compile(r"^[A-Za-z0-9._:/@+-]{1,200}$")

_RUNNING: set[int] = set()
"""Project ids with a run in flight (the single-flight set)."""

_RUNNING_LOCK = threading.Lock()

_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT)
"""The portal-wide cap on runs in flight."""


class AreaSuggestBody(BaseModel):
    """The ``POST`` body: the model the user chose."""

    provider: str = ""
    model: str = ""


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


def _check_provider(provider: str) -> str:
    provider = provider.strip()
    if provider not in LlmClientFactory.BUILTIN_PROVIDERS:
        raise ServeError(
            422,
            "provider is one of " + ", ".join(LlmClientFactory.BUILTIN_PROVIDERS),
            code="bad_provider",
        )
    return provider


def _check_model(model: str) -> str:
    model = model.strip()
    if not _MODEL_RE.match(model):
        raise ServeError(422, "model must be a model id", code="bad_model")
    return model


def _estimate_choice(
    config: Config, provider: str | None, model: str | None
) -> tuple[str | None, str | None]:
    """The pair an estimate prices: none given is ``[analyze]``, a provider alone its default model.

    Raises
    ------
    ServeError
        ``422 bad_provider`` / ``422 bad_model``.
    """
    if not provider and not model:
        try:
            choice = config.model_for("analyze")
            return choice.provider, choice.model
        except ConfigError:
            return None, None
    provider = _check_provider(provider or "")
    model = _check_model(model) if model else config.llm.default_model(provider)
    return provider, model


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@area_suggest_router.get("/estimate")
def area_estimate(
    request: Request, provider: str | None = None, model: str | None = None
) -> dict:
    """What one run would cost, at most (plan 78 section 4.4).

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
    body = area_suggest_estimate(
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


def _throttle(request: Request, project: BoundProject, access: OrgAccess) -> None:
    """Count one request for the member and the project, or ``429 throttled``."""
    retry = portal_state(request).area_suggest.hit_all(
        [
            (("u", access.org_id, access.user_id), USER_LIMIT),
            (("p", project.id), PROJECT_LIMIT),
        ]
    )
    if retry is not None:
        raise ServeError(
            429,
            f"too many area suggestion runs; try again in {retry} seconds",
            code="throttled",
        )


def _check_budget(project: BoundProject) -> None:
    """``llm_allowed``, then the bound sink's budget (``suggest_routes``' order)."""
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
    raise GenerationNotPermitted(
        "no areas were suggested: " + budget_message(scope)
        if reason == BUDGET_EXCEEDED
        else "you may not suggest areas here",
        reason=reason,
        scope=scope,
    )


@area_suggest_router.post("")
def suggest_areas_ai(
    body: AreaSuggestBody,
    request: Request,
    access: OrgAccess = Depends(current_org),
) -> dict:
    """Run **Suggest with AI**: one model call, checked suggestions back (plan 78).

    Returns
    -------
    dict
        ``suggestions`` (``name``, ``paths``, ``labels``, ``description``),
        ``dropped`` (counts of what the check removed), ``model``
        (``provider``, ``model``), ``tokens_in``, ``tokens_out``. Nothing is
        saved.

    Raises
    ------
    ServeError
        ``422 bad_provider`` / ``bad_model``; ``429 throttled``;
        ``409 area_suggest_in_progress``; ``409 busy``; ``409 no_llm_key``;
        ``422 area_suggest_no_input``; ``502 area_suggest_invalid``;
        ``502 provider_error``.
    GenerationNotPermitted
        ``403 budget_exceeded`` when a hard-stopped budget covers the call.
    """
    project = bound_project(request)
    state = portal_state(request)
    provider = _check_provider(body.provider)
    model = _check_model(body.model)
    _throttle(request, project, access)
    if not _claim(project.id):
        raise ServeError(
            409,
            "areas are already being suggested for this project",
            code="area_suggest_in_progress",
        )
    try:
        if not _SLOTS.acquire(timeout=SLOT_WAIT_SEC):
            raise ServeError(
                409,
                "areas are being suggested for other projects; try again shortly",
                code="busy",
            )
        try:
            with state.runner.claim_project(project.id):
                return _run(request, access, project, provider, model)
        except ProjectBusy as exc:
            raise ServeError(409, str(exc), code="busy") from exc
        finally:
            _SLOTS.release()
    finally:
        _release(project.id)


def _run(
    request: Request,
    access: OrgAccess,
    project: BoundProject,
    provider: str,
    model: str,
) -> dict:
    """The guarded part of a run."""
    config = project.ctx.config
    _check_budget(project)
    if _provider_key_missing(config, provider):
        raise ServeError(
            409,
            f"no stored key for the {provider} provider",
            code="no_llm_key",
        )
    with _mapped():
        confirmed = notes.purpose_notes()["confirmed"]
    purpose = confirmed.get("body") if confirmed is not None else None
    existing = tuple(config.areas)
    try:
        with project_session() as session:
            inputs = gather(
                session, Repository(project.root), existing=existing, purpose=purpose
            )
    except AreaSuggestNoInput as exc:
        raise ServeError(
            422,
            "there is no recent commit history to suggest areas from",
            code="area_suggest_no_input",
        ) from exc
    fields: dict[str, Any] = {
        "provider": provider,
        "model": model,
        "prompt_version": PROMPT_VERSION,
    }
    try:
        answer = suggest(inputs, config=config, provider=provider, model=model)
    except AreaSuggestInvalid as exc:
        _failed(
            request,
            access,
            project,
            fields,
            "area_suggest_invalid",
            exc.tokens_in,
            exc.tokens_out,
        )
        raise ServeError(
            502,
            "the model's answer could not be used; no areas were added",
            code="area_suggest_invalid",
        ) from exc
    except (LlmError, ConfigError, TimeoutError, OSError) as exc:
        _failed(request, access, project, fields, "provider_error", None, None)
        raise ServeError(
            502,
            f"the model provider call failed ({type(exc).__name__})",
            code="provider_error",
        ) from exc
    with project_session() as session:
        checked = check(answer, session, existing=[area.name for area in existing])
    fields.update(provider=answer.provider, model=answer.model)
    _audit(
        "areas_suggested",
        request,
        access,
        project,
        status="ok",
        error_code=None,
        count=len(checked.areas),
        dropped_areas=checked.dropped["areas"],
        dropped_paths=checked.dropped["paths"],
        dropped_labels=checked.dropped["labels"],
        dropped_descriptions=checked.dropped["descriptions"],
        tokens_in=answer.tokens_in,
        tokens_out=answer.tokens_out,
        **fields,
    )
    return {
        "suggestions": checked.areas,
        "dropped": checked.dropped,
        "model": {"provider": answer.provider, "model": answer.model},
        "tokens_in": answer.tokens_in,
        "tokens_out": answer.tokens_out,
    }


def _failed(
    request: Request,
    access: OrgAccess,
    project: BoundProject,
    fields: dict[str, Any],
    error_code: str,
    tokens_in: int | None,
    tokens_out: int | None,
) -> None:
    """Audit a run whose call was made (or tried) and failed."""
    _audit(
        "areas_suggested",
        request,
        access,
        project,
        status="failed",
        error_code=error_code,
        count=0,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        **fields,
    )


__all__ = ["MAX_CONCURRENT", "SLOT_WAIT_SEC", "area_suggest_router"]
