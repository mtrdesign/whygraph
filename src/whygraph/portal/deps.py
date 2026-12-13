"""Portal state and the request dependencies that bind a project.

Every ``/api`` route names the one action it performs through a
dependency factory (plan section 4.5); the route-inventory test checks
that each route declares exactly one. Each factory's inner function
carries the action as ``whygraph_action``:

* :func:`project_access` - resolve the slug **within the request's org**
  (``404`` if unknown there), :func:`~whygraph.portal.authz.authorize`
  the action (``403``) - before any context is built, so a refused
  request never decrypts a secret - then build the
  :class:`~whygraph.core.context.ProjectContext` and bind it for the
  request. **No** initialized gate: ``POST init``, ``GET/PUT config`` and
  the project details use it, so an uninitialized project can be set up.
* :func:`project_db_access` - the same, plus the initialized gate
  (``409 {"code": "not_initialized"}`` until ``projects.initialized_at``
  is set **and** the DB file exists, so nothing creates an empty
  history DB before Initialize) plus the memoized migration
  (:mod:`whygraph.portal.migrate`). The data routers and the scan
  endpoints use it; the MCP dispatcher calls the same steps. A DB path
  that is a symlink (or leaves the repository or the data directory) is a
  ``409 {"code": "unsafe_path"}`` (:func:`checked_db_paths`).
* :func:`org_access` - portal-level routes: the caller's
  :class:`~whygraph.portal.authz.OrgAccess`, authorized for the action.
* :func:`user_access` (``user.self``) and :func:`instance_access`
  (``instance.admin``) - production's account, org-creation and admin
  routes, which name no org: mode, then host (both ``404``), then
  :func:`current_user`, then the action.
* :func:`v1_project_access` - production's bearer-only ``/api/v1``
  project routes (M2e): :func:`v1_user`, then :func:`bind_v1_project` (the
  token's one project, by id); :func:`v1_project_db_access` adds the
  initialized gate for the ``/api/v1`` data routes.

A route takes exactly **one** project dependency: two different closures
are two callables to FastAPI, which would bind the project twice.

Who the request acts as, and in which organization, comes from the
guard (:class:`~whygraph.portal.security.PortalGuard`) through the
state's :class:`IdentityResolver`; :func:`current_org` turns the org slug
it stored into the caller's :class:`~whygraph.portal.authz.OrgAccess`.

Why ``async def``: a sync dependency runs in the threadpool, and a
``ContextVar`` set there never reaches the endpoint. Set in the request
task instead, the binding is copied into every sync endpoint and into the
chat ``StreamingResponse`` generator by Starlette's threadpool helpers.
"""

from __future__ import annotations

import contextlib
import dataclasses
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    ContextManager,
    Literal,
    Protocol,
)

import anyio
import anyio.to_thread
from fastapi import Depends, Request
from fastapi.responses import JSONResponse
from sqlmodel import Session, col, func, select
from starlette.datastructures import Headers
from starlette.types import Scope

from whygraph.core.config import ConfigError
from whygraph.core.context import ProjectContext, use_project
from whygraph.core.safe_paths import UnsafePathError
from whygraph.core.usage import use_usage_sink

from .agent_calls import AgentCallBook
from .audit import audit
from .budgets import BudgetBook
from .authz import (
    PROJECT_ACTIONS,
    Action,
    OrgAccess,
    ProjectRole,
    Role,
    authorize,
    effective_project_role,
)
from .context import ContextCache, ProjectNotFound, resolve_root
from . import connections, search_index, sessions
from .db import InstanceLock, data_dir, get_session
from .depth_profile import DepthProfiles
from .github_app import UserTokens
from .hosts import BaseUrl, classify
from .instance_settings import InstanceSettings
from .linked import LinkRefresh
from .migrate import ProjectMigrations
from .models import (
    Membership,
    Organization,
    Project,
    ProjectGrant,
    ReaderGrant,
    User,
)
from .orgs import is_valid_org_slug
from .paths import check_project_db, check_project_paths
from .platform_pending import PendingConnects, PendingLinks
from .projects import is_valid_slug
from .repo_cache import RepoListCache
from .repos import DiscoveryCache
from .runner import ScanRunner
from .security import PortalOrigins, Principal, _is_under
from .throttle import InFlight, Throttle, ip_key
from .usage import usage_sink_for
from .updates import UpdateBook
from .usage_store import PriceBook, SpendBook, UsageWriter
from .webhook import DeliveryIds

if TYPE_CHECKING:
    from .github_app import GitHubApp
    from .github_auth import GitHubOAuth


class ApiError(Exception):
    """An error the portal API returns as ``{"error": ..., "code"?: ...}``.

    Parameters
    ----------
    status : int
        HTTP status.
    error : str
        Human-readable message.
    code : str, optional
        Machine-readable code (e.g. ``bad_token``, ``not_shared``).
    headers : dict, optional
        Response headers (e.g. ``Retry-After`` on a ``429``).
    **extra
        More JSON fields for the body.
    """

    def __init__(
        self,
        status: int,
        error: str,
        *,
        code: str | None = None,
        headers: dict[str, str] | None = None,
        **extra,
    ):
        super().__init__(error)
        self.status = status
        self.error = error
        self.code = code
        self.headers = headers
        self.extra = extra

    def response(self) -> JSONResponse:
        """Render the error as a :class:`JSONResponse`."""
        body: dict[str, Any] = {"error": self.error}
        if self.code is not None:
            body["code"] = self.code
        body.update(self.extra)
        return JSONResponse(body, status_code=self.status, headers=self.headers)


_UNSET = object()


LOCK_CHECK_INTERVAL_SEC = 15.0
"""How often a running portal checks that it still holds the instance lock."""


class IdentityResolver(Protocol):
    """Names who a request acts as and which organization it addresses.

    The guard calls both methods once per request (never when the portal
    is degraded) and stores the answers in ``scope["state"]``. Both must
    be cheap: the org slug is only *named* here, and the membership is
    checked later by :func:`current_org` (:func:`load_org_access`).
    """

    async def principal(self, scope: Scope) -> Principal | None:
        """Return the request's principal, or ``None`` (no user yet)."""
        ...

    async def org_slug(self, scope: Scope) -> str | None:
        """Return the slug of the organization the request addresses, if any."""
        ...


class LocalIdentity:
    """Local mode's identity: the single user, in the built-in organization.

    Parameters
    ----------
    state : PortalState
        The portal state. :meth:`principal` delegates to its cached
        :meth:`PortalState.resolve_principal` (so
        :meth:`PortalState.set_principal` keeps working), and
        :meth:`org_slug` answers its ``builtin_org_slug`` from memory.
    """

    def __init__(self, state: PortalState) -> None:
        self.state = state

    async def principal(self, scope: Scope) -> Principal | None:
        """Return the local user (``None`` before first-run setup)."""
        return await self.state.resolve_principal(scope)

    async def org_slug(self, scope: Scope) -> str | None:
        """Return the built-in organization's slug (``None`` in production)."""
        return self.state.builtin_org_slug


