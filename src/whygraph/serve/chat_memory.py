"""Chat's memory: the private drafts behind ``propose_note`` (plan 87).

A note the assistant proposes starts as a :class:`~whygraph.db.models.ChatDraft`
that only the person whose chat it is can read. Their click on **Save** turns
it into a project note; until then no other member can see it by any route,
tool or note count.

Rules every function here keeps:

- **One owner.** Every read and write filters by the caller's uid, in local
  mode too. Another person's draft is a plain ``404``, like one that expired
  or never existed.
- **Save is atomic.** The draft closes inside the transaction that writes the
  note (``propose(before_commit=...)``), so a failure leaves neither half and
  a repeated save finds the first one's result.
- **No text stays behind.** Closing a draft clears its payload.
- **No text in logs.** A database error is logged by class name only, because
  its message can carry the statement's parameters.

Reads never delete. Creating a draft first removes the project's open drafts
older than :data:`DRAFT_MAX_AGE`; an open one past that age already answers
``404``.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Request
from pydantic import BaseModel
from sqlalchemy import update
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, col, delete, select

from whygraph.db import get_session
from whygraph.db.models import ChatDraft, ProjectNote
from whygraph.mcp import notes
from whygraph.mcp.errors import WhyGraphError

from .errors import ServeError, mapped_note_errors

_log = logging.getLogger(__name__)

router = APIRouter()
"""Mounted by :mod:`whygraph.serve.chat`, so under ``.../chat``."""

DRAFT_MAX_AGE = timedelta(days=30)
"""How long an open draft can be saved."""

AUTO_CONFIRM_OUTCOMES = ("created", "own_pending")
"""The save outcomes after which the page may confirm the note at once.

