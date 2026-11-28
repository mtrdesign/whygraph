"""Tests for :mod:`whygraph.services.codegraph.bootstrap`.

The bootstrap helpers shell out to a local ``codegraph`` binary when one
is on ``PATH``, else fall back to ``docker run``. Every test here
monkeypatches :func:`shutil.which` and :func:`subprocess.run` so neither a
real CodeGraph install nor a Docker daemon is needed. Each test owns its
own ``tmp_path``-rooted "project" so the idempotency / DB-creation checks
operate on isolated files.

The symbolic-link guard (``escaping_symlinks``, which runs git) is stubbed
to "nothing escapes" for every test here: ``tests/test_codegraph_symlinks.py``
covers it against real repositories. The guard tests at the end put it
back with an answer of their own.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from whygraph.services.codegraph import bootstrap
from whygraph.services.codegraph.bootstrap import (
    DEFAULT_CODEGRAPH_IMAGE,
    GUARD_VERSION,
    ensure_codegraph_db,
    index_predates_guard,
    kill_live_codegraph,
    parse_progress,
    refresh_codegraph_index,
)
from whygraph.services.codegraph.exceptions import (
    CodeGraphBootstrapError,
    CodeGraphUnsafeSymlinkError,
)
from whygraph.services.codegraph.paths import GUARD_STAMP_RELPATH


@pytest.fixture(autouse=True)
def _no_escaping_links(monkeypatch: pytest.MonkeyPatch) -> None:
    """The guard finds nothing (it shells out to git, which these tests fake)."""
    monkeypatch.setattr(bootstrap, "escaping_symlinks", lambda root: ())


def _make_existing_db(project_root: Path, *, guarded: bool = True) -> Path:
    """An index; ``guarded`` stamps it as built behind the symbolic-link guard."""
    cg_dir = project_root / ".codegraph"
    cg_dir.mkdir(exist_ok=True)
    db = cg_dir / "codegraph.db"
    db.touch()
    if guarded:
        (project_root / GUARD_STAMP_RELPATH).write_text(GUARD_VERSION + "\n")
    return db


def _fake_popen(
    monkeypatch: pytest.MonkeyPatch, run: Callable[..., subprocess.CompletedProcess]
) -> None:
    """Make ``bootstrap.subprocess.Popen`` answer through a ``subprocess.run``-shaped fake.

    ``run(cmd, check=, cwd=, capture_output=, text=, env=, timeout=)`` returns a
    ``CompletedProcess`` or raises ``TimeoutExpired`` / ``CalledProcessError``,
    which the fake process reports from ``communicate`` and ``returncode``.
    """

    class FakePopen:
        pid = 2**22 + 1

        def __init__(self, cmd: list[str], **kw: object) -> None:
            self._kw = {
                "check": True,
                "cwd": kw.get("cwd"),
                "capture_output": kw.get("stdout") == subprocess.PIPE,
                "text": kw.get("text", False),
                "env": kw.get("env"),
            }
            assert kw.get("start_new_session") is True
            self._cmd = cmd
            self.returncode: int | None = None
            self._killed = False

        def communicate(self, timeout: float | None = None) -> tuple[str, str]:
            if self._killed:  # the reap after the group kill
                self.returncode = -15
                return "", ""
            try:
                done = run(self._cmd, **self._kw, timeout=timeout)
            except subprocess.TimeoutExpired:
                self._killed = True
                raise
            except subprocess.CalledProcessError as exc:
                self.returncode = exc.returncode
                return exc.stdout or exc.output, exc.stderr
            self.returncode = done.returncode
            return done.stdout, done.stderr

    monkeypatch.setattr(bootstrap.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(bootstrap.os, "killpg", lambda pid, sig: None)


def _which(*available: str) -> Callable[[str], str | None]:
    """Fake ``shutil.which`` that resolves only the named tools."""
    avail = set(available)
    return lambda name: f"/usr/bin/{name}" if name in avail else None


def _capturing_run(
    captured: dict[str, object], *, create_db_at: Path | None = None
) -> Callable[..., subprocess.CompletedProcess]:
    """Fake ``subprocess.run`` recording ``cmd`` / ``cwd`` and faking success."""

    def fake_run(
        cmd: list[str],
        *,
        check: bool = True,
        cwd: Path | None = None,
        capture_output: bool = False,
        text: bool = False,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess:
        captured["cmd"] = cmd
        captured["cwd"] = cwd
        captured["capture_output"] = capture_output
        captured["env"] = env
        if create_db_at is not None:
            _make_existing_db(create_db_at)
        return subprocess.CompletedProcess(args=cmd, returncode=0)

    return fake_run


# --------------------------------------------------------------------------- #
# ensure_codegraph_db — idempotency
# --------------------------------------------------------------------------- #


def test_returns_immediately_when_db_exists(tmp_path: Path) -> None:
    db = _make_existing_db(tmp_path)

    result = ensure_codegraph_db(tmp_path)

    assert result == db.resolve()


def test_does_not_invoke_subprocess_when_db_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_existing_db(tmp_path)

    def fail_run(*args: object, **kwargs: object) -> object:
        raise AssertionError("subprocess.run must not be invoked when DB exists")

    _fake_popen(monkeypatch, fail_run)

    ensure_codegraph_db(tmp_path)


def test_raises_when_neither_codegraph_nor_docker_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bootstrap.shutil, "which", _which())

    with pytest.raises(CodeGraphBootstrapError, match="neither `codegraph`"):
        ensure_codegraph_db(tmp_path)


# --------------------------------------------------------------------------- #
# ensure_codegraph_db — local binary path (the container path)
# --------------------------------------------------------------------------- #


def test_local_binary_preferred_over_docker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bootstrap.shutil, "which", _which("codegraph", "docker"))
    captured: dict[str, object] = {}
    _fake_popen(monkeypatch, _capturing_run(captured, create_db_at=tmp_path))

    result = ensure_codegraph_db(tmp_path)

    assert result == (tmp_path / ".codegraph" / "codegraph.db").resolve()
    assert captured["cmd"] == ["codegraph", "init", "-i"]
    # Local invocation runs in the project root (no bind mount, no Docker).
    assert captured["cwd"] == tmp_path.resolve()


# --------------------------------------------------------------------------- #
# ensure_codegraph_db — docker fallback
# --------------------------------------------------------------------------- #


def test_docker_fallback_when_codegraph_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bootstrap.shutil, "which", _which("docker"))
    captured: dict[str, object] = {}
    _fake_popen(monkeypatch, _capturing_run(captured, create_db_at=tmp_path))

    result = ensure_codegraph_db(tmp_path)

    assert result == (tmp_path / ".codegraph" / "codegraph.db").resolve()
    cmd = captured["cmd"]
    assert isinstance(cmd, list)
    assert cmd[0] == "docker"
    assert "run" in cmd
    # The WhyGraph image has no ENTRYPOINT, so the binary is named explicitly.
    assert "codegraph" in cmd
    assert "init" in cmd and "-i" in cmd
    assert DEFAULT_CODEGRAPH_IMAGE in cmd
    # Non-interactive: no TTY flag, so it works under `docker exec` / CI.
    assert "-it" not in cmd
    assert "-t" not in cmd
    assert captured["cwd"] is None


def test_custom_image_arg_threads_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bootstrap.shutil, "which", _which("docker"))
    captured: dict[str, object] = {}
    _fake_popen(monkeypatch, _capturing_run(captured, create_db_at=tmp_path))

    ensure_codegraph_db(tmp_path, image="ghcr.io/example/cg:v9.9.9")

    cmd = captured["cmd"]
    assert isinstance(cmd, list)
    assert "ghcr.io/example/cg:v9.9.9" in cmd
    assert DEFAULT_CODEGRAPH_IMAGE not in cmd


def test_bind_mounts_resolved_project_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bootstrap.shutil, "which", _which("docker"))
    captured: dict[str, object] = {}
    _fake_popen(monkeypatch, _capturing_run(captured, create_db_at=tmp_path))

    ensure_codegraph_db(tmp_path)

    cmd = captured["cmd"]
    assert isinstance(cmd, list)
    assert f"{tmp_path.resolve()}:/workspace" in cmd


# --------------------------------------------------------------------------- #
# ensure_codegraph_db — failure surfaces
# --------------------------------------------------------------------------- #


def test_raises_when_command_exits_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bootstrap.shutil, "which", _which("codegraph"))

    def fake_run(
        cmd: list[str],
        *,
        check: bool = True,
        cwd: Path | None = None,
        capture_output: bool = False,
        text: bool = False,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess:
        raise subprocess.CalledProcessError(returncode=7, cmd=cmd)

    _fake_popen(monkeypatch, fake_run)

    with pytest.raises(CodeGraphBootstrapError, match="exit 7"):
        ensure_codegraph_db(tmp_path)


def test_raises_when_exits_zero_but_db_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bootstrap.shutil, "which", _which("codegraph"))
    captured: dict[str, object] = {}
    _fake_popen(monkeypatch, _capturing_run(captured))

    with pytest.raises(CodeGraphBootstrapError, match="was not created"):
        ensure_codegraph_db(tmp_path)


# --------------------------------------------------------------------------- #
# refresh_codegraph_index — sync when present, init when missing
# --------------------------------------------------------------------------- #


def test_refresh_runs_sync_when_db_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _make_existing_db(tmp_path)
    monkeypatch.setattr(bootstrap.shutil, "which", _which("codegraph"))
    captured: dict[str, object] = {}
    _fake_popen(monkeypatch, _capturing_run(captured))

    result = refresh_codegraph_index(tmp_path)

    assert result == db.resolve()
    assert captured["cmd"] == ["codegraph", "sync", "-q"]
    assert captured["cwd"] == tmp_path.resolve()


def test_refresh_falls_back_to_init_when_db_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bootstrap.shutil, "which", _which("codegraph"))
    captured: dict[str, object] = {}
    _fake_popen(monkeypatch, _capturing_run(captured, create_db_at=tmp_path))

    result = refresh_codegraph_index(tmp_path)

    assert result == (tmp_path / ".codegraph" / "codegraph.db").resolve()
    assert captured["cmd"] == ["codegraph", "init", "-i"]


def test_refresh_sync_via_docker_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_existing_db(tmp_path)
    monkeypatch.setattr(bootstrap.shutil, "which", _which("docker"))
    captured: dict[str, object] = {}
    _fake_popen(monkeypatch, _capturing_run(captured))

    refresh_codegraph_index(tmp_path)

    cmd = captured["cmd"]
    assert isinstance(cmd, list)
    assert cmd[0] == "docker"
    assert "codegraph" in cmd
    assert "sync" in cmd and "-q" in cmd
    assert DEFAULT_CODEGRAPH_IMAGE in cmd


def _status_run(
    calls: list[list[str]], *, status: str | None = None, status_fails: bool = False
) -> Callable[..., subprocess.CompletedProcess]:
    """Fake ``subprocess.run`` answering ``status --json`` with ``status``."""

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        calls.append(cmd)
        if cmd[-2:] == ["status", "--json"]:
            if status_fails:
                raise subprocess.CalledProcessError(1, cmd, output="", stderr="boom")
            return subprocess.CompletedProcess(cmd, 0, stdout=status, stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    return fake_run


def _status_json(built: object, current: object) -> str:
    # Real output can carry a banner before the JSON; the parser skips it.
    return "note: whatever\n" + json.dumps(
        {
            "initialized": True,
            "index": {
                "builtWithVersion": "1.3.0",
                "builtWithExtractionVersion": built,
                "currentExtractionVersion": current,
                "reindexRecommended": built != current,
            },
        }
    )


def test_refresh_rebuilds_an_index_from_another_extraction_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`codegraph sync` keeps such an index ("Already up to date") - verified
    against CodeGraph 1.5.0 - so a full `codegraph index` runs instead."""
    _make_existing_db(tmp_path)
    monkeypatch.setattr(bootstrap.shutil, "which", _which("codegraph"))
    calls: list[list[str]] = []
    _fake_popen(monkeypatch, _status_run(calls, status=_status_json(23, 24)))

    refresh_codegraph_index(tmp_path, capture=True)

    assert calls == [
        ["codegraph", "status", "--json"],
        ["codegraph", "index", "-q"],
    ]