class SessionIdentity:
    """Production identity: the session cookie names the user, the Host names the org.

    The guard calls it only on ``/api`` and ``/mcp``, so static assets and
    SPA pages never query the database. The membership is still checked
    per request by :func:`current_org`.

    Parameters
    ----------
    state : PortalState
        The portal state; its ``base_url`` must be set (the lifespan does
        so before it installs this resolver).
    """

    def __init__(self, state: PortalState) -> None:
        self.state = state

    async def principal(self, scope: Scope) -> Principal | None:
        """Return the session cookie's user, or ``None`` (signed out).

        The path decides which cookie is read (plan 59 D2): under
        ``/api/admin`` **only** the admin cookie
        (:func:`~whygraph.portal.sessions.admin_cookie_name`), looked up as
        an ``"admin"`` session; everywhere else only ``whygraph_session``,
        looked up as a ``"user"`` session. The other cookie is never read,
        so an everyday session opens no admin route and an admin session
        acts on nothing else.

        More than one value of the cookie read (another host under the same
        parent domain tossed one in) counts as signed out, and sets
        ``scope["state"]["clear_session_cookie"]`` (or
        ``["clear_admin_cookie"]`` for the admin cookie) so the guard clears
        that cookie on the response. A live session last touched over
        :data:`~whygraph.portal.sessions.TOUCH_EVERY` ago is touched.
        """
        cookies = Headers(scope=scope).getlist("cookie")
        base = self.state.base_url
        if _is_under(scope["path"], "/api/admin"):
            if base is None:  # never in production (the lifespan sets it first)
                return None
            kind = "admin"
            name = sessions.admin_cookie_name(base)
            clear_flag = "clear_admin_cookie"
        else:
            kind = "user"
            name = sessions.COOKIE_NAME
            clear_flag = "clear_session_cookie"
        tokens = sessions.session_cookies(cookies, name=name)
        if not tokens:
            return None
        if len(tokens) > 1:
            scope.setdefault("state", {})[clear_flag] = True
            return None
        row = await anyio.to_thread.run_sync(_lookup_session, tokens[0], kind)
        if row is None:
            return None
        return Principal(
            user_id=row.user_id,
            uid=row.uid,
            display_name=row.display_name,
            email=row.email,
            session_id=row.session_id,
            is_instance_admin=row.is_instance_admin,
            github_login=row.github_login,
            avatar_url=row.avatar_url,
            has_password=row.has_password,
            session_kind=row.kind,
        )

    async def org_slug(self, scope: Scope) -> str | None:
        """Return the org label of ``Host`` (``None`` on the base host)."""
        base = self.state.base_url
        if base is None:
            return None
        kind = classify(Headers(scope=scope).get("host"), base)
        return None if kind is None else kind.slug


def _lookup_session(token: str, kind: str = "user") -> sessions.SessionRow | None:
    # The user kind stays a positional call (a test spies on ``lookup(token)``).
    row = sessions.lookup(token) if kind == "user" else sessions.lookup(token, kind)
    if row is not None and sessions.is_stale(row):
        sessions.touch(row.session_id)
    return row


V1_PREFIX = "/api/v1"
"""The bearer-only API a connected portal calls (M2e plan section 4.3)."""

V1_META = "/api/v1/meta"
"""The one public path under :data:`V1_PREFIX` (exactly this path)."""


def is_bearer_path(path: str) -> bool:
    """Whether ``path`` (``scope["path"]``) authenticates with a bearer token only.

    Everything under :data:`V1_PREFIX` except exactly :data:`V1_META`.
    Decided on ``scope["path"]`` - the value the router matches - so a
    percent-encoded or doubled slash cannot route to one place and
    authenticate as another.
    """
    return _is_under(path, V1_PREFIX) and path != V1_META


def bearer_token(scope: Scope) -> str | None:
    """The token of the request's single ``Authorization: Bearer`` header, if any."""
    values = Headers(scope=scope).getlist("authorization")
    if len(values) != 1:
        return None
    scheme, _, token = values[0].strip().partition(" ")
    if scheme.lower() != "bearer":
        return None
    return token.strip() or None


class TokenIdentity(SessionIdentity):
    """Production identity with connection tokens: bearer on ``/api/v1``, else sessions.

    On a :func:`is_bearer_path` path the ``Authorization: Bearer wgc_...``
    header alone names the user - cookies are never read there - and the
    principal carries ``token_id`` / ``token_project_id``, no session and
    never the instance-admin flag. A refused token resolves to ``None`` and
    stores its :class:`~whygraph.portal.connections.Refusal` in
    ``scope["state"]["token_refusal"]`` for :func:`v1_user`. Every other
    path is :class:`SessionIdentity`'s, which ignores ``Authorization``.

    Failed lookups count against :attr:`PortalState.v1_auth_ip` per client
    address; past its limit a failure answers ``429``. A valid token is
    never refused by it (the throttle is consulted only after the lookup
    failed).

    Parameters
    ----------
    state : PortalState
        The portal state, as for :class:`SessionIdentity`.
    """

    async def principal(self, scope: Scope) -> Principal | None:
        """Return the request's principal (see the class docstring)."""
        if not is_bearer_path(scope["path"]):
            return await super().principal(scope)
        raw = bearer_token(scope)
        if raw is None:
            refusal = connections.INVALID
        else:
            touch = not _is_instructions_poll(scope["path"])
            found = await anyio.to_thread.run_sync(_lookup_token, raw, touch)
            if isinstance(found, connections.TokenPrincipal):
                return Principal(
                    user_id=found.user_id,
                    uid=found.uid,
                    display_name=found.display_name,
                    email=found.email,
                    session_id=None,
                    is_instance_admin=False,
                    github_login=found.github_login,
                    avatar_url=found.avatar_url,
                    has_password=found.has_password,
                    token_id=found.token_id,
                    token_project_id=found.project_id,
                    token_client_name=found.client_name,
                )
            refusal = found
            key = ip_key(scope)
            retry = self.state.v1_auth_ip.check(key)
            if retry is None:
                self.state.v1_auth_ip.record(key)
            else:
                refusal = connections.Refusal("throttled", retry_after=retry)
        scope.setdefault("state", {})["token_refusal"] = refusal
        return None


def _is_instructions_poll(path: str) -> bool:
    """Whether ``path`` is ``/api/v1/projects/<slug>/notes/instructions``.

    A local portal polls it every 15 minutes, so it must not mark the token
    used: that would keep an unused token alive past its idle expiry (plan 74).
    """
    parts = path.split("/")
    return (
        len(parts) == 7
        and _is_under(path, V1_PREFIX)
        and parts[3] == "projects"
        and parts[5:] == ["notes", "instructions"]
    )


def _lookup_token(
    raw: str, touch: bool = True
) -> connections.TokenPrincipal | connections.Refusal:
    with get_session() as db:
        found = connections.lookup(db, raw)
    if (
        touch
        and isinstance(found, connections.TokenPrincipal)
        and connections.is_stale(found)
    ):
        connections.touch(found.token_id)
    return found


