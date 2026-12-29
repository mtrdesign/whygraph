"""The portal FastAPI application: :func:`create_portal_app`.

Composition (plan section 4.5.1)::

    PortalGuard (pure ASGI)       Host / Origin / Sec-Fetch-Site / X-WhyGraph-Client,
                                  and the principal, resolved once per request
    /api/portal/*                 management (portal/routes.py)
    /api/auth/*, /api/account*,   production identity, org creation and admin
    /api/orgs, /api/admin/*       (portal/auth_routes.py; 404 in local mode)
    /api/github/*                 the GitHub App's authorize / callback / listings
                                  (portal/github_app_routes.py; 404 in local mode)
    /api/org, /api/org/transfer,  an owner's org settings, ownership transfer,
    /api/org/audit*               audit log and deletion (portal/org_routes.py;
                                  404 in local mode)
    /api/budgets*, /api/prices,   monthly budgets and price overrides
    /api/projects/{slug}/budget   (portal/budget_routes.py; the member routes are
                                  production-only, M2f-2)
    /api/usage*,                  the usage ledger's reads and CSV
    /api/projects/{slug}/usage    (portal/usage_routes.py; /api/usage/me* is
                                  production-only)
    /api/projects/{slug}/overview the project Overview (portal/overview_routes.py)
    .../keys/{provider}/test,     the key tests (portal/key_routes.py; the
    .../github-token/test         GitHub token test is local-only)
    /api/projects/*               management; each route names its action through
                                  org_access / project_access / project_db_access
    /api/projects/{slug}/...      serve.routes.router (project.read),
                                  serve.routes.generate_router (POST /node/rationale,
                                  project.chat) + serve.chat.router (/chat,
                                  project.chat), via project_db_access
    /mcp/{slug}                   per-project MCP dispatcher (portal/mcp_mount.py)
    /mcp/{slug}/code              CodeGraph's own tools from the one shared
                                  `codegraph serve --mcp` child, per project
                                  (portal/codegraph_host.py; local mode only)
    /mcp/{slug}/agent             the agent endpoint: Chat's read-only tools for
                                  an outside agent with an agent token
                                  (portal/agent_endpoint.py; production only)
    POST /github/webhook          the GitHub App's webhook, base host, outside /api
                                  (portal/webhook.py; 404 in local mode)
    /api/*, /mcp/* not matched    404 {"error"} - never the SPA's index.html
    GET /.well-known/*            404 {"error": "not found"} - no OAuth metadata
    everything else               the SPA (serve.app._mount_static)

The lifespan waits for the portal database (an unreachable one raises
:class:`~whygraph.portal.db.PortalDatabaseUnreachable`, and the CLI exits 3
so the restart policy retries), takes the "one portal per database"
advisory lock, migrates the portal DB and seeds the usage ledger's spend
book, org prices and budgets (M2f-2) - a held lock or a failure in those steps
leaves a *degraded* app whose ``GET /api/portal/state`` reports
``{"error"}`` and whose other ``/api`` routes answer ``503`` - writes the
``settings`` row at first start and refuses to start when
``WHYGRAPH_MODE`` contradicts it, seeds local mode's built-in org, builds
the :class:`~whygraph.portal.security.PortalOrigins`, marks runs left
``running`` by a previous process ``interrupted``, follows a port change
into the managed repos (:mod:`whygraph.portal.port_change`), starts the
usage writer (after production's audit writer), the runner, the daily
ledger and agent-call counter prunes, the agent-call flush watcher and
this app's own MCP session managers and the lock's liveness check (a lost
lock shuts the portal down), starts local mode's shared CodeGraph child
(:class:`~whygraph.portal.codegraph_host.CodeGraphHost`, pre-warmed), and
turns strict project-context mode on. On exit it sets the shutdown event
(open streams end), stops the CodeGraph child, then the runner, flushes
the agent-call counters, turns
strict mode off again and releases the lock - on every path, including a
failed start.

Production mode (``WHYGRAPH_MODE=production``, M2c) validates its
environment at every start (``WHYGRAPH_BASE_URL``, no shared folders,
``WHYGRAPH_TRUSTED_PROXIES``) before anything commits, never seeds a built-in
org, installs :class:`~whygraph.portal.deps.TokenIdentity` (sessions, plus
bearer connection tokens on ``/api/v1``), logs a one-time bootstrap secret
while no instance admin exists, sweeps expired connection tokens at start and
hourly (:func:`whygraph.portal.connections.sweep`), and serves without shared
folders, port reconcile or MCP session manager (plan section 4.2).

The portal is **one process**: the runner, migration lock and caches are
in-process, so it must never run with several workers.
"""

from __future__ import annotations

import logging
import os
import secrets
import time
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial
from pathlib import Path
from typing import AsyncIterator

import anyio
import anyio.to_thread
import uvicorn
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlmodel import col, select

