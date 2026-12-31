"""The ``/api/chat/*`` routes — session CRUD plus the streaming turn.

Every handler is a **sync** ``def``, same contract as
:mod:`whygraph.serve.routes`: FastAPI runs it in the threadpool, so each
request gets its own thread and its own ``get_session()``. The streaming
endpoint is a sync *generator* wrapped in a ``StreamingResponse`` — FastAPI
iterates sync generators in the threadpool too, so SSE arrives without
introducing async anywhere, without ``sse-starlette``, and without a
WebSocket.

Two consequences of streaming shape the error contract:

* **HTTP status is committed before the first token.** A provider failure
  mid-stream therefore cannot be a 4xx/5xx; it is an in-band ``error``
  frame, and the frontend treats that as terminal.
* **The client can vanish mid-turn.** Rows are persisted *as each turn
  completes* rather than all at once at the end, so a disconnect loses at
  most the in-flight assistant turn and never leaves a user message with no
  visible reply.

This module is where the harness meets persistence: the harness yields
events and knows nothing about rows; this router owns every read and write.

Sessions are **per user** on a production host: each row records its
creator's ``users.uid`` (``owner_uid``), and the list and every
``/sessions/{id}`` route see only the caller's own rows - another user's
session (or an ownerless one) is a plain ``404``. Local mode has one user
and filters nothing. The caller comes from the scope the portal's guard
filled, not from a ``portal`` import, so ``serve/`` stays below the portal.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import queue
import re
import threading
import time
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import Any, Literal
from pathlib import Path

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import and_, insert, or_
from sqlmodel import col, delete, func, select

from whygraph.chat.harness import (
    BudgetStop,
    ContextTrimmed,
    Continuation,
    EmptyReply,
    RoundLimit,
    RoundUsage,
    ToolCallStarted,
    ToolResultReady,
    TurnCancelled,
    is_error_result,
    run_turn,
)
from whygraph.chat.areas import configured_areas
from whygraph.chat.grounding import (
    MAX_SUFFIX_CHARS,
    TEAM_NOTE_KIND,
    NoteCandidate,
    _render,
    ground,
    with_references,
)
from whygraph.chat.modes import DEFAULT_MODE, MODE_IDS, MODES, render_starters
from whygraph.chat.tools import CHAT_HIDDEN_KINDS, ToolRegistry
from whygraph.core import Config, ConfigError, get_config
from whygraph.core.context import current_actor, current_project, use_actor
from whygraph.core.import_checks import SINGLE_LINE_BAD, ImportFormatError, clean_text
from whygraph.core.usage import (
    BUDGET_EXCEEDED,
    UsageBlocked,
    set_scope_field,
    usage_blocked,
)
from whygraph.db import get_session
from whygraph.db.models import ChatMessage as ChatMessageRow
from whygraph.db.models import ChatSession as ChatSessionRow
from whygraph.db.models import (
    ChatDraft,
    Commit,
    ImportedChat,
    Issue,
    ProjectNote,
    PullRequest,
)
from whygraph.mcp.notes import PURPOSE_KIND
from whygraph.mcp.rationale_cache import lookup_exact
from whygraph.mcp.targets import indexed_symbol_target, repo_root
from whygraph.services.codegraph import CodeGraph, CodeGraphError, Symbol
from whygraph.services.llm import LlmError, LlmKeyMissing
from whygraph.services.llm.exceptions import is_unreachable
from whygraph.services.llm.chat import (
    CHAT_PROVIDERS,
    EFFORT_LEVELS,
    ChatMessage,
    ModelInfo,
    ReasoningDelta,
    TextDelta,
    ToolCall,
    TurnDone,
    fallback_models,
    make_chat_client,
)

from . import chat_memory
from .chat_memory import caller_uid as _caller_uid
from .errors import ServeError

_log = logging.getLogger(__name__)

router = APIRouter()
router.include_router(chat_memory.router)

DEFAULT_TITLE = "New chat"
"""Title a session is created with, and the sentinel that lets the first
user message replace it. An explicit rename always wins thereafter."""

TITLE_MAX_CHARS = 80

DISPLAY_RESULT_CHARS = 2000
"""Tool results are truncated again for the SSE frame: the model sees up to
30 KB, but a tool card only ever shows a preview, and shipping 30 KB per
call down the wire would stall the stream for no benefit."""


def _now_iso() -> str:
    """UTC ISO-8601 at second resolution — the schema-wide timestamp shape."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Request bodies
# ---------------------------------------------------------------------------


class CreateSessionBody(BaseModel):
    """Body for ``POST /api/chat/sessions``. Every field optional."""

    provider: str | None = None
    model: str | None = None
    title: str | None = None
    effort: str | None = None
    mode: str | None = None


class UpdateSessionBody(BaseModel):
    """Body for ``PATCH /api/chat/sessions/{id}``. Every field optional.

    Provider, model and effort are mutable so the header dropdowns can
    switch mid-conversation; the change applies from the next turn. An
    explicit ``"effort": null`` resets the session to the ``[chat].effort``
    default. ``mode`` is mutable the same way; an explicit ``"mode": null``
    resets the session to the project's ``[chat].mode``, else the default.
    """

    title: str | None = None
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    mode: str | None = None


class SendMessageBody(BaseModel):
    """Body for ``POST /api/chat/sessions/{id}/messages`` (and ``.../edit``)."""

    content: str


class BranchBody(BaseModel):
    """Body for ``POST /api/chat/sessions/{id}/branch``."""

    message_id: int


class ForkBody(BaseModel):
    """Body for ``POST /api/chat/sessions/{id}/fork``."""

    message_id: int


RATING_REASONS = ("wrong", "incomplete", "not_grounded", "too_slow", "other")
"""Why an answer was rated down (the ``reason`` values of a ``-1`` rating)."""


class FeedbackBody(BaseModel):
    """Body for ``PUT .../messages/{message_id}/feedback``."""

    rating: Literal[1, -1]
    reason: (
        Literal["wrong", "incomplete", "not_grounded", "too_slow", "other"] | None
    ) = None
    comment: str | None = Field(default=None, max_length=500)


def _check_effort(effort: str | None) -> None:
    """400 ``bad_effort`` unless ``effort`` is unset or one of the levels."""
    if effort is not None and effort not in EFFORT_LEVELS:
        raise ServeError(
            400,
            f"{effort!r} is not an effort level; available: {EFFORT_LEVELS}",
            code="bad_effort",
        )


def _check_mode(mode: str | None) -> None:
    """400 ``bad_mode`` unless ``mode`` is unset or one of the chat modes."""
    if mode is not None and mode not in MODE_IDS:
        raise ServeError(
            400,
            f"{mode!r} is not a chat mode; available: {MODE_IDS}",
            code="bad_mode",
        )


# ---------------------------------------------------------------------------
# Serialization
# ---------------------------------------------------------------------------


def _session_dict(row: ChatSessionRow, *, message_count: int | None = None) -> dict:
    """Serialize a session row for the sidebar / detail responses.

    ``streaming`` is true while a reply is being written in the session.
    A stored mode that no longer exists (a removed mode) reads as the mode
    the next turn runs in, so the picker never shows a retired id.
    """
    mode = row.mode
    if mode is not None and mode not in MODE_IDS:
        mode = _project_mode()
    payload = {
        "id": row.id,
        "title": row.title,
        "provider": row.provider,
        "model": row.model,
        "effort": row.effort,
        "mode": mode,
        "streaming": _is_streaming(_lease_key(row.id)),
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }
    if message_count is not None:
        payload["message_count"] = message_count
    return payload


def _message_dict(row: ChatMessageRow) -> dict:
    """Serialize a message row, decoding its ``tool_calls`` JSON.

    Tool rows are included on purpose: replaying a session has to re-render
    the tool cards the user saw live, not just the prose.
    """
    try:
        tool_calls = json.loads(row.tool_calls)
    except json.JSONDecodeError:  # pragma: no cover -- we always write valid JSON
        tool_calls = []
    return {
        "id": row.id,
        "role": row.role,
        "content": row.content,
        "tool_calls": tool_calls,
        "tool_call_id": row.tool_call_id,
        "input_tokens": row.input_tokens,
        "output_tokens": row.output_tokens,
        "provider": row.provider,
        "model": row.model,
        "error": row.error,
        "finish_reason": row.finish_reason,
        "effort": row.effort,
        "mode": row.mode,
        "reasoning": row.reasoning,
        "parent_id": row.parent_id,
        "rating": row.rating,
        "rating_reason": row.rating_reason,
        "rating_comment": row.rating_comment,
        "rated_at": row.rated_at,
        "created_at": row.created_at,
    }


def _frame(payload: dict) -> str:
    """Encode one SSE frame: ``data: <json>\\n\\n``."""
    return f"data: {json.dumps(payload)}\n\n"


# ---------------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------------


def _is_configured(provider: str, config: Config | None = None) -> bool:
    """Whether ``provider`` has a stored key in the merged config.

    Parameters
    ----------
    provider : str
        A chat provider tag.
    config : Config, optional
        The merged config to read; defaults to the bound project's.

    Returns
    -------
    bool
        ``True`` when ``[llm.<provider>].api_key`` is set. Ambient
        environment variables never count.
    """
    llm = (config or get_config()).llm
    section = getattr(llm, provider, None)
    return bool(section is not None and getattr(section, "api_key", None))


def default_chat_provider(config: Config) -> str | None:
    """The provider a new chat session starts on.

    Parameters
    ----------
    config : Config
        The merged config of the project.

    Returns
    -------
    str or None
        The configured Chat provider when it has a stored key, else the
        first of ``CHAT_PROVIDERS`` that has one, else ``None``.
    """
    try:
        configured = config.model_for("chat").provider
    except ConfigError:
        configured = None
    if configured and _is_configured(configured, config):
        return configured
    return next((p for p in CHAT_PROVIDERS if _is_configured(p, config)), None)


def _require_key(provider: str) -> None:
    """409 ``no_llm_key`` unless ``provider`` has a stored key (raised before any write)."""
    if not _is_configured(provider):
        raise ServeError(
            409,
            f"no stored key for the chat provider ({provider})",
            code="no_llm_key",
        )


@router.get("/providers")
def providers() -> list[dict]:
    """The four chat providers, each flagged configured and default or not.

    Keyless providers are listed with ``configured: false`` so the UI can
    show an existing session's own provider; the UI hides the rest. Exactly
    one entry (at most) has ``default: true``: where a new session starts.
    Every entry carries ``default_effort``, the merged ``[chat].effort``.
    """
    config = get_config()
    default = default_chat_provider(config)
    return [
        {
            "provider": provider,
            "configured": _is_configured(provider, config),
            "default_model": config.model_for("chat", provider=provider).model,
            "default": provider == default,
            # The merged `[chat].effort`: what a chat with no level runs at.
            "default_effort": config.chat.effort,
        }
        for provider in CHAT_PROVIDERS
    ]


@router.get("/modes")
def modes(request: Request) -> dict:
    """The chat modes, with starters rendered for the project, and the new-chat default.

    ``default`` is the mode a new session starts in: the caller's last-used
    mode in this project, else the project's ``[chat].mode``, else engineer.
    ``<area>`` in a starter becomes the first configured area's name.
    """
    areas = configured_areas()
    area = areas[0].name if areas else None
    return {
        "default": _new_session_mode(request),
        "modes": [
            {
                "id": mode.id,
                "label": mode.label,
                "description": mode.description,
                "starters": list(render_starters(mode, area)),
            }
            for mode in MODES.values()
        ],
    }