class PortalState:
    """Everything one portal app shares between requests.

    Built by :func:`whygraph.portal.app.create_portal_app`; the lifespan
    fills in ``origins``, ``mode``, ``shared_folders`` and the MCP
    ``session_manager``.

    Attributes
    ----------
    port : int
        The portal port.
    data_dir : Path
        The portal data directory.
    origins : PortalOrigins or None
        ``None`` until the lifespan ran (the guard then answers ``503``).
    mode : str or None
        The stored ``settings.mode``.
    degraded : str or None
        Why the portal DB is unusable, when it is (degraded mode).
    shared_folders : tuple[Path, ...]
        Validated shared folders.
    file_sharing : str or None
        Filesystem type of the first shared folder, probed once at start-up
        (``None`` off Linux or without a folder).
    contexts : ContextCache
        Built project contexts; invalidate on every config / secret write.
    depth_profiles : DepthProfiles
        Each project's depth estimate sample, single-flight and cached per
        ``HEAD`` (plan 62 section 14.5a).
    migrations : ProjectMigrations
        The per-project migration owner.
    runner : ScanRunner
        The scan runner (step 8).
    discovery : DiscoveryCache
        Cached repository discovery.
    shutdown_event : anyio.Event or None
        Set when the lifespan exits, so open streams end.
    session_manager : object or None
        This app's MCP ``StreamableHTTPSessionManager``.
    codegraph_host : CodeGraphHost or None
        The shared ``codegraph serve --mcp`` child
        (:class:`~whygraph.portal.codegraph_host.CodeGraphHost`); local mode
        on a healthy portal only, ``None`` otherwise.
    codegraph_session_manager : object or None
        The stateless session manager of ``/mcp/<slug>/code`` (local mode).
    agent_session_manager : object or None
        The stateless JSON session manager of the agent endpoint,
        ``/mcp/<slug>/agent`` (production only; plan 77 section 5.4).
    setup_lock : threading.Lock
        Serializes first-run setup.
    port_change : dict or None
        What the start-up port reconcile did
        (:func:`whygraph.portal.port_change.reconcile_port`), or ``None``.
    instance_lock : InstanceLock or None
        The "one portal per database" advisory lock; ``None`` only for
        test apps that deliberately share a database.
    lock_check_interval : float
        Seconds between liveness checks of ``instance_lock``.
    server : object or None
        The :class:`~whygraph.portal.app.PortalServer` serving this app
        (``None`` under a ``TestClient``); a lost lock sets its
        ``should_exit``.
    on_lock_lost : callable or None
        Called instead when there is no ``server`` (tests).
    startup_error : BaseException or None
        The exception that stopped the lifespan's start, for the CLI's
        exit code.
    builtin_org_id, builtin_org_slug : int, str or None
        Local mode's built-in organization, set by the lifespan
        (:func:`whygraph.portal.orgs.ensure_builtin_org`); ``None`` in
        production.
    identity : IdentityResolver
        What the guard asks for the principal and the org slug;
        :class:`LocalIdentity` by default, :class:`TokenIdentity` (a
        :class:`SessionIdentity` that also reads ``/api/v1`` bearer tokens)
        in production (tests inject their own through
        :func:`whygraph.portal.app.create_portal_app`).
    identity_injected : bool
        Whether ``identity`` was injected (then production keeps it).
    base_url : BaseUrl or None
        Production's validated ``WHYGRAPH_BASE_URL``; ``None`` in local mode.
    bootstrap_secret : str or None
        Production's one-time bootstrap secret, kept only in memory while
        no instance admin exists.
    base_check : list of str or None
        What the base-URL DNS self-check found (production; ``None`` until
        it ran, ``[]`` when healthy).
    github : GitHubOAuth or None
        Production's GitHub sign-in client (M2d-1); ``None`` in local mode.
    github_app : GitHubApp or None
        Production's GitHub App client (M2d-2), when the
        ``WHYGRAPH_GITHUB_APP_*`` variables are set; ``None`` otherwise.
    login_pair, login_email, login_ip : Throttle
        Sign-in **failures** (also wrong current passwords): per
        ``(email, ip_key)`` 5 / 15 min, per email 100 / hour, per
        ``ip_key`` 20 / 15 min (plan section 0.2).
    bootstrap_ip, reset_ip, github_ip : Throttle
        Every attempt, per ``ip_key``: bootstrap and reset 10 / 15 min,
        GitHub sign-in (start and callback, shared) 60 / 15 min.
    member_add_org : Throttle
        Every ``POST /api/org/members`` attempt, per org id: 60 / hour, so
        the route cannot probe which usernames have accounts at scale.
    github_lookup : Throttle
        Anonymous GitHub user lookups (``GET /users/{login}`` retried without
        the OAuth App's credentials after GitHub refused them), instance-wide
        (one key): 50 / hour, under GitHub's anonymous 60 / hour per IP
        (M2f-1 plan section 0.3 #3).
    import_org : Throttle
        GitHub imports that passed the access checks, per org id: 30 / hour
        (M2d-2 plan section 4.12).
    user_tokens : UserTokens
        The import page's GitHub App user tokens, per WhyGraph session, in
        memory only (M2d-2 plan section 4.3).
    webhook_deliveries : DeliveryIds
        The ``X-GitHub-Delivery`` ids of the GitHub App's webhook seen lately,
        so a replayed delivery does nothing (M2d-2 plan section 4.7).
    v1_auth_ip : Throttle
        Failed ``/api/v1`` bearer lookups, per ``ip_key``: 30 / 10 min
        (M2e plan section 4.3); a valid token is never refused by it.
    connect_codes : PendingCodes
        The authorization codes of ``POST /api/connect/authorize`` in
        flight, single use, 60 s (M2e plan section 4.4).
    connect_user : Throttle
        Every ``POST /api/connect/authorize`` attempt, per user id: 30 / hour.
    connect_ip : Throttle
        Failed ``POST /api/connect/token`` exchanges, per ``ip_key``:
        60 / 10 min (a successful exchange is never counted).
    connect_intents : ConnectIntents
        The intents of ``POST /api/projects/{slug}/connect-intent`` in
        flight, single use, 15 min, bound to user, org, project and port;
        they only let the consent page skip its Allow click
        (production-local-connect-ux plan section 7.2).
    connect_intent_user : Throttle
        Every ``POST /api/projects/{slug}/connect-intent``, per user id:
        120 / hour.
    v1_token : Throttle
        ``/api/v1`` status, history and resource reads, per connection
        token: 600 / min (M2e plan section 4.5).
    v1_heavy : Throttle
        ``/api/v1`` evidence and rationale requests, per connection token:
        60 / min.
    v1_in_flight : InFlight
        Evidence and rationale requests running at once, per org id: 2
        (``503 busy`` beyond it).
    endpoint_token : Throttle
        Agent endpoint HTTP requests, per agent token id: 120 / min (plan 77
        section 5.4); the MCP handshake counts too.
    endpoint_in_flight : InFlight
        Agent endpoint tool calls running at once, per agent token id: 4. The
        worker thread gives its slot back, so an abandoned call holds it until
        its thread ends.
    agent_budget : Throttle
        The org and per-member limits on agent LLM spend, per hour: keys
        ``card:<org_id>`` / ``card:<org_id>:<user_id>`` and ``desc:...``
        likewise, each call passing the limit (``hit_all`` counts both or
        neither).
    pending_connects : PendingConnects
        Local mode's started connects, keyed by OAuth ``state``, 10 min
        (M2e plan section 4.8).
    pending_links : PendingLinks
        Local mode's exchanged links waiting for the wizard, 30 min; an
        expired one's token is revoked by the platform routes.
    platform_transport : httpx.BaseTransport or None
        Replaces the network of every
        :class:`~whygraph.portal.platform_client.PlatformHttp` the platform
        routes build (tests plug a fake platform in); ``None`` in a real run.
    link_refresh : LinkRefresh
        The link statuses ``GET /api/projects`` asked to have refreshed; the
        lifespan's status task drains it (M2e plan section 4.11).
    usage_writer : UsageWriter
        The usage ledger's writer thread; the lifespan starts it before the
        runner and stops it after (M2f-2 plan section 4.6).
    spend : SpendBook
        Month-to-date LLM spend per org / project / member, seeded at
        start-up and incremented by every recorded call.
    prices : PriceBook
        Every org's price overrides, loaded at start-up; reload an org with
        :func:`whygraph.portal.usage_store.reload_org_prices` after its
        overrides change.
    budgets : BudgetBook
        Every org's monthly budgets and the alerts already fired, loaded at
        start-up; reload an org with
        :func:`whygraph.portal.budgets.reload_org_budgets` after its budgets,
        members or projects change (M2f-2 plan section 4.7). It is the spend
        book's add hook (threshold alerts) and records alerts on the usage
        writer's thread.
    agent_calls : AgentCallBook
        The agent-call counters (every MCP and ``/api/v1`` data call), flushed
        to ``agent_call_days`` by the lifespan (M2f-3 plan section 4.10).
    repo_cache : RepoListCache
        Each ``(user, installation)``'s GitHub repository list for the
        import's repo search, a minute at a time (M2f-3 plan section 4.8).
    key_test : Throttle
        Key and token tests (M2f-3 plan section 4.13), one hour window, per
        key limits through ``hit_all``: ``("u", org_id, user_id)`` 10 and
        ``("o", org_id)`` 60.
    transfer_export : Throttle
        Project bundle exports (plan 42 section 5.8), one hour window, per
        ``("u", org_id, user_id)``: 10.
    transfer_import : Throttle
        Project bundle imports, dry runs included, one hour window, per key
        limits through ``hit_all``: ``("u", org_id, user_id)`` 20 and
        ``("p", project_id)`` 20.
    transfer_org : InFlight
        Exports and imports running at once, per org id: 1 (``409 busy``
        beyond it).
    transfer_portal : InFlight
        Exports and imports running at once on the whole portal (one
        constant key): 2 (``409 busy`` beyond it).
    model_list : Throttle
        Settings' model listings (plan 36 section 4.1.3), separate from
        ``key_test``, one hour window, per key limits through ``hit_all``:
        ``("u", org_id, user_id)`` 30 and ``("o", org_id)`` 120.
    key_test_transport : httpx.BaseTransport or None
        Replaces the network of the LLM key probe and the model listing
        (:func:`whygraph.portal.key_test.probe_llm_key`,
        :func:`whygraph.portal.model_list.list_llm_models`; tests plug an
        ``httpx.MockTransport`` in); ``None`` in a real run.
    updates : UpdateBook
        The release check's state (plan 43): the switch, the fetched
        release list and the schedule, filled by the lifespan's
        ``_check_for_updates`` loop and read by the routes through
        :func:`whygraph.portal.updates.update_block`.
    update_transport : httpx.BaseTransport or None
        Replaces the network of the release check
        (:func:`whygraph.portal.updates.fetch_into_book`; tests plug an
        ``httpx.MockTransport`` in); ``None`` in a real run.
    """

    def __init__(self, *, port: int, data_dir: Path, runner: ScanRunner) -> None:
        self.port = port
        self.data_dir = data_dir
        self.origins: PortalOrigins | None = None
        self.mode: str | None = None
        self.degraded: str | None = None
        # Platform configuration (plan 59 section 4.13); loaded by `_startup`.
        self.instance_settings = InstanceSettings()
        self.shared_folders: tuple[Path, ...] = ()
        self.file_sharing: str | None = None
        # Read lazily: `platform_transport` is set below, and tests replace
        # it after start-up.
        self.contexts = ContextCache(
            transport=lambda: self.platform_transport,
            embed_sync=self._request_embed_sync,
        )
        self.depth_profiles = DepthProfiles()
        self.migrations = ProjectMigrations()
        self.runner = runner
        self.discovery = DiscoveryCache()
        self.shutdown_event: anyio.Event | None = None
        self.session_manager: Any = None
        self.codegraph_host: Any = None
        self.codegraph_session_manager: Any = None
        self.agent_session_manager: Any = None
        self.setup_lock = threading.Lock()
        self.storage_lock = threading.Lock()
        self.port_change: dict | None = None
        self.instance_lock: InstanceLock | None = None
        self.lock_check_interval = LOCK_CHECK_INTERVAL_SEC
        self.server: Any = None
        self.on_lock_lost: Callable[[], None] | None = None
        self.startup_error: BaseException | None = None
        self.builtin_org_id: int | None = None
        self.builtin_org_slug: str | None = None
        self.identity: IdentityResolver = LocalIdentity(self)
        self.identity_injected = False
        self.base_url: BaseUrl | None = None
        self.bootstrap_secret: str | None = None
        self.base_check: list[str] | None = None
        self.github: GitHubOAuth | None = None
        self.github_app: GitHubApp | None = None
        self.login_pair = Throttle(5, 15 * 60)
        self.login_email = Throttle(100, 60 * 60)
        self.login_ip = Throttle(20, 15 * 60)
        self.bootstrap_ip = Throttle(10, 15 * 60)
        self.reset_ip = Throttle(10, 15 * 60)
        self.github_ip = Throttle(60, 15 * 60)
        self.member_add_org = Throttle(60, 60 * 60)
        self.github_lookup = Throttle(50, 60 * 60)
        self.import_org = Throttle(30, 60 * 60)
        self.user_tokens = UserTokens()
        self.webhook_deliveries = DeliveryIds()
        self.v1_auth_ip = Throttle(30, 10 * 60)
        self.connect_codes = connections.PendingCodes()
        self.connect_user = Throttle(30, 60 * 60)
        self.connect_ip = Throttle(60, 10 * 60)
        self.connect_intents = connections.ConnectIntents()
        self.connect_intent_user = Throttle(120, 60 * 60)
        self.v1_token = Throttle(600, 60)
        self.v1_heavy = Throttle(60, 60)
        self.v1_search = Throttle(60, 60)
        self.v1_in_flight = InFlight(2)
        self.endpoint_token = Throttle(120, 60)
        self.endpoint_in_flight = InFlight(4)
        self.agent_budget = Throttle(0, 60 * 60, max_keys=100_000)
        self.pending_connects = PendingConnects()
        self.pending_links = PendingLinks()
        self.platform_transport: Any = None
        self.link_refresh = LinkRefresh()
        self.usage_writer = UsageWriter()
        self.spend = SpendBook()
        self.prices = PriceBook()
        self.budgets = BudgetBook(self.spend, defer=self.usage_writer.call)
        self.spend.on_add = self.budgets.on_add
        self.agent_calls = AgentCallBook()
        self.repo_cache = RepoListCache()
        self.key_test = Throttle(60, 60 * 60)
        # Project-purpose generations (plan 41): per member and per project.
        self.purpose_generate = Throttle(30, 60 * 60)
        # Suggested-note runs (plan 72): per member and per project.
        self.note_suggest = Throttle(30, 60 * 60)
        # Suggest areas with AI (plan 78): per member and per project.
        self.area_suggest = Throttle(30, 60 * 60)
        # Project transfer (plan 42 D5): bundle exports and imports.
        self.transfer_export = Throttle(10, 60 * 60)
        self.transfer_import = Throttle(20, 60 * 60)
        self.transfer_org = InFlight(1)
        self.transfer_portal = InFlight(2)
        self.model_list = Throttle(120, 60 * 60)
        self.slug_check = Throttle(60, 60)
        self.github_listing: dict[int, tuple[float, bool]] = {}
        self.key_test_transport: Any = None
        self.updates = UpdateBook()
        self.update_transport: Any = None
        self._principal: Any = _UNSET
        self._principal_lock = threading.Lock()
        self._principal_generation = 0

    def _request_embed_sync(self, project_id: int) -> None:
        """The embedding-sync seam of every project context (plan 75 section 5.6).

        What a semantic search calls, through
        ``ProjectContext.request_embed_sync``, when it finds a commit
        without a vector: a System sync, subject to the search backoff.
        """
        search_index.request_sync(self, project_id, reason=search_index.REASON_SEARCH)

    async def resolve_principal(self, scope: Scope) -> Principal | None:
        """Return who the request acts as: in local mode, the single user.

        Parameters
        ----------
        scope : Scope
            The ASGI scope (unused in local mode; M2 reads cookies and
            bearer tokens from it).

        Returns
        -------
        Principal or None
            ``None`` before first-run setup. Cached after the first read;
            :meth:`set_principal` updates it when setup creates the user.
            A load that finishes after a :meth:`set_principal` is
            discarded (a generation counter), so a slow first read can
            never reset the principal setup just created.
        """
        with self._principal_lock:
            cached, generation = self._principal, self._principal_generation
        if cached is not _UNSET:
            return cached
        loaded = await anyio.to_thread.run_sync(_load_local_principal)
        with self._principal_lock:
            if self._principal_generation == generation:
                self._principal = loaded
                return loaded
            return self._principal

    def set_principal(self, principal: Principal | None) -> None:
        """Replace the cached local-mode principal (wins over any load in flight)."""
        with self._principal_lock:
            self._principal = principal
            self._principal_generation += 1