@pytest.mark.parametrize(
    "status",
    [
        _status_json(24, 24),  # same extractor, maybe a newer CodeGraph: sync
        _status_json(None, 24),  # an older CodeGraph without the fields
        '{"initialized": true}',
        "not json at all",
    ],
)
def test_refresh_syncs_when_the_extractor_matches_or_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    _make_existing_db(tmp_path)
    monkeypatch.setattr(bootstrap.shutil, "which", _which("codegraph"))
    calls: list[list[str]] = []
    _fake_popen(monkeypatch, _status_run(calls, status=status))

    refresh_codegraph_index(tmp_path, capture=True)

    assert calls[-1] == ["codegraph", "sync", "-q"]
    assert ["codegraph", "index", "-q"] not in calls


def test_refresh_syncs_when_status_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_existing_db(tmp_path)
    monkeypatch.setattr(bootstrap.shutil, "which", _which("codegraph"))
    calls: list[list[str]] = []
    _fake_popen(monkeypatch, _status_run(calls, status_fails=True))

    refresh_codegraph_index(tmp_path, capture=True)

    assert calls[-1] == ["codegraph", "sync", "-q"]


# --------------------------------------------------------------------------- #
# capture=True — used by the concurrent CodeGraphCrawler under rich.Progress
# --------------------------------------------------------------------------- #