@router.get("/models")
def models(provider: str = Query(...)) -> dict:
    """List a provider's models for the model dropdown.

    Asks the provider rather than shipping a hardcoded catalogue, which
    would rot on every model release and could never cover OpenRouter.

    Listing is **allowed to fail** and still returns 200: a scoped
    Anthropic key can be valid for ``/messages`` yet 401 here, so a
    provider that chats perfectly well may refuse to enumerate. In that
    case the response carries the short built-in list with
    ``source: "fallback"`` and the provider's error, so the dropdown is
    never empty and the UI can say why it looks short.
    """
    if provider not in CHAT_PROVIDERS:
        raise ServeError(
            400,
            f"{provider!r} is not a chat provider; available: {CHAT_PROVIDERS}",
            code="bad_provider",
        )

    configured_model = get_config().model_for("chat", provider=provider).model
    try:
        client = make_chat_client(provider)
        listed = client.list_models()
        if not listed:
            raise LlmError("provider returned an empty model list")
        return {
            "provider": provider,
            "source": "live",
            "default_model": configured_model,
            "models": [{"id": m.id, "display_name": m.display_name} for m in listed],
        }
    except LlmError as exc:
        _log.info("live model listing failed for %s: %s", provider, exc)
        # Include the configured model even if it isn't in the static list —
        # it is by definition one the user intends to use.
        entries = list(fallback_models(provider))
        if configured_model and all(m.id != configured_model for m in entries):
            entries.insert(0, ModelInfo(configured_model, configured_model))
        return {
            "provider": provider,
            "source": "fallback",
            "default_model": configured_model,
            "error": str(exc),
            "models": [{"id": m.id, "display_name": m.display_name} for m in entries],
        }


# ---------------------------------------------------------------------------
# Session CRUD
# ---------------------------------------------------------------------------


def _owner_filter(request: Request) -> str | None:
    """The caller's uid on a production host; ``None`` in local mode (never filtered)."""
    state = request.scope.get("state", {})
    if state.get("host_kind") in (None, "local"):
        return None
    return state["principal"].uid


@router.get("/sessions")
def list_sessions(request: Request) -> list[dict]:
    """The caller's sessions, newest activity first, with their message counts."""
    query = select(ChatSessionRow)
    owner = _owner_filter(request)
    if owner is not None:
        query = query.where(ChatSessionRow.owner_uid == owner)
    with get_session() as session:
        rows = session.exec(query.order_by(col(ChatSessionRow.updated_at).desc())).all()
        counts = dict(
            session.exec(
                select(ChatMessageRow.session_id, func.count()).group_by(
                    col(ChatMessageRow.session_id)
                )
            ).all()
        )
        return [_session_dict(row, message_count=counts.get(row.id, 0)) for row in rows]


@router.post("/sessions", status_code=201)
def create_session(request: Request, body: CreateSessionBody | None = None) -> dict:
    """Create a session, defaulting provider / model from ``model_for("chat")``.

    The resolved model is stored on the row rather than looked up per turn,
    so the transcript records what actually answered even if config changes
    later. The caller's uid is stored as ``owner_uid`` in both modes.
    """
    body = body or CreateSessionBody()
    _check_effort(body.effort)
    _check_mode(body.mode)
    if body.provider and body.provider not in CHAT_PROVIDERS:
        raise ServeError(
            400,
            f"{body.provider!r} is not a chat provider; available: {CHAT_PROVIDERS}",
            code="bad_provider",
        )
    try:
        provider, default_model = get_config().model_for(
            "chat", provider=body.provider or None
        )
    except ConfigError as exc:
        raise ServeError(400, str(exc), code="bad_config") from exc
    if body.provider:
        _require_key(body.provider)
    else:
        provider = default_chat_provider(get_config())
        if provider is None:
            raise ServeError(
                409, "no LLM key is configured for chat", code="no_llm_key"
            )
        default_model = get_config().model_for("chat", provider=provider).model
    model = body.model or default_model

    now = _now_iso()
    row = ChatSessionRow(
        title=(body.title or DEFAULT_TITLE)[:TITLE_MAX_CHARS],
        provider=provider,
        model=model,
        effort=body.effort,
        mode=body.mode or _new_session_mode(request),
        created_at=now,
        updated_at=now,
        owner_uid=_caller_uid(request),
    )
    with get_session() as session:
        session.add(row)
        session.commit()
        session.refresh(row)
        return _session_dict(row, message_count=0)


def _project_mode() -> str:
    """The project's ``[chat].mode`` if it names a mode, else the default."""
    mode = get_config().chat.mode
    return mode if mode in MODE_IDS else DEFAULT_MODE


def _new_session_mode(request: Request) -> str:
    """The mode a new session starts in.

    The caller's most recently active session in this project that carries
    a known mode, else the project's ``[chat].mode``, else the default.
    Other users' sessions never count.
    """
    uid = _caller_uid(request)
    query = select(ChatSessionRow.mode).where(col(ChatSessionRow.mode).in_(MODE_IDS))
    if uid is not None:
        query = query.where(ChatSessionRow.owner_uid == uid)
    else:
        query = query.where(col(ChatSessionRow.owner_uid).is_(None))
    with get_session() as session:
        last = session.exec(
            query.order_by(
                col(ChatSessionRow.updated_at).desc(), col(ChatSessionRow.id).desc()
            )
        ).first()
    return last or _project_mode()


def _require_session(
    session, session_id: int, owner: str | None = None
) -> ChatSessionRow:
    """Fetch a session row or raise 404 - also when ``owner`` is set and differs."""
    row = session.get(ChatSessionRow, session_id)
    if row is None or (owner is not None and row.owner_uid != owner):
        raise ServeError(404, f"session {session_id} not found", code="not_found")
    return row


@router.get("/sessions/{session_id}")
def get_transcript(session_id: int, request: Request) -> dict:
    """One session plus its visible transcript, for replay after a restart.

    ``messages`` is the **active path**: root to ``active_leaf_id``, every
    row as stored (errors included - only the model's history is
    sanitized). ``versions`` gives each path row that has siblings its
    ``{index, count, siblings}``. ``message_count`` counts every row of the
    session, on any branch.
    """
    with get_session() as session:
        row = _require_session(session, session_id, _owner_filter(request))
        rows = _session_rows(session, session_id)
        leaf = _leaf_id(row, rows)
        path = _path_ids(rows, leaf)
        return {
            **_session_dict(row, message_count=len(rows)),
            "active_leaf_id": leaf,
            "versions": _versions(rows, path),
            "messages": [_message_dict(rows[i]) for i in path],
        }


@router.patch("/sessions/{session_id}")
def update_session(session_id: int, body: UpdateSessionBody, request: Request) -> dict:
    """Update a session's title, provider, model and/or effort.

    A title set here always wins over first-message titling. A provider or
    model change takes effect on the **next** turn — turns already in the
    transcript keep their own recorded attribution, so switching never
    rewrites history.
    """
    if body.provider is not None and body.provider not in CHAT_PROVIDERS:
        raise ServeError(
            400,
            f"{body.provider!r} is not a chat provider; available: {CHAT_PROVIDERS}",
            code="bad_provider",
        )

    with get_session() as session:
        row = _require_session(session, session_id, _owner_filter(request))

        if body.title is not None:
            title = body.title.strip()
            if not title:
                raise ServeError(400, "title must not be empty", code="bad_title")
            row.title = title[:TITLE_MAX_CHARS]

        if body.provider is not None and body.provider != row.provider:
            _require_key(body.provider)
            row.provider = body.provider
            # Switching provider invalidates the old model id, so resolve a
            # default for the new one unless this same request names a model.
            if body.model is None:
                row.model = get_config().model_for("chat", provider=body.provider).model

        if body.model is not None:
            model = body.model.strip()
            if not model:
                raise ServeError(400, "model must not be empty", code="bad_model")
            row.model = model

        if "effort" in body.model_fields_set:
            _check_effort(body.effort)
            row.effort = body.effort

        if "mode" in body.model_fields_set:
            _check_mode(body.mode)
            row.mode = body.mode or _project_mode()

        # A mode-only change must not reorder the session list.
        if body.model_fields_set != {"mode"}:
            row.updated_at = _now_iso()
        session.add(row)
        session.commit()
        session.refresh(row)
        return _session_dict(row)


@router.delete("/sessions/{session_id}", status_code=204)
def delete_session(session_id: int, request: Request) -> Response:
    """Delete a session, its messages and its ``imported_chat`` row.

    Messages are removed explicitly rather than by cascade: the FK has no
    ``ON DELETE`` clause, and ``foreign_keys=ON`` would otherwise reject the
    parent delete. Refused (``409 turn_in_progress``) while a reply is being
    written: the lease is taken for the transaction.
    """
    with get_session() as session:
        _require_session(session, session_id, _owner_filter(request))
    key = _lease_key(session_id)
    holder = object()
    _acquire(key, holder)
    try:
        with get_session() as session:
            _require_session(session, session_id)
            delete_session_rows(session, [session_id])
            session.commit()
    finally:
        _release(key, holder)
    return Response(status_code=204)


def delete_session_rows(session, session_ids: list[int]) -> None:
    """Delete chat sessions with their messages, drafts and ``imported_chat`` rows.

    In foreign-key order (project databases run with ``foreign_keys=ON``):
    the messages, the ``chat_draft`` rows, then the ``imported_chat`` rows
    (an imported session is owned by its importer), then the sessions.
    Preferences belong to a user, not a chat, and stay. Used by
    :func:`delete_session` and by the portal's Erase of a user (plan 59
    section 4.3.1). The caller commits.

    Parameters
    ----------
    session : Session
        An open session on the project database.
    session_ids : list of int
        The ``chat_session`` ids.
    """
    if not session_ids:
        return
    session.execute(
        delete(ChatMessageRow).where(col(ChatMessageRow.session_id).in_(session_ids))
    )
    session.execute(delete(ChatDraft).where(col(ChatDraft.session_id).in_(session_ids)))
    session.execute(
        delete(ImportedChat).where(col(ImportedChat.session_id).in_(session_ids))
    )
    session.execute(
        delete(ChatSessionRow).where(col(ChatSessionRow.id).in_(session_ids))
    )


# ---------------------------------------------------------------------------
# The conversation tree
# ---------------------------------------------------------------------------


def _session_rows(session, session_id: int) -> dict[int, ChatMessageRow]:
    """Every row of one session, by id (tree queries never cross sessions)."""
    return {
        row.id: row
        for row in session.exec(
            select(ChatMessageRow).where(ChatMessageRow.session_id == session_id)
        ).all()
    }


def _path_ids(rows: dict[int, ChatMessageRow], leaf_id: int | None) -> list[int]:
    """The ids from the root to ``leaf_id``, following ``parent_id``.

    Stops at a missing parent or a parent whose id is not lower (parents are
    always written first), so corrupt data cannot loop.
    """
    path: list[int] = []
    current = leaf_id
    while current is not None and current in rows:
        if path and current >= path[-1]:
            break
        path.append(current)
        current = rows[current].parent_id
    path.reverse()
    return path


def _leaf_id(row: ChatSessionRow, rows: dict[int, ChatMessageRow]) -> int | None:
    """The session's active leaf, or its newest row when the leaf is unset."""
    if row.active_leaf_id is not None and row.active_leaf_id in rows:
        return row.active_leaf_id
    return max(rows) if rows else None


def _children(rows: dict[int, ChatMessageRow]) -> dict[int | None, list[int]]:
    """Child ids per parent id (``None`` holds the roots), ascending."""
    children: dict[int | None, list[int]] = defaultdict(list)
    for row_id in sorted(rows):
        children[rows[row_id].parent_id].append(row_id)
    return children


def _versions(rows: dict[int, ChatMessageRow], path: list[int]) -> dict[str, dict]:
    """``{"<id>": {index, count, siblings}}`` for each path row with siblings.

    ``index`` is 1-based and ``siblings`` ascending, so the UI can show
    ``‹ 2/3 ›`` and branch to a neighbour.
    """
    children = _children(rows)
    versions: dict[str, dict] = {}
    for row_id in path:
        siblings = children[rows[row_id].parent_id]
        if len(siblings) > 1:
            versions[str(row_id)] = {
                "index": siblings.index(row_id) + 1,
                "count": len(siblings),
                "siblings": siblings,
            }
    return versions


def _deepest(rows: dict[int, ChatMessageRow], start: int) -> int:
    """The deepest descendant of ``start``, taking the newest child each level."""
    children = _children(rows)
    current = start
    while children.get(current):
        current = children[current][-1]
    return current


# ---------------------------------------------------------------------------
# The chat turn
# ---------------------------------------------------------------------------


