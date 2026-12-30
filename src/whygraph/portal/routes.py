"""The portal's management endpoints: ``/api/portal/*`` and ``/api/projects/*``.

The per-project *data* routes (Explorer, Chat) are the unchanged
:mod:`whygraph.serve.routes` / :mod:`whygraph.serve.chat` routers, mounted
under ``/api/projects/{slug}`` by :func:`whygraph.portal.app.create_portal_app`.
This module holds what the portal adds on top (plan section 4.5.2).

Conventions:

* Handlers are sync ``def`` (run in the threadpool) unless they only
  await; each opens its own portal DB session.
* Errors are :class:`~whygraph.portal.deps.ApiError` -
  ``{"error": ..., "code"?: ...}``.
* Every route here except ``GET /api/portal/state`` and
  ``POST /api/portal/setup`` depends on
  :func:`~whygraph.portal.deps.current_user` (``409 setup required``)
  and names its one action (plan section 4.5) through
  :func:`~whygraph.portal.deps.org_access`,
  :func:`~whygraph.portal.deps.project_access` or
  :func:`~whygraph.portal.deps.project_db_access` - the route-inventory
  test enforces it.
* A handler that touches a project's DB or config runs under
  :func:`~whygraph.portal.deps.project_access` or
  :func:`~whygraph.portal.deps.project_db_access`.
* Every write to a config layer or secret invalidates the context cache
  (``invalidate(project_id)``, or ``invalidate(None)`` for global writes).
"""

from __future__ import annotations

import copy
import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from functools import partial
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version
from pathlib import Path
from typing import Annotated, Any, Literal

import anyio
import anyio.from_thread
from fastapi import APIRouter, Body, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator
from sqlalchemy import and_, case, cast, false, func, not_, or_
from sqlalchemy import update as sa_update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, select

from whygraph import assets as assets_mod
from whygraph.agents import AGENTS as AGENT_TARGETS
from whygraph.agents import (
    AgentRetired,
    UnknownAgentError,
    entry_is_ours,
    config_path_for,
    detect_codegraph_hooks,
    remove_claude_hooks,
    remove_cursor_hooks,
    remove_entry,
    resolve_agent,
)
from whygraph.core.config import (
    BETA_SKILLS,
    DEPTH_LEVELS,
    Config,
    ConfigError,
    RationaleConfig,
    normalize_v2,
)
from whygraph.core.context import ProjectContext, use_project
from whygraph.core.safe_paths import UnsafePathError, check_inside
from whygraph.db.engine import dispose_engine
from whygraph.mcp.evidence import stop_describes
from whygraph.hooks import (
    LEGACY_HELPER_RELPATH,
    HooksError,
    HooksResult,
    remove_agent_hook_helper,
    resolve_hook_names,
    sync_hooks,
)
from whygraph.serve.chat import default_chat_provider
from whygraph.project_setup import (
    CLAUDE_SETTINGS,
    CURSOR_HOOKS,
    PORTAL_ENV,
    PORTAL_JSON,
    HttpMcp,
    InitializeResult,
    PortalMarker,
    sync_plans_marker,
    initialize_project,
)
from whygraph.services.codegraph import discard_unfinished_index, remove_code_index
from whygraph.services.git import (
    Repository,
    redact_tokens,
    strip_userinfo,
)
from whygraph.services.github import (
    GitHubError,
    RepoAccessError,
    check_repo_access,
    remote_identity,
)

from . import agent_tokens, connections, instructions, search_index, sessions, updates
from .agent_hook_routes import LINKED_NOTES
from .audit import audit
from .budgets import reload_org_budgets
from .clones import production_initialize, remove_clone
from .authz import (
    PROJECT_ROLE_ACTIONS,
    Action,
    OrgAccess,
    ProjectRole,
    Role,
    allowed,
    authorize,
    effective_project_role,
    project_allowed,
)
from .config_layers import (
    ConfigPolicyError,
    endpoint_of,
    find_secret_paths,
    load_layer,
    save_layer,
)
from .context import build_project_context, resolve_root
from .db import data_dir, get_session
from .deps import (
    ApiError,
    BoundProject,
    PortalState,
    bound_from,
    checked_db_paths,
    current_user,
    load_org_access,
    org_access,
    org_suspended_error,
    portal_state,
    principal_of,
    project_access,
    project_db_access,
    project_role_for,
    require_initialized,
    require_local,
    unsafe_path_error,
)
from .github_app import (
    GitHubAccessLost,
    GitHubNotFound,
    GitHubRepo,
    GitHubTokenRejected,
)
from .github_app_routes import (
    github_id_of,
    github_unavailable,
    require_github_app,
    token_rejected,
    user_token,
)
from .github_auth import GitHubUnavailable
from .linked import due_for_refresh, link_block, revoke_token, revoke_token_outcome
from .models import (
    SCAN_STATUSES,
    SCAN_TRIGGERS,
    Membership,
    Organization,
    PlatformLink,
    Project,
    ProjectAgent,
    Setting,
    ProjectGrant,
    ScanRun,
    Secret,
    UsageEvent,
    User,
)
from .orgs import add_member
from .history import (
    Reservation,
    find_history,
    foreign_history,
    release_sidecar,
    remove_history,
    write_sidecar,
)
from .paths import BACKUPS_DIR, project_db_path
from .platform_pending import PendingLink
from .platform_routes import (
    default_client_name,
    origin_identity,
    origin_url,
    reconnect_target,
    sweep_links,
)
from .policy import (
    DEFAULTS_ALLOWLIST,
    LINKED_PUT_ALLOWLIST,
    ImportPreview,
    allowed_sources,
    filter_layer,
    invalid_values,
    preview_import,
    put_allowlist,
)
from .projects import unique_slug
from .repos import (
    DISCOVERY_LIMIT,
    check_path,
    detect_existing,
    github_link,
    root_status,
)
from .estimate import compact_estimate
from .estimate import scan_estimate as _scan_estimate
from .codegraph_host import HostBusy
from .runner import (
    COST_SUMMARY_KEYS,
    OrgSuspended,
    ProjectAccessLost,
    ProjectBusy,
    ProjectGone,
    RunFinished,
    RunNotFound,
    RunnerUnavailable,
    ManagedOnPlatform,
    ScanBudgetExceeded,
    ScanForbidden,
    SourceNotAllowed,
    log_tail,
    remove_run_files,
    resolve_analyze,
    run_files,
)
from .secrets import (
    GITHUB_TOKEN,
    LLM_API_KEY,
    LLM_KEY_PROVIDERS,
    delete_secret,
    encrypt,
    hint_for,
    put_secret,
    secret_status,
)
from .security import Principal
from .stats import project_counts
from .usage import actor_label
from .usage_routes import llm_block, project_usage, state_usage

_log = logging.getLogger(__name__)

public_router = APIRouter(prefix="/api/portal")
"""``GET state`` and ``POST setup`` - the only routes usable before setup."""

portal_router = APIRouter(prefix="/api/portal", dependencies=[Depends(current_user)])
projects_router = APIRouter(
    prefix="/api/projects", dependencies=[Depends(current_user)]
)

KEYED_PROVIDERS: tuple[str, ...] = ("anthropic", "openai", "openrouter", "deepseek")
"""Providers that need an API key (``ollama`` is key-less)."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _origins(state: PortalState):
    assert state.origins is not None  # the guard refuses requests before startup
    return state.origins


def _refuse_local_flow_in_production(state: PortalState) -> None:
    """``404`` in production for a route that serves only the local-folder flow."""
    if state.mode == "production":
        raise ApiError(404, "not found")


def _refuse_source(state: PortalState, source: str) -> None:
    """``403 source_not_allowed`` when the mode does not accept ``source`` as a new project."""
    if source not in allowed_sources(state.mode):
        message = (
            "production organizations add projects from GitHub only"
            if state.mode == "production"
            else "local mode adds local folders only"
        )
        raise ApiError(403, message, code="source_not_allowed")


# ---------------------------------------------------------------------------
# Request bodies
# ---------------------------------------------------------------------------


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SetupBody(_Strict):
    """``POST /api/portal/setup``."""

    display_name: str = Field(min_length=1, max_length=100)


class PathBody(_Strict):
    """``POST /api/portal/check-path``."""

    path: str


class SecretsBody(_Strict):
    """Write-only secrets: a value sets, ``null`` deletes, absent leaves alone."""

    llm: dict[str, str | None] = Field(default_factory=dict)
    github_token: str | None = None


class ConfigBody(_Strict):
    """``PUT .../config`` and ``PUT /api/portal/defaults``.

    ``config`` replaces the whole stored layer when present.
    """

    config: dict[str, Any] | None = None
    secrets: SecretsBody | None = None


class LocalProjectBody(_Strict):
    """``POST /api/projects`` for a local folder (local mode).

    ``token`` is the optional personal access token for the PR crawl.
    """

    source: Literal["local"]
    path: str
    token: str | None = None
    name: str | None = Field(default=None, max_length=200)


class GitHubProjectBody(_Strict):
    """``POST /api/projects`` importing a repository through the GitHub App (production)."""

    source: Literal["github"]
    installation_id: int
    repo_id: int
    name: str | None = Field(default=None, max_length=200)


class PlatformProjectBody(_Strict):
    """``POST /api/projects`` linking a checkout to a platform project (local mode).

    ``link_id`` names the pending link of ``POST /api/platform/callback``.
    """

    source: Literal["platform"]
    link_id: str = Field(min_length=1, max_length=64)
    path: str


AddProjectBody = Annotated[
    LocalProjectBody | GitHubProjectBody | PlatformProjectBody,
    Body(discriminator="source"),
]
"""``POST /api/projects``: one body per source, so neither can carry the other's fields."""


class PatchProjectBody(_Strict):
    """``PATCH /api/projects/{slug}`` - only the display name is renamable."""

    name: str = Field(min_length=1, max_length=200)


class DeleteProjectBody(_Strict):
    """``DELETE /api/projects/{slug}``.

    ``delete_history`` deletes the project's history directory
    (``<data dir>/projects/<org>/<slug>/``); omitted, it is ``True`` in
    production and ``False`` locally, and it is ignored for a linked project,
    which has none. Deleting history, like deleting a GitHub clone, needs
    ``confirm_name``.
    """

    strip_agent_entries: bool = False
    confirm_tracked: list[str] = Field(default_factory=list)
    confirm_name: str | None = None
    delete_history: bool | None = None


class InitBody(_Strict):
    """``POST /api/projects/{slug}/init``.

    ``agent_actions`` keys are agent names or their config file paths
    (``.vscode/mcp.json``).
    """

    agents: list[str] = Field(default_factory=list)
    force: bool = False
    dry_run: bool = False
    confirm_tracked: list[str] = Field(default_factory=list)
    agent_actions: dict[str, Literal["migrate", "remove"]] = Field(default_factory=dict)
    replace_codegraph: list[str] = Field(default_factory=list)
    acknowledge_upstream: bool = False
    beta_skills: list[str] | None = None
    """The beta skills to switch on (``None``: unchanged). Local projects only."""


class ScanBody(_Strict):
    """``POST /api/projects/{slug}/scans``."""

    trigger: Literal["manual", "hook", "describe"] | None = None
    analyze: bool | None = None
    scope: Literal["all", "core", "core_commits"] | None = None
    """Which commits a ``describe`` run covers; refused on any other trigger.
    ``core_commits`` is Describe core without the core bulk pairs."""

    @model_validator(mode="after")
    def _scope_needs_describe(self) -> "ScanBody":
        if self.scope is not None and self.trigger != "describe":
            raise ValueError("scope applies only to a describe run")
        return self


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _user_dict(principal: Principal | None, access: OrgAccess | None) -> dict | None:
    """The user, with its role in the request's org (``null`` without access)."""
    if principal is None:
        return None
    return {
        "uid": principal.uid,
        "display_name": principal.display_name,
        "role": None if access is None else str(access.role),
    }


def _org_dict(access: OrgAccess | None) -> dict | None:
    if access is None:
        return None
    org = {
        "slug": access.org_slug,
        "name": access.org_name,
        "role": str(access.role),
        # What a member holds on a project they have no grant on (M2f-1).
        "default_project_role": access.default_project_role,
    }
    if access.role == Role.READER:
        # When the instance admin's reader grant ends (plan 59 D59).
        org["reader_until"] = access.reader_until
    return org


def _suspension(access: OrgAccess | None) -> dict | None:
    """``{"at", "reason"}`` of a suspended org (plan 59 section 4.5), else ``None``.

    Read only when ``access`` says the org is suspended, so a live org costs
    no query.
    """
    if access is None or not access.suspended:
        return None
    with get_session() as session:
        row = session.exec(
            select(Organization.suspended_at, Organization.suspended_reason).where(
                Organization.id == access.org_id
            )
        ).first()
    if row is None or row[0] is None:  # gone or unsuspended since the lookup
        return None
    return {"at": row[0], "reason": row[1]}


def _port_change_in(state: PortalState, access: OrgAccess | None) -> dict | None:
    """The start-up port report, cut down to the request's org (``None`` without)."""
    report = state.port_change
    if report is None or access is None:
        return None
    return {
        **report,
        "projects": [
            i for i in report.get("projects", ()) if i["org_id"] == access.org_id
        ],
        "unmounted": [
            i for i in report.get("unmounted", ()) if i["org_id"] == access.org_id
        ],
    }


def _secrets_view(
    session: Session, project_id: int | None, *, org_id: int, hints: bool = True
) -> dict:
    """Each secret's ``{set, hint, unreadable?}``; ``hint`` is ``None`` without ``hints``.

    ``hints`` is whether the caller may change these keys (M2f-3 plan
    section 0.3 #20): everyone else gets the same shape with no tail.
    """

    def status(**scope: Any) -> dict:
        found = secret_status(session, project_id=project_id, org_id=org_id, **scope)
        return found if hints else {**found, "hint": None}

    return {
        "llm": {
            tag: status(kind=LLM_API_KEY, provider=tag) for tag in LLM_KEY_PROVIDERS
        },
        "github_token": status(kind=GITHUB_TOKEN),
    }


GITHUB_RUN_TRIGGERS: tuple[str, ...] = ("initial", "manual", "describe", "forge")
"""Triggers whose scans fetch from GitHub (a hook scan is ``--no-remote``):
an ``ok`` one is the GitHub token's "last used" (M2f-3 plan section 0.3 #18).
``forge`` is the local hourly GitHub refresh (plan 84)."""


def _org_secret_set(session: Session, org_id: int) -> set[tuple[str, str | None]]:
    """``(kind, provider)`` of every org-level secret of ``org_id``."""
    rows = session.exec(
        select(Secret.kind, Secret.provider).where(
            Secret.org_id == org_id,
            col(Secret.project_id).is_(None),
        )
    ).all()
    return {(kind, provider) for kind, provider in rows}


def github_token_scope(session: Session, project_id: int, org_id: int) -> str:
    """Where a project's GitHub token comes from: ``project``, ``org`` or ``none``.

    The project's own secret wins (even an unreadable one: the context
    never falls back to the org's then), else the org default.

    Parameters
    ----------
    session : Session
        A portal DB session.
    project_id, org_id : int
        The project and its org.

    Returns
    -------
    str
        ``"project"``, ``"org"`` or ``"none"``.
    """
    rows = session.exec(
        select(Secret.project_id).where(
            Secret.org_id == org_id,
            Secret.kind == GITHUB_TOKEN,
            or_(  # type: ignore[arg-type]
                col(Secret.project_id).is_(None), Secret.project_id == project_id
            ),
        )
    ).all()
    if project_id in rows:
        return "project"
    return "org" if None in rows else "none"


def github_remote(project: Project, root: Path) -> str | None:
    """``owner/name`` of a project's GitHub remote, or ``None``.

    A production import names it in ``remote_url``
    (:func:`_github_full_name`); a local folder's comes from its ``origin``
    on github.com, parsed as the add-project probe does
    (:func:`~whygraph.portal.repos.github_link`). A linked project has none
    here (its platform owns it).

    Parameters
    ----------
    project : Project
        The project row.
    root : Path
        Its absolute root.

    Returns
    -------
    str or None
        ``owner/name``.
    """
    if project.source == "platform":
        return None
    full_name = _github_full_name(project)
    if full_name is not None:
        return full_name
    if not root.is_dir():
        return None
    link = github_link(root)
    return link["slug"] if link is not None else None


def _llm_last_used(
    session: Session, org_id: int, scopes: dict[str, str], project_id: int | None
) -> dict[str, str | None]:
    """Each provider's newest ledger row for the key in effect (M2f-3 section 0.3 #19).

    ``scopes`` maps a provider to the key scope in effect: ``org`` reads the
    org key's calls across the org, ``project`` the project key's calls in
    ``project_id``; any other scope has no stored key, so ``None``.
    """
    rows = session.exec(
        select(
            UsageEvent.provider,
            UsageEvent.key_scope,
            func.max(UsageEvent.created_at),
        )
        .where(
            UsageEvent.org_id == org_id,
            col(UsageEvent.provider).in_(tuple(scopes)),
            or_(  # type: ignore[arg-type]
                UsageEvent.key_scope == "org",
                and_(
                    UsageEvent.key_scope == "project",
                    UsageEvent.project_id == project_id,
                ),
            ),
        )
        .group_by(UsageEvent.provider, UsageEvent.key_scope)
    ).all()
    newest = {(provider, scope): at for provider, scope, at in rows}
    return {
        tag: (newest.get((tag, scope)) if scope in ("org", "project") else None)
        for tag, scope in scopes.items()
    }


def _github_last_used(session: Session, project_ids: list[int]) -> str | None:
    """The newest ``ok`` GitHub-fetching scan of ``project_ids`` (its end time)."""
    if not project_ids:
        return None
    return session.exec(
        select(func.max(ScanRun.finished_at)).where(
            col(ScanRun.project_id).in_(project_ids),
            ScanRun.kind == "scan",
            ScanRun.status == "ok",
            col(ScanRun.trigger).in_(GITHUB_RUN_TRIGGERS),
        )
    ).one()


def _project_key_last_used(
    session: Session,
    project: BoundProject,
    scopes: dict[str, str],
    github_scope: str,
) -> dict:
    """``key_last_used`` of a project's config payload (configurers only)."""
    return {
        "llm": _llm_last_used(session, project.org_id, scopes, project.id),
        "github_token": (
            None if github_scope == "none" else _github_last_used(session, [project.id])
        ),
    }