def test_capture_true_passes_capture_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_existing_db(tmp_path)
    monkeypatch.setattr(bootstrap.shutil, "which", _which("codegraph"))
    captured: dict[str, object] = {}
    _fake_popen(monkeypatch, _capturing_run(captured))

    refresh_codegraph_index(tmp_path, capture=True)

    assert captured["capture_output"] is True


def test_capture_default_streams_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_existing_db(tmp_path)
    monkeypatch.setattr(bootstrap.shutil, "which", _which("codegraph"))
    captured: dict[str, object] = {}
    _fake_popen(monkeypatch, _capturing_run(captured))

    refresh_codegraph_index(tmp_path)

    assert captured["capture_output"] is False


def test_capture_true_folds_stderr_into_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_existing_db(tmp_path)
    monkeypatch.setattr(bootstrap.shutil, "which", _which("codegraph"))

    def fake_run(
        cmd: list[str],
        *,
        check: bool = True,
        cwd: Path | None = None,
        capture_output: bool = False,
        text: bool = False,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess:
        raise subprocess.CalledProcessError(
            returncode=3, cmd=cmd, stderr="boom: index corrupt"
        )

    _fake_popen(monkeypatch, fake_run)

    with pytest.raises(CodeGraphBootstrapError, match="boom: index corrupt"):
        refresh_codegraph_index(tmp_path, capture=True)


def _spinner_frame(label: str, glyph: str = "✶", rgb: str = "206;146;23") -> str:
    """One non-TTY progress frame as CodeGraph's ``init -i`` writes it."""
    return f"\x1b[K\x1b[2m│\x1b[0m  \x1b[38;2;{rgb}m\x1b[1m{glyph}\x1b[0m {label}\n"


def test_capture_true_error_drops_spinner_frames_and_ansi(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed ``init -i`` keeps the outcome line, not megabytes of frames."""
    monkeypatch.setattr(bootstrap.shutil, "which", _which("codegraph"))
    bar = "\x1b[38;2;160;100;9m\x1b[1m█\x1b[0m" * 13 + "\x1b[2m" + "░" * 12 + "\x1b[0m"
    stdout = (
        "┌  Initializing CodeGraph\n│\n◆  Initialized in /workspace\n"
        "\x1b[2m│\x1b[0m\n\n"
        + _spinner_frame("Scanning files...") * 500
        + _spinner_frame("Scanning files... 3,806 found", glyph="·")
        + "\x1b[K\x1b[2m│\x1b[0m  \x1b[32m◆\x1b[0m Scanning files — 3,806 found\n"
        + "".join(_spinner_frame(f"Parsing code {bar}  {n}%") for n in range(101))
        + _spinner_frame(f"Resolving refs  {bar}  50%") * 2000
        + "│\n■  Failed: database disk image is malformed\n"
    )

    def fake_run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess:
        raise subprocess.CalledProcessError(
            returncode=1, cmd=cmd, output=stdout, stderr=""
        )

    _fake_popen(monkeypatch, fake_run)

    with pytest.raises(CodeGraphBootstrapError) as info:
        refresh_codegraph_index(tmp_path, capture=True)

    message = str(info.value)
    assert "\x1b" not in message
    assert message.startswith("`codegraph init -i` failed (exit 1)\n")
    assert message.endswith("■  Failed: database disk image is malformed")
    assert message.count("Resolving refs") == 1
    assert message.count("Parsing code") == 1
    assert "100%" in message  # the last frame of a run survives
    assert len(message) < 2000


# --------------------------------------------------------------------------- #
# credential stripping - the codegraph subprocess never sees secrets
# --------------------------------------------------------------------------- #


_SECRETS = {
    "ANTHROPIC_API_KEY": "sk-ant-secret",
    "OPENAI_API_KEY": "sk-openai-secret",
    "OPENROUTER_API_KEY": "sk-or-secret",
    "DEEPSEEK_API_KEY": "sk-ds-secret",
    "GH_TOKEN": "ghp_secret",
    "WHYGRAPH_GIT_TOKEN": "gitsecret",
    "WHYGRAPH_GITHUB_TOKEN_FILE": "/data/runs/1.token",
    "WHYGRAPH_DATABASE_URL": "postgresql+psycopg://whygraph@db/whygraph",
    "WHYGRAPH_DATABASE_PASSWORD_FILE": "/data/postgres.password",
}


@pytest.mark.parametrize("db_exists", [True, False])
def test_codegraph_subprocess_env_has_no_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, db_exists: bool
) -> None:
    for name, value in _SECRETS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("GITHUB_TOKEN", "unrelated-but-kept")
    monkeypatch.setattr(bootstrap.shutil, "which", _which("codegraph"))
    captured: dict[str, object] = {}
    if db_exists:
        _make_existing_db(tmp_path)
        fake = _capturing_run(captured)
    else:
        fake = _capturing_run(captured, create_db_at=tmp_path)
    _fake_popen(monkeypatch, fake)

    refresh_codegraph_index(tmp_path)

    env = captured["env"]
    assert isinstance(env, dict)
    for name in _SECRETS:
        assert name not in env
    assert "PATH" in env
    assert env["GITHUB_TOKEN"] == "unrelated-but-kept"


def test_codegraph_docker_fallback_env_has_no_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_existing_db(tmp_path)
    for name, value in _SECRETS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(bootstrap.shutil, "which", _which("docker"))
    captured: dict[str, object] = {}
    _fake_popen(monkeypatch, _capturing_run(captured))

    refresh_codegraph_index(tmp_path)

    env = captured["env"]
    assert isinstance(env, dict)
    assert not set(_SECRETS) & set(env)


def _recording_run(
    seen: list[tuple[list[str], object]],
) -> Callable[..., subprocess.CompletedProcess]:
    """Fake ``subprocess.run`` recording ``(cmd, env)`` for every CodeGraph call."""

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        seen.append((cmd, kwargs.get("env")))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    return fake_run


def test_a_missing_db_full_build_gets_the_watchdog_headroom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The in-place `init -i` runs with the raised watchdog (no source: no scratch build)."""
    monkeypatch.setattr(bootstrap.shutil, "which", _which("codegraph"))
    captured: dict[str, object] = {}
    _fake_popen(monkeypatch, _capturing_run(captured, create_db_at=tmp_path))

    ensure_codegraph_db(tmp_path, env={"PATH": "/bin"})

    assert captured["cmd"] == ["codegraph", "init", "-i"]
    env = captured["env"]
    assert isinstance(env, dict)
    assert env["CODEGRAPH_WATCHDOG_TIMEOUT_MS"] == "300000"


def test_a_rebuild_of_an_unguarded_index_gets_the_watchdog_headroom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rebuild branch of refresh runs `index -q` with the raised watchdog."""
    _make_existing_db(tmp_path, guarded=False)
    monkeypatch.setattr(bootstrap.shutil, "which", _which("codegraph"))
    seen: list[tuple[list[str], object]] = []
    _fake_popen(monkeypatch, _recording_run(seen))

    refresh_codegraph_index(tmp_path, env={"PATH": "/bin"})

    ((cmd, env),) = seen
    assert cmd == ["codegraph", "index", "-q"]
    assert isinstance(env, dict)
    assert env["CODEGRAPH_WATCHDOG_TIMEOUT_MS"] == "300000"


def test_a_plain_sync_does_not_get_the_watchdog_headroom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An incremental `sync -q` keeps CodeGraph's default watchdog."""
    _make_existing_db(tmp_path)
    monkeypatch.setattr(bootstrap.shutil, "which", _which("codegraph"))
    seen: list[tuple[list[str], object]] = []
    _fake_popen(monkeypatch, _recording_run(seen))

    refresh_codegraph_index(tmp_path, env={"PATH": "/bin"})

    syncs = [env for cmd, env in seen if cmd == ["codegraph", "sync", "-q"]]
    assert len(syncs) == 1
    assert isinstance(syncs[0], dict)
    assert "CODEGRAPH_WATCHDOG_TIMEOUT_MS" not in syncs[0]


def test_hosted_env_never_carries_the_full_build_watchdog(tmp_path: Path) -> None:
    env = bootstrap.hosted_env(tmp_path / "home", {"PATH": "/bin"})

    assert "CODEGRAPH_WATCHDOG_TIMEOUT_MS" not in env


def test_refresh_without_rebuild_skips_status_and_only_syncs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The MCP read path never runs a full `codegraph index` (it can take minutes)."""
    _make_existing_db(tmp_path)
    monkeypatch.setattr(bootstrap.shutil, "which", _which("codegraph"))
    calls: list[list[str]] = []
    _fake_popen(monkeypatch, _status_run(calls, status=_status_json(23, 24)))

    refresh_codegraph_index(tmp_path, capture=True, allow_rebuild=False)

    assert calls == [["codegraph", "sync", "-q"]]


def test_refresh_timeout_becomes_a_bootstrap_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_existing_db(tmp_path)
    monkeypatch.setattr(bootstrap.shutil, "which", _which("codegraph"))
    seen: dict[str, object] = {}

    def slow(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        seen.update(kwargs)
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    _fake_popen(monkeypatch, slow)

    with pytest.raises(CodeGraphBootstrapError, match="did not finish within 2 s"):
        refresh_codegraph_index(tmp_path, capture=True, allow_rebuild=False, timeout=2)
    assert seen["timeout"] == 2


def test_refresh_env_is_the_given_base_minus_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_existing_db(tmp_path)
    monkeypatch.setattr(bootstrap.shutil, "which", _which("codegraph"))
    captured: dict[str, object] = {}
    _fake_popen(monkeypatch, _capturing_run(captured))
    monkeypatch.setenv("AMBIENT_ONLY", "1")

    refresh_codegraph_index(
        tmp_path,
        allow_rebuild=False,
        env={
            "PATH": "/bin",
            "GH_TOKEN": "t",
            "OPENAI_API_KEY": "k",
            "CLAUDE_CODE_OAUTH_TOKEN": "c",
        },
    )

    assert captured["env"] == {"PATH": "/bin", **bootstrap._SWITCHES}


# --------------------------------------------------------------------------- #
# The symbolic-link guard and the pre-guard rebuild (plan Step 1, R16)
# --------------------------------------------------------------------------- #


def _refusing_guard(
    monkeypatch: pytest.MonkeyPatch, paths: tuple[str, ...]
) -> list[Path]:
    """Make the guard report ``paths``; the roots it was asked about."""
    asked: list[Path] = []

    def guard(root: Path) -> tuple[str, ...]:
        asked.append(root)
        return paths

    monkeypatch.setattr(bootstrap, "escaping_symlinks", guard)
    return asked


@pytest.mark.parametrize("existing", [False, True])
def test_the_guard_refuses_before_codegraph_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: bool
) -> None:
    if existing:
        _make_existing_db(tmp_path)
    links = tuple(f"app/link{i}.py" for i in range(7))
    asked = _refusing_guard(monkeypatch, links)
    monkeypatch.setattr(bootstrap.shutil, "which", _which("codegraph"))
    calls: list[list[str]] = []
    _fake_popen(monkeypatch, _status_run(calls))

    with pytest.raises(CodeGraphUnsafeSymlinkError) as raised:
        refresh_codegraph_index(tmp_path, capture=True)

    assert calls == []  # not even `codegraph status`
    assert asked == [tmp_path.resolve()]
    assert raised.value.paths == links
    message = str(raised.value)
    assert "app/link0.py" in message and "app/link4.py" in message
    assert "app/link5.py" not in message and "and 2 more" in message
    # A non-strict scan swallows it as a bootstrap failure.
    assert isinstance(raised.value, CodeGraphBootstrapError)


def test_ensure_refuses_before_init(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _refusing_guard(monkeypatch, ("evil.py",))
    monkeypatch.setattr(bootstrap.shutil, "which", _which("codegraph"))
    captured: dict[str, object] = {}
    _fake_popen(monkeypatch, _capturing_run(captured))

    with pytest.raises(CodeGraphUnsafeSymlinkError, match="1 symbolic link leads out"):
        ensure_codegraph_db(tmp_path)
    assert "cmd" not in captured
    assert not (tmp_path / ".codegraph").exists()


def test_the_read_path_resync_is_refused_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`mcp/targets.py` re-syncs with allow_rebuild=False: still guarded."""
    _make_existing_db(tmp_path)
    _refusing_guard(monkeypatch, ("evil.py",))
    monkeypatch.setattr(bootstrap.shutil, "which", _which("codegraph"))
    calls: list[list[str]] = []
    _fake_popen(monkeypatch, _status_run(calls))

    with pytest.raises(CodeGraphUnsafeSymlinkError):
        refresh_codegraph_index(tmp_path, allow_rebuild=False)
    assert calls == []


def test_a_first_index_is_stamped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bootstrap.shutil, "which", _which("codegraph"))
    captured: dict[str, object] = {}
    _fake_popen(monkeypatch, _capturing_run(captured, create_db_at=tmp_path))
    (tmp_path / ".codegraph").mkdir()

    refresh_codegraph_index(tmp_path)

    assert captured["cmd"] == ["codegraph", "init", "-i"]
    assert (tmp_path / GUARD_STAMP_RELPATH).read_text().strip() == GUARD_VERSION
    assert index_predates_guard(tmp_path) is False


def test_an_index_from_before_the_guard_is_rebuilt_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_existing_db(tmp_path, guarded=False)
    assert index_predates_guard(tmp_path) is True
    monkeypatch.setattr(bootstrap.shutil, "which", _which("codegraph"))
    calls: list[list[str]] = []
    _fake_popen(monkeypatch, _status_run(calls, status=_status_json(24, 24)))

    refresh_codegraph_index(tmp_path, capture=True)
    assert calls == [["codegraph", "index", "-q"]]  # no status check needed
    assert index_predates_guard(tmp_path) is False

    calls.clear()
    refresh_codegraph_index(tmp_path, capture=True)
    assert calls[-1] == ["codegraph", "sync", "-q"]
    assert ["codegraph", "index", "-q"] not in calls


@pytest.mark.parametrize(
    ("state", "rebuilt"),
    [("indexing", True), ("failed", True), ("partial", False), ("complete", False)],
)
def test_an_unfinished_index_is_rebuilt_but_a_partial_one_is_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, rebuilt: bool
) -> None:
    import sqlite3

    db = _make_existing_db(tmp_path)  # stamped
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE project_metadata (key TEXT, value TEXT)")
    conn.execute("INSERT INTO project_metadata VALUES ('index_state', ?)", (state,))
    conn.commit()
    conn.close()
    monkeypatch.setattr(bootstrap.shutil, "which", _which("codegraph"))
    calls: list[list[str]] = []
    _fake_popen(monkeypatch, _status_run(calls, status=_status_json(24, 24)))

    refresh_codegraph_index(tmp_path, capture=True)
    assert (["codegraph", "index", "-q"] in calls) is rebuilt

    # The MCP read path never rebuilds.
    calls.clear()
    refresh_codegraph_index(tmp_path, capture=True, allow_rebuild=False)
    assert calls == [["codegraph", "sync", "-q"]]