PERSISTED_REPLAY_KEYS = frozenset({"reasoning_content"})
"""The provider replay keys an assistant row keeps across turns.

DeepSeek's ``reasoning_content`` must be passed back on later turns, so it
is stored. Anthropic content blocks never are: the per-turn system prompt
re-render would invalidate their signatures. OpenRouter's
``reasoning_details`` are echoed within a turn only.

Closed by the documentation (plan 39 D8, read 2026-10-30), with no live
check: the preserved-thinking docs
(https://platform.claude.com/docs/en/build-with-claude/preserved-thinking,
"What counts as an edit" and the prefix-check table) say that changing the
top-level ``system`` string or blocks, clearing or shortening an earlier
``tool_result``, and editing or deleting earlier messages each invalidate
every later thinking block. All three happen here: the per-turn overview
block lives in ``system`` and changes after a scan, ``build_window`` elision
shortens earlier tool results, and ``_sanitize_history`` drops unanswered
calls. Accounts created on or after 2026-08-31 get a 400 for an invalid
block and older accounts get no error, so a probe would answer by account,
not by API. Replaying Anthropic blocks across turns therefore stays off."""


def _persisted_replay(replay) -> str | None:
    """The JSON a row stores for a round's replay payload, or ``None``."""
    kept = {k: v for k, v in (replay or {}).items() if k in PERSISTED_REPLAY_KEYS}
    return json.dumps(kept) if kept else None


def _sanitize_history(rows: list[tuple[ChatMessage, str | None]]) -> list[ChatMessage]:
    """Drop the rows a provider must never see again from a loaded history.

    A row that was fine to show the user can still poison every later turn
    of the session: Anthropic rejects an empty non-final assistant message,
    and every provider rejects a tool call with no result or a result with
    no call. So, for the model's view only (the transcript route still shows
    every row):

    * a budget-stop row is dropped - its text is our notice, not model output;
    * an assistant row keeps only the tool calls that a tool row answers
      before the next user or assistant row, and a tool row whose call its
      assistant row did not announce is dropped;
    * an assistant row left with no text, no calls and no replay payload is
      dropped (an error before the first token, a round that reported only
      tokens, a "Stopped." row with nothing in it).

    An errored row that has text keeps it; its ``error`` never reaches the
    model, because only ``content`` is sent.

    Parameters
    ----------
    rows : list of (ChatMessage, str or None)
        The loaded messages in order, each with its row's ``error``.

    Returns
    -------
    list[ChatMessage]
        The history safe to send.
    """
    kept: list[tuple[ChatMessage, str | None]] = [
        (m, e) for m, e in rows if e != BUDGET_EXCEEDED
    ]
    history: list[ChatMessage] = []
    i = 0
    while i < len(kept):
        message, _error = kept[i]
        i += 1
        if message.role == "tool":
            continue  # reached only when no assistant row announced it
        if message.role != "assistant":
            history.append(message)
            continue
        results: list[ChatMessage] = []
        while i < len(kept) and kept[i][0].role == "tool":
            results.append(kept[i][0])
            i += 1
        announced = {c.id for c in message.tool_calls}
        results = [r for r in results if r.tool_call_id in announced]
        answered = {r.tool_call_id for r in results}
        calls = tuple(c for c in message.tool_calls if c.id in answered)
        if not (message.content or calls or message.replay):
            continue
        history.append(
            ChatMessage(
                role="assistant",
                content=message.content,
                tool_calls=calls,
                replay=message.replay,
            )
        )
        history.extend(results)
    return history


def _merge_continuations(
    rows: list[tuple[ChatMessage, str | None]],
) -> list[tuple[ChatMessage, str | None]]:
    """Join a reply that was continued after the output limit back into one.

    A continuation is written as its own row right after the truncated one,
    with no tool rows between them; the model saw (and must see again) one
    reply. A row that has an ``error`` is never merged.
    """
    merged: list[tuple[ChatMessage, str | None]] = []
    for message, error in rows:
        if merged:
            previous, previous_error = merged[-1]
            if (
                message.role == "assistant"
                and previous.role == "assistant"
                and not previous.tool_calls
                and error is None
                and previous_error is None
            ):
                merged[-1] = (
                    ChatMessage(
                        role="assistant",
                        content=previous.content + message.content,
                        tool_calls=message.tool_calls,
                        replay=_merge_replay(previous.replay, message.replay),
                    ),
                    None,
                )
                continue
        merged.append((message, error))
    return merged


def _merge_replay(first, second):
    """Concatenate two rows' persisted ``reasoning_content``, in order."""
    parts = [
        r["reasoning_content"]
        for r in (first, second)
        if r and "reasoning_content" in r
    ]
    return {"reasoning_content": "".join(parts)} if parts else None


def _load_history(session_id: int, start_id: int) -> list[ChatMessage]:
    """Read the path from the root to ``start_id`` as port :class:`ChatMessage`s.

    ``start_id`` is the row the new turn answers - the new user row for a
    send or an edit, the question itself for a regenerate - never the
    session's leaf: on a regenerate the leaf still points at the old reply
    until the first new row is written, and walking from it would send that
    reply as the conversation's last message.

    The system prompt is not among them — it is re-rendered per turn (see
    :func:`whygraph.chat.harness.build_system_prompt`). A user row's stored
    References block (``grounding``) is re-appended with
    :func:`~whygraph.chat.grounding.with_references`. Continued replies
    are merged (:func:`_merge_continuations`), then the rows pass through
    :func:`_sanitize_history`, so an errored or orphaned row never reaches
    the provider.

    Rows are converted to port dataclasses **inside** the session: ``get_session``
    commits on exit, which expires every loaded attribute, so touching a row
    afterwards would raise ``DetachedInstanceError``.
    """
    history: list[tuple[ChatMessage, str | None]] = []
    with get_session() as session:
        rows = _session_rows(session, session_id)
        for row_id in _path_ids(rows, start_id):
            row = rows[row_id]
            calls = tuple(
                ToolCall(id=c["id"], name=c["name"], arguments=c["arguments"])
                for c in json.loads(row.tool_calls)
            )
            content = row.content
            if row.role == "user" and row.grounding:
                # The question's References block, byte for byte as the
                # turn that computed it sent it, so the cached prefix holds.
                content = with_references(content, row.grounding)
            history.append(
                (
                    ChatMessage(
                        role=row.role,  # type: ignore[arg-type] -- constrained on write
                        content=content,
                        tool_calls=calls,
                        tool_call_id=row.tool_call_id,
                        is_error=bool(row.is_error),
                        replay=json.loads(row.replay) if row.replay else None,
                    ),
                    row.error,
                )
            )
    return _sanitize_history(_merge_continuations(history))


_MAX_NOTE_CANDIDATES = 1_000
"""Most confirmed notes one question is compared with, newest first."""


class _ReferenceLookups:
    """The reference pre-pass's reads, for :func:`whygraph.chat.grounding.ground`.

    Exact, indexed lookups only: CodeGraph by qualified or short name and by
    path (never :meth:`CodeGraph.search`, a substring scan), the project DB
    by primary key, and the rationale cache by its exact key with the target
    from :func:`~whygraph.mcp.targets.indexed_symbol_target` (never
    ``resolve_target``, which may re-sync CodeGraph - a write in a read
    path). The cache hint is deliberately not
    :func:`~whygraph.mcp.rationale_cache.lookup_cached`: that needs the
    symbol's evidence (a git blame per symbol) inside the pre-pass's
    1.5-second budget, and may write (it follows the symbol); a card at an
    older range shows as not cached until a real lookup moves it. CodeGraph
    is opened on first use; :meth:`close` releases it.
    """

    def __init__(self) -> None:
        self._graph: CodeGraph | None = None
        self._graph_missing = False

    def _open(self) -> CodeGraph | None:
        if self._graph is None and not self._graph_missing:
            try:
                self._graph = CodeGraph.for_repository(
                    repo_root(), codegraph_db=get_config().codegraph_db
                )
            except CodeGraphError:
                self._graph_missing = True
        return self._graph

    @property
    def indexed(self) -> bool:
        return self._open() is not None

    def symbol(self, qualified_name: str) -> Symbol | None:
        return self._open().symbol(qualified_name)

    def symbols_named(self, name: str, limit: int) -> list[Symbol]:
        return self._open().symbols_named(name, limit)

    def has_file(self, path: str) -> bool:
        return self._open().has_file(path)

    def rationale_cached(self, symbol: Symbol) -> bool:
        target = indexed_symbol_target(symbol.qualified_name)
        if target is None:
            return False
        identity = get_config().cache_identity("rationale")
        # A card of any depth: Chat's own cards are usually `low` (intent
        # "explain"), and a deeper card serves a shallower request.
        return lookup_exact(target, *identity) is not None

    def note_count(self, symbol: Symbol) -> int:
        project = current_project()
        if project is not None and project.remote is not None:
            return 0
        applies = or_(
            col(ProjectNote.qualified_name) == symbol.qualified_name,
            and_(
                col(ProjectNote.anchor_path) == symbol.file_path,
                col(ProjectNote.line_start) <= symbol.end_line,
                col(ProjectNote.line_end) >= symbol.start_line,
            ),
        )
        with get_session() as session:
            return int(
                session.exec(
                    select(func.count())
                    .select_from(ProjectNote)
                    .where(
                        col(ProjectNote.status) == "confirmed",
                        col(ProjectNote.anchor_kind).in_(("symbol", "range")),
                        applies,
                    )
                ).one()
            )

    def confirmed_notes(self) -> list[NoteCandidate]:
        # Columns only: no file is hashed here, so a changed note is named too
        # and `find_notes` reports its state. The purpose is left out: it is
        # long enough to share words with almost any question.
        project = current_project()
        if project is not None and project.remote is not None:
            return []
        query = (
            select(
                ProjectNote.id,
                ProjectNote.body,
                ProjectNote.anchor_kind,
                ProjectNote.anchor_path,
                ProjectNote.qualified_name,
            )
            .where(
                col(ProjectNote.status) == "confirmed",
                col(ProjectNote.kind).not_in((*CHAT_HIDDEN_KINDS, PURPOSE_KIND)),
            )
            .order_by(col(ProjectNote.id).desc())
            .limit(_MAX_NOTE_CANDIDATES)
        )
        with get_session() as session:
            return [NoteCandidate(*row) for row in session.exec(query)]

    def pull_request_state(self, number: int) -> str | None:
        with get_session() as session:
            row = session.get(PullRequest, number)
            return None if row is None else row.state

    def issue_state(self, number: int) -> str | None:
        with get_session() as session:
            row = session.get(Issue, number)
            return None if row is None else row.state

    def commit_shas(self, prefix: str, limit: int) -> list[str]:
        # A range on the primary key: every SHA starting with `prefix`
        # (lowercase hex) sorts between it and `prefix + "g"`.
        with get_session() as session:
            return list(
                session.exec(
                    select(Commit.sha)
                    .where(Commit.sha >= prefix, Commit.sha < prefix + "g")
                    .order_by(Commit.sha)
                    .limit(limit)
                )
            )

    def close(self) -> None:
        if self._graph is not None:
            self._graph.close()
            self._graph = None


def _ground_turn(job: "TurnJob", history: list[ChatMessage]) -> str | None:
    """The reference pre-pass for a turn that wrote a new question.

    Reads the newest user message of ``history`` (loaded before the block
    exists, so it is the plain question), resolves what it names, and
    stores the block on that row (``job.start_id``). Returns the block only
    once it is stored, so the next turn's history replays exactly what this
    turn sends. Never raises: a failure means no block, logged.
    """
    question = next((m for m in reversed(history) if m.role == "user"), None)
    if question is None:
        return None
    lookups = _ReferenceLookups()
    try:
        suffix = ground(question.content, lookups, cancelled=job.cancel_event.is_set)
        if suffix is None:
            return None
        with get_session() as session:
            row = session.get(ChatMessageRow, job.start_id)
            if row is None or row.role != "user":
                return None
            row.grounding = suffix
            session.add(row)
            session.commit()
        return suffix
    except Exception:  # noqa: BLE001 -- grounding is optional; the turn is not
        _log.warning("storing the References block failed", exc_info=True)
        return None
    finally:
        lookups.close()


