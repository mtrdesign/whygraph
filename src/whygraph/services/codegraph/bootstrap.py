"""Bootstrap and refresh CodeGraph's ``.codegraph/codegraph.db``.

WhyGraph reads CodeGraph's SQLite directly (see :mod:`.graph`), but it
doesn't ship CodeGraph itself. Two execution paths cover both how
WhyGraph is run:

* **Local binary.** When a ``codegraph`` executable is on ``PATH`` —
  notably inside the WhyGraph runtime container, which bakes in Node +
  the pinned npm package — it is invoked directly. No Docker, so this
  works headless and avoids docker-in-docker. This is the only path the
  container delivery ever takes.
* **Docker fallback.** On a native host
  without ``codegraph`` installed, the WhyGraph image
  (``ghcr.io/mtrdesign/whygraph``) is run as ``docker run … codegraph
  …`` with the project root bind-mounted to ``/workspace``. That single
  image already carries the right Node version and the pinned upstream
  package, so the host only needs Docker.

:func:`ensure_codegraph_db` is idempotent (the 1.x init step used it);
:func:`refresh_codegraph_index` re-syncs an existing index (used by
the scan child). Both are usable standalone (e.g. from tests).

Neither runs CodeGraph while the repository holds a symbolic link that
CodeGraph would read and that leads out of it
(:func:`~.symlinks.escaping_symlinks`): CodeGraph follows such links on
purpose, so they raise :class:`~.exceptions.CodeGraphUnsafeSymlinkError`
instead. An index built from scratch behind that guard gets a stamp beside
it (:data:`~.paths.GUARD_STAMP_RELPATH`); an index without one may hold
rows read through a link before the guard existed, so the next refresh that
may rebuild runs a full ``codegraph index`` (:func:`index_predates_guard`).
"""

from __future__ import annotations

import codecs
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import IO

from whygraph.core.safe_paths import UnsafePathError, check_inside
from whygraph.services.git import GitError, Repository
from whygraph.services.git.credentials import pass_through_env

from .exceptions import CodeGraphBootstrapError, CodeGraphUnsafeSymlinkError
from .paths import CODEGRAPH_DB_RELPATH, GUARD_STAMP_RELPATH
from .scratch_build import build_via_scratch
from .state import index_unfinished
from .symlinks import escaping_symlinks

DEFAULT_CODEGRAPH_IMAGE: str = "ghcr.io/mtrdesign/whygraph:latest"
"""Default image run by the Docker fallback when no override is given.

The self-contained WhyGraph image bakes in the CodeGraph CLI, so the
fallback runs ``codegraph`` inside it. Tests and CI pipelines can
pass an explicit ``image=`` to the functions here. Ignored when a
local ``codegraph`` binary is used instead.
"""

GUARD_VERSION: str = "1"
"""The content of :data:`~.paths.GUARD_STAMP_RELPATH`; bumping it rebuilds every index once."""

FULL_BUILD_WATCHDOG_MS: str = "300000"
"""``CODEGRAPH_WATCHDOG_TIMEOUT_MS`` of a full build (plan 65, section 4.4)."""

_log = logging.getLogger(__name__)

_CREDENTIAL_ENV: frozenset[str] = frozenset(
    {
        "GH_TOKEN",
        "WHYGRAPH_GIT_TOKEN",
        "WHYGRAPH_GITHUB_TOKEN_FILE",
        "CLAUDE_CODE_OAUTH_TOKEN",
        # The portal database: never a secret value, but none of codegraph's business.
        "WHYGRAPH_DATABASE_URL",
        "WHYGRAPH_DATABASE_PASSWORD_FILE",
    }
)
"""Exact env names withheld from the ``codegraph`` subprocess (besides ``*_API_KEY``)."""


