"""The mount probe (plan 65, section 4.6): ``/proc/self/mountinfo`` parsing."""

from __future__ import annotations

from pathlib import Path

import pytest

from whygraph.core import mounts
from whygraph.core.mounts import is_shared_mount, mount_fstype

# Shapes copied from a Docker Desktop container (gRPC FUSE and VirtioFS).
_MOUNTINFO = """\
720 650 0:166 / / rw,relatime master:269 - overlay overlay rw,lowerdir=/x
721 720 0:170 / /proc rw,nosuid,nodev,noexec,relatime - proc proc rw
730 720 0:80 /Users/me/Projects /Users/me/Projects rw,nosuid,nodev,relatime - fuse.grpcfuse grpcfuse rw,user_id=0
731 720 0:81 /Users/me/vfs /Users/me/vfs rw,relatime - virtiofs virtiofs0 rw
732 720 0:82 /Users/me/vfs2 /Users/me/vfs2 rw,relatime - fakeowner fakeowner rw
733 730 254:1 /data /Users/me/Projects/inner rw,relatime - ext4 /dev/vda1 rw
734 720 0:83 / /Users/me/My\\040Repos rw,relatime shared:5 - 9p hostshare rw
735 720 254:1 /x /data rw,relatime - ext4 /dev/vda1 rw
736 720 0:84 / /Users/me/Proj rw,relatime - fuse.grpcfuse grpcfuse rw
"""


@pytest.fixture
def table(tmp_path: Path) -> Path:
    path = tmp_path / "mountinfo"
    path.write_text(_MOUNTINFO)
    return path


@pytest.mark.parametrize(
    ("query", "fstype", "shared"),
    [
        ("/Users/me/Projects/engage", "fuse.grpcfuse", True),
        ("/Users/me/Projects", "fuse.grpcfuse", True),
        ("/Users/me/vfs/repo", "virtiofs", True),
        ("/Users/me/vfs2/repo", "fakeowner", True),
        ("/data/projects", "ext4", False),
        ("/tmp/scratch", "overlay", False),
        # A nested mount wins over the share it sits in.
        ("/Users/me/Projects/inner/repo", "ext4", False),
        # An escaped space in the mount point.
        ("/Users/me/My Repos/x", "9p", True),
        # A sibling sharing a name prefix is not inside the mount.
        ("/Users/me/Projectsx/repo", "overlay", False),
        ("/Users/me/Proj/repo", "fuse.grpcfuse", True),
        # Normalised lexically, without touching the path.
        ("/Users/me/vfs/../Projects/a", "fuse.grpcfuse", True),
    ],
)
def test_mount_fstype_picks_the_longest_containing_mount(
    table: Path, query: str, fstype: str, shared: bool
) -> None:
    assert mount_fstype(query, mountinfo=table) == fstype
    assert is_shared_mount(query, mountinfo=table) is shared


def test_an_unreadable_table_is_none(tmp_path: Path) -> None:
    missing = tmp_path / "nope"

    assert mount_fstype("/x", mountinfo=missing) is None
    assert is_shared_mount("/x", mountinfo=missing) is False


def test_malformed_lines_are_skipped(tmp_path: Path) -> None:
    path = tmp_path / "mountinfo"
    path.write_text("garbage\n1 2 3\n9 9 0:1 / /srv rw - ext4 /dev/x rw\n")

    assert mount_fstype("/srv/a", mountinfo=path) == "ext4"
    assert mount_fstype("/other", mountinfo=path) is None


def test_off_linux_the_default_table_is_not_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mounts.sys, "platform", "darwin")

    assert mount_fstype("/") is None
    assert is_shared_mount("/") is False


def test_the_probe_never_stats_the_query(
    table: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: object, **_k: object) -> None:
        raise AssertionError("the probe touched the path")

    monkeypatch.setattr(mounts.os, "stat", boom)
    monkeypatch.setattr(mounts.os, "lstat", boom)

    assert mount_fstype("/Users/me/Projects/x", mountinfo=table) == "fuse.grpcfuse"
