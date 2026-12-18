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

_RANK = {
    state: rank
    for rank, state in enumerate(("blocked", "stale", "gone", "pending", "ok", "none"))
}
"""Which file state the overall state shows: the lowest rank, the first on a tie."""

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
        ``state`` and ``reason`` (the overall state of the rules files, the
        worst one by rank: blocked, stale, gone, pending, ok, none; ``None``
        in production) and ``files`` (one ``{"agent", "path", "state",
        "reason"}`` per set-up agent; empty when ``off`` and in
        production). A project that is not initialized answers an empty
        list.
    """
    state = portal_state(request)
    remote = project.ctx.remote
    out: dict[str, Any] = {
        "instructions": [],
        "used_chars": 0,
        "max_chars": notes.INSTRUCTIONS_TOTAL_CHARS,
        "source": "platform" if project.source == "platform" else "local",
        "platform_url": remote.url if remote is not None else None,
        "state": None,
        "reason": None,
        "files": [],
    }
    production = state.mode == "production"
    if project.initialized_at is None:
        if not production:
            out["state"] = "off"
            out["reason"] = "the project is not initialized"
        return out
    found = instructions.read_instructions(
        state, project.id, project.source, project.ctx, timeout=READ_TIMEOUT_SECONDS
    )
    out["instructions"] = [dict(item) for item in found.items]
    out["used_chars"] = sum(len(item["body"]) for item in found.items)
    if production:
        return out
    try:
        why, agents = instructions.off_or_agents(project.id)
    except Exception as exc:  # noqa: BLE001 - the card shows the state, not a 500
        out["state"] = "stale"
        out["reason"] = f"the project could not be read ({type(exc).__name__})"
        return out
    if why is not None:
        out["state"], out["reason"] = "off", why
        return out
    files = instructions.file_states(project.root, found, agents)
    if not files:
        out["state"], out["reason"] = "off", instructions.NO_AGENT_REASON
        return out
    # One overall state, by rank and not by file order.
    shown = min(files, key=lambda f: _RANK.get(f["state"] or "", len(_RANK)))
    out["state"], out["reason"] = shown["state"], shown["reason"]
    out["files"] = files
    return out


__all__ = ["READ_TIMEOUT_SECONDS", "instructions_router"]
