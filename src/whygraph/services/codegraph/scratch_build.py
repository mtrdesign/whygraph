"""Build a full CodeGraph index on local disk and install it into the repo (plan 65, section 4.3).

On a folder shared into Docker Desktop's VM every file operation is a round
trip to the host: ``codegraph init -i`` of a 4,000-file repository ran for ten
minutes there and was killed by CodeGraph's watchdog, while the same build
took 23 s on the container's own disk. :func:`build_via_scratch` therefore
writes ``HEAD``'s regular files into a private scratch directory, builds the
index there, copies the one finished ``codegraph.db`` into
``<repo>/.codegraph/`` and lets ``codegraph sync`` reconcile the working tree.

``HEAD`` is untrusted input. Its files are listed with ``git ls-tree`` and
streamed with ``git cat-file --batch`` (no filters, so no smudge, LFS or
``export-subst`` command runs); only modes ``100644`` and ``100755`` are
written, as new regular files (``O_EXCL | O_NOFOLLOW``), and a name that is
absolute, holds ``..`` or a ``.git`` component is refused. Nothing in the
scratch tree is a link, so CodeGraph cannot read outside it. The install
works relative to a ``.codegraph`` directory descriptor opened with
``O_NOFOLLOW``, and the old index stays intact until the new one is fully
copied.

The caller holds the CodeGraph writer lock for the whole build.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from whygraph.core.mounts import is_shared_mount
from whygraph.core.safe_paths import UnsafePathError, check_inside
from whygraph.services.git import GitError, Repository
from whygraph.services.git.credentials import git_env

from .exceptions import CodeGraphBootstrapError
from .paths import CODEGRAPH_DB_RELPATH, GUARD_STAMP_RELPATH, TRACKED_STATE_PATHS
from .state import index_state

_log = logging.getLogger(__name__)

SCAN_SOURCE_ENV: str = "WHYGRAPH_SCAN_SOURCE"
"""Names the project's source (``local``, ``platform``, ``github``) to the scan child."""

SCRATCH_SOURCES: frozenset[str] = frozenset({"local", "platform"})
"""Project sources whose full builds may run in a scratch directory."""

SCRATCH_PREFIX: str = "whygraph-cg-"
"""Prefix of a scratch directory's name, followed by the owning PID and ``-``."""

MAX_TRACKED_BYTES: int = 4 * 1024**3
"""Above this many bytes of tracked blobs the build stays in place."""

FREE_SPACE_MARGIN: int = 1024**3
"""Free space the temp dir must have beyond twice the tracked bytes."""

SCRATCH_MAX_AGE_SEC: float = 6 * 3600.0
"""A scratch directory older than this is swept even if its PID is alive."""

_GIT_TIMEOUT_SEC: float = 600.0
"""Upper bound for each git process of the extraction."""

_COPY_CHUNK = 1024 * 1024
_CODEGRAPH_DIR = CODEGRAPH_DB_RELPATH.parent
_DB_NAME = CODEGRAPH_DB_RELPATH.name
_TMP_NAME = _DB_NAME + ".whygraph-tmp"
_STALE_NAMES: tuple[str, ...] = (
    _DB_NAME + "-wal",
    _DB_NAME + "-shm",
    "codegraph.lock",
    GUARD_STAMP_RELPATH.name,
)
"""Removed after the new db is copied and before it replaces the old one."""
_GITIGNORE = ".gitignore"
_REGULAR_MODES = frozenset({"100644", "100755"})
_SCRATCH_NAME = re.compile(rf"^{re.escape(SCRATCH_PREFIX)}(\d+)-")


@dataclass(frozen=True)
class _Blob:
    """One regular file of ``HEAD``: its mode, object id, size and path (``/``-separated)."""

    mode: str
    oid: str
    size: int
    path: str


