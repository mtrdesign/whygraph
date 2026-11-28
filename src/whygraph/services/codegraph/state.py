"""Whether CodeGraph finished building an index (plan 65, section 4.1).

CodeGraph records ``project_metadata.index_state`` as ``complete``,
``indexing``, ``partial`` or ``failed``; a build that was killed leaves
``indexing``. ``partial`` is a finished, usable index (never rebuilt
automatically, since a rebuild would end ``partial`` again).
"""

from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path

from whygraph.core.safe_paths import UnsafePathError, check_inside

from .paths import CODEGRAPH_DB_RELPATH

_UNFINISHED = frozenset({"indexing", "failed"})


def index_state(project_root: Path) -> str | None:
    """Read ``index_state`` from ``project_root``'s CodeGraph index.

    The index is opened read-only through :func:`check_inside`. Never
    raises.

    Parameters
    ----------
    project_root : Path
        Repository root containing ``.codegraph/codegraph.db``.

    Returns
    -------
    str or None
        The recorded state, or ``None`` when the file, the table or the key
        is missing, the path passes through a symlink, or the read fails.
    """
    try:
        db = check_inside(project_root, CODEGRAPH_DB_RELPATH)
        if not db.is_file():
            return None
        with contextlib.closing(
            sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
        ) as conn:
            conn.execute("PRAGMA trusted_schema=OFF")
            conn.execute("PRAGMA busy_timeout=2000")
            row = conn.execute(
                "SELECT value FROM project_metadata WHERE key = 'index_state'"
            ).fetchone()
    except (UnsafePathError, OSError, sqlite3.Error):
        return None
    if row is None or not isinstance(row[0], str):
        return None
    return row[0]


def index_unfinished(project_root: Path) -> bool:
    """Whether the index's build did not finish (``indexing`` or ``failed``).

    Parameters
    ----------
    project_root : Path
        Repository root containing ``.codegraph/codegraph.db``.

    Returns
    -------
    bool
        ``True`` only for ``indexing`` and ``failed``; an unknown state
        (``None``) and ``partial`` are treated as usable.
    """
    return index_state(project_root) in _UNFINISHED