def _append_row(session_id: int, message: ChatMessageRow, *, now: str) -> int:
    """Write one row as the session's new leaf and return its id.

    Exclusivity comes from the turn lease (:func:`_acquire`), so moving the
    leaf needs no compare-and-set.
    """
    with get_session() as session:
        row = _require_session(session, session_id)
        session.add(message)
        session.flush()
        row.active_leaf_id = message.id
        row.updated_at = now
        session.add(row)
        session.commit()
        session.refresh(message)
        return message.id


def _persist_user_message(
    session_id: int, content: str, *, edit_of: int | None = None
) -> int:
    """Write the user row and apply first-message titling.

    Persisted **before** the model is called so a provider failure still
    leaves the question in the transcript — the user can retry without
    retyping. A new message hangs under the session's leaf; an edit is a
    sibling of the row it edits (same parent) and never retitles the
    session. Called under the turn lease, so the leaf read here is current.
    """
    now = _now_iso()
    with get_session() as session:
        row = _require_session(session, session_id)
        rows = _session_rows(session, session_id)
        if edit_of is not None:
            parent_id = rows[edit_of].parent_id
        else:
            parent_id = _leaf_id(row, rows)
            if not rows and row.title == DEFAULT_TITLE:
                row.title = content.strip()[:TITLE_MAX_CHARS] or DEFAULT_TITLE
                session.add(row)
                session.commit()
    return _append_row(
        session_id,
        ChatMessageRow(
            session_id=session_id,
            parent_id=parent_id,
            role="user",
            content=content,
            created_at=now,
        ),
        now=now,
    )


def _persist_assistant_turn(
    session_id: int,
    *,
    parent_id: int | None,
    text: str,
    calls: list[ToolCall],
    usage: RoundUsage | None,
    provider: str,
    model: str,
    effort: str | None = None,
    mode: str | None = None,
    reasoning: str | None = None,
    error: str | None = None,
) -> int:
    """Write one assistant row (one provider round) and return its row id.

    ``provider`` / ``model`` are recorded on the row rather than read back
    from the session later: the session's pair can change between turns, so
    only the value in force *at this turn* is a truthful attribution. When
    the round reported the model it actually served, that wins over the
    requested ``model``. The row becomes the session's leaf.

    Parameters
    ----------
    parent_id : int or None
        The row this one follows: the previous row the turn wrote, or the
        question for its first row.
    usage : RoundUsage or None
        The round's usage; ``None`` for a round that never finished (an
        error or an abort), whose row then carries no tokens.
    effort : str or None, optional
        The effort level the turn ran at.
    mode : str or None, optional
        The chat mode the turn ran in.
    reasoning : str or None, optional
        The round's reasoning text, for display only (never sent back).
    error : str or None, optional
        Why the turn failed, if it did. Stored alongside whatever text did
        arrive, so a refresh replays the failure instead of showing a user
        message with no reply.
    """
    now = _now_iso()
    return _append_row(
        session_id,
        ChatMessageRow(
            session_id=session_id,
            parent_id=parent_id,
            role="assistant",
            content=text,
            tool_calls=json.dumps(
                [{"id": c.id, "name": c.name, "arguments": c.arguments} for c in calls]
            ),
            input_tokens=usage.input_tokens if usage else None,
            output_tokens=usage.output_tokens if usage else None,
            provider=provider,
            model=(usage.model if usage and usage.model else model),
            error=error,
            replay=_persisted_replay(usage.replay) if usage else None,
            finish_reason=usage.finish_reason if usage else None,
            effort=effort,
            mode=mode,
            reasoning=reasoning,
            created_at=now,
        ),
        now=now,
    )


def _persist_tool_result(
    session_id: int,
    call: ToolCall,
    result: str,
    *,
    parent_id: int | None,
    is_error: bool = False,
) -> int:
    """Write one tool-result row as the session's leaf and return its id."""
    now = _now_iso()
    return _append_row(
        session_id,
        ChatMessageRow(
            session_id=session_id,
            parent_id=parent_id,
            role="tool",
            content=result,
            tool_call_id=call.id,
            is_error=is_error,
            created_at=now,
        ),
        now=now,
    )


# ---------------------------------------------------------------------------
# One turn per session: the lease
# ---------------------------------------------------------------------------

_LEASES: dict[tuple[str, int], object] = {}
"""Who holds each session: a running :class:`TurnJob`, or a branch / delete
for the length of its transaction. Keyed on the resolved project DB path,
because slugs repeat across orgs and session ids restart per project DB."""

_LEASES_LOCK = threading.Lock()

_LIVE_TURNS: set[TurnJob] = set()
"""Turns whose worker is running, for :func:`stop_all_turns` at shutdown."""


def _lease_key(session_id: int) -> tuple[str, int]:
    """The lease key for a session of the bound project."""
    return (str(Path(get_config().whygraph_db).resolve()), session_id)


def _acquire(key: tuple[str, int], holder: object) -> None:
    """Take the session's lease, or 409 ``turn_in_progress`` when it is held."""
    with _LEASES_LOCK:
        if key in _LEASES:
            raise ServeError(
                409,
                "a reply is still being written in this chat",
                code="turn_in_progress",
            )
        _LEASES[key] = holder


def _release(key: tuple[str, int], holder: object) -> None:
    """Give the lease back, only if ``holder`` still has it."""
    with _LEASES_LOCK:
        if _LEASES.get(key) is holder:
            del _LEASES[key]


def _is_streaming(key: tuple[str, int]) -> bool:
    """Whether the session's lease is held (a reply is being written)."""
    with _LEASES_LOCK:
        return key in _LEASES


POLL_SEC = 1.0
"""How long :meth:`TurnJob.frames` waits for a frame before yielding an
empty chunk, which bounds how late a disconnect (and so a Stop) is noticed."""

HEARTBEAT_SEC = 15.0
"""Silence after which the stream carries an SSE comment, so an edge proxy
(Cloudflare cuts silent streams at 100 s) keeps the connection."""

_END = object()
"""The sentinel the worker puts last on a turn's frame queue."""


class TurnJob:
    """One chat turn, run on its own worker thread.

    The handler starts the worker and returns at once; the response streams
    :meth:`frames`, which only reads the queue the worker fills. So the turn
    finishes (and its rows land) even when nobody reads the response, and
    the worker - never the response - releases the session's lease.

    Parameters
    ----------
    key : tuple[str, int]
        The lease key.
    session_id : int
        The session.
    provider, model : str
        The session's pair, recorded on every assistant row.
    start_id : int
        The row the turn answers (see :func:`_load_history`).
    effort : str or None
        The resolved effort level.
    mode : str or None
        The resolved chat mode.
    continue_from_assistant : bool
        The turn carries on from a truncated reply (``start_id``) instead of
        answering a user row; the harness appends its continue prompt.

    Attributes
    ----------
    cancel_event : threading.Event
        Set by :meth:`stop`; the harness checks it.
    client : ChatClient or None
        The provider client, once built, for :meth:`stop` to abort.
    ground : bool
        The turn wrote a new question (a send or an edit), so it runs the
        reference pre-pass. ``False`` on a Continue or a Regenerate, whose
        question already carries its stored block.
    """

    def __init__(
        self,
        key: tuple[str, int],
        session_id: int,
        provider: str,
        model: str,
        *,
        start_id: int = 0,
        effort: str | None = None,
        mode: str | None = None,
        continue_from_assistant: bool = False,
    ) -> None:
        self.key = key
        self.session_id = session_id
        self.provider = provider
        self.model = model
        self.start_id = start_id
        self.parent_id: int | None = start_id
        self.effort = effort
        self.mode = mode
        self.continue_from_assistant = continue_from_assistant
        self.cancel_event = threading.Event()
        self.client = None
        self.ground = False
        self.queue: queue.Queue = queue.Queue()

    def start(self) -> None:
        """Run :meth:`run` on a daemon thread, in a copy of this context.

        The handler runs in a copy of the request's context, where the
        portal bound the project, strict mode and the usage sink; the copy
        carries them to the worker.
        """
        _LIVE_TURNS.add(self)
        threading.Thread(
            target=contextvars.copy_context().run,
            args=(self.run,),
            name=f"chat-turn-{self.session_id}",
            daemon=True,
        ).start()

    def run(self) -> None:
        """Run the turn, persisting rows and queueing frames; always release."""
        try:
            for frame in _turn_frames(self):
                self.queue.put(frame)
        except Exception:  # noqa: BLE001 -- e.g. the project was removed mid-turn
            _log.warning(
                "chat turn for session %s ended without its rows",
                self.session_id,
                exc_info=True,
            )
        finally:
            # Release before the sentinel: a client that reads the response to
            # its end (the test client) may start the next turn at once.
            _release(self.key, self)
            _LIVE_TURNS.discard(self)
            self.queue.put(_END)

    def frames(self) -> Iterator[str]:
        """The response body: queued frames, heartbeats, and empty chunks.

        Every ``next()`` returns within about :data:`POLL_SEC` (an empty
        chunk writes nothing), so a disconnect is noticed promptly. When the
        response is abandoned the generator only signals :meth:`stop`: it may
        be finalized on the event-loop thread, so no join and no DB work
        happen here.
        """
        last = time.monotonic()
        try:
            while True:
                try:
                    item = self.queue.get(timeout=POLL_SEC)
                except queue.Empty:
                    if time.monotonic() - last >= HEARTBEAT_SEC:
                        last = time.monotonic()
                        yield ": heartbeat\n\n"
                    else:
                        yield ""
                    continue
                if item is _END:
                    return
                last = time.monotonic()
                yield item
        except GeneratorExit:
            self.stop()
            raise

    def stop(self) -> None:
        """Ask the turn to stop: set the cancel event and abort the stream."""
        self.cancel_event.set()
        abort = getattr(self.client, "abort", None)
        if abort is None:
            return
        try:
            abort()
        except Exception:  # noqa: BLE001 -- runs during generator finalization
            _log.warning("aborting the chat stream failed", exc_info=True)


def stop_all_turns() -> None:
    """Stop every running chat turn (portal shutdown)."""
    for job in list(_LIVE_TURNS):
        job.stop()


BUDGET_STOP_MESSAGE = (
    "This chat has reached its monthly budget. You can still read everything "
    "that's already generated."
)
"""The assistant row a :class:`~whygraph.chat.harness.BudgetStop` writes
(``error = "budget_exceeded"``), so a refresh replays why the turn ended."""

_ROUND_FLUSH_EVENTS: tuple[type, ...] = (
    TextDelta,
    ReasoningDelta,
    RoundUsage,
    RoundLimit,
    Continuation,
    EmptyReply,
    BudgetStop,
)
"""Harness events that, once a round's :class:`RoundUsage` has arrived,
start something new and so flush that round's buffer as its row. The turn's
end flushes too. A new terminal or round-opening event joins this tuple."""


def _sse_error_code(exc: BaseException) -> str:
    """The ``code`` of an in-band ``error`` frame for a failed turn.

    ``no_llm_key`` when the adapter found no key for the provider,
    ``effort_unsupported`` when the model rejected the effort parameter,
    ``llm_unavailable`` when the provider could not be reached or the
    stream was cut (:func:`~whygraph.services.llm.exceptions.is_unreachable`),
    else ``provider_error``. ``tests/test_error_codes.py`` reads the
    literals returned here.
    """
    if isinstance(exc, LlmKeyMissing):
        return "no_llm_key"
    if getattr(exc, "code", None) == "effort_unsupported":
        return "effort_unsupported"
    if is_unreachable(exc):
        return "llm_unavailable"
    return "provider_error"


def _error_message(exc: BaseException) -> str:
    """The text a failed turn shows, with the provider's request id when known."""
    request_id = getattr(exc, "request_id", None)
    message = str(exc)
    return f"{message} (request id: {request_id})" if request_id else message


def _cause_names(exc: BaseException) -> str:
    """The class names along ``exc``'s ``__cause__`` chain, for a log line."""
    names: list[str] = []
    cause: BaseException | None = exc
    while cause is not None and len(names) < 10:
        names.append(type(cause).__name__)
        cause = cause.__cause__
    return " <- ".join(names)


