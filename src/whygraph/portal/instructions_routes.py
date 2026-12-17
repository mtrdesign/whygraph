"""The team-instructions read route (plan 74 section 5.7).

``GET /api/projects/{slug}/instructions``: the confirmed instructions, the
characters they use, and the state of the project's rules file. Its own
router on ``project.read`` with :func:`~whygraph.portal.deps.project_access`,
not the notes routers: a linked project has no WhyGraph database, and
``linked_guard("Notes")`` refuses it. It works in both modes and writes
nothing; the file state is computed for each request.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request

from whygraph.mcp import notes

from . import instructions
from .authz import Action
from .deps import BoundProject, portal_state, project_access

instructions_router = APIRouter()
"""The read route (both modes); included before the ``/api`` 404 catch-all."""

READ_TIMEOUT_SECONDS = 5.0
"""The platform read's budget for a linked project."""


@instructions_router.get("/api/projects/{slug}/instructions")
def get_instructions(
    request: Request,
    project: BoundProject = Depends(project_access(Action.PROJECT_READ)),
) -> dict[str, Any]:
    """The project's team instructions and its rules file's state.

    Returns
    -------
    dict
        ``instructions`` (``id``, ``body``, ``confirmed_at``, oldest
        first), ``used_chars``, ``max_chars``, ``source``, ``platform_url``
        and ``file`` (``{"state", "reason"}``; ``None`` in production). A
        project that is not initialized answers an empty list.
    """
    state = portal_state(request)
    remote = project.ctx.remote
    out: dict[str, Any] = {
        "instructions": [],
        "used_chars": 0,
        "max_chars": notes.INSTRUCTIONS_TOTAL_CHARS,
        "source": "platform" if project.source == "platform" else "local",
        "platform_url": remote.url if remote is not None else None,
        "file": None,
    }
    production = state.mode == "production"
    if project.initialized_at is None:
        if not production:
            out["file"] = {"state": "off", "reason": "the project is not initialized"}
        return out
    found = instructions.read_instructions(
        state, project.id, project.source, project.ctx, timeout=READ_TIMEOUT_SECONDS
    )
    out["instructions"] = [dict(item) for item in found.items]
    out["used_chars"] = sum(len(item["body"]) for item in found.items)
    if production:
        return out
    try:
        why = instructions.off_reason(project.id)
        agents = instructions.set_up_agents(project.id) if why is None else ()
    except Exception as exc:  # noqa: BLE001 - the card shows the state, not a 500
        out["file"] = {
            "state": "stale",
            "reason": f"the project could not be read ({type(exc).__name__})",
        }
        return out
    if why is not None:
        out["file"] = {"state": "off", "reason": why}
    else:
        # One state for the set-up agents' files: the first that is not
        # up to date, else the first (plan 83 step 2b lists each file).
        files = instructions.file_states(project.root, found, agents) or [
            {"state": "off", "reason": instructions.NO_AGENT_REASON}
        ]
        shown = next((f for f in files if f["state"] not in ("ok", "none")), files[0])
        out["file"] = {"state": shown["state"], "reason": shown["reason"]}
    return out


__all__ = ["READ_TIMEOUT_SECONDS", "instructions_router"]