def test_the_read_path_never_rebuilds_an_unstamped_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_existing_db(tmp_path, guarded=False)
    monkeypatch.setattr(bootstrap.shutil, "which", _which("codegraph"))
    calls: list[list[str]] = []
    _fake_popen(monkeypatch, _status_run(calls))

    refresh_codegraph_index(tmp_path, allow_rebuild=False)

    assert calls == [["codegraph", "sync", "-q"]]
    assert index_predates_guard(tmp_path) is True  # a sync never stamps


def test_a_refused_rebuild_keeps_the_index_unstamped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first scan after the links are gone rebuilds it (R16)."""
    _make_existing_db(tmp_path, guarded=False)
    _refusing_guard(monkeypatch, ("evil.py",))
    monkeypatch.setattr(bootstrap.shutil, "which", _which("codegraph"))
    calls: list[list[str]] = []
    _fake_popen(monkeypatch, _status_run(calls))

    with pytest.raises(CodeGraphUnsafeSymlinkError):
        refresh_codegraph_index(tmp_path)
    assert index_predates_guard(tmp_path) is True

    monkeypatch.setattr(bootstrap, "escaping_symlinks", lambda root: ())
    refresh_codegraph_index(tmp_path)
    assert calls == [["codegraph", "index", "-q"]]
    assert index_predates_guard(tmp_path) is False


@pytest.mark.parametrize("stamp", [None, "0\n", ""])
def test_index_predates_guard_reads_the_stamp(
    tmp_path: Path, stamp: str | None
) -> None:
    assert index_predates_guard(tmp_path) is False  # no index at all
    _make_existing_db(tmp_path, guarded=False)
    if stamp is not None:
        (tmp_path / GUARD_STAMP_RELPATH).write_text(stamp)
    assert index_predates_guard(tmp_path) is True


def test_index_predates_guard_never_reads_through_a_linked_codegraph_dir(
    tmp_path: Path,
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "codegraph.db").touch()
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".codegraph").symlink_to(elsewhere)
    assert index_predates_guard(root) is False


# --------------------------------------------------------------------------- #
# Environment rules and process control (plan Step 2, section 4.4)
# --------------------------------------------------------------------------- #


_RUN_SWITCHES = {
    "DO_NOT_TRACK": "1",
    "CODEGRAPH_TELEMETRY": "0",
    "CODEGRAPH_NO_UPDATE_CHECK": "1",
    "CODEGRAPH_NO_DOWNLOAD": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_OPTIONAL_LOCKS": "0",
}


def test_codegraph_env_has_the_privacy_and_git_switches() -> None:
    env = bootstrap._codegraph_env({"PATH": "/bin", "HOME": "/tmp"})

    assert {k: env[k] for k in _RUN_SWITCHES} == _RUN_SWITCHES
    assert env["PATH"] == "/bin"


def test_scan_env_never_disables_the_watcher_and_init_has_no_yes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bootstrap.shutil, "which", _which("codegraph"))
    monkeypatch.setenv("CODEGRAPH_NO_WATCH", "1")
    monkeypatch.setenv("CODEGRAPH_MCP_TOOLS", "all")
    captured: dict[str, object] = {}
    _fake_popen(monkeypatch, _capturing_run(captured, create_db_at=tmp_path))

    ensure_codegraph_db(tmp_path)

    # The ambient value is passed through only when the caller says so; the
    # bootstrap itself never sets either switch (R18: under NO_WATCH, `init`
    # offers CodeGraph's own git hooks).
    clean = bootstrap._codegraph_env({"PATH": "/bin"})
    assert "CODEGRAPH_NO_WATCH" not in clean
    assert "CODEGRAPH_NO_DAEMON" not in clean
    assert "CODEGRAPH_MCP_TOOLS" not in clean
    assert captured["cmd"] == ["codegraph", "init", "-i"]
    assert "-y" not in captured["cmd"] and "--yes" not in captured["cmd"]


def test_hosted_env_has_the_switches_and_the_pinned_tools(tmp_path: Path) -> None:
    home = tmp_path / "codegraph-home"
    base = {
        "PATH": "/bin",
        "HOME": "/root",
        "WHYGRAPH_DATA": "/data",
        "WHYGRAPH_DATABASE_URL": "postgresql://x",
        "GH_TOKEN": "t",
        "OPENAI_API_KEY": "k",
        "CODEGRAPH_MCP_DEBUG": "1",
    }

    env = bootstrap.hosted_env(home, base)

    assert {k: env[k] for k in _RUN_SWITCHES} == _RUN_SWITCHES
    assert env["CODEGRAPH_NO_WATCH"] == "1"
    assert env["CODEGRAPH_NO_DAEMON"] == "1"
    assert env["CODEGRAPH_MCP_TOOLS"] == "explore,node,search,impact"
    assert env["HOME"] == str(home)
    assert env["PATH"] == "/bin"
    for name in ("GH_TOKEN", "OPENAI_API_KEY", "WHYGRAPH_DATABASE_URL"):
        assert name not in env


def test_hosted_env_defaults_to_the_pass_through_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHYGRAPH_DATA", "/data")
    monkeypatch.setenv("GH_TOKEN", "t")
    monkeypatch.setenv("CODEGRAPH_MCP_DEBUG", "1")

    env = bootstrap.hosted_env(tmp_path)

    assert not any(k.startswith("WHYGRAPH_") for k in env)
    assert "GH_TOKEN" not in env
    assert "CODEGRAPH_MCP_DEBUG" not in env


def test_a_timeout_kills_the_forked_grandchild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The npm-shim shape: the child forks a Node-like grandchild that outlives it."""
    import os
    import time

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pid_file = tmp_path / "grandchild.pid"
    script = bin_dir / "codegraph"
    script.write_text(f'#!/bin/sh\nsleep 60 &\necho $! > "{pid_file}"\nwait\n')
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    _make_existing_db(tmp_path)

    # 3 s, not 1: a loaded machine must still get to fork and write the pid.
    with pytest.raises(CodeGraphBootstrapError, match="did not finish"):
        refresh_codegraph_index(tmp_path, allow_rebuild=False, timeout=3)

    pid = int(pid_file.read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    os.kill(pid, 9)
    pytest.fail("the grandchild survived the timeout")


# --------------------------------------------------------------------------- #
# parse_progress - the closed set of stages
# --------------------------------------------------------------------------- #

_INIT_OUTPUT = Path(__file__).parent / "fixtures" / "codegraph_init_output.bin"
"""CodeGraph 1.4.1's real ``init -i`` output on a three-file repository (verbatim bytes)."""


def _split_frames(raw: bytes) -> list[str]:
    import re

    return [f for f in re.split(r"[\r\n]", raw.decode("utf-8")) if f.strip()]


def test_parse_progress_reads_the_verbatim_init_output() -> None:
    frames = _split_frames(_INIT_OUTPUT.read_bytes())

    parsed = [p for p in map(parse_progress, frames) if p is not None]

    assert parsed == [
        ("scanning", None),
        ("parsing", 0),
        ("parsing", 100),
        ("resolving", None),
        ("resolving", None),
    ]
    # Nothing else CodeGraph printed (banner, summary, telemetry notice) is a step.
    assert all(
        parse_progress(f) is None
        for f in frames
        if not any(k in f for k in ("Scanning files", "Parsing code", "Resolving"))
    )


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (
            "\x1b[K\x1b[2m\u2502\x1b[0m  \x1b[32m\u25c6\x1b[0m Scanning files \u2014 3,971 found",
            ("scanning", None),
        ),
        ("\u2502  \u273d Scanning files...", ("scanning", None)),
        (
            "\x1b[2m\u2502\x1b[0m  \u273d Parsing code  \u2588\u2588\u2588\u2591\u2591  44%",
            ("parsing", 44),
        ),
        ("\u2502  \u25c6 Parsing code \u2014 done", ("parsing", 100)),
        (
            "\u2502  \u2762 Resolving refs  \u2588\u2588\u2591\u2591  7%",
            ("resolving", 7),
        ),
        ("\u2502  \u25c6 Resolving refs \u2014 done", ("resolving", 100)),
        ("\u2502  \u25c6 Resolving refs", ("resolving", None)),
        (
            "\u2502  \u273d Parsing code  \x1b[38;2;206;146;23m\u2588\x1b[0m 250%",
            ("parsing", 100),
        ),
        ("\u2502  Storing nodes  50%", None),
        ("\u25c7  Indexed 3 files", None),
        ("6 nodes, 3 edges in 123ms", None),
        ("", None),
    ],
)
def test_parse_progress_closed_result_set(
    line: str, expected: tuple[str, int | None] | None
) -> None:
    assert parse_progress(line) == expected