from whygraph.agents import DEFAULT_PORTAL_PORT
from whygraph.core.context import set_strict
from whygraph.core.mounts import mount_fstype
from whygraph.core.usage import UsageBlocked
from whygraph.mcp.errors import WhyGraphError
from whygraph.mcp.evidence import stop_all_describes
from whygraph.serve.app import _mount_static
from whygraph.serve.chat import router as chat_router
from whygraph.serve.chat import stop_all_turns
from whygraph.serve.errors import whygraph_error_handler
from whygraph.serve.routes import generate_router
from whygraph.serve.routes import router as data_router
from whygraph.services.codegraph import configure_lock_dir
from whygraph.services.codegraph.writer_lock import portal_lock_dir
from . import (
    agent_calls,
    agent_tokens,
    audit_store,
    budgets,
    connections,
    instance_settings,
    storage,
    updates,
    usage_store,
)
from . import db as portal_db
from .access_routes import access_router
from .admin_stats import admin_stats_router
from .agent_endpoint import AgentEndpointDispatcher, build_agent_server
from .agent_endpoint_routes import agent_endpoint_router
from .agent_hook_routes import agent_hooks_router
from .audit import clear_writer, set_writer
from .auth_routes import auth_router
from .budget_routes import budget_member_router, budget_router
from .connect_routes import connect_router
from .authz import Action
from .describe_routes import describe_router
from .deps import (
    ApiError,
    IdentityResolver,
    PortalState,
    TokenIdentity,
    current_user,
    project_db_access,
    require_local,
)
from .github_app import GitHubApp, load_github_app_config
from .github_app_routes import github_app_router
from .github_auth import GitHubOAuth, load_github_config
from .hosts import (
    BASE_URL_ENV,
    TRUSTED_PROXIES_ENV,
    BaseUrl,
    parse_trusted_proxies,
    self_check,
)
from .codegraph_host import CodeGraphDispatcher, CodeGraphHost, build_codegraph_server
from .linked import refresh_links
from .mcp_mount import McpDispatcher, build_session_manager
from .key_routes import key_local_router, key_router
from .member_routes import members_router
from .migrate import MIGRATION_LOCK
from .models import ScanRun, Setting, User
from .org_routes import org_router
from .orgs import ensure_builtin_org
from .onboarding_routes import onboarding_router, welcome_router
from .depth_profile_routes import depth_profile_router
from .overview_routes import overview_router
from .notes_routes import notes_read_router, notes_write_router
from .plans_routes import plans_read_router
from .instructions_routes import instructions_router
from .purpose_routes import purpose_read_router, purpose_write_router
from .search_routes import search_read_router, search_write_router
from .transfer_routes import transfer_router
from .platform_routes import platform_router
from .port_change import reconcile_port
from .repos import SHARED_FOLDERS_ENV, parse_shared_folders
from .routes import (
    linked_guard,
    portal_local_router,
    portal_router,
    projects_router,
    public_router,
)
from .runner import FORGE_PRUNE_EVERY_SEC, ScanRunner, prune_forge_runs
from .area_suggest_routes import area_suggest_router
from .suggest_routes import suggest_read_router, suggest_write_router
from .security import (
    DEV_ORIGINS_ENV,
    PortalGuard,
    PortalOrigins,
    build_origins,
    build_production_origins,
)
from .usage_routes import usage_me_router, usage_router
from .v1_routes import v1_router
from .webhook import webhook_router

_log = logging.getLogger(__name__)

MODE_ENV = "WHYGRAPH_MODE"
"""Mode requested at first start (``local`` or ``production``); later only compared."""

SUPPORTED_MODES: tuple[str, ...] = ("local", "production")
"""Modes this release can run."""

CONNECTION_SWEEP_EVERY_SEC = 60 * 60
STORAGE_FIRST_DELAY_SEC = 5 * 60
STORAGE_SAMPLE_SEC = 6 * 3600
"""How often production sweeps expired connection tokens (also once at start)."""

AUDIT_PRUNE_EVERY_SEC = 24 * 60 * 60
"""How often production deletes audit rows past their retention (also at start)."""

USAGE_PRUNE_EVERY_SEC = 24 * 60 * 60
"""How often the usage ledger is pruned past its retention (also at start; both modes)."""

LINK_REFRESH_POLL_SEC = 2.0
"""How often local mode drains the link-status refresh queue
(:class:`~whygraph.portal.linked.LinkRefresh`). There is no status *loop*: the
pass at start is the only unprompted one, and the queue stays empty unless a
``GET /api/projects`` found a stale link (M2e plan section 4.11)."""

_ALL_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]


class PortalStartupError(RuntimeError):
    """The portal refuses to start (e.g. a ``WHYGRAPH_MODE`` mismatch)."""


class PortalServer(uvicorn.Server):
    """uvicorn server that ends the portal's open streams as soon as shutdown begins.

    uvicorn waits up to ``timeout_graceful_shutdown`` for open connections
    **before** it runs the lifespan shutdown, and an events stream (SSE)
    only ends when the lifespan's shutdown event is set - so without this,
    every open stream held a stop for the whole timeout and was then cut
    without its ``event: shutdown`` frame. :meth:`shutdown` sets the event
    first (signal or ``should_exit`` alike), so streams send the frame and
    close, and the graceful wait returns promptly.

    Parameters
    ----------
    config : uvicorn.Config
        The server config (its app is ``portal_app``).
    portal_app : FastAPI
        The app from :func:`create_portal_app`, whose
        ``state.portal.shutdown_event`` is set.
    """

    def __init__(self, config: uvicorn.Config, portal_app: FastAPI) -> None:
        super().__init__(config)
        self._portal_app = portal_app
        state: PortalState | None = getattr(portal_app.state, "portal", None)
        if state is not None:
            state.server = self  # a lost instance lock sets our should_exit

    async def shutdown(self, sockets=None) -> None:  # noqa: ANN001 -- uvicorn's signature
        """Set the portal's shutdown event, stop chat turns and describes, then shut down.

        Chat turns run on daemon worker threads; stopping them aborts their
        provider streams so they persist "Stopped." within the grace period.
        Lazy describes and card completions stop pulling work and write
        nothing more.
        """
        state: PortalState | None = getattr(self._portal_app.state, "portal", None)
        if state is not None and state.shutdown_event is not None:
            state.shutdown_event.set()
        stop_all_turns()
        # Before the lifespan stops the usage writer, so a describe that
        # finishes meanwhile is still metered.
        stop_all_describes()
        await super().shutdown(sockets=sockets)