def ensure_codegraph_db(
    project_root: Path,
    *,
    image: str | None = None,
    capture: bool = False,
    timeout: float | None = None,
    env: Mapping[str, str] | None = None,
    on_output: Callable[[str], None] | None = None,
    on_stage: Callable[[str], None] | None = None,
    source: str | None = None,
) -> Path:
    """Idempotently materialize ``<project_root>/.codegraph/codegraph.db``.

    If the database already exists, returns its absolute path immediately.
    Otherwise runs ``codegraph init -i`` (initialize + initial index) via
    the local binary if present, else the vendored Docker image.

    Parameters
    ----------
    project_root : Path
        Repository root — the directory that should end up containing
        ``.codegraph/``.
    image : str, optional
        Docker image tag for the fallback path. Defaults to
        :data:`DEFAULT_CODEGRAPH_IMAGE`.
    capture : bool, optional
        When ``True``, capture the subprocess output instead of letting it
        stream to the terminal (so it can't corrupt a concurrent progress
        display). The captured tail is folded into the error message on
        failure. Default ``False`` (stream live).
    timeout : float, optional
        Seconds before the subprocess is killed and a
        :class:`CodeGraphBootstrapError` raised. Default ``None`` (no limit).
    env : Mapping[str, str], optional
        The environment to derive the subprocess's from (credentials are
        still withheld). Default :data:`os.environ`.
    on_output : callable, optional
        Called with each line CodeGraph prints (progress frames included)
        while it runs; needs ``capture=True``. See :func:`_run_codegraph`.
    on_stage : callable, optional
        Called with ``"copying"`` and ``"syncing"`` when the build runs in a
        scratch directory (:func:`~.scratch_build.build_via_scratch`).
    source : str, optional
        The project's source (``local``, ``platform``, ``github``). Only a
        local or linked checkout on a shared folder builds in a scratch
        directory; ``None`` always builds in place.

    Returns
    -------
    Path
        Absolute path to ``<project_root>/.codegraph/codegraph.db``.

    Raises
    ------
    CodeGraphBootstrapError
        If neither ``codegraph`` nor ``docker`` is on PATH, the command
        exits non-zero, or the database is still missing afterward.
    CodeGraphUnsafeSymlinkError
        If the repository holds a symbolic link out of it that CodeGraph
        would read; CodeGraph is not run.
    """
    project_root = project_root.resolve()
    db_path = project_root / CODEGRAPH_DB_RELPATH
    if db_path.exists():
        return db_path

    _refuse_escaping_symlinks(project_root)
    if not build_via_scratch(
        project_root,
        source=source,
        on_output=on_output if capture else None,
        on_stage=on_stage,
        env=env,
        timeout=timeout,
    ):
        try:
            _run_codegraph(
                project_root,
                ["init", "-i"],
                image=image,
                capture=capture,
                timeout=timeout,
                env=env,
                on_output=on_output,
                full_build=True,
            )
        except Exception:
            # The caller holds the writer lock and CodeGraph has been reaped.
            discard_unfinished_index(project_root)
            raise

    if not db_path.exists():
        raise CodeGraphBootstrapError(
            f"codegraph exited cleanly but {db_path} was not created"
            " — check codegraph output above for errors"
        )
    _write_guard_stamp(project_root)
    return db_path


