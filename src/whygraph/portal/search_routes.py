"""The search index over REST: ``/api/projects/{slug}/search-index`` (plan 75 section 5.8).

Two routers, mounted by :mod:`whygraph.portal.app` with
``linked_guard("Search")``, in both modes:

- :data:`search_read_router` (``project.read``): ``GET`` - the resolved
  ``[search]`` values, which of them the project inherits, the state of the
  key, how much of the default branch is embedded, and the state of the
  sync;
- :data:`search_write_router` (``project.configure``): ``POST /rebuild`` -
  "Update index".

Only the routes live here. The sync, its single-flight and its guards are
:mod:`whygraph.portal.search_index`, which the scan runner also calls.

``last_error`` is one of the fixed codes of
:data:`whygraph.analyze.embeddings.ERROR_CODES`. No answer of these routes
carries a provider's message, body or address.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from whygraph.analyze.embeddings import SEMANTIC, coverage, space_key
from whygraph.db.engine import get_session as project_session
from whygraph.serve.errors import ServeError
from whygraph.services.llm import LlmError
from whygraph.services.llm.embedding import DEFAULT_EMBED_MODELS

from . import search_index
from .config_layers import load_layer
from .db import get_session
from .deps import BoundProject, bound_project, current_user, portal_state
from .security import Principal

search_read_router = APIRouter()
"""``GET``; mounted under ``project_db_access(PROJECT_READ)``."""

search_write_router = APIRouter()
"""``POST /rebuild``; mounted under ``project_db_access(PROJECT_CONFIGURE)``."""

KEYLESS_PROVIDERS: frozenset[str] = frozenset({"ollama"})
"""Embedding providers that need no stored key."""

_SEARCH_KEYS = ("mode", "provider", "model")


class Inherited(BaseModel):
    """Which ``[search]`` values the project's own layer does not set.

    Attributes
    ----------
    mode, provider, model : bool
        ``True`` when the project layer has no such key, so the value
        comes from the org defaults (or, with none there, the built-in
        default).
    """

    mode: bool
    provider: bool
    model: bool


class SearchIndexView(BaseModel):
    """The body of ``GET /api/projects/{slug}/search-index``.

    Attributes
    ----------
    mode : {"keyword", "semantic"}
        The resolved ``[search].mode``.
    provider : str or None
        The resolved embedding provider; ``None`` when none is set.
    model : str or None
        The resolved embedding model: ``[search].model``, else the
        provider's default; ``None`` when there is neither (Ollama has no
        default).
    inherited : Inherited
        Which of the three the project does not set itself.
    key : {"set", "missing", "not_needed"}
        The state of the provider's stored key. ``not_needed`` in keyword
        mode and for Ollama; ``missing`` also when semantic mode names no
        provider.
    embedded, failed, total : int
        Default-branch commits with a vector in the current space, those
        the provider refused, and all of them. In keyword mode the counts
        are those of the space the stored provider and model name; all
        three are ``0`` when they name none.
    running : bool
        Whether a sync is in flight.
    last_error : str or None
        The fixed code the last sync ended with
        (:func:`whygraph.portal.search_index.last_error`): one of
        ``no_key``, ``rejected``, ``rate_limited``, ``bad_request``,
        ``input_rejected``, ``unreachable``, ``budget`` and ``unexpected``
        (:data:`whygraph.analyze.embeddings.ERROR_CODES`).
    """

    mode: Literal["keyword", "semantic"]
    provider: str | None
    model: str | None
    inherited: Inherited
    key: Literal["set", "missing", "not_needed"]
    embedded: int
    failed: int
    total: int
    running: bool
    last_error: str | None


class RebuildView(SearchIndexView):
    """The ``202`` body of ``POST /api/projects/{slug}/search-index/rebuild``.

    Attributes
    ----------
    queued : bool
        ``True`` when a sync ran already: it will run once more after it
        ends. ``False`` when this request started one.
    """

    queued: bool


def _key_state(project: BoundProject, semantic: bool) -> str:
    """``set`` / ``missing`` / ``not_needed`` for the resolved provider's key."""
    config = project.ctx.config
    provider = config.search.provider
    if not semantic or provider in KEYLESS_PROVIDERS:
        return "not_needed"
    section = getattr(config.llm, provider, None) if provider else None
    return "set" if getattr(section, "api_key", None) else "missing"


def _view(project: BoundProject) -> SearchIndexView:
    """The index state of the bound project."""
    config = project.ctx.config
    search = config.search
    semantic = search.mode == SEMANTIC
    try:
        space: str | None = space_key(config)
    except LlmError:
        space = None  # no usable provider or model
    embedded = failed = total = 0
    if space is not None or semantic:
        with project_session() as session:
            # No row has an empty space key: only the total is counted then.
            embedded, failed, total = coverage(session, space or "")
    with get_session() as session:
        layer = load_layer(session, project.id, org_id=project.org_id).get("search")
    own = layer if isinstance(layer, dict) else {}
    return SearchIndexView(
        mode="semantic" if semantic else "keyword",
        provider=search.provider,
        model=search.model or DEFAULT_EMBED_MODELS.get(search.provider or ""),
        inherited=Inherited(**{key: key not in own for key in _SEARCH_KEYS}),
        key=_key_state(project, semantic),  # type: ignore[arg-type]
        embedded=embedded,
        failed=failed,
        total=total,
        running=search_index.running(project.id),
        last_error=search_index.last_error(project.id),
    )


@search_read_router.get("", response_model=SearchIndexView)
def get_search_index(request: Request) -> SearchIndexView:
    """The search mode of the project and the state of its vector index.

    Returns
    -------
    SearchIndexView
        ``mode``, ``provider``, ``model`` (resolved), ``inherited``,
        ``key``, ``embedded``, ``failed``, ``total``, ``running`` and
        ``last_error``.
    """
    return _view(bound_project(request))


@search_write_router.post("/rebuild", status_code=202, response_model=RebuildView)
def rebuild_search_index(
    request: Request, principal: Principal = Depends(current_user)
) -> RebuildView:
    """Start the incremental sync of the vector index ("Update index").

    The sync embeds the commits that have no vector or whose text
    changed, and tries the refused commits once more. It never deletes a
    vector of the current space. It runs in the background, charged to
    the caller; the answer does not wait for it.

    Returns
    -------
    RebuildView
        ``202`` with the ``GET`` body plus ``queued``. While a sync runs,
        the request sets its rerun flag (``queued`` ``True``) and the sync
        runs once more after it ends.

    Raises
    ------
    ServeError
        ``409 search_not_semantic`` when the resolved mode is ``keyword``.
    """
    project = bound_project(request)
    if project.ctx.config.search.mode != SEMANTIC:
        raise ServeError(
            409,
            "this project searches by keyword; there is no vector index to update",
            code="search_not_semantic",
        )
    outcome = search_index.request_sync(
        portal_state(request),
        project.id,
        reason=search_index.REASON_REBUILD,
        user=principal,
    )
    view = _view(project)
    return RebuildView(**view.model_dump(), queued=outcome == search_index.QUEUED)


__all__ = [
    "Inherited",
    "RebuildView",
    "SearchIndexView",
    "search_read_router",
    "search_write_router",
]
