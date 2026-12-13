"""The ``/api/*`` routes for the Explorer panel.

Every handler is a **sync** ``def`` so FastAPI runs it in the threadpool — each
request gets its own thread, its own ``get_session()`` (a ``sqlmodel.Session`` is
not thread-safe), and its own read-only :class:`CodeGraph` handle. Handlers stay
thin: they delegate to the shared service functions
(:mod:`whygraph.mcp.rationale` / ``evidence`` / ``area_history`` / ``resources``)
and to the new traversal methods on :class:`CodeGraph`, then serialise.

Rationale is split (the resolved design decision): the **GET** is LLM-free — it
resolves the target, collects evidence, and reads the cache — while the **POST**
runs the full ``whygraph_rationale_brief`` generate-and-cache flow. Generation
therefore happens only on the explicit "Generate" button, never on passive view.
The POST lives on its own :data:`generate_router`, which the portal mounts with
``project.chat`` (a viewer may read cards, not generate them); every other route
is on :data:`router`, mounted with ``project.read``.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Iterator

from fastapi import APIRouter, Query

from whygraph.core import get_config
from whygraph.mcp.area_history import area_history_payload
from whygraph.mcp.evidence import (
    collect_evidence,
    collect_evidence_result,
    evidence_payload,
)
from whygraph.mcp.rationale import (
    _card_items,
    _format_response,
    _partial_fields,
    subset_acceptor,
    whygraph_rationale_brief,
)
from whygraph.mcp.plans import card_plan_shas, guarded_plans_for
from whygraph.mcp.rationale_cache import lookup_cached
from whygraph.mcp.rationale_depth import (
    OfferedDepth,
    DepthResolution,
    deeper,
    depth_block,
    effective_ceiling,
)
from whygraph.mcp.resources import _commit_resource, _issue_resource, _pr_resource
from whygraph.mcp.targets import repo_root, resolve_target, target_dict
from whygraph.services.codegraph import CodeGraph, CodeGraphError

from . import graphdata
from .errors import ServeError

_log = logging.getLogger(__name__)

router = APIRouter()
generate_router = APIRouter()
"""The explicit LLM generation (``POST /node/rationale``), mounted with ``project.chat``."""


@contextmanager
def _open_graph() -> Iterator[CodeGraph]:
    """Open a per-request read-only CodeGraph handle, or 503 if there is none.

    A missing/unopenable ``.codegraph/`` DB is a setup failure (the user must scan
    from the WhyGraph portal), surfaced as HTTP 503 so the UI can show a clear
    banner rather than a 500.
    """
    try:
        graph = CodeGraph.for_repository(
            repo_root(), codegraph_db=get_config().codegraph_db
        )
    except CodeGraphError as exc:
        raise ServeError(
            503,
            f"CodeGraph index unavailable - scan from the WhyGraph portal: {exc}",
            code="not_indexed",
        ) from exc
    try:
        yield graph
    finally:
        graph.close()


def _coverage_flag(symbol_file: str, start: int, end: int) -> bool:
    """Whether a cached rationale row matches this symbol's (path, line range).

    The rationale cache is keyed by line range, not qualified_name (§7.3), so a
    match means the symbol has been analysed. LLM-free — a pure cache read.
    """
    from whygraph.db import get_session
    from whygraph.db.models import RationaleCache
    from sqlmodel import select

    with get_session() as session:
        row = session.exec(
            select(RationaleCache.path)
            .where(RationaleCache.path == symbol_file)
            .where(RationaleCache.line_start == start)
            .where(RationaleCache.line_end == end)
        ).first()
    return row is not None


# ---- discovery -----------------------------------------------------------


@router.get("/search")
def search(q: str = Query(""), limit: int = Query(20, ge=1, le=100)) -> dict:
    """Cmd-K search — symbols whose name/qualified name contains ``q``."""
    if not q:
        return {"query": q, "results": []}
    with _open_graph() as graph:
        symbols = graph.search(q, limit=limit)
        results = [
            {
                **graphdata._symbol_dict(s),
                "analyzed": _coverage_flag(s.file_path, s.start_line, s.end_line),
            }
            for s in symbols
        ]
    return {"query": q, "results": results}


@router.get("/tree")
def tree(
    dir: str | None = Query(None),
    node: str | None = Query(None),
) -> dict:
    """One lazy level of the containment tree (root when no params)."""
    with _open_graph() as graph:
        entries = graphdata.tree_level(graph, directory=dir, node_id=node)
    return {"dir": dir, "node": node, "entries": entries}


# ---- graph ---------------------------------------------------------------


@router.get("/graph/overview")
def graph_overview(expanded: str = Query("")) -> dict:
    """Phase-2 LOD overview: directory super-nodes with weighted lifted edges.

    ``expanded`` is a comma-separated list of expanded directory paths (empty →
    only top-level directories). The landing view of the panel.
    """
    from . import coverage, lifting

    expanded_set = {d for d in expanded.split(",") if d}
    with _open_graph() as graph:
        cov = coverage.file_coverage(graph)
        return lifting.build_overview(graph, expanded_set, cov)


@router.get("/graph/ego")
def graph_ego(
    qualified_name: str = Query(...), hops: int = Query(1, ge=1, le=1)
) -> dict:
    """The one-hop ego graph of a symbol, with server-computed coordinates."""
    with _open_graph() as graph:
        symbol = graph.symbol(qualified_name)
        if symbol is None:
            raise ServeError(
                404, f"{qualified_name!r} not found", code="symbol_not_found"
            )
        return graphdata.ego_graph(graph, symbol)


# ---- node detail ---------------------------------------------------------
#
# `qualified_name` travels as a QUERY parameter, not a path segment: a CodeGraph
# `file` node's qualified_name is a path (e.g. "src/pkg/a.py"), so a path segment
# would carry slashes — uvicorn decodes `%2F` to `/`, the single-segment route
# stops matching, and the request falls through to the SPA catch-all (returning
# index.html). A query param sidesteps that entirely.


@router.get("/node")
def node_detail(qualified_name: str = Query(...)) -> dict:
    """Identity + typed relationships for a symbol (the Relationships tab)."""
    with _open_graph() as graph:
        symbol = graph.symbol(qualified_name)
        if symbol is None:
            raise ServeError(
                404, f"{qualified_name!r} not found", code="symbol_not_found"
            )
        return {
            "symbol": graphdata._symbol_dict(symbol),
            "analyzed": _coverage_flag(
                symbol.file_path, symbol.start_line, symbol.end_line
            ),
            "relations": graphdata.node_relations(graph, symbol),
        }


def _plans_field(target, evidence) -> dict:
    """``{"plans": [...]}`` for a rationale answer, ``{}`` when none or on failure."""
    plans = guarded_plans_for(
        card_plan_shas(evidence), [target.path], target=target, scope="symbol"
    )
    return {"plans": plans} if plans else {}


@router.get("/node/rationale")
def rationale_read(qualified_name: str = Query(...)) -> dict:
    """Cache-only rationale read — never calls an LLM (the resolved Q3 split).

    Returns ``{status: "cached", ...card}`` on a cache hit,
    ``{status: "no_evidence"}`` when the target has no historical evidence, or
    ``{status: "not_generated"}`` otherwise — the signal the UI uses to show a
    "Generate" button. Any card of the target's lines is a hit, whatever its
    depth (``min_depth="low"``, plan 62 section 13.5); its counts are over
    the bundle at the card's own level. A hit also carries ``depth`` (the
    row's level, no ``reason``: it is not stored) and ``deeper`` (what the
    next level would add within the ceiling, ``None`` at it). A card whose
    lines lost commits only to uncommitted edits is a hit too
    (:func:`~whygraph.mcp.rationale.subset_acceptor`, plan 81 section 4.5).
    """
    target = resolve_target(
        path=None, line_start=None, line_end=None, qualified_name=qualified_name
    )
    result = collect_evidence_result(target, limit=20)
    evidence = result.evidence
    plans = _plans_field(target, evidence)
    if not evidence:
        return {"status": "no_evidence", "target": target_dict(target), **plans}
    provider, pinned_model = get_config().cache_identity("rationale")
    cached = lookup_cached(
        target,
        evidence,
        provider,
        pinned_model,
        min_depth="low",
        accept_subset=subset_acceptor(target, result),
    )
    if cached is None:
        return {"status": "not_generated", "target": target_dict(target), **plans}
    rationale = get_config().rationale
    # No resolver and no reason: the row's stored level, and what the next
    # level would add for this evidence within the effective ceiling.
    resolution = DepthResolution(rationale.depth, cached.level, "")
    return {
        "status": "cached",
        **_format_response(
            target,
            cached.rationale,
            _card_items(evidence, cached.level),
            cached.cached_at,
            context_stale=cached.context_stale,
            **_partial_fields(cached),
        ),
        "depth": depth_block(resolution, cached.level),
        "deeper": deeper(cached.level, effective_ceiling(rationale), evidence),
        **plans,
    }


@generate_router.post("/node/rationale")
def rationale_generate(
    qualified_name: str = Query(...),
    depth: OfferedDepth | None = Query(None),
) -> dict:
    """Generate + cache a rationale card (the explicit "Generate" action).

    Runs :func:`whygraph_rationale_brief` verbatim — the same generate-and-cache
    flow the MCP tool performs — so the card can never drift from the MCP's. Slow
    (one LLM call); runs in the threadpool so the event loop is not blocked.

    No intent (``medium`` under ``auto``, plan 62 section 14.3). ``depth``
    is "Generate deeper" (R41): an offered level, capped at the effective
    ceiling rather than refused, behind the same permission as Generate.
    """
    card = whygraph_rationale_brief(qualified_name=qualified_name, depth=depth)
    try:
        target = resolve_target(
            path=None, line_start=None, line_end=None, qualified_name=qualified_name
        )
        plans = _plans_field(target, collect_evidence(target, limit=20))
    except Exception:
        _log.warning("plans lookup failed", exc_info=True)
        plans = {}
    return {"status": "cached", **card, **plans}


@router.get("/node/evidence")
def evidence(
    qualified_name: str = Query(...), limit: int = Query(20, ge=1, le=100)
) -> dict:
    """Historical evidence for a symbol (the Evidence tab)."""
    return evidence_payload(qualified_name=qualified_name, limit=limit)


# ---- history (path-keyed; query param avoids a slash-in-path converter) ---


@router.get("/history")
def history(
    path: str = Query(...),
    limit: int = Query(20, ge=1, le=100),
    include_renames: bool = Query(True),
) -> dict:
    """Area history for a file path (the History tab)."""
    return area_history_payload(path=path, limit=limit, include_renames=include_renames)


# ---- evidence-link detail ------------------------------------------------


@router.get("/commit/{sha}")
def commit(sha: str) -> dict:
    """A commit and the PRs that contain it (mirrors the MCP resource)."""
    return _commit_resource(sha)


@router.get("/pr/{number}")
def pull_request(number: int) -> dict:
    """A pull request and the issues it closes (mirrors the MCP resource)."""
    return _pr_resource(number)


@router.get("/issue/{number}")
def issue(number: int) -> dict:
    """An issue and the PRs that close it (mirrors the MCP resource)."""
    return _issue_resource(number)