def refresh_codegraph_index(
    project_root: Path,
    *,
    image: str | None = None,
    capture: bool = False,
    allow_rebuild: bool = True,
    timeout: float | None = None,
    env: Mapping[str, str] | None = None,
    on_output: Callable[[str], None] | None = None,
    on_stage: Callable[[str], None] | None = None,
    source: str | None = None,
) -> Path:
    """Bring ``<project_root>/.codegraph/codegraph.db`` up to date.

    When the database is missing, behaves like :func:`ensure_codegraph_db`
    (full ``init -i``). When it already exists, runs ``codegraph sync -q``
    — an incremental update of just the changes since the last index,
    which is what the scan child wants on each run — unless the index
    was built by a CodeGraph with a different *extraction version* than
    the binary about to run: ``sync`` keeps such an index as is ("Already
    up to date"), so it is rebuilt with ``codegraph index -q`` instead. An
    index that predates the symbolic-link guard (:func:`index_predates_guard`)
    is rebuilt the same way, once.

    Parameters
    ----------
    project_root : Path
        Repository root containing (or to contain) ``.codegraph/``.
    image : str, optional
        Docker image tag for the fallback path. Defaults to
        :data:`DEFAULT_CODEGRAPH_IMAGE`.
    capture : bool, optional
        When ``True``, capture the subprocess output instead of streaming
        it (see :func:`ensure_codegraph_db`). the scan child passes this
        so the refresh can run concurrently under a live progress display.
        Default ``False``.
    allow_rebuild : bool, optional
        When ``False``, never run the full ``codegraph index`` for a
        foreign extraction version or an index that predates the guard
        (and skip the ``status`` check): the MCP read path passes this so a
        tool call only ever does a quick ``sync``. Default ``True`` (what
        the scan child wants).
    timeout : float, optional
        Seconds before a ``codegraph`` subprocess is killed and a
        :class:`CodeGraphBootstrapError` raised. Default ``None`` (no limit).
    env : Mapping[str, str], optional
        The environment to derive the subprocess's from (credentials are
        still withheld). Default :data:`os.environ`.
    on_output : callable, optional
        Called with each line a full build (``init -i`` or ``index``)
        prints, progress frames included, while it runs; needs
        ``capture=True``. A full build then runs ``codegraph index`` without
        ``-q`` (the quiet form prints no progress). ``sync`` is never
        streamed. Default ``None``.
    on_stage, source : optional
        As for :func:`ensure_codegraph_db`: a full build of a local or
        linked checkout on a shared folder runs in a scratch directory.

    Returns
    -------
    Path
        Absolute path to ``<project_root>/.codegraph/codegraph.db``.

    Raises
    ------
    CodeGraphBootstrapError
        If neither ``codegraph`` nor ``docker`` is on PATH, the command
        exits non-zero, or the database is still missing afterward.
    CodeGraphUnsafeSymlinkError
        If the repository holds a symbolic link out of it that CodeGraph
        would read; CodeGraph is not run.
    """
    project_root = project_root.resolve()
    db_path = project_root / CODEGRAPH_DB_RELPATH
    if not db_path.exists():
        return ensure_codegraph_db(
            project_root,
            image=image,
            capture=capture,
            timeout=timeout,
            env=env,
            on_output=on_output,
            on_stage=on_stage,
            source=source,
        )

    _refuse_escaping_symlinks(project_root)
    run = {"image": image, "capture": capture, "timeout": timeout, "env": env}
    if allow_rebuild and (
        _predates_guard_logged(project_root)
        or _unfinished_logged(project_root)
        or _extraction_version_changed(
            project_root, image=image, timeout=timeout, env=env
        )
    ):
        streaming = on_output is not None
        if not build_via_scratch(
            project_root,
            source=source,
            on_output=on_output if capture else None,
            on_stage=on_stage,
            env=env,
            timeout=timeout,
        ):
            try:
                _run_codegraph(
                    project_root,
                    ["index"] if streaming else ["index", "-q"],
                    **run,
                    on_output=on_output,
                    full_build=True,
                )
            except Exception:
                discard_unfinished_index(project_root)
                raise
        _write_guard_stamp(project_root)
    else:
        _run_codegraph(project_root, ["sync", "-q"], **run)
    return db_path


def discard_unfinished_index(project_root: Path) -> bool:
    """Remove ``project_root``'s CodeGraph index when its build did not finish.

    Declines (``False``, nothing touched) when ``HEAD`` tracks anything
    under ``.codegraph/`` or the recorded ``index_state`` is not
    ``indexing`` or ``failed`` (a complete, partial or unknown index is
    kept). Otherwise unlinks ``codegraph.db``, its ``-wal`` and ``-shm``,
    ``codegraph.lock`` and the guard stamp relative to a ``.codegraph``
    directory descriptor opened with ``O_NOFOLLOW``, so a link is removed
    as a link and never followed. The caller holds the writer lock and no
    CodeGraph process is running. Never raises.

    Parameters
    ----------
    project_root : Path
        The repository root.

    Returns
    -------
    bool
        ``True`` when the unfinished index was removed.
    """
    try:
        if not index_unfinished(project_root):
            return False
        if _head_tracks_codegraph(project_root):
            return False
        directory = check_inside(project_root, CODEGRAPH_DB_RELPATH.parent)
        dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except (UnsafePathError, OSError) as exc:
        _log.warning("could not discard the unfinished code index: %s", exc)
        return False
    except Exception:  # noqa: BLE001 - best effort, never raises
        _log.warning("could not discard the unfinished code index", exc_info=True)
        return False
    try:
        _unlink_index_files(dir_fd, _INDEX_FILES)
    finally:
        os.close(dir_fd)
    _log.info("removed an unfinished code index")
    return True


_INDEX_FILES: tuple[str, ...] = (
    CODEGRAPH_DB_RELPATH.name,
    CODEGRAPH_DB_RELPATH.name + "-wal",
    CODEGRAPH_DB_RELPATH.name + "-shm",
    "codegraph.lock",
    GUARD_STAMP_RELPATH.name,
)
"""The files of a CodeGraph index inside ``.codegraph/`` that WhyGraph may remove."""


def _unlink_index_files(dir_fd: int, names: tuple[str, ...]) -> None:
    """Unlink ``names`` relative to ``dir_fd``: a link goes as a link, a missing file is fine."""
    for name in names:
        try:
            os.unlink(name, dir_fd=dir_fd)
        except FileNotFoundError:
            pass
        except OSError as exc:
            _log.warning("could not remove .codegraph/%s: %s", name, exc)