# --------------------------------------------------------------------------- #
# _PipeReader - lines, partial frames, the tail
# --------------------------------------------------------------------------- #


def _read_all(chunks: list[bytes], on_output: Callable[[str], None]):
    """Feed ``chunks`` through a pipe to a reader; return it after EOF."""
    r, w = os.pipe()
    reader = bootstrap._PipeReader(os.fdopen(r, "rb", buffering=0), on_output)
    reader.start()
    for chunk in chunks:
        os.write(w, chunk)
        time.sleep(0.01)  # let the reader see each write on its own
    os.close(w)
    reader.join(5)
    assert not reader.is_alive()
    return reader


def test_the_reader_splits_on_cr_and_lf_and_joins_partial_lines() -> None:
    got: list[str] = []

    _read_all(
        [b"one\r\x1b[Ktwo\nth", b"ree\r\n", b"\n\r", b"fo", b"ur"],
        got.append,
    )

    assert got == ["one", "\x1b[Ktwo", "three", "four"]


def test_the_reader_decodes_a_split_multibyte_character() -> None:
    got: list[str] = []
    data = "Parsing code \u2588\u2588 44%\r".encode()

    # Cut inside the three-byte block character.
    _read_all([data[:15], data[15:]], got.append)

    assert got == ["Parsing code \u2588\u2588 44%"]