def _load_local_principal() -> Principal | None:
    with get_session() as session:
        user = session.exec(select(User).order_by(User.id)).first()
        if user is None:
            return None
        return principal_of(user)


def principal_of(user: User) -> Principal:
    """Build the :class:`Principal` of a ``users`` row."""
    assert user.id is not None
    return Principal(user_id=user.id, uid=user.uid, display_name=user.display_name)


def portal_state(request: Request) -> PortalState:
    """Return the app's :class:`PortalState`."""
    return request.app.state.portal


async def current_user(request: Request) -> Principal:
    """The principal the guard resolved; ``409 setup required`` before setup.

    Every ``/api`` route except ``GET /api/portal/state`` and
    ``POST /api/portal/setup`` depends on this.

    A connection-token principal (``token_id`` set) never passes: a token
    authenticates ``/api/v1`` only (:func:`v1_user`), never a session route.

    Raises
    ------
    ApiError
        ``409 {"code": "setup_required"}`` when no user exists yet (local
        mode);
        ``401 {"code": "login_required"}`` without a session (production),
        or for a token principal;
        ``401 {"code": "admin_login_required"}`` instead without an admin
        session on a path under ``/api/admin`` (production only; plan 59
        D2), so an unknown admin path asks for the admin sign-in too.
    """
    principal = request.scope.get("state", {}).get("principal")
    if principal is not None and principal.token_id is not None:
        raise ApiError(401, "sign-in required", code="login_required")
    if principal is None:
        if portal_state(request).mode == "production":
            if _is_under(request.scope["path"], "/api/admin"):
                raise ApiError(
                    401, "admin sign-in required", code="admin_login_required"
                )
            raise ApiError(401, "sign-in required", code="login_required")
        raise ApiError(409, "setup required", code="setup_required")
    return principal


