"""The agent endpoint, ``/mcp/<slug>/agent``: Chat's tools for an outside agent (plan 77).

A second MCP surface, separate from ``/mcp/<slug>`` and production only. A
project admin turns it on and issues agent tokens
(:mod:`whygraph.portal.agent_tokens`); a server-side caller then sends
``Authorization: Bearer wga_...`` and calls a read-only subset of the Chat
tools (:mod:`whygraph.chat.endpoint`) through one stateless Streamable HTTP
session manager that answers with JSON bodies.

* **Gate.** :class:`AgentEndpointDispatcher` trusts only the bearer header:
  the principal the guard resolved from a cookie is ignored, so a signed-in
  browser gives no access. The checks run in a fixed order (plan 77
  section 5.4): the token, its org host and project slug and its rate limit
  come before anything about the project, so a caller without a valid token
  learns nothing about one.
* **Binding.** The project is bound as a **viewer** through
  :func:`~whygraph.portal.deps.bound_from` with
  :func:`~whygraph.chat.endpoint.endpoint_context`'s no-spend context
  (keyword search, no LLM, no embedding sync), with no acting user and no
  usage sink: nothing a call does can spend, so nothing is metered or
  counted.
* **Server.** :func:`build_agent_server` registers a raw ``tools/call``
  handler rather than the SDK decorator, which caches the tool list for the
  whole server while two projects may differ in the file-reading switch.
  Each call takes a per-token in-flight slot, runs in a worker thread under
  a deadline (:data:`CALL_DEADLINE_SECONDS`) that abandons the thread, and
  the thread itself gives the slot back when it ends. One ``INFO`` line per
  call names the token uid, the tool, the outcome and the duration - never
  an argument.
"""

from __future__ import annotations

import contextvars
import json
import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import anyio
import anyio.to_thread
import mcp.types as types
from mcp.server.lowlevel import Server
from mcp.shared.exceptions import McpError
from starlette.types import Receive, Scope, Send

from whygraph.chat.endpoint import (
    ENDPOINT_INSTRUCTIONS,
    INTERNAL_ERROR_TEXT,
    endpoint_context,
    endpoint_specs,
    run_endpoint_tool,
)
from whygraph.core.config import ConfigError
from whygraph.core.context import use_actor, use_project
from whygraph.core.safe_paths import UnsafePathError

from . import agent_tokens
from .authz import ProjectRole
from .context import ProjectNotFound
from .db import get_session
from .deps import (
    ApiError,
    BoundProject,
    PortalState,
    bearer_token,
    bound_from,
    org_suspended_error,
    require_initialized,
)
from .mcp_mount import capped_receive, mcp_not_found
from .throttle import InFlight, ip_key

_log = logging.getLogger(__name__)

SERVER_NAME = "whygraph-agent"
"""The MCP server name the agent endpoint announces."""

CALL_DEADLINE_SECONDS: float = 10
"""How long one tool call may run before the caller gets the timed-out error."""

THREAD_TOKENS = 8
"""Tool calls the endpoint waits for at once, portal-wide.

Not a bound on threads: a call abandoned at the deadline gives its place
back while its thread still runs. The bound on such threads is the in-flight
cap, which the thread itself holds until it ends (4 for each token).
"""

# A dedicated pool, as ``mcp/server.py``'s: slow endpoint calls must not
# exhaust anyio's default limiter, which every sync HTTP handler shares.
_ENDPOINT_LIMITER = anyio.CapacityLimiter(THREAD_TOKENS)

BUSY_TEXT = "too many calls in flight for this token; retry"
"""The error result of a call over the per-token in-flight cap."""

TIMEOUT_TEXT = "timed out after {seconds} seconds; try again or narrow the question"
"""The error result of a call past :data:`CALL_DEADLINE_SECONDS`."""

_AUTH_HEADERS = {"WWW-Authenticate": 'Bearer error="invalid_token"'}