def create_portal_app(
    data_dir: Path | None = None,
    *,
    port: int = DEFAULT_PORTAL_PORT,
    runner: ScanRunner | None = None,
    instance_lock: bool = True,
    identity: IdentityResolver | None = None,
) -> FastAPI:
    """Build the portal application.

    Parameters
    ----------
    data_dir : Path, optional
        The portal data directory. When given it is exported as
        ``WHYGRAPH_DATA`` for the process (the portal DB, secrets and
        clones all live there); otherwise ``$WHYGRAPH_DATA`` or the
        default applies.
    port : int
        The port the portal is published on; it builds the allowed
        ``Host`` / ``Origin`` values and the agent MCP URLs.
    runner : ScanRunner, optional
        The scan runner; a fresh :class:`ScanRunner` by default.
    instance_lock : bool
        Take the "one portal per database" advisory lock at start (the
        default, and what the CLI always uses). ``False`` is a test hook
        for apps that deliberately share one database; it is a factory
        parameter, not configuration, so no deployment can switch it off.
    identity : IdentityResolver, optional
        Who a request acts as and which organization it addresses; local
        mode's :class:`~whygraph.portal.deps.LocalIdentity` by default (what
        the CLI always uses). Like ``instance_lock``, a test hook: tests
        pass a header-driven resolver to drive several users and orgs.

    Returns
    -------
    FastAPI
        The app, ready for ``uvicorn.run`` (single process, no workers).
    """
    if data_dir is not None:
        os.environ[portal_db.DATA_ENV_VAR] = str(Path(data_dir).expanduser())
    state = PortalState(
        port=port, data_dir=portal_db.data_dir(), runner=runner or ScanRunner()
    )
    if instance_lock:
        state.instance_lock = portal_db.InstanceLock()
    if identity is not None:
        state.identity = identity
    state.identity_injected = identity is not None

    app = FastAPI(
        title="WhyGraph Portal",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=_lifespan,
    )
    app.state.portal = state
    app.add_middleware(PortalGuard, state=state)

    app.add_exception_handler(WhyGraphError, whygraph_error_handler)
    app.add_exception_handler(UsageBlocked, _usage_blocked_handler)
    app.add_exception_handler(ApiError, _api_error_handler)
    app.add_exception_handler(RequestValidationError, _validation_error_handler)

    app.include_router(public_router)
    app.include_router(auth_router)  # production-only; local mode answers 404
    app.include_router(admin_stats_router)  # production-only: the Dashboard's stats
    app.include_router(members_router)  # production-only, org-scoped
    app.include_router(access_router)  # production-only, project-scoped
    app.include_router(agent_endpoint_router)  # production-only, project-scoped
    app.include_router(org_router)  # production-only: settings, audit, DELETE /api/org
    app.include_router(github_app_router)  # production-only (M2d-2)
    app.include_router(connect_router)  # production-only: consent, exchange (M2e)
    app.include_router(v1_router)  # production-only: the /api/v1 data routes (M2e)
    app.include_router(budget_router)  # both modes (M2f-2)
    app.include_router(budget_member_router)  # production-only: member budgets
    app.include_router(usage_router)  # both modes: usage reads and CSV (M2f-2)
    app.include_router(usage_me_router)  # production-only: a member's own usage
    app.include_router(overview_router)  # both modes: a project's Overview (M2f-3)
    app.include_router(instructions_router)  # both modes: team instructions (plan 74)
    app.include_router(key_router)  # both modes: the LLM key tests (M2f-3)
    app.include_router(key_local_router)  # local-only: the GitHub token test
    app.include_router(onboarding_router)  # both modes: first-run checklist (M2f-3)
    app.include_router(welcome_router)  # production-only: DELETE /api/org/welcome
    app.include_router(portal_router)
    app.include_router(portal_local_router)  # local-only: the update-check switch
    app.include_router(projects_router)
    app.include_router(platform_router)  # local-only: connect and link (M2e)
    # A linked project's Explorer and Chat live on its platform (M2e plan
    # section 4.11, decision 0.1 #5): the mount refuses before the
    # initialized gate, which would otherwise ask for a database the
    # project deliberately does not have.
    app.include_router(
        data_router,
        prefix="/api/projects/{slug}",
        dependencies=[
            Depends(
                project_db_access(
                    Action.PROJECT_READ,
                    guard=linked_guard("the Explorer"),
                    usage_source="explorer",
                )
            )
        ],
    )
    # The Explorer's "Generate" is an explicit LLM call: chat's action, so a
    # viewer (who never causes LLM spend) is refused (M2f-1 section 4.6).
    app.include_router(
        generate_router,
        prefix="/api/projects/{slug}",
        dependencies=[
            Depends(
                project_db_access(
                    Action.PROJECT_CHAT,
                    guard=linked_guard("the Explorer"),
                    usage_source="explorer",
                )
            )
        ],
    )
    # Project notes (plan 40): reads need project.read, writes project.chat (a
    # viewer reads only); a linked project's notes live on its platform.
    for notes_router, notes_action in (
        (notes_read_router, Action.PROJECT_READ),
        (notes_write_router, Action.PROJECT_CHAT),
    ):
        app.include_router(
            notes_router,
            prefix="/api/projects/{slug}/notes",
            dependencies=[
                Depends(
                    project_db_access(
                        notes_action,
                        guard=linked_guard("Notes"),
                        usage_source="explorer",
                    )
                )
            ],
        )
    # Committed plans (plan 61): read-only, project.read; a linked project's
    # plans are browsed on its platform.
    app.include_router(
        plans_read_router,
        prefix="/api/projects/{slug}/plans",
        dependencies=[
            Depends(
                project_db_access(
                    Action.PROJECT_READ,
                    guard=linked_guard("Plans"),
                    usage_source="explorer",
                )
            )
        ],
    )
    # The rationale depth estimate (plan 62 section 14.5a): a read, no model
    # call; a linked project's cards are the platform's.
    app.include_router(
        depth_profile_router,
        prefix="/api/projects/{slug}/rationale",
        dependencies=[
            Depends(
                project_db_access(
                    Action.PROJECT_READ,
                    guard=linked_guard("The depth estimate"),
                    usage_source="explorer",
                )
            )
        ],
    )
    # The project-purpose card (plan 41): reads need project.read; a
    # generation is an LLM call only a project admin starts (project.scan_full),
    # charged to the caller. A linked project has no purpose here.
    for purpose_router, purpose_action, purpose_usage in (
        (purpose_read_router, Action.PROJECT_READ, None),
        (purpose_write_router, Action.PROJECT_SCAN_FULL, "explorer"),
    ):
        app.include_router(
            purpose_router,
            prefix="/api/projects/{slug}/purpose",
            dependencies=[
                Depends(
                    project_db_access(
                        purpose_action,
                        guard=linked_guard("Project purpose"),
                        usage_source=purpose_usage,
                    )
                )
            ],
        )
    # Suggested notes (plan 72): reads need project.read; a run is two LLM
    # calls only a project admin starts (project.scan_full), charged to the
    # caller. A linked project has none here.
    for suggest_router, suggest_action, suggest_usage in (
        (suggest_read_router, Action.PROJECT_READ, None),
        (suggest_write_router, Action.PROJECT_SCAN_FULL, "explorer"),
    ):
        app.include_router(
            suggest_router,
            prefix="/api/projects/{slug}/note-suggestions",
            dependencies=[
                Depends(
                    project_db_access(
                        suggest_action,
                        guard=linked_guard("Suggested notes"),
                        usage_source=suggest_usage,
                    )
                )
            ],
        )
    # Suggest areas with AI (plan 78): one model call, charged to the caller;
    # a project admin's (project.configure), as the Areas save is.
    app.include_router(
        area_suggest_router,
        prefix="/api/projects/{slug}/areas/ai",
        dependencies=[
            Depends(
                project_db_access(
                    Action.PROJECT_CONFIGURE,
                    guard=linked_guard("Areas"),
                    usage_source="explorer",
                )
            )
        ],
    )
    # The search index (plan 75 section 5.8), both modes: the read needs
    # project.read, "Update index" project.configure. The sync binds its own
    # usage sink on its own thread, so the mount binds none. A linked
    # project's history, and so its index, lives on its platform.
    for search_router, search_action in (
        (search_read_router, Action.PROJECT_READ),
        (search_write_router, Action.PROJECT_CONFIGURE),
    ):
        app.include_router(
            search_router,
            prefix="/api/projects/{slug}/search-index",
            dependencies=[
                Depends(project_db_access(search_action, guard=linked_guard("Search")))
            ],
        )
    # Project transfer (plan 42): export, import and removing imported
    # rationale cards are a project admin's (D2); a linked project's data
    # lives on its platform.
    app.include_router(
        transfer_router,
        prefix="/api/projects/{slug}/transfer",
        dependencies=[
            Depends(
                project_db_access(
                    Action.PROJECT_CONFIGURE,
                    guard=linked_guard("Project transfer"),
                )
            )
        ],
    )
    # Claude Code hooks (plan 40 section 5.9): local mode only. FastAPI runs
    # these mount-level dependencies in list order, before any of the router's
    # own, so production answers 404 before any identity or project check. A
    # linked project is served too, from its platform's notes (plan 63
    # section 4.11): ``require_initialized`` opens no DB for it.
    # A describe run of the user's own Claude Code session (/wg-describe).
    app.include_router(
        describe_router,
        dependencies=[
            Depends(require_local),
            Depends(
                project_db_access(
                    Action.PROJECT_CONFIGURE,
                    guard=linked_guard("Describe with Claude Code"),
                )
            ),
        ],
    )
    app.include_router(
        agent_hooks_router,
        dependencies=[
            Depends(require_local),
            Depends(project_db_access(Action.PROJECT_READ)),
        ],
    )
    app.include_router(
        chat_router,
        prefix="/api/projects/{slug}/chat",
        dependencies=[
            Depends(
                project_db_access(
                    Action.PROJECT_CHAT,
                    guard=linked_guard("Chat"),
                    usage_source="chat",
                )
            )
        ],
    )
    app.add_route("/mcp/{slug}", McpDispatcher(state), include_in_schema=False)
    # Before the /mcp/{rest:path} catch-all, which would answer 404.
    app.add_route(
        "/mcp/{slug}/code", CodeGraphDispatcher(state), include_in_schema=False
    )
    app.add_route(
        "/mcp/{slug}/agent", AgentEndpointDispatcher(state), include_in_schema=False
    )

    for path in ("/api", "/api/{rest:path}"):
        app.add_api_route(
            path,
            _api_not_found,
            methods=_ALL_METHODS,
            include_in_schema=False,
            dependencies=[Depends(current_user)],
        )
    for path in ("/mcp", "/mcp/{rest:path}"):
        app.add_route(
            path, _mcp_not_found, methods=_ALL_METHODS, include_in_schema=False
        )
    # A client without a token probes for OAuth metadata here (plan 77 P19):
    # a JSON 404, not the SPA's index.html.
    app.add_route(
        "/.well-known/{rest:path}",
        _well_known_not_found,
        methods=["GET"],
        include_in_schema=False,
    )
    app.include_router(webhook_router)  # before the SPA's catch-all

    _mount_static(app)
    return app


# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    state: PortalState = app.state.portal
    try:
        try:
            await anyio.to_thread.run_sync(_startup, state)
        except BaseException as exc:
            state.startup_error = exc  # the CLI maps it to an exit code
            raise
        async with _serving(state):
            yield
    finally:
        # Also after a failed start: the lock may already be held.
        if state.instance_lock is not None:
            await anyio.to_thread.run_sync(state.instance_lock.release)


@asynccontextmanager
async def _serving(state: PortalState) -> AsyncIterator[None]:
    """Serve one lifespan; what runs depends on the mode (plan section 4.2).

    Local mode: shared folders, the loopback origins, the port reconcile,
    the two MCP session managers (``/mcp/<slug>`` and ``/mcp/<slug>/code``),
    the runner, the shared CodeGraph child and the linked projects' status
    refresh (:func:`_refresh_link_statuses`). Production: the base URL's
    origins, no shared folders, no port reconcile, the agent endpoint's
    session manager (``/mcp/<slug>/agent``) and no other MCP manager, the
    runner and the DNS self-check. Degraded (no stored mode): the origins
    the environment asks for, so a degraded production portal still shows
    its error instead of ``421``; the MCP manager only for local origins.
    """
    if state.mode == "production":
        assert state.base_url is not None  # _startup validated it
        origins = build_production_origins(state.base_url, state.port)
    elif state.mode == "local":
        origins = build_origins(state.port, os.environ.get(DEV_ORIGINS_ENV))
    else:
        origins = _degraded_origins(state)
    local = origins.base is None
    if local:
        state.shared_folders = parse_shared_folders(
            os.environ.get(SHARED_FOLDERS_ENV), state.data_dir
        )
        # Probed once: the public state route must never touch the share.
        state.file_sharing = (
            await anyio.to_thread.run_sync(mount_fstype, state.shared_folders[0])
            if state.shared_folders
            else None
        )
    state.shutdown_event = anyio.Event()
    if state.mode == "local":
        state.port_change = await anyio.to_thread.run_sync(
            _reconcile_port, state, origins.agent_host
        )
    async with AsyncExitStack() as stack:
        if local:
            manager = build_session_manager(origins)
            await stack.enter_async_context(manager.run())
            state.session_manager = manager
            code_manager = build_session_manager(
                origins, app=build_codegraph_server(state)
            )
            await stack.enter_async_context(code_manager.run())
            state.codegraph_session_manager = code_manager
        if state.mode == "production":
            agent_manager = build_session_manager(
                origins,
                app=build_agent_server(state),
                rebinding_protection=False,
                json_response=True,
            )
            await stack.enter_async_context(agent_manager.run())
            state.agent_session_manager = agent_manager
        if state.github is not None:
            stack.callback(state.github.close)
        if state.github_app is not None:
            stack.callback(state.github_app.close)
        if not state.degraded:
            # Start order audit writer -> usage writer -> runner (it dispatches
            # recovered runs at once, and they audit and spend). The runner is
            # stopped in the finally below, before the stack unwinds LIFO: the
            # usage writer flushes, then the audit writer.
            if state.mode == "production":
                writer = audit_store.AuditWriter()
                writer.start()
                set_writer(writer)
                stack.push_async_callback(_stop_audit_writer, writer)
            state.usage_writer.start()
            stack.push_async_callback(_stop_usage_writer, state.usage_writer)
            configure_lock_dir(portal_lock_dir(state.data_dir))
            stack.callback(configure_lock_dir, None)
            await state.runner.start(state)
        if state.mode == "local" and not state.degraded:
            host = CodeGraphHost(state.data_dir)
            try:
                await host.start()
            except Exception:  # noqa: BLE001 -- never fail the portal start
                _log.exception("could not start the CodeGraph host")
            else:
                state.codegraph_host = host
        watcher = anyio.create_task_group()
        await watcher.__aenter__()
        if not state.degraded and state.instance_lock is not None:
            watcher.start_soon(_watch_instance_lock, state)
        if not state.degraded:
            watcher.start_soon(_prune_usage_events)  # the ledger exists in both modes
            watcher.start_soon(_flush_agent_calls, state.agent_calls)
            watcher.start_soon(_prune_agent_call_days)
            watcher.start_soon(_check_for_updates, state)
        if state.mode == "production":
            watcher.start_soon(_check_base_url, state)
            if not state.degraded:
                watcher.start_soon(_sweep_connections)
                watcher.start_soon(_prune_audit_events)
                watcher.start_soon(_sample_storage, state)
        elif state.mode == "local" and not state.degraded:
            watcher.start_soon(_refresh_link_statuses, state)
            watcher.start_soon(_prune_forge_runs, state)
        set_strict(True)
        state.origins = origins
        try:
            yield
        finally:
            state.shutdown_event.set()
            watcher.cancel_scope.cancel()
            await watcher.__aexit__(None, None, None)
            try:
                if state.codegraph_host is not None:
                    await state.codegraph_host.shutdown(grace=5.0)
                if not state.degraded:
                    await state.runner.shutdown(grace=5.0)
                    # The last counts, after the runner (and every stream) ended.
                    await anyio.to_thread.run_sync(state.agent_calls.flush)
            finally:
                set_strict(False)
                state.session_manager = None
                state.codegraph_session_manager = None
                state.agent_session_manager = None
                state.codegraph_host = None


