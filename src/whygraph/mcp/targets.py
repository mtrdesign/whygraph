"""Target-shaping utilities for WhyGraph's MCP feature modules.

A "target" is a resolved chunk of code — a file path plus a 1-based
inclusive line range, optionally tagged with the dotted symbol name it
came from. Every MCP tool operates on one: ``whygraph_evidence_for``
joins blame to PRs/issues for a target, ``whygraph_rationale_brief``
synthesises a card for one.

This module owns:

- :class:`Target` — the dataclass itself.
- :func:`resolve_target` — the central input validator that funnels both
  targeting modes (``qualified_name``, optionally narrowed by ``path``, vs
  ``(path, line_start, line_end)``) into a single :class:`Target`.
- :func:`target_dict` — the JSON-payload serializer.
- :func:`repo_root` — repository-root resolution, kept here because
  :func:`resolve_target` calls it to feed CodeGraph lookups and the
  feature modules call it for the same reason.

Imports :mod:`whygraph.mcp.errors` for :class:`WhyGraphError` and
:mod:`whygraph.mcp.descriptions` for the inputs' schema text; imports no
feature module, so it never closes an import cycle.
"""

from __future__ import annotations

import hashlib
import logging
import posixpath
import shutil
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Annotated

from pydantic import Field

from whygraph.core import _resolve_root, get_config
from whygraph.core.safe_paths import UnsafePathError, check_inside
from whygraph.services.codegraph import (
    CODEGRAPH_DB_RELPATH,
    CodeGraph,
    CodeGraphError,
    Symbol,
    refresh_codegraph_index,
    writer_lock,
)
from whygraph.services.git.credentials import pass_through_env

from .descriptions import TARGET_NAME_HELP, TARGET_PATH_HELP
from .errors import WhyGraphError

_log = logging.getLogger(__name__)

RESYNC_TIMEOUT_SEC = 30.0
"""Kill a read-path ``codegraph sync`` after this long (the tool answers stale)."""

RESYNC_LOCK_WAIT_SEC = 5.0
"""How long a tool call waits for another call's re-sync of the same repo."""

QualifiedNameInput = Annotated[str | None, Field(description=TARGET_NAME_HELP)]
"""A target tool's ``qualified_name`` input, with its schema description."""

PathInput = Annotated[str | None, Field(description=TARGET_PATH_HELP)]
"""A target tool's ``path`` input, with its schema description."""


@dataclass(frozen=True, slots=True)
class Target:
    """A resolved code chunk an MCP tool operates on.

    Attributes
    ----------
    path : str
        File path, relative to the repository root.
    line_start : int
        First line of the chunk (1-based, inclusive).
    line_end : int
        Last line of the chunk (1-based, inclusive).
    qualified_name : str or None
        The dotted symbol name, when the target was resolved from one via
        CodeGraph. ``None`` when the caller passed a path/line range
        directly.
    index_stale : bool
        ``True`` when the symbol's file changed since CodeGraph indexed it
        and the re-sync failed, so the line range may have drifted.
        Always ``False`` for an explicit path/line range.
    """

    path: str
    line_start: int
    line_end: int
    qualified_name: str | None
    index_stale: bool = False


def target_dict(target: Target) -> dict:
    """Serialize a :class:`Target` to a JSON-ready dict for a tool result.

    ``index_stale: true`` is added only when the range may have drifted
    (see :attr:`Target.index_stale`); a fresh target has no such key.
    """
    payload = {
        "path": target.path,
        "line_start": target.line_start,
        "line_end": target.line_end,
        "qualified_name": target.qualified_name,
    }
    if target.index_stale:
        payload["index_stale"] = True
    return payload


def repo_root() -> Path:
    """Return the repository root the MCP server is operating on.

    Reuses :func:`whygraph.core._resolve_root` — the same project-root
    resolution the rest of the package uses — so the MCP layer does not
    grow a competing notion of "where is the repo".
    """
    return _resolve_root()