def _error_frame(exc: BaseException, provider: str, message: str) -> tuple[str, str]:
    """The ``error`` frame for a failed turn and the text its row keeps.

    A missing key gets a neutral sentence instead of the adapter's, which
    names environment variables and ``whygraph.toml`` keys; the playground
    words it from ``code`` and ``provider`` (and the portal's mode).
    """
    code = _sse_error_code(exc)
    frame: dict[str, str] = {"type": "error", "code": code}
    if code == "no_llm_key":
        message = f"no API key is set for {provider}"
        frame["provider"] = provider
    frame["message"] = message
    return _frame(frame), message


def _turn_frames(job: TurnJob) -> Iterator[str]:
    """Run one turn on the worker, yielding SSE frames and persisting rows.

    Each provider round is flushed as **one** assistant row (plus its tool
    rows), so the stored transcript has the shape the harness saw:
    assistant(+calls) → tool results → assistant(+calls) → … → assistant,
    with every row carrying its own round's tokens, served model, stop
    reason and effort, and each row hanging under the previous one. A round
    ends at its :class:`RoundUsage`; the tool events after it still belong
    to it, and the next of :data:`_ROUND_FLUSH_EVENTS` (or the turn's end)
    writes it. A stopped turn keeps what arrived, marked ``"Stopped."``.
    """
    session_id, provider, model = job.session_id, job.provider, job.model
    # The portal bound a usage sink in the request task; this body runs in a
    # context copy on the worker, so the session goes on the shared scope.
    set_scope_field(chat_session_id=session_id)

    def _write_assistant(**fields) -> int:
        job.parent_id = _persist_assistant_turn(
            session_id,
            parent_id=job.parent_id,
            provider=provider,
            model=model,
            effort=job.effort,
            mode=job.mode,
            **fields,
        )
        return job.parent_id

    try:
        client = make_chat_client(provider, model=model)
    except LlmError as exc:
        frame, message = _error_frame(exc, provider, str(exc))
        # Same contract as the mid-turn handlers below: the failure is a row,
        # not just a frame, so a refresh still shows why nothing was answered.
        _write_assistant(text="", calls=[], usage=None, error=message)
        yield frame
        return
    job.client = client

    # The worker runs under the actor the request bound (`use_actor`).
    registry = ToolRegistry(
        save_draft=partial(chat_memory.save_draft, session_id, current_actor())
    )
    history = _load_history(session_id, job.start_id)
    # After the history load, while the new question's `grounding` is still
    # NULL; a turn the budget already stops sends nothing to ground.
    references = (
        _ground_turn(job, history) if job.ground and usage_blocked() is None else None
    )

    # One round's worth of buffered state. `round_usage` is set when the
    # round's provider call ends; its tool events still follow, and the next
    # flushing event (or the end of the turn) writes it as rows.
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    round_calls: list[ToolCall] = []
    round_results: list[tuple[ToolCall, str]] = []
    round_usage: RoundUsage | None = None
    last_done: TurnDone | None = None
    final_message_id: int | None = None
    budget_stop: BudgetStop | None = None

    def _flush_round(error: str | None = None) -> int | None:
        """Persist the buffered round: assistant row, then its tool rows.

        An ``error`` forces a row even with nothing buffered — a provider
        failure before the first token would otherwise leave the user
        message with no reply at all. So does a finished round that
        reported tokens, so the rows add up to the turn's total.
        """
        nonlocal text_parts, reasoning_parts, round_calls, round_results, round_usage
        reported = round_usage is not None and (
            round_usage.input_tokens or round_usage.output_tokens
        )
        if not (text_parts or reasoning_parts or round_calls or error or reported):
            round_usage = None
            return None
        message_id = _write_assistant(
            text="".join(text_parts),
            calls=round_calls,
            usage=round_usage,
            reasoning="".join(reasoning_parts) or None,
            error=error,
        )
        for call, result in round_results:
            job.parent_id = _persist_tool_result(
                session_id,
                call,
                result,
                parent_id=job.parent_id,
                is_error=is_error_result(result),
            )
        text_parts = []
        reasoning_parts = []
        round_calls = []
        round_results = []
        round_usage = None
        return message_id

    try:
        for event in run_turn(
            client=client,
            history=history,
            registry=registry,
            effort=job.effort,
            mode=job.mode,
            references=references,
            preferences=chat_memory.enabled_preferences(current_actor()),
            cancel=job.cancel_event,
            continue_from_assistant=job.continue_from_assistant,
        ):
            if round_usage is not None and isinstance(event, _ROUND_FLUSH_EVENTS):
                # The previous round is finished and something new starts.
                _flush_round()

            if isinstance(event, TextDelta):
                text_parts.append(event.text)
                yield _frame({"type": "text_delta", "text": event.text})

            elif isinstance(event, ReasoningDelta):
                reasoning_parts.append(event.text)
                yield _frame({"type": "reasoning_delta", "text": event.text})

            elif isinstance(event, ToolCallStarted):
                round_calls.append(event.call)
                yield _frame(
                    {
                        "type": "tool_call",
                        "id": event.call.id,
                        "name": event.call.name,
                        "arguments": event.call.arguments,
                    }
                )

            elif isinstance(event, ToolResultReady):
                round_results.append((event.call, event.result))
                yield _frame(
                    {
                        "type": "tool_result",
                        "id": event.call.id,
                        "name": event.call.name,
                        "result": event.result[:DISPLAY_RESULT_CHARS],
                    }
                )

            elif isinstance(event, RoundUsage):
                # Closes the current round; not a frame of its own (the turn
                # total rides `done`).
                round_usage = event

            elif isinstance(event, RoundLimit):
                yield _frame({"type": "round_limit", "rounds": event.rounds})

            elif isinstance(event, Continuation):
                yield _frame({"type": "continuation", "attempt": event.attempt})

            elif isinstance(event, EmptyReply):
                yield _frame({"type": "empty_reply"})

            elif isinstance(event, ContextTrimmed):
                yield _frame(
                    {"type": "context_trimmed", "rounds_elided": event.rounds_elided}
                )

            elif isinstance(event, BudgetStop):
                # The previous round (if any) was flushed above; the budget
                # row is written after the loop, as the turn's last row.
                budget_stop = event

            elif isinstance(event, TurnDone):  # the end-of-turn marker, the total
                last_done = event

        final_message_id = _flush_round()
        if budget_stop is not None:
            final_message_id = _write_assistant(
                text=BUDGET_STOP_MESSAGE, calls=[], usage=None, error=BUDGET_EXCEEDED
            )
    except TurnCancelled:
        # Stop or a closed tab: keep what arrived, marked so a refresh shows it.
        _flush_round(error="Stopped.")
        return
    except LlmError as exc:
        if job.cancel_event.is_set():
            _flush_round(error="Stopped.")
            return
        _log.warning("chat turn failed for session %s: %s", session_id, exc)
        # Whatever arrived before the failure is worth keeping — the user can
        # see how far the model got, and the retry re-sends cleanly. The error
        # rides the same row so a refresh replays it.
        frame, message = _error_frame(exc, provider, _error_message(exc))
        _flush_round(error=message)
        yield frame
        return
    except Exception as exc:  # noqa: BLE001 -- must not surface as a hung stream
        if job.cancel_event.is_set():
            _flush_round(error="Stopped.")
            return
        _log.warning(
            "chat turn crashed for session %s: %s",
            session_id,
            _cause_names(exc),
            exc_info=True,
        )
        message = f"{type(exc).__name__}: {exc}"
        _flush_round(error=message)
        yield _frame({"type": "error", "code": "provider_error", "message": message})
        return

    if budget_stop is not None:
        yield _frame(
            {
                "type": "budget_exceeded",
                "scope": budget_stop.scope,
                "message_id": final_message_id,
                "message": BUDGET_STOP_MESSAGE,
            }
        )
    yield _frame(
        {
            "type": "done",
            "message_id": final_message_id,
            "input_tokens": last_done.input_tokens if last_done else None,
            "output_tokens": last_done.output_tokens if last_done else None,
            "finish_reason": last_done.finish_reason if last_done else None,
        }
    )


def _resolve_effort(session_effort: str | None) -> str | None:
    """The effort a turn runs at: the session's, else ``[chat].effort``, else none."""
    return session_effort or get_config().chat.effort


def _resolve_mode(session_mode: str | None) -> str:
    """The mode a turn runs in: the stored one if known, else the project's, else the default."""
    return session_mode if session_mode in MODE_IDS else _project_mode()


def _preflight(
    request: Request,
    session_id: int,
    message_id: int | None = None,
    *,
    role: str | None = None,
    turn: bool = True,
) -> ChatSessionRow:
    """Check everything a turn or a branch needs, before anything is written.

    1. The session exists and is the caller's (404 otherwise, as everywhere).
    2. ``message_id``, when given, is a row of **this** session (and of
       ``role`` when given); 404 ``not_found`` otherwise.
    3. For a turn: an exhausted hard-stopped budget refuses it
       (:class:`~whygraph.core.usage.UsageBlocked`, which the portal answers
       with ``403 budget_exceeded``), and the provider needs a stored key.

    Returns
    -------
    ChatSessionRow
        The session row (expunged; read its plain columns only).
    """
    with get_session() as session:
        row = _require_session(session, session_id, _owner_filter(request))
        if message_id is not None:
            message = session.get(ChatMessageRow, message_id)
            if (
                message is None
                or message.session_id != session_id
                or (role is not None and message.role != role)
            ):
                raise ServeError(
                    404, f"message {message_id} not found", code="not_found"
                )
        session.expunge(row)
    if turn:
        ctx = current_project()
        if ctx is not None and ctx.llm_block == BUDGET_EXCEEDED:
            raise UsageBlocked(ctx.llm_block_scope)
        _require_key(row.provider)
    return row


TRUNCATED_FINISH_REASONS = ("max_tokens", "length")
"""The ``finish_reason`` values that mean the output limit cut a reply off."""


def _require_truncated_leaf(session_id: int, message_id: int) -> None:
    """404 ``not_found`` unless ``message_id`` is a reply the output limit cut off.

    It must be the session's active leaf and carry a ``finish_reason`` of
    ``max_tokens`` or ``length``; anything else cannot be continued. Read
    before the lease is taken and before anything is written.
    """
    with get_session() as session:
        rows = _session_rows(session, session_id)
        row = _require_session(session, session_id)
        message = rows.get(message_id)
        if (
            message is None
            or _leaf_id(row, rows) != message_id
            or message.role != "assistant"
            or message.finish_reason not in TRUNCATED_FINISH_REASONS
        ):
            raise ServeError(404, f"message {message_id} not found", code="not_found")


def _message_mode(message_id: int) -> str | None:
    """The mode stored on one message row (``None`` when unset or missing)."""
    with get_session() as session:
        message = session.get(ChatMessageRow, message_id)
        return None if message is None else message.mode


def _start_turn(
    request: Request,
    session_id: int,
    *,
    content: str | None = None,
    edit_of: int | None = None,
    regenerate_of: int | None = None,
    continue_of: int | None = None,
) -> StreamingResponse:
    """Start a turn: preflight, lease, user row, worker; then stream it.

    The order is the contract: nothing is written before the preflight and
    the lease, and any failure before the worker starts gives the lease
    back. From then on the worker owns it. A continue writes no user row:
    the turn picks up under the truncated reply (``continue_of``).
    """
    target = next(
        (t for t in (edit_of, regenerate_of, continue_of) if t is not None), None
    )
    row = _preflight(
        request,
        session_id,
        target,
        role="assistant" if continue_of is not None else "user",
    )
    if continue_of is not None:
        _require_truncated_leaf(session_id, continue_of)
    key = _lease_key(session_id)
    job = TurnJob(
        key,
        session_id,
        row.provider,
        row.model,
        continue_from_assistant=continue_of is not None,
    )
    _acquire(key, job)
    try:
        if continue_of is not None:
            # New rows chain under the truncated one; the history ends with it.
            job.start_id = job.parent_id = continue_of
        elif regenerate_of is not None:
            # A sibling reply under the same question. The leaf moves when the
            # first row is written, so a turn that writes nothing leaves the
            # old reply on the path.
            job.start_id = job.parent_id = regenerate_of
        else:
            user_id = _persist_user_message(session_id, content or "", edit_of=edit_of)
            job.start_id = job.parent_id = user_id
            job.ground = True
        job.effort = _resolve_effort(row.effort)
        job.mode = _resolve_mode(
            _message_mode(continue_of) if continue_of is not None else row.mode
        )
        with use_actor(_caller_uid(request)):
            job.start()
    except BaseException:
        _release(key, job)
        _LIVE_TURNS.discard(job)
        raise
    return StreamingResponse(
        job.frames(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            # Defensive: some proxies buffer event-streams without this.
            "X-Accel-Buffering": "no",
        },
    )