def remove_code_index(project_root: Path) -> str | None:
    """Remove ``project_root``'s CodeGraph index whatever its state.

    For a project removed together with its history: the index files
    (:data:`_INDEX_FILES`) and ``.codegraph/.gitignore`` are unlinked
    relative to a ``.codegraph`` directory descriptor opened with
    ``O_NOFOLLOW``, then ``.codegraph/`` itself is removed only when that
    left it empty, so a file someone else put there stays. An index that
    ``HEAD`` tracks is never touched. The caller makes sure no CodeGraph
    process uses the index. Never raises.

    Parameters
    ----------
    project_root : Path
        The repository root.

    Returns
    -------
    str or None
        ``None`` when the index was removed or there was none; otherwise
        why it was left, for the caller's warnings.
    """
    try:
        directory = check_inside(project_root, CODEGRAPH_DB_RELPATH.parent)
        if not directory.exists() and not directory.is_symlink():
            return None
        if _head_tracks_codegraph(project_root):
            return "git tracks it"
        dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except UnsafePathError as exc:
        return str(exc)
    except OSError as exc:
        return f"could not open it ({exc.strerror or exc})"
    except Exception:  # noqa: BLE001 - best effort, never raises
        _log.warning("could not remove the code index", exc_info=True)
        return "could not remove it"
    try:
        _unlink_index_files(dir_fd, (*_INDEX_FILES, ".gitignore"))
    finally:
        os.close(dir_fd)
    try:
        os.rmdir(directory)
    except FileNotFoundError:
        pass
    except OSError:
        _log.info("kept .codegraph/: it holds files that are not the index")
    _log.info("removed the code index with the project's history")
    return None


def _head_tracks_codegraph(project_root: Path) -> bool:
    """Whether ``HEAD`` tracks a ``.codegraph`` path (``True`` when it cannot tell)."""
    repo = Repository(project_root)
    try:
        if repo.head_commit() is None:
            return False
        return bool(repo.tracked_paths("HEAD", ".codegraph"))
    except GitError:
        return True


def index_predates_guard(project_root: Path) -> bool:
    """Whether ``<project_root>``'s index exists but was not built behind the guard.

    Such an index may hold symbols CodeGraph read through a symbolic link
    out of the repository before WhyGraph refused those links; only a full
    rebuild drops them (a ``sync`` keeps rows of unchanged files). The
    stamp is written after an ``init`` or ``index`` that the guard let run.

    Parameters
    ----------
    project_root : Path
        The repository root.

    Returns
    -------
    bool
        ``True`` when ``.codegraph/codegraph.db`` is a file and the stamp
        is missing or names another :data:`GUARD_VERSION`. ``False`` when
        there is no index, or ``.codegraph/`` is a symbolic link (refused
        elsewhere; nothing is read through it).
    """
    try:
        db_path = check_inside(project_root, CODEGRAPH_DB_RELPATH)
        stamp = check_inside(project_root, GUARD_STAMP_RELPATH)
    except UnsafePathError:
        return False
    if not db_path.is_file():
        return False
    try:
        return stamp.read_text(encoding="utf-8").strip() != GUARD_VERSION
    except (OSError, UnicodeDecodeError):
        return True


def _predates_guard_logged(project_root: Path) -> bool:
    """:func:`index_predates_guard`, logging the rebuild it causes."""
    if not index_predates_guard(project_root):
        return False
    _log.info(
        "CodeGraph index predates WhyGraph's symbolic-link guard"
        " - rebuilding it once (codegraph index)"
    )
    return True


def _unfinished_logged(project_root: Path) -> bool:
    """:func:`index_unfinished`, logging the rebuild it causes."""
    if not index_unfinished(project_root):
        return False
    _log.info("CodeGraph index is unfinished - rebuilding it (codegraph index)")
    return True


def _refuse_escaping_symlinks(project_root: Path) -> None:
    """Raise :class:`CodeGraphUnsafeSymlinkError` before CodeGraph could read through a link."""
    paths = escaping_symlinks(project_root)
    if paths:
        raise CodeGraphUnsafeSymlinkError(paths)


def _write_guard_stamp(project_root: Path) -> None:
    """Record that the index was built from scratch behind the guard (best effort)."""
    try:
        stamp = check_inside(project_root, GUARD_STAMP_RELPATH)
        stamp.write_text(GUARD_VERSION + "\n", encoding="utf-8")
    except (UnsafePathError, OSError) as exc:
        # Without the stamp the next refresh rebuilds again: safe, only slower.
        _log.warning("could not stamp the CodeGraph index as guarded: %s", exc)


