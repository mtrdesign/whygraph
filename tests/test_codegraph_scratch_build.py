"""The scratch build (plan 65, section 4.3): full index on local disk, installed into the repo.

Real tiny git repositories in ``tmp_path`` and a fake ``codegraph`` on
``PATH`` that writes a SQLite index with ``project_metadata.index_state``
and records what it saw (its cwd, the files and links of the tree, their
mtimes, the environment switches) in a JSON-lines log.
"""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from whygraph.services.codegraph import CodeGraphBootstrapError, index_state
from whygraph.services.codegraph import bootstrap, scratch_build
from whygraph.services.codegraph.bootstrap import (
    GUARD_VERSION,
    ensure_codegraph_db,
    refresh_codegraph_index,
)
from whygraph.services.codegraph.paths import GUARD_STAMP_RELPATH
from whygraph.services.codegraph.scratch_build import (
    build_via_scratch,
    remove_own_scratch,
    sweep_scratch,
)

_FAKE = r"""#!{python}
import json, os, sqlite3, sys
args = sys.argv[1:]
cwd = os.getcwd()
entry = {{"argv": args, "cwd": cwd,
         "watchdog": os.environ.get("CODEGRAPH_WATCHDOG_TIMEOUT_MS"),
         "ceiling": os.environ.get("GIT_CEILING_DIRECTORIES")}}
if args[:1] in (["init"], ["index"]):
    files, links = {{}}, []
    for dirpath, dirnames, filenames in os.walk(cwd):
        dirnames[:] = [d for d in dirnames if d != ".codegraph"]
        for name in filenames + [d for d in dirnames
                                 if os.path.islink(os.path.join(dirpath, d))]:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, cwd)
            if os.path.islink(full):
                links.append(rel)
                continue
            st = os.lstat(full)
            files[rel] = {{"mtime_ns": st.st_mtime_ns, "mode": st.st_mode & 0o777,
                          "data": open(full, "rb").read().decode("utf-8", "replace")}}
    entry["files"] = files
    entry["links"] = links
    print("Parsing code  50%", flush=True)
    os.makedirs(os.path.join(cwd, ".codegraph"), exist_ok=True)
    db = os.path.join(cwd, ".codegraph", "codegraph.db")
    if os.path.exists(db):
        os.unlink(db)
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE project_metadata (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO project_metadata VALUES ('index_state', ?)",
                 (os.environ.get("FAKE_CG_STATE", "complete"),))
    conn.execute("CREATE TABLE files (path TEXT, modified_at INTEGER)")
    conn.executemany("INSERT INTO files VALUES (?, ?)",
                     [(p, f["mtime_ns"] // 1000000) for p, f in files.items()])
    conn.commit()
    conn.close()
    with open(os.path.join(cwd, ".codegraph", ".gitignore"), "w") as fh:
        fh.write("*\n")
with open(os.environ["FAKE_CG_LOG"], "a") as fh:
    fh.write(json.dumps(entry) + "\n")
if args[:1] == ["init"]:
    sys.exit(int(os.environ.get("FAKE_CG_INIT_EXIT", "0")))
"""


def _git(cwd: Path, *args: str, input: bytes | None = None) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    done = subprocess.run(
        ["git", *args], cwd=cwd, env=env, input=input, capture_output=True, check=True
    )
    return done.stdout.decode().strip()


def _commit_all(repo: Path, message: str = "c") -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