def _org_key_last_used(session: Session, org_id: int, org_secrets: set) -> dict:
    """``key_last_used`` of the defaults payload (``org.configure`` holders only).

    The org GitHub token's last use is the newest GitHub-fetching scan of a
    local project that has no token of its own.
    """
    llm = _llm_last_used(
        session,
        org_id,
        {
            tag: ("org" if (LLM_API_KEY, tag) in org_secrets else "none")
            for tag in LLM_KEY_PROVIDERS
        },
        None,
    )
    github: str | None = None
    if (GITHUB_TOKEN, None) in org_secrets:
        own = select(Secret.project_id).where(
            Secret.org_id == org_id,
            Secret.kind == GITHUB_TOKEN,
            col(Secret.project_id).is_not(None),
        )
        inheriting = session.exec(
            select(Project.id).where(
                Project.org_id == org_id,
                Project.source == "local",
                col(Project.id).not_in(own),
            )
        ).all()
        github = _github_last_used(session, list(inheriting))
    return {"llm": llm, "github_token": github}


def _apply_secrets(
    session: Session, secrets: SecretsBody, project_id: int | None, *, org_id: int
) -> None:
    for provider, value in secrets.llm.items():
        if provider not in LLM_KEY_PROVIDERS:
            raise ApiError(422, f"unknown key provider {provider!r}")
        _put_or_delete(session, LLM_API_KEY, provider, value, project_id, org_id)
    if "github_token" in secrets.model_fields_set:
        _put_or_delete(
            session, GITHUB_TOKEN, None, secrets.github_token, project_id, org_id
        )


def _refuse_pat_in_production(state: PortalState, secrets: SecretsBody | None) -> None:
    """``422 not_in_production`` for a ``github_token`` set in production.

    Production projects use the GitHub App's installation tokens, never a
    personal access token (M2d-2 plan section 0.2 #13). Deleting one
    (``null``) stays allowed.
    """
    if (
        state.mode == "production"
        and secrets is not None
        and secrets.github_token is not None
    ):
        raise ApiError(
            422,
            "a GitHub token cannot be stored in production: projects use the "
            "GitHub App's installation tokens",
            code="not_in_production",
        )


def _link_of(project_id: int) -> PlatformLink | None:
    """The link row of a ``platform`` project, detached from its session."""
    with get_session() as session:
        row = session.get(PlatformLink, project_id)
        if row is not None:
            session.expunge(row)
        return row


def _refuse_linked(project: BoundProject, what: str, **extra) -> None:
    """``403 managed_on_platform`` for what a linked project's platform owns.

    A project linked to a WhyGraph platform (``source = "platform"``) is
    configured, browsed and scanned **there**; this portal holds the
    checkout, its CodeGraph index and the agent wiring. Every route of plan
    section 4.11's table that the platform owns answers with this one code
    (plan section 0.2 #10) and the three deep links the SPA offers instead.

    A no-op for every other source, so a route can call it unconditionally.

    Parameters
    ----------
    project : BoundProject
        The bound project.
    what : str
        What was refused, named in the message ("renaming this project").
    **extra
        More JSON fields for the body (the refused config keys).

    Raises
    ------
    ApiError
        ``403 {"code": "managed_on_platform"}`` with ``manage_url``,
        ``explorer_url`` and ``chat_url``.
    """
    if project.source != "platform":
        return
    row = _link_of(project.id)
    block = link_block(row) if row is not None else {}
    where = f"{row.org_slug}/{row.remote_slug}" if row is not None else project.slug
    raise ApiError(
        403,
        f"{what} is managed on the platform: {where} is configured there",
        code="managed_on_platform",
        manage_url=block.get("manage_url"),
        explorer_url=block.get("explorer_url"),
        chat_url=block.get("chat_url"),
        **extra,
    )


def linked_guard(what: str) -> Callable[[BoundProject], None]:
    """A :func:`~whygraph.portal.deps.project_db_access` guard refusing a linked project.

    The Explorer and Chat routers are mounted with one of these, so they
    refuse **before** the initialized gate - a linked project has no local
    WhyGraph database for them to read (plan section 4.11).

    Parameters
    ----------
    what : str
        What the mount serves, for the message.

    Returns
    -------
    callable
        ``(BoundProject) -> None``, raising as :func:`_refuse_linked`.
    """

    def guard(project: BoundProject) -> None:
        _refuse_linked(project, what)

    return guard


def _put_or_delete(
    session: Session,
    kind: str,
    provider: str | None,
    value: str | None,
    project_id: int | None,
    org_id: int,
) -> None:
    if value is None:
        delete_secret(
            session, kind=kind, provider=provider, project_id=project_id, org_id=org_id
        )
        return
    try:
        put_secret(
            session,
            kind=kind,
            value=value,
            provider=provider,
            project_id=project_id,
            org_id=org_id,
        )
    except ValueError as exc:
        raise ApiError(422, str(exc)) from exc


def _checked_layer(
    raw: dict, spec, base: Path, stored: Mapping[str, Any] | None = None
) -> dict:
    """Apply rule 4 (no secrets), an allowlist and the value checks to a layer.

    The value checks are :func:`~whygraph.portal.policy.invalid_values`, the
    rule set import applies too. Only values that differ from ``stored``
    are checked, so a stale stored value never blocks an unrelated save.

    Raises
    ------
    ApiError
        ``422`` with ``keys`` for a secret, a key the allowlist refuses or
        an invalid value.
    """
    secrets_found = find_secret_paths(raw)
    if secrets_found:
        raise ApiError(
            422,
            "secrets are stored separately, not in config",
            keys=secrets_found,
        )
    normalized, _ = normalize_v2(raw, base)
    kept, dropped = filter_layer(normalized, spec)
    if dropped:
        raise ApiError(422, "these keys cannot be set here", keys=dropped)
    invalid = invalid_values(kept, stored)
    if invalid:
        raise ApiError(
            422,
            "these values are not valid: "
            + "; ".join(f"{k}: {v}" for k, v in sorted(invalid.items())),
            keys=sorted(invalid),
        )
    return kept


def _linked_layer(raw: dict, project: BoundProject, base: Path) -> dict:
    """The part of a linked project's ``PUT`` layer this portal may store.

    Only ``[scan].hooks`` (:data:`~whygraph.portal.policy.LINKED_PUT_ALLOWLIST`):
    which git hooks keep this checkout's CodeGraph index fresh is a property
    of the checkout. Every other key is the platform's, so it is the one
    ``403 managed_on_platform`` rather than a dropped-keys ``422`` - the
    user did not type a bad key, they configured a project they do not
    configure here.

    Raises
    ------
    ApiError
        ``403 {"code": "managed_on_platform"}``, its ``keys`` naming what
        was refused; ``422`` for a secret in ``config`` (as for any layer).
    """
    secrets_found = find_secret_paths(raw)
    if secrets_found:
        raise ApiError(
            422, "secrets are stored separately, not in config", keys=secrets_found
        )
    normalized, _ = normalize_v2(raw, base)
    kept, dropped = filter_layer(normalized, LINKED_PUT_ALLOWLIST)
    if dropped:
        _refuse_linked(project, f"setting {', '.join(dropped)}", keys=dropped)
    return kept


def _missing_key(
    config: Config, tasks: tuple[str, ...] = ("analyze", "chat")
) -> str | None:
    """The provider of the resolved model of ``tasks`` when it has no key."""
    for task in tasks:
        if task == "chat" and default_chat_provider(config) is not None:
            continue
        try:
            provider = config.model_for(task).provider
        except ConfigError:
            continue
        if provider not in KEYED_PROVIDERS:
            continue
        section = config.llm.section(provider)
        if not getattr(section, "api_key", None):
            return provider
    return None


def _provider_key_missing(config: Config, provider: str) -> bool:
    """Whether ``provider`` needs a stored key and has none."""
    if provider not in KEYED_PROVIDERS:
        return False
    section = config.llm.section(provider)
    return not getattr(section, "api_key", None)


def _project_stats(state: PortalState, project: BoundProject) -> dict | None:
    """Counts for the project home, or ``None`` until initialized (blocking).

    Also ``None`` when a DB path is a symlink (nothing is opened); the data
    routes answer ``409 unsafe_path`` for such a project. A linked
    (``platform``) project has no local DB: ``None``, the file untouched.
    The counts are :func:`whygraph.portal.stats.project_counts`.
    """
    if project.source == "platform" or project.initialized_at is None:
        return None
    return project_counts(state, project.ctx)


FINISHED_STATUSES: tuple[str, ...] = ("ok", "failed", "interrupted", "cancelled")
"""``scan_runs.status`` values of a run that has ended."""


@dataclass(frozen=True)
class _ListData:
    """What :func:`_summary` reads from the portal DB, for a set of projects.

    One query each (M2f-3 plan section 4.10, PRJ-4), so the projects list
    costs the same number of statements for one project and for a hundred.
    """

    running: dict[int, dict]
    last_status: dict[int, str]
    last_stats: dict[int, dict]
    links: dict[int, PlatformLink]


def _branch_block(value: object) -> dict | None:
    """The validated ``branch`` block of a run summary, or ``None`` when malformed.

    The block is display data written by a scan child: strings are
    ``str | None`` of at most 255 characters, counts ``int >= 0 | None``.
    Anything else drops the whole block.
    """
    if not isinstance(value, dict):
        return None
    out: dict = {}
    for key in ("current", "default"):
        text = value.get(key)
        if text is not None and not (isinstance(text, str) and len(text) <= 255):
            return None
        out[key] = text
    for key in ("ahead", "behind"):
        count = value.get(key)
        if count is not None and (
            isinstance(count, bool) or not isinstance(count, int) or count < 0
        ):
            return None
        out[key] = count
    return out


def _last_scan_stats(raw: str | None) -> dict | None:
    """``last_scan_stats`` from a run's ``summary`` text, or ``None`` (unparsable)."""
    summary = _load_summary(raw)
    coverage = summary.get("coverage") if isinstance(summary, dict) else None
    if not isinstance(coverage, dict):
        return None
    return {
        "commits": coverage.get("commits"),
        "described_pct": coverage.get("described_pct"),
        "rationale_cards": coverage.get("rationale_cards"),
        "as_of": coverage.get("at"),
        "branch": _branch_block(summary.get("branch")),
        "github": "no_token" if summary.get("github") == "no_token" else None,
    }


def _list_data(session: Session, projects: list[Project]) -> _ListData:
    """Prefetch :class:`_ListData` for ``projects`` in four queries (none when empty)."""
    ids = [p.id for p in projects if p.id is not None]
    if not ids:
        return _ListData({}, {}, {}, {})
    in_ids = col(ScanRun.project_id).in_(ids)
    # DISTINCT ON (project_id) ... ORDER BY project_id, id DESC: the newest row each.
    running = {
        run.project_id: {
            "id": run.id,
            "status": run.status,
            "trigger": run.trigger,
            "analyze": run.analyze,
        }
        for run in session.exec(
            select(ScanRun)
            .where(in_ids, col(ScanRun.status).in_(("queued", "running")))
            .distinct(col(ScanRun.project_id))
            .order_by(col(ScanRun.project_id), col(ScanRun.id).desc())
        ).all()
    }
    # A GitHub-only run (`forge`) is not "the last scan" (plan 84, decision
    # R7): neither its status nor a coverage block of an older one is shown.
    not_forge = col(ScanRun.trigger) != "forge"
    last_status = {
        project_id: status
        for project_id, status in session.exec(
            select(ScanRun.project_id, ScanRun.status)
            .where(in_ids, not_forge, col(ScanRun.status).in_(FINISHED_STATUSES))
            .distinct(col(ScanRun.project_id))
            .order_by(col(ScanRun.project_id), col(ScanRun.id).desc())
        ).all()
    }
    # `summary` is TEXT: a LIKE pre-filter and a parse in Python, so one
    # non-JSON row is skipped rather than failing the whole list on a cast.
    last_stats: dict[int, dict] = {}
    for project_id, raw in session.exec(
        select(ScanRun.project_id, ScanRun.summary)
        .where(in_ids, not_forge, col(ScanRun.summary).like('%"coverage"%'))
        .distinct(col(ScanRun.project_id))
        .order_by(col(ScanRun.project_id), col(ScanRun.id).desc())
    ).all():
        stats = _last_scan_stats(raw)
        if stats is not None:
            last_stats[project_id] = stats
    linked = [p.id for p in projects if p.source == "platform"]
    links = (
        {
            row.project_id: row
            for row in session.exec(
                select(PlatformLink).where(col(PlatformLink.project_id).in_(linked))
            ).all()
        }
        if linked
        else {}
    )
    return _ListData(running, last_status, last_stats, links)


def _github_full_name(project: Project) -> str | None:
    """``owner/name`` of an imported repo, from ``remote_url`` (``<web>/<owner>/<name>``).

    The webhook keeps ``remote_url`` current across a rename or a transfer,
    so no GitHub call is needed. ``None`` for a local project and for a
    local-mode clone of an older build (no ``github_repo_id``).
    """
    if project.github_repo_id is None or not project.remote_url:
        return None
    parts = project.remote_url.rstrip("/").rsplit("/", 2)
    return f"{parts[1]}/{parts[2]}" if len(parts) == 3 else None


SUSPENDED_KEPT = frozenset(
    {Action.PROJECT_READ, Action.PROJECT_USAGE, Action.PROJECT_ACCESS}
)
"""The project actions a suspended org's members keep in ``permissions``: the
ones the SPA gates reads on (plan 59 section 4.5). The write actions go."""


def _permissions(role: ProjectRole, *, suspended: bool = False) -> list[str]:
    """The project actions ``role`` may perform, in declaration order (the wire form).

    While the org is ``suspended`` only :data:`SUSPENDED_KEPT` remain.
    """
    actions = PROJECT_ROLE_ACTIONS[role]
    if suspended:
        actions = actions & SUSPENDED_KEPT
    return [str(a) for a in Action if a in actions]


def _summary(
    data: _ListData,
    project: Project,
    root: Path,
    *,
    state: PortalState,
    role: ProjectRole,
    user_id: int | None,
    suspended: bool,
) -> dict:
    """One project as the list shows it; ``user_id=None`` leaves ``llm_block`` to the caller.

    Reads the portal DB only through ``data`` (:func:`_list_data`), and
    ``stale`` through the runner's :class:`~whygraph.portal.runner.StaleCache`.
    ``suspended`` (the org's, plan 59 section 4.5) drops the write actions
    from ``permissions`` and makes ``llm_block`` ``"org_suspended"``.
    """
    mode = state.mode
    project_id: int = project.id  # type: ignore[assignment]
    status = root_status(root)
    full_name = _github_full_name(project)
    stale = (
        state.runner.stale.info(project_id, root, project.last_scanned_head)
        if status == "ok" and project.initialized_at is not None
        else None
    )
    link = None
    if project.source == "platform":
        row = data.links.get(project_id)
        link = None if row is None else link_block(row)
    block = block_scope = None
    if user_id is not None:
        block, block_scope = llm_block(
            state,
            project.org_id,
            project.id,  # type: ignore[arg-type]
            role,
            user_id,
            suspended=suspended,
        )
    return {
        "slug": project.slug,
        "name": project.name,
        "source": project.source,
        # False for a local-mode GitHub clone of an older build: list it,
        # refuse its scans, let it be removed.
        "source_supported": project.source in allowed_sources(mode),
        # Never a server path to org users (MODE-1): a production clone
        # lives under the portal's data dir.
        "root": None
        if mode == "production" and project.source == "github"
        else str(root),
        "remote_url": project.remote_url,
        "initialized": project.initialized_at is not None,
        # An import whose clone (the first run) has not set it up yet.
        "importing": project.source == "github" and project.initialized_at is None,
        "initialized_at": project.initialized_at,
        "last_scan_at": project.last_scan_at,
        "created_at": project.created_at,
        "root_status": status,
        "running_scan": data.running.get(project_id),
        # The newest ended run's status, for a "scan failed" badge.
        "last_scan_status": data.last_status.get(project_id),
        # The newest run's coverage snapshot (`summary.coverage`, written
        # by the runner): the list's stats "as of the last scan", without
        # opening each project's DB. `stats` on the details is the live one.
        "last_scan_stats": data.last_stats.get(project_id),
        # HEAD vs last_scanned_head (the runner's catch-up check, section 4.6).
        "stale": stale,
        # A production project GitHub no longer lets the app read (M2d-2 plan
        # section 0.2 #14), or whose default branch tracks .whygraph/ /
        # .codegraph/ (reason "tracked_whygraph_state").
        "access_lost": project.access_lost_at is not None,
        "access_lost_reason": project.access_lost_reason,
        # An imported repo's `owner/name`, and the account the app is
        # installed on: an installation covers only its own account's repos,
        # so that is the owner.
        "github_full_name": full_name,
        "installation_account": full_name.split("/", 1)[0] if full_name else None,
        # A linked project's platform, its recorded link status and the
        # deep links into the platform's SPA (M2e plan section 4.11);
        # `null` for every other source.
        "link": link,
        # The caller's access (M2f-1 plan section 4.10): the SPA gates every
        # project control on `permissions`, never on role names.
        "restricted": project.restricted,
        "my_role": str(role),
        "permissions": _permissions(role, suspended=suspended),
        # Why the caller cannot spend LLM money here ("role" /
        # "budget_exceeded" / null) and the exhausted budget's scope; the
        # month's spend against the project budget for project admins
        # (M2f-2 plan section 4.12).
        "llm_block": block,
        "llm_block_scope": block_scope,
        "usage": project_usage(state, project.org_id, project.id, role),  # type: ignore[arg-type]
    }