_REFUSAL_MESSAGES = {
    "invalid_token": "a valid connection token is required",
    "token_revoked": "this connection token was revoked",
}


def v1_refusal(refusal: connections.Refusal) -> ApiError:
    """The ``401`` (or ``429``) a refused bearer token gets.

    Parameters
    ----------
    refusal : Refusal
        What :class:`TokenIdentity` stored.

    Returns
    -------
    ApiError
        ``401 {"code": "invalid_token"}`` or ``401 {"code":
        "token_revoked", "reason": ...}`` with ``WWW-Authenticate: Bearer
        error="invalid_token"`` (RFC 6750); ``429 {"code": "throttled"}``
        with ``Retry-After``.
    """
    if refusal.code == "throttled":
        return ApiError(
            429,
            "too many attempts; try again later",
            code="throttled",
            headers={"Retry-After": str(refusal.retry_after or 1)},
        )
    extra = {} if refusal.reason is None else {"reason": refusal.reason}
    return ApiError(
        401,
        _REFUSAL_MESSAGES.get(refusal.code, _REFUSAL_MESSAGES["invalid_token"]),
        code=refusal.code,
        headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
        **extra,
    )


async def v1_user(request: Request) -> Principal:
    """The connection-token principal of an ``/api/v1`` request.

    Never answers ``login_required``: a ``/api/v1`` client is a portal, not
    a browser.

    Raises
    ------
    ApiError
        As :func:`v1_refusal`, with the refusal :class:`TokenIdentity`
        stored (``invalid_token`` when there is none, or when the
        principal did not come from a token).
    """
    request_state = request.scope.get("state", {})
    principal = request_state.get("principal")
    if principal is not None and principal.token_id is not None:
        return principal
    raise v1_refusal(request_state.get("token_refusal") or connections.INVALID)


def load_org_access(
    user_id: int, org_slug: str, *, instance_admin: bool = False
) -> OrgAccess | None:
    """Return ``user_id``'s access to the organization ``org_slug``.

    One join of ``organizations`` and ``memberships``, run on every request
    and never cached, so a membership change (or an admin's demotion)
    applies to the next request.

    Parameters
    ----------
    user_id : int
        ``users.id`` of the principal.
    org_slug : str
        The organization slug the request addresses.
    instance_admin : bool, optional
        Whether the principal is an instance admin: without a membership
        they get :attr:`~whygraph.portal.authz.Role.READER`, but only while
        they hold a live reader grant on the org (``revoked_at IS NULL AND
        expires_at > now``; plan 59 D3). Passed by :func:`current_org`,
        ``GET /api/portal/state`` and the scan-event stream's re-check,
        never by the MCP dispatcher.

    Returns
    -------
    OrgAccess or None
        ``None`` when the org does not exist, is soft-deleted (plan 59
        section 4.3.2) or the slug is malformed, or
        the user is neither a member of it nor an instance admin with a
        live reader grant on it - callers answer all of these the same
        way. A real membership wins over ``READER``. Carries ``user_id``,
        the org's ``default_project_role`` (for the project role
        :func:`bind_project` computes), whether the org is ``suspended``
        and, for ``READER``, the grant's ``expires_at`` as ``reader_until``.
    """
    if not is_valid_org_slug(org_slug):
        return None
    with get_session() as session:
        row = session.exec(
            select(
                Organization.id,
                Organization.slug,
                Organization.name,
                Organization.default_project_role,
                Organization.suspended_at,
                Membership.role,
                Membership.welcome_pending,
            )
            .join(Membership, Membership.org_id == Organization.id)
            .where(Organization.slug == org_slug, Membership.user_id == user_id)
            # A soft-deleted org is an unknown one (plan 59 section 4.3.2).
            .where(col(Organization.deleted_at).is_(None))
        ).first()
        reader_until = None
        if row is None and instance_admin:
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            org = session.exec(
                select(
                    Organization.id,
                    Organization.slug,
                    Organization.name,
                    Organization.default_project_role,
                    Organization.suspended_at,
                    func.max(ReaderGrant.expires_at),
                )
                .join(ReaderGrant, col(ReaderGrant.org_id) == col(Organization.id))
                .where(
                    Organization.slug == org_slug,
                    col(Organization.deleted_at).is_(None),
                    col(ReaderGrant.user_id) == user_id,
                    col(ReaderGrant.revoked_at).is_(None),
                    col(ReaderGrant.expires_at) > now,
                )
                .group_by(col(Organization.id))
            ).first()
            if org is not None:
                *org_columns, reader_until = org
                row = (*org_columns, Role.READER.value, False)
    if row is None:
        return None
    org_id, slug, name, default_project_role, suspended_at, role, welcome_pending = row
    return OrgAccess(
        org_id=org_id,
        org_slug=slug,
        org_name=name,
        role=Role(role),
        user_id=user_id,
        default_project_role=default_project_role,
        welcome_pending=bool(welcome_pending),
        reader_until=reader_until,
        suspended=suspended_at is not None,
    )


async def current_org(
    request: Request, principal: Principal = Depends(current_user)
) -> OrgAccess:
    """The caller's access to the organization the guard named.

    FastAPI resolves it once per request, after :func:`current_user` (so
    ``409 setup required`` comes first). An instance admin without a
    membership but with a live reader grant on the org reads it as
    ``reader``: only ``GET`` / ``HEAD``, and each such request writes one
    security event record. Without a grant they are a non-member (``404``).
    A suspended org (plan 59 D6) is read-only for everyone: every other
    method is refused here, whatever the route, so no route checks it
    itself.

    Returns
    -------
    OrgAccess
        The organization and the caller's role in it.

    Raises
    ------
    ApiError
        ``404 {"error": "not found"}`` when the request names no org, the
        org does not exist or the caller is not a member - never saying
        which; ``403 {"code": "forbidden"}`` for a ``reader`` request with
        another method; ``403 {"code": "org_suspended"}``
        (:func:`org_suspended_error`) for any request but ``GET`` /
        ``HEAD`` to a suspended org.
    """
    org_slug = request.scope.get("state", {}).get("org_slug")
    if org_slug is None:
        raise ApiError(404, "not found")
    access = await anyio.to_thread.run_sync(
        partial(
            load_org_access,
            principal.user_id,
            org_slug,
            instance_admin=principal.is_instance_admin,
        )
    )
    if access is None:
        raise ApiError(404, "not found")
    if access.role == Role.READER:
        audit(
            "reader_request",
            request,
            uid=principal.uid,
            org_id=access.org_id,
            org=access.org_slug,
            method=request.method,
            path=request.url.path,
        )
        if request.method not in ("GET", "HEAD"):
            raise ApiError(
                403,
                "instance admins can only read an organization they are not a "
                "member of",
                code="forbidden",
            )
    if access.suspended and request.method not in ("GET", "HEAD"):
        raise org_suspended_error()
    return access


def org_suspended_error() -> ApiError:
    """The ``403 {"code": "org_suspended"}`` of every write to a suspended org (plan 59 D6)."""
    return ApiError(
        403,
        "this organization is suspended: changes, scans and AI features are "
        "paused until a platform administrator lifts the suspension",
        code="org_suspended",
    )


