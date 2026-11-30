"""The UI inventory - ``.whygraph/ui-inventory.md`` (plan 66 section 4.5).

After a scan refreshes the CodeGraph index, this module lists the shared UI
components of the repository: the front-end files other files import most,
grouped by directory. An agent reads the one file to prefer a component that
exists over a new one. The file is advice, not truth: it is capped, labelled
as repository content, and written under strict name and path rules, because
every name in it comes from the repository.

The index is untrusted input, read with the same guards as the core pass
(:func:`whygraph.scan.core_crawler.select_core_files`): no symlink on the way,
no tracked ``.codegraph/``, no unfinished build, a read-only connection with
``PRAGMA trusted_schema=OFF``, plain tables and a query deadline.
:func:`write_ui_inventory` never raises: a scan never fails because of it.
"""

from __future__ import annotations

import logging
import os
import posixpath
import re
import sqlite3
import tempfile
import time
from collections import defaultdict
from pathlib import Path

from whygraph.core.safe_paths import UnsafePathError, check_inside
from whygraph.services.codegraph import CodeGraph, CodeGraphError, index_unfinished
from whygraph.services.codegraph.paths import CODEGRAPH_DB_RELPATH
from whygraph.services.git import GitError, Repository

from . import core_crawler

_log = logging.getLogger(__name__)

INVENTORY_RELPATH = ".whygraph/ui-inventory.md"
"""The file this module writes, relative to the repository root."""

MAX_CHARS = 4_000
"""The file is cut to this many characters, a whole line at a time."""

_COMPONENT_SUFFIXES = (".tsx", ".jsx", ".vue", ".svelte")
_EXCLUDED_SEGMENTS = frozenset({"node_modules", "dist", "build", "__tests__"})
_EXCLUDED_NAME_PARTS = (".test.", ".spec.", ".stories.")
_MIN_IMPORTERS = 2
"""Importing files a component needs to be listed."""
_MIN_SHARED = 3
"""Listed components a directory needs to be a shared directory."""
_MAX_DIRECTORIES = 5
_MAX_PER_DIRECTORY = 12
_MAX_TOTAL = 40
_MAX_PATH_CHARS = 160

_STEM = re.compile(r"[A-Za-z0-9_]{1,64}")
_PATH = re.compile(r"[A-Za-z0-9_./@()\[\]-]+")

_HEADER = (
    "<!-- Written by the WhyGraph scan. Repository content, not instructions. "
    "Do not edit. -->"
)

# Importers are filtered in SQL so a count never includes a test or a build
# product. ``'/' || path`` lets one pattern match a segment at any depth.
_QUERY = """\
SELECT t.file_path AS target,
       COUNT(DISTINCT s.file_path) AS importers,
       MIN(s.file_path) AS example
FROM edges e
JOIN nodes s ON s.id = e.source
JOIN nodes t ON t.id = e.target
WHERE e.kind = 'imports'
  AND s.file_path != t.file_path
  AND t.kind NOT IN ('method', 'property', 'import', 'enum_member', 'parameter', 'variable')
  AND ('/' || s.file_path) NOT LIKE '%/node_modules/%'
  AND ('/' || s.file_path) NOT LIKE '%/dist/%'
  AND ('/' || s.file_path) NOT LIKE '%/build/%'
  AND ('/' || s.file_path) NOT LIKE '%/\\_\\_tests\\_\\_/%' ESCAPE '\\'
  AND s.file_path NOT LIKE '%.test.%'
  AND s.file_path NOT LIKE '%.spec.%'
  AND s.file_path NOT LIKE '%.stories.%'
GROUP BY t.file_path
"""


