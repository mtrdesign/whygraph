"""The agent endpoint's Settings routes: switches and tokens (plan 77 section 5.5).

Every route is **production-only** (:func:`~whygraph.portal.deps.require_production`
runs first, so local mode answers ``404``) and needs ``project.configure``.

* ``GET /api/projects/{slug}/agent-endpoint`` - the two switches, the URL
  an agent calls and the project's tokens (never a token value).
* ``PATCH`` - flips ``enabled`` and / or ``files``.
* ``POST .../tokens`` - issues a token; the raw ``wga_...`` value is in
  this one response and nowhere else (no list, log, audit field or error).
* ``DELETE .../tokens/{uid}`` - revokes a live token of this project.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict
from sqlmodel import col, select

from . import agent_tokens
from .audit import audit
from .authz import Action, OrgAccess
from .db import get_session
from .deps import (
    ApiError,
    BoundProject,
    current_org,
    current_user,
    portal_state,
    project_access,
    require_production,
)
from .models import AgentToken, Project, User
from .people import user_label
from .security import Principal
from .sessions import hash_token

agent_endpoint_router = APIRouter(dependencies=[Depends(require_production)])
"""Every route of this module; included before the ``/api`` 404 catch-all."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EndpointBody(_Strict):
    """``PATCH /api/projects/{slug}/agent-endpoint``."""

    enabled: bool | None = None
    files: bool | None = None

    model_config = ConfigDict(extra="forbid", strict=True)


class TokenBody(_Strict):
    """``POST /api/projects/{slug}/agent-endpoint/tokens``."""

    name: str


def _row(token: AgentToken, creator: User | None) -> dict:
    """One token as the list shows it (never ``id``, never the hash)."""
    created_by = None
    if creator is not None:
        created_by = user_label(
            creator.display_name, creator.github_login, creator.deleted_at
        )[0]
    return {
        "uid": token.uid,
        "name": token.name,
        "created_by": created_by,
        "created_at": token.created_at,
        "last_used_at": token.last_used_at,
        "revoked_at": token.revoked_at,
        "revoked_reason": token.revoked_reason,
    }


@agent_endpoint_router.get("/api/projects/{slug}/agent-endpoint")
def get_agent_endpoint(
    request: Request,
    project: BoundProject = Depends(project_access(Action.PROJECT_CONFIGURE)),
    access: OrgAccess = Depends(current_org),
) -> dict:
    """The switches, the endpoint URL and the tokens (live first, then revoked).

    Returns
    -------
    dict
        ``{"enabled", "files", "url", "max_tokens", "tokens"}``; each group
        of tokens is newest first.
    """
    state = portal_state(request)
    assert state.base_url is not None  # production startup set it
    url = state.base_url.org_origin(access.org_slug) + f"/mcp/{project.slug}/agent"
    with get_session() as db:
        row = db.get(Project, project.id)
        assert row is not None
        found = db.exec(
            select(AgentToken, User)
            .outerjoin(User, col(User.id) == col(AgentToken.created_by))
            .where(col(AgentToken.project_id) == project.id)
            .order_by(
                col(AgentToken.revoked_at).is_not(None),
                col(AgentToken.created_at).desc(),
                col(AgentToken.id).desc(),
            )
        ).all()
        return {
            "enabled": bool(row.agent_endpoint),
            "files": bool(row.agent_endpoint_files),
            "url": url,
            "max_tokens": agent_tokens.MAX_LIVE,
            "tokens": [_row(token, creator) for token, creator in found],
        }