@dataclass(frozen=True)
class BoundProject:
    """A project row snapshot plus its built context.

    Attributes
    ----------
    id, org_id, slug, name, source, remote_url, initialized_at, last_scan_at, created_at
        Copied from the ``projects`` row.
    last_scanned_head : str or None
        ``projects.last_scanned_head`` (written only by an ``ok`` scan).
    stored_root : str
        ``projects.root`` as stored (relative for a GitHub clone).
    root : Path
        The absolute repository root.
    ctx : ProjectContext
        The context bound for the request.
    role : ProjectRole
        The caller's effective role on the project (never ``None``: a
        caller without access is refused before a project is bound).
    org_suspended : bool
        Whether the project's org was suspended when it was bound
        (:attr:`~whygraph.portal.authz.OrgAccess.suspended`).
    """

    id: int
    org_id: int
    slug: str
    name: str
    source: str
    stored_root: str
    root: Path
    remote_url: str | None
    initialized_at: str | None
    last_scan_at: str | None
    last_scanned_head: str | None
    created_at: str
    ctx: ProjectContext
    role: ProjectRole
    org_suspended: bool = False

    @property
    def db_path(self) -> Path:
        """The project's WhyGraph DB (forced to its data-dir path)."""
        db = self.ctx.config.whygraph_db
        assert db is not None, "the portal always sets whygraph_db"
        return Path(db)


def _grant_role(role: str | None) -> ProjectRole | None:
    return None if role is None else ProjectRole(role)


def _lookup(
    org_id: int, slug: str, user_id: int
) -> tuple[Project, ProjectRole | None] | None:
    """The project ``slug`` in ``org_id`` and ``user_id``'s grant on it (one query).

    A soft-deleted project is not found (plan 59 section 4.3.3).
    """
    if not is_valid_slug(slug):
        return None
    with get_session() as session:
        row = session.exec(
            select(Project, ProjectGrant.role)
            .outerjoin(
                ProjectGrant,
                (ProjectGrant.project_id == Project.id)
                & (ProjectGrant.user_id == user_id),
            )
            .where(Project.org_id == org_id, Project.slug == slug)
            .where(col(Project.deleted_at).is_(None))
        ).first()
        if row is None:
            return None
        project, grant = row
        session.expunge(project)
        return project, _grant_role(grant)


def project_role_for(
    db: Session, access: OrgAccess, project_id: int
) -> ProjectRole | None:
    """Re-read the caller's effective role on ``project_id`` from the database.

    A :class:`BoundProject` is a snapshot; this re-reads
    ``projects.restricted`` and the caller's grant (the org default and
    role come from ``access``, so pass a fresh :func:`load_org_access`).

    Parameters
    ----------
    db : Session
        An open portal DB session.
    access : OrgAccess
        The caller's (fresh) access to the project's org.
    project_id : int
        ``projects.id``.

    Returns
    -------
    ProjectRole or None
        The effective role; ``None`` without access or when the project is
        gone, soft-deleted (plan 59 section 4.3.3) or in another org.
    """
    row = db.exec(
        select(Project.restricted, ProjectGrant.role)
        .outerjoin(
            ProjectGrant,
            (ProjectGrant.project_id == Project.id)
            & (ProjectGrant.user_id == access.user_id),
        )
        .where(Project.id == project_id, Project.org_id == access.org_id)
        .where(col(Project.deleted_at).is_(None))
    ).first()
    if row is None:
        return None
    restricted, grant = row
    return effective_project_role(
        access.role, access.default_project_role, restricted, _grant_role(grant)
    )


async def bind_project(
    state: PortalState,
    access: OrgAccess,
    slug: str,
    action: Action,
    *,
    project_id: int | None = None,
) -> BoundProject:
    """Resolve ``slug`` in the caller's org, authorize, build its context.

    The order is load-bearing: the lookup is scoped to ``access.org_id``
    (another org's project is simply not found), the caller's effective
    project role is computed from the same query (the grant join), a
    caller without access gets the very same ``404`` as for an unknown
    slug (a Restricted project cannot be probed), and
    :func:`~whygraph.portal.authz.authorize` runs **before** the context
    is built, so a refused request never reaches
    :meth:`ContextCache.get` (which decrypts the project's secrets).
    No binding and no initialized gate. A *viewer* gets a copy of the
    cached context with ``llm_allowed=False`` and ``llm_block="role"`` (no
    lazy backfill, no generation on a cache miss - M2f-1 plan section 4.6);
    anyone else an exhausted hard-stopped budget covers gets a copy with
    ``llm_allowed=False``, ``llm_block="budget_exceeded"`` and the budget's
    ``llm_block_scope`` (M2f-2 plan section 4.7; the role wins when both
    apply); everyone else gets the cached object itself, which is never
    mutated. A suspended org's project is bound with ``llm_allowed=False``
    and ``llm_block="org_suspended"`` ahead of both rules (plan 59
    section 4.5).

    Parameters
    ----------
    state : PortalState
        The portal state.
    access : OrgAccess
        The caller's access to the request's organization.
    slug : str
        The URL slug.
    action : Action
        What the request does with the project.
    project_id : int, optional
        Require this ``projects.id`` (:func:`bind_v1_project`): another
        project under the slug is ``404`` like an unknown one.

    Returns
    -------
    BoundProject
        The snapshot, its context and the caller's project role.

    Raises
    ------
    ApiError
        ``404`` for a slug unknown (or malformed) in the org, naming
        another project than ``project_id``, or a project the caller has
        no access to (every action, org actions included); ``403``
        (``code="forbidden"``) when the role lacks ``action``; ``400`` when
        the stored config no longer validates.
    """
    found = await anyio.to_thread.run_sync(_lookup, access.org_id, slug, access.user_id)
    if found is None or found[0].id is None:
        raise ApiError(404, f"project {slug!r} not found")
    project, grant = found
    if project_id is not None and project.id != project_id:
        raise ApiError(404, f"project {slug!r} not found")
    role = effective_project_role(
        access.role, access.default_project_role, project.restricted, grant
    )
    if role is None:
        # The same body as an unknown slug: existence must not leak.
        raise ApiError(404, f"project {slug!r} not found")
    authorize(access, action, project, project_role=role)
    try:
        ctx = await state.contexts.aget(project.id)
    except ProjectNotFound as exc:
        raise ApiError(404, f"project {slug!r} not found") from exc
    except ConfigError as exc:
        raise ApiError(400, f"invalid project config: {exc}") from exc
    if access.suspended:
        # Ahead of the role and the budgets (plan 59 section 4.5): every
        # spending surface reads llm_allowed, not llm_block.
        ctx = dataclasses.replace(ctx, llm_allowed=False, llm_block="org_suspended")
    elif role is ProjectRole.VIEWER:
        ctx = dataclasses.replace(ctx, llm_allowed=False, llm_block="role")
    else:
        # Re-read on every bind, so raising a budget (or a new month) lifts
        # the stop on the next request (M2f-2 plan section 4.7).
        blocked = state.budgets.blocked_scope(
            project.org_id, project.id, access.user_id
        )
        if blocked is not None:
            ctx = dataclasses.replace(
                ctx,
                llm_allowed=False,
                llm_block="budget_exceeded",
                llm_block_scope=blocked,
            )
    return bound_from(project, ctx, role, org_suspended=access.suspended)


def bound_from(
    project: Project,
    ctx: ProjectContext,
    role: ProjectRole,
    *,
    org_suspended: bool = False,
) -> BoundProject:
    """Snapshot a loaded ``projects`` row with its context and the caller's role."""
    assert project.id is not None
    return BoundProject(
        id=project.id,
        org_id=project.org_id,
        slug=project.slug,
        name=project.name,
        source=project.source,
        stored_root=project.root,
        root=resolve_root(project),
        remote_url=project.remote_url,
        initialized_at=project.initialized_at,
        last_scan_at=project.last_scan_at,
        last_scanned_head=project.last_scanned_head,
        created_at=project.created_at,
        ctx=ctx,
        role=role,
        org_suspended=org_suspended,
    )


def unsafe_path_error(exc: UnsafePathError) -> ApiError:
    """The ``409 {"code": "unsafe_path"}`` for a refused project path (repository or data dir)."""
    return ApiError(
        409,
        f"refusing to use {exc}: WhyGraph never opens a project's files "
        "through a symbolic link",
        code="unsafe_path",
        path=str(exc.path),
    )


def checked_db_paths(project: BoundProject) -> None:
    """Refuse (``409 unsafe_path``) a project whose DB paths are symlinked.

    The repository's paths always; the data-dir WhyGraph DB for every
    project but a linked one, which has none.

    Raises
    ------
    ApiError
        ``409 {"code": "unsafe_path"}`` - see
        :func:`whygraph.portal.paths.check_project_paths` and
        :func:`whygraph.portal.paths.check_project_db`.
    """
    try:
        check_project_paths(project.root)
        if project.source != "platform":
            check_project_db(data_dir(), project.db_path)
    except UnsafePathError as exc:
        raise unsafe_path_error(exc) from exc