def _content(body: SendMessageBody) -> str:
    """The message text, or 400 ``bad_content`` when it is blank."""
    content = body.content.strip()
    if not content:
        raise ServeError(400, "content must not be empty", code="bad_content")
    return content


@router.post("/sessions/{session_id}/messages")
def send_message(
    session_id: int, body: SendMessageBody, request: Request
) -> StreamingResponse:
    """Send a user message and stream the assistant's turn as SSE.

    The user row is persisted (and the session titled) **before** streaming
    starts, so the 404 for an unknown session and any config error still
    surface as real HTTP failures. Everything after the first frame is
    in-band — see the module docstring. A second turn while one is running
    is ``409 turn_in_progress``.

    A project an exhausted hard-stopped budget blocks for the caller (the
    bound context's ``llm_block``) is refused before anything is written:
    :class:`~whygraph.core.usage.UsageBlocked`, which the portal answers
    with ``403 budget_exceeded`` (M2f-2 plan section 4.7).
    """
    return _start_turn(request, session_id, content=_content(body))


@router.post("/sessions/{session_id}/messages/{message_id}/edit")
def edit_message(
    session_id: int, message_id: int, body: SendMessageBody, request: Request
) -> StreamingResponse:
    """Edit a user message: a new sibling version of it, answered as SSE.

    The original and everything after it stay reachable through the version
    arrows. An edit never retitles the session.
    """
    return _start_turn(request, session_id, content=_content(body), edit_of=message_id)


@router.post("/sessions/{session_id}/messages/{message_id}/regenerate")
def regenerate_reply(
    session_id: int, message_id: int, request: Request
) -> StreamingResponse:
    """Answer a user message again: a new sibling reply, streamed as SSE.

    ``message_id`` is the question. The session's current provider, model
    and effort apply. The old reply stays reachable through the arrows.
    """
    return _start_turn(request, session_id, regenerate_of=message_id)


@router.post("/sessions/{session_id}/messages/{message_id}/continue")
def continue_reply(
    session_id: int, message_id: int, request: Request
) -> StreamingResponse:
    """Carry on a reply the output limit cut off, streamed as SSE.

    ``message_id`` must be the session's active leaf, an assistant row whose
    ``finish_reason`` is ``max_tokens`` or ``length``; otherwise 404. No user
    row is written: the new rows chain under the truncated one.
    """
    return _start_turn(request, session_id, continue_of=message_id)


@router.post("/sessions/{session_id}/branch")
def branch_session(session_id: int, body: BranchBody, request: Request) -> dict:
    """Show another version: move the leaf to the newest end under a row.

    The leaf becomes the deepest descendant of ``message_id``, taking the
    newest child at each level. Refused while a reply is being written.
    Returns the transcript.
    """
    _preflight(request, session_id, body.message_id, turn=False)
    key = _lease_key(session_id)
    holder = object()
    _acquire(key, holder)
    try:
        with get_session() as session:
            row = _require_session(session, session_id)
            row.active_leaf_id = _deepest(
                _session_rows(session, session_id), body.message_id
            )
            session.add(row)
            session.commit()
    finally:
        _release(key, holder)
    return get_transcript(session_id, request)


_COPIED_COLUMNS = (
    "role",
    "content",
    "tool_calls",
    "tool_call_id",
    "is_error",
    "input_tokens",
    "output_tokens",
    "provider",
    "model",
    "error",
    "replay",
    "finish_reason",
    "effort",
    "mode",
    "grounding",
    "reasoning",
    "created_at",
)
"""Every message column a fork copies verbatim (ids and the tree are rebuilt)."""

_NOT_COPIED = {
    "id",
    "session_id",
    "parent_id",
    "rating",
    "rating_reason",
    "rating_comment",
    "rated_at",
}
"""Columns a fork rebuilds or leaves empty: ids, the tree, and the ratings."""


@router.post("/sessions/{session_id}/fork", status_code=201)
def fork_session(session_id: int, body: ForkBody, request: Request) -> dict:
    """Branch in a new chat: copy the active path up to a message.

    The new session is the caller's, with the source's provider, model and
    effort and the title ``"<title> (branch)"``. The rows from the root up to
    and including ``message_id`` are copied with fresh ids and a rebuilt
    ``parent_id`` chain, in one transaction, and the last copy is the new
    session's leaf. No provider is called. 404 unless ``message_id`` is on
    the source's active path; refused while a reply is being written in it.

    Returns
    -------
    dict
        The new session, with the number of rows copied.
    """
    source = _preflight(request, session_id, body.message_id, turn=False)
    key = _lease_key(session_id)
    holder = object()
    _acquire(key, holder)
    try:
        with get_session() as session:
            rows = _session_rows(session, session_id)
            path = _path_ids(
                rows, _leaf_id(_require_session(session, session_id), rows)
            )
            if body.message_id not in path:
                raise ServeError(
                    404, f"message {body.message_id} not found", code="not_found"
                )
            now = _now_iso()
            branch = ChatSessionRow(
                title=f"{source.title} (branch)"[:TITLE_MAX_CHARS],
                provider=source.provider,
                model=source.model,
                effort=source.effort,
                mode=source.mode,
                created_at=now,
                updated_at=now,
                owner_uid=_caller_uid(request),
            )
            session.add(branch)
            session.flush()
            copied: dict[int, int] = {}
            for old_id in path[: path.index(body.message_id) + 1]:
                old = rows[old_id]
                copy = ChatMessageRow(
                    session_id=branch.id,
                    parent_id=copied.get(old.parent_id),
                    **{column: getattr(old, column) for column in _COPIED_COLUMNS},
                )
                session.add(copy)
                session.flush()
                copied[old_id] = copy.id
            branch.active_leaf_id = copied[body.message_id]
            session.add(branch)
            session.commit()
            session.refresh(branch)
            return _session_dict(branch, message_count=len(copied))
    finally:
        _release(key, holder)


# ---------------------------------------------------------------------------
# Import from a project-transfer bundle (plan 42 section 5.4)
# ---------------------------------------------------------------------------

IMPORT_ROLES = ("user", "assistant", "tool")
"""The message roles this module writes, and so the only ones an import takes."""

IMPORT_CONTENT_MAX_CHARS = 1_000_000
"""Cap on an imported message's ``content``."""

IMPORT_TEXT_MAX_CHARS = 200_000
"""Cap on an imported ``reasoning``, ``error`` and replayed ``reasoning_content``."""

IMPORT_LINE_MAX_CHARS = 200
"""Cap on every single-line chat field (model, ids, tool names, stop reasons)."""

IMPORT_ARGUMENTS_MAX_BYTES = 64 * 1024
"""Cap on one tool call's ``arguments``, serialised as UTF-8 JSON."""

IMPORT_ARGUMENTS_MAX_DEPTH = 10
"""Deepest nesting of one tool call's ``arguments`` (the object itself is 1)."""

IMPORT_INT_MAX = 2**31
"""Largest integer an imported chat row may carry."""

_IMPORT_FUTURE_SLACK = timedelta(minutes=5)
_ORIGIN_KEY_RE = re.compile(r"[0-9a-f]{64}")
_UNKEPT_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff]")
"""What a multi-line text does not keep: control characters but tab, LF and CR,
and lone surrogates (exactly what :func:`clean_text` replaces)."""
_TITLE_CONTROL_RE = SINGLE_LINE_BAD
"""What a title does not keep: everything a single-line import field refuses."""
_LONE_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")
_GROUNDING_INPUT_MAX_CHARS = 6 * MAX_SUFFIX_CHARS
"""A stored References block longer than this cannot re-render small enough
(a ``\\uXXXX`` escape is the most a character can shrink by)."""
_REFERENCES_OVERHEAD = len(with_references("", ""))
_IMPORT_MESSAGE_COLUMNS = ("id", "session_id", "parent_id", *_COPIED_COLUMNS)
_IMPORT_MESSAGE_INSERT = (
    f"INSERT INTO chat_message ({', '.join(_IMPORT_MESSAGE_COLUMNS)}) "
    f"VALUES ({', '.join('?' * len(_IMPORT_MESSAGE_COLUMNS))})"
)


def native_origin_key(row: ChatSessionRow) -> str:
    """The round-trip identity of a session this project created itself (plan 42 D6).

    ``sha256("chat|" + owner_uid + "|" + id + "|" + created_at)``, the owner
    empty when unset. An export sends it as the session's ``origin_key``
    unless the session was itself imported (then its ``imported_chat`` key
    travels), so a session that comes back to its own project matches it.

    Parameters
    ----------
    row : ChatSessionRow
        A persisted session (anything with ``owner_uid``, ``id`` and
        ``created_at``).

    Returns
    -------
    str
        64 lowercase hex characters.
    """
    return _origin_key(row.owner_uid, row.id, row.created_at)


def _origin_key(owner_uid: str | None, session_id: int | None, created_at: str) -> str:
    """:func:`native_origin_key` over the three columns."""
    text = f"chat|{owner_uid or ''}|{session_id}|{created_at}"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass
class ChatImportResult:
    """What :func:`import_sessions` did.

    Attributes
    ----------
    sessions : int
        Sessions inserted.
    matched_existing : int
        Sessions whose origin key names a session already in this project
        (imported earlier, or created here); their messages were skipped.
    skipped_oversize : int
        Sessions skipped with all their messages because a field was over
        its cap (plan 42 D16).
    messages : int
        Messages inserted.
    providers : set of str
        The providers of the inserted sessions.
    chat_ids : dict of int to int
        Source session id -> target session id for every session that was
        inserted **or** matched; the notes import remaps ``chat:<n>``
        origins through it.
    """

    sessions: int = 0
    matched_existing: int = 0
    skipped_oversize: int = 0
    messages: int = 0
    providers: set[str] = field(default_factory=set)
    chat_ids: dict[int, int] = field(default_factory=dict)

    def counts(self) -> dict[str, Any]:
        """The ``chats`` block of the transfer ``ImportResult`` (plan 42 section 7.2).

        Returns
        -------
        dict
            ``sessions``, ``matched_existing``, ``skipped_oversize``,
            ``messages`` and the sorted ``providers``; no ids.
        """
        return {
            "sessions": self.sessions,
            "matched_existing": self.matched_existing,
            "skipped_oversize": self.skipped_oversize,
            "messages": self.messages,
            "providers": sorted(self.providers),
        }


@dataclass
class _ImportedMessage:
    """One checked message, its columns ready to insert."""

    index: int
    source_id: int
    parent: int | None
    values: dict[str, Any]


@dataclass
class _ImportedSession:
    """One checked session with its checked messages."""

    index: int
    source_id: int
    origin_key: str
    leaf: int | None
    values: dict[str, Any]
    oversize: bool
    messages: list[_ImportedMessage] = field(default_factory=list)


def _record(raw: object, name: str) -> Mapping[str, Any]:
    """A record's fields: a mapping as is, a wire model's field values, else refused."""
    if type(raw) is dict or isinstance(raw, Mapping):
        return raw  # type: ignore[return-value]
    values = getattr(raw, "__dict__", None)
    if type(values) is not dict or not hasattr(type(raw), "model_fields"):
        raise ImportFormatError(name, "must be an object")
    return values