def resolve_target(
    *,
    path: str | None,
    line_start: int | None,
    line_end: int | None,
    qualified_name: str | None,
) -> Target:
    """Validate a tool's targeting arguments into a :class:`Target`.

    One targeting mode is enough: a ``qualified_name`` (a symbol name,
    resolved to a file/line range via CodeGraph), or the explicit
    ``(path, line_start, line_end)`` triple. With a ``qualified_name`` the
    name wins: a ``path`` beside it only narrows the lookup to that file
    (which also picks one definition of a name several files define), and
    ``line_start`` / ``line_end`` are ignored.

    Parameters
    ----------
    path, line_start, line_end : str, int, int or None
        The explicit-range targeting mode. All three required together
        without a ``qualified_name``; with one, ``path`` narrows the lookup
        and the lines are ignored.
    qualified_name : str or None
        The symbol-name targeting mode.

    Returns
    -------
    Target
        The resolved chunk.

    Raises
    ------
    WhyGraphError
        ``bad_target`` if no mode is complete, if the line range is invalid,
        or if a narrowing ``path`` is outside the repository;
        ``symbol_not_found`` if CodeGraph has no ``qualified_name`` (in
        ``path``, when given: the message then names the files that define
        it); ``not_indexed`` without a CodeGraph index.

    Notes
    -----
    The narrowing ``path`` is compared with the index's repo-relative paths
    as a string (a leading ``./`` and an absolute path inside the root are
    normalised; letter case is kept, as git and CodeGraph keep it). It is
    never read: the target's path is the indexed symbol's own.

    A ``qualified_name`` lookup first checks that the symbol's file still
    has the content CodeGraph indexed (sha256 vs ``files.content_hash``).
    If it changed, the index is re-synced (``codegraph sync``, bounded -
    see :func:`_resync_and_lookup`) and the symbol looked up again, so an
    edit that shifted its lines does not make blame read the wrong ones.
    When the re-sync cannot run, fails, or leaves the file stale, the
    target is marked :attr:`Target.index_stale`.
    """
    if qualified_name:
        root = repo_root()
        in_file = _repo_relative(root, path) if path else None
        codegraph_db = get_config().codegraph_db
        elsewhere: list[str] = []
        try:
            with CodeGraph.for_repository(root, codegraph_db=codegraph_db) as graph:
                symbol = _lookup(graph, qualified_name, in_file)
                stale = symbol is not None and _is_stale(graph, root, symbol)
                if symbol is None and in_file is not None:
                    elsewhere = graph.symbol_paths(qualified_name)
        except CodeGraphError as exc:
            raise WhyGraphError.wrap(
                "qualified_name targeting needs CodeGraph", exc, code="not_indexed"
            )
        if symbol is None and elsewhere:
            raise WhyGraphError(
                f"qualified_name {qualified_name!r} is not defined in {in_file!r}; "
                f"CodeGraph has it in {', '.join(repr(p) for p in elsewhere)}. "
                "Pass that path, or the name alone",
                code="symbol_not_found",
            )
        if symbol is None:
            raise WhyGraphError(
                f"qualified_name {qualified_name!r} not found in CodeGraph",
                code="symbol_not_found",
            )
        index_stale = False
        if stale:
            resynced, fresh = _resync_and_lookup(
                root, codegraph_db, qualified_name, in_file
            )
            if resynced is not None:
                symbol = resynced
            index_stale = not fresh
        return Target(
            path=symbol.file_path,
            line_start=symbol.start_line,
            line_end=symbol.end_line,
            qualified_name=qualified_name,
            index_stale=index_stale,
        )

    if not (path and line_start and line_end):
        raise WhyGraphError(
            "pass either qualified_name OR all of (path, line_start, line_end)",
            code="bad_target",
        )
    if line_start < 1 or line_end < line_start:
        raise WhyGraphError(
            "line_start must be >= 1 and line_end >= line_start", code="bad_target"
        )
    return Target(
        path=path,
        line_start=line_start,
        line_end=line_end,
        qualified_name=None,
    )


def indexed_symbol_target(
    qualified_name: str, path: str | None = None
) -> Target | None:
    """The range CodeGraph's index holds for ``qualified_name``, as it stands.

    Unlike :func:`resolve_target` there is no freshness check and no
    re-sync: the platform answers for its own server clone, whose index
    its scans keep current, and a read path there must never start a
    ``codegraph sync``.

    Parameters
    ----------
    qualified_name : str
        The dotted symbol name.
    path : str, optional
        A repo-relative file that should define it: its definition there is
        preferred (a name several files define), else the name alone
        decides, as without ``path``. Never an error.

    Returns
    -------
    Target or None
        ``None`` when the symbol is not indexed or CodeGraph cannot be read.
    """
    try:
        with CodeGraph.for_repository(
            repo_root(), codegraph_db=get_config().codegraph_db
        ) as graph:
            symbol = graph.symbol_in_file(qualified_name, path) if path else None
            if symbol is None:
                symbol = graph.symbol(qualified_name)
    except CodeGraphError:
        return None
    if symbol is None:
        return None
    return Target(
        path=symbol.file_path,
        line_start=symbol.start_line,
        line_end=symbol.end_line,
        qualified_name=qualified_name,
    )