def _checked_db_present(project: BoundProject) -> bool:
    """Run :func:`checked_db_paths`, then say whether the DB file exists."""
    checked_db_paths(project)
    return project.db_path.is_file()


async def require_initialized(state: PortalState, project: BoundProject) -> None:
    """Gate on Initialize, then migrate the project DB once (``409`` otherwise).

    Parameters
    ----------
    state : PortalState
        The portal state (owns the migration memo).
    project : BoundProject
        The resolved project.

    Raises
    ------
    ApiError
        ``409 {"code": "not_initialized"}`` when ``initialized_at`` is
        unset or the DB file is missing - the DB is then never created;
        ``409 {"code": "unsafe_path"}`` when a DB path is a symlink
        (checked first, before anything follows it).
    """
    db_present = await anyio.to_thread.run_sync(_checked_db_present, project)
    if project.source == "platform":
        # A linked project has no local WhyGraph DB: only Initialize gates it,
        # and a leftover whygraph.db is neither required nor migrated.
        if project.initialized_at is None:
            raise ApiError(409, "not initialized", code="not_initialized")
        return
    if project.initialized_at is None or not db_present:
        raise ApiError(409, "not initialized", code="not_initialized")
    try:
        await anyio.to_thread.run_sync(state.migrations.ensure, project.ctx)
    except UnsafePathError as exc:
        raise unsafe_path_error(exc) from exc


def _usage_binding(
    request: Request,
    project: BoundProject,
    source: str | None,
    *,
    org_slug: str,
    user_id: int,
    connection_id: int | None = None,
    client_name: str | None = None,
) -> ContextManager[Any]:
    """The usage sink binding of a request (nothing when ``source`` is ``None``)."""
    if source is None:
        return contextlib.nullcontext()
    principal = request.scope.get("state", {}).get("principal")
    return use_usage_sink(
        usage_sink_for(
            portal_state(request),
            project,
            source=source,
            org_slug=org_slug,
            principal=principal,
            user_id=user_id,
            connection_id=connection_id,
            client_name=client_name,
        )
    )


def project_access(
    action: Action, *, usage_source: str | None = None
) -> Callable[..., AsyncIterator[BoundProject]]:
    """Build the dependency that binds ``{slug}`` for a route doing ``action``.

    Parameters
    ----------
    action : Action
        The route's action (also stored as ``whygraph_action`` on the
        returned function, for the route-inventory test).
    usage_source : str, optional
        Bind a usage-ledger sink with this source (``"explorer"``,
        ``"chat"``) beside the project, charging the caller for any LLM
        call the route makes (M2f-2 plan section 4.5). ``None`` (the
        default) binds none: the route does not spend.

    Returns
    -------
    callable
        An ``async`` generator dependency yielding the
        :class:`BoundProject`, its context bound until the request ends.
        ``404`` / ``403`` / ``400`` as :func:`bind_project`.
    """

    async def dependency(
        slug: str, request: Request, access: OrgAccess = Depends(current_org)
    ) -> AsyncIterator[BoundProject]:
        project = await bind_project(portal_state(request), access, slug, action)
        usage = _usage_binding(
            request,
            project,
            usage_source,
            org_slug=access.org_slug,
            user_id=access.user_id,
        )
        with use_project(project.ctx), usage:
            yield project

    dependency.whygraph_action = action  # type: ignore[attr-defined]
    return dependency


def project_db_access(
    action: Action,
    *,
    guard: Callable[[BoundProject], None] | None = None,
    usage_source: str | None = None,
) -> Callable[..., AsyncIterator[BoundProject]]:
    """:func:`project_access` plus the initialized gate and the migration.

    Its own closure rather than a ``Depends`` on :func:`project_access`,
    so a route binds its project exactly once.

    Parameters
    ----------
    action : Action
        The route's action (also stored as ``whygraph_action``).
    guard : callable, optional
        One more refusal, run with the bound project **before** the
        initialized gate - so it answers for a project that has no local
        database at all. The Explorer and Chat mounts pass
        :func:`whygraph.portal.routes.linked_guard` here, because a linked
        project's Explorer and Chat live on its platform (M2e plan
        section 4.11).
    usage_source : str, optional
        As for :func:`project_access`: the Explorer data and Generate
        mounts pass ``"explorer"``, the Chat mount ``"chat"``.

    Returns
    -------
    callable
        An ``async`` generator dependency yielding the (bound,
        initialized, migrated) :class:`BoundProject`; ``409`` as
        :func:`require_initialized`.
    """

    async def dependency(
        slug: str, request: Request, access: OrgAccess = Depends(current_org)
    ) -> AsyncIterator[BoundProject]:
        state = portal_state(request)
        project = await bind_project(state, access, slug, action)
        usage = _usage_binding(
            request,
            project,
            usage_source,
            org_slug=access.org_slug,
            user_id=access.user_id,
        )
        with use_project(project.ctx), usage:
            if guard is not None:
                guard(project)
            await require_initialized(state, project)
            request.state.bound_project = project
            yield project

    dependency.whygraph_action = action  # type: ignore[attr-defined]
    return dependency


def bound_project(request: Request) -> BoundProject:
    """The :class:`BoundProject` that :func:`project_db_access` bound for ``request``.

    A router-level dependency does not hand its value to the handler, so
    :func:`project_db_access` also leaves the project on ``request.state``.

    Parameters
    ----------
    request : Request
        The request of a route mounted under :func:`project_db_access`.

    Returns
    -------
    BoundProject
        The project the request is bound to.

    Raises
    ------
    RuntimeError
        When no project was bound (a mounting bug, never a client error).
    """
    project = getattr(request.state, "bound_project", None)
    if project is None:
        raise RuntimeError("no project is bound to this request")
    return project


async def bind_v1_project(
    state: PortalState,
    principal: Principal,
    org_slug: str | None,
    slug: str,
    action: Action,
    *,
    allow_suspended: bool = False,
) -> BoundProject:
    """Bind the one project a connection token reaches (``/api/v1``).

    :func:`bind_project` with three differences: the org access is loaded
    with ``instance_admin=False`` (the ``reader`` fallback never applies
    to a token), the project must be the token's by **id** - a project
    deleted and re-created under the same slug is unreachable - and a
    suspended org refuses every call (plan 59 D6), reads included.

    Parameters
    ----------
    state : PortalState
        The portal state.
    principal : Principal
        The :func:`v1_user` principal (``token_project_id`` set).
    org_slug : str or None
        The org the request's ``Host`` names.
    slug : str
        The URL slug.
    action : Action
        What the request does with the project.
    allow_suspended : bool, optional
        Bind a suspended org's project too: only a machine giving up its
        own token (``DELETE /api/v1/projects/{slug}/token``, plan 59 D35).

    Returns
    -------
    BoundProject
        The snapshot and context.

    Raises
    ------
    ApiError
        ``404`` outside the token's org or project (never saying which);
        ``403`` / ``400`` as :func:`bind_project`; ``403 org_suspended``
        when the token's org is suspended (unless ``allow_suspended``).
    """
    if org_slug is None or principal.token_project_id is None:
        raise ApiError(404, "not found")
    access = await anyio.to_thread.run_sync(
        partial(load_org_access, principal.user_id, org_slug, instance_admin=False)
    )
    if access is None:
        raise ApiError(404, "not found")
    project = await bind_project(
        state, access, slug, action, project_id=principal.token_project_id
    )
    if access.suspended and not allow_suspended:
        raise org_suspended_error()
    return project


def _v1_usage(
    request: Request, project: BoundProject, principal: Principal
) -> ContextManager[Any]:
    """The ``/api/v1`` usage binding: source ``agent``, the token's owner and machine."""
    return _usage_binding(
        request,
        project,
        "agent",
        org_slug=request.scope.get("state", {}).get("org_slug") or "",
        user_id=principal.user_id,
        connection_id=principal.token_id,
        client_name=principal.token_client_name,
    )