def test_the_reader_replaces_invalid_utf8() -> None:
    got: list[str] = []

    _read_all([b"bad \xff\xfe byte\n"], got.append)

    assert got == ["bad \ufffd\ufffd byte"]


def test_the_reader_hands_over_an_endless_line_in_pieces() -> None:
    got: list[str] = []

    _read_all([b"x" * 10_000 + b"\n"], got.append)

    assert [len(g) for g in got] == [4096, 4096, 1808]


def test_a_raising_callback_never_stops_the_reader() -> None:
    seen: list[str] = []

    def boom(line: str) -> None:
        seen.append(line)
        raise RuntimeError("consumer bug")

    reader = _read_all([b"a\nb\nc\n"], boom)

    assert seen == ["a", "b", "c"]
    assert bytes(reader.tail) == b"a\nb\nc\n"


def test_the_reader_keeps_the_last_64_kib() -> None:
    data = bytes(range(256)) * 1000  # 256,000 bytes

    reader = _read_all(
        [data[i : i + 50_000] for i in range(0, len(data), 50_000)], lambda _l: None
    )

    assert len(reader.tail) == 64 * 1024
    assert bytes(reader.tail) == data[-64 * 1024 :]


# --------------------------------------------------------------------------- #
# the streaming branch of _run_codegraph, against a real (fake) executable
# --------------------------------------------------------------------------- #