def _repo_relative(root: Path, path: str) -> str:
    """``path`` in CodeGraph's form: repo-relative POSIX, no ``./`` or ``//``.

    An absolute path inside ``root`` is made relative to it. Pure string
    work, never a read; ``bad_target`` for a path that leaves the root.
    """
    given = PurePosixPath(path.strip())
    if given.is_absolute():
        for base in dict.fromkeys((root.as_posix(), root.resolve().as_posix())):
            try:
                given = given.relative_to(base)
                break
            except ValueError:
                continue
        else:
            raise WhyGraphError("path must be inside the repository", code="bad_target")
    rel = posixpath.normpath(given.as_posix())
    if rel in (".", "..") or rel.startswith("../"):
        raise WhyGraphError("path must be inside the repository", code="bad_target")
    return rel


def _lookup(graph: CodeGraph, qualified_name: str, path: str | None) -> Symbol | None:
    """``qualified_name`` in ``path`` when given, else its first indexed row."""
    if path is None:
        return graph.symbol(qualified_name)
    return graph.symbol_in_file(qualified_name, path)


def _is_stale(graph: CodeGraph, root: Path, symbol: Symbol) -> bool:
    """Whether ``symbol``'s file changed since CodeGraph indexed it.

    Unknown counts as fresh: an index without ``content_hash``, or a path
    :func:`~whygraph.core.safe_paths.check_inside` refuses (never read
    through a symlink). A file that is gone or unreadable counts as stale.
    """
    recorded = graph.file_hash(symbol.file_path)
    if recorded is None:
        return False
    try:
        file = check_inside(root, symbol.file_path)
    except UnsafePathError:
        return False
    try:
        current = hashlib.sha256(file.read_bytes()).hexdigest()
    except OSError:
        return True
    return current != recorded


def _resync_and_lookup(
    root: Path,
    codegraph_db: Path | None,
    qualified_name: str,
    path: str | None = None,
) -> tuple[Symbol | None, bool]:
    """Re-sync CodeGraph for ``root`` and look ``qualified_name`` up again.

    The lookup is narrowed to ``path`` when given, as in :func:`resolve_target`.

    Bounded, because it runs inside a tool call: only with a local
    ``codegraph`` binary (never the Docker fallback), only an incremental
    ``sync`` (never a full rebuild), under :data:`RESYNC_TIMEOUT_SEC`, with
    the child-env allowlist, and never through a symlinked ``.codegraph/``.
    One re-sync per repository at a time; a caller that waited (at most
    :data:`RESYNC_LOCK_WAIT_SEC`) re-checks first, so concurrent tool calls
    after one edit share a single sync. It never fails the tool call.

    Returns
    -------
    tuple[Symbol or None, bool]
        The symbol as the index now has it (``None``: keep the old one), and
        whether its file now matches the index (``False``: still stale).
    """
    if shutil.which("codegraph") is None:
        return None, False
    try:
        check_inside(root, CODEGRAPH_DB_RELPATH)
    except UnsafePathError:
        return None, False
    try:
        with writer_lock(root, wait=RESYNC_LOCK_WAIT_SEC) as held:
            if not held:
                return None, False
            with CodeGraph.for_repository(root, codegraph_db=codegraph_db) as graph:
                symbol = _lookup(graph, qualified_name, path)
                if symbol is not None and not _is_stale(graph, root, symbol):
                    return symbol, True
            refresh_codegraph_index(
                root,
                capture=True,
                allow_rebuild=False,
                timeout=RESYNC_TIMEOUT_SEC,
                env=pass_through_env(),
            )
            with CodeGraph.for_repository(root, codegraph_db=codegraph_db) as graph:
                symbol = _lookup(graph, qualified_name, path)
                # A sync that exits 0 without re-indexing the file leaves it stale.
                return symbol, symbol is not None and not _is_stale(graph, root, symbol)
    except CodeGraphError as exc:  # includes CodeGraphBootstrapError
        _log.warning(
            "CodeGraph re-sync for %s failed; using the indexed range: %s",
            qualified_name,
            exc,
        )
        return None, False