def v1_project_access(
    action: Action,
    *,
    allow_suspended: bool = False,
) -> Callable[..., AsyncIterator[BoundProject]]:
    """Build the dependency that binds ``{slug}`` for an ``/api/v1`` route doing ``action``.

    Parameters
    ----------
    action : Action
        The route's action (also stored as ``whygraph_action``).
    allow_suspended : bool, optional
        As for :func:`bind_v1_project`: only the token self-revoke passes
        it (plan 59 D35).

    Returns
    -------
    callable
        An ``async`` generator dependency yielding the
        :class:`BoundProject`, its context bound until the request ends:
        ``401`` / ``429`` as :func:`v1_user`, then ``404`` / ``403`` /
        ``400`` as :func:`bind_v1_project`. No initialized gate. A
        usage-ledger sink (source ``agent``, the connection and its
        machine) is bound beside the project.
    """

    async def dependency(
        slug: str, request: Request, principal: Principal = Depends(v1_user)
    ) -> AsyncIterator[BoundProject]:
        org_slug = request.scope.get("state", {}).get("org_slug")
        project = await bind_v1_project(
            portal_state(request),
            principal,
            org_slug,
            slug,
            action,
            allow_suspended=allow_suspended,
        )
        with use_project(project.ctx), _v1_usage(request, project, principal):
            yield project

    dependency.whygraph_action = action  # type: ignore[attr-defined]
    return dependency


def v1_project_db_access(
    action: Action,
) -> Callable[..., AsyncIterator[BoundProject]]:
    """:func:`v1_project_access` plus the initialized gate (the ``/api/v1`` data routes).

    Its own closure, as :func:`project_db_access` is, so a route binds its
    project exactly once.

    Parameters
    ----------
    action : Action
        The route's action (also stored as ``whygraph_action``).

    Returns
    -------
    callable
        An ``async`` generator dependency yielding the (bound,
        initialized, migrated) :class:`BoundProject`: ``401`` / ``429`` /
        ``404`` / ``403`` / ``400`` as :func:`v1_project_access`, then
        ``409`` as :func:`require_initialized`.
    """

    async def dependency(
        slug: str, request: Request, principal: Principal = Depends(v1_user)
    ) -> AsyncIterator[BoundProject]:
        state = portal_state(request)
        org_slug = request.scope.get("state", {}).get("org_slug")
        project = await bind_v1_project(state, principal, org_slug, slug, action)
        with use_project(project.ctx), _v1_usage(request, project, principal):
            await require_initialized(state, project)
            yield project

    dependency.whygraph_action = action  # type: ignore[attr-defined]
    return dependency


def org_access(action: Action) -> Callable[..., Awaitable[OrgAccess]]:
    """Build the dependency of a portal-level route doing ``action``.

    Parameters
    ----------
    action : Action
        The route's action (also stored as ``whygraph_action``).

    Returns
    -------
    callable
        An ``async`` dependency returning the caller's
        :class:`~whygraph.portal.authz.OrgAccess` once
        :func:`~whygraph.portal.authz.authorize` passed: ``404`` outside
        the org (:func:`current_org`), ``403`` for a role without
        ``action``.

    Raises
    ------
    ValueError
        At build time (import), for a project action: those need a bound
        project (:func:`project_access`).
    """
    if action in PROJECT_ACTIONS:
        raise ValueError(f"{action} is a project action; use project_access()")

    async def dependency(access: OrgAccess = Depends(current_org)) -> OrgAccess:
        authorize(access, action)
        return access

    dependency.whygraph_action = action  # type: ignore[attr-defined]
    return dependency


def require_production(request: Request) -> None:
    """Refuse (``404``) unless the portal runs in production mode.

    Raises
    ------
    ApiError
        ``404 {"error": "not found"}`` in local (or degraded) mode.
    """
    if portal_state(request).mode != "production":
        raise ApiError(404, "not found")


def require_local(request: Request) -> None:
    """Refuse (``404``) unless the portal runs in local mode.

    The gate of the connected portal's own routes (``/api/platform/*``,
    M2e plan section 4.8): a production platform never links to another
    one. Declared on the router, before :func:`current_user`, so production
    answers ``404`` on every host, signed in or not.

    Raises
    ------
    ApiError
        ``404 {"error": "not found"}`` in production (or degraded) mode.
    """
    if portal_state(request).mode != "local":
        raise ApiError(404, "not found")


def require_base_host(request: Request) -> None:
    """Refuse (``404``) unless the request addresses the base host.

    Raises
    ------
    ApiError
        ``404 {"error": "not found"}`` on an org host.
    """
    if request.scope.get("state", {}).get("host_kind") != "base":
        raise ApiError(404, "not found")


def require_mode_and_host(
    host: Literal["any", "base"],
) -> Callable[..., Awaitable[None]]:
    """Build the gate of a production-only route.

    Declared **before** :func:`current_user` in a dependency's parameters
    (FastAPI solves them in order), so a wrong mode or host is a ``404``
    rather than a ``401`` / ``403``.

    Parameters
    ----------
    host : {"any", "base"}
        Which hosts serve the route.

    Returns
    -------
    callable
        An ``async`` dependency: :func:`require_production`, then for
        ``"base"`` :func:`require_base_host`.
    """

    async def gate(request: Request) -> None:
        require_production(request)
        if host == "base":
            require_base_host(request)

    return gate


def user_access(
    host: Literal["any", "base"] = "any",
) -> Callable[..., Awaitable[Principal]]:
    """Build the dependency of a route acting on the caller's own account.

    Parameters
    ----------
    host : {"any", "base"}, optional
        Which hosts serve the route (``"base"`` for org creation).

    Returns
    -------
    callable
        An ``async`` dependency returning the :class:`Principal`
        (``whygraph_action`` = ``user.self``): ``404`` outside production
        or on a wrong host, then ``401`` without a session.
    """

    async def dependency(
        _gate: None = Depends(require_mode_and_host(host)),
        principal: Principal = Depends(current_user),
    ) -> Principal:
        return principal

    dependency.whygraph_action = Action.USER_SELF  # type: ignore[attr-defined]
    return dependency


def instance_access() -> Callable[..., Awaitable[Principal]]:
    """Build the dependency of an instance-admin route (base host only).

    Returns
    -------
    callable
        An ``async`` dependency returning the :class:`Principal`
        (``whygraph_action`` = ``instance.admin``): ``404`` outside
        production or on an org host, ``401 {"code":
        "admin_login_required"}`` without an admin session (an everyday
        session never opens an admin route; plan 59 D2), ``403 {"code":
        "forbidden"}`` unless that session belongs to an instance admin
        (defence in depth: an admin-kind lookup already requires the flag).
    """

    async def dependency(
        _gate: None = Depends(require_mode_and_host("base")),
        principal: Principal = Depends(current_user),
    ) -> Principal:
        if principal.session_kind != "admin":
            raise ApiError(401, "admin sign-in required", code="admin_login_required")
        if not principal.is_instance_admin:
            raise ApiError(
                403,
                f"only instance admins can {Action.INSTANCE_ADMIN}",
                code="forbidden",
                action=str(Action.INSTANCE_ADMIN),
            )
        return principal

    dependency.whygraph_action = Action.INSTANCE_ADMIN  # type: ignore[attr-defined]
    return dependency


__all__ = [
    "ApiError",
    "BoundProject",
    "IdentityResolver",
    "LocalIdentity",
    "PortalState",
    "SessionIdentity",
    "TokenIdentity",
    "V1_META",
    "V1_PREFIX",
    "bearer_token",
    "bind_project",
    "bind_v1_project",
    "bound_from",
    "checked_db_paths",
    "current_org",
    "current_user",
    "instance_access",
    "is_bearer_path",
    "load_org_access",
    "org_access",
    "portal_state",
    "principal_of",
    "project_access",
    "project_db_access",
    "project_role_for",
    "require_base_host",
    "require_initialized",
    "require_local",
    "require_mode_and_host",
    "require_production",
    "unsafe_path_error",
    "user_access",
    "v1_project_access",
    "v1_project_db_access",
    "v1_refusal",
    "v1_user",
]