class _Checker:
    """Field checks for one record; a size violation sets :attr:`oversize`.

    A format violation raises :class:`ImportFormatError` naming
    ``<prefix>.<field>``; a size violation only flags the record, so every
    field is still format-checked.
    """

    def __init__(self, prefix: str) -> None:
        self.prefix = prefix
        self.oversize = False

    def error(self, name: str, reason: str) -> ImportFormatError:
        """A format violation of one field."""
        return ImportFormatError(f"{self.prefix}.{name}", reason)

    def integer(self, value: object, name: str, *, nullable: bool = False) -> Any:
        """An integer in ``0..IMPORT_INT_MAX`` (``None`` only when ``nullable``)."""
        if value is None and nullable:
            return None
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 0 <= value <= IMPORT_INT_MAX
        ):
            raise self.error(name, f"must be an integer from 0 to {IMPORT_INT_MAX}")
        return value

    def text(
        self,
        value: object,
        name: str,
        *,
        max_chars: int,
        multiline: bool,
        nullable: bool = False,
    ) -> Any:
        """:func:`clean_text`; ``""`` (and the flag) when over ``max_chars``."""
        if value is None:
            if nullable:
                return None
            raise self.error(name, "is required")
        if (
            multiline
            and isinstance(value, str)
            and not _UNKEPT_CONTROL_RE.search(value)
        ):
            # Fast path, same result: clean_text walks every character of a
            # text with line breaks in Python.
            if len(value) > max_chars:
                self.oversize = True
                return ""
            return value
        cleaned = clean_text(
            value,
            multiline=multiline,
            max_chars=max_chars,
            field=f"{self.prefix}.{name}",
        )
        if cleaned is None:
            self.oversize = True
            return ""
        return cleaned

    def choice(
        self, value: object, name: str, allowed: tuple[str, ...], *, lenient: bool
    ) -> str | None:
        """``value`` when in ``allowed``; else ``None`` if ``lenient``, else refused."""
        if value is None:
            return None
        if not isinstance(value, str):
            raise self.error(name, "must be text")
        if value in allowed:
            return value
        if lenient:
            return None
        raise self.error(name, f"must be one of {', '.join(allowed)}")

    def timestamp(self, value: object, name: str, latest: datetime) -> str:
        """An ISO-8601 timestamp no later than ``latest``, kept verbatim."""
        if not isinstance(value, str) or not value.isascii() or len(value) > 40:
            raise self.error(name, "must be an ISO-8601 timestamp")
        try:
            moment = datetime.fromisoformat(value)
        except ValueError:
            raise self.error(name, "must be an ISO-8601 timestamp") from None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        if moment > latest:
            raise self.error(name, "must not be in the future")
        return value


def _import_title(value: object) -> str:
    """A session title on one line: line breaks become spaces, the rest U+FFFD.

    Titles are cleaned rather than refused: first-message titling stores the
    first 80 characters of the question, line breaks included.
    """
    if not isinstance(value, str):
        raise ImportFormatError("session.title", "must be text")
    text = _TITLE_CONTROL_RE.sub(
        lambda m: " " if m.group() in "\t\n\r\u2028\u2029" else "\ufffd", value
    )
    return text.strip()[:TITLE_MAX_CHARS] or DEFAULT_TITLE


def _check_session(raw: object, latest: datetime) -> _ImportedSession:
    """Check one ``chat_sessions.jsonl`` record (plan 42 section 5.4)."""
    check = _Checker("session")
    rec = _record(raw, "session")
    source_id = check.integer(rec.get("id"), "id")
    origin_key = rec.get("origin_key")
    if not isinstance(origin_key, str) or not _ORIGIN_KEY_RE.fullmatch(origin_key):
        raise check.error("origin_key", "must be 64 lowercase hex characters")
    provider = check.choice(
        rec.get("provider"), "provider", CHAT_PROVIDERS, lenient=False
    )
    if provider is None:
        raise check.error("provider", "is required")
    model = check.text(
        rec.get("model"),
        "model",
        max_chars=IMPORT_LINE_MAX_CHARS,
        multiline=False,
    )
    if not check.oversize and not model.strip():
        raise check.error("model", "must not be empty")
    values = {
        "title": _import_title(rec.get("title")),
        "provider": provider,
        "model": model,
        "effort": check.choice(
            rec.get("effort"), "effort", EFFORT_LEVELS, lenient=False
        ),
        "mode": check.choice(rec.get("mode"), "mode", MODE_IDS, lenient=True),
        "created_at": check.timestamp(rec.get("created_at"), "created_at", latest),
        "updated_at": check.timestamp(rec.get("updated_at"), "updated_at", latest),
    }
    leaf = check.integer(rec.get("active_leaf_id"), "active_leaf_id", nullable=True)
    return _ImportedSession(
        index=-1,
        source_id=source_id,
        origin_key=origin_key,
        leaf=leaf,
        values=values,
        oversize=check.oversize,
    )