def _degraded_origins(state: PortalState) -> PortalOrigins:
    """The origins of a degraded portal, from the environment alone."""
    if (os.environ.get(MODE_ENV) or "").strip().lower() == "production":
        try:
            base = BaseUrl.parse(os.environ.get(BASE_URL_ENV, ""))
        except ValueError:
            pass
        else:
            return build_production_origins(base, state.port)
    return build_origins(state.port, os.environ.get(DEV_ORIGINS_ENV))


async def _check_base_url(state: PortalState) -> None:
    """Run the never-fatal DNS self-check; keep and log what it finds."""
    assert state.base_url is not None
    problems = await anyio.to_thread.run_sync(
        self_check, state.base_url, abandon_on_cancel=True
    )
    state.base_check = problems
    for problem in problems:
        _log.warning("base URL check: %s", problem)


async def _sweep_connections() -> None:
    """Sweep connection and agent tokens at start and every hour; never fatal (M2e section 4.3, plan 77)."""
    while True:
        try:
            revoked, deleted = await anyio.to_thread.run_sync(connections.sweep)
        except Exception:  # noqa: BLE001 -- a failed sweep is retried next hour
            _log.exception("connection token sweep failed")
        else:
            if revoked or deleted:
                _log.info(
                    "connection token sweep: %d expired, %d deleted", revoked, deleted
                )
        try:
            revoked, deleted = await anyio.to_thread.run_sync(agent_tokens.sweep)
        except Exception:  # noqa: BLE001 -- a failed sweep is retried next hour
            _log.exception("agent token sweep failed")
        else:
            if revoked or deleted:
                _log.info("agent token sweep: %d revoked, %d deleted", revoked, deleted)
        await anyio.sleep(CONNECTION_SWEEP_EVERY_SEC)