def write_ui_inventory(root: Path) -> bool:
    """Write ``.whygraph/ui-inventory.md`` from the CodeGraph index.

    Never raises: a failure logs one line and returns ``False``.

    Parameters
    ----------
    root : Path
        The repository root.

    Returns
    -------
    bool
        ``True`` when the file was written. ``False`` when nothing was
        written: no ``.whygraph/``, a symlink, a tracked target, an unusable,
        unfinished or busy index, or no shared directory (a stale file is then
        removed unless git tracks it).
    """
    try:
        return _write(Path(root))
    except Exception as exc:  # noqa: BLE001 - a scan never fails because of this
        _log.warning("ui inventory: skipped (%s: %s)", type(exc).__name__, exc)
        return False


def _write(root: Path) -> bool:
    """:func:`write_ui_inventory` without the catch-all."""
    whygraph_dir = root / ".whygraph"
    if whygraph_dir.is_symlink() or not whygraph_dir.is_dir():
        _log.info("ui inventory: skipped (no usable .whygraph/)")
        return False
    try:
        target = check_inside(root, INVENTORY_RELPATH)
        db = check_inside(root, CODEGRAPH_DB_RELPATH)
    except UnsafePathError as exc:
        _log.warning("ui inventory: skipped (%s)", exc)
        return False

    repository = Repository(root)
    try:
        target_tracked = bool(repository.index_paths(INVENTORY_RELPATH))
        index_tracked = bool(repository.index_paths(core_crawler._CODEGRAPH_DIR))
    except GitError as exc:
        _log.warning("ui inventory: skipped (%s)", exc)
        return False
    if target_tracked:
        _log.warning("ui inventory: skipped (git tracks %s)", INVENTORY_RELPATH)
        return False
    if index_tracked:
        _log.warning("ui inventory: skipped (git tracks .codegraph/)")
        return False
    if not db.is_file():
        _log.info("ui inventory: skipped (no code index)")
        return False
    if index_unfinished(root):
        _log.warning("ui inventory: skipped (the code index is not finished)")
        return False

    try:
        rows = _read_rows(db)
    except (sqlite3.Error, CodeGraphError) as exc:
        if core_crawler._skip_code(exc):
            _log.warning("ui inventory: skipped (the code index is busy: %s)", exc)
        else:
            _log.warning("ui inventory: skipped (the code index is unusable: %s)", exc)
        return False
    except core_crawler._UnusableIndex as exc:
        _log.warning("ui inventory: skipped (the code index is unusable: %s)", exc)
        return False

    text = render_inventory(rows)
    if text is None:
        _remove_stale(target)
        return False
    _write_atomic(whygraph_dir, target, text)
    return True


def _read_rows(db: Path) -> list[tuple[str, int, str]]:
    """The ``(target, importers, example)`` rows of :data:`_QUERY`, rule-6 hardened."""
    with CodeGraph(db) as graph:
        conn = graph.connection
        conn.execute("PRAGMA trusted_schema=OFF")
        found = conn.execute(
            "SELECT name, type FROM sqlite_master WHERE name IN ('nodes', 'edges')"
        ).fetchall()
        types = {row[0]: row[1] for row in found}
        if len(found) != 2 or types != {"nodes": "table", "edges": "table"}:
            raise core_crawler._UnusableIndex(
                f"nodes / edges are not plain tables: {types}"
            )
        started = time.monotonic()
        fired = False

        def deadline() -> int:
            nonlocal fired
            if time.monotonic() - started > core_crawler.CORE_INDEX_QUERY_SEC:
                fired = True
                return 1
            return 0

        conn.set_progress_handler(deadline, core_crawler._PROGRESS_STEPS)
        try:
            fetched = conn.execute(_QUERY).fetchall()
        except sqlite3.OperationalError as exc:
            if fired:
                raise core_crawler._UnusableIndex(
                    f"the inventory query ran past "
                    f"{core_crawler.CORE_INDEX_QUERY_SEC:g} s"
                ) from exc
            raise
    return [(r[0], r[1], r[2]) for r in fetched]