def _arguments_depth_ok(arguments: dict) -> bool:
    """Whether ``arguments`` nests at most :data:`IMPORT_ARGUMENTS_MAX_DEPTH` levels."""
    stack: list[tuple[object, int]] = [(arguments, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, dict | list | tuple):
            if depth > IMPORT_ARGUMENTS_MAX_DEPTH:
                return False
            children = item.values() if isinstance(item, dict) else item
            stack.extend((child, depth + 1) for child in children)
    return True


def _import_tool_calls(check: _Checker, value: object) -> str:
    """The re-serialised ``tool_calls`` list of ``{id, name, arguments}``."""
    if value is None:
        return "[]"
    if not isinstance(value, list | tuple):
        raise check.error("tool_calls", "must be a list")
    calls = []
    for item in value:
        call = _record(item, "message.tool_calls")
        call_id = check.text(
            call.get("id"),
            "tool_calls.id",
            max_chars=IMPORT_LINE_MAX_CHARS,
            multiline=False,
        )
        name = check.text(
            call.get("name"),
            "tool_calls.name",
            max_chars=IMPORT_LINE_MAX_CHARS,
            multiline=False,
        )
        arguments = call.get("arguments")
        if not isinstance(arguments, dict):
            raise check.error("tool_calls.arguments", "must be a JSON object")
        if not _arguments_depth_ok(arguments):
            raise check.error(
                "tool_calls.arguments",
                f"must nest at most {IMPORT_ARGUMENTS_MAX_DEPTH} levels",
            )
        try:
            encoded = json.dumps(arguments, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError, RecursionError):
            raise check.error("tool_calls.arguments", "must be plain JSON") from None
        try:
            size = len(encoded.encode("utf-8"))
        except UnicodeEncodeError:
            # A lone surrogate: no provider or database takes it.
            raise check.error("tool_calls.arguments", "must be valid Unicode") from None
        if size > IMPORT_ARGUMENTS_MAX_BYTES:
            check.oversize = True
        calls.append({"id": call_id, "name": name, "arguments": arguments})
    return json.dumps(calls)


def _import_replay(check: _Checker, value: object) -> str | None:
    """The stored replay JSON: exactly ``{"reasoning_content": str}`` or ``None`` (F6)."""
    if value is None:
        return None
    if not isinstance(value, Mapping):
        dump = getattr(value, "model_dump", None)
        value = dump() if callable(dump) else None
    if not isinstance(value, Mapping) or value.keys() != {"reasoning_content"}:
        raise check.error("replay", "must be exactly {reasoning_content}")
    reasoning = check.text(
        value["reasoning_content"],
        "replay.reasoning_content",
        max_chars=IMPORT_TEXT_MAX_CHARS,
        multiline=True,
    )
    return json.dumps({"reasoning_content": reasoning})


def _refuse_constant(_value: str) -> None:
    """``json.loads`` hook: a float or ``NaN`` / ``Infinity`` is no References value."""
    raise ValueError("not a References value")


def _import_grounding(check: _Checker, value: object) -> str | None:
    """A user row's References block, parsed and re-rendered (plan 42 section 5.4).

    A list of objects with scalar values; every string has its control
    characters replaced. The result is :func:`~whygraph.chat.grounding._render`
    of the cleaned list (byte-identical for a block the pre-pass wrote, but
    without its team notes, whose ids belong to the source project) and
    must fit :data:`~whygraph.chat.grounding.MAX_SUFFIX_CHARS` with the
    heading, else the record is over its cap.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise check.error("grounding", "must be text")
    if len(value) > _GROUNDING_INPUT_MAX_CHARS:
        check.oversize = True
        return None
    try:
        entries = json.loads(
            value, parse_float=_refuse_constant, parse_constant=_refuse_constant
        )
    except (ValueError, RecursionError):
        raise check.error("grounding", "must be a References list") from None
    if not isinstance(entries, list) or not entries:
        raise check.error("grounding", "must be a non-empty References list")
    cleaned: list[dict] = []
    for entry in entries:
        if not isinstance(entry, dict) or not entry:
            raise check.error("grounding", "entries must be non-empty objects")
        out: dict[str, Any] = {}
        for key, item in entry.items():
            if _LONE_SURROGATE_RE.search(key) or (
                isinstance(item, str) and _LONE_SURROGATE_RE.search(item)
            ):
                # Only a \uXXXX escape of half a pair gets here (stdlib json
                # decodes it; the wire's own parser refuses one), and no
                # database can store it.
                raise check.error("grounding", "must not hold a lone surrogate")
            key = check.text(
                key,
                "grounding",
                max_chars=MAX_SUFFIX_CHARS,
                multiline=True,
            )
            if isinstance(item, str):
                item = check.text(
                    item, "grounding", max_chars=MAX_SUFFIX_CHARS, multiline=True
                )
            elif isinstance(item, bool) or item is None:
                pass
            elif isinstance(item, int):
                check.integer(item, "grounding")
            else:
                raise check.error("grounding", "values must be scalars")
            out[key] = item
        if out.get("kind") != TEAM_NOTE_KIND:
            cleaned.append(out)
    if not cleaned:
        return None
    rendered = _render(cleaned)
    if len(rendered) + _REFERENCES_OVERHEAD > MAX_SUFFIX_CHARS:
        check.oversize = True
        return None
    return rendered


def _check_message(raw: object, latest: datetime) -> tuple[int, _ImportedMessage, bool]:
    """Check one ``chat_messages.jsonl`` record (plan 42 section 5.4).

    Returns the source session id, the checked message and whether a field
    was over its cap. The columns are exactly :data:`_COPIED_COLUMNS`.
    """
    check = _Checker("message")
    rec = _record(raw, "message")
    source_id = check.integer(rec.get("id"), "id")
    session_id = check.integer(rec.get("session_id"), "session_id")
    parent = check.integer(rec.get("parent_id"), "parent_id", nullable=True)
    role = rec.get("role")
    if not isinstance(role, str) or role not in IMPORT_ROLES:
        raise check.error("role", f"must be one of {', '.join(IMPORT_ROLES)}")
    tool_calls = _import_tool_calls(check, rec.get("tool_calls"))
    if tool_calls != "[]" and role != "assistant":
        raise check.error("tool_calls", "only an assistant message may carry them")
    tool_call_id = check.text(
        rec.get("tool_call_id"),
        "tool_call_id",
        max_chars=IMPORT_LINE_MAX_CHARS,
        multiline=False,
        nullable=True,
    )
    if (tool_call_id is None) != (role != "tool"):
        raise check.error("tool_call_id", "is required on, and only on, a tool row")
    is_error = rec.get("is_error")
    if is_error is not None and not isinstance(is_error, bool):
        raise check.error("is_error", "must be true, false or null")
    if is_error and role != "tool":
        raise check.error("is_error", "only a tool row may be an error")
    replay = _import_replay(check, rec.get("replay"))
    if replay is not None and role != "assistant":
        raise check.error("replay", "only an assistant message may carry it")
    grounding = _import_grounding(check, rec.get("grounding"))
    if rec.get("grounding") is not None and role != "user":
        raise check.error("grounding", "only a user message may carry it")

    def line(name: str) -> str | None:
        return check.text(
            rec.get(name),
            name,
            max_chars=IMPORT_LINE_MAX_CHARS,
            multiline=False,
            nullable=True,
        )

    def long_text(name: str) -> str | None:
        return check.text(
            rec.get(name),
            name,
            max_chars=IMPORT_TEXT_MAX_CHARS,
            multiline=True,
            nullable=True,
        )

    checked = {
        "role": role,
        "content": check.text(
            rec.get("content"),
            "content",
            max_chars=IMPORT_CONTENT_MAX_CHARS,
            multiline=True,
        ),
        "tool_calls": tool_calls,
        "tool_call_id": tool_call_id,
        "is_error": is_error,
        "input_tokens": check.integer(
            rec.get("input_tokens"), "input_tokens", nullable=True
        ),
        "output_tokens": check.integer(
            rec.get("output_tokens"), "output_tokens", nullable=True
        ),
        "provider": line("provider"),
        "model": line("model"),
        "error": long_text("error"),
        "replay": replay,
        "finish_reason": line("finish_reason"),
        "effort": check.choice(
            rec.get("effort"), "effort", EFFORT_LEVELS, lenient=True
        ),
        "mode": check.choice(rec.get("mode"), "mode", MODE_IDS, lenient=True),
        "grounding": grounding,
        "reasoning": long_text("reasoning"),
        "created_at": check.timestamp(rec.get("created_at"), "created_at", latest),
    }
    message = _ImportedMessage(
        index=-1,
        source_id=source_id,
        parent=parent,
        values={column: checked[column] for column in _COPIED_COLUMNS},
    )
    return session_id, message, check.oversize


def _check_sessions(
    sessions: Iterable[object], messages: Iterable[object], latest: datetime
) -> list[_ImportedSession]:
    """Check every record and the message trees; nothing is written."""
    checked: dict[int, _ImportedSession] = {}
    origins: set[str] = set()
    for index, raw in enumerate(sessions):
        try:
            item = _check_session(raw, latest)
            if item.source_id in checked:
                raise ImportFormatError("session.id", "repeats an earlier session")
            if item.origin_key in origins:
                raise ImportFormatError(
                    "session.origin_key", "repeats an earlier session"
                )
        except ImportFormatError as exc:
            exc.index = index
            raise
        item.index = index
        checked[item.source_id] = item
        origins.add(item.origin_key)

    seen: set[int] = set()
    for index, raw in enumerate(messages):
        try:
            session_id, message, oversize = _check_message(raw, latest)
            owner = checked.get(session_id)
            if owner is None:
                raise ImportFormatError(
                    "message.session_id", "names no session in the bundle"
                )
            if message.source_id in seen:
                raise ImportFormatError("message.id", "repeats an earlier message")
        except ImportFormatError as exc:
            exc.index = index
            raise
        message.index = index
        seen.add(message.source_id)
        owner.messages.append(message)
        owner.oversize = owner.oversize or oversize

    for item in checked.values():
        item.messages.sort(key=lambda m: m.source_id)
        ids: set[int] = set()
        for message in item.messages:
            if message.parent is not None and message.parent not in ids:
                raise ImportFormatError(
                    "message.parent_id",
                    "must name an earlier message of the same session",
                    index=message.index,
                )
            ids.add(message.source_id)
        if item.leaf is not None and item.leaf not in ids:
            raise ImportFormatError(
                "session.active_leaf_id",
                "must name a message of the session",
                index=item.index,
            )
    return sorted(checked.values(), key=lambda s: s.source_id)


def check_import_sessions(
    sessions: Iterable[object], messages: Iterable[object]
) -> None:
    """Format-check a bundle's chats without touching the database (plan 42 Q11).

    The first pass of :func:`import_sessions` on its own (every record, the
    message trees and the leaves), so the transfer import can refuse a
    bundle before it writes anything.

    Parameters
    ----------
    sessions, messages : iterable
        ``chat_sessions.jsonl`` / ``chat_messages.jsonl`` records, as
        :func:`import_sessions` takes them.

    Raises
    ------
    ImportFormatError
        As :func:`import_sessions`.
    """
    _check_sessions(
        sessions, messages, datetime.now(timezone.utc) + _IMPORT_FUTURE_SLACK
    )


def import_sessions(
    session,
    sessions: Iterable[object],
    messages: Iterable[object],
    *,
    owner_uid: str | None,
    import_id: int,
) -> ChatImportResult:
    """Insert a transfer bundle's chat sessions and messages (plan 42 section 5.4).

    The rows are replayed to providers with this project's keys on the next
    turn (F6), so every JSON column is rebuilt from typed values rather than
    copied: ``tool_calls`` is a list of ``{id, name, arguments}`` with an
    object ``arguments``, ``replay`` is exactly ``{"reasoning_content"}``,
    and ``grounding`` is re-rendered by the pre-pass's own renderer.

    Two passes. The first checks every record, the message trees and the
    leaves, and raises :class:`~whygraph.core.import_checks.ImportFormatError`
    before anything is written. The second walks the sessions in source-id
    order: a session whose ``origin_key`` names a session already in this
    project (an ``imported_chat`` row, or :func:`native_origin_key` of a
    session created here) is mapped to it and its messages skipped, so a
    re-import or a round trip adds nothing (D6); a session with a field
    over its cap is skipped with all its messages (D16); every other one is
    inserted, owned by ``owner_uid``, with its messages in source-id order,
    ``parent_id`` and ``active_leaf_id`` remapped, and an ``imported_chat``
    row carrying its origin key.

    Parameters
    ----------
    session : Session
        The caller's project-DB session, inside its write transaction (the
        new ids are allocated past the current maxima, so the caller holds
        the write lock, ``BEGIN IMMEDIATE``). Never committed or rolled back
        here; no other session is opened.
    sessions : iterable
        ``chat_sessions.jsonl`` records: mappings, or wire models read by
        attribute. ``owner_uid`` is never read from them.
    messages : iterable
        ``chat_messages.jsonl`` records, same forms. Ratings are ignored.
    owner_uid : str or None
        The importing user, owner of every inserted session.
    import_id : int
        The ``project_import`` row this import logged (a foreign key of
        ``imported_chat``).

    Returns
    -------
    ChatImportResult
        The counts (:meth:`ChatImportResult.counts`) and ``chat_ids``.

    Raises
    ------
    ImportFormatError
        A format violation. ``field`` starts with ``session.`` or
        ``message.`` and ``index`` is the record's position in
        ``sessions`` or ``messages`` respectively.

    Notes
    -----
    Control characters in chat text become U+FFFD; a title's line breaks
    become spaces. An unknown ``mode`` is stored as null (read leniently
    anyway), and so is an unknown message ``effort``.
    """
    latest = datetime.now(timezone.utc) + _IMPORT_FUTURE_SLACK
    checked = _check_sessions(sessions, messages, latest)
    result = ChatImportResult()

    session.flush()
    # Native keys first: an imported_chat row is the stronger claim.
    existing: dict[str, int] = {
        _origin_key(uid, target, created_at): target
        for target, uid, created_at in session.exec(
            select(
                ChatSessionRow.id, ChatSessionRow.owner_uid, ChatSessionRow.created_at
            )
        ).all()
    }
    existing.update(
        session.exec(select(ImportedChat.origin_key, ImportedChat.session_id)).all()
    )
    next_session = (session.exec(select(func.max(ChatSessionRow.id))).one() or 0) + 1
    next_message = (session.exec(select(func.max(ChatMessageRow.id))).one() or 0) + 1

    session_rows: list[dict[str, Any]] = []
    message_rows: list[tuple] = []
    link_rows: list[dict[str, Any]] = []
    for item in checked:
        target = existing.get(item.origin_key)
        if target is not None:
            result.chat_ids[item.source_id] = target
            result.matched_existing += 1
            continue
        if item.oversize:
            result.skipped_oversize += 1
            continue
        new_session = next_session
        next_session += 1
        ids: dict[int, int] = {}
        for message in item.messages:
            ids[message.source_id] = next_message
            parent = None if message.parent is None else ids[message.parent]
            # In _IMPORT_MESSAGE_COLUMNS order: values follow _COPIED_COLUMNS.
            message_rows.append(
                (next_message, new_session, parent, *message.values.values())
            )
            next_message += 1
        session_rows.append(
            {
                "id": new_session,
                **item.values,
                "owner_uid": owner_uid,
                "active_leaf_id": None if item.leaf is None else ids[item.leaf],
            }
        )
        link_rows.append(
            {
                "origin_key": item.origin_key,
                "session_id": new_session,
                "import_id": import_id,
            }
        )
        result.chat_ids[item.source_id] = new_session
        result.sessions += 1
        result.messages += len(item.messages)
        result.providers.add(item.values["provider"])

    if session_rows:
        session.execute(insert(ChatSessionRow.__table__), session_rows)
        session.execute(insert(ImportedChat.__table__), link_rows)
    if message_rows:
        # The DB-API's executemany directly: at the row caps SQLAlchemy's
        # per-row parameter processing costs as much as SQLite's insert.
        session.connection().exec_driver_sql(_IMPORT_MESSAGE_INSERT, message_rows)
    return result


def _rating_target(session_id: int, message_id: int) -> ChatMessageRow:
    """Return the turn-ending assistant row ``message_id``, or 422.

    A row qualifies when it is an assistant row of the session whose
    ``tool_calls`` is ``'[]'`` or whose ``error`` is set, and no assistant
    or tool row has it as ``parent_id`` (a continued truncated row and a
    row stopped mid-tools have such children). ``finish_reason`` cannot mark
    the end of a turn: every round row stores its own.
    """
    invalid = ServeError(
        422,
        "only the final reply of a turn can be rated",
        code="feedback_target_invalid",
    )
    with get_session() as session:
        row = session.get(ChatMessageRow, message_id)
        if (
            row is None
            or row.session_id != session_id
            or row.role != "assistant"
            or (row.tool_calls != "[]" and not row.error)
        ):
            raise invalid
        child = session.exec(
            select(ChatMessageRow.id)
            .where(ChatMessageRow.parent_id == message_id)
            .where(col(ChatMessageRow.role).in_(("assistant", "tool")))
            .limit(1)
        ).first()
        if child is not None:
            raise invalid
        session.expunge(row)
    return row


@router.put("/sessions/{session_id}/messages/{message_id}/feedback")
def rate_message(
    session_id: int, message_id: int, body: FeedbackBody, request: Request
) -> dict:
    """Rate the final reply of a turn (thumbs up or down, with a reason).

    Takes no turn lease and needs no budget or provider key: a rating is
    allowed while another turn streams. Rating is not activity, so the
    session's ``updated_at`` does not move.

    Returns
    -------
    dict
        The stored ``rating``, ``rating_reason``, ``rating_comment`` and
        ``rated_at``.

    Raises
    ------
    ServeError
        404 ``not_found``; 422 ``feedback_target_invalid`` for a row that is
        not a turn-ending assistant row, or a reason / comment with ``1``.
    """
    _preflight(request, session_id, message_id, turn=False)
    _rating_target(session_id, message_id)
    if body.rating == 1 and (body.reason is not None or body.comment is not None):
        raise ServeError(
            422,
            "a reason or comment goes only with a thumbs-down",
            code="feedback_target_invalid",
        )
    with get_session() as session:
        row = session.get(ChatMessageRow, message_id)
        row.rating = body.rating
        row.rating_reason = body.reason
        row.rating_comment = body.comment
        row.rated_at = _now_iso()
        session.add(row)
        session.commit()
        session.refresh(row)
        return {
            "rating": row.rating,
            "rating_reason": row.rating_reason,
            "rating_comment": row.rating_comment,
            "rated_at": row.rated_at,
        }


@router.delete("/sessions/{session_id}/messages/{message_id}/feedback", status_code=204)
def clear_rating(session_id: int, message_id: int, request: Request) -> Response:
    """Clear the rating of a turn-ending assistant row (idempotent)."""
    _preflight(request, session_id, message_id, turn=False)
    _rating_target(session_id, message_id)
    with get_session() as session:
        row = session.get(ChatMessageRow, message_id)
        row.rating = row.rating_reason = row.rating_comment = row.rated_at = None
        session.add(row)
        session.commit()
    return Response(status_code=204)


__all__ = ["router", "stop_all_turns"]