def build_via_scratch(
    project_root: Path,
    *,
    source: str | None,
    on_output: Callable[[str], None] | None = None,
    on_stage: Callable[[str], None] | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
) -> bool:
    """Build ``project_root``'s full index in a scratch directory and install it.

    Declines (returns ``False``, the repository untouched) unless the
    project is a local or linked checkout on a shared folder, ``HEAD`` is
    born, a local ``codegraph`` binary exists, ``HEAD`` tracks nothing
    under ``.codegraph/`` or ``.whygraph/``, and the tracked blobs fit the
    size and free-space guards. The caller then builds in place.

    Parameters
    ----------
    project_root : Path
        The resolved repository root (its git top level).
    source : str or None
        The project's source; only ``local`` and ``platform`` qualify.
    on_output : callable, optional
        Handed every line ``codegraph init -i`` prints (see
        :func:`~.bootstrap._run_codegraph`).
    on_stage : callable, optional
        Called with ``"copying"`` before the install and ``"syncing"``
        before the reconciling ``sync``; nothing else.
    env : Mapping[str, str], optional
        The environment the ``codegraph`` runs derive theirs from. Default
        :data:`os.environ`.
    timeout : float, optional
        Seconds before a ``codegraph`` run is killed. Default no limit.

    Returns
    -------
    bool
        ``True`` when the new index is installed and synced (the caller
        stamps it); ``False`` when the build declined.

    Raises
    ------
    CodeGraphBootstrapError
        When ``HEAD`` holds an unsafe name, a ``.codegraph`` path is (or
        passes through) a symbolic link, git or CodeGraph fails, the build
        does not finish, or the install fails. The scratch directory is
        removed and the old index is left as it was (until the final
        replace).
    """
    from .bootstrap import _run_codegraph

    if not _qualifies(project_root, source):
        return False
    names = _checked_names(project_root)
    blobs = _list_head(project_root)
    if blobs is None:
        _log.info("scratch build declined: HEAD tracks a .codegraph or .whygraph path")
        return False
    total = sum(b.size for b in blobs)
    if total > MAX_TRACKED_BYTES:
        _log.info("scratch build declined: %d bytes of tracked files", total)
        return False
    tmp_root = tempfile.gettempdir()
    try:
        free = shutil.disk_usage(tmp_root).free
    except OSError:
        return False
    if free < 2 * total + FREE_SPACE_MARGIN:
        _log.info("scratch build declined: %d bytes free in %s", free, tmp_root)
        return False

    t0 = time.monotonic()
    scratch = Path(
        tempfile.mkdtemp(prefix=f"{SCRATCH_PREFIX}{os.getpid()}-", dir=tmp_root)
    )
    try:
        os.chmod(scratch, 0o700)
        _extract(project_root, scratch, blobs, total)
        _match_mtimes(project_root, scratch, blobs)
        base = dict(os.environ if env is None else env)
        base["GIT_CEILING_DIRECTORIES"] = os.path.dirname(scratch)
        _run_codegraph(
            scratch,
            ["init", "-i"],
            image=None,
            capture=True,
            on_output=on_output,
            env=base,
            timeout=timeout,
            full_build=True,
        )
        built = scratch / CODEGRAPH_DB_RELPATH
        state = index_state(scratch)
        if state not in {"complete", "partial"}:
            raise CodeGraphBootstrapError(
                f"the scratch build did not finish (index_state={state!r})"
            )
        _checkpoint(built)
        _stage(on_stage, "copying")
        _install(project_root, names, built, scratch / _CODEGRAPH_DIR / _GITIGNORE)
        _stage(on_stage, "syncing")
        _run_codegraph(
            project_root,
            ["sync", "-q"],
            image=None,
            capture=True,
            env=env,
            timeout=timeout,
        )
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    _log.info(
        "CodeGraph index built on local disk and installed (%d files, %.1f s)",
        len(blobs),
        time.monotonic() - t0,
    )
    return True


def _stage(on_stage: Callable[[str], None] | None, stage: str) -> None:
    """Report a scratch stage; a failing callback never fails the build."""
    if on_stage is None:
        return
    try:
        on_stage(stage)
    except Exception:  # noqa: BLE001 - progress is cosmetic
        pass


def _qualifies(project_root: Path, source: str | None) -> bool:
    """The decline checks that need no listing of ``HEAD``."""
    if source not in SCRATCH_SOURCES:
        return False
    if shutil.which("codegraph") is None:
        return False
    if not is_shared_mount(project_root):
        return False
    repo = Repository(project_root)
    if repo.head_commit() is None:
        _log.info("scratch build declined: HEAD is unborn")
        return False
    prefix = _git(project_root, ["rev-parse", "--show-prefix"], check=False)
    if prefix is None or prefix.strip():
        # Not the top level: `ls-tree --full-tree` would list another tree.
        return False
    try:
        tracked = repo.tracked_paths("HEAD", *TRACKED_STATE_PATHS)
    except GitError:
        return False
    if tracked:
        _log.info("scratch build declined: HEAD tracks %s", ", ".join(tracked[:3]))
        return False
    return True


