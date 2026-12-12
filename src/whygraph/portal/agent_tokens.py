"""Agent tokens: a project's agent endpoint credential (plan 77).

A token is ``wga_`` plus 32 random bytes (:func:`secrets.token_urlsafe`);
the ``agent_tokens`` table stores only its SHA-256
(:func:`whygraph.portal.sessions.hash_token`), so a database read alone can
never be replayed as a token. A token is a **service credential**: a project
admin issues it, it reaches one project's agent endpoint as a viewer, and it
outlives its creator. No user stands behind it, so it is not a
:class:`~whygraph.portal.security.Principal`.

:func:`lookup` reads the token, its project and its org fresh on every call
(no cache), so a switch change, a suspension or a soft delete applies to the
next request. Revocation records a reason
(:data:`~whygraph.portal.models.AGENT_TOKEN_REVOKED_REASONS`): an admin's
``revoked``, or ``project_deleted`` / ``org_deleted`` from the routes that
delete them (``revoke_for_*``, called **before** the delete, because the
delete sets the row's ``project_id`` / ``org_id`` to ``NULL``). A restore
revives nothing.

Expiry: a token unused for :data:`IDLE` (90 days), counted from its last use
or, never used, from its creation, is revoked as ``idle`` - by :func:`lookup`
when it is presented, and by :func:`sweep` (production's start-up + hourly
task) otherwise. Unlike a connection token there is no "unused within an
hour" rule: an admin pastes this token into another system, which may first
call much later. The sweep also revokes live rows whose project row is gone
and deletes rows revoked :data:`PURGE_AFTER` (30 days) ago.

Every function here is sync (it runs in a worker thread). Timestamps are
ISO-8601 UTC strings in the one format :mod:`whygraph.portal.models`
writes, so they compare correctly as strings; :func:`_now` is the clock
(tests age rows instead of patching it). No token value is ever logged,
put in an exception or returned, except by :func:`issue`.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, or_, update
from sqlmodel import Session, col, select

from .db import get_session
from .models import AgentToken, Organization, Project
from .sessions import hash_token

TOKEN_PREFIX = "wga_"
"""What every agent token starts with (also matched by the redaction pattern)."""

TOKEN_RE = re.compile(r"wga_[A-Za-z0-9_-]{43}")
"""The exact shape of a token :func:`issue` hands out."""

NAME_RE = re.compile(r"[A-Za-z0-9._ -]{1,64}")
"""A token's name, after :func:`clean_name` stripped it."""

IDLE = timedelta(days=90)
"""A token unused (or, never used, issued) this long ago is revoked as ``idle``."""

PURGE_AFTER = timedelta(days=30)
""":func:`sweep` deletes a row revoked this long ago."""

TOUCH_EVERY = timedelta(minutes=5)
"""``last_used_at`` is written at most this often (the first use always)."""

MAX_LIVE = 20
"""Most live (not revoked) tokens one project holds; :func:`issue` refuses the next."""


class TokenLimit(Exception):
    """:func:`issue` found :data:`MAX_LIVE` live tokens on the project already."""


class ProjectGone(Exception):
    """:func:`issue` found the project, or its org, deleted or soft-deleted."""


@dataclass(frozen=True)
class AgentAccess:
    """A live agent token joined with its project and org.

    Attributes
    ----------
    token_id : int
        ``agent_tokens.id``.
    uid : str
        ``agent_tokens.uid`` - what logs and lists name.
    name : str
        The token's name.
    last_used_at : str or None
        When the token was last used (``None``: this is its first use).
    created_at : str
        When the token was issued.
    project : Project
        The project row, read in the same select and expunged, so it is
        usable after the session closed (its ``agent_endpoint`` /
        ``agent_endpoint_files`` switches are this request's values).
    org_slug : str
        The project's org.
    org_suspended : bool
        Whether a platform administrator suspended that org; :func:`lookup`
        does not refuse it, the caller does.
    """

    token_id: int
    uid: str
    name: str
    last_used_at: str | None
    created_at: str
    project: Project
    org_slug: str
    org_suspended: bool


@dataclass(frozen=True)
class Refusal:
    """Why :func:`lookup` refused a token.

    Attributes
    ----------
    code : str
        ``"invalid_token"`` (unknown or malformed) or ``"token_revoked"``.
    reason : str or None
        For ``token_revoked``, one of
        :data:`~whygraph.portal.models.AGENT_TOKEN_REVOKED_REASONS`; ``None``
        for ``invalid_token``.
    """

    code: str
    reason: str | None = None