@pytest.fixture
def tmp_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The temp dir the scratch directories go to."""
    path = tmp_path / "tmp"
    path.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(path))
    return path


@pytest.fixture
def log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[], list[dict]]:
    """Put the fake ``codegraph`` first on ``PATH``; return a reader of its log."""
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    exe = bindir / "codegraph"
    exe.write_text(_FAKE.format(python=sys.executable))
    exe.chmod(0o755)
    log_file = tmp_path / "cg.log"
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_CG_LOG", str(log_file))

    def read() -> list[dict]:
        if not log_file.exists():
            return []
        return [json.loads(line) for line in log_file.read_text().splitlines()]

    return read


@pytest.fixture
def shared(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pretend every repository is on a shared folder."""
    monkeypatch.setattr(scratch_build, "is_shared_mount", lambda _p: True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def main():\n    return 1\n")
    (root / "run.sh").write_text("#!/bin/sh\necho hi\n")
    (root / "run.sh").chmod(0o755)
    (root / "README.md").write_text("hello\n")
    _git(root, "init", "-q", "-b", "main")
    _commit_all(root)
    return root.resolve()


def _scratch_dirs(tmp_dir: Path) -> list[str]:
    return sorted(
        p.name for p in tmp_dir.iterdir() if p.name.startswith("whygraph-cg-")
    )


def _snapshot(root: Path) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    for path in root.rglob("*"):
        if ".git" in path.relative_to(root).parts:
            continue
        rel = str(path.relative_to(root))
        out[rel] = (
            b"<link>"
            if path.is_symlink()
            else path.read_bytes()
            if path.is_file()
            else b"<dir>"
        )
    return out


# --------------------------------------------------------------------------- #
# happy path
# --------------------------------------------------------------------------- #


def test_builds_in_scratch_installs_and_syncs(
    repo: Path, tmp_dir: Path, log: Callable[[], list[dict]], shared: None
) -> None:
    stages: list[str] = []
    lines: list[str] = []

    assert build_via_scratch(
        repo, source="local", on_output=lines.append, on_stage=stages.append
    )

    init, sync = log()
    assert init["argv"] == ["init", "-i"]
    scratch = Path(init["cwd"])
    assert scratch.parent == tmp_dir.resolve() or scratch.parent == tmp_dir
    assert scratch.name.startswith(f"whygraph-cg-{os.getpid()}-")
    assert init["ceiling"] == str(scratch.parent)
    assert init["watchdog"] == "300000"
    assert sorted(init["files"]) == ["README.md", "run.sh", "src/app.py"]
    assert init["files"]["run.sh"]["mode"] & 0o100
    assert not init["files"]["README.md"]["mode"] & 0o100
    assert init["links"] == []
    assert sync["argv"] == ["sync", "-q"] and Path(sync["cwd"]) == repo
    assert sync["watchdog"] is None
    assert stages == ["copying", "syncing"]
    assert "Parsing code  50%" in lines

    cg = repo / ".codegraph"
    assert (cg / "codegraph.db").is_file()
    assert (cg / ".gitignore").read_text() == "*\n"
    assert not (cg / "codegraph.db.whygraph-tmp").exists()
    wal = cg / "codegraph.db-wal"
    assert not wal.exists() or wal.stat().st_size == 0
    assert index_state(repo) == "complete"
    assert _scratch_dirs(tmp_dir) == []


def test_ensure_stamps_a_scratch_build(
    repo: Path, tmp_dir: Path, log: Callable[[], list[dict]], shared: None
) -> None:
    ensure_codegraph_db(repo, capture=True, source="local")

    assert [e["argv"] for e in log()] == [["init", "-i"], ["sync", "-q"]]
    assert Path(log()[0]["cwd"]) != repo
    assert (repo / GUARD_STAMP_RELPATH).read_text().strip() == GUARD_VERSION


def test_a_rebuild_replaces_the_old_index_and_its_leftovers(
    repo: Path, tmp_dir: Path, log: Callable[[], list[dict]], shared: None
) -> None:
    cg = repo / ".codegraph"
    cg.mkdir()
    (cg / "codegraph.db").write_bytes(b"old")
    for name in ("codegraph.db-wal", "codegraph.db-shm", "codegraph.lock"):
        (cg / name).write_bytes(b"stale")
    (cg / ".gitignore").write_text("mine\n")
    (cg / "codegraph.db.whygraph-tmp").write_bytes(b"crashed install")

    # No stamp: the refresh rebuilds, through the scratch directory.
    refresh_codegraph_index(repo, capture=True, source="platform")

    assert [e["argv"] for e in log()] == [["init", "-i"], ["sync", "-q"]]
    for name in ("codegraph.db-wal", "codegraph.db-shm", "codegraph.lock"):
        assert not (cg / name).exists()
    assert index_state(repo) == "complete"
    assert not (cg / "codegraph.db.whygraph-tmp").exists()
    assert (cg / ".gitignore").read_text() == "mine\n"  # never overwritten
    assert (repo / GUARD_STAMP_RELPATH).read_text().strip() == GUARD_VERSION


def test_a_partial_index_is_accepted(
    repo: Path,
    tmp_dir: Path,
    log: Callable[[], list[dict]],
    shared: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_CG_STATE", "partial")

    assert build_via_scratch(repo, source="local")
    assert index_state(repo) == "partial"


@pytest.mark.parametrize("state", ["indexing", "failed"])
def test_an_unfinished_build_is_not_installed(
    repo: Path,
    tmp_dir: Path,
    log: Callable[[], list[dict]],
    shared: None,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    monkeypatch.setenv("FAKE_CG_STATE", state)

    with pytest.raises(CodeGraphBootstrapError, match="did not finish"):
        build_via_scratch(repo, source="local")

    assert not (repo / ".codegraph").exists()
    assert [e["argv"] for e in log()] == [["init", "-i"]]
    assert _scratch_dirs(tmp_dir) == []


def test_a_failing_build_removes_the_scratch_dir(
    repo: Path,
    tmp_dir: Path,
    log: Callable[[], list[dict]],
    shared: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_CG_INIT_EXIT", "3")

    with pytest.raises(CodeGraphBootstrapError, match="exit 3"):
        build_via_scratch(repo, source="local")

    assert _scratch_dirs(tmp_dir) == []
    assert not (repo / ".codegraph").exists()


# --------------------------------------------------------------------------- #
# mtimes
# --------------------------------------------------------------------------- #


def test_unchanged_files_get_the_working_tree_mtime(
    repo: Path, tmp_dir: Path, log: Callable[[], list[dict]], shared: None
) -> None:
    old = 1_600_000_000_123_456_789
    os.utime(repo / "README.md", ns=(old, old))
    # Same size, other content: git names it, so it keeps the extraction time.
    (repo / "src" / "app.py").write_text("def main():\n    return 2\n")
    os.utime(repo / "src" / "app.py", ns=(old, old))

    assert build_via_scratch(repo, source="local")

    files = log()[0]["files"]
    assert files["README.md"]["mtime_ns"] == old
    assert files["src/app.py"]["mtime_ns"] != old
    with sqlite3.connect(repo / ".codegraph" / "codegraph.db") as conn:
        stored = dict(conn.execute("SELECT path, modified_at FROM files"))
    assert stored["README.md"] == old // 1_000_000
    # The extracted content is HEAD's, not the working tree's.
    assert files["src/app.py"]["data"].endswith("return 1\n")


def test_a_working_tree_symlink_does_not_lend_its_mtime(
    repo: Path, tmp_dir: Path, log: Callable[[], list[dict]], shared: None
) -> None:
    outside = repo.parent / "outside.md"
    outside.write_text("hello\n")  # same size as README.md
    old = 1_500_000_000_000_000_000
    os.utime(outside, ns=(old, old))
    (repo / "README.md").unlink()
    (repo / "README.md").symlink_to(outside)

    assert build_via_scratch(repo, source="local")

    assert log()[0]["files"]["README.md"]["mtime_ns"] != old


# --------------------------------------------------------------------------- #
# declining: the repo is untouched, nothing runs
# --------------------------------------------------------------------------- #


def _assert_declined(
    root: Path, tmp_dir: Path, log: Callable[[], list[dict]], *, source: str = "local"
) -> None:
    before = _snapshot(root)
    assert build_via_scratch(root, source=source) is False
    assert _snapshot(root) == before
    assert log() == []
    assert _scratch_dirs(tmp_dir) == []


@pytest.mark.parametrize("source", ["github", None, "", "LOCAL"])
def test_declines_other_sources(
    repo: Path,
    tmp_dir: Path,
    log: Callable[[], list[dict]],
    shared: None,
    source: str | None,
) -> None:
    _assert_declined(repo, tmp_dir, log, source=source)  # type: ignore[arg-type]


def test_declines_a_native_mount(
    repo: Path,
    tmp_dir: Path,
    log: Callable[[], list[dict]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(scratch_build, "is_shared_mount", lambda _p: False)
    _assert_declined(repo, tmp_dir, log)


def test_declines_an_unborn_head(
    tmp_path: Path, tmp_dir: Path, log: Callable[[], list[dict]], shared: None
) -> None:
    root = tmp_path / "unborn"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n")
    _git(root, "init", "-q")
    _assert_declined(root.resolve(), tmp_dir, log)


def test_declines_without_a_local_binary(
    repo: Path,
    tmp_dir: Path,
    log: Callable[[], list[dict]],
    shared: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = scratch_build.shutil.which
    monkeypatch.setattr(
        scratch_build.shutil,
        "which",
        lambda name, *a, **k: None if name == "codegraph" else real(name, *a, **k),
    )
    _assert_declined(repo, tmp_dir, log)


@pytest.mark.parametrize(
    "tracked", [".codegraph/codegraph.db", ".whygraph/portal.env", ".CodeGraph/x"]
)
def test_declines_a_tracked_state_dir(
    repo: Path,
    tmp_dir: Path,
    log: Callable[[], list[dict]],
    shared: None,
    tracked: str,
) -> None:
    # Committed with a crafted tree, so it works on a case-insensitive disk too.
    blob = _git(repo, "hash-object", "-w", "--stdin", input=b"tracked\n")
    top, name = tracked.split("/")
    sub = _git(repo, "mktree", input=f"100644 blob {blob}\t{name}\n".encode())
    _commit_tree(repo, [f"040000 tree {sub}\t{top}"])
    _assert_declined(repo, tmp_dir, log)


def test_declines_a_subdirectory_of_a_repo(
    repo: Path, tmp_dir: Path, log: Callable[[], list[dict]], shared: None
) -> None:
    _assert_declined(repo / "src", tmp_dir, log)


def test_declines_above_the_size_guard(
    repo: Path,
    tmp_dir: Path,
    log: Callable[[], list[dict]],
    shared: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(scratch_build, "MAX_TRACKED_BYTES", 10)
    _assert_declined(repo, tmp_dir, log)


def test_declines_without_free_space(
    repo: Path,
    tmp_dir: Path,
    log: Callable[[], list[dict]],
    shared: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    usage = scratch_build.shutil.disk_usage(tmp_dir)
    monkeypatch.setattr(
        scratch_build.shutil,
        "disk_usage",
        lambda _p: usage._replace(free=scratch_build.FREE_SPACE_MARGIN),
    )
    _assert_declined(repo, tmp_dir, log)


def test_a_declined_full_build_runs_in_place(
    repo: Path, tmp_dir: Path, log: Callable[[], list[dict]]
) -> None:
    # Not a shared folder (the real probe, off a Docker share).
    ensure_codegraph_db(repo, capture=True, source="local")

    (entry,) = log()
    assert entry["argv"] == ["init", "-i"] and Path(entry["cwd"]) == repo


# --------------------------------------------------------------------------- #
# untrusted HEAD (acceptance 4)
# --------------------------------------------------------------------------- #


def _commit_tree(repo: Path, extra: list[str]) -> None:
    """Commit HEAD's tree plus ``extra`` ``mktree`` lines (``<mode> <type> <oid>\\t<name>``)."""
    lines = _git(repo, "ls-tree", "HEAD").splitlines()
    tree = _git(repo, "mktree", input=("\n".join(lines + extra) + "\n").encode())
    commit = _git(repo, "commit-tree", tree, "-p", "HEAD", "-m", "crafted")
    _git(repo, "update-ref", "HEAD", commit)


def test_symlinks_and_submodules_are_not_extracted(
    repo: Path, tmp_dir: Path, log: Callable[[], list[dict]], shared: None
) -> None:
    (repo / "passwd").symlink_to("/etc/passwd")
    (repo / "linkdir").symlink_to("/etc")
    _git(repo, "add", "passwd", "linkdir")
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{head},vendor/sub")
    _git(repo, "commit", "-q", "-m", "links")

    assert build_via_scratch(repo, source="local")

    init = log()[0]
    assert sorted(init["files"]) == ["README.md", "run.sh", "src/app.py"]
    assert init["links"] == []


@pytest.mark.parametrize(
    "lines",
    [
        ["100644 blob {blob}\t.."],
        ["100644 blob {blob}\t.git"],
        ["040000 tree {gitdir}\tnested"],
        ["040000 tree {upper}\tnested"],
    ],
)
def test_unsafe_names_are_refused(
    repo: Path,
    tmp_dir: Path,
    log: Callable[[], list[dict]],
    shared: None,
    lines: list[str],
) -> None:
    blob = _git(repo, "hash-object", "-w", "--stdin", input=b"[core]\n")
    gitdir = _git(repo, "mktree", input=f"100644 blob {blob}\tconfig\n".encode())
    nested = _git(repo, "mktree", input=f"040000 tree {gitdir}\t.git\n".encode())
    upper = _git(repo, "mktree", input=f"040000 tree {gitdir}\t.GIT\n".encode())
    _commit_tree(
        repo, [ln.format(blob=blob, gitdir=nested, upper=upper) for ln in lines]
    )
    before = _snapshot(repo)

    with pytest.raises(CodeGraphBootstrapError, match="unsafe name"):
        build_via_scratch(repo, source="local")

    assert log() == []
    assert _snapshot(repo) == before
    assert _scratch_dirs(tmp_dir) == []


@pytest.mark.parametrize("name", ["/etc/passwd", "a//b", "./a", "a/./b", "a/../b"])
def test_check_name_refuses_absolute_and_dotted_names(name: str) -> None:
    with pytest.raises(CodeGraphBootstrapError):
        scratch_build._check_name(name)


@pytest.mark.parametrize("name", ["a.py", ".github/x.yml", ".gitignore", "x/.gitkeep"])
def test_check_name_allows_ordinary_names(name: str) -> None:
    scratch_build._check_name(name)


def test_a_smudge_filter_is_not_run(
    repo: Path, tmp_dir: Path, log: Callable[[], list[dict]], shared: None
) -> None:
    (repo / ".gitattributes").write_text("* filter=evil\n")
    _commit_all(repo, "attrs")
    marker = repo.parent / "smudged"
    _git(repo, "config", "filter.evil.smudge", f"touch {marker}; cat")
    _git(repo, "config", "filter.evil.required", "true")

    assert build_via_scratch(repo, source="local")

    assert not marker.exists()
    assert log()[0]["files"]["README.md"]["data"] == "hello\n"


def test_a_symlinked_tmp_name_is_refused(
    repo: Path, tmp_dir: Path, log: Callable[[], list[dict]], shared: None
) -> None:
    target = repo.parent / "victim"
    target.write_bytes(b"keep")
    cg = repo / ".codegraph"
    cg.mkdir()
    (cg / "codegraph.db.whygraph-tmp").symlink_to(target)

    with pytest.raises(CodeGraphBootstrapError, match="symbolic link"):
        build_via_scratch(repo, source="local")

    assert target.read_bytes() == b"keep"
    assert log() == []


def test_a_tmp_link_planted_during_the_build_writes_nothing_outside(
    repo: Path,
    tmp_dir: Path,
    log: Callable[[], list[dict]],
    shared: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = repo.parent / "victim"
    target.write_bytes(b"keep")
    real = scratch_build._checkpoint

    def plant(db: Path) -> None:
        real(db)
        (repo / ".codegraph").mkdir(exist_ok=True)
        (repo / ".codegraph" / "codegraph.db.whygraph-tmp").symlink_to(target)

    monkeypatch.setattr(scratch_build, "_checkpoint", plant)

    assert build_via_scratch(repo, source="local")

    assert target.read_bytes() == b"keep"
    assert not (repo / ".codegraph" / "codegraph.db").is_symlink()
    assert index_state(repo) == "complete"


def test_a_dangling_gitignore_link_is_refused(
    repo: Path, tmp_dir: Path, log: Callable[[], list[dict]], shared: None
) -> None:
    target = repo.parent / "created-outside"
    cg = repo / ".codegraph"
    cg.mkdir()
    (cg / ".gitignore").symlink_to(target)

    with pytest.raises(CodeGraphBootstrapError):
        build_via_scratch(repo, source="local")

    assert not target.exists()


def test_a_gitignore_link_planted_during_the_build_writes_nothing_outside(
    repo: Path,
    tmp_dir: Path,
    log: Callable[[], list[dict]],
    shared: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = repo.parent / "created-outside"
    real = scratch_build._checkpoint

    def plant(db: Path) -> None:
        real(db)
        (repo / ".codegraph").mkdir(exist_ok=True)
        (repo / ".codegraph" / ".gitignore").symlink_to(target)

    monkeypatch.setattr(scratch_build, "_checkpoint", plant)

    assert build_via_scratch(repo, source="local")

    assert not target.exists()
    assert (repo / ".codegraph" / ".gitignore").is_symlink()


def test_a_symlinked_codegraph_dir_is_refused(
    repo: Path, tmp_dir: Path, log: Callable[[], list[dict]], shared: None
) -> None:
    elsewhere = repo.parent / "elsewhere"
    elsewhere.mkdir()
    (repo / ".codegraph").symlink_to(elsewhere)

    with pytest.raises(CodeGraphBootstrapError):
        build_via_scratch(repo, source="local")

    assert list(elsewhere.iterdir()) == []


def test_a_failed_copy_keeps_the_old_index_and_its_wal(
    repo: Path,
    tmp_dir: Path,
    log: Callable[[], list[dict]],
    shared: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cg = repo / ".codegraph"
    cg.mkdir()
    (cg / "codegraph.db").write_bytes(b"old db")
    (cg / "codegraph.db-wal").write_bytes(b"old wal")
    (cg / "codegraph.db-shm").write_bytes(b"old shm")
    (repo / GUARD_STAMP_RELPATH).write_text(GUARD_VERSION + "\n")

    def broken(*_a: object, **_k: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(scratch_build.shutil, "copyfileobj", broken)

    with pytest.raises(CodeGraphBootstrapError, match="could not copy"):
        build_via_scratch(repo, source="local")

    assert (cg / "codegraph.db").read_bytes() == b"old db"
    assert (cg / "codegraph.db-wal").read_bytes() == b"old wal"
    assert (cg / "codegraph.db-shm").read_bytes() == b"old shm"
    assert (repo / GUARD_STAMP_RELPATH).exists()
    assert not (cg / "codegraph.db.whygraph-tmp").exists()
    assert _scratch_dirs(tmp_dir) == []
    assert [e["argv"] for e in log()] == [["init", "-i"]]  # no sync


# --------------------------------------------------------------------------- #
# sweep
# --------------------------------------------------------------------------- #


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def test_sweep_removes_dead_and_old_scratch_dirs(tmp_path: Path) -> None:
    base = tmp_path / "t"
    base.mkdir()
    me = os.getpid()
    dead = _dead_pid()
    (base / f"whygraph-cg-{dead}-a").mkdir()
    (base / f"whygraph-cg-{dead}-a" / "f").write_text("x")
    (base / f"whygraph-cg-{me}-fresh").mkdir()
    old = base / f"whygraph-cg-{me}-old"
    old.mkdir()
    seven_hours = time.time() - 7 * 3600
    os.utime(old, (seven_hours, seven_hours))
    (base / f"whygraph-cg-{dead}-file").write_text("not a dir")
    keep_target = tmp_path / "target"
    keep_target.mkdir()
    (keep_target / "precious").write_text("x")
    (base / f"whygraph-cg-{dead}-link").symlink_to(keep_target)
    (base / "other-dir").mkdir()

    assert sweep_scratch(tmp_dir=base) == 2

    assert sorted(p.name for p in base.iterdir()) == sorted(
        [
            f"whygraph-cg-{me}-fresh",
            f"whygraph-cg-{dead}-file",
            f"whygraph-cg-{dead}-link",
            "other-dir",
        ]
    )
    assert (keep_target / "precious").exists()


def test_sweep_skips_another_users_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / f"whygraph-cg-{_dead_pid()}-a").mkdir()
    monkeypatch.setattr(scratch_build.os, "geteuid", lambda: os.getuid() + 1)

    assert sweep_scratch(tmp_dir=tmp_path) == 0


def test_sweep_of_a_missing_dir_is_a_no_op(tmp_path: Path) -> None:
    assert sweep_scratch(tmp_dir=tmp_path / "missing") == 0


def test_remove_own_scratch_leaves_other_pids(tmp_path: Path) -> None:
    mine = tmp_path / f"whygraph-cg-{os.getpid()}-x"
    mine.mkdir()
    other = tmp_path / f"whygraph-cg-{os.getpid()}1-x"
    other.mkdir()

    remove_own_scratch(tmp_dir=tmp_path)

    assert not mine.exists() and other.exists()


# --------------------------------------------------------------------------- #
# the scan child's SIGTERM handler (section 4.3a)
# --------------------------------------------------------------------------- #


def test_sigterm_kills_live_codegraph_and_exits_143(
    tmp_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from whygraph.scan import child

    proc = subprocess.Popen(["sh", "-c", "sleep 60 & wait"], start_new_session=True)
    scratch = tmp_dir / f"whygraph-cg-{os.getpid()}-live"
    scratch.mkdir()
    with bootstrap._LIVE_LOCK:
        bootstrap._LIVE_STREAMING.add(proc)
    exits: list[int] = []

    class _Exited(Exception):
        pass

    def fake_exit(code: int) -> None:
        exits.append(code)
        raise _Exited

    monkeypatch.setattr(child.os, "_exit", fake_exit)
    try:
        with pytest.raises(_Exited):
            child._on_sigterm(signal.SIGTERM, None)
    finally:
        with bootstrap._LIVE_LOCK:
            bootstrap._LIVE_STREAMING.discard(proc)
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()

    assert exits == [143]
    assert proc.returncode is not None  # killed and reaped
    with pytest.raises(ProcessLookupError):
        os.killpg(proc.pid, 0)  # the whole group is gone
    assert not scratch.exists()


def test_main_installs_the_handler_for_the_run_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.scan import child

    monkeypatch.setenv("WHYGRAPH_CONFIG_JSON", json.dumps({"scan": {"forge": "off"}}))
    seen: dict[str, object] = {}
    swept: list[bool] = []
    monkeypatch.setattr(child, "sweep_scratch", lambda: swept.append(True))

    def run(_args: object) -> int:
        seen["handler"] = signal.getsignal(signal.SIGTERM)
        return 0

    monkeypatch.setattr(child, "_run", run)
    before = signal.getsignal(signal.SIGTERM)

    assert child.main(["--codegraph-only"]) == 0

    assert seen["handler"] is child._on_sigterm
    assert swept == [True]
    assert signal.getsignal(signal.SIGTERM) == before