def _details(state: PortalState, project: BoundProject) -> dict:
    """The ``GET /api/projects/{slug}`` body (blocking; context must be bound)."""
    with get_session() as session:
        row = session.get(Project, project.id)
        if row is None:
            raise ApiError(404, f"project {project.slug!r} not found")
        body = _summary(
            _list_data(session, [row]),
            row,
            project.root,
            state=state,
            role=project.role,
            user_id=None,
            suspended=project.org_suspended,
        )
        body["agents"] = sorted(
            a.agent
            for a in session.exec(
                select(ProjectAgent).where(ProjectAgent.project_id == project.id)
            ).all()
        )
    # The bound context already carries the caller's block (bind_project).
    body["llm_block"] = project.ctx.llm_block
    body["llm_block_scope"] = project.ctx.llm_block_scope
    body["missing_key"] = _missing_key(project.ctx.config)
    # Production mounts no MCP endpoint (M2c plan section 4.11).
    body["mcp_url"] = (
        None
        if state.mode == "production"
        else f"{_origins(state).base_url}/mcp/{project.slug}"
    )
    body["detected"] = _detected(project) if body["root_status"] == "ok" else None
    body["port_change"] = _port_change_for(state, project)
    body["agent_files"] = _agent_files_status(state, project, body)
    body["stats"] = (
        _project_stats(state, project) if body["root_status"] == "ok" else None
    )
    return body


def _agent_files_status(
    state: PortalState, project: BoundProject, body: dict
) -> dict | None:
    """The installed vs packaged agent-file version (the upgrade manifest).

    ``None`` in production, for a project with no configured agent or a
    missing folder, or when the manifest path is a symbolic link out of
    the root; otherwise ``installed_version`` (``None`` before the
    manifest existed), ``current_version`` and ``outdated``.
    """
    if state.mode == "production" or not body["agents"] or body["root_status"] != "ok":
        return None
    try:
        check_inside(project.root, project.root / assets_mod.MANIFEST_RELPATH)
    except UnsafePathError:
        return None
    return assets_mod.manifest_status(project.root)


def _port_change_for(state: PortalState, project: BoundProject) -> dict | None:
    """This project's entry of the start-up port reconcile, or ``None``.

    Matched by project id, never by slug: two orgs can hold the same slug.
    """
    report = state.port_change or {}
    for item in report.get("projects", ()):
        if item["project_id"] == project.id:
            return item
    for item in report.get("unmounted", ()):
        if item["project_id"] == project.id:
            return {**item, "unmounted": True, "port": report["port"]}
    return None


def _detected(project: BoundProject) -> dict:
    """The add response's ``detected`` block, recomputed from the repo (blocking).

    ``existing_db`` is whether the project's data-dir history DB exists; a
    linked project has none.
    """
    history_db = None if project.source == "platform" else project.db_path
    if project.source == "local":
        return detect_existing(
            project.root,
            preview_import(project.root).custom_db_paths,
            history_db=history_db,
        )
    return detect_existing(project.root, history_db=history_db)


def _hooks_dict(result: HooksResult | None) -> dict | None:
    if result is None:
        return None
    return {
        "installed": list(result.installed),
        "removed": list(result.removed),
        "actions": dict(result.actions),
    }


def _init_dict(result: InitializeResult, root: Path | None = None) -> dict:
    return {
        "dry_run": result.dry_run,
        "gitignore_added": list(result.gitignore_added),
        "hooks": _hooks_dict(result.hooks),
        "hooks_error": result.hooks_error,
        "agent_files": [asdict(f) for f in result.agent_files],
        "asset_files": [asdict(f) for f in result.asset_files],
        "configured_agents": list(result.configured_agents),
        "needs_confirmation": [f.file for f in result.needs_confirmation],
        "refused": [f.file for f in result.refused],
        "marker_written": result.marker_written,
        # Non-blocking warnings: a codegraph entry that is not the portal's
        # (left as it was) and CodeGraph's own git hooks (read-only).
        "foreign_codegraph": [
            {"file": f.file, "description": f.foreign_codegraph}
            for f in result.agent_files
            if f.foreign_codegraph
        ],
        "codegraph_hooks": detect_codegraph_hooks(root) if root is not None else [],
        "overlay_warnings": [dict(w) for w in result.overlay_warnings],
    }


def _unsafe_reason(root: Path, *paths: Path) -> str | None:
    """Why one of ``paths`` must not be touched (a symlink out of ``root``), or ``None``."""
    for path in paths:
        try:
            check_inside(root, path)
        except UnsafePathError as exc:
            return (
                f"{exc} (WhyGraph never follows a symbolic link out of the repository)"
            )
    return None


def _probe(owner: str, name: str, token: str | None) -> None:
    try:
        check_repo_access(owner, name, token)
    except RepoAccessError as exc:
        raise ApiError(400, str(exc), code=exc.code) from exc
    except GitHubError as exc:
        message = str(exc).replace(token, "***") if token else str(exc)
        raise ApiError(502, redact_tokens(message), code="github_error") from exc


# ---------------------------------------------------------------------------
# /api/portal
# ---------------------------------------------------------------------------


def _package_version() -> str | None:
    """The installed ``whygraph`` version (what ``whygraph version`` prints)."""
    try:
        return _pkg_version("whygraph")
    except PackageNotFoundError:
        return None


@public_router.get("/state")
def get_state(request: Request) -> dict:
    """Portal status for the first screen: mode, setup, port, shared folders, version.

    In degraded mode (the portal DB failed to migrate or import, or another
    portal holds it) the body is just ``{"error": ...}``, so the UI can show
    the failure. In production the body also names ``host_kind``,
    ``base_url``, ``bootstrap_required`` and the user's ``email`` /
    ``is_instance_admin``, the platform's ``announcement`` (``{text,
    level}`` or null), ``org_creation`` and whether the caller
    ``can_create_org`` (plan 59 section 4.13), and ``setup_complete`` means
    "an instance admin exists"; local mode's body has none of them, and
    names ``hostname`` instead (the machine name the platform link page
    prefills, M2e).
    """
    state = portal_state(request)
    if state.degraded:
        return {"error": state.degraded}
    request_state = request.scope.get("state", {})
    principal = request_state.get("principal")
    org_slug = request_state.get("org_slug")
    # A sync handler already runs in the threadpool, so the lookup does too.
    access = (
        load_org_access(
            principal.user_id,
            org_slug,
            instance_admin=principal.is_instance_admin,
        )
        if principal is not None and org_slug is not None
        else None
    )
    body = {
        "mode": state.mode,
        "setup_complete": principal is not None,
        "user": _user_dict(principal, access),
        # The request's org and the caller's role in it; null before setup,
        # without an org (production) or for a non-member.
        "org": _org_dict(access),
        "port": state.port,
        "shared_folders": [str(f) for f in state.shared_folders],
        "version": _package_version(),
        # What the start-up port reconcile did (markers / agent files) in
        # this org, or null.
        "port_change": _port_change_in(state, access),
        # Month-to-date spend against the budgets, for the banners (M2f-2
        # plan section 4.12); null before setup and without an org.
        "usage": state_usage(state, access),
        # The update notice (plan 43): local mode after setup only.
        "update": (
            updates.update_block(state)
            if state.mode == "local" and principal is not None
            else None
        ),
    }
    if state.mode == "local":
        # The machine name the link page prefills (M2e section 4.8).
        body["hostname"] = default_client_name()
        # Filesystem type of the first shared folder, probed once at start-up
        # (plan 65 section 4.6); the route never touches the share.
        body["file_sharing"] = state.file_sharing
        # Counts only (the route is public): is CodeGraph hosted and running.
        host = state.codegraph_host
        body["codegraph"] = {
            "available": bool(host is not None and host.available),
            "live": 1 if host is not None and host.state == "live" else 0,
        }
    if state.mode == "production":
        # Production-only fields, so the local body stays exactly as it was.
        assert state.base_url is not None
        bootstrap_required = state.bootstrap_secret is not None
        body["setup_complete"] = not bootstrap_required  # an admin exists
        body["host_kind"] = request_state.get("host_kind")
        body["base_url"] = state.base_url.origin
        body["bootstrap_required"] = bootstrap_required
        if body["user"] is not None:
            body["user"]["email"] = principal.email
            body["user"]["is_instance_admin"] = principal.is_instance_admin
            body["user"]["github_login"] = principal.github_login
            body["user"]["avatar_url"] = principal.avatar_url
            body["user"]["has_password"] = principal.has_password
        if body["org"] is not None:
            # The suspended banner (plan 59 section 4.5): when and why, or null.
            body["org"]["suspended"] = _suspension(access)
        # The welcome banner (M2f-3 section 4.12): this org only, this
        # caller's own membership flag.
        body["welcome"] = (
            {"org_name": access.org_name, "role": access.role.value}
            if access is not None and access.welcome_pending
            else None
        )
        # Platform configuration (plan 59 section 4.13). The route is public,
        # so the banner text is too; the quota is not part of can_create_org.
        settings = state.instance_settings
        body["announcement"] = (
            {"text": settings.banner_text, "level": settings.banner_level}
            if settings.banner_text
            else None
        )
        body["org_creation"] = settings.org_creation
        body["can_create_org"] = principal is not None and (
            settings.org_creation == "everyone" or principal.is_instance_admin
        )
    return body


@public_router.post("/setup", status_code=201)
def post_setup(body: SetupBody, request: Request) -> dict:
    """First run in local mode: create the single user (``409`` once done).

    The ``settings`` row (the mode) and the built-in org were already
    written by the lifespan at first start; setup creates the user and
    makes it the built-in org's owner, in one transaction. ``404`` outside
    local mode (no built-in org).
    """
    state = portal_state(request)
    if state.builtin_org_id is None:
        # Outside local mode the first user comes from M2c's bootstrap flow;
        # an unauthenticated setup there would be a takeover.
        raise ApiError(404, "not found")
    name = body.display_name.strip()
    if not name:
        raise ApiError(422, "display_name must not be blank")
    with state.setup_lock:
        with get_session() as session:
            if session.exec(select(User.id)).first() is not None:
                raise ApiError(409, "setup already complete")
            user = User(display_name=name)
            session.add(user)
            session.flush()
            assert user.id is not None
            add_member(
                session,
                org_id=state.builtin_org_id,
                user_id=user.id,
                role=Role.OWNER,
            )
            principal = principal_of(user)
        state.set_principal(principal)
    user = _user_dict(principal, None)
    assert user is not None
    user["role"] = Role.OWNER.value  # the membership just created
    return {"setup_complete": True, "user": user}


@portal_router.get("/repos")
def get_repos(
    request: Request,
    q: str = "",
    access: OrgAccess = Depends(org_access(Action.ORG_READ)),
) -> dict:
    """Git repositories discovered under the shared folders (cached 60 s).

    ``q`` (a case-insensitive substring of the path, so of the name too)
    filters while the folders are walked, and ``truncated`` means the
    search hit :data:`~whygraph.portal.repos.DISCOVERY_LIMIT` *matches*.
    ``registered`` reflects only the request's org (a local or a linked
    project over that checkout). ``404`` in production
    (local folders only).
    """
    state = portal_state(request)
    _refuse_local_flow_in_production(state)
    org_id = access.org_id
    needle = q.strip().lower()
    found = state.discovery.get(state.shared_folders, needle)
    with get_session() as session:
        registered = set(
            session.exec(
                select(Project.root).where(
                    Project.org_id == org_id,
                    col(Project.source).in_(("local", "platform")),
                )
            ).all()
        )
    return {
        "repos": [
            {"path": str(p), "name": p.name, "registered": str(p) in registered}
            for p in found
        ],
        "truncated": len(found) >= DISCOVERY_LIMIT,
    }


@portal_router.post(
    "/check-path", dependencies=[Depends(org_access(Action.ORG_ADD_PROJECT))]
)
def post_check_path(body: PathBody, request: Request) -> dict:
    """Whether a typed path can be added, and the fix command when it cannot.

    ``404`` in production (local folders only).
    """
    state = portal_state(request)
    _refuse_local_flow_in_production(state)
    try:
        return check_path(body.path, state.shared_folders, state.data_dir)
    except ValueError as exc:
        raise ApiError(422, str(exc)) from exc


def _defaults_view(
    session: Session, org_id: int, *, configurer: bool, suspended: bool = False
) -> dict:
    """The defaults payload; ``configurer`` = the caller holds ``org.configure``.

    Without it the payload is ``read_only``, carries no key tails
    (``hint: null``) and no ``key_last_used`` (M2f-3 plan section 4.13). A
    ``suspended`` org's payload is ``read_only`` with no key tests either
    (plan 59 section 4.5).
    """
    any_key = session.exec(
        select(Secret.id).where(Secret.org_id == org_id, Secret.kind == LLM_API_KEY)
    ).first()
    view = {
        "config": load_layer(session, None, org_id=org_id),
        "secrets": _secrets_view(session, None, org_id=org_id, hints=configurer),
        "no_provider_key": any_key is None,
        "read_only": not configurer or suspended,
        "can_test_keys": configurer and not suspended,
    }
    if configurer:
        view["key_last_used"] = _org_key_last_used(
            session, org_id, _org_secret_set(session, org_id)
        )
    return view


@portal_router.get("/defaults")
def get_defaults(access: OrgAccess = Depends(org_access(Action.ORG_READ))) -> dict:
    """The org default config (rule 6) and the org secrets' status.

    Key tails, ``key_last_used`` and ``can_test_keys`` are for
    ``org.configure`` holders (owners) only; everyone else reads a
    ``read_only`` payload with ``hint: null``.
    """
    with get_session() as session:
        return _defaults_view(
            session,
            access.org_id,
            configurer=allowed(access.role, Action.ORG_CONFIGURE),
            suspended=access.suspended,
        )


portal_local_router = APIRouter(
    prefix="/api/portal",
    dependencies=[Depends(require_local), Depends(current_user)],
)
"""Local-only portal routes: ``404`` in production, before ``current_user``."""


class UpdateCheckBody(BaseModel):
    """Body of ``PUT /api/portal/update-check``."""

    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool


@portal_local_router.put("/update-check")
def put_update_check(
    body: UpdateCheckBody,
    request: Request,
    access: OrgAccess = Depends(org_access(Action.ORG_CONFIGURE)),
) -> dict | None:
    """Turn the daily update check on or off (local mode; not audited).

    Writes ``settings.update_check`` in one session, re-resolves the switch
    (the environment can still force it off) and answers the update block.
    """
    state = portal_state(request)
    with get_session() as session:
        setting = session.get(Setting, 1)
        if setting is None:
            raise ApiError(409, "portal not initialised")
        setting.update_check = body.enabled
        session.add(setting)
        session.commit()
    state.updates.set_switch(updates.read_switch(state))
    return updates.update_block(state)


@portal_router.put("/defaults")
def put_defaults(
    body: ConfigBody,
    request: Request,
    access: OrgAccess = Depends(org_access(Action.ORG_CONFIGURE)),
) -> dict:
    """Replace the global defaults and / or set global secrets.

    Only ``[llm]`` (with connection keys), ``[analyze]``, ``[rationale]``
    and ``[chat]`` are accepted (rule 6); secrets inside ``config`` are a
    ``422`` (rule 4), and so is a ``github_token`` in production
    (``not_in_production``). A changed provider endpoint clears the global key
    and the project keys of every project that inherits the endpoint
    (rule 3); ``cleared_project_keys`` lists them as ``{slug, provider}``.
    Invalidates every project's context.
    """
    state = portal_state(request)
    _refuse_pat_in_production(state, body.secrets)
    org_id = access.org_id
    cleared: list[dict] = []
    with get_session() as session:
        if body.config is not None:
            kept = _checked_layer(
                body.config,
                DEFAULTS_ALLOWLIST,
                state.data_dir,
                load_layer(session, None, org_id=org_id),
            )
            try:
                Config.from_dict(kept, state.data_dir)
                cleared_ids = save_layer(session, None, kept, org_id=org_id)
            except (ConfigError, ConfigPolicyError) as exc:
                raise ApiError(422, str(exc)) from exc
            for project_id, provider in cleared_ids:
                row = session.get(Project, project_id)
                if row is not None:
                    cleared.append({"slug": row.slug, "provider": provider})
        if body.secrets is not None:
            _apply_secrets(session, body.secrets, None, org_id=org_id)
    state.contexts.invalidate(None)
    with get_session() as session:
        view = _defaults_view(session, org_id, configurer=True)
    view["cleared_project_keys"] = cleared
    return view


# ---------------------------------------------------------------------------
# /api/projects
# ---------------------------------------------------------------------------


@projects_router.get("")
def list_projects(
    request: Request, access: OrgAccess = Depends(org_access(Action.ORG_READ))
) -> dict:
    """Every project of the request's org the caller has access to, with its status.

    One query with the caller's grants left-joined; a project whose
    effective role is ``None`` (Restricted without a grant, or the org
    default ``none``) is left out. A linked project's ``link.status`` is
    the **recorded** one: a link whose status is older than
    :data:`~whygraph.portal.linked.REFRESH_AFTER_SEC` is queued for the
    lifespan's refresh task instead, so the listing never waits on a
    platform (plan section 4.11).
    """
    state = portal_state(request)
    with get_session() as session:
        rows = session.exec(
            select(Project, ProjectGrant.role)
            .outerjoin(
                ProjectGrant,
                (ProjectGrant.project_id == Project.id)
                & (ProjectGrant.user_id == access.user_id),
            )
            .where(Project.org_id == access.org_id)
            # A soft-deleted project is hidden (plan 59 section 4.3.3).
            .where(col(Project.deleted_at).is_(None))
            .order_by(Project.name)
        ).all()
        visible: list[tuple[Project, ProjectRole]] = []
        for project, grant in rows:
            role = effective_project_role(
                access.role,
                access.default_project_role,
                project.restricted,
                None if grant is None else ProjectRole(grant),
            )
            if role is not None:
                visible.append((project, role))
        data = _list_data(session, [project for project, _ in visible])
        projects = [
            _summary(
                data,
                project,
                resolve_root(project),
                state=state,
                role=role,
                user_id=access.user_id,
                suspended=access.suspended,
            )
            for project, role in visible
        ]
        body = {"projects": projects}
        for project_id in due_for_refresh(session, access.org_id):
            state.link_refresh.schedule(project_id)
        return body