INVALID = Refusal("invalid_token")
"""The refusal of an unknown or malformed token."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def _live() -> list:
    return [col(AgentToken.revoked_at).is_(None)]


def _idle(now: datetime):  # noqa: ANN202 -- a SQL expression
    """Rows last used, or never used and issued, more than :data:`IDLE` ago."""
    return func.coalesce(
        col(AgentToken.last_used_at), col(AgentToken.created_at)
    ) < _iso(now - IDLE)


def clean_name(raw: object) -> str | None:
    """Strip a token name and return it when it matches :data:`NAME_RE`, else ``None``.

    Parameters
    ----------
    raw : object
        The name as sent; anything that is not a string is refused.

    Returns
    -------
    str or None
        The stripped name, or ``None`` when it is empty, too long or holds
        another character.
    """
    if not isinstance(raw, str):
        return None
    name = raw.strip()
    return name if NAME_RE.fullmatch(name) is not None else None


def issue(db: Session, *, project: Project, name: str, created_by: int | None) -> str:
    """Issue a token for ``project`` and return it.

    The project's org row is locked ``FOR SHARE`` and the project row
    ``FOR UPDATE`` first (org before project, the order of an org purge), so
    the live count cannot race another issue, and a soft delete of the
    project or org either waits for this transaction and then revokes the
    new row, or commits first and makes this call refuse.

    Parameters
    ----------
    db : Session
        An open portal DB session; the caller commits (and has checked that
        the caller may configure the project).
    project : Project
        The one project the token reaches (its org comes from the row).
    name : str
        The token's name, already cleaned (:func:`clean_name`).
    created_by : int or None
        ``users.id`` of the admin who issues it.

    Returns
    -------
    str
        The raw ``wga_...`` token - it belongs only in the create route's
        response, never in a log, an audit record or the database.

    Raises
    ------
    ValueError
        When ``name`` is not a clean :data:`NAME_RE` name.
    ProjectGone
        When the project or its org is gone or soft-deleted.
    TokenLimit
        When the project already holds :data:`MAX_LIVE` live tokens.
    """
    if clean_name(name) != name:
        raise ValueError("name must match [A-Za-z0-9._ -]{1,64}, stripped")
    assert project.id is not None
    org = db.exec(
        select(Organization.id, Organization.deleted_at)
        .where(Organization.id == project.org_id)
        .with_for_update(read=True)
    ).first()
    row = db.exec(
        select(Project.org_id, Project.deleted_at)
        .where(Project.id == project.id)
        .with_for_update()
    ).first()
    if (
        org is None
        or org[1] is not None
        or row is None
        or row[1] is not None
        or row[0] != project.org_id
    ):
        raise ProjectGone()
    live = db.exec(
        select(func.count(col(AgentToken.id))).where(
            col(AgentToken.project_id) == project.id, *_live()
        )
    ).one()
    if live >= MAX_LIVE:
        raise TokenLimit()
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    db.add(
        AgentToken(
            token_hash=hash_token(token),
            org_id=project.org_id,
            project_id=project.id,
            name=name,
            created_by=created_by,
            created_at=_iso(_now()),
        )
    )
    db.flush()
    return token


def lookup(db: Session, raw: str) -> AgentAccess | Refusal:
    """Return the access a raw token grants, or why it is refused.

    The refusals, in order: an unknown or malformed token (``invalid_token``;
    a malformed one issues no query); a revoked one (``token_revoked`` + its
    reason); a token whose project is gone or soft-deleted
    (``project_deleted``); one whose org is (``org_deleted``); an idle one
    (``idle`` - the row is revoked). Only the ``idle`` refusal writes. A
    suspended org is not refused here (``org_suspended`` says so). The row
    is read on every call; nothing is cached. The token is found by its
    unique hash, so no constant-time compare is needed.

    Parameters
    ----------
    db : Session
        An open portal DB session; the caller commits (an ``idle`` refusal
        writes the revocation).
    raw : str
        The bearer token.

    Returns
    -------
    AgentAccess or Refusal
        The live token with its project and org, or the :class:`Refusal`.
    """
    if not raw or TOKEN_RE.fullmatch(raw) is None:
        return INVALID
    found = db.exec(
        select(AgentToken, Project, Organization.slug, Organization.suspended_at)
        .outerjoin(
            Project,
            (col(Project.id) == col(AgentToken.project_id))
            & (col(Project.org_id) == col(AgentToken.org_id))
            & col(Project.deleted_at).is_(None),
        )
        .outerjoin(
            Organization,
            (col(Organization.id) == col(Project.org_id))
            & col(Organization.deleted_at).is_(None),
        )
        .where(col(AgentToken.token_hash) == hash_token(raw))
    ).first()
    if found is None:
        return INVALID
    token, project, org_slug, suspended_at = found
    if token.revoked_at is not None:
        return Refusal("token_revoked", token.revoked_reason)
    if project is None:
        return Refusal("token_revoked", "project_deleted")
    if org_slug is None:
        return Refusal("token_revoked", "org_deleted")
    assert token.id is not None
    if (token.last_used_at or token.created_at) < _iso(_now() - IDLE):
        _revoke_where(db, "idle", col(AgentToken.id) == token.id)
        return Refusal("token_revoked", "idle")
    db.expunge(project)
    return AgentAccess(
        token_id=token.id,
        uid=token.uid,
        name=token.name,
        last_used_at=token.last_used_at,
        created_at=token.created_at,
        project=project,
        org_slug=org_slug,
        org_suspended=suspended_at is not None,
    )


def is_stale(access: AgentAccess) -> bool:
    """Whether a token's ``last_used_at`` should be written now."""
    last = access.last_used_at
    return last is None or last < _iso(_now() - TOUCH_EVERY)