def _checked_names(project_root: Path) -> dict[str, Path]:
    """``check_inside`` every ``.codegraph`` name the install touches."""
    names = [_DB_NAME, _TMP_NAME, _GITIGNORE, *_STALE_NAMES]
    try:
        checked = {"": check_inside(project_root, _CODEGRAPH_DIR)}
        for name in names:
            checked[name] = check_inside(project_root, _CODEGRAPH_DIR / name)
    except UnsafePathError as exc:
        raise CodeGraphBootstrapError(
            f"refusing to install the CodeGraph index: {exc}"
        ) from exc
    return checked


def _git(
    root: Path, args: list[str], *, check: bool = True, binary: bool = False
) -> str | bytes | None:
    """Run a local git command in ``root``; ``None`` on failure unless ``check``."""
    try:
        done = subprocess.run(
            ["git", *args],
            cwd=root,
            env=git_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_GIT_TIMEOUT_SEC,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        if check:
            raise CodeGraphBootstrapError(f"`git {args[0]}` failed: {exc}") from exc
        return None
    if done.returncode != 0:
        if check:
            raise CodeGraphBootstrapError(
                f"`git {args[0]}` failed (exit {done.returncode})"
            )
        return None
    return done.stdout if binary else os.fsdecode(done.stdout)


def _list_head(project_root: Path) -> list[_Blob] | None:
    """List ``HEAD``'s regular files to extract (no links or submodules).

    ``None`` when ``HEAD`` tracks a ``.codegraph`` or ``.whygraph`` path in
    any letter case (a shared folder from macOS is case-insensitive, so
    ``.CodeGraph/`` would be the index directory): the build declines.
    Raises :class:`CodeGraphBootstrapError` for a name that is absolute,
    holds ``..`` or ``.`` or an empty component, or a ``.git`` component.
    """
    out = _git(
        project_root, ["ls-tree", "-r", "-z", "-l", "--full-tree", "HEAD"], binary=True
    )
    assert isinstance(out, bytes)
    blobs: list[_Blob] = []
    for record in out.split(b"\0"):
        if not record:
            continue
        meta, sep, raw_path = record.partition(b"\t")
        fields = meta.split()
        if not sep or len(fields) != 4:
            raise CodeGraphBootstrapError("unexpected `git ls-tree` output")
        mode, _kind, oid, size = (os.fsdecode(f) for f in fields)
        path = os.fsdecode(raw_path)
        _check_name(path)
        if path.split("/", 1)[0].lower() in TRACKED_STATE_PATHS:
            return None
        if mode not in _REGULAR_MODES:
            continue  # symlinks (120000), submodules (160000)
        try:
            blobs.append(_Blob(mode, oid, int(size), path))
        except ValueError:
            raise CodeGraphBootstrapError("unexpected `git ls-tree` size") from None
    return blobs


def _check_name(path: str) -> None:
    """Refuse a tracked name that could leave the scratch tree or touch a ``.git``."""
    parts = path.split("/")
    if (
        path.startswith("/")
        or "\0" in path
        or any(p in {"", ".", ".."} for p in parts)
        or any(p.lower() == ".git" for p in parts)
    ):
        raise CodeGraphBootstrapError(f"HEAD tracks an unsafe name: {path!r}")


def _extract(project_root: Path, scratch: Path, blobs: list[_Blob], total: int) -> None:
    """Write every blob into ``scratch`` with one ``git cat-file --batch``."""
    proc = subprocess.Popen(
        ["git", "cat-file", "--batch"],
        cwd=project_root,
        env=git_env(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    killer = threading.Timer(_GIT_TIMEOUT_SEC, proc.kill)
    killer.daemon = True
    killer.start()

    def feed() -> None:
        try:
            assert proc.stdin is not None
            for blob in blobs:
                proc.stdin.write(blob.oid.encode("ascii") + b"\n")
            proc.stdin.close()
        except (OSError, ValueError):
            pass  # the reader sees the short output and raises

    writer = threading.Thread(target=feed, daemon=True)
    writer.start()
    made: set[str] = {""}
    written = 0
    try:
        assert proc.stdout is not None
        for blob in blobs:
            header = proc.stdout.readline().split()
            if header != [
                blob.oid.encode("ascii"),
                b"blob",
                str(blob.size).encode("ascii"),
            ]:
                raise CodeGraphBootstrapError(
                    f"`git cat-file` returned an unexpected object for {blob.path!r}"
                )
            written += _write_blob(scratch, blob, proc.stdout, made)
            if proc.stdout.read(1) != b"\n":
                raise CodeGraphBootstrapError("`git cat-file` output is truncated")
        writer.join(_GIT_TIMEOUT_SEC)
        if proc.wait(_GIT_TIMEOUT_SEC) != 0:
            raise CodeGraphBootstrapError(
                f"`git cat-file` failed (exit {proc.returncode})"
            )
    except OSError as exc:
        raise CodeGraphBootstrapError(f"could not extract HEAD: {exc}") from exc
    finally:
        killer.cancel()
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        if proc.stdout is not None:
            proc.stdout.close()
    if written != total:
        raise CodeGraphBootstrapError("the extracted size differs from `git ls-tree`")


def _write_blob(scratch: Path, blob: _Blob, stream: IO[bytes], made: set[str]) -> int:
    """Create ``blob`` under ``scratch`` as a new regular file; return the bytes written."""
    parts = blob.path.split("/")
    for i in range(1, len(parts)):
        rel = "/".join(parts[:i])
        if rel not in made:
            # Raises if anything exists there: only our own directories are reused.
            os.mkdir(scratch / rel, 0o700)
            made.add(rel)
    mode = 0o600 | (0o100 if blob.mode == "100755" else 0)
    fd = os.open(
        scratch / blob.path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        mode,
    )
    left = blob.size
    with os.fdopen(fd, "wb") as out:
        while left:
            chunk = stream.read(min(_COPY_CHUNK, left))
            if not chunk:
                raise CodeGraphBootstrapError("`git cat-file` output is truncated")
            out.write(chunk)
            left -= len(chunk)
    return blob.size


def _match_mtimes(project_root: Path, scratch: Path, blobs: list[_Blob]) -> None:
    """Give each extracted file its working-tree mtime where the content matches.

    CodeGraph's ``sync`` skips a file only when its size and mtime match the
    stored ones, so without this every later sync re-reads every file. A
    file ``git diff HEAD`` names, one whose working-tree counterpart is not a
    regular file of the same size, or one under a symbolic link keeps the
    extraction time.
    """
    out = _git(
        project_root,
        [
            "-c",
            "core.fsmonitor=false",
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--name-only",
            "-z",
            "HEAD",
        ],
        check=False,
        binary=True,
    )
    if out is None:
        return  # every file keeps the extraction time: slower, never wrong
    assert isinstance(out, bytes)
    changed = {os.fsdecode(p) for p in out.split(b"\0") if p}
    safe_dirs: dict[str, bool] = {}
    for blob in blobs:
        if blob.path in changed:
            continue
        parent = blob.path.rpartition("/")[0]
        ok = safe_dirs.get(parent)
        if ok is None:
            # One check_inside per directory: no component is a link and it
            # resolves inside; the file itself is then lstat'ed below.
            try:
                check_inside(project_root, parent or ".")
                ok = True
            except UnsafePathError:
                ok = False
            safe_dirs[parent] = ok
        if not ok:
            continue
        try:
            st = os.lstat(project_root / blob.path)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_size != blob.size:
            continue
        try:
            os.utime(scratch / blob.path, ns=(st.st_atime_ns, st.st_mtime_ns))
        except OSError:
            continue


def _checkpoint(db: Path) -> None:
    """Fold the scratch db's WAL into it; require no WAL with content after."""
    try:
        conn = sqlite3.connect(db, timeout=10)
        try:
            conn.execute("PRAGMA trusted_schema=OFF")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise CodeGraphBootstrapError(f"could not checkpoint the index: {exc}") from exc
    wal = db.with_name(db.name + "-wal")
    try:
        size = os.lstat(wal).st_size
    except FileNotFoundError:
        return
    if size:
        raise CodeGraphBootstrapError("the built index still has a write-ahead log")


def _install(
    project_root: Path, names: dict[str, Path], built: Path, gitignore: Path
) -> None:
    """Copy ``built`` into ``.codegraph/`` and replace the old index with it."""
    try:
        try:
            os.mkdir(names[""], 0o755)
        except FileExistsError:
            pass
        dir_fd = os.open(names[""], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise CodeGraphBootstrapError(f"could not open .codegraph/: {exc}") from exc
    try:
        _copy_in(built, dir_fd)
        try:
            for name in _STALE_NAMES:
                try:
                    os.unlink(name, dir_fd=dir_fd)
                except FileNotFoundError:
                    pass
            os.replace(_TMP_NAME, _DB_NAME, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            os.fsync(dir_fd)
        except OSError as exc:
            _unlink_quietly(_TMP_NAME, dir_fd)
            raise CodeGraphBootstrapError(
                f"could not install the CodeGraph index: {exc}"
            ) from exc
        _copy_gitignore(gitignore, dir_fd)
    finally:
        os.close(dir_fd)


def _copy_in(built: Path, dir_fd: int) -> None:
    """Copy ``built`` to ``codegraph.db.whygraph-tmp`` and ``fsync`` it; unlink it on failure."""
    _unlink_quietly(_TMP_NAME, dir_fd)  # a crashed install's leftover
    try:
        fd = os.open(
            _TMP_NAME,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o644,
            dir_fd=dir_fd,
        )
    except OSError as exc:
        raise CodeGraphBootstrapError(
            f"could not create the new CodeGraph index: {exc}"
        ) from exc
    try:
        with open(built, "rb") as src, os.fdopen(fd, "wb") as dst:
            shutil.copyfileobj(src, dst, _COPY_CHUNK)
            dst.flush()
            os.fsync(dst.fileno())
    except OSError as exc:
        _unlink_quietly(_TMP_NAME, dir_fd)
        raise CodeGraphBootstrapError(
            f"could not copy the CodeGraph index: {exc}"
        ) from exc


def _copy_gitignore(gitignore: Path, dir_fd: int) -> None:
    """Create ``.codegraph/.gitignore`` from the scratch copy, only when absent."""
    try:
        content = gitignore.read_bytes()
    except OSError:
        return
    try:
        fd = os.open(
            _GITIGNORE,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o644,
            dir_fd=dir_fd,
        )
    except FileExistsError:
        return
    except OSError as exc:
        _log.warning("could not write .codegraph/.gitignore: %s", exc)
        return
    with os.fdopen(fd, "wb") as out:
        out.write(content)


def _unlink_quietly(name: str, dir_fd: int) -> None:
    """Unlink ``name`` relative to ``dir_fd`` (never follows a link); ignore failures."""
    try:
        os.unlink(name, dir_fd=dir_fd)
    except OSError:
        pass


def _pid_alive(pid: int) -> bool:
    """Whether a process with ``pid`` exists (one we may not signal counts)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def sweep_scratch(
    *, tmp_dir: str | os.PathLike[str] | None = None, now: float | None = None
) -> int:
    """Remove scratch directories left by a dead or long-gone build.

    A ``whygraph-cg-<pid>-*`` entry of the temp dir is removed when it is a
    directory (by ``lstat``) owned by this user and it is older than
    :data:`SCRATCH_MAX_AGE_SEC` or its PID is not alive. Never raises.

    Parameters
    ----------
    tmp_dir : path-like, optional
        The directory to sweep. Default :func:`tempfile.gettempdir`.
    now : float, optional
        The current time (epoch seconds). Default :func:`time.time`.

    Returns
    -------
    int
        How many directories were removed.
    """
    base = Path(tempfile.gettempdir() if tmp_dir is None else tmp_dir)
    when = time.time() if now is None else now
    removed = 0
    try:
        entries = list(os.scandir(base))
    except OSError:
        return 0
    for entry in entries:
        match = _SCRATCH_NAME.match(entry.name)
        if match is None:
            continue
        try:
            st = os.lstat(entry.path)
        except OSError:
            continue
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
            continue
        pid = int(match.group(1))
        if when - st.st_mtime > SCRATCH_MAX_AGE_SEC or not _pid_alive(pid):
            shutil.rmtree(entry.path, ignore_errors=True)
            removed += 1
    return removed


def remove_own_scratch(*, tmp_dir: str | os.PathLike[str] | None = None) -> None:
    """Remove this process's scratch directories (for the scan child's SIGTERM handler).

    Parameters
    ----------
    tmp_dir : path-like, optional
        The directory to look in. Default :func:`tempfile.gettempdir`.
    """
    base = Path(tempfile.gettempdir() if tmp_dir is None else tmp_dir)
    own = f"{SCRATCH_PREFIX}{os.getpid()}-"
    try:
        entries = list(os.scandir(base))
    except OSError:
        return
    for entry in entries:
        if not entry.name.startswith(own):
            continue
        try:
            st = os.lstat(entry.path)
        except OSError:
            continue
        if stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid():
            shutil.rmtree(entry.path, ignore_errors=True)


__all__ = [
    "MAX_TRACKED_BYTES",
    "SCAN_SOURCE_ENV",
    "SCRATCH_PREFIX",
    "build_via_scratch",
    "remove_own_scratch",
    "sweep_scratch",
]