@projects_router.post("", status_code=201)
def add_project(
    body: AddProjectBody,
    request: Request,
    principal: Principal = Depends(current_user),
    access: OrgAccess = Depends(org_access(Action.ORG_ADD_PROJECT)),
) -> dict:
    """Register a local repo (local mode) or import a GitHub repo (production).

    Nothing inside a local repo is written. The response carries the
    project, the ``detected`` 1.x state and the import report. Error codes
    of a local add: ``bad_token``, ``no_access``, ``not_found``,
    ``not_shared``, ``not_git``, ``duplicate`` (plus ``not_linked``,
    ``protected``, ``github_error``). The source policy
    (:func:`~whygraph.portal.policy.allowed_sources`) answers ``403
    source_not_allowed`` for ``github`` in local mode and ``local`` in
    production. A production import is :func:`_import_github`, which
    answers at once (the clone is its first run): the body then also
    carries ``initial_run_id`` - ``null``, with a ``scan_error`` code, when
    the runner refused it. A link to a platform project (local mode, M2e)
    is :func:`_add_platform`.
    """
    state = portal_state(request)
    _refuse_source(state, body.source)
    queued: dict[str, Any] = {}
    if isinstance(body, GitHubProjectBody):
        project_id, run_id, scan_error = _import_github(
            state, body, principal, access, request
        )
        detected, preview = None, ImportPreview()
        queued["initial_run_id"] = run_id
        if scan_error is not None:
            queued["scan_error"] = scan_error
    elif isinstance(body, PlatformProjectBody):
        project_id = _add_platform(state, body, principal, access.org_id)
        detected, preview = None, ImportPreview()
    else:
        project_id, detected, preview = _add_local(
            state, body, principal, access.org_id, access.org_slug
        )
    ctx = state.contexts.get(project_id)
    with get_session() as session:
        row = session.get(Project, project_id)
        assert row is not None
        session.expunge(row)
    # The caller holds ORG_ADD_PROJECT, so they are an org admin or owner:
    # a project admin on every project.
    project = bound_from(row, ctx, ProjectRole.ADMIN)
    with use_project(ctx):
        details = _details(state, project)
    if detected is None:
        detected = details["detected"]
    return {
        "project": details,
        "detected": detected,
        "import": preview.report(),
        **queued,
    }


def _insert_project(
    session: Session,
    *,
    org_id: int,
    slug: str,
    name: str,
    source: str,
    root: str,
    remote_url: str | None,
    principal: Principal,
) -> int:
    project = Project(
        org_id=org_id,
        slug=slug,
        name=name,
        source=source,
        root=root,
        remote_url=remote_url,
        created_by=principal.user_id,
    )
    session.add(project)
    session.flush()
    assert project.id is not None
    return project.id


def _checked_path(state: PortalState, path: str) -> dict:
    """:func:`~whygraph.portal.repos.check_path` of a checkout to add, or the refusal.

    Raises
    ------
    ApiError
        ``422`` (no or a relative path), ``400 protected`` / ``not_shared`` /
        ``path_missing`` / ``not_git``.
    """
    if not path:
        raise ApiError(422, "path is required for a local project")
    try:
        check = check_path(path, state.shared_folders, state.data_dir)
    except ValueError as exc:
        raise ApiError(422, str(exc)) from exc
    if check["protected"]:
        raise ApiError(
            400, "the path overlaps the portal data directory", code="protected"
        )
    if not check["shared"]:
        raise ApiError(
            400,
            "the path is not under a shared folder",
            code="not_shared",
            folder_suggestion=check["folder_suggestion"],
            command=check["command"],
        )
    if not check["exists"]:
        raise ApiError(400, "the path does not exist", code="path_missing")
    if not check["is_git"]:
        raise ApiError(400, "the path is not a git repository", code="not_git")
    return check


def _local_identity(root: Path) -> dict:
    """A local checkout's history identity (plan section 4.4).

    ``{"origin": "host/owner/name"}`` from its ``origin`` remote (so a
    renamed folder re-attaches), else ``{"path": <root>}`` (a moved
    checkout starts with empty history).
    """
    origin = origin_identity(root)
    return {"origin": "/".join(origin)} if origin else {"path": str(root)}


def _history_slug(
    session: Session,
    *,
    org_id: int,
    org_slug: str,
    name: str,
    identity: dict,
    root: str | None,
    avoid: set[str],
) -> str:
    """Choose a new project's slug: its own kept history, else a fresh one.

    Step 1 re-attaches the history directory this identity owns
    (:func:`~whygraph.portal.history.find_history`, never one a row uses or
    one in ``avoid``); step 2 picks a free slug that is no other
    identity's history directory either.
    """
    data = data_dir()
    used = set(session.exec(select(Project.slug).where(Project.org_id == org_id)).all())
    match = find_history(data, org_slug, identity, root, used | avoid)
    if match is not None:
        return match
    return unique_slug(
        session,
        name,
        org_id=org_id,
        exclude=foreign_history(data, org_slug, identity) | avoid,
    )


def _release_reservation(reservation: Reservation | None, org_id: int) -> None:
    """Undo a history reservation whose row was not inserted (D22).

    Only what the reservation created goes, never a directory holding a DB,
    and nothing while a local or GitHub row holds the slug (a concurrent add
    of the same identity may have committed it, and relies on the sidecar).
    A linked row has no history, so its slug does not keep a reservation.
    Best-effort: the caller's error wins.
    """
    if reservation is None or not reservation.created_sidecar:
        return
    try:
        with get_session() as session:
            taken = session.exec(
                select(Project.id).where(
                    Project.org_id == org_id,
                    Project.slug == reservation.slug_dir.name,
                    Project.source != "platform",
                )
            ).first()
        if taken is None:
            release_sidecar(reservation, data_dir=data_dir())
    except Exception:  # noqa: BLE001 -- never mask the insert's own failure
        _log.warning("could not release %s", reservation.slug_dir, exc_info=True)


def _add_local(
    state: PortalState,
    body: LocalProjectBody,
    principal: Principal,
    org_id: int,
    org_slug: str,
) -> tuple[int, dict, ImportPreview]:
    check = _checked_path(state, body.path)
    root = Path(check["path"])
    link = check["github"]
    token = (body.token or "").strip() or None
    if token is not None:
        if link is None:
            raise ApiError(
                400,
                "a token was given but the repository has no GitHub origin",
                code="not_linked",
            )
        owner, repo = link["slug"].split("/", 1)
        _probe(owner, repo, token)

    preview = preview_import(root)
    layer = copy.deepcopy(preview.layer)
    if link is not None:
        layer.setdefault("scan", {}).setdefault("forge", "auto")
    name = (body.name or "").strip() or root.name
    identity = _local_identity(root)
    tried: set[str] = set()
    project_id: int | None = None
    slug = ""
    for _ in range(IMPORT_SLUG_ATTEMPTS):
        reservation: Reservation | None = None
        try:
            with get_session() as session:
                if session.exec(
                    select(Project.id).where(Project.root == str(root))
                ).first():
                    raise ApiError(
                        409, "this repository is already registered", code="duplicate"
                    )
                slug = _history_slug(
                    session,
                    org_id=org_id,
                    org_slug=org_slug,
                    name=name,
                    identity=identity,
                    root=str(root),
                    avoid=tried,
                )
                tried.add(slug)
                reservation = write_sidecar(
                    data_dir(), org_slug, slug, "local", identity, str(root)
                )
                if not reservation:
                    continue  # another identity's directory: pick again
                project_id = _insert_project(
                    session,
                    org_id=org_id,
                    slug=slug,
                    name=name,
                    source="local",
                    root=str(root),
                    remote_url=strip_userinfo(link["remote_url"]) if link else None,
                    principal=principal,
                )
                if layer:
                    save_layer(session, project_id, layer, org_id=org_id)
                for tag, key in preview.llm_keys.items():
                    put_secret(
                        session,
                        kind=LLM_API_KEY,
                        value=key,
                        provider=tag,
                        project_id=project_id,
                        org_id=org_id,
                    )
                github_token = token or preview.github_token
                if github_token:
                    put_secret(
                        session,
                        kind=GITHUB_TOKEN,
                        value=github_token,
                        project_id=project_id,
                        org_id=org_id,
                    )
            break
        except IntegrityError as exc:
            project_id = None
            _release_reservation(reservation, org_id)
            if _constraint(exc) == "uq_projects_org_slug":
                continue
            raise ApiError(
                409, "this repository is already registered", code="duplicate"
            ) from exc
        except UnsafePathError as exc:
            _release_reservation(reservation, org_id)
            raise unsafe_path_error(exc) from exc
        except BaseException:
            _release_reservation(reservation, org_id)
            raise
    if project_id is None:
        raise ApiError(
            409, "could not find a free slug for this project; try again", code="busy"
        )
    state.contexts.invalidate(project_id)
    # After the slug is chosen (D18): a history DB there means a re-attach.
    detected = detect_existing(
        root,
        preview.custom_db_paths,
        history_db=project_db_path(data_dir(), org_slug, slug),
    )
    return project_id, detected, preview


_FULL_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def _check_link_match(entry: PendingLink, root: Path) -> None:
    """Refuse a checkout that is not the platform project's (plan section 0.1 #12).

    Accepted: a candidate of the callback, a checkout whose ``origin`` names
    the clone URL's repository (host, owner and name), or one that holds
    the platform's ``last_scanned_head`` (a mirror, a same-history fork, an
    SSH host alias). A project the platform never scanned needs the origin
    match.

    Raises
    ------
    ApiError
        ``422 origin_mismatch`` with ``origin`` and ``clone_url``.
    """
    project = entry.reply.project
    clone_url = project.clone_url or ""
    if str(root) in entry.candidates:
        return
    wanted = remote_identity(strip_userinfo(clone_url))
    if wanted is not None and origin_identity(root) == wanted:
        return
    head = project.last_scanned_head
    if head and _FULL_SHA.fullmatch(head):
        if Repository(root).has_commit(head):
            return
        message = (
            f"this checkout's origin is not {clone_url} and it does not hold the "
            "platform's last scanned commit"
        )
    else:
        message = (
            f"this checkout's origin is not {clone_url}, and the platform has not "
            "scanned the project yet, so its history cannot be compared"
        )
    raise ApiError(
        422,
        message,
        code="origin_mismatch",
        origin=origin_url(root),
        clone_url=clone_url,
    )


def _add_platform(
    state: PortalState, body: PlatformProjectBody, principal: Principal, org_id: int
) -> int:
    """Link a checkout to the platform project of a pending link (plan section 4.8).

    The project (``source = "platform"``, uninitialized, the platform's slug
    and name) and its :class:`~whygraph.portal.models.PlatformLink` row (the
    token encrypted) are written in one transaction, then the pending link
    is consumed. Nothing inside the checkout is written.

    The same request **reconnects** an existing linked project whose token
    was revoked (plan section 4.11's "reconnect or remove"): see
    :func:`_reconnectable`.

    Raises
    ------
    ApiError
        ``410 link_expired``, the :func:`_checked_path` refusals, ``422
        origin_mismatch``, ``409 slug_taken`` (the platform's slug is
        already a project here) or ``409 duplicate`` (the checkout is).
    """
    sweep_links(state)
    entry = state.pending_links.get(body.link_id, org_id)
    if entry is None:
        raise ApiError(
            410, "this link expired or was used; connect again", code="link_expired"
        )
    check = _checked_path(state, body.path)
    root = Path(check["path"])
    _check_link_match(entry, root)
    project = entry.reply.project
    clone_url = project.clone_url or ""
    slug_taken = ApiError(
        409,
        f"a project named {project.slug!r} already exists on this portal; "
        "remove it first",
        code="slug_taken",
    )
    duplicate = ApiError(409, "this repository is already registered", code="duplicate")
    existing = _reconnectable(root, org_id, entry)
    if existing is not None:
        _reconnect(state, existing, entry)
        state.pending_links.pop(body.link_id, org_id)
        state.contexts.invalidate(existing)
        LINKED_NOTES.drop_project(existing)
        # After the invalidate, so the sync reads with the new token (plan 74).
        instructions.LINKED_INSTRUCTIONS.drop_project(existing)
        instructions.sync_instructions(
            state, existing, timeout=instructions.RECONNECT_TIMEOUT_SECONDS
        )
        return existing
    try:
        with get_session() as session:
            if session.exec(
                select(Project.id).where(Project.root == str(root))
            ).first():
                raise duplicate
            if session.exec(
                select(Project.id).where(
                    Project.org_id == org_id, Project.slug == project.slug
                )
            ).first():
                raise slug_taken
            project_id = _insert_project(
                session,
                org_id=org_id,
                slug=project.slug,
                name=project.name,
                source="platform",
                root=str(root),
                remote_url=strip_userinfo(clone_url),
                principal=principal,
            )
            session.add(
                PlatformLink(
                    project_id=project_id,
                    platform_origin=entry.platform_origin,
                    api_origin=entry.api_origin,
                    org_slug=entry.reply.org,
                    remote_slug=project.slug,
                    remote_name=project.name,
                    clone_url=clone_url,
                    default_branch=project.default_branch or "",
                    token_ciphertext=encrypt(entry.token),
                    token_hint=hint_for(entry.token),
                    status="ok",
                    last_platform_head=project.last_scanned_head,
                    remote_project_role=project.project_role,
                )
            )
    except IntegrityError as exc:
        raise (
            slug_taken if _constraint(exc) == "uq_projects_org_slug" else duplicate
        ) from exc
    state.pending_links.pop(body.link_id, org_id)
    state.contexts.invalidate(project_id)
    state.link_refresh.schedule(project_id)
    return project_id


def _reconnectable(root: Path, org_id: int, entry: PendingLink) -> int | None:
    """The id of the linked project this link *replaces*, or ``None``.

    A revoked link is reconnected by running the whole connect flow again
    and posting the same body as a first link (plan section 4.11's
    "reconnect or remove"), so that post must not be a dead ``409
    slug_taken``. The rule is
    :func:`~whygraph.portal.platform_routes.reconnect_target`'s, shared with
    the picker that offers the checkout
    (``GET /api/platform/pending/{link_id}``) so the two cannot drift.

    Parameters
    ----------
    root : Path
        The checkout being linked.
    org_id : int
        The local org.
    entry : PendingLink
        The pending link the wizard is consuming.

    Returns
    -------
    int or None
        ``projects.id`` to replace, or ``None`` to add a new project.
    """
    with get_session() as session:
        row = reconnect_target(session, org_id, entry, root=root)
        return None if row is None else row.id


def _reconnect(state: PortalState, project_id: int, entry: PendingLink) -> None:
    """Point an existing linked project at a fresh connection token.

    Replaces the token (encrypted) and hint, clears the status back to
    ``ok``, and refreshes what the exchange just told us about the platform
    project (its name - which the local name follows - its head, default
    branch and the caller's project role). The token it supersedes is
    revoked on the platform best effort, after the row is written, so a slow
    platform cannot leave the row half-updated.
    """
    superseded = _link_of(project_id)
    reply = entry.reply
    with get_session() as session:
        row = session.get(PlatformLink, project_id)
        if row is None:
            raise ApiError(
                409, "this project's link is gone; add it again", code="not_linked"
            )
        row.api_origin = entry.api_origin
        row.remote_name = reply.project.name
        row.default_branch = reply.project.default_branch or ""
        row.token_ciphertext = encrypt(entry.token)
        row.token_hint = hint_for(entry.token)
        row.status = "ok"
        row.status_reason = None
        row.status_at = _now()
        row.last_platform_head = reply.project.last_scanned_head
        row.remote_project_role = reply.project.project_role
        session.add(row)
        local = session.get(Project, project_id)
        if local is not None and local.name != reply.project.name:
            local.name = reply.project.name
            session.add(local)
    state.link_refresh.schedule(project_id)
    if superseded is not None:
        revoke_token(superseded, transport=state.platform_transport)


IMPORT_SLUG_ATTEMPTS = 3
"""Slugs an add or import tries when a concurrent one takes its first choice."""


def _no_access() -> ApiError:
    return ApiError(
        404,
        "that repository is not available to you through that installation",
        code="no_access",
    )


def _constraint(exc: IntegrityError) -> str | None:
    """The name of the constraint an ``IntegrityError`` violated, if known."""
    diag = getattr(exc.orig, "diag", None)
    return getattr(diag, "constraint_name", None)


def _check_import_access(
    state: PortalState, body: GitHubProjectBody, principal: Principal
) -> tuple[GitHubRepo, str]:
    """Steps 2-4 of the import: the user sees the installation and reads the repo,
    and the installation covers it.

    Returns
    -------
    tuple of (GitHubRepo, str)
        The repository as the user sees it, and a repo-scoped installation
        token.

    Raises
    ------
    ApiError
        ``503`` / ``403 github_required`` / ``401
        github_authorization_required``; one ``404 no_access`` for all
        three checks, so nothing about another account is disclosed;
        ``502 github_unavailable``.
    """
    app = require_github_app(state)
    github_id_of(principal)
    token = user_token(state, principal)
    try:
        visible = {i.id for i in app.installations(token)}
        if body.installation_id not in visible:
            raise _no_access()
        try:
            repo = app.repository(token, body.repo_id)
        except GitHubNotFound:
            raise _no_access() from None
        if not repo.can_pull or repo.id != body.repo_id:
            raise _no_access()
    except GitHubTokenRejected:
        raise token_rejected(state, principal) from None
    except GitHubNotFound:  # the token cannot list installations at all
        raise token_rejected(state, principal) from None
    except GitHubUnavailable:
        raise github_unavailable() from None
    try:
        minted = app.installation_token(body.installation_id, body.repo_id)
    except GitHubAccessLost:
        raise _no_access() from None
    except GitHubUnavailable:
        raise github_unavailable() from None
    return repo, minted.token


def _folder_names(folder: Path) -> set[str]:
    """The names in ``folder`` (none when it is missing): slugs an import avoids."""
    try:
        return {p.name for p in folder.iterdir()} if folder.is_dir() else set()
    except OSError:
        return set()


def _check_project_quota(state: PortalState, session: Session, org_id: int) -> None:
    """``409 project_quota_reached`` when the org has its live-project limit (plan 59 §4.13).

    Called with the org row held ``FOR UPDATE``. Soft-deleted projects do
    not count; lowering the limit removes nothing.
    """
    limit = state.instance_settings.max_projects_per_org
    if limit is None:
        return
    current = session.exec(
        select(func.count())
        .select_from(Project)
        .where(Project.org_id == org_id, col(Project.deleted_at).is_(None))
    ).one()
    if current >= limit:
        raise ApiError(
            409,
            f"this organization has {current} projects, the most this platform "
            f"allows ({limit})",
            code="project_quota_reached",
            limit=limit,
            current=current,
        )