def touch(token_id: int) -> bool:
    """Record that a token was used: always the first time, then every :data:`TOUCH_EVERY`.

    Runs in its own session, so the caller's lookup session is already
    committed and closed.

    Parameters
    ----------
    token_id : int
        ``agent_tokens.id``.

    Returns
    -------
    bool
        Whether a row was written (never for a revoked token).
    """
    now = _now()
    with get_session() as db:
        result = db.exec(
            update(AgentToken)
            .where(
                col(AgentToken.id) == token_id,
                *_live(),
                or_(
                    col(AgentToken.last_used_at).is_(None),
                    col(AgentToken.last_used_at) < _iso(now - TOUCH_EVERY),
                ),
            )
            .values(last_used_at=_iso(now))
        )
        return bool(result.rowcount)


def _revoke_where(db: Session, reason: str, *conditions, **values) -> int:  # noqa: ANN002, ANN003
    result = db.exec(
        update(AgentToken)
        .where(*conditions, *_live())
        .values(revoked_at=_iso(_now()), revoked_reason=reason, **values)
    )
    return int(result.rowcount or 0)


def revoke(db: Session, uid: str, *, project_id: int, by: int) -> bool:
    """Revoke one live token of ``project_id`` as ``revoked``, recording who did.

    Parameters
    ----------
    db : Session
        An open portal DB session; the caller commits.
    uid : str
        ``agent_tokens.uid``.
    project_id : int
        The project the caller administers; a token of another project
        matches nothing.
    by : int
        ``users.id`` of the admin, stored as ``revoked_by``.

    Returns
    -------
    bool
        Whether a live token was revoked (``False`` for an unknown, foreign
        or already revoked ``uid``).
    """
    return (
        _revoke_where(
            db,
            "revoked",
            col(AgentToken.uid) == uid,
            col(AgentToken.project_id) == project_id,
            revoked_by=by,
        )
        > 0
    )


def revoke_for_project(db: Session, project_id: int, reason: str) -> int:
    """Revoke every live token of ``project_id``; return how many.

    Run it **before** deleting the project: the delete sets ``project_id``
    to ``NULL``.
    """
    return _revoke_where(db, reason, col(AgentToken.project_id) == project_id)


def revoke_for_org(db: Session, org_id: int, reason: str) -> int:
    """Revoke every live token of ``org_id``; return how many.

    Run it **before** deleting the org's projects and the org.
    """
    return _revoke_where(db, reason, col(AgentToken.org_id) == org_id)


def sweep() -> tuple[int, int]:
    """Revoke idle and project-less tokens; delete rows revoked :data:`PURGE_AFTER` ago.

    A live row without a project (its project was deleted by a path that
    did not revoke it) is revoked as ``project_deleted``; an idle one
    (:data:`IDLE` since its last use or, never used, its creation) as
    ``idle``. Rows revoked more than :data:`PURGE_AFTER` ago are deleted,
    whatever their ``project_id``.

    Returns
    -------
    tuple of int
        ``(revoked, deleted)``.
    """
    now = _now()
    with get_session() as db:
        revoked = _revoke_where(
            db, "project_deleted", col(AgentToken.project_id).is_(None)
        )
        revoked += _revoke_where(db, "idle", _idle(now))
        result = db.exec(
            delete(AgentToken).where(
                col(AgentToken.revoked_at) < _iso(now - PURGE_AFTER)
            )
        )
        return revoked, int(result.rowcount or 0)


__all__ = [
    "IDLE",
    "INVALID",
    "MAX_LIVE",
    "NAME_RE",
    "PURGE_AFTER",
    "TOKEN_PREFIX",
    "TOKEN_RE",
    "TOUCH_EVERY",
    "AgentAccess",
    "ProjectGone",
    "Refusal",
    "TokenLimit",
    "clean_name",
    "is_stale",
    "issue",
    "lookup",
    "revoke",
    "revoke_for_org",
    "revoke_for_project",
    "sweep",
    "touch",
]