def _extraction_version_changed(
    project_root: Path,
    *,
    image: str | None,
    timeout: float | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Whether the index predates (or postdates) the binary's extractor.

    Reads ``codegraph status --json``'s ``index`` block. Anything
    unexpected - the command failing, output that is not JSON, a CodeGraph
    without those fields - means "no", so a refresh never fails for it.
    A differing CodeGraph *version* with the same extraction version does
    not count: only the extractor decides what an index contains.
    """
    try:
        out = _run_codegraph(
            project_root,
            ["status", "--json"],
            image=image,
            capture=True,
            timeout=timeout,
            env=env,
        )
        info = json.loads(out[out.index("{") :])["index"]
        built = info["builtWithExtractionVersion"]
        current = info["currentExtractionVersion"]
    except (CodeGraphBootstrapError, ValueError, KeyError, TypeError):
        return False
    if not isinstance(built, int) or not isinstance(current, int) or built == current:
        return False
    _log.info(
        "CodeGraph index was built with extraction version %s, this CodeGraph has %s"
        " - rebuilding it (codegraph index)",
        built,
        current,
    )
    return True


def _run_codegraph(
    project_root: Path,
    args: list[str],
    *,
    image: str | None,
    capture: bool = False,
    timeout: float | None = None,
    env: Mapping[str, str] | None = None,
    on_output: Callable[[str], None] | None = None,
    full_build: bool = False,
) -> str:
    """Run a ``codegraph`` subcommand against ``project_root``.

    Prefers a local ``codegraph`` binary (the container path — no Docker);
    falls back to running ``codegraph`` inside the WhyGraph image,
    bind-mounting the project root. The Docker invocation is
    non-interactive (no ``-t``) so it works under ``docker exec`` and in CI.

    Parameters
    ----------
    project_root : Path
        Resolved repository root.
    args : list of str
        The ``codegraph`` subcommand and flags (e.g. ``["init", "-i"]``).
    image : str or None
        Docker image tag for the fallback path; ``None`` uses
        :data:`DEFAULT_CODEGRAPH_IMAGE`.
    capture : bool, optional
        When ``True``, capture stdout/stderr rather than streaming them to
        the terminal, and fold the captured tail into the error message on
        failure. Default ``False`` (stream live).
    timeout : float, optional
        Kill the subprocess after this many seconds. Default no limit.
    env : Mapping[str, str], optional
        Base environment (see :func:`_codegraph_env`). Default ``os.environ``.
    on_output : callable, optional
        Called with each line the process prints on stdout or stderr, as it
        prints it (``\\r`` and ``\\n`` both end a line, so a redrawn progress
        bar is one call per frame), from a reader thread; an exception it
        raises is ignored. Only used together with ``capture``: the output is
        then read incrementally instead of by ``communicate`` (see
        :func:`_run_streaming`). Default ``None``.
    full_build : bool, optional
        A full build (``init -i`` or ``index``): CodeGraph's liveness
        watchdog gets :data:`FULL_BUILD_WATCHDOG_MS` (its hard cap is ten
        times that), so slow storage does not kill a healthy build. Never
        for ``sync`` or ``status``. Default ``False``.

    Returns
    -------
    str
        The captured stdout when ``capture`` is set (its last 64 KiB when
        streaming), else ``""``.

    Raises
    ------
    CodeGraphBootstrapError
        If neither tool is on PATH or the command exits non-zero.
    """
    label = " ".join(args)
    if full_build:
        env = {
            **(os.environ if env is None else env),
            "CODEGRAPH_WATCHDOG_TIMEOUT_MS": FULL_BUILD_WATCHDOG_MS,
        }
    if shutil.which("codegraph") is not None:
        cmd = ["codegraph", *args]
        cwd: Path | None = project_root
    elif shutil.which("docker") is not None:
        img = image or DEFAULT_CODEGRAPH_IMAGE
        # The WhyGraph image has no ENTRYPOINT (its CMD is `whygraph
        # --help`), so name the `codegraph` binary explicitly.
        cmd = [
            "docker",
            "run",
            "--rm",
            "-i",
            *_user_arg(),
            "-v",
            f"{project_root}:/workspace",
            "-w",
            "/workspace",
            img,
            "codegraph",
            *args,
        ]
        cwd = None
    else:
        raise CodeGraphBootstrapError(
            "neither `codegraph` nor `docker` is on PATH — install the"
            " CodeGraph CLI (Node ≥ 22) or Docker Desktop and re-run, or"
            " pass --no-codegraph to skip the CodeGraph step"
        )

    if on_output is not None and capture:
        return _run_streaming(cmd, cwd, label, timeout, env, on_output)

    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
        text=capture,
        env=_codegraph_env(env),
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        _kill_group(proc)
        raise CodeGraphBootstrapError(
            f"`codegraph {label}` did not finish within {timeout:g} s"
        ) from exc
    except BaseException:
        _kill_group(proc)
        raise
    if proc.returncode != 0:
        if capture:
            tail = _failure_tail(stderr or "") or _failure_tail(stdout or "")
            detail = f"\n{tail}" if tail else ""
            raise CodeGraphBootstrapError(
                f"`codegraph {label}` failed (exit {proc.returncode}){detail}"
            )
        raise CodeGraphBootstrapError(
            f"`codegraph {label}` failed (exit {proc.returncode}) — see output above"
        )
    return (stdout or "") if capture else ""


_READ_CHUNK = 65536
"""Bytes one ``os.read`` asks a streaming pipe for."""

_PENDING_LINE_CAP = 4096
"""Longest line a streaming reader holds before it hands the piece over."""

_STREAM_TAIL_BYTES = 64 * 1024
"""How much of each stream a streaming run keeps for the failure message."""

_READER_JOIN_SEC = 5.0
"""How long to wait for the reader threads once the process has ended."""

_LIVE_STREAMING: set[subprocess.Popen] = set()
_LIVE_LOCK = threading.Lock()
"""Streaming ``codegraph`` processes that are running right now."""


def kill_live_codegraph() -> None:
    """Kill the process group of every streaming ``codegraph`` run still alive.

    For a signal handler of the scan child: its CodeGraph children must not
    outlive it (CodeGraph's own file lock would stay held). Never raises and
    never reads their pipes; the runs' own threads see the end of the output.
    """
    with _LIVE_LOCK:
        procs = list(_LIVE_STREAMING)
    for proc in procs:
        try:
            _kill_group(proc, drain=False)
        except Exception:  # noqa: BLE001 - best effort, the caller is exiting
            _log.warning("could not kill codegraph pid %s", proc.pid, exc_info=True)


class _PipeReader(threading.Thread):
    """Read one pipe to its end, handing every line to a callback.

    Parameters
    ----------
    pipe : IO[bytes]
        The pipe's binary file object; closed here once it is drained.
    on_output : callable
        Called with each non-empty line (``\\r`` and ``\\n`` both end one,
        UTF-8 decoded with replacement, at most :data:`_PENDING_LINE_CAP`
        characters). Its exceptions are swallowed.

    Attributes
    ----------
    tail : bytearray
        The last :data:`_STREAM_TAIL_BYTES` bytes read.
    """

    def __init__(self, pipe: IO[bytes], on_output: Callable[[str], None]) -> None:
        super().__init__(daemon=True)
        self._pipe = pipe
        self._on_output = on_output
        self.tail = bytearray()

    def _emit(self, line: str) -> None:
        if not line.strip():
            return
        try:
            self._on_output(line)
        except Exception:  # noqa: BLE001 - a broken consumer never stalls the pipe
            pass

    def _feed(self, text: str, pending: str) -> str:
        *lines, pending = re.split(r"[\r\n]", pending + text)
        for line in lines:
            for start in range(0, len(line), _PENDING_LINE_CAP):
                self._emit(line[start : start + _PENDING_LINE_CAP])
        while len(pending) >= _PENDING_LINE_CAP:
            self._emit(pending[:_PENDING_LINE_CAP])
            pending = pending[_PENDING_LINE_CAP:]
        return pending

    def run(self) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        pending = ""
        fd = self._pipe.fileno()
        try:
            while True:
                try:
                    chunk = os.read(fd, _READ_CHUNK)
                except InterruptedError:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                # Whatever goes wrong below, keep reading: a full pipe would
                # block the process.
                try:
                    self.tail += chunk
                    del self.tail[:-_STREAM_TAIL_BYTES]
                    pending = self._feed(decoder.decode(chunk), pending)
                except Exception:  # noqa: BLE001
                    pending = ""
            try:
                self._emit(self._feed(decoder.decode(b"", final=True), pending))
            except Exception:  # noqa: BLE001
                pass
        finally:
            try:
                self._pipe.close()
            except OSError:
                pass


def _run_streaming(
    cmd: list[str],
    cwd: Path | None,
    label: str,
    timeout: float | None,
    env: Mapping[str, str] | None,
    on_output: Callable[[str], None],
) -> str:
    """Run ``cmd`` handing its output to ``on_output`` line by line as it appears.

    The streaming branch of :func:`_run_codegraph`. Two daemon threads read
    the binary pipes to the end whatever the callback does; the calling
    thread waits for the process. A timeout or any other interruption kills
    the process group without reading the pipes (CodeGraph's watchdog
    grandchild may hold them open), and the readers get a few seconds to
    finish. The result and the error messages match the non-streaming path,
    built from the last 64 KiB of each stream.
    """
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=False,
        env=_codegraph_env(env),
        start_new_session=True,
    )
    with _LIVE_LOCK:
        _LIVE_STREAMING.add(proc)
    out = _PipeReader(proc.stdout, on_output)  # type: ignore[arg-type]
    err = _PipeReader(proc.stderr, on_output)  # type: ignore[arg-type]
    out.start()
    err.start()

    def join_readers() -> None:
        deadline = time.monotonic() + _READER_JOIN_SEC
        for reader in (out, err):
            reader.join(max(0.0, deadline - time.monotonic()))

    try:
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            _kill_group(proc, drain=False)
            join_readers()
            raise CodeGraphBootstrapError(
                f"`codegraph {label}` did not finish within {timeout:g} s"
            ) from exc
        except BaseException:
            _kill_group(proc, drain=False)
            join_readers()
            raise
        join_readers()
    finally:
        with _LIVE_LOCK:
            _LIVE_STREAMING.discard(proc)
    stdout = bytes(out.tail).decode("utf-8", errors="replace")
    stderr = bytes(err.tail).decode("utf-8", errors="replace")
    if proc.returncode != 0:
        tail = _failure_tail(stderr) or _failure_tail(stdout)
        detail = f"\n{tail}" if tail else ""
        raise CodeGraphBootstrapError(
            f"`codegraph {label}` failed (exit {proc.returncode}){detail}"
        )
    return stdout


_ANSI_ESCAPE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)
"""A terminal escape sequence: CSI (colours, erase line), OSC, or a two-byte one."""

_FAILURE_TAIL_LINES = 12
"""How many lines of a failed run's output :func:`_failure_tail` keeps."""

_FAILURE_TAIL_CHARS = 2000
"""The cap on :func:`_failure_tail`'s result, for one pathological long line."""


def _failure_tail(output: str) -> str:
    """The readable end of a failed run's output: no escapes, one line per progress step.

    CodeGraph writes a spinner frame per line when stdout is not a TTY, so a
    long ``init -i`` leaves megabytes of frames before the one line that says
    why it failed. Consecutive lines with the same letters (frames of one
    step, differing only in glyphs, bars and numbers) collapse to the last.
    """
    lines: list[str] = []
    last_key: str | None = None
    for raw in _ANSI_ESCAPE.sub("", output).splitlines():
        line = raw.rstrip()
        key = re.sub(r"[\W\d_]+", " ", line).strip()
        if not key:
            continue
        if key == last_key:
            lines[-1] = line
        else:
            lines.append(line)
            last_key = key
    return "\n".join(lines[-_FAILURE_TAIL_LINES:])[-_FAILURE_TAIL_CHARS:]


_PERCENT = re.compile(r"(\d{1,3})\s*%")
_DONE = re.compile(r"\bdone\b", re.IGNORECASE)
_PROGRESS_STAGES: tuple[tuple[str, str], ...] = (
    ("Scanning files", "scanning"),
    ("Parsing code", "parsing"),
    ("Resolving refs", "resolving"),
)


def parse_progress(line: str) -> tuple[str, int | None] | None:
    """Read one line of ``codegraph init -i`` / ``index`` output as a progress step.

    CodeGraph prints ``Scanning files - 3,971 found``, then ``Parsing code``
    and ``Resolving refs`` with a bar and a percentage, each ending in
    ``- done`` (an em dash in CodeGraph's text); the frames carry colour codes. The result is a
    closed set, never CodeGraph's own text.

    Parameters
    ----------
    line : str
        One line (a ``\\r``-separated frame counts as a line).

    Returns
    -------
    tuple of (str, int or None) or None
        ``("scanning", None)``; ``("parsing", P)`` or ``("resolving", P)``
        with ``P`` the percentage, 100 for a ``done`` line, ``None`` when the
        stage is named without one; ``None`` for any other line.
    """
    text = _ANSI_ESCAPE.sub("", line)
    for label, stage in _PROGRESS_STAGES:
        if label not in text:
            continue
        if stage == "scanning":
            return (stage, None)
        rest = text.split(label, 1)[1]
        if _DONE.search(rest):
            return (stage, 100)
        found = _PERCENT.findall(rest)
        if found:
            return (stage, min(100, int(found[-1])))
        return (stage, None)
    return None


def _kill_group(proc: subprocess.Popen, *, drain: bool = True) -> None:
    """SIGTERM ``proc``'s process group, SIGKILL after 2 s, then reap it.

    ``codegraph`` is an npm shim that starts a bundled Node server; killing
    only the shim would leave the grandchild holding CodeGraph's own file
    lock. Mirrors :meth:`whygraph.portal.runner._Job.signal`.

    ``drain=False`` reaps with ``wait`` instead of ``communicate``: for a
    process whose pipes other threads read (``communicate`` would compete
    with them and could block on a pipe a grandchild holds open).
    """
    for sig, grace in ((signal.SIGTERM, 2.0), (signal.SIGKILL, None)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            pass
        except OSError:  # pragma: no cover - e.g. a foreign group
            proc.send_signal(sig)
        try:
            if drain:
                proc.communicate(timeout=grace)
            else:
                proc.wait(timeout=grace)
            return
        except subprocess.TimeoutExpired:
            continue


_SWITCHES: dict[str, str] = {
    "DO_NOT_TRACK": "1",
    "CODEGRAPH_TELEMETRY": "0",
    "CODEGRAPH_NO_UPDATE_CHECK": "1",
    "CODEGRAPH_NO_DOWNLOAD": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_OPTIONAL_LOCKS": "0",
}
"""Set on every CodeGraph run: no telemetry, update check or download, and git that
reads no global config, never prompts and never takes ``.git/index.lock``."""

_HOSTED_SWITCHES: dict[str, str] = {
    "CODEGRAPH_NO_DAEMON": "1",
    "CODEGRAPH_NO_WATCH": "1",
    "CODEGRAPH_MCP_TOOLS": "explore,node,search,impact",
}
"""Only for the portal's shared ``serve --mcp`` child. Never for a run that may
``init``: under ``NO_WATCH`` CodeGraph offers to install its own git hooks."""


def _codegraph_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return ``base`` (default ``os.environ``) minus credentials, plus the run switches.

    CodeGraph only parses source, so every ``*_API_KEY``, ``GH_TOKEN``,
    ``WHYGRAPH_GIT_TOKEN`` and ``CLAUDE_CODE_OAUTH_TOKEN`` is withheld from it (and from the ``docker``
    client of the fallback path); the scan itself may hold them for its
    own LLM / GitHub calls. The portal database variables
    (``WHYGRAPH_DATABASE_URL`` / ``_PASSWORD_FILE``) are withheld too. The
    telemetry / update / download switches and the git switches are set
    (``_SWITCHES``); ``CODEGRAPH_NO_WATCH`` and ``CODEGRAPH_NO_DAEMON`` never are.
    """
    source = os.environ if base is None else base
    env = {
        k: v
        for k, v in source.items()
        if not k.endswith("_API_KEY") and k not in _CREDENTIAL_ENV
    }
    env.update(_SWITCHES)
    return env


def hosted_env(home: Path, base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return the environment of the portal's shared ``codegraph serve --mcp`` child.

    Parameters
    ----------
    home : Path
        The child's ``HOME`` (``<data>/codegraph-home``).
    base : Mapping[str, str], optional
        The environment to start from. Default
        :func:`~whygraph.services.git.credentials.pass_through_env`.

    Returns
    -------
    dict[str, str]
        :func:`_codegraph_env` of ``base`` plus the watcher / daemon switches,
        the pinned tool list and ``HOME``. No ``WHYGRAPH_*`` variable and no
        debug variable.
    """
    env = _codegraph_env(pass_through_env() if base is None else base)
    env.update(_HOSTED_SWITCHES)
    env["HOME"] = str(home)
    return env


def _user_arg() -> list[str]:
    # Pass --user uid:gid so bind-mounted files come back owned by the host
    # user. Windows lacks os.getuid/getgid; on those platforms we omit the
    # flag and trust Docker Desktop's VFS to handle ownership.
    if hasattr(os, "getuid") and hasattr(os, "getgid"):
        return ["--user", f"{os.getuid()}:{os.getgid()}"]
    return []


__all__ = [
    "DEFAULT_CODEGRAPH_IMAGE",
    "GUARD_VERSION",
    "ensure_codegraph_db",
    "hosted_env",
    "index_predates_guard",
    "kill_live_codegraph",
    "parse_progress",
    "refresh_codegraph_index",
]