def _insert_import_row(
    state: PortalState,
    *,
    access: OrgAccess,
    principal: Principal,
    name: str,
    repo: GitHubRepo,
    installation_id: int,
) -> int:
    """Step 3 of the import: the row (not initialized) and the forge layer, one transaction.

    The org row is locked ``FOR UPDATE`` first, so an org deletion cannot
    interleave and two imports into one org count its projects one after
    the other: the platform's ``max_projects_per_org`` is enforced here,
    not in the runner, so a Retry of an existing import is never blocked
    (plan 59 section 4.13). The slug re-attaches the repository's kept history
    (``github_repo_id`` match, :func:`_history_slug`), else avoids every
    other identity's history directory; either way it avoids every name
    already present in ``repos/<org>/`` (a leftover folder never collides
    with the clone the runner makes). The history directory is reserved
    (:func:`~whygraph.portal.history.write_sidecar`) before the row is
    added; another identity's reservation, or a concurrent import that
    commits the same slug first (``uq_projects_org_slug``), makes it try
    the next one, up to :data:`IMPORT_SLUG_ATTEMPTS` times. A failed insert
    releases only what its reservation created.

    Returns
    -------
    int
        The new project's id.

    Raises
    ------
    ApiError
        ``404`` when the org was deleted (or soft-deleted, plan 59 section
        4.3.2) meanwhile; ``403 org_suspended`` when it was suspended
        meanwhile; ``409 duplicate`` when a concurrent import of the
        repository won (``uq_projects_org_github_repo``), ``409
        project_deleted`` when the matching row is soft-deleted (D23);
        ``409 project_quota_reached`` (``limit``, ``current``) when the org
        already has ``max_projects_per_org`` live projects; ``409 busy``
        when no slug held.
    """
    web = require_github_app(state).config.web_url
    org_dir = state.data_dir / "repos" / access.org_slug
    identity = {"github_repo_id": repo.id}
    tried: set[str] = set()
    for _ in range(IMPORT_SLUG_ATTEMPTS):
        reservation: Reservation | None = None
        try:
            with get_session() as session:
                # FOR UPDATE (plan 59 section 4.13): it also serializes the
                # org's imports, so the project quota below holds.
                org = session.exec(
                    select(
                        Organization.id,
                        Organization.suspended_at,
                        Organization.deleted_at,
                    )
                    .where(Organization.id == access.org_id)
                    .with_for_update()
                ).first()
                if org is None or org[2] is not None:
                    # Gone, or soft-deleted since current_org checked.
                    raise ApiError(404, "not found")
                if org[1] is not None:
                    # Suspended since current_org checked (plan 59 section 4.5).
                    raise org_suspended_error()
                _check_project_quota(state, session, access.org_id)
                slug = _history_slug(
                    session,
                    org_id=access.org_id,
                    org_slug=access.org_slug,
                    name=name,
                    identity=identity,
                    root=None,
                    avoid=tried | _folder_names(org_dir),
                )
                tried.add(slug)
                reservation = write_sidecar(
                    data_dir(),
                    access.org_slug,
                    slug,
                    "github",
                    identity,
                    f"repos/{access.org_slug}/{slug}",
                )
                if not reservation:
                    continue  # another identity's directory: pick again
                project = Project(
                    org_id=access.org_id,
                    slug=slug,
                    name=name,
                    source="github",
                    root=f"repos/{access.org_slug}/{slug}",
                    remote_url=f"{web}/{repo.full_name}",
                    created_by=principal.user_id,
                    github_repo_id=repo.id,
                    github_installation_id=installation_id,
                    default_branch=repo.default_branch,
                )
                session.add(project)
                session.flush()
                assert project.id is not None
                save_layer(
                    session,
                    project.id,
                    {"scan": {"forge": "auto"}},
                    org_id=access.org_id,
                )
                return project.id
        except IntegrityError as exc:
            _release_reservation(reservation, access.org_id)
            if _constraint(exc) == "uq_projects_org_slug":
                continue
            raise _repo_conflict(access.org_id, repo.id) from exc
        except UnsafePathError as exc:
            _release_reservation(reservation, access.org_id)
            raise unsafe_path_error(exc) from exc
        except BaseException:
            _release_reservation(reservation, access.org_id)
            raise
    raise ApiError(
        409, "could not find a free slug for this project; try again", code="busy"
    )


def _repo_conflict(org_id: int, repo_id: int) -> ApiError:
    """The ``409`` for a repository that already has a project row in the org.

    Keyed on ``github_repo_id`` only (plan 59 P14, D23): ``project_deleted``
    when that row is soft-deleted (a platform administrator restores or
    purges it), ``duplicate`` otherwise.
    """
    with get_session() as session:
        deleted_at = session.exec(
            select(Project.deleted_at).where(
                Project.org_id == org_id, Project.github_repo_id == repo_id
            )
        ).first()
    if deleted_at is not None:
        return ApiError(
            409,
            "this repository's project was removed; ask a platform "
            "administrator to restore it",
            code="project_deleted",
        )
    return ApiError(409, "this repository is already a project here", code="duplicate")


SCAN_REFUSAL_CODES: tuple[tuple[type[Exception], str], ...] = (
    (RunnerUnavailable, "runner_unavailable"),
    (ProjectBusy, "busy"),
    (SourceNotAllowed, "source_not_allowed"),
    (ProjectAccessLost, "github_access_lost"),
    (OrgSuspended, "org_suspended"),
    (ProjectGone, "project_deleted"),
    (ManagedOnPlatform, "managed_on_platform"),
    (ScanForbidden, "forbidden"),
    (ScanBudgetExceeded, "budget_exceeded"),
)
"""The runner's refusals of a scan request a route makes on its own, as ``scan_error`` codes."""


def _queue_initial_run(
    request_run: Callable[[], Awaitable[int]],
) -> tuple[int | None, str | None]:
    """Ask the runner for a project's first run from a sync handler's worker thread.

    The runner's request methods are ``async``; a sync handler runs in an
    anyio worker thread, so it calls them through
    :func:`anyio.from_thread.run`. A refusal never fails the caller's own
    work (the import row or the Initialize is already committed).

    Returns
    -------
    tuple of (int or None, str or None)
        The run id and ``None``, or ``None`` and the refusal's code
        (:data:`SCAN_REFUSAL_CODES`).
    """
    try:
        return anyio.from_thread.run(request_run), None
    except tuple(kind for kind, _ in SCAN_REFUSAL_CODES) as exc:
        code = next(c for kind, c in SCAN_REFUSAL_CODES if isinstance(exc, kind))
        _log.warning("the first run was not queued: %s (%s)", exc, code)
        return None, code


def _import_github(
    state: PortalState,
    body: GitHubProjectBody,
    principal: Principal,
    access: OrgAccess,
    request: Request,
) -> tuple[int, int | None, str | None]:
    """Import a repository through the GitHub App (M2d-2 plan section 4.5, M2f-3 section 4.8).

    The user must see the installation and read the repository with their
    user token, and the installation must cover it (one ``404 no_access``
    otherwise); ``409 duplicate`` when it is already a project of this
    org (``409 project_deleted`` when that project is soft-deleted, plan 59
    D23); ``429`` past 30 imports per org per hour. Nothing is cloned here:
    the row is inserted with ``initialized_at`` unset and the runner's
    import run (:meth:`~whygraph.portal.runner.ScanRunner.request_import`)
    clones, refuses a repository that tracks ``.whygraph/`` /
    ``.codegraph/``, initializes, then scans. A runner refusal after the
    row is committed does not undo the import.

    Returns
    -------
    tuple of (int, int or None, str or None)
        The new project's id, its import run's id (``None`` when the runner
        refused) and the refusal's code.
    """
    repo, _token = _check_import_access(state, body, principal)
    with get_session() as session:
        if session.exec(
            select(Project.id).where(
                Project.org_id == access.org_id,
                Project.github_repo_id == body.repo_id,
            )
        ).first():
            raise _repo_conflict(access.org_id, body.repo_id)
    retry_after = state.import_org.hit(access.org_id)
    if retry_after is not None:
        raise ApiError(
            429,
            "too many imports; try again later",
            code="throttled",
            headers={"Retry-After": str(retry_after)},
        )
    name = (body.name or "").strip() or repo.full_name.split("/", 1)[1]
    project_id = _insert_import_row(
        state,
        access=access,
        principal=principal,
        name=name,
        repo=repo,
        installation_id=body.installation_id,
    )
    state.contexts.invalidate(project_id)
    state.repo_cache.drop((principal.user_id, body.installation_id))
    audit(
        "project_imported",
        request,
        uid=principal.uid,
        org_id=access.org_id,
        org=access.org_slug,
        repo_id=repo.id,
        full_name=repo.full_name,
    )
    run_id, scan_error = _queue_initial_run(
        partial(state.runner.request_import, project_id, principal=principal)
    )
    return project_id, run_id, scan_error


@projects_router.get("/{slug}")
def get_project(
    request: Request,
    project: BoundProject = Depends(project_access(Action.PROJECT_READ)),
) -> dict:
    """Project details; ``stats`` is ``null`` until initialized."""
    return _details(portal_state(request), project)


@projects_router.patch("/{slug}")
def patch_project(
    body: PatchProjectBody,
    request: Request,
    project: BoundProject = Depends(project_access(Action.PROJECT_CONFIGURE)),
) -> dict:
    """Rename the project's display ``name`` (the slug is immutable).

    A linked project's name follows its platform's, so this is refused for
    one (``403 managed_on_platform``).
    """
    _refuse_linked(project, "renaming this project")
    name = body.name.strip()
    if not name:
        raise ApiError(422, "name must not be blank")
    with get_session() as session:
        row = session.get(Project, project.id)
        if row is None:
            raise ApiError(404, f"project {project.slug!r} not found")
        row.name = name
        session.add(row)
    return _details(portal_state(request), project)


@projects_router.delete("/{slug}")
def delete_project(
    request: Request,
    project: BoundProject = Depends(project_access(Action.ORG_REMOVE_PROJECT)),
    body: DeleteProjectBody | None = Body(default=None),
    principal: Principal = Depends(current_user),
) -> dict:
    """Unregister a project (plan section 4.5.5).

    Refused while a scan or sync is queued, running or being requested
    (the runner's removal reservation makes the check atomic with a
    request, and a scan / sync request during the removal gets ``409``).
    Strips the managed
    hooks, optionally the ``whygraph`` agent entries (tracked files only
    with ``confirm_tracked``; all-or-nothing), and the portal markers;
    never deletes a local repo or the rest of its ``.whygraph/``. The
    project's history (``<data dir>/projects/<org>/<slug>/``) is deleted
    when ``delete_history`` resolves true (omitted: true in production,
    false locally; always false for a linked project) and ``confirm_name``
    equals the project name, after the row is gone and only when the
    directory passes the data-dir guard; ``history_deleted`` says whether
    it was, and a refused delete adds a ``warnings`` entry. A kept history
    is re-attached when the same repository is added again. A GitHub
    clone's checkout is deleted only when ``confirm_name`` equals the
    project name and the checkout sits directly under
    ``<data dir>/repos``. The project's run files (``runs/<id>.jsonl``,
    ``.log``, ``.token``) are deleted with its row, and its connection
    tokens are revoked (``project_deleted``) in the row's transaction.
    A completed removal is audited as ``project_removed`` (with
    ``checkout_deleted`` and ``history_deleted``).

    For a **linked** project this is "Remove from this machine" (plan
    section 4.11): this machine's connection token is revoked on the
    platform first, best effort, and ``token_revoked`` says whether that
    worked - when it did not, the user can revoke it on the platform's
    account page. The platform project itself is untouched, and the link
    row goes with the project's.

    In **production** the removal is a soft delete (plan 59 section
    4.3.3, D12): :func:`soft_delete_project` hides the project for
    everyone and keeps every file and row, so a platform administrator can
    restore or purge it. ``confirm_name`` is still required (``409
    confirm_name``); ``delete_history``, ``strip_agent_entries`` and
    ``confirm_tracked`` are ignored. The answer keeps the shape above with
    ``hooks: null``, nothing deleted and ``soft: true``; the audit event
    carries ``soft: true``.
    """
    state = portal_state(request)
    body = body or DeleteProjectBody()
    if state.mode == "production":
        return _soft_delete_route(state, request, project, body, principal)
    try:
        with state.runner.reserve_removal(project.id):
            result = _remove_project(state, project, body)
    except ProjectBusy as exc:
        raise ApiError(409, str(exc)) from exc
    # Its budget went with the row (FK cascade).
    reload_org_budgets(state.budgets, project.org_id)
    audit(
        "project_removed",
        request,
        uid=principal.uid,
        org_id=project.org_id,
        org=request.scope.get("state", {}).get("org_slug"),
        project=project.slug,
        source=project.source,
        checkout_deleted=result["checkout_deleted"],
        history_deleted=result["history_deleted"],
    )
    return result


def _soft_delete_route(
    state: PortalState,
    request: Request,
    project: BoundProject,
    body: DeleteProjectBody,
    principal: Principal,
) -> dict:
    """The production branch of :func:`delete_project`: a soft delete."""
    if body.confirm_name != project.name:
        raise ApiError(409, "type the project name to remove it", code="confirm_name")
    try:
        soft_delete_project(state, project, principal.user_id)
    except ProjectBusy as exc:
        raise ApiError(409, str(exc)) from exc
    except ProjectGone as exc:  # soft-deleted by someone else meanwhile
        raise ApiError(404, f"project {project.slug!r} not found") from exc
    audit(
        "project_removed",
        request,
        uid=principal.uid,
        org_id=project.org_id,
        org=request.scope.get("state", {}).get("org_slug"),
        project=project.slug,
        source=project.source,
        checkout_deleted=False,
        history_deleted=False,
        soft=True,
    )
    return soft_delete_result(project)


def soft_delete_result(project: BoundProject) -> dict:
    """What a soft delete answers: the ``DeleteProjectResult`` shape, nothing deleted.

    The removal dialog reads ``removed``, ``hooks``, ``agent_files``,
    ``checkout_deleted``, ``history_deleted`` and ``warnings``; ``soft``
    tells it the project can be restored (plan 59 section 4.3.3).
    """
    return {
        "removed": project.slug,
        "hooks": None,
        "agent_files": [],
        "checkout_deleted": False,
        "history_deleted": False,
        "warnings": [],
        "soft": True,
    }


def soft_delete_project(state: PortalState, project: BoundProject, by: int) -> None:
    """Hide a production project for everyone, keeping its rows and files (plan 59 D12).

    Under the runner's removal reservation
    (:meth:`~whygraph.portal.runner.ScanRunner.reserve_removal`), one
    transaction first: the project row is locked, its connection tokens
    are revoked (``project_deleted``) and ``deleted_at`` / ``deleted_by``
    are set. After the commit, so a request cannot rebuild the context and
    reopen the engine before it: describes stopped, the engine disposed,
    the migration memo and the context dropped. The clone, the history
    database and the run files stay; a restore brings the project back
    as it was (its tokens stay revoked).

    Parameters
    ----------
    state : PortalState
        The portal.
    project : BoundProject
        The project (its ``id`` and ``db_path`` are used).
    by : int
        ``users.id`` of the deleter, stored as ``deleted_by``.

    Raises
    ------
    ProjectBusy
        A scan or sync is queued, running or being requested, or another
        removal (or its org's deletion) holds the project.
    ProjectGone
        The project (``project_deleted``) or its org (``org_deleted``) is
        already soft-deleted, or the row is gone (``project_deleted``).
    """
    with state.runner.reserve_removal(project.id):
        with get_session() as session:
            row = session.exec(
                select(Project.deleted_at, Organization.deleted_at)
                .join(Organization, col(Organization.id) == col(Project.org_id))
                .where(Project.id == project.id)
                .with_for_update(of=Project)
            ).first()
            if row is None or row[0] is not None:
                raise ProjectGone("project_deleted")
            if row[1] is not None:
                raise ProjectGone("org_deleted")
            connections.revoke_for_project(session, project.id, "project_deleted")
            agent_tokens.revoke_for_project(session, project.id, "project_deleted")
            session.exec(
                sa_update(Project)
                .where(col(Project.id) == project.id)
                .values(deleted_at=_now(), deleted_by=by)
            )
        # After the commit: a describe writing after the dispose would
        # rebuild the engine.
        stop_describes(project.db_path)
        dispose_engine(project.db_path)
        state.migrations.forget(project.db_path)
        state.contexts.invalidate(project.id)