@agent_endpoint_router.patch("/api/projects/{slug}/agent-endpoint")
def patch_agent_endpoint(
    body: EndpointBody,
    request: Request,
    project: BoundProject = Depends(project_access(Action.PROJECT_CONFIGURE)),
    access: OrgAccess = Depends(current_org),
    principal: Principal = Depends(current_user),
) -> dict:
    """Switch the endpoint and / or file reading on or off.

    ``files: true`` while the endpoint is off is stored; it has no effect
    until the endpoint is on. Neither field is ``422``.

    Returns
    -------
    dict
        ``{"enabled": bool, "files": bool}``.
    """
    if body.enabled is None and body.files is None:
        raise ApiError(422, "nothing to change: set enabled or files")
    with get_session() as db:
        row = db.exec(
            select(Project).where(Project.id == project.id).with_for_update()
        ).one()
        was_enabled, was_files = (
            bool(row.agent_endpoint),
            bool(row.agent_endpoint_files),
        )
        if body.enabled is not None:
            row.agent_endpoint = body.enabled
        if body.files is not None:
            row.agent_endpoint_files = body.files
        db.add(row)
        db.flush()
        enabled, files = bool(row.agent_endpoint), bool(row.agent_endpoint_files)
    fields = {
        "uid": principal.uid,
        "org_id": project.org_id,
        "org": access.org_slug,
        "project": project.slug,
    }
    if enabled != was_enabled:
        audit(
            "agent_endpoint_enabled" if enabled else "agent_endpoint_disabled",
            request,
            **fields,
        )
    if files != was_files:
        audit("agent_endpoint_files_changed", request, files=files, **fields)
    return {"enabled": enabled, "files": files}


@agent_endpoint_router.post(
    "/api/projects/{slug}/agent-endpoint/tokens", status_code=201
)
def post_agent_token(
    body: TokenBody,
    request: Request,
    project: BoundProject = Depends(project_access(Action.PROJECT_CONFIGURE)),
    access: OrgAccess = Depends(current_org),
    principal: Principal = Depends(current_user),
) -> dict:
    """Issue a token (also while the endpoint is off).

    Returns
    -------
    dict
        The token's row plus ``"token"``: the raw ``wga_...`` value, shown
        this once.

    Raises
    ------
    ApiError
        ``422 bad_token_name``, ``409 agent_token_limit``, ``404`` when the
        project is gone.
    """
    name = agent_tokens.clean_name(body.name)
    if name is None:
        raise ApiError(
            422,
            "Use a token name of 1-64 letters, digits, dots, underscores, "
            "dashes and spaces.",
            code="bad_token_name",
        )
    with get_session() as db:
        row = db.get(Project, project.id)
        assert row is not None
        try:
            token = agent_tokens.issue(
                db, project=row, name=name, created_by=principal.user_id
            )
        except agent_tokens.TokenLimit:
            raise ApiError(
                409,
                "This project has 20 agent tokens, the most allowed. Revoke one first.",
                code="agent_token_limit",
            ) from None
        except agent_tokens.ProjectGone:
            raise ApiError(404, f"project {project.slug!r} not found") from None
        stored = db.exec(
            select(AgentToken).where(col(AgentToken.token_hash) == hash_token(token))
        ).one()
        created = _row(stored, db.get(User, principal.user_id))
    audit(
        "agent_token_created",
        request,
        uid=principal.uid,
        org_id=project.org_id,
        org=access.org_slug,
        project=project.slug,
        agent_token=created["uid"],
        name=name,
    )
    return {**created, "token": token}


@agent_endpoint_router.delete(
    "/api/projects/{slug}/agent-endpoint/tokens/{uid}", status_code=204
)
def delete_agent_token(
    uid: str,
    request: Request,
    project: BoundProject = Depends(project_access(Action.PROJECT_CONFIGURE)),
    access: OrgAccess = Depends(current_org),
    principal: Principal = Depends(current_user),
) -> Response:
    """Revoke a live token of this project; an unknown or foreign one is ``404``."""
    with get_session() as db:
        name = db.exec(
            select(AgentToken.name).where(
                col(AgentToken.uid) == uid,
                col(AgentToken.project_id) == project.id,
                col(AgentToken.revoked_at).is_(None),
            )
        ).first()
        revoked = name is not None and agent_tokens.revoke(
            db, uid, project_id=project.id, by=principal.user_id
        )
    if not revoked:
        raise ApiError(404, "no such agent token", code="not_found")
    audit(
        "agent_token_revoked",
        request,
        uid=principal.uid,
        org_id=project.org_id,
        org=access.org_slug,
        project=project.slug,
        agent_token=uid,
        name=name,
    )
    return Response(status_code=204)


__all__ = ["EndpointBody", "TokenBody", "agent_endpoint_router"]