async def _sample_storage(state: PortalState) -> None:
    """Sample project storage: 5 minutes after start, then every 6 hours; never fatal.

    Plan 59 section 4.10. Each pass measures the due projects and prunes
    samples past their retention. Not ``abandon_on_cancel``: an abandoned
    sampler would keep writing to Postgres during shutdown.
    """
    await anyio.sleep(STORAGE_FIRST_DELAY_SEC)
    while True:
        try:
            measured = await anyio.to_thread.run_sync(storage.sample, state)
            pruned = await anyio.to_thread.run_sync(storage.prune)
        except Exception:  # noqa: BLE001 -- a failed pass is retried next time
            _log.exception("storage sampling failed")
        else:
            if measured or pruned:
                _log.info(
                    "storage sampling: %d project(s) measured, %d row(s) pruned",
                    measured,
                    pruned,
                )
        await anyio.sleep(STORAGE_SAMPLE_SEC)


async def _stop_audit_writer(writer: audit_store.AuditWriter) -> None:
    """Unregister the audit writer, then write what it still holds."""
    clear_writer(writer)
    await anyio.to_thread.run_sync(writer.stop)


async def _prune_audit_events() -> None:
    """Delete audit rows past their retention: at start, then daily; never fatal."""
    while True:
        try:
            deleted = await anyio.to_thread.run_sync(audit_store.prune)
        except Exception:  # noqa: BLE001 -- a failed prune is retried tomorrow
            _log.exception("audit log pruning failed")
        else:
            if deleted:
                _log.info("audit log pruning: %d row(s) deleted", deleted)
        await anyio.sleep(AUDIT_PRUNE_EVERY_SEC)


async def _stop_usage_writer(writer: usage_store.UsageWriter) -> None:
    """Write what the usage writer still holds, then end its thread."""
    await anyio.to_thread.run_sync(writer.stop)


async def _prune_usage_events() -> None:
    """Delete ledger rows past their retention: at start, then daily; never fatal."""
    while True:
        try:
            deleted = await anyio.to_thread.run_sync(usage_store.prune)
        except Exception:  # noqa: BLE001 -- a failed prune is retried tomorrow
            _log.exception("usage ledger pruning failed")
        else:
            if deleted:
                _log.info("usage ledger pruning: %d row(s) deleted", deleted)
        await anyio.sleep(USAGE_PRUNE_EVERY_SEC)


async def _prune_forge_runs(state: PortalState) -> None:
    """Delete old GitHub-only runs with their files: at start, then daily; never fatal.

    Local mode only: the hourly GitHub refresh leaves about 24 such runs a
    day for each project (:func:`~whygraph.portal.runner.prune_forge_runs`).
    """
    while True:
        try:
            deleted = await anyio.to_thread.run_sync(prune_forge_runs, state.data_dir)
        except Exception:  # noqa: BLE001 -- a failed prune is retried tomorrow
            _log.exception("pruning of GitHub-only runs failed")
        else:
            if deleted:
                _log.info("GitHub-only runs: %d old run(s) deleted", deleted)
        await anyio.sleep(FORGE_PRUNE_EVERY_SEC)


async def _flush_agent_calls(book: agent_calls.AgentCallBook) -> None:
    """Flush the agent-call book when it is due: checked every second; never fatal."""
    while True:
        await anyio.sleep(agent_calls.CHECK_EVERY_SEC)
        if book.due():
            await anyio.to_thread.run_sync(book.flush)  # never raises


async def _prune_agent_call_days() -> None:
    """Delete agent-call counters past their retention: at start, then daily; never fatal."""
    while True:
        try:
            deleted = await anyio.to_thread.run_sync(agent_calls.prune)
        except Exception:  # noqa: BLE001 -- a failed prune is retried tomorrow
            _log.exception("agent-call counter pruning failed")
        else:
            if deleted:
                _log.info("agent-call counter pruning: %d row(s) deleted", deleted)
        await anyio.sleep(agent_calls.PRUNE_EVERY_SEC)