def _remove_project(
    state: PortalState, project: BoundProject, body: DeleteProjectBody
) -> dict:
    """The body of :func:`delete_project`, run under the runner's removal reservation."""
    production = state.mode == "production"
    # Omitted: delete in production, keep locally (D9); a linked project has
    # no history, so the field is ignored for it (D14).
    delete_history = project.source != "platform" and (
        production if body.delete_history is None else body.delete_history
    )
    if (
        project.source == "github" or delete_history
    ) and body.confirm_name != project.name:
        if project.source != "github":
            raise ApiError(
                409, "type the project name to delete its history", code="confirm_name"
            )
        # Production never names the server clone's path (MODE-1).
        raise ApiError(
            409,
            "type the project name to delete its server copy"
            if production
            else f"type the project name to delete the checkout at {project.root}",
            code="confirm_name",
            **({} if production else {"folder": str(project.root)}),
        )

    with get_session() as session:
        agents = [
            a.agent
            for a in session.exec(
                select(ProjectAgent).where(ProjectAgent.project_id == project.id)
            ).all()
        ]
    root_ok = project.root.is_dir()
    warnings: list[str] = []
    agent_files: list[dict] = []

    # First, before anything local changes: give up this machine's access.
    token_revoked = True
    token_revoke_result: str | None = None
    if project.source == "platform":
        link = _link_of(project.id)
        if link is None:
            failure: str | None = "this project has no link row"
        else:
            token_revoke_result, failure = revoke_token_outcome(
                link, transport=state.platform_transport
            )
        token_revoked = failure is None
        if failure is not None:
            origin = link.platform_origin if link is not None else "the platform"
            warnings.append(
                f"this machine's access was not given up on {origin} ({failure}); "
                "revoke it there on your Account page, under Connected machines"
            )
    if body.strip_agent_entries and root_ok:
        targets = []
        for target in (AGENT_TARGETS[a] for a in agents if a in AGENT_TARGETS):
            unsafe = _unsafe_reason(
                project.root,
                config_path_for(target, project.root),
                project.root / BACKUPS_DIR,
            )
            if unsafe:
                warnings.append(f"left the {target.name} entry: {unsafe}")
            else:
                targets.append(target)
        hook_removers = []
        for agent, rel, label, remover in (
            ("claude", CLAUDE_SETTINGS, "Claude Code", remove_claude_hooks),
            ("cursor", CURSOR_HOOKS, "Cursor", remove_cursor_hooks),
        ):
            if agent not in agents:
                continue
            unsafe = _unsafe_reason(
                project.root, project.root / rel, project.root / BACKUPS_DIR
            )
            if unsafe:
                warnings.append(f"left the {label} hooks: {unsafe}")
            else:
                hook_removers.append(remover)
        preview = [
            remove_entry(
                t, project.root, confirm_tracked=body.confirm_tracked, dry_run=True
            )
            for t in targets
        ]
        preview += [
            remover(project.root, confirm_tracked=body.confirm_tracked, dry_run=True)
            for remover in hook_removers
        ]
        pending = [asdict(f) for f in preview if f.status == "needs_confirmation"]
        if pending:
            raise ApiError(
                409,
                "confirm the git-tracked agent files first",
                code="needs_confirmation",
                agent_files=pending,
            )
        agent_files = [
            asdict(remove_entry(t, project.root, confirm_tracked=body.confirm_tracked))
            for t in targets
        ]
        agent_files += [
            asdict(remover(project.root, confirm_tracked=body.confirm_tracked))
            for remover in hook_removers
        ]

    if state.codegraph_host is not None:
        # Drops the project's bridge state; the shared child stays.
        anyio.from_thread.run(state.codegraph_host.retire, project.id)
    # Before the dispose: a describe or a card completion writing after it
    # would rebuild the engine and recreate the deleted directory.
    stop_describes(project.db_path)
    dispose_engine(project.db_path)
    state.migrations.forget(project.db_path)
    state.contexts.invalidate(project.id)
    LINKED_NOTES.drop_project(project.id)
    instructions.LINKED_INSTRUCTIONS.drop_project(project.id)
    state.depth_profiles.discard(project.id)

    hooks = None
    if root_ok:
        unsafe = _unsafe_reason(project.root, project.root / LEGACY_HELPER_RELPATH)
        if unsafe:
            warnings.append(f"left the git hooks: {unsafe}")
        elif state.mode != "production":  # production installs no hooks
            try:
                # First: sync_hooks removes the helper directory only when empty.
                remove_agent_hook_helper(project.root)
                hooks = _hooks_dict(sync_hooks(project.root, []))
            except HooksError as exc:
                warnings.append(str(exc))
        if delete_history and project.source == "local":
            # Deleting the history takes the repository's code index with it.
            left = remove_code_index(project.root)
            if left:
                warnings.append(f"left .codegraph/: {left}")
        else:
            try:
                # A complete or partial index stays; a half-built one goes.
                discard_unfinished_index(project.root)
            except Exception:  # noqa: BLE001 -- removal never fails on it
                _log.warning("could not discard the unfinished code index")
        for marker in (PORTAL_JSON, PORTAL_ENV):
            unsafe = _unsafe_reason(project.root, project.root / marker)
            if unsafe:
                warnings.append(f"left {marker}: {unsafe}")
            else:
                (project.root / marker).unlink(missing_ok=True)
    elif state.mode != "production":  # production installs no hooks or markers
        warnings.append(
            f"{project.root} is not mounted; hooks, markers, "
            f"{instructions.RULES_REL} and {instructions.CURSOR_RULES_REL} were left"
        )

    runs = run_files([project.id])
    with get_session() as session:
        row = session.get(Project, project.id)
        if row is not None:
            # Before the delete, which sets the tokens' project_id to NULL.
            connections.revoke_for_project(session, project.id, "project_deleted")
            agent_tokens.revoke_for_project(session, project.id, "project_deleted")
            session.delete(row)
    remove_run_files(state.data_dir, runs)
    if root_ok and state.mode != "production":
        # After the row delete, so no sync writes a file again (plan 74);
        # every agent's file, without a database read (plan 83).
        left = instructions.remove_instructions(project.id, project.root, None)
        if left:
            warnings.append(f"left team instructions: {left}")
    instructions.forget_notice(project.id)

    checkout_deleted = False
    if project.source == "github":
        # Production clones live at repos/<org>/<slug>; a local-mode row is
        # an earlier build's repos/<slug> (M2d-2 plan section 0.2 #3).
        depth = 2 if state.mode == "production" else 1
        checkout_deleted = remove_clone(project.root, state.data_dir, depth=depth)
        if not checkout_deleted and project.root.exists():
            where = "the server copy" if production else str(project.root)
            warnings.append(f"refused to delete {where}: not a portal clone")

    history_deleted = False
    if delete_history:
        # After the row delete: a failed delete must not lose the history of
        # a project that stays. The directory is the row's own (D22), so no
        # identity is compared (D14); never reached for a linked row.
        history = project.db_path.parent
        try:
            history_deleted = remove_history(history)
        except OSError:
            _log.exception("could not delete the history at %s", history)
        if not history_deleted and (history.exists() or history.is_symlink()):
            warnings.append("refused to delete the project's history")
        # A request in flight since the first dispose may have cached an
        # engine or a migration memo for the deleted file; a re-add to the
        # same slug must create the DB again.
        dispose_engine(project.db_path)
        state.migrations.forget(project.db_path)
    return {
        "removed": project.slug,
        "hooks": hooks,
        "agent_files": agent_files,
        "checkout_deleted": checkout_deleted,
        "history_deleted": history_deleted,
        # Whether this machine holds no connection token for the project any
        # more: the platform confirmed the revoke, or there never was one.
        "token_revoked": token_revoked,
        # How giving the token up went (BUG-7): revoked / already_revoked /
        # unreachable, or None when there was no token (not linked).
        "token_revoke_result": token_revoke_result,
        "warnings": warnings,
    }


def _config_view(
    session: Session, project: BoundProject, key_scopes: Mapping[str, str]
) -> dict:
    """The config payload's ``config``, ``secrets`` and the M2f-3 key fields.

    Plan section 4.13: ``read_only`` (no ``project.configure``, or linked),
    ``managed_on_platform``, ``can_test_keys``; for a project that is not
    linked ``effective_keys`` (``key_scopes``), ``inherited`` (whether the
    org key would take over a removed project key - never its tail),
    ``github`` (the remote and the token's scope) and, for configurers,
    ``key_last_used``. Key tails are only for configurers; an org key's tail
    is never here. A linked project reads no secret, so ``secrets`` is
    ``None``.
    """
    linked = project.source == "platform"
    configurer = project_allowed(project.role, Action.PROJECT_CONFIGURE)
    view: dict[str, Any] = {
        "config": load_layer(session, project.id, org_id=project.org_id),
        "secrets": (
            None
            if linked
            else _secrets_view(
                session, project.id, org_id=project.org_id, hints=configurer
            )
        ),
        # A suspended org's settings are read-only (plan 59 section 4.5).
        "read_only": linked or not configurer or project.org_suspended,
        "managed_on_platform": linked,
        "can_test_keys": configurer and not linked and not project.org_suspended,
    }
    if linked:
        return view
    row = session.get(Project, project.id)
    layer = view["config"]
    org_secrets = _org_secret_set(session, project.org_id)
    github_scope = github_token_scope(session, project.id, project.org_id)
    scopes = {tag: key_scopes.get(tag, "none") for tag in LLM_KEY_PROVIDERS}
    view["effective_keys"] = scopes
    view["inherited"] = {
        tag: {
            # Rule 3: an org key never reaches a project overriding the endpoint.
            "set": (LLM_API_KEY, tag) in org_secrets
            and endpoint_of(layer, tag.replace("-", "_")) is None
        }
        for tag in LLM_KEY_PROVIDERS
    }
    view["github"] = {
        "remote": github_remote(row, project.root) if row is not None else None,
        "token": github_scope,
    }
    if configurer:
        view["key_last_used"] = _project_key_last_used(
            session, project, scopes, github_scope
        )
    return view


@projects_router.get("/{slug}/config")
def get_project_config(
    project: BoundProject = Depends(project_access(Action.PROJECT_READ)),
) -> dict:
    """The stored config layer, the secrets' status and the import report.

    The import report is recomputed from the repo's ``whygraph.toml``
    (which the portal never modifies), so dropped keys and custom DB
    paths keep showing while the file still has them.

    Allowed for a linked project, which is what its hooks checkboxes read -
    but read-only (``PUT`` is refused except ``[scan].hooks``) and without
    the secrets block: a linked project reads no secret at all, so there is
    nothing to report (plan sections 4.9, 4.11). The key fields of M2f-3
    (:func:`_config_view`) depend on the caller's role.
    """
    with get_session() as session:
        body = _config_view(session, project, project.ctx.key_scopes)
    preview = (
        preview_import(project.root) if project.source == "local" else ImportPreview()
    )
    body["import"] = preview.report()
    return body


def checked_project_layer(
    session: Session,
    state: PortalState,
    project: BoundProject,
    raw_layer: dict,
    *,
    linked: bool,
) -> dict:
    """Validate a project config layer and save it in the caller's session.

    Runs the ``PUT`` checks (rule 4, the allowlist, ``normalize_v2`` and the
    value checks, or the linked project's ``[scan].hooks``-only filter) and
    :func:`save_layer`. The stored ``[agents]`` table is always kept, whatever
    ``raw_layer`` says. Nothing is committed: the caller decides whether to
    commit or roll back.

    Parameters
    ----------
    session : Session
        The portal-DB session the layer is saved in.
    state : PortalState
        The portal state (its mode picks the allowlist).
    project : BoundProject
        The project the layer belongs to.
    raw_layer : dict
        The layer as submitted.
    linked : bool
        True for a linked (``platform``) project.

    Returns
    -------
    dict
        The layer that was saved.

    Raises
    ------
    ApiError
        ``422`` for a refused key or value, or a layer the store refuses.
    """
    stored = load_layer(session, project.id, org_id=project.org_id)
    kept = (
        _linked_layer(raw_layer, project, project.root)
        if linked
        else _checked_layer(raw_layer, put_allowlist(state.mode), project.root, stored)
    )
    # [agents] changes through Initialize only: a stale settings page must not
    # drop or set it.
    kept.pop("agents", None)
    if "agents" in stored:
        kept["agents"] = stored["agents"]
    if not linked:
        _check_depth_ceiling(session, state, project, kept)
    try:
        save_layer(session, project.id, kept, org_id=project.org_id)
    except ConfigPolicyError as exc:
        raise ApiError(422, str(exc)) from exc
    return kept


def _check_depth_ceiling(
    session: Session, state: PortalState, project: BoundProject, kept: dict
) -> None:
    """Refuse a project ``[rationale].max_depth`` above the org's ceiling.

    The ceiling is the org layer's ``org_max_depth`` in production; local
    mode has no org ceiling, so the default applies. A value that is not
    an offered level is left to ``Config`` validation.

    Raises
    ------
    ApiError
        ``422 depth_above_ceiling`` with the ``ceiling``.
    """
    table = kept.get("rationale")
    value = table.get("max_depth") if isinstance(table, dict) else None
    if value not in DEPTH_LEVELS:
        return
    ceiling = RationaleConfig().org_max_depth
    if state.mode == "production":
        org_table = load_layer(session, None, org_id=project.org_id).get("rationale")
        stored = org_table.get("org_max_depth") if isinstance(org_table, dict) else None
        if stored in DEPTH_LEVELS:
            ceiling = stored
    if DEPTH_LEVELS.index(value) > DEPTH_LEVELS.index(ceiling):
        raise ApiError(
            422,
            f"rationale.max_depth {value!r} is above your organization's "
            f"ceiling ({ceiling!r})",
            code="depth_above_ceiling",
            ceiling=ceiling,
        )


def finish_project_layer(
    state: PortalState,
    project: BoundProject,
    new_ctx: ProjectContext,
    old_hooks: Any,
    old_plans_dir: str,
) -> tuple[dict | None, str | None, str | None]:
    """Run the effects of a committed config save.

    Invalidates the project's cached context, then re-syncs the git hooks
    when ``[scan].hooks`` changed on an initialized local or linked project
    (never in production), and rewrites the ``plans_dir=`` line of
    ``portal.env`` when ``[plans].dir`` changed on an initialized local
    project (same gate; a linked project's line follows the platform).
    Call it after the commit.

    Parameters
    ----------
    state : PortalState
        The portal state.
    project : BoundProject
        The project whose layer was saved.
    new_ctx : ProjectContext
        The context built from the saved layers.
    old_hooks : Any
        ``scan_hooks`` of the config before the save.
    old_plans_dir : str
        ``plans.dir`` of the config before the save.

    Returns
    -------
    tuple of (dict or None, str or None, str or None)
        The hooks result, the hooks error message and the plans marker
        error message (``None`` when nothing was synced or it succeeded).
    """
    state.contexts.invalidate(project.id)

    hooks: dict | None = None
    hooks_error: str | None = None
    new_hooks = new_ctx.config.scan_hooks
    if (
        new_hooks != old_hooks
        and state.mode != "production"
        and project.initialized_at is not None
        and project.source in ("local", "platform")
        and project.root.is_dir()
    ):
        unsafe = _unsafe_reason(project.root, project.root / LEGACY_HELPER_RELPATH)
        try:
            if unsafe:
                raise HooksError(f"hooks not changed: {unsafe}")
            hooks = _hooks_dict(sync_hooks(project.root, resolve_hook_names(new_hooks)))
        except HooksError as exc:
            hooks_error = str(exc)
    plans_marker_error: str | None = None
    new_plans_dir = new_ctx.config.plans.dir
    if (
        new_plans_dir != old_plans_dir
        and state.mode != "production"
        and project.initialized_at is not None
        and project.source == "local"
        and project.root.is_dir()
    ):
        plans_marker_error = sync_plans_marker(project.root, new_plans_dir)
    return hooks, hooks_error, plans_marker_error


@projects_router.put("/{slug}/config")
def put_project_config(
    body: ConfigBody,
    request: Request,
    project: BoundProject = Depends(project_access(Action.PROJECT_CONFIGURE)),
    principal: Principal = Depends(current_user),
) -> dict:
    """Replace the project's config layer and / or set its secrets.

    Rule 1b allowlist; ``api_key`` / ``token`` in ``config`` is a ``422``
    that never echoes the value, and so is a ``github_token`` secret in
    production (``not_in_production``); a changed ``base_url`` / ``host`` clears
    that project's key for the provider (rule 3). A change to
    ``[scan].hooks`` on an initialized local project re-runs
    :func:`whygraph.hooks.sync_hooks` (never in production, where the
    config is saved and ``hooks`` is ``null``).

    A change to the layer's ``[search]`` table (plan 75 section 5.6) starts
    an embedding sync of this project when the resolved mode is
    ``semantic``, charged to the caller; when the mode is now ``keyword``
    it stops a running sync after its current batch (no vector is
    deleted). The org defaults route starts nothing.

    A *linked* project is configured on its platform: everything but
    ``[scan].hooks`` - and any secret at all - is ``403
    managed_on_platform`` (:data:`~whygraph.portal.policy.LINKED_PUT_ALLOWLIST`).
    """
    state = portal_state(request)
    _refuse_pat_in_production(state, body.secrets)
    if body.secrets is not None:
        _refuse_linked(project, "storing a key or token for this project")
    linked = project.source == "platform"
    old_hooks = project.ctx.config.scan_hooks
    old_plans_dir = project.ctx.config.plans.dir
    with get_session() as session:
        row = session.get(Project, project.id)
        if row is None:
            raise ApiError(404, f"project {project.slug!r} not found")
        search_changed = False
        if body.config is not None:
            old_search = load_layer(session, project.id, org_id=project.org_id).get(
                "search"
            )
            kept = checked_project_layer(
                session, state, project, body.config, linked=linked
            )
            search_changed = not linked and (kept.get("search") or {}) != (
                old_search or {}
            )
        if body.secrets is not None:
            _apply_secrets(session, body.secrets, project.id, org_id=project.org_id)
        try:
            new_ctx = build_project_context(session, row)
        except ConfigError as exc:
            raise ApiError(422, str(exc)) from exc
    hooks, hooks_error, plans_marker_error = finish_project_layer(
        state, project, new_ctx, old_hooks, old_plans_dir
    )
    if search_changed:
        # After the commit and the cache invalidation above: the sync reads
        # the saved config.
        if new_ctx.config.search.mode == "semantic":
            search_index.request_sync(
                state, project.id, reason=search_index.REASON_SAVE, user=principal
            )
        else:
            search_index.stop([project.id], wait=0)

    with get_session() as session:
        # A linked project's secrets stay null, as on GET (BUG-21).
        view = _config_view(session, project, new_ctx.key_scopes)
    view["hooks"] = hooks
    view["hooks_error"] = hooks_error
    view["plans_marker_error"] = plans_marker_error
    return view


def _checked_beta_skills(
    project: BoundProject, names: list[str] | None
) -> list[str] | None:
    """``InitBody.beta_skills``, deduplicated; ``None`` when not given.

    Raises
    ------
    ApiError
        ``403 managed_on_platform`` for a linked project; ``422`` for an
        unknown name.
    """
    if names is None:
        return None
    _refuse_linked(project, "switching beta skills")
    if any(name not in BETA_SKILLS for name in names):
        raise ApiError(
            422,
            f"agents.beta_skills must be a list of: {', '.join(BETA_SKILLS)}",
            keys=["agents.beta_skills"],
        )
    return list(dict.fromkeys(names))


def _save_beta_skills(
    session: Session, project: BoundProject, names: list[str]
) -> None:
    """Change ``[agents].beta_skills`` in the project layer, and nothing else."""
    layer = load_layer(session, project.id, org_id=project.org_id)
    layer["agents"] = {**(layer.get("agents") or {}), "beta_skills": names}
    save_layer(session, project.id, layer, org_id=project.org_id)


def _agent_actions(raw: dict[str, str]) -> dict[str, str]:
    """Map ``agent_actions`` keys (agent names or config files) to agent names."""
    by_file = {
        "/".join(t.relative_path): name
        for name, t in AGENT_TARGETS.items()
        if t.scope == "project"
    }
    out: dict[str, str] = {}
    for key, action in raw.items():
        name = by_file.get(key.strip("/"))
        if name is None:
            name = resolve_agent(key).name
        out[name] = action
    return out