_FAKE_CODEGRAPH = """#!{python}
import os, sys, time
mode = os.environ["FAKE_CG_MODE"]
if mode == "fixture":
    data = open(os.environ["FAKE_CG_FILE"], "rb").read()
    for i in range(0, len(data), 37):
        os.write(1, data[i:i + 37])
        time.sleep(0.001)
elif mode == "fail":
    for i in range(20000):
        sys.stdout.write("Parsing code  %d%%\\r" % (i % 100))
    sys.stdout.flush()
    sys.stderr.write("\\x1b[31mboom: index corrupt\\n")
elif mode == "sleep":
    open(os.environ["FAKE_CG_PIDFILE"], "w").write(str(os.getpid()))
    print("Scanning files", flush=True)
    time.sleep(60)
elif mode == "stdin":
    print("stdin=%r" % sys.stdin.read())
elif mode == "argv":
    print(" ".join(sys.argv[1:]))
sys.exit(int(os.environ.get("FAKE_CG_EXIT", "0")))
"""


@pytest.fixture
def fake_codegraph(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., None]:
    """Put an executable ``codegraph`` first on ``PATH``; return its mode setter."""
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    exe = bindir / "codegraph"
    exe.write_text(_FAKE_CODEGRAPH.format(python=sys.executable))
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")

    def configure(mode: str, **extra: str) -> None:
        monkeypatch.setenv("FAKE_CG_MODE", mode)
        for key, value in extra.items():
            monkeypatch.setenv(key, value)

    return configure


def test_streaming_delivers_every_frame_in_order(
    tmp_path: Path, fake_codegraph: Callable[..., None]
) -> None:
    fake_codegraph("fixture", FAKE_CG_FILE=str(_INIT_OUTPUT))
    got: list[str] = []

    out = bootstrap._run_codegraph(
        tmp_path, ["init", "-i"], image=None, capture=True, on_output=got.append
    )

    steps = [p for p in map(parse_progress, got) if p is not None]
    assert steps == [
        ("scanning", None),
        ("parsing", 0),
        ("parsing", 100),
        ("resolving", None),
        ("resolving", None),
    ]
    assert got[0] == "\u250c  Initializing CodeGraph"
    # The return value is the stdout (its tail), as with communicate().
    assert out.startswith("\u250c  Initializing CodeGraph") and "Done" in out


def test_streaming_a_failure_reads_like_the_non_streaming_one(
    tmp_path: Path, fake_codegraph: Callable[..., None]
) -> None:
    fake_codegraph("fail", FAKE_CG_EXIT="3")
    got: list[str] = []

    with pytest.raises(CodeGraphBootstrapError) as err:
        bootstrap._run_codegraph(
            tmp_path, ["index"], image=None, capture=True, on_output=got.append
        )

    message = str(err.value)
    assert message.startswith("`codegraph index` failed (exit 3)\n")
    assert message.endswith("boom: index corrupt")
    assert "\x1b" not in message and len(message) < 2300
    assert len(got) >= 20000  # a frame per call; the callback saw all of them


def test_streaming_a_nonzero_exit_without_stderr_uses_stdout(
    tmp_path: Path, fake_codegraph: Callable[..., None]
) -> None:
    fake_codegraph("argv", FAKE_CG_EXIT="2")

    with pytest.raises(CodeGraphBootstrapError, match=r"failed \(exit 2\)\nindex"):
        bootstrap._run_codegraph(
            tmp_path, ["index"], image=None, capture=True, on_output=lambda _l: None
        )


@pytest.mark.parametrize("streaming", [True, False])
def test_stdin_is_devnull_on_both_paths(
    tmp_path: Path, fake_codegraph: Callable[..., None], streaming: bool
) -> None:
    fake_codegraph("stdin")

    out = bootstrap._run_codegraph(
        tmp_path,
        ["status"],
        image=None,
        capture=True,
        on_output=(lambda _l: None) if streaming else None,
    )

    assert "stdin=''" in out