async def _check_for_updates(state: PortalState) -> None:
    """Run the release check when it is due: every tick re-reads the switch; never fatal.

    Plan 43 section 4.4. Wakes every :data:`updates.TICK_SEC` seconds; a
    check is due at start, a day after a success and six hours after a
    failure (:class:`~whygraph.portal.updates.UpdateBook`). The fetch runs
    on a worker thread with ``abandon_on_cancel``, so GitHub not answering
    cannot delay the portal's shutdown; it touches only the in-memory book.
    """
    while True:
        try:
            epoch = state.updates.epoch()
            switch = await anyio.to_thread.run_sync(updates.read_switch, state)
            # A PUT that stored a switch while the setting was being read wins;
            # this tick then does nothing and the next one re-reads.
            stored = state.updates.set_switch(switch, if_epoch=epoch)
            if stored and switch[0] and state.updates.due(time.monotonic()):
                gen = state.updates.begin()
                await anyio.to_thread.run_sync(
                    partial(
                        updates.fetch_into_book,
                        state.updates,
                        gen,
                        state.update_transport,
                    ),
                    abandon_on_cancel=True,
                )
        except Exception:  # noqa: BLE001 -- a failed check is retried next tick
            _log.exception("update check failed")
        await anyio.sleep(updates.TICK_SEC)


async def _refresh_link_statuses(state: PortalState) -> None:
    """Refresh linked projects' statuses: once at start, then on request.

    Local mode only (M2e plan section 4.11). The start-up pass probes every
    link - one ``meta`` per platform, then each project's status - so the
    Projects page is truthful about a token revoked or a project deleted
    while the portal was down. Afterwards the task only drains what
    ``GET /api/projects`` queued in ``state.link_refresh``: there is no
    status loop, because every MCP call already updates the link it uses.

    Never fatal, and never blocking: the work runs on a worker thread with
    ``abandon_on_cancel``, so a platform that does not answer cannot delay
    the portal's shutdown.
    """
    due: list[int] | None = None  # `None` is the start-up pass: every link.
    while True:
        try:
            await anyio.to_thread.run_sync(
                partial(
                    refresh_links,
                    project_ids=due,
                    transport=state.platform_transport,
                ),
                abandon_on_cancel=True,
            )
        except Exception:  # noqa: BLE001 -- the refresher must survive
            _log.exception("refreshing the linked projects' statuses failed")
        due = []
        while not due:
            await anyio.sleep(LINK_REFRESH_POLL_SEC)
            due = state.link_refresh.take()


async def _watch_instance_lock(state: PortalState) -> None:
    """Shut the portal down when its instance lock is gone (section 4.5).

    A dead or half-dead database session silently drops the advisory lock;
    rather than run unguarded (or reconnect and re-check in place), the
    portal exits and the restart policy brings it back to wait for the
    database and take the lock again.
    """
    lock = state.instance_lock
    assert lock is not None
    while True:
        await anyio.sleep(state.lock_check_interval)
        if await anyio.to_thread.run_sync(lock.is_held):
            continue
        _log.error(
            "portal database connection lost - shutting down so the restart "
            "policy can re-acquire the instance lock"
        )
        if state.server is not None:
            state.server.should_exit = True
        elif state.on_lock_lost is not None:
            state.on_lock_lost()
        return


def _startup(state: PortalState) -> None:
    """Wait, lock, migrate, check / store the mode, seed the org, recover stale runs.

    Raises
    ------
    PortalDatabaseUnreachable
        When the database does not answer within the wait budget - a
        transient problem, so the process exits and is restarted. Every
        persistent problem (the lock held elsewhere, a failed migration or
        import) sets ``state.degraded`` instead, so it shows its reason
        rather than crash-looping.
    PortalStartupError
        On a ``WHYGRAPH_MODE`` mismatch, an unsupported mode, or a
        production portal whose environment does not validate (no or a bad
        ``WHYGRAPH_BASE_URL``, shared folders, bad trusted proxies). Raised
        before anything commits, so a refused first start writes no
        ``settings`` row.
    """
    portal_db.wait_for_database()

    if state.instance_lock is not None:
        try:
            acquired = state.instance_lock.acquire()
        except Exception as exc:  # noqa: BLE001 -- any failure means degraded mode
            _log.exception("could not take the portal instance lock")
            state.degraded = f"could not take the portal instance lock: {exc}"
            return
        if not acquired:
            target = portal_db.database_target()
            _log.error("another WhyGraph portal is already using %s", target)
            state.degraded = (
                f"another WhyGraph portal is already using this database ({target})"
            )
            return

    try:
        with MIGRATION_LOCK:
            portal_db.ensure_initialized()
    except Exception as exc:  # noqa: BLE001 -- any failure means degraded mode
        _log.exception("portal database migration failed")
        state.degraded = f"portal database migration failed: {exc}"
        return

    try:
        _seed_usage(state)
    except Exception as exc:  # noqa: BLE001 -- fail closed: budgets need the book
        _log.exception("could not read this month's LLM spend")
        state.degraded = f"could not read this month's spend: {exc}"
        return

    try:
        with portal_db.get_session() as session:
            state.instance_settings = instance_settings.load(session)
    except Exception as exc:  # noqa: BLE001 -- fail closed: the default is `open`
        _log.exception("could not read the platform configuration")
        state.degraded = f"could not read the platform configuration: {exc}"
        return

    requested = (os.environ.get(MODE_ENV) or "").strip().lower() or None
    with portal_db.get_session() as session:
        setting = session.get(Setting, 1)
        if setting is None:
            mode = requested or "local"
            if mode not in SUPPORTED_MODES:
                raise PortalStartupError(
                    f"{MODE_ENV}={mode!r} is not supported by this version; "
                    f"supported: {', '.join(SUPPORTED_MODES)}"
                )
            setting = Setting(id=1, mode=mode)
            session.add(setting)
        else:
            mode = setting.mode
            if requested is not None and requested != mode:
                raise PortalStartupError(
                    f"{MODE_ENV}={requested!r} but this portal data directory "
                    f"({state.data_dir}) was set up in {mode!r} mode; the mode "
                    "cannot be changed"
                )
        if mode == "production":
            # On the resolved mode, so a stored production portal started
            # without WHYGRAPH_MODE is validated too.
            state.base_url = _production_base_url()
            try:
                github_config = load_github_config(os.environ)
            except ValueError as exc:
                raise PortalStartupError(str(exc)) from exc
            state.github = GitHubOAuth(github_config)
            try:
                app_config = load_github_app_config(os.environ)
            except ValueError as exc:
                raise PortalStartupError(str(exc)) from exc
            state.github_app = GitHubApp(app_config)
        state.mode = mode
        if mode == "local":
            # Idempotent: creates the built-in org at first start, and
            # repairs a missing link on a later one.
            org = ensure_builtin_org(session, setting)
            state.builtin_org_id = org.id
            state.builtin_org_slug = org.slug
        else:
            if not state.identity_injected:
                state.identity = TokenIdentity(state)
            has_admin = session.exec(
                select(User.id).where(col(User.is_instance_admin).is_(True)).limit(1)
            ).first()
            state.bootstrap_secret = None
            if has_admin is None:
                _start_bootstrap(state)

        # A run still "running" belongs to a previous process that is gone.
        for run in session.exec(
            select(ScanRun).where(col(ScanRun.status) == "running")
        ).all():
            run.status = "interrupted"
            session.add(run)


