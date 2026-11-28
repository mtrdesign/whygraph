"""Which filesystem a path lives on, read from ``/proc/self/mountinfo``.

Docker Desktop shares host folders into its Linux VM through a FUSE
filesystem (gRPC FUSE, ``fuse.grpcfuse``) or VirtioFS (``virtiofs``, or
``fakeowner`` on top of it). Every file operation there is a round trip to
the host, so the scan child builds a full CodeGraph index on the
container's own disk instead (plan 65, section 4.3), and the portal can tell
a gRPC FUSE user that VirtioFS is faster.

The probe only reads the mount table: it never ``stat``\\s the path, so it
cannot hang on a stalled share. It lives in :mod:`whygraph.core` because both
the scan child (:mod:`whygraph.services`) and the portal use it.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path, PurePosixPath

MOUNTINFO: Path = Path("/proc/self/mountinfo")
"""The kernel's mount table of the current process (Linux only)."""

SHARED_FSTYPES: frozenset[str] = frozenset({"virtiofs", "9p", "fakeowner"})
"""Filesystem types of a host folder shared into a VM (besides every ``fuse.*``)."""

_OCTAL_ESCAPE = re.compile(r"\\([0-7]{3})")


def _unescape(field: str) -> str:
    """Decode mountinfo's ``\\NNN`` octal escapes (space, tab, newline, backslash)."""
    return _OCTAL_ESCAPE.sub(lambda m: chr(int(m.group(1), 8)), field)


def mount_fstype(path: Path | str, *, mountinfo: Path | None = None) -> str | None:
    """Return the filesystem type of the mount that holds ``path``.

    The query is normalised with :func:`os.path.abspath` only (no ``stat``,
    no symlink resolution), then matched against every mount point by whole
    path components; the longest match wins.

    Parameters
    ----------
    path : Path or str
        The path to look up; it need not exist.
    mountinfo : Path, optional
        The mount table to parse. Default :data:`MOUNTINFO`, and then only
        on Linux.

    Returns
    -------
    str or None
        The type (``ext4``, ``overlay``, ``fuse.grpcfuse``, ``virtiofs``,
        ...), or ``None`` off Linux, when no mount matches, or on any error.
    """
    if mountinfo is None:
        if not sys.platform.startswith("linux"):
            return None
        mountinfo = MOUNTINFO
    try:
        query = PurePosixPath(os.path.abspath(os.fspath(path)))
        text = mountinfo.read_text(encoding="utf-8", errors="surrogateescape")
    except (OSError, ValueError, TypeError):
        return None
    best: tuple[int, str] | None = None
    for line in text.splitlines():
        head, sep, tail = line.partition(" - ")
        if not sep:
            continue
        fields = head.split()
        rest = tail.split()
        if len(fields) < 5 or not rest:
            continue
        point = PurePosixPath(_unescape(fields[4]))
        if not point.is_absolute() or not query.is_relative_to(point):
            continue
        depth = len(point.parts)
        if best is None or depth >= best[0]:
            # A later line of the same depth is a mount stacked on top: it wins.
            best = (depth, rest[0])
    return None if best is None else best[1]


def is_shared_mount(path: Path | str, *, mountinfo: Path | None = None) -> bool:
    """Whether ``path`` lives on a folder shared from a host into a VM.

    Parameters
    ----------
    path : Path or str
        The path to look up.
    mountinfo : Path, optional
        As for :func:`mount_fstype`.

    Returns
    -------
    bool
        ``True`` for a ``fuse.*`` type and for :data:`SHARED_FSTYPES`;
        ``False`` for anything else, including an unknown type.
    """
    fstype = mount_fstype(path, mountinfo=mountinfo)
    if fstype is None:
        return False
    return fstype.startswith("fuse.") or fstype in SHARED_FSTYPES


__all__ = ["MOUNTINFO", "SHARED_FSTYPES", "is_shared_mount", "mount_fstype"]