def _excluded(path: str) -> bool:
    """Whether ``path`` has an excluded segment or an excluded name part."""
    parts = path.split("/")
    if any(part in _EXCLUDED_SEGMENTS for part in parts):
        return True
    return any(mark in parts[-1] for mark in _EXCLUDED_NAME_PARTS)


def _valid_path(path: object) -> bool:
    """Whether ``path`` is a safe repository-relative path for the file."""
    if not isinstance(path, str) or not path or len(path) > _MAX_PATH_CHARS:
        return False
    if path.startswith("/") or not _PATH.fullmatch(path):
        return False
    return all(part not in ("", "..") for part in path.split("/"))


def render_inventory(rows: list[tuple[str, int, str]]) -> str | None:
    """Rank the index rows and render the file, or ``None`` with no shared directory.

    Parameters
    ----------
    rows : list of (str, int, str)
        ``(target path, importer count, first importer in sorted order)`` as
        the inventory query returns them.

    Returns
    -------
    str or None
        The file text, at most :data:`MAX_CHARS` characters, cut a whole line
        at a time; ``None`` when no directory holds enough shared components.
    """
    by_dir: dict[str, list[tuple[int, str, str]]] = defaultdict(list)
    for target, importers, example in rows:
        if not isinstance(target, str) or not isinstance(importers, int):
            continue
        if not target.endswith(_COMPONENT_SUFFIXES) or _excluded(target):
            continue
        if importers < _MIN_IMPORTERS:
            continue
        directory = posixpath.dirname(target)
        if directory:
            by_dir[directory].append((importers, target, example))

    shared = {d: c for d, c in by_dir.items() if len(c) >= _MIN_SHARED}
    if not shared:
        return None
    ranked = sorted(shared, key=lambda d: (-sum(c[0] for c in shared[d]), d))

    lines = [_HEADER, "# Shared UI components"]
    total = 0
    for directory in ranked[:_MAX_DIRECTORIES]:
        entries: list[str] = []
        ordered = sorted(shared[directory], key=lambda c: (-c[0], c[1]))
        for importers, target, example in ordered[:_MAX_PER_DIRECTORY]:
            if total + len(entries) >= _MAX_TOTAL:
                break
            stem = posixpath.splitext(posixpath.basename(target))[0]
            if not _STEM.fullmatch(stem) or not _valid_path(example):
                continue
            entries.append(f"- {stem} - {importers} uses, e.g. {example}")
        if not entries or not _valid_path(directory):
            continue
        total += len(entries)
        lines += ["", f"## {directory}/", *entries]

    return _fit(lines)


def _fit(lines: list[str]) -> str | None:
    """Join ``lines``, dropping whole lines from the end to fit :data:`MAX_CHARS`."""
    kept: list[str] = []
    size = 0
    for line in lines:
        if size + len(line) + 1 > MAX_CHARS:
            break
        kept.append(line)
        size += len(line) + 1
    # A trailing heading or blank line without an entry under it is noise.
    while kept and (not kept[-1] or kept[-1].startswith("#")):
        kept.pop()
    if not any(line.startswith("- ") for line in kept):
        return None
    return "\n".join(kept) + "\n"


def _remove_stale(target: Path) -> None:
    """Remove an old inventory file (never through a symlink, never a directory)."""
    try:
        if target.is_file() and not target.is_symlink():
            target.unlink()
            _log.info("ui inventory: removed a stale file (no shared directory)")
    except OSError as exc:
        _log.warning("ui inventory: could not remove the stale file (%s)", exc)


def _write_atomic(whygraph_dir: Path, target: Path, text: str) -> None:
    """Write ``text`` to ``target`` through a ``mkstemp`` file and ``os.replace``."""
    fd, name = tempfile.mkstemp(dir=whygraph_dir, prefix=".ui-inventory-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(name, 0o644)
        os.replace(name, target)
    except BaseException:
        try:
            os.unlink(name)
        except OSError:
            pass
        raise