def test_a_timeout_kills_the_group_without_communicate(
    tmp_path: Path,
    fake_codegraph: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pidfile = tmp_path / "pid"
    fake_codegraph("sleep", FAKE_CG_PIDFILE=str(pidfile))
    monkeypatch.setattr(
        subprocess.Popen,
        "communicate",
        lambda *a, **k: pytest.fail("a streaming run must never call communicate"),
    )
    got: list[str] = []

    started = time.monotonic()
    with pytest.raises(CodeGraphBootstrapError, match=r"did not finish within 1 s"):
        bootstrap._run_codegraph(
            tmp_path,
            ["index"],
            image=None,
            capture=True,
            timeout=1,
            on_output=got.append,
        )

    assert time.monotonic() - started < 15
    assert got == ["Scanning files"]
    pid = int(pidfile.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert not bootstrap._LIVE_STREAMING


def test_a_raising_callback_does_not_fail_the_run(
    tmp_path: Path, fake_codegraph: Callable[..., None]
) -> None:
    fake_codegraph("fixture", FAKE_CG_FILE=str(_INIT_OUTPUT))

    def boom(_line: str) -> None:
        raise RuntimeError("consumer bug")

    out = bootstrap._run_codegraph(
        tmp_path, ["init", "-i"], image=None, capture=True, on_output=boom
    )

    assert "Done" in out


def test_kill_live_codegraph_kills_a_registered_run(
    tmp_path: Path, fake_codegraph: Callable[..., None]
) -> None:
    pidfile = tmp_path / "pid"
    fake_codegraph("sleep", FAKE_CG_PIDFILE=str(pidfile))
    outcome: list[BaseException] = []

    def run() -> None:
        try:
            bootstrap._run_codegraph(
                tmp_path,
                ["index"],
                image=None,
                capture=True,
                on_output=lambda _l: None,
            )
        except BaseException as exc:  # noqa: BLE001
            outcome.append(exc)

    worker = threading.Thread(target=run)
    worker.start()
    deadline = time.monotonic() + 10
    while not (pidfile.exists() and bootstrap._LIVE_STREAMING):
        assert time.monotonic() < deadline
        time.sleep(0.01)
    time.sleep(0.1)  # the child has written its pid

    kill_live_codegraph()
    worker.join(15)

    assert not worker.is_alive()
    assert len(outcome) == 1 and isinstance(outcome[0], CodeGraphBootstrapError)
    assert "failed (exit" in str(outcome[0])
    with pytest.raises(ProcessLookupError):
        os.kill(int(pidfile.read_text()), 0)
    assert not bootstrap._LIVE_STREAMING


def test_kill_live_codegraph_with_nothing_running_is_a_noop() -> None:
    kill_live_codegraph()


# --------------------------------------------------------------------------- #
# which subcommand streams, and what is threaded through
# --------------------------------------------------------------------------- #


def _record_runs(
    monkeypatch: pytest.MonkeyPatch, project_root: Path
) -> list[tuple[list[str], dict[str, object]]]:
    runs: list[tuple[list[str], dict[str, object]]] = []

    def fake(root: Path, args: list[str], **kw: object) -> str:
        runs.append((args, kw))
        if args[0] == "init":
            _make_existing_db(project_root)
        return ""

    monkeypatch.setattr(bootstrap, "_run_codegraph", fake)
    return runs


def test_a_streamed_rebuild_runs_index_without_quiet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_existing_db(tmp_path, guarded=False)  # predates the guard: rebuilt
    runs = _record_runs(monkeypatch, tmp_path)
    sink = lambda _l: None  # noqa: E731

    refresh_codegraph_index(tmp_path, capture=True, on_output=sink)
    (tmp_path / GUARD_STAMP_RELPATH).unlink()  # the rebuild stamped it
    refresh_codegraph_index(tmp_path, capture=True)

    index_runs = [(a, kw) for a, kw in runs if a[0] == "index"]
    assert [a for a, _ in index_runs] == [["index"], ["index", "-q"]]
    assert index_runs[0][1]["on_output"] is sink
    assert index_runs[1][1]["on_output"] is None


def test_sync_is_never_streamed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_existing_db(tmp_path)
    runs = _record_runs(monkeypatch, tmp_path)

    refresh_codegraph_index(tmp_path, capture=True, on_output=lambda _l: None)

    sync = [kw for a, kw in runs if a[0] == "sync"]
    assert len(sync) == 1 and "on_output" not in sync[0]


def test_a_missing_db_threads_output_env_and_timeout_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = _record_runs(monkeypatch, tmp_path)
    sink = lambda _l: None  # noqa: E731
    env = {"PATH": "/bin"}

    refresh_codegraph_index(
        tmp_path, capture=True, timeout=42.0, env=env, on_output=sink
    )

    ((args, kw),) = runs
    assert args == ["init", "-i"]
    assert kw["on_output"] is sink and kw["env"] is env and kw["timeout"] == 42.0

    runs.clear()
    (tmp_path / ".codegraph" / "codegraph.db").unlink()
    ensure_codegraph_db(tmp_path, capture=True, timeout=7.0, env=env, on_output=sink)
    ((args, kw),) = runs
    assert kw["on_output"] is sink and kw["env"] is env and kw["timeout"] == 7.0


# --------------------------------------------------------------------------- #
# discard_unfinished_index (plan 65, section 4.7)
# --------------------------------------------------------------------------- #


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=root,
        check=True,
        capture_output=True,
    )


def _repo_with_index(root: Path, state: str | None) -> Path:
    """A committed repo with ``.codegraph/`` (untracked) whose index records ``state``."""
    import sqlite3

    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    (root / "a.py").write_text("x = 1\n")
    _git(root, "add", "a.py")
    _git(root, "commit", "-q", "-m", "init")
    cg = root / ".codegraph"
    cg.mkdir()
    conn = sqlite3.connect(cg / "codegraph.db")
    conn.execute("CREATE TABLE project_metadata (key TEXT, value TEXT)")
    if state is not None:
        conn.execute("INSERT INTO project_metadata VALUES ('index_state', ?)", (state,))
    conn.commit()
    conn.close()
    for name in ("codegraph.db-wal", "codegraph.db-shm", "codegraph.lock"):
        (cg / name).write_text("x")
    (root / GUARD_STAMP_RELPATH).write_text(GUARD_VERSION + "\n")
    return root


@pytest.mark.parametrize("state", ["indexing", "failed"])
def test_discard_removes_an_unfinished_index(tmp_path: Path, state: str) -> None:
    root = _repo_with_index(tmp_path / "r", state)
    assert bootstrap.discard_unfinished_index(root) is True
    assert sorted(p.name for p in (root / ".codegraph").iterdir()) == []


@pytest.mark.parametrize("state", ["complete", "partial", None])
def test_discard_keeps_a_finished_or_unknown_index(
    tmp_path: Path, state: str | None
) -> None:
    root = _repo_with_index(tmp_path / "r", state)
    assert bootstrap.discard_unfinished_index(root) is False
    assert (root / ".codegraph" / "codegraph.db").is_file()
    assert (root / ".codegraph" / "codegraph.lock").is_file()


def test_discard_keeps_a_tracked_codegraph_dir(tmp_path: Path) -> None:
    root = _repo_with_index(tmp_path / "r", "indexing")
    _git(root, "add", "-f", ".codegraph/codegraph.db")
    _git(root, "commit", "-q", "-m", "track it")
    assert bootstrap.discard_unfinished_index(root) is False
    assert (root / ".codegraph" / "codegraph.db").is_file()


def test_discard_refuses_a_symlinked_codegraph_dir(tmp_path: Path) -> None:
    elsewhere = _repo_with_index(tmp_path / "elsewhere", "indexing")
    root = tmp_path / "r"
    root.mkdir()
    (root / ".codegraph").symlink_to(elsewhere / ".codegraph")
    assert bootstrap.discard_unfinished_index(root) is False
    assert (elsewhere / ".codegraph" / "codegraph.db").is_file()


def test_discard_unlinks_a_planted_link_without_touching_its_target(
    tmp_path: Path,
) -> None:
    root = _repo_with_index(tmp_path / "r", "failed")
    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    wal = root / ".codegraph" / "codegraph.lock"
    wal.unlink()
    wal.symlink_to(victim)
    assert bootstrap.discard_unfinished_index(root) is True
    assert not wal.is_symlink() and not wal.exists()
    assert victim.read_text() == "keep"


def test_a_failing_in_place_build_discards_what_it_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo_with_index(tmp_path / "r", "indexing")
    db = root / ".codegraph" / "codegraph.db"
    db_bytes = db.read_bytes()
    db.unlink()  # the "missing db" branch: init -i creates it, then dies
    monkeypatch.setattr(bootstrap, "_refuse_escaping_symlinks", lambda _r: None)

    def fake(_root: Path, args: list[str], **_kw: object) -> str:
        db.write_bytes(db_bytes)
        raise CodeGraphBootstrapError("killed")

    monkeypatch.setattr(bootstrap, "_run_codegraph", fake)
    with pytest.raises(CodeGraphBootstrapError, match="killed"):
        ensure_codegraph_db(root)
    assert not db.exists()


def test_a_failing_in_place_rebuild_discards_what_it_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo_with_index(tmp_path / "r", "indexing")  # unfinished: rebuilt
    monkeypatch.setattr(bootstrap, "_refuse_escaping_symlinks", lambda _r: None)

    def fake(_root: Path, args: list[str], **_kw: object) -> str:
        raise CodeGraphBootstrapError("killed")

    monkeypatch.setattr(bootstrap, "_run_codegraph", fake)
    with pytest.raises(CodeGraphBootstrapError, match="killed"):
        refresh_codegraph_index(root)
    assert not (root / ".codegraph" / "codegraph.db").exists()