@dataclass(frozen=True)
class EndpointScope:
    """What one agent-endpoint request may do, bound for its MCP handlers.

    Attributes
    ----------
    files : bool
        Whether the project allows file reading (``read_file`` and
        ``list_dir`` are served).
    token_id : int
        ``agent_tokens.id`` - the in-flight cap's key.
    token_uid : str
        ``agent_tokens.uid`` - what the call log names.
    """

    files: bool
    token_id: int
    token_uid: str


_endpoint_scope: contextvars.ContextVar[EndpointScope | None] = contextvars.ContextVar(
    "whygraph_agent_endpoint_scope", default=None
)


@contextmanager
def use_endpoint_scope(scope: EndpointScope) -> Iterator[None]:
    """Bind ``scope`` for the duration of a block (the MCP handlers read it).

    Parameters
    ----------
    scope : EndpointScope
        The request's token and file-reading switch.
    """
    token = _endpoint_scope.set(scope)
    try:
        yield
    finally:
        _endpoint_scope.reset(token)


def _error_text(message: str) -> str:
    return json.dumps({"error": message})


_SDK_REQUEST_TEXT = ("Failed to validate request:", "Message that failed validation:")


class _NoRequestText(logging.Filter):
    """Keep a refused request's text out of the log under the agent endpoint.

    The MCP SDK logs a request it cannot validate, with the offending value,
    on the root logger; for this endpoint that value is a caller's argument,
    which is never logged. Other MCP endpoints keep the SDK's line.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if (
            _endpoint_scope.get() is not None
            and isinstance(record.msg, str)
            and record.msg.startswith(_SDK_REQUEST_TEXT)
        ):
            record.msg = "agent endpoint: a request failed validation"
            record.args = ()
        return True


def _hide_request_text() -> None:
    """Install :class:`_NoRequestText` on the root logger, once."""
    root = logging.getLogger()
    if not any(isinstance(f, _NoRequestText) for f in root.filters):
        root.addFilter(_NoRequestText())


class _Slot:
    """One taken in-flight slot, given back exactly once.

    The worker thread gives it back when it ends (:meth:`finish`), so an
    abandoned call holds it until its thread is done. When the deadline or
    a cancellation ends the wait before the thread started the call, the
    handler gives it back (:meth:`drop`) and the thread, if it still
    starts, runs nothing.
    """

    __slots__ = ("_book", "_key", "_lock", "_state")

    def __init__(self, book: InFlight, key: int) -> None:
        self._book = book
        self._key = key
        self._lock = threading.Lock()
        self._state = "pending"

    def start(self) -> bool:
        """Mark the call started; ``False`` when the handler already dropped it."""
        with self._lock:
            if self._state != "pending":
                return False
            self._state = "running"
            return True

    def finish(self) -> None:
        """Give the slot back after the call ran (the worker thread's ``finally``)."""
        with self._lock:
            self._state = "done"
        self._book.release(self._key)

    def drop(self) -> None:
        """Give the slot back when the call never started; otherwise do nothing."""
        with self._lock:
            if self._state != "pending":
                return
            self._state = "dropped"
        self._book.release(self._key)


def build_agent_server(state: PortalState) -> Server:
    """Build one app's low-level ``whygraph-agent`` MCP server.

    Parameters
    ----------
    state : PortalState
        Read at call time for ``endpoint_in_flight``.

    Returns
    -------
    mcp.server.lowlevel.Server
        ``tools/list`` from :func:`~whygraph.chat.endpoint.endpoint_specs`
        for the bound :class:`EndpointScope`, and a directly registered
        ``tools/call`` handler; no resources or prompts (``-32601``).
    """
    _hide_request_text()
    server: Server = Server(SERVER_NAME, instructions=ENDPOINT_INSTRUCTIONS)

    @server.list_tools()
    async def _list_tools() -> list[types.Tool]:
        scope = _endpoint_scope.get()
        if scope is None:
            return []
        return [
            types.Tool(
                name=spec.name,
                description=spec.description,
                inputSchema=spec.parameters,
                annotations=types.ToolAnnotations(readOnlyHint=True),
            )
            for spec in endpoint_specs(files=scope.files)
        ]

    async def _call_tool(req: types.CallToolRequest) -> types.ServerResult:
        name = req.params.name
        scope = _endpoint_scope.get()
        served = (
            ()
            if scope is None
            else tuple(spec.name for spec in endpoint_specs(files=scope.files))
        )
        if scope is None or name not in served:
            raise McpError(
                types.ErrorData(
                    code=types.INVALID_PARAMS, message=f"Unknown tool: {name[:128]}"
                )
            )
        arguments: dict[str, Any] = dict(req.params.arguments or {})
        files = scope.files
        started = time.monotonic()
        book = state.endpoint_in_flight
        text: str | None = None
        outcome: str
        if not book.try_acquire(scope.token_id):
            text, outcome = _error_text(BUSY_TEXT), "busy"
        else:
            slot = _Slot(book, scope.token_id)
            context = contextvars.copy_context()

            def work() -> tuple[str, str] | None:
                if not slot.start():
                    return None
                try:
                    return context.run(run_endpoint_tool, name, arguments, files=files)
                except Exception as exc:  # noqa: BLE001 -- never a stack trace to the caller
                    _log.error(
                        "agent endpoint: %s failed on the server (%s)",
                        name,
                        type(exc).__name__,
                    )
                    return _error_text(INTERNAL_ERROR_TEXT), "internal"
                finally:
                    slot.finish()

            seconds = CALL_DEADLINE_SECONDS
            try:
                with anyio.move_on_after(seconds) as deadline:
                    result = await anyio.to_thread.run_sync(
                        work, abandon_on_cancel=True, limiter=_ENDPOINT_LIMITER
                    )
                    if result is not None:
                        text, outcome = result
            finally:
                slot.drop()
            if deadline.cancelled_caught or text is None:
                text = _error_text(TIMEOUT_TEXT.format(seconds=f"{seconds:g}"))
                outcome = "timeout"
        _log.info(
            "agent endpoint call: token=%s tool=%s outcome=%s duration_ms=%d",
            scope.token_uid,
            name,
            outcome,
            round((time.monotonic() - started) * 1000),
        )
        return types.ServerResult(
            types.CallToolResult(
                content=[types.TextContent(type="text", text=text)],
                isError=outcome != "ok",
            )
        )

    server.request_handlers[types.CallToolRequest] = _call_tool
    return server


def _lookup(raw: str) -> agent_tokens.AgentAccess | agent_tokens.Refusal:
    """Look ``raw`` up in one committing session (an ``idle`` refusal writes)."""
    with get_session() as db:
        return agent_tokens.lookup(db, raw)


def _invalid_token() -> ApiError:
    """The ``401`` of a missing, unknown, refused or mismatched token (rows 2-4)."""
    return ApiError(
        401,
        "a valid agent token is required",
        code="invalid_token",
        headers=dict(_AUTH_HEADERS),
    )


def _throttled(retry: int) -> ApiError:
    return ApiError(
        429,
        "too many requests; try again later",
        code="throttled",
        headers={"Retry-After": str(retry)},
    )


def _unavailable() -> ApiError:
    """Row 9b: a fixed answer, never an exception's text or a path."""
    return ApiError(503, "the project is not available")


class AgentEndpointDispatcher:
    """ASGI endpoint of ``/mcp/{slug}/agent``: authenticate, bind, hand to the agent manager.

    The checks, in this order (plan 77 section 5.4; each answers before
    the next runs):

    1. Production mode with a running agent manager, else ``404``.
    2. One ``Authorization: Bearer`` header, else ``401 invalid_token``.
    3. The token's lookup; on a refusal only, the per-address failure
       throttle (``429 throttled``), else ``401 invalid_token``.
    4. The request's org host and the path's slug are the token's, else
       ``401 invalid_token``.
    5. The per-token request limit, else ``429 throttled``.
    6. ``POST``, else ``405`` with ``Allow: POST``.
    7. The org is not suspended, else ``403 org_suspended``.
    8. The project's agent endpoint is on, else ``403 agent_endpoint_off``.
    9. The project's context (``404`` when the project is gone; ``503``
       without a reason when its config or a path is refused).
    10. The Initialize gate (``409 not_initialized``).
    11. A body of at most 1 MiB, else ``413``.

    Parameters
    ----------
    state : PortalState
        The portal state (``agent_session_manager`` is set in production).
    """

    def __init__(self, state: PortalState) -> None:
        self.state = state

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        state = self.state
        if state.mode != "production" or state.agent_session_manager is None:
            await mcp_not_found(scope)(scope, receive, send)
            return
        try:
            access = await self._authenticate(scope)
            bound = await self._bind(scope, access)
            receive = await capped_receive(scope, receive)
        except ApiError as exc:
            await exc.response()(scope, receive, send)
            return
        except _NotFound:
            await mcp_not_found(scope)(scope, receive, send)
            return
        if agent_tokens.is_stale(access):
            await anyio.to_thread.run_sync(agent_tokens.touch, access.token_id)
        endpoint_scope = EndpointScope(
            files=bool(access.project.agent_endpoint_files),
            token_id=access.token_id,
            token_uid=access.uid,
        )
        with (
            use_project(bound.ctx),
            use_actor(None),
            use_endpoint_scope(endpoint_scope),
        ):
            await state.agent_session_manager.handle_request(scope, receive, send)

    async def _authenticate(self, scope: Scope) -> agent_tokens.AgentAccess:
        """Rows 2 to 5: the header, the lookup, the tenancy, the request limit."""
        state = self.state
        raw = bearer_token(scope)
        if raw is None:
            raise _invalid_token()
        found = await anyio.to_thread.run_sync(_lookup, raw)
        if not isinstance(found, agent_tokens.AgentAccess):
            key = ip_key(scope)
            retry = state.v1_auth_ip.check(key)
            if retry is not None:
                raise _throttled(retry)
            state.v1_auth_ip.record(key)
            raise _invalid_token()
        org_slug = scope.get("state", {}).get("org_slug")
        path_slug = scope.get("path_params", {}).get("slug")
        if org_slug != found.org_slug or path_slug != found.project.slug:
            raise _invalid_token()
        retry = state.endpoint_token.hit(found.token_id)
        if retry is not None:
            raise _throttled(retry)
        return found

    async def _bind(
        self, scope: Scope, access: agent_tokens.AgentAccess
    ) -> BoundProject:
        """Rows 6 to 10: the method, the org, the switch, the context, Initialize."""
        state = self.state
        if scope.get("method") != "POST":
            raise ApiError(
                405, "method not allowed; use POST", headers={"Allow": "POST"}
            )
        if access.org_suspended:
            raise org_suspended_error()
        project = access.project
        if not project.agent_endpoint:
            raise ApiError(
                403,
                "the agent endpoint is off for this project",
                code="agent_endpoint_off",
            )
        assert project.id is not None
        try:
            ctx = await state.contexts.aget(project.id)
        except ProjectNotFound as exc:
            raise _NotFound() from exc
        except (ConfigError, UnsafePathError):
            raise _unavailable() from None
        bound = bound_from(
            project, endpoint_context(ctx), ProjectRole.VIEWER, org_suspended=False
        )
        try:
            await require_initialized(state, bound)
        except ApiError as exc:
            if exc.code == "unsafe_path":
                raise _unavailable() from None
            raise
        except UnsafePathError:
            raise _unavailable() from None
        return bound


class _NotFound(Exception):
    """Row 9: the project row is gone; answered with :func:`mcp_not_found`."""


__all__ = [
    "BUSY_TEXT",
    "CALL_DEADLINE_SECONDS",
    "SERVER_NAME",
    "THREAD_TOKENS",
    "TIMEOUT_TEXT",
    "AgentEndpointDispatcher",
    "EndpointScope",
    "build_agent_server",
    "use_endpoint_scope",
]