def _seed_usage(state: PortalState) -> None:
    """Seed the spend book, load the org prices, the budgets and the fired alerts."""
    usage_store.seed_spend_book(state.spend)
    state.prices.replace_all(usage_store.load_price_overrides())
    budgets.seed_budgets(state.budgets)


def _production_base_url() -> BaseUrl:
    """Validate production's environment and return its base URL.

    Raises
    ------
    PortalStartupError
        ``WHYGRAPH_BASE_URL`` missing or invalid, ``WHYGRAPH_SHARED_FOLDERS``
        set (production has no shared folders), or ``WHYGRAPH_TRUSTED_PROXIES``
        invalid.
    """
    raw = (os.environ.get(BASE_URL_ENV) or "").strip()
    if not raw:
        raise PortalStartupError(
            f"production mode needs {BASE_URL_ENV} (e.g. https://whygraph.example.com)"
        )
    try:
        base = BaseUrl.parse(raw)
    except ValueError as exc:
        raise PortalStartupError(f"invalid {BASE_URL_ENV}: {exc}") from exc
    if (os.environ.get(SHARED_FOLDERS_ENV) or "").strip():
        raise PortalStartupError(
            f"{SHARED_FOLDERS_ENV} must be empty in production mode: production "
            "projects come from GitHub, never from a shared folder"
        )
    try:
        parse_trusted_proxies(os.environ.get(TRUSTED_PROXIES_ENV))
    except ValueError as exc:
        raise PortalStartupError(str(exc)) from exc
    if (os.environ.get(DEV_ORIGINS_ENV) or "").strip():
        _log.warning("%s is ignored in production mode", DEV_ORIGINS_ENV)
    return base


def _start_bootstrap(state: PortalState) -> None:
    """Make this start's bootstrap secret and log it (plan section 4.3).

    Two short ``WARNING`` records, so a log formatter that wraps long lines
    never splits the secret; tools read it with
    ``Bootstrap secret: ([A-Za-z0-9_-]{24})``.
    """
    assert state.base_url is not None
    state.bootstrap_secret = secrets.token_urlsafe(18)
    _log.warning(
        "First-time setup: open %s/setup and enter the bootstrap secret below.",
        state.base_url.origin,
    )
    _log.warning("Bootstrap secret: %s", state.bootstrap_secret)


def _reconcile_port(state: PortalState, agent_host: str) -> dict | None:
    """Follow a port change into the managed repos; never fatal (section 4.13)."""
    try:
        return reconcile_port(state.data_dir, state.port, agent_host)
    except Exception:  # noqa: BLE001 -- a repo problem must not stop the portal
        _log.exception("could not follow the portal port into the managed repos")
        return None


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------


def _api_error_handler(_: Request, exc: ApiError) -> JSONResponse:
    return exc.response()


def _usage_blocked_handler(_: Request, exc: UsageBlocked) -> JSONResponse:
    # One refusal for every spending surface (M2f-2 plan section 4.7).
    return JSONResponse(
        {"error": str(exc), "code": exc.reason, "scope": exc.scope}, status_code=403
    )


def _validation_error_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
    # Pydantic's default body echoes the offending "input" - which could be
    # a token. Keep only where and what.
    detail = [
        {
            "loc": list(err.get("loc", ())),
            "msg": err.get("msg"),
            "type": err.get("type"),
        }
        for err in exc.errors()
    ]
    return JSONResponse({"error": "invalid request", "detail": detail}, status_code=422)


async def _api_not_found(request: Request) -> JSONResponse:
    raise ApiError(404, f"no API route {request.url.path}")


async def _well_known_not_found(request: Request) -> JSONResponse:
    return JSONResponse({"error": "not found"}, status_code=404)


async def _mcp_not_found(request: Request) -> JSONResponse:
    return JSONResponse(
        {"error": f"no MCP endpoint {request.url.path}"}, status_code=404
    )


__all__ = ["PortalServer", "PortalStartupError", "create_portal_app"]