def _retired_actions(
    project: BoundProject, names: list[str], actions: dict[str, str]
) -> tuple[list[str], dict[str, str]]:
    """Turn a retired agent (VS Code, Codex) into ``remove`` (plan 66 section 4.11).

    An explicit ``agent_actions[x] = "migrate"`` for a retired agent is
    ``422 agent_retired``. A retired name in ``agents`` becomes ``remove``
    (the SPA sends the configured or detected agents back). A retired
    agent the request does not name is removed when WhyGraph wrote its
    wiring: a ``ProjectAgent`` row, a manifest key ``<agent>/``, or a
    ``whygraph`` entry with this portal's URL shape for this project
    (:func:`whygraph.agents.entry_is_ours`). Any other ``whygraph`` entry
    is the user's and is kept.

    Returns
    -------
    tuple[list[str], dict[str, str]]
        The agents to set up (retired names dropped) and the actions.

    Raises
    ------
    ApiError
        ``422 agent_retired`` for an explicit ``migrate``.
    UnsafePathError
        When the manifest or a retired agent's config file is unsafe.
    """
    out = dict(actions)
    for name, action in actions.items():
        if action == "migrate" and AGENT_TARGETS[name].retired:
            raise ApiError(
                422,
                f"{name} is no longer supported by WhyGraph",
                code="agent_retired",
            )
    kept: list[str] = []
    for name in names:
        target = resolve_agent(name)
        if target.retired:
            out.setdefault(target.name, "remove")
        else:
            kept.append(name)
    retired = [t for n, t in AGENT_TARGETS.items() if t.retired and n not in out]
    if not retired:
        return kept, out
    root = project.root
    check_inside(root, root / assets_mod.MANIFEST_RELPATH)
    manifest = assets_mod.read_manifest(root)
    keys = manifest["files"] if manifest else {}
    with get_session() as session:
        rows = {
            a.agent
            for a in session.exec(
                select(ProjectAgent).where(ProjectAgent.project_id == project.id)
            ).all()
        }
    for target in retired:
        check_inside(root, config_path_for(target, root))
        if (
            target.name in rows
            or any(k.startswith(f"{target.name}/") for k in keys)
            or entry_is_ours(target, root, project.slug)
        ):
            out[target.name] = "remove"
    return kept, out


@projects_router.post("/{slug}/init")
def init_project(
    body: InitBody,
    request: Request,
    project: BoundProject = Depends(project_access(Action.PROJECT_SETUP)),
    principal: Principal = Depends(current_user),
) -> dict:
    """Initialize the repo: gitignore, hooks, agent MCP entries + assets, markers.

    Runs :func:`whygraph.project_setup.initialize_project` with the
    portal's :class:`~whygraph.agents.HttpMcp` and
    :class:`~whygraph.project_setup.PortalMarker`; hooks come from
    ``[scan].hooks``. The project DB is created
    or migrated (with a backup) first, under the project context.
    ``initialized_at`` is set only once the markers are written, i.e. no
    agent file awaits confirmation. ``dry_run`` returns the per-file plan
    and writes nothing; ``force`` is "Update agent files". ``409
    source_not_allowed`` for a local-mode GitHub clone of an older build.
    In production it is :func:`_init_production`.

    The call that sets ``initialized_at`` (the first, non-dry-run
    Initialize) also queues the project's first, structure-only scan (a
    linked project's ``--codegraph-only`` one) and returns its
    ``initial_run_id``; a runner refusal returns ``null`` with a
    ``scan_error`` code and never fails the Initialize. Dry runs and a
    re-Initialize ("Update agent files") queue nothing (``null``).
    """
    state = portal_state(request)
    if state.mode == "production":
        return _init_production(state, project, body, principal)
    if project.source not in allowed_sources(state.mode):
        raise ApiError(
            409,
            "GitHub projects are no longer supported in local mode - remove the project",
            code="source_not_allowed",
        )
    origins = _origins(state)
    if root_status(project.root) != "ok":
        raise ApiError(409, f"{project.root} is not available", code="root_missing")
    try:
        for name in body.agents:
            resolve_agent(name)
        actions = _agent_actions(body.agent_actions)
    except UnknownAgentError as exc:
        raise ApiError(422, str(exc)) from exc
    try:
        agents, actions = _retired_actions(project, body.agents, actions)
    except UnsafePathError as exc:
        raise unsafe_path_error(exc) from exc
    beta_skills = _checked_beta_skills(project, body.beta_skills)
    if project.source == "platform":
        installed_beta: Sequence[str] = ()  # /wg-describe needs a local database
    elif beta_skills is None:
        installed_beta = project.ctx.config.agents.beta_skills
    else:
        installed_beta = beta_skills
    checked_db_paths(project)

    try:
        if not body.dry_run and project.source != "platform":
            # A linked project has no local DB: a leftover one is ignored.
            state.migrations.ensure(project.ctx)
        result = initialize_project(
            project.root,
            agents=agents,
            hooks=project.ctx.config.scan_hooks,
            mcp=HttpMcp(slug=project.slug, port=origins.port, host=origins.agent_host),
            marker=PortalMarker(
                slug=project.slug,
                port=origins.port,
                plans_dir=None
                if project.source == "platform"
                else project.ctx.config.plans.dir,
            ),
            force=body.force,
            confirm_tracked=body.confirm_tracked,
            agent_actions=actions,
            dry_run=body.dry_run,
            contained=True,
            replace_codegraph=body.replace_codegraph,
            claude_hooks=True,
            cursor_hooks=True,
            acknowledge_upstream=body.acknowledge_upstream,
            beta_skills=installed_beta,
        )
    except UnsafePathError as exc:
        raise unsafe_path_error(exc) from exc
    except AgentRetired as exc:
        raise ApiError(422, str(exc), code="agent_retired") from exc
    except OSError as exc:
        raise ApiError(500, f"initialize failed: {exc}") from exc

    initialized = project.initialized_at is not None
    first = False
    if not result.dry_run:
        removed = {
            f.agent
            for f in result.agent_files
            if f.agent
            and actions.get(f.agent) == "remove"
            and f.status in ("write", "overwrite", "skip")
        }
        with get_session() as session:
            existing = {
                a.agent: a
                for a in session.exec(
                    select(ProjectAgent).where(ProjectAgent.project_id == project.id)
                ).all()
            }
            for agent in result.configured_agents:
                row = existing.get(agent)
                if row is None:
                    session.add(ProjectAgent(project_id=project.id, agent=agent))
                else:
                    row.configured_at = _now()
                    session.add(row)
            for agent in removed - set(result.configured_agents):
                if agent in existing:
                    session.delete(existing[agent])
            if result.marker_written:
                row = session.get(Project, project.id)
                if row is not None and row.initialized_at is None:
                    row.initialized_at = _now()
                    session.add(row)
                    first = True
                initialized = True
            if beta_skills is not None:
                _save_beta_skills(session, project, beta_skills)
        if beta_skills is not None:
            state.contexts.invalidate(project.id)
        # After the ProjectAgent commit, which the sync reads (plan 74): a
        # removed agent's file goes, the other agent's is synced (plan 83).
        dropped = removed - set(result.configured_agents)
        if dropped:
            instructions.remove_instructions(project.id, project.root, dropped)
        instructions.sync_instructions(state, project.id)

    response = _init_dict(result, project.root)
    response["initialized"] = initialized
    preview = (
        preview_import(project.root) if project.source == "local" else ImportPreview()
    )
    response["custom_db_paths"] = [p for p in preview.custom_db_paths if p["exists"]]
    # A linked project has no local DB; a leftover one from an earlier local
    # project over the same checkout is never opened (M2e section 4.8).
    response["ignored_db"] = (
        ".whygraph/whygraph.db"
        if project.source == "platform"
        and (project.root / ".whygraph" / "whygraph.db").is_file()
        else None
    )
    response.update(_first_scan(state, project, principal, first))
    return response


def _first_scan(
    state: PortalState, project: BoundProject, principal: Principal, first: bool
) -> dict:
    """``initial_run_id`` (and ``scan_error``) of an Initialize: the first one queues a scan.

    Only the call that set ``initialized_at`` asks the runner (M2f-3 plan
    decision 0.3 #9); the runner's first-run forcing makes it the
    structure-only ``initial`` run. Everything else answers ``null``.
    """
    if not first:
        return {"initial_run_id": None}
    run_id, scan_error = _queue_initial_run(
        partial(
            state.runner.request_scan,
            project,
            trigger="manual",
            analyze=False,
            principal=principal,
            may_spend=False,
        )
    )
    if scan_error is not None:
        return {"initial_run_id": None, "scan_error": scan_error}
    return {"initial_run_id": run_id}


def _init_production(
    state: PortalState, project: BoundProject, body: InitBody, principal: Principal
) -> dict:
    """Production's Initialize: re-run the import's (idempotent).

    Checked DB paths and the migration, then ``initialized_at`` (M2d-2 plan
    section 0.2 #12); no agent files, hooks or markers, so ``agents`` must
    be empty and ``beta_skills`` omitted (``422 not_in_production``).
    ``dry_run`` changes nothing.
    ``409 root_missing`` when the clone is gone.
    """
    if body.agents:
        raise ApiError(
            422,
            "production projects configure no agent files",
            code="not_in_production",
        )
    if body.beta_skills is not None:
        raise ApiError(
            422,
            "beta skills are only for local projects",
            code="not_in_production",
        )
    if project.source not in allowed_sources(state.mode):
        raise ApiError(
            409, "this project source is not supported here", code="source_not_allowed"
        )
    if root_status(project.root) != "ok":
        raise ApiError(409, f"{project.root} is not available", code="root_missing")
    first = False
    if not body.dry_run:
        try:
            production_initialize(state.migrations, project.ctx)
        except UnsafePathError as exc:
            raise unsafe_path_error(exc) from exc
        with get_session() as session:
            row = session.get(Project, project.id)
            if row is not None and row.initialized_at is None:
                row.initialized_at = _now()
                session.add(row)
                first = True
    return {
        "dry_run": body.dry_run,
        "gitignore_added": [],
        "hooks": None,
        "hooks_error": None,
        "agent_files": [],
        "asset_files": [],
        "configured_agents": [],
        "needs_confirmation": [],
        "refused": [],
        "marker_written": False,
        "overlay_warnings": [],
        "initialized": not body.dry_run or project.initialized_at is not None,
        "custom_db_paths": [],
        **_first_scan(state, project, principal, first),
    }


# ---- scans (portal/runner.py) ---------------------------------------------


@projects_router.post("/{slug}/scans", status_code=202)
async def post_scan(
    request: Request,
    project: BoundProject = Depends(project_access(Action.PROJECT_SCAN)),
    principal: Principal = Depends(current_user),
    body: ScanBody | None = Body(default=None),
) -> dict:
    """Queue (or coalesce into) a scan; returns the pending run's id.

    The project must be initialized (``409 not_initialized`` /
    ``unsafe_path``, :func:`~whygraph.portal.deps.require_initialized`):
    the route binds with :func:`project_access` and checks that itself
    (M2f-3 plan section 0.3 #6).

    A ``hook`` scan (the credential-less git-hook ``curl``) exists only in
    local mode: elsewhere it is a ``403 {"code": "hook_local_only"}``. A
    project whose source the mode no longer accepts is a ``409
    source_not_allowed``. On a production GitHub project the run is a sync
    that fetches first, then scans; one that lost its GitHub access is a
    ``409 github_access_lost``.

    The route's action is ``project.scan`` (the quick scan); a request
    that would describe commits - ``manual`` without ``analyze: false``,
    a body-less one, or ``describe`` - also needs ``project.scan_full``,
    checked by the runner under its lock (a first scan is structure-only,
    so it never is): ``403 forbidden`` with ``action: "project.scan_full"``.
    Such a request is also refused while an exhausted hard-stopped budget
    covers it (the caller's, the project's or the org's): ``403
    budget_exceeded`` with its ``scope`` (M2f-2 plan section 4.7). It
    carries the describe estimate the requester would see, stored on the
    run as ``summary.estimate`` (M2f-3 plan section 0.3 #10).

    On an **importing** project (production, GitHub, not initialized yet:
    its clone failed, was cancelled or never started) this is Retry: the
    import run is queued again (:func:`_retry_import`), whatever the body.
    """
    body = body or ScanBody()
    state = portal_state(request)
    if _importing(state, project):
        return {"run_id": await _retry_import(state, project, principal)}
    await require_initialized(state, project)
    if body.trigger == "hook" and state.mode != "local":
        raise ApiError(
            403, "hook scans exist only in local mode", code="hook_local_only"
        )
    may_spend = project_allowed(project.role, Action.PROJECT_SCAN_FULL)
    estimate = None
    if may_spend and resolve_analyze(
        body.trigger or "manual", body.analyze, project.source
    ):
        estimate = await anyio.to_thread.run_sync(
            _describe_estimate, state, project, body.scope
        )
    try:
        run_id = await state.runner.request_scan(
            project,
            trigger=body.trigger,
            analyze=body.analyze,
            principal=principal,
            may_spend=may_spend,
            estimate=estimate,
            scope=body.scope,
        )
    except ScanForbidden as exc:
        raise _scan_full_forbidden(project) from exc
    except ScanBudgetExceeded as exc:
        raise ApiError(403, str(exc), code="budget_exceeded", scope=exc.scope) from exc
    except RunnerUnavailable as exc:
        raise ApiError(501, str(exc), code="runner_unavailable") from exc
    except ProjectBusy as exc:
        raise ApiError(409, str(exc)) from exc
    except SourceNotAllowed as exc:
        raise ApiError(409, str(exc), code="source_not_allowed") from exc
    except ManagedOnPlatform as exc:
        # The same code as every other refusal of plan section 4.11, with
        # the same deep links: the describing happens on the platform.
        block = _link_of(project.id)
        links = link_block(block) if block is not None else {}
        raise ApiError(
            403,
            str(exc),
            code="managed_on_platform",
            manage_url=links.get("manage_url"),
            explorer_url=links.get("explorer_url"),
            chat_url=links.get("chat_url"),
        ) from exc
    except ProjectAccessLost as exc:
        raise ApiError(
            409, str(exc), code="github_access_lost", reason=exc.reason
        ) from exc
    except OrgSuspended as exc:
        raise org_suspended_error() from exc
    except ProjectGone as exc:
        # Soft-deleted since the binding: the org never learns it exists.
        raise ApiError(404, f"project {project.slug!r} not found") from exc
    return {"run_id": run_id}


def _importing(state: PortalState, project: BoundProject) -> bool:
    """Whether the project is a production import still waiting for its clone."""
    return (
        state.mode == "production"
        and project.source == "github"
        and project.initialized_at is None
    )


async def _retry_import(
    state: PortalState, project: BoundProject, principal: Principal
) -> int:
    """Queue an importing project's import run again (Retry, M2f-3 plan section 4.8).

    A Retry is a clone, so it counts against the org's import throttle like
    the first attempt (``429 throttled``). It first mints the installation
    token once (:meth:`~whygraph.portal.runner.ScanRunner.check_access`),
    so an import whose mint was refused is cleared once GitHub mints again
    instead of answering ``409 github_access_lost`` forever.
    """
    retry_after = state.import_org.hit(project.org_id)
    if retry_after is not None:
        raise ApiError(
            429,
            "too many imports; try again later",
            code="throttled",
            headers={"Retry-After": str(retry_after)},
        )
    try:
        await anyio.to_thread.run_sync(state.runner.check_access, project.id)
    except GitHubUnavailable:
        pass  # the run's own mint reports it
    try:
        return await state.runner.request_import(project.id, principal=principal)
    except RunnerUnavailable as exc:
        raise ApiError(501, str(exc), code="runner_unavailable") from exc
    except ProjectBusy as exc:
        raise ApiError(409, str(exc)) from exc
    except SourceNotAllowed as exc:
        raise ApiError(409, str(exc), code="source_not_allowed") from exc
    except ProjectAccessLost as exc:
        raise ApiError(
            409, str(exc), code="github_access_lost", reason=exc.reason
        ) from exc
    except OrgSuspended as exc:
        raise org_suspended_error() from exc
    except ProjectGone as exc:
        raise ApiError(404, f"project {project.slug!r} not found") from exc


def _scan_full_forbidden(project: BoundProject) -> ApiError:
    """The ``403`` for a full (LLM-spending) run the caller's role cannot start or cancel."""
    action = Action.PROJECT_SCAN_FULL
    return ApiError(
        403,
        f"your role on this project ({project.role}) cannot {action}",
        code="forbidden",
        action=str(action),
    )


def _describe_estimate(
    state: PortalState, project: BoundProject, scope: str | None = None
) -> dict | None:
    """The compact describe estimate a full run stores (blocking; ``None`` on failure).

    For ``scope="core"`` it is the core figure (``"core_commits"``: its
    ``commits_only`` figure), and ``None`` while no core pass has
    completed - never the all figure.
    """
    try:
        with use_project(project.ctx):
            body = _scan_estimate(
                project.ctx.config,
                root=project.ctx.root,
                overrides=state.prices.for_org(project.org_id),
            )
    except Exception:  # best-effort: an estimate never blocks a scan
        _log.warning(
            "could not estimate the describe cost of project %s",
            project.slug,
            exc_info=True,
        )
        return None
    if scope in ("core", "core_commits"):
        body = body.get("core")
        if body is None:
            return None
        if scope == "core_commits":
            body = body["commits_only"]
    return compact_estimate(body, _missing_key(project.ctx.config, ("analyze",)))


SCAN_PAGE_SIZE = 50
"""The default number of runs ``GET .../scans`` returns."""

SCAN_PAGE_MAX = 100
"""The most runs one ``GET .../scans`` page may return (``limit``)."""

SCAN_TYPES: tuple[str, ...] = ("full", "quick", "sync")
"""The ``type`` filter's buckets of ``GET .../scans`` (M2f-3 plan section 4.11)."""

_SCAN_QUERY_MAX = 400
"""The longest query value ``GET .../scans`` reads."""


def _bad_filter(message: str) -> ApiError:
    return ApiError(422, message, code="bad_filter")


def _query_value(raw: str | None, name: str) -> str | None:
    """A query value, refused (``422 bad_filter``) when absurdly long."""
    if raw is not None and len(raw) > _SCAN_QUERY_MAX:
        raise _bad_filter(f"{name} is too long")
    return raw