The others are ``confirmed`` (the note already existed), ``own_other`` (the
caller's own pending note, of another kind or revising another note) and
``other_pending`` (another member's proposal): confirming one of those would
confirm something the caller did not read on the card."""


class SaveDraftBody(BaseModel):
    """Body for ``POST .../drafts/{draft_uid}/save``: the text, when edited."""

    body: str | None = None


class _DraftClosed(Exception):
    """The draft was no longer open when its note was about to commit."""


def caller_uid(request: Request) -> str | None:
    """The uid of whoever the guard resolved, in either mode (``None`` if nobody)."""
    principal = request.scope.get("state", {}).get("principal")
    return None if principal is None else principal.uid


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _oldest_open() -> str:
    """The ``created_at`` before which an open draft counts as gone."""
    return _iso(_now() - DRAFT_MAX_AGE)


@contextmanager
def _database_errors() -> Iterator[None]:
    """Turn a database failure into ``503 busy``, logging only its class."""
    try:
        yield
    except SQLAlchemyError as exc:
        _log.warning("chat memory: database error (%s)", type(exc).__name__)
        raise ServeError(
            503, "the project database is busy; retry shortly", code="busy"
        ) from None


# ---------------------------------------------------------------------------
# Creating a draft (the turn's worker)
# ---------------------------------------------------------------------------


def save_draft(
    session_id: int, owner_uid: str | None, kind: str, payload: Mapping[str, Any]
) -> str:
    """Store a private draft and return its uid.

    An open draft of the same chat with the same content is reused, so
    asking for the reply again does not pile up copies.

    Parameters
    ----------
    session_id : int
        The chat the draft belongs to.
    owner_uid : str or None
        Whose chat it is.
    kind : str
        ``note`` or ``preference``.
    payload : Mapping
        What the card shows and the save uses.

    Returns
    -------
    str
        The draft's uid.

    Raises
    ------
    WhyGraphError
        No owner, or the database refused the write.
    """
    if not owner_uid:
        raise WhyGraphError("a suggestion needs a signed-in user")
    text = json.dumps(payload, sort_keys=True)
    now = _iso(_now())
    with _database_errors(), get_session() as session:
        session.exec(  # type: ignore[call-overload]
            delete(ChatDraft).where(
                col(ChatDraft.status) == "open",
                col(ChatDraft.created_at) < _oldest_open(),
            )
        )
        existing = session.exec(
            select(ChatDraft.uid).where(
                ChatDraft.session_id == session_id,
                ChatDraft.owner_uid == owner_uid,
                ChatDraft.kind == kind,
                ChatDraft.payload == text,
                ChatDraft.status == "open",
            )
        ).first()
        if existing is not None:
            return existing
        uid = str(uuid4())
        session.add(
            ChatDraft(
                uid=uid,
                session_id=session_id,
                owner_uid=owner_uid,
                kind=kind,
                payload=text,
                status="open",
                created_at=now,
                updated_at=now,
            )
        )
    return uid


# ---------------------------------------------------------------------------
# Reading and closing one
# ---------------------------------------------------------------------------


def _not_found() -> ServeError:
    return ServeError(404, "this suggestion was not found", code="not_found")


def _closed() -> ServeError:
    return ServeError(409, "this suggestion was dismissed", code="draft_closed")


def _load(draft_uid: str, owner_uid: str | None) -> ChatDraft:
    """The caller's draft, or ``404`` (missing, expired or another person's)."""
    with _database_errors(), get_session() as session:
        row = session.exec(
            select(ChatDraft).where(
                ChatDraft.uid == draft_uid, ChatDraft.owner_uid == (owner_uid or "")
            )
        ).first()
        if row is None or (row.status == "open" and row.created_at < _oldest_open()):
            raise _not_found()
        session.expunge(row)
    return row


def close_draft(
    session: Session, row: ChatDraft, status: str, payload: Mapping[str, Any], **ids
) -> None:
    """Move an open draft to ``status`` in the caller's transaction.

    Parameters
    ----------
    session : Session
        The open write transaction; the caller commits it.
    row : ChatDraft
        The draft, as read before.
    status : str
        ``saved`` or ``dismissed``.
    payload : Mapping
        Replaces the draft's content, so its text does not stay.
    **ids
        ``note_id`` or ``preference_id``, what the draft became.

    Raises
    ------
    _DraftClosed
        The draft is no longer open (saved, dismissed or deleted meanwhile).
    """
    result = session.exec(  # type: ignore[call-overload]
        update(ChatDraft)
        .where(
            col(ChatDraft.uid) == row.uid,
            col(ChatDraft.owner_uid) == row.owner_uid,
            col(ChatDraft.status) == "open",
        )
        .values(
            status=status, payload=json.dumps(payload), updated_at=_iso(_now()), **ids
        )
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        raise _DraftClosed


def _note_status(note_id: int | None) -> str | None:
    """A note's current status, or ``None`` when there is no such note."""
    if note_id is None:
        return None
    with get_session() as session:
        note = session.get(ProjectNote, note_id)
        return None if note is None else note.status


def _replaced_note(note_id: int | None) -> notes.NoteView | None:
    """The note a draft would replace, as the card shows it."""
    if note_id is None:
        return None
    try:
        return notes.get_note(note_id)
    except WhyGraphError:
        return None


def draft_view(row: ChatDraft) -> dict[str, Any]:
    """Serialize a draft for its owner's card.

    Parameters
    ----------
    row : ChatDraft
        A draft its owner may read.

    Returns
    -------
    dict
        ``draft_uid``, ``kind`` and ``status``; for an open one its content
        (``note`` or ``body``), for a saved one ``outcome`` and what it
        became.
    """
    payload = json.loads(row.payload)
    view: dict[str, Any] = {
        "draft_uid": row.uid,
        "kind": row.kind,
        "status": row.status,
        "created_at": row.created_at,
    }
    if row.status == "open" and row.kind == "note":
        view["note"] = {
            "body": payload["body"],
            "kind": payload["kind"],
            "anchor": payload["shown_anchor"],
            "refs": payload["refs"],
            "basis": payload["basis"],
            "replaces": _replaced_note(payload["supersedes_id"]),
        }
    elif row.status == "open":
        view["body"] = payload["body"]
    elif row.status == "saved":
        view["outcome"] = payload.get("outcome")
        view["note_id"] = row.note_id
        view["note_status"] = _note_status(row.note_id)
        view["preference_id"] = row.preference_id
    return view


@router.get("/drafts/{draft_uid}")
def get_draft(draft_uid: str, request: Request) -> dict:
    """One of the caller's drafts, for its card."""
    row = _load(draft_uid, caller_uid(request))
    with _database_errors():
        return draft_view(row)


@router.post("/drafts/{draft_uid}/dismiss")
def dismiss_draft(draft_uid: str, request: Request) -> dict:
    """Close a draft without saving it, and clear its text (idempotent)."""
    row = _load(draft_uid, caller_uid(request))
    if row.status == "open":
        try:
            with _database_errors(), get_session() as session:
                close_draft(session, row, "dismissed", {})
        except _DraftClosed:
            pass  # another tab was first; answer with what it did
        row = _load(draft_uid, row.owner_uid)
    if row.status == "saved":
        raise ServeError(409, "this suggestion was already saved", code="draft_closed")
    return draft_view(row)


@router.post("/drafts/{draft_uid}/save")
def save(draft_uid: str, payload: SaveDraftBody, request: Request) -> dict:
    """Save a draft for the team: write its note as a proposal.

    The page confirms the note afterwards through the notes route, and only
    for an outcome in :data:`AUTO_CONFIRM_OUTCOMES`. A draft that is already
    saved answers with the first save's result and ignores ``body``.

    Returns
    -------
    dict
        The draft, saved.

    Raises
    ------
    ServeError
        ``404 not_found``; ``409 draft_closed`` (dismissed); ``409
        draft_stale`` (the lines a range draft points at changed); a notes
        error with its own status, which leaves the draft open.
    """
    row = _load(draft_uid, caller_uid(request))
    if row.status == "open":
        try:
            with _database_errors(), mapped_note_errors():
                _save_note(row, payload.body)
        except _DraftClosed:
            pass  # saved, dismissed or deleted meanwhile: answer with that
        row = _load(draft_uid, row.owner_uid)
    if row.status == "dismissed":
        raise _closed()
    with _database_errors():
        return draft_view(row)


def _save_note(row: ChatDraft, edited: str | None) -> None:
    """Propose the draft's note and close the draft in the same transaction."""
    draft = json.loads(row.payload)
    body = draft["body"] if edited is None else edited
    notes.refuse_secret_text(body)

    def close(session: Session, note: ProjectNote, duplicate: bool) -> None:
        if (
            not duplicate
            and note.anchor_kind == "range"
            and note.content_hash != draft["content_hash"]
        ):
            raise ServeError(
                409,
                "the lines this suggestion points at changed; ask Chat again",
                code="draft_stale",
            )
        close_draft(
            session,
            row,
            "saved",
            {"outcome": _outcome(note, duplicate, row.owner_uid, draft)},
            note_id=note.id,
        )

    notes.propose(
        body,
        draft["kind"],
        draft["anchor"],
        source="chat",
        actor_uid=row.owner_uid,
        origin=f"chat:{row.session_id}",
        refs=draft["refs"],
        supersedes_id=draft["supersedes_id"],
        before_commit=close,
    )


def _outcome(
    note: ProjectNote, duplicate: bool, owner_uid: str, draft: Mapping[str, Any]
) -> str:
    """What saving a draft led to (see :data:`AUTO_CONFIRM_OUTCOMES`)."""
    if not duplicate:
        return "created"
    if note.status == "confirmed":
        return "confirmed"
    if note.proposed_by != owner_uid:
        return "other_pending"
    same = (note.kind, note.supersedes_id) == (draft["kind"], draft["supersedes_id"])
    return "own_pending" if same else "own_other"


__all__ = [
    "AUTO_CONFIRM_OUTCOMES",
    "DRAFT_MAX_AGE",
    "caller_uid",
    "close_draft",
    "draft_view",
    "router",
    "save_draft",
]