def _list_filter(raw: str | None, allowed: tuple[str, ...], name: str) -> list[str]:
    """Parse a comma list whose every item is one of ``allowed`` (``422 bad_filter``)."""
    raw = _query_value(raw, name)
    values = [v.strip() for v in (raw or "").split(",") if v.strip()]
    if any(v not in allowed for v in values):
        raise _bad_filter(f"{name} is a comma list of {', '.join(allowed)}")
    return values


def _positive_int(raw: str) -> int | None:
    """``raw`` as a positive integer, or ``None``."""
    raw = raw.strip()
    # isascii: str.isdigit() also accepts "²", which int() rejects.
    if not (raw.isascii() and raw.isdigit()) or len(raw) > 18:
        return None
    value = int(raw)
    return value if value >= 1 else None


def _summary_scanned() -> Any:
    """SQL: whether a run's ``summary`` says the sync went on to scan.

    ``pg_input_is_valid`` keeps a row whose ``summary`` is not JSON from
    failing the query (it then counts as not scanned).
    """
    summary = col(ScanRun.summary)
    return case(
        (
            func.pg_input_is_valid(summary, "jsonb"),
            cast(summary, JSONB).contains({"scanned": True}),
        ),
        else_=false(),
    )


def _type_condition(kind: str) -> Any:
    """SQL for one ``type`` bucket (M2f-3 plan section 4.11).

    ``full`` describes commits; ``sync`` is a sync that only fetched (not
    ``analyze``, no ``summary.scanned``); ``quick`` is every other
    structure-only run, a sync that went on to scan included.
    """
    analyze = col(ScanRun.analyze)
    if kind == "full":
        return analyze.is_(True)
    sync_only = and_(col(ScanRun.kind) == "sync", not_(_summary_scanned()))
    if kind == "sync":
        return and_(analyze.is_(False), sync_only)
    return and_(analyze.is_(False), not_(sync_only))


def _load_summary(raw: str | None) -> Any:
    """A run's ``summary`` decoded, or ``None`` (absent or not JSON)."""
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _summary_cost(summary: Any, key: str) -> float | None:
    """``summary[key].cost_usd`` when it is a number, else ``None``."""
    block = summary.get(key) if isinstance(summary, dict) else None
    value = block.get("cost_usd") if isinstance(block, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _run_people(
    session: Session,
    runs: list[ScanRun],
    *,
    production: bool,
    org_id: int | None = None,
    mask_deleted: bool = True,
) -> dict[int, dict]:
    """``{users.id: {uid, label}}`` for a page's requesters and cancellers.

    With ``org_id`` (an org's own scan history) a platform administrator
    who is not a member of that org is labelled ``"Platform administrator
    (name)"`` (plan 59 D53); a deleted user stays ``[Deleted User]``.
    ``mask_deleted=False`` (the admin panel) shows plain real names.
    """
    ids = {
        user_id
        for run in runs
        for user_id in (run.requested_by, run.cancelled_by)
        if user_id is not None
    }
    if not ids:
        return {}
    users = session.exec(select(User).where(col(User.id).in_(ids))).all()
    members: set[int] = set()
    if org_id is not None and production:
        members = set(
            session.exec(
                select(Membership.user_id).where(
                    Membership.org_id == org_id, col(Membership.user_id).in_(ids)
                )
            ).all()
        )

    def label(user: User) -> str:
        if not mask_deleted:
            name, login = user.display_name, user.github_login
            return f"{name} (@{login})" if production and login else name
        if (
            org_id is not None
            and production
            and user.is_instance_admin
            and user.deleted_at is None
            and user.id not in members
        ):
            return f"Platform administrator ({user.display_name})"
        return actor_label(user, production=production)  # type: ignore[arg-type]

    return {
        user.id: {"uid": user.uid, "label": label(user)}
        for user in users
        if user.id is not None
    }


def _run_dict(run: ScanRun, people: dict[int, dict], *, show_cost: bool) -> dict:
    """A run as the scan routes return it (M2f-3 plan section 4.11).

    ``requested_by`` / ``cancelled_by`` are ``{uid, label}`` (``None``:
    System). Without ``show_cost`` (the caller lacks ``project.usage``,
    decision R1) the ``cost_usd`` / ``estimate_usd`` keys are left out and
    :data:`~whygraph.portal.runner.COST_SUMMARY_KEYS` are dropped from the
    ``summary``.
    """
    summary = _load_summary(run.summary)
    body: dict[str, Any] = {
        "id": run.id,
        "kind": run.kind,
        "trigger": run.trigger,
        "analyze": run.analyze,
        "status": run.status,
        "queued_at": run.queued_at,
        "started_at": run.started_at,
        "finished_at": run.finished_at,
        "requested_by": (
            None if run.requested_by is None else people.get(run.requested_by)
        ),
        "cancelled_by": (
            None if run.cancelled_by is None else people.get(run.cancelled_by)
        ),
        "summary": summary,
    }
    if show_cost:
        body["cost_usd"] = _summary_cost(summary, "usage")
        body["estimate_usd"] = _summary_cost(summary, "estimate")
    elif isinstance(summary, dict):
        body["summary"] = {
            k: v for k, v in summary.items() if k not in COST_SUMMARY_KEYS
        }
    return body


@projects_router.get("/{slug}/scans")
def list_scans(
    request: Request,
    project: BoundProject = Depends(project_access(Action.PROJECT_READ)),
    before: str | None = None,
    limit: str | None = None,
    status: str | None = None,
    trigger: str | None = None,
    type: str | None = None,  # noqa: A002 -- the query parameter's name
    requester: str | None = None,
) -> dict:
    """The project's scan / sync runs, newest first, a page at a time.

    Parameters
    ----------
    before : str, optional
        A run id: only older runs (the previous page's ``next``); ``422
        bad_cursor`` unless a positive integer.
    limit : str, optional
        The page size, 1 to :data:`SCAN_PAGE_MAX` (default
        :data:`SCAN_PAGE_SIZE`).
    status, trigger : str, optional
        Comma lists of :data:`~whygraph.portal.models.SCAN_STATUSES` /
        :data:`~whygraph.portal.models.SCAN_TRIGGERS`.
    type : str, optional
        One of :data:`SCAN_TYPES` (see :func:`_type_condition`).
    requester : str, optional
        A user's ``uid``, or ``system`` for runs nobody requested.

    Returns
    -------
    dict
        ``{runs: [Run], next}``: ``next`` is the ``before`` of the next
        page, ``null`` on the last one. A filter outside its values is a
        ``422 bad_filter``. Reads only the portal DB, so it answers for a
        project that is not initialized.
    """
    conditions: list[Any] = [col(ScanRun.project_id) == project.id]
    if _query_value(before, "before") is not None:
        cursor = _positive_int(before)  # type: ignore[arg-type]
        if cursor is None:
            raise ApiError(
                422, "before is not a cursor of this listing", code="bad_cursor"
            )
        conditions.append(col(ScanRun.id) < cursor)
    size = SCAN_PAGE_SIZE
    if _query_value(limit, "limit") is not None:
        parsed = _positive_int(limit)  # type: ignore[arg-type]
        if parsed is None or parsed > SCAN_PAGE_MAX:
            raise _bad_filter(f"limit is a number from 1 to {SCAN_PAGE_MAX}")
        size = parsed
    statuses = _list_filter(status, SCAN_STATUSES, "status")
    if statuses:
        conditions.append(col(ScanRun.status).in_(statuses))
    triggers = _list_filter(trigger, SCAN_TRIGGERS, "trigger")
    if triggers:
        conditions.append(col(ScanRun.trigger).in_(triggers))
    kind = _query_value(type, "type")
    if kind:
        if kind not in SCAN_TYPES:
            raise _bad_filter(f"type is one of {', '.join(SCAN_TYPES)}")
        conditions.append(_type_condition(kind))
    production = portal_state(request).mode == "production"
    with get_session() as session:
        who = _query_value(requester, "requester")
        if who == "system":
            conditions.append(col(ScanRun.requested_by).is_(None))
        elif who:
            found = session.exec(select(User.id).where(User.uid == who)).first()
            conditions.append(
                false() if found is None else col(ScanRun.requested_by) == found
            )
        rows = list(
            session.exec(
                select(ScanRun)
                .where(*conditions)
                .order_by(col(ScanRun.id).desc())
                .limit(size + 1)
            ).all()
        )
        page = rows[:size]
        people = _run_people(
            session, page, production=production, org_id=project.org_id
        )
        show_cost = project_allowed(project.role, Action.PROJECT_USAGE)
        return {
            "runs": [_run_dict(r, people, show_cost=show_cost) for r in page],
            "next": page[-1].id if len(rows) > size else None,
        }


@projects_router.get("/{slug}/scans/{run_id}")
def get_scan(
    run_id: int,
    request: Request,
    project: BoundProject = Depends(project_access(Action.PROJECT_READ)),
) -> dict:
    """One run of the project, shaped as in :func:`list_scans`.

    ``404`` for an unknown run or another project's.
    """
    production = portal_state(request).mode == "production"
    with get_session() as session:
        run = session.exec(
            select(ScanRun).where(
                ScanRun.id == run_id, ScanRun.project_id == project.id
            )
        ).first()
        if run is None:
            raise ApiError(404, f"run {run_id} not found")
        people = _run_people(
            session, [run], production=production, org_id=project.org_id
        )
        return _run_dict(
            run,
            people,
            show_cost=project_allowed(project.role, Action.PROJECT_USAGE),
        )


def _stream_access(
    request: Request, project: BoundProject
) -> Callable[[], bool] | None:
    """The re-check an open scan-event stream runs (production), or ``None``.

    Built from the request's own session cookie and org, so each call
    re-runs :func:`~whygraph.portal.sessions.lookup` (sign-out, expiry,
    disabling) and :func:`load_org_access` (removal, demotion of an
    instance admin) - each in its own database session - re-reads the
    caller's project role (:func:`~whygraph.portal.deps.project_role_for`:
    a removed grant, a project made Restricted, a demotion under the
    default ``none``) and requires ``PROJECT_READ`` on ``project`` through
    :func:`~whygraph.portal.authz.authorize`. Local mode has one user and
    never re-checks.
    """
    if portal_state(request).mode != "production":
        return None
    tokens = sessions.session_cookies(request.headers.getlist("cookie"))
    token = tokens[0] if len(tokens) == 1 else ""
    org_slug = request.scope.get("state", {}).get("org_slug")

    def still_allowed() -> bool:
        row = sessions.lookup(token)
        if row is None or org_slug is None:
            return False
        access = load_org_access(
            row.user_id, org_slug, instance_admin=row.is_instance_admin
        )
        if access is None:
            return False
        with get_session() as db:
            role = project_role_for(db, access, project.id)
        try:
            authorize(access, Action.PROJECT_READ, project, project_role=role)
        except ApiError:
            return False
        return True

    return still_allowed


@projects_router.get("/{slug}/scans/{run_id}/events")
async def scan_events(
    run_id: int,
    request: Request,
    project: BoundProject = Depends(project_access(Action.PROJECT_READ)),
) -> Any:
    """SSE: replay a run's events file, then follow it until the run ends.

    Each frame's ``id:`` is the byte offset after it; a reconnect sends it
    back as ``Last-Event-ID`` and the replay resumes there. The terminal
    ``end`` frame's ``summary`` carries no cost for a caller without
    ``project.usage`` (decision R1).
    """
    state = portal_state(request)
    assert state.shutdown_event is not None
    last = request.headers.get("last-event-id", "").strip()
    # isascii: str.isdigit() also accepts "²", which int() rejects.
    offset = int(last) if last.isascii() and last.isdigit() else 0
    try:
        return await state.runner.events(
            project,
            run_id,
            shutdown=state.shutdown_event,
            offset=offset,
            still_allowed=_stream_access(request, project),
            hide_cost=not project_allowed(project.role, Action.PROJECT_USAGE),
        )
    except RunNotFound as exc:
        raise ApiError(404, f"run {run_id} not found") from exc
    except RunnerUnavailable as exc:
        raise ApiError(501, str(exc)) from exc


@projects_router.post("/{slug}/scans/{run_id}/cancel")
async def cancel_scan(
    run_id: int,
    request: Request,
    response: Response,
    project: BoundProject = Depends(project_access(Action.PROJECT_SCAN)),
    principal: Principal = Depends(current_user),
) -> dict:
    """Cancel a queued (``200``) or running (``202``) scan / sync run.

    A running run ends ``cancelled`` once its child exits (SIGTERM, then
    SIGKILL after 10 s); its event stream closes with that status. ``404``
    for an unknown run or another project's, ``409`` for a finished one.
    Cancelling a full (LLM-spending) run needs ``project.scan_full``, the
    action that would start one - decided by the runner under its lock, so
    a full request merged into a queued run counts (``403 forbidden``).
    The caller is recorded as the run's ``cancelled_by``.
    """
    try:
        was = await portal_state(request).runner.cancel(
            project.id,
            run_id,
            may_cancel_full=project_allowed(project.role, Action.PROJECT_SCAN_FULL),
            by=principal.user_id,
        )
    except ScanForbidden as exc:
        raise _scan_full_forbidden(project) from exc
    except RunNotFound as exc:
        raise ApiError(404, f"run {run_id} not found") from exc
    except RunFinished as exc:
        raise ApiError(409, str(exc)) from exc
    except RunnerUnavailable as exc:
        raise ApiError(501, str(exc)) from exc
    if was == "running":
        response.status_code = 202
    return {"run_id": run_id, "was": was}


@projects_router.get("/{slug}/scans/{run_id}/log")
def scan_log(
    run_id: int, project: BoundProject = Depends(project_access(Action.PROJECT_READ))
) -> dict:
    """The tail of a run's log: ``{run_id, text, size, truncated}``.

    At most the last 64 KiB (:data:`~whygraph.portal.runner.LOG_TAIL_BYTES`),
    starting at a line boundary when cut; already redacted at write time.
    ``404`` for an unknown run or another project's.
    """
    try:
        return log_tail(project.id, run_id)
    except RunNotFound as exc:
        raise ApiError(404, f"run {run_id} not found") from exc


def _codegraph_host(request: Request):
    """The app's CodeGraph host, or ``404 not_found`` (production, degraded, none)."""
    host = portal_state(request).codegraph_host
    if host is None:
        raise ApiError(404, "CodeGraph is not hosted by this portal", code="not_found")
    return host


@projects_router.get("/{slug}/codegraph/log")
def codegraph_log(
    request: Request,
    project: BoundProject = Depends(project_access(Action.PROJECT_READ)),
) -> dict:
    """The tail of the shared CodeGraph log: ``{text, size, truncated}``.

    At most the last 64 KiB, starting at a line boundary when cut, redacted
    at read time (the file itself is not). ``404 not_found`` when there is
    no log yet or the portal does not host CodeGraph (production).
    """
    tail = _codegraph_host(request).log_tail()
    if tail is None:
        raise ApiError(404, "no CodeGraph log yet", code="not_found")
    return tail


@projects_router.post("/{slug}/codegraph/restart")
async def codegraph_restart(
    request: Request,
    project: BoundProject = Depends(project_access(Action.PROJECT_SCAN)),
) -> dict:
    """Restart the **shared** CodeGraph server (every project's calls retry).

    Clears this project's sync-failure window; never kills an in-flight
    index refresh. ``{"was": <server.state before>, "shared": true}``;
    ``409 busy`` while another restart is in progress.
    """
    host = _codegraph_host(request)
    try:
        was = await host.restart(project.id)
    except HostBusy as exc:
        raise ApiError(409, "CodeGraph is already restarting", code="busy") from exc
    return {"was": was, "shared": True}


@projects_router.get("/{slug}/scan-estimate")
def get_scan_estimate(
    request: Request,
    project: BoundProject = Depends(project_db_access(Action.PROJECT_READ)),
) -> dict:
    """First-scan cost guard: what describing the waiting commits would cost.

    ``commits`` is an upper bound; ``missing_key`` names the analyze
    provider when it has no key (*Describe now* is then disabled).

    Refused for a linked project (``403 managed_on_platform``): its scans
    never describe anything - the platform pays for and owns the LLM work.

    A caller without ``project.usage`` gets ``cost: null``, ``tokens:
    null`` and ``cost_hidden: true`` (tokens times a public price table
    give the cost back); the commit counts, the model and ``missing_key``
    stay (M2f-3 plan section 0.3 #46); ``core`` is nulled the same way.

    ``core`` (the core-commit figure) is ``null`` until a core pass has
    completed; ``core.stale`` is true when ``HEAD`` moved since that pass,
    ``core.commits_only`` is the figure without the core bulk pairs
    (Describe core with *Also describe large commits file by file*
    unticked), and ``core_progress`` is ``{done, total}`` while a first
    pass runs.
    """
    _refuse_linked(project, "estimating this project's describe cost")
    overrides = portal_state(request).prices.for_org(project.org_id)
    body = _scan_estimate(
        project.ctx.config, root=project.ctx.root, overrides=overrides
    )
    body["missing_key"] = _missing_key(project.ctx.config, ("analyze",))
    core = body.get("core")
    if core is not None:
        core["stale"] = project.last_scanned_head != core.pop("completed_head", None)
    if not project_allowed(project.role, Action.PROJECT_USAGE):
        body.update(cost=None, tokens=None, cost_hidden=True)
        if core is not None:
            core.update(cost=None, tokens=None)
            core["commits_only"].update(cost=None, tokens=None)
    return body


@projects_router.get("/{slug}/areas/suggest")
def suggest_project_areas(
    project: BoundProject = Depends(
        project_db_access(Action.PROJECT_CONFIGURE, guard=linked_guard("Areas"))
    ),
) -> dict:
    """Propose areas from the project's recent commit history (nothing is saved).

    Returns ``{"suggestions": [{name, paths, labels, description}]}``; each
    entry is valid for ``[areas.<name>]``. Refused for a linked project
    (``403 managed_on_platform``): it has no local history to read.
    """
    from whygraph.chat.areas import suggest_areas
    from whygraph.db import get_session as project_session

    with project_session() as session:
        return {"suggestions": suggest_areas(session)}


__all__ = [
    "linked_guard",
    "portal_local_router",
    "portal_router",
    "projects_router",
    "public_router",
]
