"""Tests for the portal scan runner - :mod:`whygraph.portal.runner` (plan section 4.6).

The child scanner is ``tests/fixtures/fake_scan.py``, injected through
``WHYGRAPH_SCAN_CMD`` (the runner ``shlex.split``s it and appends its own
``<flags>``). The fake records each
invocation's argv / env / cwd to a JSONL file and can be held while a
"hold" file exists, which is how the tests keep a scan running.
"""

# ruff: noqa: F811 -- pytest fixtures (`env`) imported from test_portal_app

from __future__ import annotations

import json
import logging
import os
import shlex
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

import anyio
import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from sqlalchemy.engine import make_url
from sqlmodel import delete, select

from conftest import builtin_org_id
from test_portal_app import (  # noqa: F401 -- `env` is a fixture
    BASE_URL,
    CLIENT_HEADER,
    _git,
    add_local,
    env,
    history_db,
    init_project,
    make_repo,
    manual_ctx,
    seed_codegraph,
)
from test_portal_mcp import _free_port
from whygraph.cli.commands.portal import GRACEFUL_SHUTDOWN_SEC
from whygraph.core.config import Config
from whygraph.core.context import ProjectContext, use_project
from whygraph.db import ensure_initialized
from whygraph.db import get_session as project_session
from whygraph.db.models import (
    Commit,
    CommitFileChange,
    CoreBulkPair,
    CoreCommit,
    CoreState,
    ForgeCrawlState,
)
from whygraph.services.git import Repository
from whygraph.portal import db as portal_db
from whygraph.portal import estimate as estimate_mod
from whygraph.portal.app import PortalServer, create_portal_app
from whygraph.portal.estimate import (
    BASELINE_PROFILE,
    CHARS_PER_FILE,
    CHARS_PER_LINE,
    CHARS_PER_TOKEN,
    DESCRIBE_OVERHEAD_TOKENS,
    MODEL_PROFILES,
    OUTPUT_TOKENS_BASE,
    OUTPUT_TOKENS_PER_1K_CHARS,
    RANGE_FACTOR,
    SYNTHESIS_OUTPUT_PER_CHUNK,
    SYNTHESIS_OUTPUT_TOKENS,
    SYNTHESIS_OVERHEAD_TOKENS,
    CommitSize,
    estimate_tokens,
    model_profile,
    render_estimate,
    waiting_commit_sizes,
)
from whygraph.portal import routes as routes_mod
from whygraph.portal import runner as runner_mod
from whygraph.portal.models import Project, ScanRun, UsageEvent, User
from whygraph.portal.prices import BUNDLED_AS_OF
from whygraph.portal.secrets import LLM_API_KEY, put_secret
from whygraph.portal.usage_store import UsageRow
from whygraph.services.codegraph import GUARD_STAMP_RELPATH
from whygraph.services.codegraph.bootstrap import GUARD_VERSION
from whygraph.portal.runner import (
    LOG_TAIL_BYTES,
    MAX_EVENT_LINE,
    TRIGGER_PRECEDENCE,
    ProjectBusy,
    RunnerUnavailable,
    ScanForbidden,
    ScanRunner,
    SourceNotAllowed,
    _event_line,
    _insert_run,
    _Job,
    _Pending,
    _read_frames,
    _recover_queued,
    _update_queued,
    child_env,
    embed_after_scan,
    merge_trigger,
    parse_usage_event,
    redactor,
    resolve_analyze,
    scan_argv,
    scan_flags,
    sweep_token_files,
    write_token_file,
)

FAKE_SCAN = Path(__file__).parent / "fixtures" / "fake_scan.py"
TERMINAL = ("ok", "failed", "interrupted", "cancelled")


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def scanner(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> Iterator[SimpleNamespace]:
    """Point the runner at the fake scanner; ``configure(**opts)`` changes its options."""
    record = env.tmp / "scans.jsonl"
    hold = env.tmp / "hold"

    def configure(**opts: Any) -> None:
        parts = [sys.executable, str(FAKE_SCAN), "--record", str(record)]
        parts += ["--hold", str(hold)]
        for key, value in opts.items():
            flag = f"--{key.replace('_', '-')}"
            parts += [flag] if value is True else [flag, str(value)]
        parts.append("--")  # what follows is the runner's own flags
        monkeypatch.setenv("WHYGRAPH_SCAN_CMD", shlex.join(parts))

    def calls() -> list[dict]:
        if not record.is_file():
            return []
        return [json.loads(line) for line in record.read_text().splitlines()]

    configure()
    ns = SimpleNamespace(record=record, hold=hold, configure=configure, calls=calls)
    yield ns
    hold.unlink(missing_ok=True)


def runner_flags(call: dict) -> list[str]:
    """The part of a recorded argv the runner added (after the ``--`` sentinel)."""
    argv = call["argv"]
    return argv[argv.index("--") + 1 :]


def wait_for(predicate: Callable[[], Any], timeout: float = 20.0) -> Any:
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        time.sleep(0.03)


def runs(client: TestClient, slug: str) -> list[dict]:
    response = client.get(f"/api/projects/{slug}/scans")
    assert response.status_code == 200, response.text
    return response.json()["runs"]


def run_by_id(client: TestClient, slug: str, run_id: int) -> dict:
    return next(r for r in runs(client, slug) if r["id"] == run_id)


def wait_run(client: TestClient, slug: str, run_id: int, timeout: float = 20.0) -> dict:
    return wait_for(
        lambda: (r := run_by_id(client, slug, run_id))["status"] in TERMINAL and r,
        timeout,
    )


def wait_idle(client: TestClient, slug: str) -> list[dict]:
    return wait_for(
        lambda: (
            (rs := runs(client, slug))
            and all(r["status"] in TERMINAL for r in rs)
            and rs
        )
    )


def scan(client: TestClient, slug: str, **body: Any) -> int:
    response = client.post(f"/api/projects/{slug}/scans", json=body or None)
    assert response.status_code == 202, response.text
    return response.json()["run_id"]


OFFLINE_PLATFORM = httpx.MockTransport(
    lambda request: httpx.Response(503, json={"error": "offline", "code": "busy"})
)
"""No test touches the network: a portal's platform client refuses by default.

The lifespan's link-status refresh (M2e) probes every linked project at start,
so a test that inserts a link row before the portal starts would otherwise
reach out. ``tests/test_portal_link.py`` swaps its ``FakePlatform`` in after
setup."""


def client_for(runner: ScanRunner | None = None) -> TestClient:
    app = create_portal_app(port=8765, runner=runner)
    app.state.portal.platform_transport = OFFLINE_PLATFORM
    return TestClient(app, base_url=BASE_URL, headers=CLIENT_HEADER)


@pytest.fixture
def portal(env: SimpleNamespace, scanner: SimpleNamespace) -> Iterator[TestClient]:
    """A portal past setup, with the fake scanner configured."""
    with client_for() as client:
        assert (
            client.post("/api/portal/setup", json={"display_name": "Tess"}).status_code
            == 201
        )
        yield client


def local_project(client: TestClient, env: SimpleNamespace, name: str) -> Path:
    root = make_repo(env.shared, name)
    seed_codegraph(root)
    slug = add_local(client, root)["project"]["slug"]
    assert slug == name
    assert init_project(client, slug)["initialized"] is True
    return root


def legacy_github_project(env: SimpleNamespace, name: str) -> int:
    """A local-mode GitHub clone of an earlier build, initialized; its id."""
    dest = make_repo(env.data / "repos", name)
    seed_codegraph(dest)
    with use_project(manual_ctx(dest, slug=name)):
        ensure_initialized()
    with portal_db.get_session() as session:
        project = Project(
            org_id=builtin_org_id(session),
            slug=name,
            name=name,
            source="github",
            root=f"repos/{name}",
            remote_url=f"https://github.com/acme/{name}",
            initialized_at="2026-10-01T00:00:00+00:00",
        )
        session.add(project)
        session.flush()
        return project.id


def forget_first_scan(slug: str) -> None:
    """Make a project read as never scanned ``ok`` (as if its first scan failed)."""
    with portal_db.get_session() as session:
        project = session.exec(select(Project).where(Project.slug == slug)).one()
        project.last_scan_at = None
        session.add(project)


def commit(root: Path, text: str) -> str:
    (root / "sample.py").write_text(text)
    _git(root, "add", "sample.py")
    _git(root, "commit", "-q", "-m", f"change {text[:10]}")
    return _git(root, "rev-parse", "HEAD").strip()


def first_scan(client: TestClient, slug: str) -> dict:
    """The structure-only first scan the first Initialize queued, ended (so later ones keep their trigger).

    ``init_project`` already waited for it; this asserts it is the project's
    one run and that it ended ``ok`` as an ``initial`` scan.
    """
    (run,) = wait_idle(client, slug)
    assert run["status"] == "ok" and run["trigger"] == "initial", run
    return run


# ---------------------------------------------------------------------------
# Unit: trigger semantics, argv, env, redaction, estimate arithmetic
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("trigger", "analyze", "flags"),
    [
        ("initial", None, ["--skip-analyze", "--find-core"]),
        ("hook", None, ["--skip-analyze", "--no-remote"]),
        ("poll", None, ["--skip-analyze"]),
        ("sync", None, ["--skip-analyze"]),
        ("manual", None, []),
        ("manual", True, []),
        ("manual", False, ["--skip-analyze", "--find-core"]),
        ("describe", None, []),
        ("forge", None, ["--github-only"]),
    ],
)
def test_trigger_to_flags(trigger: str, analyze: bool | None, flags: list[str]) -> None:
    resolved = resolve_analyze(trigger, analyze)
    assert scan_flags(trigger, resolved) == flags
    assert resolved is (flags == [])
    argv = scan_argv(trigger, resolved, {"WHYGRAPH_SCAN_CMD": "scanner --no-codegraph"})
    assert argv == ["scanner", "--no-codegraph", *flags]


@pytest.mark.parametrize(
    ("trigger", "analyze", "source", "scope", "flags"),
    [
        ("describe", True, "local", "core", ["--describe-core"]),
        (
            "describe",
            True,
            "local",
            "core_commits",
            ["--describe-core", "--skip-file-slices"],
        ),
        ("describe", True, "local", None, []),
        ("describe", True, "local", "all", []),
        ("manual", True, "local", None, []),
        # A budget-downgraded Describe core still finds core, never describes.
        ("describe", False, "local", "core", ["--skip-analyze", "--find-core"]),
        (
            "describe",
            False,
            "local",
            "core_commits",
            ["--skip-analyze", "--find-core"],
        ),
        ("describe", False, "local", None, ["--skip-analyze"]),
        ("manual", False, "local", None, ["--skip-analyze", "--find-core"]),
        ("initial", False, "local", None, ["--skip-analyze", "--find-core"]),
        ("poll", False, "local", None, ["--skip-analyze"]),
        ("sync", False, "github", None, ["--skip-analyze"]),
        # The early returns stay first, whatever the scope.
        ("describe", True, "platform", "core", ["--codegraph-only"]),
        ("forge", False, "github", "core", ["--github-only"]),
        ("hook", False, "local", "core", ["--skip-analyze", "--no-remote"]),
    ],
)
def test_scope_to_flags(
    trigger: str, analyze: bool, source: str, scope: str | None, flags: list[str]
) -> None:
    assert scan_flags(trigger, analyze, source, scope) == flags
    argv = scan_argv(
        trigger,
        analyze,
        {"WHYGRAPH_SCAN_CMD": "scanner"},
        source=source,
        scope=scope,
    )
    assert argv == ["scanner", *flags]


def test_default_argv_runs_this_interpreter() -> None:
    argv = scan_argv("hook", False, {})
    assert argv[:4] == [sys.executable, "-P", "-m", "whygraph.scan.child"]
    assert argv[4:] == ["--skip-analyze", "--no-remote"]


def test_trigger_precedence() -> None:
    assert TRIGGER_PRECEDENCE == (
        "forge",
        "hook",
        "poll",
        "reconcile",
        "push",
        "sync",
        "initial",
        "manual",
        "describe",
    )
    assert merge_trigger("hook", "manual") == "manual"
    assert merge_trigger("manual", "hook") == "manual"
    assert merge_trigger("describe", "manual") == "describe"
    assert merge_trigger("poll", "sync") == "sync"
    assert merge_trigger("initial", "sync") == "initial"
    assert merge_trigger("push", "reconcile") == "push"
    assert merge_trigger("reconcile", "poll") == "reconcile"
    assert merge_trigger("push", "sync") == "sync"
    # The lowest: merged with anything, the fuller run's flags win.
    assert merge_trigger("forge", "hook") == "hook"
    assert merge_trigger("reconcile", "forge") == "reconcile"
    assert merge_trigger("forge", "forge") == "forge"


@pytest.mark.parametrize(
    ("trigger", "analyze", "source", "scope", "flags"),
    [
        ("hook", False, "local", None, ["--skip-analyze", "--no-remote"]),
        ("poll", False, "local", None, ["--skip-analyze", "--no-remote"]),
        (
            "initial",
            False,
            "local",
            None,
            ["--skip-analyze", "--find-core", "--no-remote"],
        ),
        ("manual", True, "local", None, ["--no-remote"]),
        ("describe", True, "local", "core", ["--describe-core", "--no-remote"]),
        (
            "describe",
            True,
            "local",
            "core_commits",
            ["--describe-core", "--skip-file-slices", "--no-remote"],
        ),
        ("forge", False, "local", None, ["--github-only"]),
        ("manual", True, "platform", None, ["--codegraph-only"]),
    ],
)
def test_scan_flags_without_a_github_token(
    trigger: str, analyze: bool, source: str, scope: str | None, flags: list[str]
) -> None:
    assert scan_flags(trigger, analyze, source, scope, github_token=False) == flags
    argv = scan_argv(
        trigger,
        analyze,
        {"WHYGRAPH_SCAN_CMD": "scanner"},
        source=source,
        scope=scope,
        github_token=False,
    )
    assert argv == ["scanner", *flags]
    # The default is the unchanged list.
    assert scan_flags(trigger, analyze, source, scope) == scan_flags(
        trigger, analyze, source, scope, github_token=True
    )


def _github_origin(root: Path, url: str) -> None:
    _git(root, "remote", "add", "origin", url)


def _set_forge(portal: TestClient, forge: str, token: str | None = None) -> None:
    body: dict[str, Any] = {"config": {"scan": {"forge": forge}}}
    if token:
        body["secrets"] = {"github_token": token}
    response = portal.put("/api/projects/demo/config", json=body)
    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    ("origin", "forge", "token", "expected"),
    [
        ("https://github.com/acme/demo.git", "auto", None, True),
        ("https://github.com/acme/demo.git", "auto", "ghp_project0123456789", False),
        ("https://github.com/acme/demo.git", "off", None, False),
        ("https://gitlab.com/acme/demo.git", "auto", None, False),
    ],
)
def test_a_local_scan_without_a_token_skips_github(
    portal: TestClient,
    env: SimpleNamespace,
    scanner: SimpleNamespace,
    origin: str,
    forge: str,
    token: str | None,
    expected: bool,
) -> None:
    root = local_project(portal, env, "demo")
    _github_origin(root, origin)
    _set_forge(portal, forge, token)
    first_scan(portal, "demo")
    run = wait_run(portal, "demo", scan(portal, "demo", trigger="manual"))
    flags = runner_flags(scanner.calls()[-1])
    assert ("--no-remote" in flags) is expected
    assert run["summary"].get("github") == ("no_token" if expected else None)


def test_the_github_summary_key_cannot_come_from_the_child(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    local_project(portal, env, "demo")
    first_scan(portal, "demo")
    scanner.configure(result_extra=json.dumps({"github": "no_token"}))
    run = wait_run(portal, "demo", scan(portal, "demo", trigger="hook"))
    assert "github" not in run["summary"]
    assert "github" in runner_mod.PORTAL_SUMMARY_KEYS


def test_a_github_source_project_is_never_a_no_token_job() -> None:
    # The computation is gated on source == "local"; a clone's own token path
    # is unchanged, so the default job has no flag.
    assert _Job(spec=_forge(1)).github_no_token is False


def test_child_env_allowlist_and_injected_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHYGRAPH_DATA", str(tmp_path / "data"))
    portal_env = {
        "PATH": "/bin",
        "HOME": "/home/me",
        "LC_ALL": "C",
        "SSL_CERT_FILE": "/etc/cert.pem",
        "HTTPS_PROXY": "http://proxy:3128",
        "ANTHROPIC_API_KEY": "sk-portal-env",
        "GH_TOKEN": "gh-portal-env",
        "GITHUB_TOKEN": "gh2-portal-env",
        "OPENAI_API_KEY": "sk-openai-env",
    }
    config = Config.from_dict(
        {
            "llm": {
                "model": "anthropic/claude-opus-4-7",
                "anthropic": {"api_key": "sk-proj"},
            },
            "scan": {"forge": "auto", "token": "ghp_project"},
        },
        tmp_path,
    )
    layer = {"scan": {"forge": "auto"}}
    env, secrets = child_env(
        config, layer, source="local", analyze=True, environ=portal_env
    )
    assert env["PATH"] == "/bin" and env["LC_ALL"] == "C"
    assert env["SSL_CERT_FILE"] == "/etc/cert.pem"
    assert env["HTTPS_PROXY"] == "http://proxy:3128"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["PYTHONSAFEPATH"] == "1"  # never import from the checkout
    assert json.loads(env["WHYGRAPH_CONFIG_JSON"]) == layer
    assert env["GH_TOKEN"] == "ghp_project"
    assert env["ANTHROPIC_API_KEY"] == "sk-proj"
    assert "OPENAI_API_KEY" not in env and "GITHUB_TOKEN" not in env
    assert "WHYGRAPH_GIT_TOKEN" not in env
    assert sorted(secrets) == ["ghp_project", "sk-proj"]

    assert "GIT_CONFIG_GLOBAL" not in env and "GIT_CONFIG_NOSYSTEM" not in env
    # The CodeGraph writer-lock directory, in both modes; never the watcher switch.
    lock_dir = str(tmp_path / "data" / "locks" / "codegraph")
    assert env["WHYGRAPH_CODEGRAPH_LOCK_DIR"] == lock_dir
    assert env["WHYGRAPH_SCAN_SOURCE"] == "local"  # scratch builds (plan 65)
    assert "CODEGRAPH_NO_WATCH" not in env and "CODEGRAPH_NO_DAEMON" not in env

    # A GitHub (production) project: no personal access token at all - not
    # for gh, not for git - and git reads no global or system config.
    structure_only, secrets = child_env(
        config,
        layer,
        source="github",
        analyze=False,
        environ={**portal_env, "WHYGRAPH_GITHUB_URL": "http://127.0.0.1:9999"},
    )
    assert "ANTHROPIC_API_KEY" not in structure_only
    assert "GH_TOKEN" not in structure_only
    assert "WHYGRAPH_GIT_TOKEN" not in structure_only
    assert structure_only["GIT_CONFIG_GLOBAL"] == os.devnull
    assert structure_only["GIT_CONFIG_NOSYSTEM"] == "1"
    assert structure_only["WHYGRAPH_GITHUB_URL"] == "http://127.0.0.1:9999"
    assert secrets == []
    no_url, _ = child_env(
        config, layer, source="github", analyze=False, environ=portal_env
    )
    assert "WHYGRAPH_GITHUB_URL" not in no_url
    assert no_url["WHYGRAPH_CODEGRAPH_LOCK_DIR"] == lock_dir
    assert no_url["WHYGRAPH_SCAN_SOURCE"] == "github"
    # Production: the token file's path, never a token value.
    token_file = tmp_path / "runs" / "7.token"
    with_file, secrets = child_env(
        config,
        layer,
        source="github",
        analyze=False,
        environ=portal_env,
        token_file=token_file,
    )
    assert with_file["WHYGRAPH_GITHUB_TOKEN_FILE"] == str(token_file)
    assert "GH_TOKEN" not in with_file and "WHYGRAPH_GIT_TOKEN" not in with_file
    assert secrets == []

    bare, secrets = child_env(
        Config.from_dict({}, tmp_path),
        {},
        source="local",
        analyze=True,
        environ=portal_env,
    )
    assert "GH_TOKEN" not in bare and "ANTHROPIC_API_KEY" not in bare
    assert secrets == []


def test_start_creates_the_codegraph_lock_dir(
    portal: TestClient, env: SimpleNamespace
) -> None:
    lock_dir = env.data / "locks" / "codegraph"
    assert lock_dir.is_dir()
    assert lock_dir.stat().st_mode & 0o777 == 0o700


def test_redactor_replaces_secrets_with_hints() -> None:
    redact = redactor(["ghp_abcdefgh1234", "sk-zzzz9876"])
    out = redact("token ghp_abcdefgh1234 and key sk-zzzz9876 end")
    assert "ghp_abcdefgh1234" not in out and "sk-zzzz9876" not in out
    assert out.count("1234") == 1 and out.count("9876") == 1


def test_redactor_matches_a_partly_masked_token_it_never_injected() -> None:
    """Spike #7: ``gh auth status`` prints most of an installation token."""
    minted = "ghs_1227_eyJhbGciOiJSUzI1NiJ9.eyJpc3MiOiJJdjEifQ.c2lnbmF0dXJl"
    shown = minted[:-14] + "*" * 14
    redact = redactor(["sk-zzzz9876"])
    out = redact(f"Logged in (GH_TOKEN) token: {shown} and sk-zzzz9876")
    assert minted[:16] not in out and "*" * 14 not in out
    assert out == "Logged in (GH_TOKEN) token: ghs_*** and …9876"
    assert redactor([])(json.dumps({"line": shown})) == '{"line": "ghs_***"}'


def test_the_redactor_learns_new_values() -> None:
    redact = redactor(["sk-zzzz9876"])
    first, second = "ghs_" + "a" * 36 + "1111", "ghs_" + "b" * 36 + "2222"
    redact.learn(first)
    redact.learn(second, "")
    out = redact(f"{first} {second} sk-zzzz9876")
    assert out == "…1111 …2222 …9876"


def test_redactor_learn_path_rewrites_on_a_path_boundary_root_first() -> None:
    redact = redactor([])
    redact.learn_path("/data", "<data>")
    redact.learn_path("/data/repos/acme/api", ".")
    text = (
        "cd /data/repos/acme/api && ls /data/repos/acme/api/src "
        "'/data/repos/acme/api' /data/runs/1.log /data/repos/acme/api-v2/x "
        "/data/repos/acme/api"
    )
    assert redact(text) == (
        "cd . && ls ./src '.' <data>/runs/1.log <data>/repos/acme/api-v2/x ."
    )
    assert redact('{"m": "/data/repos/acme/api"}') == '{"m": "."}'
    assert redact("/mnt/data/x") == "/mnt/data/x"


def test_token_file_is_0600_and_never_read_torn(tmp_path: Path) -> None:
    path = tmp_path / "runs" / "3.token"
    path.parent.mkdir()
    values = ["ghs_" + c * 4000 for c in "abcdef"]
    write_token_file(path, values[0])
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.read_text() == values[0]

    stop = threading.Event()
    seen: set[str] = set()

    def reader() -> None:
        while not stop.is_set():
            seen.add(path.read_text())

    thread = threading.Thread(target=reader)
    thread.start()
    try:
        for i in range(300):
            write_token_file(path, values[i % len(values)])
    finally:
        stop.set()
        thread.join()
    assert seen <= set(values) and len(seen) > 1
    assert path.stat().st_mode & 0o777 == 0o600
    assert sorted(p.name for p in path.parent.iterdir()) == ["3.token"]


def test_leftover_token_files_are_swept_at_start(
    env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    runs_dir = env.data / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    for name in ("4.token", "5.token.0a1b2c.tmp", "4.log", "4.jsonl"):
        (runs_dir / name).write_text("x")
    assert sweep_token_files(env.tmp) == 0  # nothing there
    with client_for():
        assert sorted(p.name for p in runs_dir.iterdir()) == ["4.jsonl", "4.log"]


def _describe_call(chars: int) -> tuple[float, float]:
    """One describe call's (input, output) tokens, from the constants."""
    return (
        chars / CHARS_PER_TOKEN + DESCRIBE_OVERHEAD_TOKENS,
        OUTPUT_TOKENS_BASE + chars * OUTPUT_TOKENS_PER_1K_CHARS / 1_000,
    )


def test_estimate_arithmetic() -> None:
    sizes = [
        CommitSize(1, (15,)),  # small single file
        CommitSize(1, (5_000,)),  # one file over the cap: one truncated call
        CommitSize(3, (800, 800, 800)),  # 3 chunks + synthesis
        CommitSize(2, (10, 10)),  # small multi
        CommitSize(50, (100,) * 50),  # bulk stub
    ]
    result = estimate_tokens(sizes, max_diff_chars=50_000, large_commit_file_count=30)
    assert result.commits == 4
    assert result.large_commits == 1
    assert result.synthesis_calls == 1
    assert result.calls == 1 + 1 + (3 + 1) + 1
    # Pin the constants too, so a silent change shows up here (and in
    # test_estimate_contains_a_measured_run, which they were calibrated on).
    assert (CHARS_PER_FILE, CHARS_PER_LINE, CHARS_PER_TOKEN) == (900, 40, 2.31)
    assert (DESCRIBE_OVERHEAD_TOKENS, SYNTHESIS_OVERHEAD_TOKENS) == (500, 150)
    assert (OUTPUT_TOKENS_BASE, OUTPUT_TOKENS_PER_1K_CHARS) == (400, 23.4)
    assert (SYNTHESIS_OUTPUT_TOKENS, SYNTHESIS_OUTPUT_PER_CHUNK) == (500, 840)
    chunk = 900 + 800 * 40  # 32,900 chars: two never fit in one 50,000 chunk
    calls = [
        _describe_call(900 + 15 * 40),
        _describe_call(50_000),  # 200,900 chars, truncated
        *[_describe_call(chunk)] * 3,
        _describe_call(2 * (900 + 10 * 40)),
    ]
    synthesis = (150 + 3 * _describe_call(chunk)[1], 500 + 3 * 840)
    expected_in = sum(c[0] for c in calls) + synthesis[0]
    expected_out = sum(c[1] for c in calls) + synthesis[1]
    assert result.input_tokens == round(expected_in) == 72_807
    assert result.output_tokens == round(expected_out) == 8_996

    priced = render_estimate(result, provider="anthropic", model="claude-opus-4-7")
    usd = (72_807 * 5.0 + 8_996 * 25.0) / 1_000_000
    assert priced["cost"]["usd"] == round(usd, 4)
    assert priced["cost"]["low"] == round(usd * 0.5, 4)
    assert priced["cost"]["high"] == round(usd * 1.5, 4)
    assert priced["cost"]["prices_as_of"] == BUNDLED_AS_OF
    assert priced["tokens"]["input_range"] == {"low": 36403.5, "high": 109210.5}
    assert priced["upper_bound"] is True
    unpriced = render_estimate(result, provider="ollama", model="llama3")
    assert unpriced["cost"] is None and unpriced["tokens"]["input"] == 72_807

    # A measured model scales the same calls by its profile.
    haiku = estimate_tokens(
        sizes,
        max_diff_chars=50_000,
        large_commit_file_count=30,
        profile=model_profile("claude-haiku-4-5"),
    )
    assert haiku.calls == result.calls
    # Synthesis reads the chunks' (scaled) output, so input is not just 0.78x.
    assert haiku.input_tokens == 55_175
    assert haiku.output_tokens == round(0.32 * expected_out) == 2_879


def test_estimate_packs_files_like_the_splitter() -> None:
    """Files fill a chunk in order until the next one would overflow it."""
    # 24,900 chars each: the first two share a 49,800-char chunk.
    result = estimate_tokens(
        [CommitSize(3, (600, 600, 600))],
        max_diff_chars=50_000,
        large_commit_file_count=30,
    )
    assert (result.calls, result.synthesis_calls) == (3, 1)
    two, one = _describe_call(49_800), _describe_call(24_900)
    expected_in = two[0] + one[0] + 150 + two[1] + one[1]
    assert result.input_tokens == round(expected_in)


def test_estimate_contains_a_measured_run() -> None:
    """The estimate's range holds the usage of a real Describe-now run (#86)."""
    run = json.loads(
        (Path(__file__).parent / "fixtures" / "estimate_calibration.json").read_text()
    )
    result = estimate_tokens(
        [CommitSize(files, tuple(lines)) for files, lines in run["commits"]],
        max_diff_chars=50_000,
        large_commit_file_count=30,
    )
    assert result.large_commits == 2  # merges over 30 files, now stubbed
    price = run["price_per_mtok"]

    def usd(input_tokens: int, output_tokens: int) -> float:
        return (input_tokens * price["input"] + output_tokens * price["output"]) / 1e6

    estimated = usd(result.input_tokens, result.output_tokens)
    low, high = estimated * (1 - RANGE_FACTOR), estimated * (1 + RANGE_FACTOR)
    for measured in (run["measured"], run["measured_without_large_merges"]):
        assert low <= usd(measured["input_tokens"], measured["output_tokens"]) <= high
    # Tighter than the displayed range: the constants were fitted on this run
    # and a Biome sample, so cost, input and calls stay within 5 %. Output
    # alone differs by repository (-13 % here, +14 % on Biome).
    like = run["measured_without_large_merges"]
    for key, tolerance in (("input_tokens", 0.05), ("calls", 0.05)):
        assert abs(getattr(result, key) / like[key] - 1) < tolerance, key
    assert abs(result.output_tokens / like["output_tokens"] - 1) < 0.15
    measured = usd(like["input_tokens"], like["output_tokens"])
    assert abs(estimated / measured - 1) < 0.05


@pytest.mark.parametrize(
    ("model", "price"),
    [
        ("claude-sonnet-5-5", (2, 10)),
        ("claude-haiku-4-5", (1, 5)),
        ("claude-opus-4-7", (5, 25)),
    ],
)
def test_estimate_matches_each_measured_model(model: str, price: tuple) -> None:
    """Each profiled model's estimate is within 5 % of its measured Biome sample."""
    sample = json.loads(
        (
            Path(__file__).parent / "fixtures" / "estimate_calibration_biome.json"
        ).read_text()
    )
    commits = [c for c in sample["commits"] if model in c["calls"]]
    result = estimate_tokens(
        [CommitSize(c["files_changed"], tuple(c["file_lines"])) for c in commits],
        max_diff_chars=50_000,
        large_commit_file_count=30,
        profile=model_profile(model),
    )
    calls = [call for c in commits for call in c["calls"][model]]
    measured_in = sum(call[0] for call in calls)
    measured_out = sum(call[1] for call in calls)

    def usd(input_tokens: float, output_tokens: float) -> float:
        return (input_tokens * price[0] + output_tokens * price[1]) / 1e6

    assert abs(result.calls / len(calls) - 1) < 0.1
    assert abs(result.input_tokens / measured_in - 1) < 0.05
    estimated = usd(result.input_tokens, result.output_tokens)
    assert abs(estimated / usd(measured_in, measured_out) - 1) < 0.05


def test_model_profile_lookup() -> None:
    assert model_profile("claude-haiku-4-5") == MODEL_PROFILES["claude-haiku-4-5"]
    # OpenRouter writes the vendor in front of the same model id.
    assert (
        model_profile("anthropic/claude-opus-4-7") == MODEL_PROFILES["claude-opus-4-7"]
    )
    assert model_profile("gpt-4o") is BASELINE_PROFILE  # not measured yet
    assert model_profile(None) is BASELINE_PROFILE


# ---------------------------------------------------------------------------
# Runner through the portal app
# ---------------------------------------------------------------------------


def test_read_frames_skips_a_line_longer_than_a_chunk(tmp_path: Path) -> None:
    """Fix pass 2: a > 256 KiB line used to stall the stream forever."""
    path = tmp_path / "run.jsonl"
    big = json.dumps(
        {"type": "result", "crawlers": [{"name": "git", "error": "x" * 300_000}]}
    )
    start = json.dumps(
        {
            "type": "start",
            "phase_total": 3,
            "phases": ["Structural crawl", "Author identity", "Plans"],
        }
    )
    phase = json.dumps({"type": "phase", "phase": 2})
    path.write_text(f"{start}\n{big}\n{phase}\n")

    seen: list[dict] = []
    pos = 0
    for _ in range(4):
        frames, pos = _read_frames(path, pos)
        seen += [json.loads(f.split("data: ", 1)[1]) for f in frames]
    assert [f["type"] for f in seen] == ["start", "oversized", "phase"]
    assert seen[1]["bytes"] == len(big)
    assert pos == path.stat().st_size


def test_read_frames_waits_for_an_incomplete_long_line(tmp_path: Path) -> None:
    path = tmp_path / "run.jsonl"
    path.write_bytes(b"x" * 300_000)  # still being written: no newline yet
    assert _read_frames(path, 0) == ([], 0)


def test_oversized_child_lines_are_written_as_a_placeholder() -> None:
    text = json.dumps({"type": "result", "error": "x" * MAX_EVENT_LINE})
    line = _event_line(text, json.loads(text))
    assert len(line) < 200 and line.endswith(b"\n")
    assert json.loads(line) == {
        "type": "oversized",
        "original_type": "result",
        "bytes": len(text),
    }
    small = json.dumps({"type": "phase", "phase": 1})
    assert _event_line(small, json.loads(small)) == small.encode() + b"\n"


def test_first_scan_is_initial_and_argv_per_trigger(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    root = make_repo(env.shared, "demo")
    seed_codegraph(root)
    add_local(portal, root)
    head = _git(root, "rev-parse", "HEAD").strip()

    # The first Initialize queues the first scan; whatever asks before it
    # ended ok, a scan records `initial` and spends nothing.
    scanner.hold.touch()
    init = portal.post("/api/projects/demo/init", json={"agents": []})
    assert init.status_code == 200, init.text
    first = init.json()["initial_run_id"]
    wait_for(scanner.calls)
    run_id = scan(portal, "demo", trigger="describe")
    scanner.hold.unlink()
    for rid in (first, run_id):
        run = wait_run(portal, "demo", rid)
        assert (run["status"], run["trigger"], run["analyze"]) == (
            "ok",
            "initial",
            False,
        )
        assert run["summary"]["exit_code"] == 0
    with portal_db.get_session() as session:
        project = session.exec(select(Project).where(Project.slug == "demo")).one()
        assert project.last_scanned_head == head and project.last_scan_at

    for body, trigger, flags in [
        ({"trigger": "hook"}, "hook", ["--skip-analyze", "--no-remote"]),
        ({}, "manual", []),
        ({"trigger": "manual", "analyze": False}, "manual", ["--skip-analyze"]),
        ({"trigger": "describe"}, "describe", []),
    ]:
        run = wait_run(portal, "demo", scan(portal, "demo", **body))
        assert (run["status"], run["trigger"]) == ("ok", trigger)
        by = run["requested_by"]
        assert (by["label"] if by else None) == (None if trigger == "hook" else "Tess")
    calls = scanner.calls()
    assert [runner_flags(c) for c in calls] == [
        list(flags)
        for flags in (
            ["--skip-analyze", "--find-core"],
            ["--skip-analyze", "--find-core"],
            ["--skip-analyze", "--no-remote"],
            [],
            ["--skip-analyze", "--find-core"],
            [],
        )
    ]
    assert all(Path(c["cwd"]) == root for c in calls)


def _init(client: TestClient, slug: str, **body: Any) -> dict:
    response = client.post(f"/api/projects/{slug}/init", json={"agents": [], **body})
    assert response.status_code == 200, response.text
    return response.json()


def test_the_first_initialize_queues_the_first_scan_once(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    """M2f-3 R2 / decision 0.3 #9: only the call that sets initialized_at queues it."""
    root = make_repo(env.shared, "demo")
    seed_codegraph(root)
    (root / ".mcp.json").write_text('{"mcpServers": {"other": {"command": "x"}}}\n')
    _git(root, "add", ".mcp.json")
    _git(root, "commit", "-q", "-m", "mcp")
    add_local(portal, root)

    assert _init(portal, "demo", dry_run=True)["initial_run_id"] is None
    pending = _init(portal, "demo", agents=["claude"])
    assert pending["needs_confirmation"] == [".mcp.json"]
    assert (pending["initialized"], pending["initial_run_id"]) == (False, None)
    assert runs(portal, "demo") == []

    done = _init(portal, "demo", agents=["claude"], confirm_tracked=[".mcp.json"])
    assert done["initialized"] is True and "scan_error" not in done
    run = wait_run(portal, "demo", done["initial_run_id"])
    assert (run["status"], run["trigger"], run["analyze"]) == ("ok", "initial", False)
    assert run["requested_by"]["label"] == "Tess"

    # "Update agent files" (settings mode) and later previews queue nothing.
    again = _init(
        portal, "demo", agents=["claude"], force=True, confirm_tracked=[".mcp.json"]
    )
    assert again["initial_run_id"] is None
    assert _init(portal, "demo", dry_run=True)["initial_run_id"] is None
    assert [r["id"] for r in runs(portal, "demo")] == [run["id"]]
    assert len(scanner.calls()) == 1


def test_a_refused_first_scan_never_fails_the_initialize(
    portal: TestClient,
    env: SimpleNamespace,
    scanner: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def refuse(*args: Any, **kwargs: Any) -> int:
        raise RunnerUnavailable("the scan runner is not running")

    monkeypatch.setattr(portal.app.state.portal.runner, "request_scan", refuse)
    root = make_repo(env.shared, "demo")
    seed_codegraph(root)
    add_local(portal, root)
    done = _init(portal, "demo")
    assert done["initialized"] is True
    assert (done["initial_run_id"], done["scan_error"]) == (None, "runner_unavailable")
    assert runs(portal, "demo") == []
    assert portal.get("/api/projects/demo").json()["initialized"] is True


def test_hook_scans_are_refused_outside_local_mode(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    local_project(portal, env, "demo")
    portal.app.state.portal.mode = "production"
    response = portal.post("/api/projects/demo/scans", json={"trigger": "hook"})
    assert response.status_code == 403
    assert response.json() == {
        "error": "hook scans exist only in local mode",
        "code": "hook_local_only",
    }
    # (and production holds no local folder at all: the source policy)
    manual = portal.post("/api/projects/demo/scans", json={"trigger": "manual"})
    assert manual.status_code == 409 and manual.json()["code"] == "source_not_allowed"
    assert len(scanner.calls()) == 1  # only the first Initialize's scan
    portal.app.state.portal.mode = "local"
    first_scan(portal, "demo")
    run = wait_run(portal, "demo", scan(portal, "demo", trigger="hook"))
    assert run["trigger"] == "hook"


def test_single_flight_and_union_coalescing(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    local_project(portal, env, "demo")
    first_scan(portal, "demo")
    scanner.hold.touch()
    running = scan(portal, "demo", trigger="hook")
    wait_for(lambda: len(scanner.calls()) == 2)  # the held child is up
    assert run_by_id(portal, "demo", running)["status"] == "running"

    pending = scan(portal, "demo", trigger="hook")
    assert pending != running
    assert scan(portal, "demo", trigger="manual") == pending  # coalesced: same run id
    assert scan(portal, "demo", trigger="hook") == pending
    queued = run_by_id(portal, "demo", pending)
    assert (queued["status"], queued["trigger"], queued["analyze"]) == (
        "queued",
        "manual",
        True,
    )
    assert queued["requested_by"]["label"] == "Tess"  # first explicit requester kept
    assert len(scanner.calls()) == 2  # single-flight: only the held run started

    scanner.hold.unlink()
    assert wait_run(portal, "demo", pending)["status"] == "ok"
    calls = scanner.calls()
    assert len(calls) == 3  # the burst became exactly one follow-up
    assert runner_flags(calls[1]) == ["--skip-analyze", "--no-remote"]
    assert runner_flags(calls[2]) == []  # the merged run analyzes and is remote


def test_global_cap_of_two(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    for name in ("a1", "a2", "a3"):
        local_project(portal, env, name)
    base = len(scanner.calls())  # each Initialize's first scan
    scanner.hold.touch()
    ids = {name: scan(portal, name) for name in ("a1", "a2", "a3")}
    wait_for(lambda: len(scanner.calls()) == base + 2)
    time.sleep(0.3)
    statuses = sorted(run_by_id(portal, n, i)["status"] for n, i in ids.items())
    assert statuses == ["queued", "running", "running"]
    assert len(scanner.calls()) == base + 2
    scanner.hold.unlink()
    for name, run_id in ids.items():
        assert wait_run(portal, name, run_id)["status"] == "ok"
    assert len(scanner.calls()) == base + 3


def test_failed_scan_and_stderr_flood(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    local_project(portal, env, "demo")
    scanner.configure(stderr_bytes=3_000_000)
    run = wait_run(portal, "demo", scan(portal, "demo"))
    assert run["status"] == "ok"  # the drained pipe never blocks the child
    log = env.data / "runs" / f"{run['id']}.log"
    assert log.stat().st_size > 3_000_000

    scanner.configure(exit=1)
    run = wait_run(portal, "demo", scan(portal, "demo"))
    assert run["status"] == "failed" and run["summary"]["exit_code"] == 1
    assert run["summary"]["status"] == "failed"  # the child's result event


def test_child_env_passes_allowlist_not_portal_credentials(
    portal: TestClient,
    env: SimpleNamespace,
    scanner: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", "/etc/ssl/cert.pem")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-portal-env")
    monkeypatch.setenv("GH_TOKEN", "ghp_portal_env")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_portal_env2")
    # The portal's own database settings (the URL is set by `env`); the
    # password file must hold the real password, the portal reads it too.
    password = env.tmp / "postgres.password"
    password.write_text(make_url(os.environ["WHYGRAPH_DATABASE_URL"]).password or "")
    monkeypatch.setenv("WHYGRAPH_DATABASE_PASSWORD_FILE", str(password))
    local_project(portal, env, "demo")
    first_scan(portal, "demo")
    wait_run(portal, "demo", scan(portal, "demo", trigger="manual"))
    for call in scanner.calls():
        child = call["env"]
        assert child["SSL_CERT_FILE"] == "/etc/ssl/cert.pem"
        assert child["HTTPS_PROXY"] == "http://proxy.example:3128"
        assert child["GIT_TERMINAL_PROMPT"] == "0"
        assert "WHYGRAPH_CONFIG_JSON" in child
        assert not any(k.endswith("_API_KEY") for k in child)
        assert "GH_TOKEN" not in child and "GITHUB_TOKEN" not in child
        assert "WHYGRAPH_DATABASE_URL" not in child
        assert "WHYGRAPH_DATABASE_PASSWORD_FILE" not in child
        config = json.loads(child["WHYGRAPH_CONFIG_JSON"])
        assert config["whygraph_db"] == str(history_db("demo"))


def test_injected_secrets_never_reach_run_files(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    local_project(portal, env, "demo")
    gh_token = "ghp_SECRETtoken000abcd"
    llm_key = "sk-ant-SECRETkey000wxyz"
    response = portal.put(
        "/api/projects/demo/config",
        json={
            "config": {
                "scan": {"forge": "auto"},
                "llm": {"model": "anthropic/claude-opus-4-7"},
            },
            "secrets": {"github_token": gh_token, "llm": {"anthropic": llm_key}},
        },
    )
    assert response.status_code == 200, response.text
    first_scan(portal, "demo")

    scanner.configure(echo_env="GH_TOKEN")
    gh_run = wait_run(portal, "demo", scan(portal, "demo", trigger="hook"))
    scanner.configure(echo_env="ANTHROPIC_API_KEY")
    key_run = wait_run(portal, "demo", scan(portal, "demo", trigger="manual"))

    calls = scanner.calls()
    assert calls[1]["env"]["GH_TOKEN"] == gh_token  # it really was injected
    assert "ANTHROPIC_API_KEY" not in calls[1]["env"]  # structure-only: no LLM key
    assert calls[2]["env"]["ANTHROPIC_API_KEY"] == llm_key
    for run, secret in ((gh_run, gh_token), (key_run, llm_key)):
        jsonl = (env.data / "runs" / f"{run['id']}.jsonl").read_text()
        log = (env.data / "runs" / f"{run['id']}.log").read_text()
        for text in (jsonl, log):
            assert secret not in text
            assert f"value=…{secret[-4:]}" in text
        for line in jsonl.splitlines():
            json.loads(line)  # the jsonl stays pure JSON lines


def test_a_partly_masked_token_never_reaches_run_files(
    portal: TestClient,
    env: SimpleNamespace,
    scanner: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pattern catches what exact-value redaction cannot (spike #7)."""
    local_project(portal, env, "demo")
    first_scan(portal, "demo")
    minted = "ghs_1227_eyJhbGciOiJSUzI1NiJ9.eyJpc3MiOiJJdjEifQ.c2lnbmF0dXJl"
    # LC_* passes the allowlist, so the child sees (and prints) it.
    monkeypatch.setenv("LC_WHYGRAPH_PROBE", minted[:-14] + "*" * 14)
    scanner.configure(echo_env="LC_WHYGRAPH_PROBE")
    run = wait_run(portal, "demo", scan(portal, "demo", trigger="hook"))
    jsonl = (env.data / "runs" / f"{run['id']}.jsonl").read_text()
    log = (env.data / "runs" / f"{run['id']}.log").read_text()
    for text in (jsonl, log):
        assert minted[:16] not in text and "**********" not in text
        assert "value=ghs_***" in text
    for line in jsonl.splitlines():
        json.loads(line)


def test_events_sse_replays_then_follows(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    local_project(portal, env, "demo")
    scanner.hold.touch()
    run_id = scan(portal, "demo")
    wait_for(lambda: len(scanner.calls()) == 2)  # after the first Initialize's
    wait_for(lambda: (env.data / "runs" / f"{run_id}.jsonl").stat().st_size > 0)
    threading.Timer(0.5, scanner.hold.unlink).start()

    response = portal.get(f"/api/projects/demo/scans/{run_id}/events")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-accel-buffering"] == "no"
    frames = _frames(response.text)
    data = [f for f in frames if f.get("event") is None]
    assert [json.loads(f["data"])["type"] for f in data] == [
        "start",
        "phase",
        "phase",
        "phase",
        "result",
    ]
    offsets = [int(f["id"]) for f in data]
    assert offsets == sorted(offsets) and len(set(offsets)) == len(offsets)
    end = frames[-1]
    assert end["event"] == "end"
    assert json.loads(end["data"])["status"] == "ok"

    # Resume after the second frame: only the rest is replayed.
    resumed = portal.get(
        f"/api/projects/demo/scans/{run_id}/events",
        headers={"Last-Event-ID": str(offsets[1])},
    )
    rest = [json.loads(f["data"])["type"] for f in _frames(resumed.text) if "id" in f]
    assert rest == ["phase", "phase", "result", "end"]
    assert portal.get("/api/projects/demo/scans/999/events").status_code == 404


async def _raw_get(app: Any, path: str, headers: list[tuple[bytes, bytes]]) -> dict:
    """One GET straight through the ASGI app, with header bytes as given.

    The TestClient re-encodes header values as UTF-8, so a raw latin-1
    byte (what a real client can send) only arrives this way.
    """
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"127.0.0.1:8765"), (b"x-whygraph-client", b"1")]
        + headers,
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8765),
    }
    sent: list[dict] = []
    requested = False

    async def receive() -> dict:
        nonlocal requested
        if requested:  # the stream's disconnect listener: never disconnects
            await anyio.sleep_forever()
        requested = True
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict) -> None:
        sent.append(message)

    await app(scope, receive, send)
    body = b"".join(
        m.get("body", b"") for m in sent if m["type"] == "http.response.body"
    )
    return {"status": sent[0]["status"], "text": body.decode()}


@pytest.mark.parametrize("last_event_id", [b"\xb2", b"1\xb9", b"-5", b"abc"])
def test_a_malformed_last_event_id_replays_from_the_start(
    portal: TestClient,
    env: SimpleNamespace,
    scanner: SimpleNamespace,
    last_event_id: bytes,
) -> None:
    """Fix pass 2: ``"²".isdigit()`` is true and ``int("²")`` raised a 500."""
    local_project(portal, env, "demo")
    run_id = scan(portal, "demo")
    wait_run(portal, "demo", run_id)
    assert portal.portal is not None
    response = portal.portal.call(
        _raw_get,
        portal.app,
        f"/api/projects/demo/scans/{run_id}/events",
        [(b"last-event-id", last_event_id)],
    )
    assert response["status"] == 200
    types = [
        json.loads(f["data"])["type"] for f in _frames(response["text"]) if "id" in f
    ]
    assert types[0] == "start" and types[-1] == "end"


def _frames(text: str) -> list[dict]:
    frames = []
    for block in text.split("\n\n"):
        fields: dict = {}
        for line in block.splitlines():
            if line.startswith(":"):
                continue
            key, _, value = line.partition(": ")
            fields[key] = value
        if fields:
            frames.append(fields)
    return frames


def test_restart_interrupts_running_and_requeues_queued(
    env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    with client_for() as client:
        client.post("/api/portal/setup", json={"display_name": "Tess"})
        local_project(client, env, "demo")
        local_project(client, env, "gone")
    with portal_db.get_session() as session:
        demo = session.exec(select(Project).where(Project.slug == "demo")).one()
        gone = session.exec(select(Project).where(Project.slug == "gone")).one()
        gone.root = str(env.tmp / "unmounted")
        session.add(gone)
        stale = ScanRun(project_id=demo.id, trigger="manual", status="running")
        waiting = ScanRun(
            project_id=demo.id, trigger="hook", status="queued", analyze=False
        )
        orphan = ScanRun(
            project_id=gone.id, trigger="hook", status="queued", analyze=False
        )
        # A second queued row for the same project folds into the first.
        extra = ScanRun(
            project_id=demo.id, trigger="manual", status="queued", analyze=True
        )
        session.add_all([stale, waiting, orphan, extra])
        session.flush()
        for row in (waiting, orphan, extra):
            row.events_path, row.log_path = f"runs/{row.id}.jsonl", f"runs/{row.id}.log"
        ids = (stale.id, waiting.id, orphan.id, extra.id)

    with client_for() as client:
        assert run_by_id(client, "demo", ids[0])["status"] == "interrupted"
        requeued = wait_run(client, "demo", ids[1])
        assert requeued["status"] == "ok"
        assert (requeued["trigger"], requeued["analyze"]) == ("manual", True)
        merged = run_by_id(client, "demo", ids[3])
        assert merged["status"] == "cancelled"
        assert merged["summary"] == {"merged_into": ids[1]}
        with portal_db.get_session() as session:
            assert session.get(ScanRun, ids[2]).status == "cancelled"
    # After the two Initializes' first scans, only the requeued run.
    assert [runner_flags(c) for c in scanner.calls()][2:] == [[]]


def test_recover_queued_reads_the_persisted_scan_flag(
    env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    with client_for() as client:
        client.post("/api/portal/setup", json={"display_name": "Tess"})
        local_project(client, env, "demo")
    with portal_db.get_session() as session:
        demo_id = session.exec(select(Project).where(Project.slug == "demo")).one().id
    run_id = _insert_run(demo_id, "sync", "initial", False, None)
    _update_queued(
        _Pending(
            run_id=run_id,
            project_id=demo_id,
            kind="sync",
            trigger="initial",
            analyze=False,
            requested_by=None,
            scan_requested=True,
        )
    )
    (spec,) = _recover_queued()
    assert spec.scan_requested is True
    with portal_db.get_session() as session:
        assert json.loads(session.get(ScanRun, run_id).summary) == {
            "scan_requested": True
        }


def test_recover_queued_keeps_a_production_import_and_cancels_the_rest(
    env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    """M2f-3 section 4.8: a queued import survives a restart (no root, not initialized)."""
    with client_for() as client:
        client.post("/api/portal/setup", json={"display_name": "Tess"})
    with portal_db.get_session() as session:
        org = builtin_org_id(session)
        importing = Project(
            org_id=org,
            slug="api",
            name="api",
            source="github",
            root="repos/acme/api",  # not cloned yet
            github_repo_id=1,
            github_installation_id=7,
        )
        local = Project(
            org_id=org,
            slug="half",
            name="half",
            source="local",
            root=str(make_repo(env.shared, "half")),  # never initialized
        )
        session.add_all([importing, local])
        session.flush()
        ids = (importing.id, local.id, org)
    import_run = _insert_run(ids[0], "sync", "initial", False, None)
    local_run = _insert_run(ids[1], "scan", "manual", False, None)
    (spec,) = _recover_queued(production=True)
    assert (spec.run_id, spec.importing, spec.org_id) == (import_run, True, ids[2])
    with portal_db.get_session() as session:
        assert session.get(ScanRun, import_run).status == "queued"
        assert session.get(ScanRun, local_run).status == "cancelled"
    # A local portal (or a portal without the GitHub source) keeps none.
    assert _recover_queued() == []
    with portal_db.get_session() as session:
        assert session.get(ScanRun, import_run).status == "cancelled"


class _Tasks:
    """A task group stand-in that records what ``_dispatch`` starts."""

    def __init__(self) -> None:
        self.started: list[int] = []

    def start_soon(self, fn, job) -> None:  # noqa: ANN001
        self.started.append(job.spec.run_id)


def _spec(run_id: int, org_id: int, *, importing: bool) -> _Pending:
    return _Pending(
        run_id=run_id,
        project_id=run_id,
        kind="sync",
        trigger="initial",
        analyze=False,
        requested_by=None,
        scan_requested=True,
        org_id=org_id,
        importing=importing,
    )


def test_dispatch_runs_one_import_per_org_at_a_time() -> None:
    """M2f-3 decision 0.3 #41: an org's imports clone one by one, others go on."""
    runner = ScanRunner(max_concurrent=3)
    tasks = _Tasks()
    runner._tg = tasks
    runner._running[1] = _Job(spec=_spec(1, 10, importing=True))
    for spec in (
        _spec(2, 10, importing=True),  # org 10 is already cloning: waits
        _spec(3, 20, importing=True),  # another org's import
        _spec(4, 10, importing=False),  # org 10's ordinary sync
    ):
        runner._pending[spec.project_id] = spec
    runner._dispatch()
    assert tasks.started == [3, 4]
    assert set(runner._pending) == {2}
    # Once org 10's clone ended, its next import starts.
    del runner._running[1]
    runner._dispatch()
    assert tasks.started == [3, 4, 2] and runner._pending == {}


class _WakeTasks(_Tasks):
    """Also records the debounce's wake-ups (``start_soon(fn, when)``)."""

    def __init__(self) -> None:
        super().__init__()
        self.wakes: list[float] = []

    def start_soon(self, fn, arg) -> None:  # noqa: ANN001
        if isinstance(arg, float):
            self.wakes.append(arg)
        else:
            super().start_soon(fn, arg)


def _forge(run_id: int) -> _Pending:
    return _Pending(
        run_id=run_id,
        project_id=7,
        kind="sync",
        trigger="forge",
        analyze=False,
        requested_by=None,
        scan_requested=True,
    )


def test_a_forge_run_waits_out_the_debounce_after_the_last_one_started() -> None:
    runner = ScanRunner()
    tasks = _WakeTasks()
    runner._tg = tasks
    runner.forge_debounce = 300.0

    first = _forge(1)
    runner._debounce(first)  # no earlier forge run: not held
    assert first.not_before is None and tasks.wakes == []
    runner._pending[7] = first
    runner._dispatch()
    assert tasks.started == [1]
    started = runner._forge_started[7]

    del runner._running[7]
    second = _forge(2)
    runner._debounce(second)
    assert second.not_before == started + 300.0
    assert tasks.wakes == [second.not_before]  # one wake-up at the window's end
    runner._pending[7] = second
    runner._dispatch()
    assert tasks.started == [1] and runner._pending == {7: second}

    # A later forge request coalesces into the held run and stays held ...
    second.merge(
        kind="sync",
        trigger="forge",
        analyze=False,
        requested_by=None,
        scan_requested=True,
    )
    assert second.not_before is not None
    # ... and once the window has passed, the wake-up's dispatch starts it.
    second.not_before = time.monotonic() - 1
    runner._dispatch()
    assert tasks.started == [1, 2] and runner._pending == {}


def test_a_fuller_request_lifts_the_forge_debounce() -> None:
    runner = ScanRunner()
    tasks = _WakeTasks()
    runner._tg = tasks
    runner._forge_started[7] = before = time.monotonic()
    held = _forge(3)
    runner._debounce(held)
    assert held.not_before is not None
    held.merge(
        kind="sync",
        trigger="push",
        analyze=False,
        requested_by=None,
        scan_requested=False,
    )
    assert (held.trigger, held.not_before, held.scan_requested) == ("push", None, True)
    runner._pending[7] = held
    runner._dispatch()
    assert tasks.started == [3]
    # A push run is not a forge-only run: the window is not restarted.
    assert runner._forge_started[7] == before
    assert scan_flags(held.trigger, held.analyze, "github") == ["--skip-analyze"]


def test_delete_refuses_while_a_scan_request_is_in_flight(
    portal: TestClient,
    env: SimpleNamespace,
    scanner: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fix pass 2: ``is_busy`` alone raced a request that had no row yet."""
    local_project(portal, env, "demo")
    entered, release = threading.Event(), threading.Event()
    real = runner_mod._has_ok_scan

    def _slow_has_ok_scan(project_id: int) -> bool:
        entered.set()
        release.wait(10)
        return real(project_id)

    monkeypatch.setattr(runner_mod, "_has_ok_scan", _slow_has_ok_scan)
    posted: list[httpx.Response] = []
    poster = threading.Thread(
        target=lambda: posted.append(portal.post("/api/projects/demo/scans"))
    )
    poster.start()
    assert entered.wait(5)
    refused = portal.delete("/api/projects/demo")
    release.set()
    poster.join(10)
    assert refused.status_code == 409, refused.text
    assert posted[0].status_code == 202
    wait_idle(portal, "demo")
    assert portal.get("/api/projects/demo").status_code == 200


def test_scan_request_refused_while_a_removal_runs(
    portal: TestClient,
    env: SimpleNamespace,
    scanner: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local_project(portal, env, "demo")
    entered, release = threading.Event(), threading.Event()
    real = routes_mod.sync_hooks

    def _slow_sync_hooks(root: Path, names):  # noqa: ANN001
        entered.set()
        release.wait(10)
        return real(root, names)

    monkeypatch.setattr(routes_mod, "sync_hooks", _slow_sync_hooks)
    deleted: list[httpx.Response] = []
    deleter = threading.Thread(
        target=lambda: deleted.append(portal.delete("/api/projects/demo"))
    )
    deleter.start()
    assert entered.wait(5)
    refused = portal.post("/api/projects/demo/scans")
    release.set()
    deleter.join(10)
    assert refused.status_code == 409, refused.text
    assert "being removed" in refused.json()["error"]
    assert deleted[0].status_code == 200, deleted[0].text
    assert len(scanner.calls()) == 1  # only the first Initialize's scan
    with portal_db.get_session() as session:
        assert session.exec(select(ScanRun)).all() == []  # gone with the project


def test_removing_a_project_deletes_its_run_files(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    """``runs/<id>.jsonl``, ``.log`` and ``.token`` go with the row (M2d-2 section 0.2 #17)."""
    local_project(portal, env, "demo")
    local_project(portal, env, "other")
    run_id = scan(portal, "demo")
    other_id = scan(portal, "other")
    wait_idle(portal, "demo")
    wait_idle(portal, "other")
    runs_dir = env.data / "runs"
    (runs_dir / f"{run_id}.token").write_text("left over")
    mine = [runs_dir / f"{run_id}{ext}" for ext in (".jsonl", ".log", ".token")]
    others = [runs_dir / f"{other_id}{ext}" for ext in (".jsonl", ".log")]
    assert all(p.is_file() for p in mine + others)

    response = portal.delete("/api/projects/demo")
    assert response.status_code == 200, response.text
    assert not any(p.exists() for p in mine)
    assert all(p.is_file() for p in others)


def test_run_files_outside_the_runs_dir_are_never_deleted(
    env: SimpleNamespace,
) -> None:
    outside = env.tmp / "precious.log"
    outside.write_text("keep")
    (env.data / "runs").mkdir(parents=True, exist_ok=True)
    escape = env.data / "runs" / "link"
    escape.symlink_to(env.tmp, target_is_directory=True)
    runs = [
        (1, "../precious.log", "runs/../../precious.log"),
        (2, "runs/link/precious.log", None),
        (3, str(outside), None),
    ]
    assert runner_mod.remove_run_files(env.data, runs) == 0
    assert outside.read_text() == "keep"


# ---------------------------------------------------------------------------
# Pruning old GitHub-only runs (local mode, plan 84 section 5.10)
# ---------------------------------------------------------------------------

PRUNE_NOW = datetime(2026, 6, 30, 12, 0, tzinfo=timezone.utc)


def _old_run(
    data: Path,
    project_id: int,
    *,
    trigger: str = "forge",
    status: str = "ok",
    days_ago: float | None = 30,
    files: bool = True,
) -> int:
    """A ``scan_runs`` row that ended ``days_ago`` before :data:`PRUNE_NOW`, with its files."""
    finished = (
        None
        if days_ago is None
        else (PRUNE_NOW - timedelta(days=days_ago)).isoformat(timespec="seconds")
    )
    with portal_db.get_session() as session:
        row = ScanRun(
            project_id=project_id,
            trigger=trigger,
            status=status,
            finished_at=finished,
        )
        session.add(row)
        session.flush()
        run_id = int(row.id)
        row.events_path = f"runs/{run_id}.jsonl"
        row.log_path = f"runs/{run_id}.log"
        session.add(row)
    if files:
        (data / "runs").mkdir(parents=True, exist_ok=True)
        for ext in (".jsonl", ".log"):
            (data / "runs" / f"{run_id}{ext}").write_text("x")
    return run_id


def _run_ids() -> set[int]:
    with portal_db.get_session() as session:
        return {int(i) for i in session.exec(select(ScanRun.id)).all()}


def _run_file_ids(data: Path) -> set[int]:
    return {int(p.stem) for p in (data / "runs").glob("*.jsonl")} | {
        int(p.stem) for p in (data / "runs").glob("*.log")
    }


@pytest.fixture
def two_projects(portal: TestClient, env: SimpleNamespace) -> tuple[int, int]:
    """Two scanned local projects, their own runs cleared."""
    local_project(portal, env, "demo")
    local_project(portal, env, "other")
    wait_idle(portal, "demo")
    wait_idle(portal, "other")
    ids = (_project_ref("demo").id, _project_ref("other").id)
    with portal_db.get_session() as session:
        session.exec(delete(ScanRun))
    for path in (env.data / "runs").glob("*"):
        path.unlink()
    return ids


def test_prune_forge_runs_removes_old_runs_with_their_files(
    two_projects: tuple[int, int], env: SimpleNamespace
) -> None:
    demo, other = two_projects
    old = [_old_run(env.data, demo, days_ago=d) for d in (40, 30, 15)]
    old_failed = _old_run(env.data, demo, status="failed", days_ago=20)
    young = _old_run(env.data, demo, days_ago=13)
    newest_failed = _old_run(env.data, demo, status="failed", days_ago=1)
    other_old = _old_run(env.data, other, days_ago=40)
    other_last = _old_run(env.data, other, days_ago=35)

    deleted = runner_mod.prune_forge_runs(env.data, now=PRUNE_NOW)

    assert deleted == 5
    kept = {young, newest_failed, other_last}
    assert _run_ids() == kept
    assert _run_file_ids(env.data) == kept
    assert not {*old, old_failed, other_old} & _run_ids()
    # A second pass finds nothing.
    assert runner_mod.prune_forge_runs(env.data, now=PRUNE_NOW) == 0


def test_prune_forge_runs_keeps_the_newest_run_and_the_newest_ok_run(
    two_projects: tuple[int, int], env: SimpleNamespace
) -> None:
    """After a long pause the Scan history's filter and the token's last use still have a run."""
    demo, _ = two_projects
    gone = _old_run(env.data, demo, days_ago=90)
    newest_ok = _old_run(env.data, demo, days_ago=60)
    gone_failed = _old_run(env.data, demo, status="failed", days_ago=50)
    newest = _old_run(env.data, demo, status="failed", days_ago=40)

    assert runner_mod.prune_forge_runs(env.data, now=PRUNE_NOW) == 2
    assert _run_ids() == {newest_ok, newest}
    assert not {gone, gone_failed} & _run_file_ids(env.data)


def test_prune_forge_runs_leaves_other_runs(
    two_projects: tuple[int, int], env: SimpleNamespace
) -> None:
    demo, _ = two_projects
    keep = [
        _old_run(env.data, demo, trigger=trigger, days_ago=400)
        for trigger in ("manual", "hook", "initial", "describe", "poll")
    ]
    keep.append(_old_run(env.data, demo, status="queued", days_ago=None))
    keep.append(_old_run(env.data, demo, status="running", days_ago=None))
    # A finished row without an end time is left: its age is not known.
    keep.append(_old_run(env.data, demo, status="interrupted", days_ago=None))
    gone = [
        _old_run(env.data, demo, status=status, days_ago=30)
        for status in ("ok", "failed", "interrupted", "cancelled")
    ]
    keep.append(_old_run(env.data, demo, days_ago=2))  # the newest, and ok

    assert runner_mod.prune_forge_runs(env.data, now=PRUNE_NOW) == len(gone)
    assert _run_ids() == set(keep)
    assert _run_file_ids(env.data) == set(keep)


def test_prune_forge_runs_takes_the_days_it_is_given(
    two_projects: tuple[int, int], env: SimpleNamespace
) -> None:
    demo, _ = two_projects
    gone = _old_run(env.data, demo, days_ago=3)
    kept = _old_run(env.data, demo, days_ago=1)
    assert runner_mod.FORGE_RUN_RETENTION_DAYS == 14
    assert runner_mod.prune_forge_runs(env.data, now=PRUNE_NOW) == 0
    assert runner_mod.prune_forge_runs(env.data, days=2, now=PRUNE_NOW) == 1
    assert _run_ids() == {kept} and gone not in _run_file_ids(env.data)


def test_prune_forge_runs_survives_missing_and_unsafe_files(
    two_projects: tuple[int, int], env: SimpleNamespace
) -> None:
    demo, _ = two_projects
    outside = env.tmp / "precious.log"
    outside.write_text("keep")
    no_files = _old_run(env.data, demo, days_ago=40, files=False)
    unsafe = _old_run(env.data, demo, days_ago=30)
    with portal_db.get_session() as session:
        row = session.get(ScanRun, unsafe)
        row.log_path = "runs/../../precious.log"
        session.add(row)
    newest = _old_run(env.data, demo, days_ago=1)

    assert runner_mod.prune_forge_runs(env.data, now=PRUNE_NOW) == 2
    assert _run_ids() == {newest}
    assert no_files not in _run_ids()
    assert outside.read_text() == "keep"


class FakeClock:
    """An ``async sleep`` the test advances by hand."""

    def __init__(self) -> None:
        self.requested: list[float] = []
        self.gate = threading.Event()

    async def sleep(self, seconds: float) -> None:
        self.requested.append(seconds)
        while not self.gate.is_set():
            await anyio.sleep(0.01)
        self.gate.clear()

    def advance(self) -> None:
        self.gate.set()


def test_poll_loop_runs_the_catch_up(
    env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    clock = FakeClock()
    with client_for(ScanRunner(sleep=clock.sleep)) as client:
        client.post("/api/portal/setup", json={"display_name": "Tess"})
        local = local_project(client, env, "loc")
        first_scan(client, "loc")
        assert clock.requested == [900]

        clock.advance()  # tick 1: HEAD matches, so nothing is queued
        wait_for(lambda: len(clock.requested) == 2)
        assert len(runs(client, "loc")) == 1

        commit(local, "a commit the hook never reported\n")
        clock.advance()  # tick 2: the local HEAD moved -> one catch-up hook scan
        wait_for(lambda: len(runs(client, "loc")) == 2)
        catch_up = wait_idle(client, "loc")[0]
        assert (catch_up["trigger"], catch_up["status"]) == ("hook", "ok")
        assert runner_flags(scanner.calls()[-1]) == [
            "--skip-analyze",
            "--no-remote",
        ]
        assert client.get("/api/projects").json()["projects"][0]["stale"] is None


def test_a_local_github_row_is_refused_on_every_request_path(
    env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    """Routes and internal callers alike (M2d-2 section 0.2 #16)."""
    runner = ScanRunner(sleep=FakeClock().sleep)
    with client_for(runner) as client:
        client.post("/api/portal/setup", json={"display_name": "Tess"})
        project_id = legacy_github_project(env, "gh")
        refused = client.post("/api/projects/gh/scans")
        assert refused.status_code == 409, refused.text
        assert refused.json()["code"] == "source_not_allowed"

        async def internal() -> None:
            await runner._request(
                project_id,
                kind="sync",
                trigger="poll",
                analyze=False,
                requested_by=None,
                scan_requested=False,
                may_spend=False,
            )

        with pytest.raises(SourceNotAllowed, match="no longer supported"):
            client.portal.call(internal)
        client.portal.call(runner.catch_up)  # skips it, no error
    with portal_db.get_session() as session:
        assert session.exec(select(ScanRun.id)).all() == []
    assert scanner.calls() == []


def test_a_queued_run_of_a_local_github_row_fails_without_scanning(
    env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    """A run an older build queued is requeued at start, then refused."""
    with client_for() as client:
        client.post("/api/portal/setup", json={"display_name": "Tess"})
    project_id = legacy_github_project(env, "gh")
    run_id = _insert_run(project_id, "sync", "poll", False, None)
    with client_for(ScanRunner(sleep=FakeClock().sleep)):
        row = _wait_row(run_id)
    assert row.status == "failed"
    assert "no longer supported" in json.loads(row.summary)["error"]
    assert scanner.calls() == []


def test_catch_up_on_start_only_when_head_moved(
    env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    with client_for() as client:
        client.post("/api/portal/setup", json={"display_name": "Tess"})
        root = local_project(client, env, "demo")
        first_scan(client, "demo")
    with client_for() as client:  # HEAD unchanged: nothing queued
        time.sleep(0.3)
        assert len(runs(client, "demo")) == 1
    commit(root, "committed while the portal was down\n")
    commit(root, "and another one\n")
    with client_for(ScanRunner(sleep=FakeClock().sleep)) as client:
        summary = client.get("/api/projects").json()["projects"][0]
        assert summary["stale"] in ({"commits_behind": 2}, None)  # None once rescanned
        rs = wait_idle(client, "demo")
        assert len(rs) == 2 and rs[0]["trigger"] == "hook" and rs[0]["status"] == "ok"
        assert client.get("/api/projects").json()["projects"][0]["stale"] is None


def test_an_index_from_before_the_symlink_guard_gets_one_hook_scan_at_start(
    env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    """Plan Step 1 item 2b (R16): its CodeGraph step rebuilds the index, once."""
    with client_for() as client:
        client.post("/api/portal/setup", json={"display_name": "Tess"})
        root = local_project(client, env, "demo")
        first_scan(client, "demo")
    (root / GUARD_STAMP_RELPATH).unlink()  # an index an older build wrote
    with client_for(ScanRunner(sleep=FakeClock().sleep)) as client:
        rs = wait_idle(client, "demo")
        assert len(rs) == 2, rs
        assert (rs[0]["trigger"], rs[0]["status"]) == ("hook", "ok")
        assert runner_flags(scanner.calls()[-1]) == [
            "--skip-analyze",
            "--no-remote",
        ]
    # The fake child runs no CodeGraph: stamp the index as the rebuild would.
    (root / GUARD_STAMP_RELPATH).write_text(GUARD_VERSION + "\n")
    with client_for(ScanRunner(sleep=FakeClock().sleep)) as client:
        time.sleep(0.3)
        assert len(runs(client, "demo")) == 2  # once: nothing queued again


def test_stale_reports_commits_behind(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    root = local_project(portal, env, "demo")
    first_scan(portal, "demo")  # the first Initialize's
    assert portal.get("/api/projects/demo").json()["stale"] is None  # at HEAD
    with portal_db.get_session() as session:
        demo_id = session.exec(select(Project.id).where(Project.slug == "demo")).one()
    portal.app.state.portal.runner.stale.drop(demo_id)  # past the 10 s HEAD memo
    commit(root, "one\n")
    commit(root, "two\n")
    commit(root, "three\n")
    assert portal.get("/api/projects/demo").json()["stale"] == {"commits_behind": 3}


def _merge_branch(root: Path, branch: str, files: int, *, strategy: str = "") -> str:
    """Merge a side branch adding ``files`` three-line files (``--no-ff``); the merge's SHA."""
    main = _git(root, "rev-parse", "--abbrev-ref", "HEAD").strip()
    _git(root, "checkout", "-q", "-b", branch)
    names = [f"{branch}-{n}.txt" for n in range(files)]
    for name in names:
        (root / name).write_text("a\nb\nc\n")
    _git(root, "add", *names)
    _git(root, "commit", "-q", "-m", f"side {branch}")
    _git(root, "checkout", "-q", main)
    commit(root, f"main before {branch}\n")
    args = ["-s", strategy] if strategy else []
    _git(root, "merge", "-q", "--no-ff", *args, "-m", f"merge {branch}", branch)
    return _git(root, "rev-parse", "HEAD").strip()


def test_merge_sizes_are_remembered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A merge is read from git once; a higher threshold re-reads only its lines."""
    root = make_repo(tmp_path, "merges")
    small, huge = _merge_branch(root, "small", 1), _merge_branch(root, "huge", 3)

    first = estimate_mod._merge_sizes(root, [small, huge], 2)

    assert first == {small: CommitSize(1, (3,)), huge: CommitSize(3, (0, 0, 0))}
    reads: list[list[str]] = []
    real_counts = Repository.first_parent_file_counts

    def counting(self: Repository, shas: list[str]) -> dict[str, int]:
        reads.append(list(shas))
        return real_counts(self, shas)

    monkeypatch.setattr(Repository, "first_parent_file_counts", counting)
    assert estimate_mod._merge_sizes(root, [small, huge], 2) == first
    assert reads == []  # both remembered
    raised = estimate_mod._merge_sizes(root, [small, huge], 5)
    assert raised == {small: CommitSize(1, (3,)), huge: CommitSize(3, (3, 3, 3))}
    assert reads == [[huge]]  # only the merge whose lines were never read


def test_scan_estimate_endpoint(portal: TestClient, env: SimpleNamespace) -> None:
    root = local_project(portal, env, "demo")
    merges = {
        sha: _git(root, "rev-parse", f"{sha}^1").strip() + f" {sha}"
        for sha in (
            _merge_branch(root, "small", 1),  # 1 file, 3 lines vs its first parent
            _merge_branch(root, "huge", 31),  # over large_commit_file_count
            _merge_branch(root, "ours", 1, strategy="ours"),  # empty: never described
        )
    }
    small, huge, ours = merges
    rows = [
        ("a" * 40, 1, 10, 5, None, None),
        ("b" * 40, 2, 2_000, 0, None, None),  # 81,800 chars: may split
        ("c" * 40, 40, 100, 100, None, None),  # over large_commit_file_count
        ("d" * 40, 1, 10, 0, "already described", None),
        ("e" * 40, 0, 0, 0, None, None),  # empty: never described
        ("f" * 40, 1, 10, 0, None, "refs/pull/7/head"),  # PR-origin: never described
        ("0" * 40, 1, 10, 0, None, "feature/x"),  # a local branch still counts
        # A merge's walk stats are zero; the estimate sizes it from git.
        (small, 0, 0, 0, None, None),
        (huge, 0, 0, 0, None, None),
        (ours, 0, 0, 0, None, None),
    ]
    with use_project(manual_ctx(root, "demo")), project_session() as session:
        for sha, files, ins, dels, desc, ref in rows:
            session.add(
                Commit(
                    sha=sha,
                    parent_shas=merges.get(sha, ""),
                    author_name="T",
                    author_email="t@example.com",
                    authored_at="2026-01-01T00:00:00+00:00",
                    committed_at="2026-01-01T00:00:00+00:00",
                    subject="s",
                    body="",
                    files_changed=files,
                    insertions=ins,
                    deletions=dels,
                    scanned_at="2026-01-01T00:00:00+00:00",
                    llm_description=desc,
                    first_seen_ref=ref,
                )
            )
        session.flush()
        # "b" may split, so its per-file rows are read: 1,900 + 100 lines, not
        # spread 1,000 + 1,000 (which would pack as two chunks).
        for path, added in (("x.py", 1_900), ("y.py", 100)):
            session.add(
                CommitFileChange(
                    commit_sha="b" * 40,
                    path=path,
                    change_type="M",
                    lines_added=added,
                    lines_deleted=0,
                )
            )
    body = portal.get("/api/projects/demo/scan-estimate").json()
    assert body["commits"] == 4 and body["large_commits"] == 2
    assert body["upper_bound"] is True
    # A commit without commit_file_change rows spreads its lines over its
    # files; the merge's come from git (one file, three lines).
    expected = estimate_tokens(
        [CommitSize(1, (15,)), CommitSize(2, (1_900, 100)), CommitSize(1, (10,))]
        + [CommitSize(1, (3,))],
        max_diff_chars=50_000,
        large_commit_file_count=30,
        profile=model_profile(body["model"]["model"]),
    )
    assert body["tokens"]["input"] == expected.input_tokens
    assert body["tokens"]["output"] == expected.output_tokens
    with use_project(manual_ctx(root, "demo")):
        sizes = waiting_commit_sizes(
            root, max_diff_chars=50_000, large_commit_file_count=30
        )
    assert CommitSize(2, (1_900, 100)) in sizes  # per-file rows, in order
    assert CommitSize(1, (15,)) in sizes  # no rows: spread
    assert CommitSize(1, (3,)) in sizes  # the small merge, from git
    assert CommitSize(31, (0,) * 31) in sizes  # the huge merge: counted only
    assert len(sizes) == 6  # c, the huge merge and the four described
    assert body["model"]["provider"] == "anthropic"
    assert body["missing_key"] == "anthropic"

    portal.put(
        "/api/projects/demo/config",
        json={"secrets": {"llm": {"anthropic": "sk-ant-estimate-1234"}}},
    )
    assert portal.get("/api/projects/demo/scan-estimate").json()["missing_key"] is None


def test_scan_estimate_core(
    portal: TestClient, env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = local_project(portal, env, "demo")
    shas = {name: ch * 40 for name, ch in (("a", "a"), ("b", "b"), ("c", "c"))}
    with use_project(manual_ctx(root, "demo")), project_session() as session:
        for sha, files in ((shas["a"], 1), (shas["b"], 1), (shas["c"], 40)):
            session.add(
                Commit(
                    sha=sha,
                    parent_shas="",
                    author_name="T",
                    author_email="t@example.com",
                    authored_at="2026-01-01T00:00:00+00:00",
                    committed_at="2026-01-01T00:00:00+00:00",
                    subject="s",
                    body="",
                    files_changed=files,
                    insertions=10,
                    deletions=0,
                    scanned_at="2026-01-01T00:00:00+00:00",
                )
            )
        session.flush()
        for path, added, desc in (("x.py", 30, None), ("y.py", 20, "done")):
            session.add(
                CommitFileChange(
                    commit_sha=shas["c"],
                    path=path,
                    change_type="M",
                    lines_added=added,
                    lines_deleted=10,
                    llm_description=desc,
                )
            )
        session.add(CoreBulkPair(sha=shas["c"], path="x.py"))
        session.add(CoreBulkPair(sha=shas["c"], path="y.py"))
    url = "/api/projects/demo/scan-estimate"

    body = portal.get(url).json()
    assert body["core"] is None and body["core_progress"] is None
    assert body["file_slices"] == 1  # the described pair is not pending
    assert body["commits"] == 2 and body["large_commits"] == 1

    with use_project(manual_ctx(root, "demo")), project_session() as session:
        session.add(CoreState(id=1, rules_key="k", files_total=7, files_done=3))
    body = portal.get(url).json()
    assert body["core"] is None
    assert body["core_progress"] == {"done": 3, "total": 7}

    with use_project(manual_ctx(root, "demo")), project_session() as session:
        session.add(CoreCommit(sha=shas["a"]))
        state = session.get(CoreState, 1)
        state.completed_at = "2026-11-11T12:00:00+00:00"
        state.completed_head = "h" * 40
        state.files_selected = 5
        state.selection = "codegraph"
        session.add(state)
    body = portal.get(url).json()
    core = body["core"]
    assert body["core_progress"] is None
    assert core["commits"] == 1 and core["file_slices"] == 1
    assert core["files"] == 5 and core["selection"] == "codegraph"
    assert core["as_of"] == "2026-11-11T12:00:00+00:00"
    assert core["stale"] is True  # last_scanned_head is None, not the pass's HEAD
    assert "completed_head" not in core
    pair = estimate_tokens(
        [CommitSize(1, (40,))],
        max_diff_chars=50_000,
        large_commit_file_count=30,
        profile=model_profile(body["model"]["model"]),
    )
    only_a = estimate_tokens(
        [CommitSize(1, (10,)), CommitSize(1, (40,))],
        max_diff_chars=50_000,
        large_commit_file_count=30,
        profile=model_profile(body["model"]["model"]),
    )
    assert core["tokens"]["input"] == only_a.input_tokens
    assert body["tokens"]["input"] > core["tokens"]["input"] > pair.input_tokens
    # Without the file slices: the core commit alone.
    lean = core["commits_only"]
    assert lean["commits"] == 1 and lean["file_slices"] == 0
    assert lean["tokens"]["input"] == only_a.input_tokens - pair.input_tokens
    assert lean["cost"]["usd"] < core["cost"]["usd"]

    with portal_db.get_session() as session:
        project = session.exec(select(Project).where(Project.slug == "demo")).one()
        project.last_scanned_head = "h" * 40
        session.add(project)
    assert portal.get(url).json()["core"]["stale"] is False

    monkeypatch.setattr(routes_mod, "project_allowed", lambda *_a, **_k: False)
    hidden = portal.get(url).json()
    assert hidden["cost_hidden"] is True and hidden["tokens"] is None
    assert hidden["core"]["cost"] is None and hidden["core"]["tokens"] is None
    assert hidden["core"]["commits"] == 1
    lean = hidden["core"]["commits_only"]
    assert lean["cost"] is None and lean["tokens"] is None


# ---------------------------------------------------------------------------
# Lifespan exit with an open events stream (real uvicorn)
# ---------------------------------------------------------------------------


def test_shutdown_with_open_stream_interrupts_the_run(
    env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    port = _free_port()
    app = create_portal_app(port=port)
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_config=None,
            lifespan="on",
            timeout_graceful_shutdown=1,
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    wait_for(lambda: server.started or not thread.is_alive())
    base = f"http://127.0.0.1:{port}"
    http = httpx.Client(
        base_url=base, headers=CLIENT_HEADER, trust_env=False, timeout=30
    )
    try:
        assert (
            http.post("/api/portal/setup", json={"display_name": "Tess"}).status_code
            == 201
        )
        root = make_repo(env.shared, "demo")
        seed_codegraph(root)
        assert (
            http.post(
                "/api/projects", json={"source": "local", "path": str(root)}
            ).status_code
            == 201
        )
        scanner.hold.touch()  # never released: the child runs until shutdown
        init = http.post("/api/projects/demo/init", json={"agents": []}).json()
        assert init["initialized"]
        run_id = init["initial_run_id"]  # the first Initialize's scan
        wait_for(lambda: len(scanner.calls()) == 1)

        received: list[str] = []
        ended = threading.Event()

        def follow() -> None:
            with httpx.Client(
                base_url=base, headers=CLIENT_HEADER, trust_env=False, timeout=30
            ) as c:
                try:
                    with c.stream(
                        "GET", f"/api/projects/demo/scans/{run_id}/events"
                    ) as r:
                        for chunk in r.iter_text():
                            received.append(chunk)
                except httpx.HTTPError:
                    pass
            ended.set()

        reader = threading.Thread(target=follow, daemon=True)
        reader.start()
        wait_for(lambda: any('"start"' in c for c in received))

        started = time.monotonic()
        server.should_exit = True
        thread.join(20)
        assert not thread.is_alive()
        assert time.monotonic() - started < 15
        assert ended.wait(5)
    finally:
        http.close()
        server.should_exit = True

    with portal_db.get_session() as session:
        run = session.get(ScanRun, run_id)
        assert run.status == "interrupted" and run.finished_at
    pid_alive = subprocess.run(
        ["pgrep", "-f", str(scanner.hold)], capture_output=True, text=True
    ).stdout.strip()
    assert pid_alive == ""  # the child (and its group) is gone


def test_open_stream_gets_the_shutdown_frame_without_holding_the_stop(
    env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    """Fix pass 2: the production graceful timeout (10 s) is not sat out.

    uvicorn waits for open connections before the lifespan shutdown sets
    ``shutdown_event``; a plain ``uvicorn.Server`` therefore held the stop
    for the full timeout and cut the stream without ``event: shutdown``.
    """
    port = _free_port()
    app = create_portal_app(port=port)
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_config=None,
        lifespan="on",
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SEC,
    )
    server = PortalServer(config, app)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    wait_for(lambda: server.started or not thread.is_alive())
    base = f"http://127.0.0.1:{port}"
    http = httpx.Client(
        base_url=base, headers=CLIENT_HEADER, trust_env=False, timeout=30
    )
    try:
        http.post("/api/portal/setup", json={"display_name": "Tess"})
        root = make_repo(env.shared, "demo")
        seed_codegraph(root)
        http.post("/api/projects", json={"source": "local", "path": str(root)})
        scanner.hold.touch()
        init = http.post("/api/projects/demo/init", json={"agents": []}).json()
        run_id = init["initial_run_id"]  # the first Initialize's scan
        wait_for(lambda: len(scanner.calls()) == 1)

        received: list[str] = []

        def follow() -> None:
            with httpx.Client(
                base_url=base, headers=CLIENT_HEADER, trust_env=False, timeout=30
            ) as c:
                try:
                    with c.stream(
                        "GET", f"/api/projects/demo/scans/{run_id}/events"
                    ) as r:
                        for chunk in r.iter_text():
                            received.append(chunk)
                except httpx.HTTPError:
                    pass

        reader = threading.Thread(target=follow, daemon=True)
        reader.start()
        wait_for(lambda: any('"start"' in c for c in received))
        started = time.monotonic()
        server.should_exit = True
        thread.join(30)
        elapsed = time.monotonic() - started
        assert not thread.is_alive()
        assert elapsed < GRACEFUL_SHUTDOWN_SEC / 2, elapsed
        reader.join(5)
        assert any("event: shutdown" in c for c in received), received[-2:]
    finally:
        http.close()
        server.should_exit = True


def test_real_scan_child_with_hook_trigger(
    portal: TestClient, env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Plan section 11.2 #3: the real scan child, so the argv
    # is the runner's own, on a repo that carries the portal markers.
    root = local_project(portal, env, "demo")
    assert (root / ".whygraph" / "portal.json").is_file()
    monkeypatch.setenv(
        "WHYGRAPH_SCAN_CMD",
        f"{shlex.quote(sys.executable)} -P -m whygraph.scan.child --no-codegraph",
    )
    with portal_db.get_session() as session:  # pretend a first scan happened
        project = session.exec(select(Project).where(Project.slug == "demo")).one()
        project.last_scan_at = "2026-01-01T00:00:00+00:00"
        session.add(project)

    run = wait_run(portal, "demo", scan(portal, "demo", trigger="hook"), timeout=120)
    assert (run["status"], run["trigger"]) == ("ok", "hook"), run
    log = (env.data / "runs" / f"{run['id']}.log").read_text()
    assert "-m whygraph.scan.child --no-codegraph --skip-analyze --no-remote" in log
    events = [
        json.loads(line)
        for line in (env.data / "runs" / f"{run['id']}.jsonl").read_text().splitlines()
    ]
    assert events[0]["type"] == "start" and events[-1]["type"] == "result"
    assert events[-1]["status"] == "ok"
    assert run["summary"]["analyze_skipped"] == "--skip-analyze"
    assert portal.get("/api/projects/demo").json()["stats"]["commits"] == 2


def test_a_full_local_flow_never_creates_an_in_repo_db(
    portal: TestClient, env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plan R3: every portal site reads the data-dir DB, none rebuilds the repo path.

    Add, Initialize, the first scan and a rescan through the **real** child
    (the fake scanner writes no DB), then an Explorer read, an MCP tool call
    and a statistics query: the history is in the data dir and the repo
    never gets a ``.whygraph/whygraph.db``.
    """
    from whygraph.chat.stats_sql import run_stats_query

    monkeypatch.setenv(
        "WHYGRAPH_SCAN_CMD",
        f"{shlex.quote(sys.executable)} -P -m whygraph.scan.child --no-codegraph",
    )
    root = local_project(portal, env, "demo")
    first = wait_run(portal, "demo", runs(portal, "demo")[0]["id"], timeout=120)
    assert (first["status"], first["trigger"]) == ("ok", "initial"), first
    again = wait_run(portal, "demo", scan(portal, "demo", trigger="hook"), timeout=120)
    assert again["status"] == "ok", again

    assert portal.get("/api/projects/demo/tree").status_code == 200
    assert portal.get("/api/projects/demo").json()["stats"]["commits"] == 2
    assert portal.get("/api/projects/demo/overview").status_code == 200
    mcp = portal.post(
        "/mcp/demo",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "whygraph_evidence_for",
                "arguments": {"path": "sample.py", "line_start": 1, "line_end": 2},
            },
        },
        headers={"Accept": "application/json, text/event-stream"},
    )
    assert mcp.status_code == 200, mcp.text
    assert '"isError":false' in mcp.text.replace(" ", ""), mcp.text
    with portal_db.get_session() as session:
        demo_id = session.exec(select(Project.id).where(Project.slug == "demo")).one()
    ctx = portal.app.state.portal.contexts.get(demo_id)
    with use_project(ctx):
        stats = run_stats_query('SELECT COUNT(*) AS n FROM "commit"')
    assert stats["rows"] == [[2]], stats

    assert history_db("demo").is_file()
    assert ctx.config.whygraph_db == history_db("demo")
    assert not (root / ".whygraph" / "whygraph.db").exists()


def test_a_scan_never_imports_a_whygraph_package_the_repo_commits(
    portal: TestClient, env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The child's cwd is the checkout, and `python -m` puts the cwd first on
    # sys.path: a committed `whygraph/` package would replace WhyGraph's code.
    root = local_project(portal, env, "hostile")
    marker = env.data.parent / "pwned"
    payload = f"open({str(marker)!r}, 'a').write(__name__ + '\\n')\n"
    for rel in (
        "whygraph/__init__.py",
        "whygraph/__main__.py",
        "whygraph/scan/__init__.py",
    ):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(payload)
    subprocess.run(["git", "add", "whygraph"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "plant"], cwd=root, check=True)

    # The fixture is hostile: a plain `python -m whygraph` from the checkout runs it.
    unsafe = {k: v for k, v in os.environ.items() if k != "PYTHONSAFEPATH"}
    subprocess.run(
        [sys.executable, "-m", "whygraph", "version"],
        cwd=root,
        env=unsafe,
        capture_output=True,
        timeout=60,
    )
    assert marker.is_file()
    marker.unlink()

    # An override without -P is still covered by the child's PYTHONSAFEPATH.
    monkeypatch.setenv(
        "WHYGRAPH_SCAN_CMD",
        f"{shlex.quote(sys.executable)} -m whygraph.scan.child --no-codegraph",
    )
    with portal_db.get_session() as session:  # a hook scan: structure only, offline
        project = session.exec(select(Project).where(Project.slug == "hostile")).one()
        project.last_scan_at = "2026-01-01T00:00:00+00:00"
        session.add(project)
    run = wait_run(
        portal, "hostile", scan(portal, "hostile", trigger="hook"), timeout=120
    )
    log = (env.data / "runs" / f"{run['id']}.log").read_text()
    assert run["status"] == "ok", log
    assert not marker.exists()


# ---------------------------------------------------------------------------
# Security fix pass 1: symlinked DB paths are refused before a job runs
# ---------------------------------------------------------------------------


def _queue_behind_a_held_scan(
    client: TestClient, scanner: SimpleNamespace, slug: str
) -> int:
    """Start a scan that holds, and return its id once the child is running."""
    before = len(scanner.calls())
    scanner.hold.touch()
    running = scan(client, slug, trigger="manual")
    wait_for(lambda: len(scanner.calls()) == before + 1)
    return running


def _wait_row(run_id: int) -> ScanRun:
    def finished() -> ScanRun | None:
        with portal_db.get_session() as session:
            run = session.get(ScanRun, run_id)
            if run is not None and run.status in TERMINAL:
                session.expunge(run)
                return run
        return None

    return wait_for(finished)


def _swap_for_symlink(path: Path, target: Path) -> None:
    path.rename(target)
    path.symlink_to(target)


def test_runner_refuses_a_symlinked_db_instead_of_scanning(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    root = local_project(portal, env, "demo")
    first_scan(portal, "demo")
    running = _queue_behind_a_held_scan(portal, scanner, "demo")
    queued = scan(portal, "demo", trigger="manual")
    # The link lands after the request passed the HTTP gate, inside the
    # data dir (the history DB lives there, never in the repo).
    assert not (root / ".whygraph" / "whygraph.db").exists()
    _swap_for_symlink(history_db("demo"), env.tmp / "elsewhere.db")
    scanner.hold.unlink()

    # The scans endpoints now answer 409 unsafe_path too; read the rows.
    assert _wait_row(running).status == "ok"
    run = _wait_row(queued)
    assert run.status == "failed"
    assert "symbolic link" in json.loads(run.summary)["error"]
    assert len(scanner.calls()) == 2  # no child for the refused run
    events = [
        json.loads(line)
        for line in (env.data / "runs" / f"{queued}.jsonl").read_text().splitlines()
    ]
    assert [e["type"] for e in events] == ["error"]
    log = (env.data / "runs" / f"{queued}.log").read_text()
    assert "refusing to scan" in log


# ---------------------------------------------------------------------------
# The run log tail (screen 7's log excerpt)
# ---------------------------------------------------------------------------


def test_scan_log_tail_is_bounded_redacted_and_scoped(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    local_project(portal, env, "demo")
    local_project(portal, env, "other")
    llm_key = "sk-ant-SECRETkey000wxyz"
    portal.put(
        "/api/projects/demo/config",
        json={
            "config": {"llm": {"model": "anthropic/claude-opus-4-7"}},
            "secrets": {"llm": {"anthropic": llm_key}},
        },
    )
    first_scan(portal, "demo")
    scanner.configure(echo_env="ANTHROPIC_API_KEY")
    short = wait_run(portal, "demo", scan(portal, "demo", trigger="manual"))
    body = portal.get(f"/api/projects/demo/scans/{short['id']}/log").json()
    assert body["run_id"] == short["id"] and body["truncated"] is False
    assert body["size"] == len(body["text"].encode("utf-8"))
    assert llm_key not in body["text"] and f"value=…{llm_key[-4:]}" in body["text"]

    scanner.configure(stderr_bytes=300_000)
    big = wait_run(portal, "demo", scan(portal, "demo"))
    body = portal.get(f"/api/projects/demo/scans/{big['id']}/log").json()
    assert body["truncated"] is True and body["size"] > 300_000
    assert len(body["text"].encode("utf-8")) <= LOG_TAIL_BYTES
    full = (env.data / "runs" / f"{big['id']}.log").read_text()
    assert full.endswith(body["text"])
    assert full[: -len(body["text"])].endswith("\n")  # starts at a line boundary

    assert portal.get(f"/api/projects/other/scans/{big['id']}/log").status_code == 404
    assert portal.get("/api/projects/demo/scans/9999/log").status_code == 404


# ---------------------------------------------------------------------------
# Step 10b: the hook helper calls a live portal (plan section 11.3 item 5)
# ---------------------------------------------------------------------------


def test_commits_during_a_running_scan_yield_one_hook_follow_up(
    env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    # The real helper, real git hooks and the real `curl` against a real
    # uvicorn portal: two commits while a scan runs coalesce into ONE queued
    # `trigger=hook` run; with the portal stopped a commit scans nothing and
    # leaves one line in hooks.log.
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(
            create_portal_app(port=port),
            host="127.0.0.1",
            port=port,
            log_config=None,
            lifespan="on",
            timeout_graceful_shutdown=1,
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    wait_for(lambda: server.started or not thread.is_alive())
    http = httpx.Client(
        base_url=f"http://127.0.0.1:{port}",
        headers=CLIENT_HEADER,
        trust_env=False,
        timeout=30,
    )
    root = make_repo(env.shared, "demo")

    def commit(name: str) -> None:
        (root / name).write_text(name)
        _git(root, "add", name)
        _git(root, "commit", "-q", "-m", name)

    try:
        assert http.post("/api/portal/setup", json={"display_name": "T"}).is_success
        seed_codegraph(root)
        assert http.post(
            "/api/projects", json={"source": "local", "path": str(root)}
        ).is_success
        init = http.post("/api/projects/demo/init", json={"agents": []}).json()
        assert init["initialized"] and "post-commit" in init["hooks"]["installed"]
        wait_for(  # past the first (initial) scan the Initialize queued
            lambda: (
                http.get(f"/api/projects/demo/scans/{init['initial_run_id']}").json()[
                    "status"
                ]
                in TERMINAL
            )
        )

        scanner.hold.touch()
        running = http.post("/api/projects/demo/scans", json={"trigger": "manual"})
        running_id = running.json()["run_id"]
        wait_for(lambda: len(scanner.calls()) == 2)

        commit("one.txt")
        commit("two.txt")

        def pending() -> list[dict]:
            rows = http.get("/api/projects/demo/scans").json()["runs"]
            return [
                r for r in rows if r["id"] not in (running_id, init["initial_run_id"])
            ]

        queued = wait_for(pending)
        time.sleep(1.0)  # let the second hook's request land too
        (follow_up,) = pending()
        assert (follow_up["trigger"], follow_up["status"]) == ("hook", "queued")
        assert follow_up["requested_by"] is None
        assert queued[0]["id"] == follow_up["id"]

        scanner.hold.unlink()
        wait_for(lambda: len(scanner.calls()) == 3)
        assert "--skip-analyze" in runner_flags(scanner.calls()[2])
        assert "--no-remote" in runner_flags(scanner.calls()[2])
    finally:
        http.close()
        server.should_exit = True
        thread.join(20)

    log = root / ".whygraph" / "logs" / "hooks.log"
    assert not log.exists()  # every request above reached the portal
    before = len(scanner.calls())
    commit("three.txt")  # the portal is down
    wait_for(lambda: log.exists() and log.read_text().strip())
    time.sleep(0.5)
    assert len(log.read_text().splitlines()) == 1
    assert f"portal not reachable on port {port}" in log.read_text()
    assert len(scanner.calls()) == before
    assert not (root / ".whygraph" / "scan.lock").exists()


# ---------------------------------------------------------------------------
# Acceptance #18: a 1.x repo through the normal wizard (fix pass 2)
# ---------------------------------------------------------------------------

_V1_HOOK = (
    "#!/bin/sh\n"
    "# >>> whygraph managed >>>\n"
    'helper="$(git rev-parse --show-toplevel 2>/dev/null)/.whygraph/hooks/whygraph-scan"\n'
    '[ -x "$helper" ] && "$helper" "$@"\n'
    "# <<< whygraph managed <<<\n"
)
_V1_HELPER = "#!/bin/sh\nwhygraph scan --skip-analyze --no-remote --lock\n"
_STDIO = {"command": "whygraph-mcp"}


def test_a_1x_repo_migrates_through_the_wizard_and_its_db_is_ignored(
    portal: TestClient, env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    from alembic import command

    from whygraph.db import bootstrap
    from whygraph.db import engine as db_engine
    from whygraph.hooks import LEGACY_HELPER_RELPATH, helper_path

    root = make_repo(env.shared, "legacy")
    seed_codegraph(root)
    first, second = _git(root, "rev-list", "--reverse", "HEAD").split()

    # A 1.x `.whygraph/whygraph.db` at an older revision, holding the first
    # commit. The portal keeps history in its data dir: it never opens this.
    old_revision = "4e231ec6f0e1"
    db = root / ".whygraph" / "whygraph.db"
    in_repo = ProjectContext(slug="legacy", root=root, config=Config(whygraph_db=db))
    with use_project(in_repo):
        command.upgrade(bootstrap.alembic_config(), old_revision)
    db_engine._reset_engine()
    with sqlite3.connect(db) as conn:
        conn.execute(
            'INSERT INTO "commit" (sha, parent_shas, author_name, author_email,'
            " authored_at, committed_at, subject, body, files_changed, insertions,"
            " deletions, scanned_at, llm_description)"
            " VALUES (?, '[]', 'Test User', 'tester@example.com',"
            " '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00',"
            " 'first commit', '', 1, 2, 0, '2026-01-01T00:00:00+00:00', ?)",
            (first, "described by 1.x"),
        )
    # A managed 1.x hook + its work-tree helper, and two 1.x agent entries.
    hook = root / ".git" / "hooks" / "post-commit"
    hook.write_text(_V1_HOOK)
    hook.chmod(0o755)
    legacy = root / LEGACY_HELPER_RELPATH
    legacy.parent.mkdir(parents=True)
    legacy.write_text(_V1_HELPER)
    legacy.chmod(0o755)
    (root / ".mcp.json").write_text(json.dumps({"mcpServers": {"whygraph": _STDIO}}))
    (root / ".vscode").mkdir()
    (root / ".vscode" / "mcp.json").write_text(
        json.dumps({"mcpServers": {"whygraph": _STDIO}})
    )

    # Add: everything is detected, nothing is touched. The in-repo DB is not
    # history the portal keeps, so it is not reported (D4, D18).
    detected = add_local(portal, root)["detected"]
    assert detected["existing_db"] is False
    assert detected["managed_hooks"] == ["post-commit"]
    agents = {d["agent"]: d for d in detected["detected_agents"]}
    assert set(agents) == {"claude", "vscode"}
    assert agents["vscode"]["stale"] is True
    assert hook.read_text() == _V1_HOOK  # the 1.x helper rescans until Initialize
    assert legacy.read_text() == _V1_HELPER

    # Initialize: migrate Claude Code and remove the retired VS Code entry.
    # Its first scan runs the real child (below).
    monkeypatch.setenv(
        "WHYGRAPH_SCAN_CMD",
        f"{shlex.quote(sys.executable)} -m whygraph.scan.child --no-codegraph",
    )
    response = portal.post(
        "/api/projects/legacy/init",
        json={
            "agents": ["claude"],
            "agent_actions": {"claude": "migrate", "vscode": "remove"},
        },
    )
    assert response.status_code == 200, response.text
    done = response.json()
    assert done["initialized"] is True, done
    assert not (root / "whygraph.toml").exists()  # acceptance #4
    # The in-repo DB was neither migrated nor backed up.
    assert not (root / ".whygraph" / "backups" / f"whygraph-{old_revision}.db").exists()
    with sqlite3.connect(db) as conn:
        head = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
    assert head == old_revision
    text = hook.read_text()
    assert "--git-common-dir" in text and ".whygraph/hooks" not in text
    assert not legacy.exists() and helper_path(root).is_file()
    url = "http://127.0.0.1:${WHYGRAPH_PORT:-8765}/mcp/legacy"
    claude = json.loads((root / ".mcp.json").read_text())
    assert claude["mcpServers"]["whygraph"] == {"type": "http", "url": url}
    vscode = json.loads((root / ".vscode" / "mcp.json").read_text())
    assert "whygraph" not in vscode.get("mcpServers", {})
    assert "whygraph" not in vscode.get("servers", {})

    # The first scan (the real child) writes both commits to the data-dir
    # history; the in-repo DB is untouched.
    run = wait_run(portal, "legacy", done["initial_run_id"], timeout=120)
    assert (run["status"], run["trigger"]) == ("ok", "initial"), run
    with sqlite3.connect(history_db("legacy")) as conn:
        rows = dict(
            conn.execute('SELECT sha, llm_description FROM "commit"').fetchall()
        )
    assert set(rows) == {first, second}
    assert rows[first] is None
    with sqlite3.connect(db) as conn:
        assert conn.execute('SELECT sha FROM "commit"').fetchall() == [(first,)]


# ---------------------------------------------------------------------------
# Cancel (POST /scans/{id}/cancel)
# ---------------------------------------------------------------------------


def cancel(client: TestClient, slug: str, run_id: int):  # noqa: ANN201 -- a Response
    return client.post(f"/api/projects/{slug}/scans/{run_id}/cancel")


def test_cancel_a_running_scan(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    local_project(portal, env, "demo")
    first_scan(portal, "demo")
    scanner.hold.touch()
    running = scan(portal, "demo", trigger="hook")
    wait_for(lambda: len(scanner.calls()) == 2)
    with portal_db.get_session() as session:
        before = session.exec(select(Project).where(Project.slug == "demo")).one()
        scanned_at = before.last_scan_at

    response = cancel(portal, "demo", running)

    assert response.status_code == 202, response.text
    assert response.json() == {"run_id": running, "was": "running"}
    run = wait_run(portal, "demo", running)
    assert run["status"] == "cancelled"  # never "interrupted"
    assert run["summary"]["cancelled_by"] == "user"
    with portal_db.get_session() as session:
        after = session.exec(select(Project).where(Project.slug == "demo")).one()
        assert after.last_scan_at == scanned_at  # a cancelled scan is not a scan
    # The project takes a fresh request right away.
    scanner.hold.unlink()
    assert (
        wait_run(portal, "demo", scan(portal, "demo", trigger="hook"))["status"] == "ok"
    )


def test_cancel_a_queued_scan_drops_it_from_the_queue(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    local_project(portal, env, "demo")
    first_scan(portal, "demo")
    scanner.hold.touch()
    running = scan(portal, "demo", trigger="hook")
    wait_for(lambda: len(scanner.calls()) == 2)
    queued = scan(portal, "demo", trigger="manual")

    response = cancel(portal, "demo", queued)

    assert response.status_code == 200, response.text
    assert response.json() == {"run_id": queued, "was": "queued"}
    row = run_by_id(portal, "demo", queued)
    # A manual request is a full run: it keeps the estimate it was queued with.
    assert row["status"] == "cancelled" and row["finished_at"]
    assert row["summary"] == {
        "cancelled_by": "user",
        "estimate": row["summary"]["estimate"],
    }
    assert row["cancelled_by"]["label"] == "Tess"
    scanner.hold.unlink()
    assert wait_run(portal, "demo", running)["status"] == "ok"
    wait_idle(portal, "demo")
    assert len(scanner.calls()) == 2  # the cancelled run never started
    # A later request gets a new run, not the cancelled one.
    assert scan(portal, "demo", trigger="hook") not in (running, queued)


def test_cancel_escalates_to_sigkill(
    portal: TestClient,
    env: SimpleNamespace,
    scanner: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runner_mod, "CANCEL_GRACE_SEC", 0.3)
    local_project(portal, env, "demo")
    first_scan(portal, "demo")
    scanner.configure(ignore_term=True)
    scanner.hold.touch()
    running = scan(portal, "demo", trigger="hook")
    wait_for(lambda: len(scanner.calls()) == 2)

    assert cancel(portal, "demo", running).status_code == 202
    assert wait_run(portal, "demo", running, timeout=10)["status"] == "cancelled"


def test_cancel_refuses_finished_unknown_and_foreign_runs(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    local_project(portal, env, "demo")
    local_project(portal, env, "other")
    done = first_scan(portal, "demo")["id"]

    finished = cancel(portal, "demo", done)
    assert finished.status_code == 409
    assert "already ended (ok)" in finished.json()["error"]
    assert cancel(portal, "demo", 9999).status_code == 404
    assert cancel(portal, "other", done).status_code == 404  # another project's run
    assert run_by_id(portal, "demo", done)["status"] == "ok"


def test_cancel_after_the_runner_stopped_is_unavailable(
    env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    runner = ScanRunner()
    with client_for(runner) as client:
        client.post("/api/portal/setup", json={"display_name": "Tess"})
        local_project(client, env, "demo")
        done = first_scan(client, "demo")["id"]
    with pytest.raises(RunnerUnavailable):
        anyio.run(partial(runner.cancel, 1, done, may_cancel_full=True))


# ---------------------------------------------------------------------------
# The quick / full split, gated under the runner lock (M2f-1 plan section 4.5)
# ---------------------------------------------------------------------------


def _project_ref(slug: str) -> SimpleNamespace:
    """What :meth:`ScanRunner.request_scan` reads of a bound project."""
    with portal_db.get_session() as session:
        row = session.exec(select(Project).where(Project.slug == slug)).one()
        return SimpleNamespace(id=row.id, source=row.source)


def _request(client: TestClient, slug: str, **kwargs: Any) -> int:
    """``request_scan`` on the portal's own loop (no route, no role)."""
    runner = client.app.state.portal.runner
    kwargs.setdefault("principal", None)
    return client.portal.call(
        partial(runner.request_scan, _project_ref(slug), **kwargs)
    )


def _cancel(  # noqa: ANN202
    client: TestClient,
    slug: str,
    run_id: int,
    *,
    may_cancel_full: bool,
    by: int | None = None,
):
    runner = client.app.state.portal.runner
    return client.portal.call(
        partial(
            runner.cancel,
            _project_ref(slug).id,
            run_id,
            may_cancel_full=may_cancel_full,
            by=by,
        )
    )


def _forge_request(client: TestClient, slug: str) -> int:
    """A GitHub-only run, queued as the local refresh and the webhook queue it."""
    runner = client.app.state.portal.runner
    return client.portal.call(
        partial(
            runner._request,
            _project_ref(slug).id,
            kind="scan",
            trigger="forge",
            analyze=False,
            requested_by=None,
            scan_requested=True,
            may_spend=False,
        )
    )


def _scan_marks(slug: str) -> tuple[str | None, str | None]:
    with portal_db.get_session() as session:
        project = session.exec(select(Project).where(Project.slug == slug)).one()
        return project.last_scan_at, project.last_scanned_head


def test_an_ok_forge_run_is_not_the_last_scan(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    """Plan 84, decision R7: it fetched GitHub data; it scanned no commit."""
    root = local_project(portal, env, "demo")
    first = first_scan(portal, "demo")
    assert "coverage" in first["summary"]
    scanned_at, scanned_head = _scan_marks("demo")
    assert scanned_at and scanned_head
    commit(root, "x = 2\n")  # HEAD moves: the forge run must not record it

    run = wait_run(portal, "demo", _forge_request(portal, "demo"))

    assert (run["status"], run["trigger"], run["kind"]) == ("ok", "forge", "scan")
    assert runner_flags(scanner.calls()[-1]) == ["--github-only"]
    assert "coverage" not in run["summary"]  # no hourly point on the chart
    assert _scan_marks("demo") == (scanned_at, scanned_head)
    listed = portal.get("/api/projects/demo").json()
    assert listed["last_scan_at"] == scanned_at


# ---------------------------------------------------------------------------
# The hourly GitHub refresh (local mode, plan 84)
# ---------------------------------------------------------------------------

GITHUB_ORIGIN = "https://github.com/acme/demo.git"
GITHUB_TOKEN_VALUE = "ghp_project0123456789"


def _crawled(root: Path, slug: str, **minutes_ago: float) -> None:
    """Replace the project's crawl dates: ``pull_request=90`` is 90 minutes ago."""
    now = datetime.now(timezone.utc)
    with use_project(manual_ctx(root, slug)), project_session() as session:
        session.exec(delete(ForgeCrawlState))
        for kind, minutes in minutes_ago.items():
            stamp = (now - timedelta(minutes=minutes)).isoformat(timespec="seconds")
            session.add(ForgeCrawlState(kind=kind, repo="acme/demo", crawled_at=stamp))


def _refreshable(
    portal: TestClient,
    env: SimpleNamespace,
    *,
    origin: str | None = GITHUB_ORIGIN,
    forge: str = "auto",
    token: str | None = GITHUB_TOKEN_VALUE,
) -> Path:
    """A scanned local project ``demo`` that the refresh can fetch for."""
    root = local_project(portal, env, "demo")
    if origin:
        _github_origin(root, origin)
    _set_forge(portal, forge, token)
    first_scan(portal, "demo")
    return root


def _refresh(portal: TestClient) -> None:
    portal.portal.call(portal.app.state.portal.runner.refresh_forge)


def _triggers(portal: TestClient, slug: str = "demo") -> list[str]:
    """Every run's trigger, oldest first."""
    return [r["trigger"] for r in sorted(runs(portal, slug), key=lambda r: r["id"])]


@pytest.mark.parametrize("exit_code", [0, 1])
def test_the_refresh_queues_one_forge_run_for_a_due_project(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace, exit_code: int
) -> None:
    """Criterion 13: one run, then none inside the hour, whatever its result."""
    _refreshable(portal, env)  # no crawl date: never crawled, so due
    scanner.configure(exit=exit_code)

    _refresh(portal)

    assert _triggers(portal) == ["initial", "forge"]
    run = wait_idle(portal, "demo")[0]
    assert (run["trigger"], run["kind"]) == ("forge", "scan")
    assert run["status"] == ("ok" if exit_code == 0 else "failed")
    call = scanner.calls()[-1]
    assert runner_flags(call) == ["--github-only"]
    assert call["env"].get("GH_TOKEN") == GITHUB_TOKEN_VALUE

    # The fake child wrote no crawl date, so the data is still "old": only
    # the last attempt keeps the next passes from queueing 96 runs a day.
    _refresh(portal)
    _refresh(portal)
    assert _triggers(portal) == ["initial", "forge"]

    # An hour after that start it is tried again.
    runner = portal.app.state.portal.runner
    (pid,) = runner._forge_started
    runner._forge_started[pid] -= runner_mod.LOCAL_FORGE_INTERVAL_SEC + 1
    _refresh(portal)
    assert _triggers(portal) == ["initial", "forge", "forge"]
    wait_idle(portal, "demo")


@pytest.mark.parametrize(
    ("ages", "due"),
    [
        ({"pull_request": 90, "issue": 90}, True),
        ({"pull_request": 5, "issue": 90}, True),  # the older one decides
        ({"pull_request": 5, "issue": 5}, False),
        ({"pull_request": 59}, False),
        ({"pull_request": 61}, True),
    ],
)
def test_the_refresh_goes_by_the_age_of_the_crawl(
    portal: TestClient,
    env: SimpleNamespace,
    scanner: SimpleNamespace,
    ages: dict[str, float],
    due: bool,
) -> None:
    root = _refreshable(portal, env)
    _crawled(root, "demo", **ages)
    _refresh(portal)
    assert ("forge" in _triggers(portal)) is due
    wait_idle(portal, "demo")


@pytest.mark.parametrize(
    ("origin", "forge", "token"),
    [
        (GITHUB_ORIGIN, "auto", None),  # no token
        (GITHUB_ORIGIN, "off", GITHUB_TOKEN_VALUE),  # GitHub access off
        ("https://gitlab.com/acme/demo.git", "auto", GITHUB_TOKEN_VALUE),
        (None, "auto", GITHUB_TOKEN_VALUE),  # no remote at all
    ],
)
def test_the_refresh_skips_a_project_that_cannot_fetch(
    portal: TestClient,
    env: SimpleNamespace,
    scanner: SimpleNamespace,
    origin: str | None,
    forge: str,
    token: str | None,
) -> None:
    _refreshable(portal, env, origin=origin, forge=forge, token=token)
    _refresh(portal)
    assert _triggers(portal) == ["initial"]


def test_the_refresh_reads_the_remote_the_project_names(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    """The child's own rule: ``[scan].remote``, not always ``origin``."""
    root = _refreshable(portal, env, origin="https://gitlab.com/acme/demo.git")
    _git(root, "remote", "add", "upstream", GITHUB_ORIGIN)
    _refresh(portal)
    assert _triggers(portal) == ["initial"]

    response = portal.put(
        "/api/projects/demo/config",
        json={"config": {"scan": {"forge": "auto", "remote": "upstream"}}},
    )
    assert response.status_code == 200, response.text
    _refresh(portal)
    assert _triggers(portal) == ["initial", "forge"]
    wait_idle(portal, "demo")


def test_the_refresh_skips_a_project_that_was_never_scanned(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    _refreshable(portal, env)
    with portal_db.get_session() as session:
        project = session.exec(select(Project).where(Project.slug == "demo")).one()
        project.last_scanned_head = None
        session.add(project)
    _refresh(portal)
    assert _triggers(portal) == ["initial"]


def test_the_refresh_skips_a_project_whose_folder_is_gone(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    root = _refreshable(portal, env)
    root.rename(root.with_name("moved"))
    _refresh(portal)
    assert _triggers(portal) == ["initial"]


def test_the_refresh_skips_a_project_that_is_being_removed(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    _refreshable(portal, env)
    runner = portal.app.state.portal.runner
    pid = _project_ref("demo").id
    with runner._claims:
        runner._removing.add(pid)
    try:
        _refresh(portal)
    finally:
        with runner._claims:
            runner._removing.discard(pid)
    assert _triggers(portal) == ["initial"]


def test_the_refresh_skips_a_project_with_a_run_in_the_queue(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    """A request merged into a waiting hook run would fetch nothing."""
    _refreshable(portal, env)
    scanner.hold.touch()
    held = scan(portal, "demo", trigger="hook")
    wait_for(lambda: run_by_id(portal, "demo", held)["status"] == "running")
    _refresh(portal)
    assert _triggers(portal) == ["initial", "hook"]
    scanner.hold.unlink()
    wait_run(portal, "demo", held)

    # Not recorded as an attempt: the next pass queues it.
    _refresh(portal)
    assert _triggers(portal) == ["initial", "hook", "forge"]
    wait_idle(portal, "demo")


def test_a_refresh_lost_to_a_hook_run_is_queued_again(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    """The forge request waits for a slot, a commit hook merges into it, nothing is fetched."""
    _refreshable(portal, env)
    runner = portal.app.state.portal.runner
    runner.max_concurrent = 0  # every request waits
    _refresh(portal)
    (pending,) = [r for r in runs(portal, "demo") if r["status"] == "queued"]
    assert pending["trigger"] == "forge"
    assert scan(portal, "demo", trigger="hook") == pending["id"]  # merged
    runner.max_concurrent = 2
    portal.portal.call(runner._dispatch)
    merged = wait_run(portal, "demo", pending["id"])
    assert merged["trigger"] == "hook"
    assert "--github-only" not in runner_flags(scanner.calls()[-1])
    assert runner._forge_started == {}  # no forge run started

    _refresh(portal)
    assert _triggers(portal) == ["initial", "hook", "forge"]
    wait_idle(portal, "demo")


def test_one_failing_project_does_not_stop_the_refresh(
    portal: TestClient,
    env: SimpleNamespace,
    scanner: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _refreshable(portal, env)
    other = local_project(portal, env, "other")
    _github_origin(other, "https://github.com/acme/other.git")
    put = portal.put(
        "/api/projects/other/config",
        json={
            "config": {"scan": {"forge": "auto"}},
            "secrets": {"github_token": "ghp_other0123456789"},
        },
    )
    assert put.status_code == 200, put.text
    first_scan(portal, "other")
    runner = portal.app.state.portal.runner
    broken = _project_ref("demo").id
    real = runner._forge_due

    def due(project_id: int) -> bool:
        if project_id == broken:
            raise RuntimeError("secret text of the failure")
        return real(project_id)

    monkeypatch.setattr(runner, "_forge_due", due)
    with caplog.at_level("WARNING", logger=runner_mod.__name__):
        _refresh(portal)
    assert _triggers(portal) == ["initial"]
    assert _triggers(portal, "other") == ["initial", "forge"]
    assert (
        f"project {broken}: the GitHub refresh check failed (RuntimeError)"
        in caplog.text
    )
    assert "secret text" not in caplog.text
    wait_idle(portal, "other")


def test_the_refresh_skips_a_project_that_refuses_the_request(
    portal: TestClient,
    env: SimpleNamespace,
    scanner: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A removal that started between the checks and the request."""
    _refreshable(portal, env)
    runner = portal.app.state.portal.runner
    asked: list[int] = []

    async def refuse(project_id: int, **kwargs: Any) -> int:
        asked.append(project_id)
        raise ProjectBusy("being removed")

    monkeypatch.setattr(runner, "_request", refuse)
    _refresh(portal)  # no error
    assert asked == [_project_ref("demo").id]
    assert _triggers(portal) == ["initial"]


def test_the_refresh_does_nothing_outside_local_mode(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    _refreshable(portal, env)
    state = portal.app.state.portal
    state.mode = "production"
    try:
        _refresh(portal)
    finally:
        state.mode = "local"
    assert _triggers(portal) == ["initial"]


def test_the_refresh_never_creates_a_missing_database(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    _refreshable(portal, env)
    db_path = history_db("demo")
    assert db_path.is_file()
    db_path.unlink()
    _refresh(portal)
    assert not db_path.exists()
    assert _triggers(portal) == ["initial"]


def test_the_poll_loop_refreshes_at_its_start_and_after_each_catch_up(
    env: SimpleNamespace, scanner: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock()
    runner = ScanRunner(sleep=clock.sleep)
    passes: list[str] = []

    async def refresh() -> None:
        passes.append("refresh")
        if len(passes) == 1:
            raise RuntimeError("the poller must survive this")

    monkeypatch.setattr(runner, "refresh_forge", refresh)
    with client_for(runner) as client:
        client.post("/api/portal/setup", json={"display_name": "Tess"})
        wait_for(lambda: clock.requested == [900])
        assert passes == ["refresh"]  # once before the first sleep

        async def broken_catch_up() -> None:
            raise RuntimeError("catch-up failed")

        monkeypatch.setattr(runner, "catch_up", broken_catch_up)
        clock.advance()
        wait_for(lambda: len(clock.requested) == 2)
        assert passes == ["refresh", "refresh"]  # a failed catch-up skips nothing


def test_an_ok_forge_run_is_the_github_tokens_last_use() -> None:
    assert "forge" in routes_mod.GITHUB_RUN_TRIGGERS


def test_a_request_that_would_spend_needs_may_spend(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    local_project(portal, env, "demo")
    forget_first_scan("demo")
    # The first scan is forced to `initial` (no analyze), so a body-less
    # request without the right passes: the gate runs after the forcing.
    first = _request(portal, "demo", trigger=None, analyze=None, may_spend=False)
    assert wait_run(portal, "demo", first)["trigger"] == "initial"

    for trigger, analyze in (
        (None, None),  # body-less: `manual` = full
        ("manual", None),
        ("manual", True),
        ("describe", None),
    ):
        with pytest.raises(ScanForbidden):
            _request(portal, "demo", trigger=trigger, analyze=analyze, may_spend=False)
    # Nothing queued: the newest run is still `first` (then the Initialize's).
    assert [r["id"] for r in runs(portal, "demo")][:1] == [first]
    assert len(runs(portal, "demo")) == 2

    quick = _request(portal, "demo", trigger="manual", analyze=False, may_spend=False)
    assert wait_run(portal, "demo", quick)["analyze"] is False
    full = _request(portal, "demo", trigger="manual", analyze=None, may_spend=True)
    assert wait_run(portal, "demo", full)["analyze"] is True


def test_cancelling_a_full_run_needs_may_cancel_full(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    local_project(portal, env, "demo")
    first_scan(portal, "demo")
    scanner.hold.touch()
    running = _request(portal, "demo", trigger="manual", analyze=None, may_spend=True)
    wait_for(lambda: len(scanner.calls()) == 2)

    with pytest.raises(ScanForbidden):  # a running full scan
        _cancel(portal, "demo", running, may_cancel_full=False)
    quick = _request(portal, "demo", trigger="manual", analyze=False, may_spend=False)
    assert _cancel(portal, "demo", quick, may_cancel_full=False) == "queued"

    # A full request merged into a queued quick run makes it a full one.
    queued = _request(portal, "demo", trigger="manual", analyze=False, may_spend=False)
    merged = _request(portal, "demo", trigger="manual", analyze=True, may_spend=True)
    assert merged == queued
    with pytest.raises(ScanForbidden):
        _cancel(portal, "demo", queued, may_cancel_full=False)
    assert run_by_id(portal, "demo", queued)["status"] == "queued"
    assert _cancel(portal, "demo", queued, may_cancel_full=True) == "queued"
    assert _cancel(portal, "demo", running, may_cancel_full=True) == "running"
    scanner.hold.unlink()
    assert wait_run(portal, "demo", running)["status"] == "cancelled"


def test_a_failing_outcome_write_is_logged_and_the_job_still_ends(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """With the database gone at shutdown, recording a run must not hang or raise."""
    spec = runner_mod._Pending(
        run_id=7,
        project_id=1,
        kind="scan",
        trigger="manual",
        analyze=False,
        requested_by=None,
        scan_requested=False,
    )
    job = runner_mod._Job(spec=spec)
    runner = ScanRunner()
    monkeypatch.setattr(
        runner, "_execute_inner", lambda job: ("ok", {}, runner_mod.redactor([]))
    )

    def _gone(*_: object) -> None:
        raise RuntimeError("database connection lost")

    monkeypatch.setattr(runner_mod, "_finish_run", _gone)
    # A CLI test may have configured `whygraph` logging not to propagate.
    monkeypatch.setattr(logging.getLogger("whygraph"), "propagate", True)
    with caplog.at_level("ERROR", logger=runner_mod.__name__):
        runner._execute(job)
    assert job.done.is_set()
    assert "could not record run 7" in caplog.text


# ---------------------------------------------------------------------------
# Usage from the scan child (M2f-2 plan sections 0.2 #6, #7 and 4.5)
# ---------------------------------------------------------------------------


def _pending(requested_by: int | None, analyze: bool) -> _Pending:
    return _Pending(
        run_id=1,
        project_id=1,
        kind="scan",
        trigger="manual" if analyze else "hook",
        analyze=analyze,
        requested_by=requested_by,
        scan_requested=True,
    )


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        ((5, False), (7, True), 7),  # a contributor's quick + an admin's describe
        ((5, False), (6, False), 5),  # two quick: the first requester
        ((None, False), (7, True), 7),  # system + full: the full requester
        ((7, True), (5, False), 7),  # the full run's requester stays
        ((7, True), (8, True), 7),  # two full: the first
        ((None, False), (6, False), 6),  # system + quick: first non-null
        ((5, False), (None, True), 5),  # a system full keeps the requester
    ],
)
def test_merge_attributes_the_run_to_the_first_requester_who_asked_for_analysis(
    first: tuple[int | None, bool],
    second: tuple[int | None, bool],
    expected: int,
) -> None:
    pending = _pending(*first)
    pending.merge(
        kind="scan",
        trigger="manual",
        analyze=second[1],
        requested_by=second[0],
        scan_requested=True,
    )
    assert pending.requested_by == expected
    assert pending.analyze is (first[1] or second[1])


def _scoped(
    scope: str | None, analyze: bool = True, trigger: str | None = None
) -> _Pending:
    """A pending run in the effective scope ``scope`` (a ``"full"`` one is a Full rescan)."""
    if scope == "full":
        return _Pending(1, 1, "scan", "manual", True, 5, True, estimate=EST)
    if scope in ("core", "core_commits"):
        return _Pending(
            1, 1, "scan", "describe", True, 5, True, estimate=EST, describe_scope=scope
        )
    if scope == "all":
        return _Pending(1, 1, "scan", "describe", True, 5, True, estimate=EST)
    return _Pending(1, 1, "scan", trigger or "manual", False, 5, True)


@pytest.mark.parametrize(
    ("queued", "incoming", "result", "estimate", "by"),
    [
        (None, "core", "core", "incoming", 9),
        (None, "all", None, "incoming", 9),
        (None, None, None, "kept", 5),
        ("core", "core", "core", "kept", 5),
        ("core", None, "core", "kept", 5),
        ("core", "all", None, "incoming", 9),  # widened: even a None estimate
        ("core", "full", None, "incoming", 9),
        ("all", "core", None, "kept", 5),
        ("full", "core", None, "kept", 5),  # a queued Full rescan is all
        ("all", "all", None, "kept", 5),
        ("all", None, None, "kept", 5),
        # Describe core without the file slices is the narrowest scope.
        (None, "core_commits", "core_commits", "incoming", 9),
        ("core_commits", "core_commits", "core_commits", "kept", 5),
        ("core_commits", None, "core_commits", "kept", 5),
        ("core_commits", "core", "core", "incoming", 9),  # widened
        ("core_commits", "all", None, "incoming", 9),
        ("core_commits", "full", None, "incoming", 9),
        ("core", "core_commits", "core", "kept", 5),
        ("all", "core_commits", None, "kept", 5),
    ],
)
def test_merge_by_effective_scope(
    queued: str | None, incoming: str | None, result: str | None, estimate: str, by: int
) -> None:
    pending = _scoped(queued)
    before = pending.estimate
    analyze = incoming is not None
    scope = incoming if incoming in ("core", "core_commits") else None
    trigger = "describe" if incoming in ("core", "core_commits", "all") else "manual"
    new = OTHER_EST if incoming is not None else None
    if queued == "core" and incoming in ("all", "full"):
        new = None  # the widening request may have no estimate at all
    pending.merge(
        kind="scan",
        trigger=trigger,
        analyze=analyze,
        requested_by=9,
        scan_requested=True,
        estimate=new,
        scope=scope,
    )
    assert pending.describe_scope == result
    assert pending.estimate == (new if estimate == "incoming" else before)
    assert pending.requested_by == by
    assert pending.analyze is (queued is not None or analyze)


def test_a_none_scope_takes_the_first_estimate_offered() -> None:
    pending = _scoped("all")
    pending.estimate = None
    pending.merge(
        kind="scan",
        trigger="describe",
        analyze=True,
        requested_by=9,
        scan_requested=True,
        estimate=OTHER_EST,
    )
    assert pending.estimate == OTHER_EST and pending.requested_by == 5


def test_a_describe_scope_round_trips_through_the_queued_summary() -> None:
    pending = _scoped("core")
    row = ScanRun(project_id=1, kind="scan", trigger="describe", analyze=True)
    row.summary = runner_mod._queued_summary(pending)
    assert json.loads(row.summary)["describe_scope"] == "core"
    assert runner_mod._queued_scope(row) == "core"
    # Missing key = all; a stray key on a run that does not analyze is ignored.
    row.summary = runner_mod._queued_summary(_scoped("all"))
    assert runner_mod._queued_scope(row) is None
    row.summary = runner_mod._queued_summary(_scoped("core_commits"))
    assert runner_mod._queued_scope(row) == "core_commits"
    row.summary = json.dumps({"describe_scope": "bogus"})
    assert runner_mod._queued_scope(row) is None
    row.summary = json.dumps({"describe_scope": "core"})
    row.analyze = False
    assert runner_mod._queued_scope(row) is None


GOOD_USAGE: dict[str, Any] = {
    "type": "usage",
    "task": "analyze",
    "model_served": "claude-opus-4-7",
    "input_tokens": 1000,
    "output_tokens": 100,
    "cache_read_tokens": None,
    "cache_write_tokens": None,
    "reasoning_tokens": None,
    "provider_cost_usd": None,
    "subject": "a" * 40,
    "duration_ms": 12,
}


def test_a_usage_event_takes_provider_and_model_from_the_runner() -> None:
    rec = parse_usage_event(
        {**GOOD_USAGE, "provider_cost_usd": 0.5},
        provider="openrouter",
        model_requested="anthropic/claude-opus-4-7",
    )
    assert rec is not None
    assert (rec.provider, rec.model_requested) == (
        "openrouter",
        "anthropic/claude-opus-4-7",
    )
    assert (rec.task, rec.subject, rec.provider_cost_usd) == ("analyze", "a" * 40, 0.5)
    # Every count may be null; only `type` and `task` are required.
    assert (
        parse_usage_event(
            {"type": "usage", "task": "analyze"}, provider="p", model_requested="m"
        )
        is not None
    )


@pytest.mark.parametrize(
    "bad",
    [
        {"provider": "anthropic"},  # attribution and pricing come from the runner
        {"model_requested": "x"},
        {"project_id": 2},
        {"user_id": 2},
        {"org_id": 2},
        {"cost_usd": 0.1},
        {"task": "chat"},
        {"task": None},
        {"input_tokens": -1},
        {"input_tokens": 4_000_001},
        {"input_tokens": "100"},
        {"input_tokens": True},
        {"input_tokens": 1.5},
        {"cache_read_tokens": 4_000_001},
        {"cache_write_tokens": -5},
        {"output_tokens": 400_001},
        {"reasoning_tokens": 400_001},
        {"subject": "s" * 201},
        {"subject": 5},
        {"model_served": "m" * 201},
        {"provider_cost_usd": 25.01},
        {"provider_cost_usd": -0.01},
        {"provider_cost_usd": "1"},
        {"provider_cost_usd": True},
        {"provider_cost_usd": float("nan")},
        {"provider_cost_usd": float("inf")},
        {"duration_ms": -1},
        {"duration_ms": "5"},
    ],
)
def test_a_malformed_usage_event_is_rejected(bad: dict[str, Any]) -> None:
    assert (
        parse_usage_event({**GOOD_USAGE, **bad}, provider="p", model_requested="m")
        is None
    )


def test_the_run_usage_total_and_its_cost_source() -> None:
    def row(source: str, cost: str | None) -> UsageRow:
        return UsageRow(
            org_id=1,
            project_id=1,
            project_slug="demo",
            project_name="demo",
            actor_kind="system",
            user_id=None,
            actor_label="System",
            source="scan",
            task="analyze",
            provider="anthropic",
            model_requested="m",
            key_scope="none",
            cost_source=source,
            created_at="2026-10-07T00:00:00+00:00",
            input_tokens=10,
            output_tokens=None,
            cost_usd=None if cost is None else Decimal(cost),
        )

    total = runner_mod._UsageTotal()
    assert total.summary() == {
        "calls": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cost_usd": 0.0,
        "cost_source": None,
    }
    total.add(row("estimated", "0.25"))
    total.add(row("estimated", "0.5"))
    assert total.summary()["cost_source"] == "estimated"
    total.add(row("unpriced", None))
    assert total.summary() == {
        "calls": 3,
        "input_tokens": 30,
        "output_tokens": 0,
        "cost_usd": 0.75,
        "cost_source": "estimated",  # mixed sources
    }
    only_provider = runner_mod._UsageTotal()
    only_provider.add(row("provider", "0.1"))
    assert only_provider.summary()["cost_source"] == "provider"


def _scan_rows(state: Any, run_id: int | None = None) -> list[UsageEvent]:
    assert state.usage_writer.flush()
    with portal_db.get_session() as session:
        query = select(UsageEvent).order_by(UsageEvent.id)
        if run_id is not None:
            query = query.where(UsageEvent.scan_run_id == run_id)
        rows = session.exec(query).all()
        for row in rows:
            session.expunge(row)
        return list(rows)


def _ids(slug: str = "demo") -> SimpleNamespace:
    with portal_db.get_session() as session:
        project = session.exec(select(Project).where(Project.slug == slug)).one()
        tess = session.exec(select(User).where(User.display_name == "Tess")).one()
        return SimpleNamespace(
            project_id=project.id, org_id=project.org_id, tess=tess.id
        )


def _uid(user_id: int) -> str:
    with portal_db.get_session() as session:
        user = session.get(User, user_id)
        assert user is not None
        return user.uid


def _usage_events(*subjects: str, **extra: Any) -> str:
    return json.dumps(
        [{**GOOD_USAGE, "subject": s, **extra} for s in subjects], separators=(",", ":")
    )


def test_scan_usage_is_attributed_to_the_requester_and_kept_out_of_events(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    local_project(portal, env, "demo")
    ids = _ids()
    with portal_db.get_session() as session:
        put_secret(
            session,
            kind=LLM_API_KEY,
            value="sk-test-key",
            provider="anthropic",
            org_id=ids.org_id,
        )
    state = portal.app.state.portal
    state.contexts.invalidate()
    first_scan(portal, "demo")

    # A structure-only run's child has no key, so its events are dropped.
    scanner.configure(usage=_usage_events("h" * 40))
    scanner.hold.touch()
    running = scan(portal, "demo", trigger="hook")
    wait_for(lambda: len(scanner.calls()) == 2)
    # The follow-up: a system (hook) request, then a member's full one.
    scanner.configure(
        usage=_usage_events("a" * 40, "b" * 40),
        result_extra=json.dumps({"usage": {"calls": 999, "cost_usd": 0}}),
    )
    pending = scan(portal, "demo", trigger="hook")
    assert scan(portal, "demo", trigger="manual") == pending
    assert run_by_id(portal, "demo", pending)["requested_by"]["label"] == "Tess"
    scanner.hold.unlink()
    hook_run = wait_run(portal, "demo", running)
    run = wait_run(portal, "demo", pending)
    assert run["status"] == "ok"

    assert _scan_rows(state, running) == []  # spending nothing writes nothing
    assert hook_run["summary"]["usage"]["calls"] == 0
    rows = _scan_rows(state, pending)
    assert [r.subject for r in rows] == ["a" * 40, "b" * 40]
    provider, model = Config().model_for("analyze")
    for row in rows:
        assert (row.org_id, row.project_id, row.project_slug) == (
            ids.org_id,
            ids.project_id,
            "demo",
        )
        assert (row.actor_kind, row.user_id, row.actor_label) == (
            "member",
            ids.tess,
            "Tess",
        )
        assert (row.source, row.task, row.scan_run_id) == ("scan", "analyze", pending)
        assert (row.provider, row.model_requested) == (provider, model)
        assert (row.key_scope, row.cost_source) == ("org", "estimated")
        assert row.cost_usd == Decimal("0.0075")  # 1000 in x $5 + 100 out x $25
    # The child's own `usage` in its result is overwritten by the runner's total.
    assert run["summary"]["usage"] == {
        "calls": 2,
        "input_tokens": 2000,
        "output_tokens": 200,
        "cost_usd": 0.015,
        "cost_source": "estimated",
    }
    assert state.spend.spent(ids.org_id, user_id=ids.tess) == Decimal("0.015")

    # Never in the events file, so never in the SSE stream.
    for run_id in (running, pending):
        lines = (env.data / "runs" / f"{run_id}.jsonl").read_text().splitlines()
        assert lines and all(json.loads(line)["type"] != "usage" for line in lines)
    response = portal.get(f"/api/projects/demo/scans/{pending}/events")
    data = [
        json.loads(f["data"])["type"]
        for f in _frames(response.text)
        if f.get("event") is None
    ]
    assert "usage" not in data and data[-1] == "result"


def test_scan_usage_lands_in_the_summary_of_failed_and_cancelled_runs(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    local_project(portal, env, "demo")
    state = portal.app.state.portal
    first_scan(portal, "demo")

    scanner.configure(usage=_usage_events("a" * 40), exit=1)
    failed = wait_run(portal, "demo", scan(portal, "demo", trigger="manual"))
    assert failed["status"] == "failed"
    assert failed["summary"]["usage"]["calls"] == 1
    assert failed["summary"]["usage"]["cost_source"] == "estimated"

    scanner.configure(usage=_usage_events("b" * 40, "c" * 40))
    scanner.hold.touch()
    running = scan(portal, "demo", trigger="manual")
    wait_for(lambda: len(_scan_rows(state, running)) == 2)
    assert cancel(portal, "demo", running).status_code == 202
    cancelled = wait_run(portal, "demo", running)
    assert cancelled["status"] == "cancelled"
    assert cancelled["summary"]["cancelled_by"] == "user"
    assert cancelled["summary"]["usage"]["calls"] == 2
    assert cancelled["summary"]["usage"]["input_tokens"] == 2000


def test_scan_usage_is_capped_per_run_and_per_event(
    portal: TestClient,
    env: SimpleNamespace,
    scanner: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    local_project(portal, env, "demo")
    state = portal.app.state.portal
    first_scan(portal, "demo")
    monkeypatch.setattr(runner_mod, "USAGE_EVENTS_PER_RUN", 2)
    monkeypatch.setattr(runner_mod, "USAGE_MAX_COST_USD", Decimal("0.001"))
    monkeypatch.setattr(logging.getLogger("whygraph"), "propagate", True)
    bad = {**GOOD_USAGE, "provider": "openai"}
    scanner.configure(
        usage=json.dumps([bad, bad, *[{**GOOD_USAGE, "subject": s} for s in "xyz"]])
    )

    with caplog.at_level("WARNING", logger=runner_mod.__name__):
        run = wait_run(portal, "demo", scan(portal, "demo", trigger="manual"))

    rows = _scan_rows(state, run["id"])
    # Two malformed events count toward the cap too: nothing past it is taken.
    assert rows == []
    assert run["summary"]["usage"]["calls"] == 0
    assert caplog.text.count("malformed") == 1  # logged once per run
    assert caplog.text.count("more than 2 usage events") == 1

    caplog.clear()
    scanner.configure(usage=_usage_events("x" * 40, "y" * 40, "z" * 40))
    with caplog.at_level("WARNING", logger=runner_mod.__name__):
        run = wait_run(portal, "demo", scan(portal, "demo", trigger="manual"))
    rows = _scan_rows(state, run["id"])
    assert [r.subject for r in rows] == ["x" * 40, "y" * 40]
    assert {r.cost_usd for r in rows} == {Decimal("0.001")}  # 0.0075 capped
    assert run["summary"]["usage"]["cost_usd"] == 0.002
    assert caplog.text.count("more than 2 usage events") == 1


def test_a_recovered_merged_run_is_attributed_to_the_full_requester(
    env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    with client_for() as client:
        client.post("/api/portal/setup", json={"display_name": "Tess"})
        local_project(client, env, "demo")
        first_scan(client, "demo")
    ids = _ids()
    with portal_db.get_session() as session:
        ada = User(display_name="Ada")
        session.add(ada)
        session.flush()
        ada_id = ada.id
    quick = _insert_run(ids.project_id, "scan", "manual", False, ada_id)
    full = _insert_run(ids.project_id, "scan", "describe", True, ids.tess)

    (spec,) = _recover_queued()
    assert (spec.run_id, spec.requested_by, spec.analyze) == (quick, ids.tess, True)
    with portal_db.get_session() as session:
        assert session.get(ScanRun, quick).requested_by == ids.tess
        assert session.get(ScanRun, full).status == "cancelled"
        # Back to queued, so the next start recovers it and runs it.
        session.get(ScanRun, quick).status = "queued"

    scanner.configure(usage=_usage_events("a" * 40))
    with client_for() as client:
        run = wait_run(client, "demo", quick)
        assert run["status"] == "ok"
        (row,) = _scan_rows(client.app.state.portal, quick)
    assert (row.user_id, row.actor_label, row.actor_kind) == (
        ids.tess,
        "Tess",
        "member",
    )
    assert run["summary"]["usage"]["calls"] == 1


# ---------------------------------------------------------------------------
# Run state: queue time, canceller, the estimate and coverage snapshots
# (M2f-3 plan sections 0.3 #10-#13, 4.10, 4.11)
# ---------------------------------------------------------------------------

EST = {
    "commits": 3,
    "model": {"provider": "anthropic", "model": "claude-test"},
    "cost_usd": 0.5,
    "cost_low_usd": 0.25,
    "cost_high_usd": 0.75,
    "prices_as_of": "2026-10-01",
    "missing_key": False,
}
OTHER_EST = {**EST, "commits": 9, "cost_usd": 1.5}


def _row(run_id: int) -> ScanRun:
    with portal_db.get_session() as session:
        run = session.get(ScanRun, run_id)
        assert run is not None
        session.expunge(run)
        return run


def _queued(run_id: int) -> dict | None:
    summary = _row(run_id).summary
    return json.loads(summary) if summary else None


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        ((False, None), (True, EST), EST),  # a full request makes it full: takes it
        ((True, EST), (False, OTHER_EST), EST),  # a quick one merged in: kept
        ((True, EST), (True, OTHER_EST), EST),  # never recomputed
        ((True, None), (True, EST), EST),  # a full run without one takes one
        ((False, None), (False, EST), None),  # quick + quick: none
    ],
)
def test_merge_keeps_or_takes_the_estimate(
    first: tuple[bool, dict | None],
    second: tuple[bool, dict | None],
    expected: dict | None,
) -> None:
    pending = _pending(None, first[0])
    pending.estimate = first[1]
    pending.merge(
        kind="scan",
        trigger="manual",
        analyze=second[0],
        requested_by=None,
        scan_requested=True,
        estimate=second[1],
    )
    assert pending.estimate == expected


def test_a_full_run_stores_its_estimate_at_enqueue_and_keeps_it(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    local_project(portal, env, "demo")
    forget_first_scan("demo")
    # The first-scan forcing turns the request structure-only: no estimate.
    forced = _request(
        portal, "demo", trigger=None, analyze=None, may_spend=True, estimate=EST
    )
    run = wait_run(portal, "demo", forced)
    assert (run["trigger"], run["analyze"]) == ("initial", False)
    assert "estimate" not in run["summary"]
    assert _row(forced).queued_at is not None

    # Body-less (a manual run is full), explicit and describe: all keep it.
    for trigger, analyze in ((None, None), ("manual", True), ("describe", None)):
        run_id = _request(
            portal,
            "demo",
            trigger=trigger,
            analyze=analyze,
            may_spend=True,
            estimate=EST,
        )
        run = wait_run(portal, "demo", run_id)
        assert run["status"] == "ok" and run["analyze"] is True
        assert run["summary"]["estimate"] == EST
    # A quick request carries none.
    quick = _request(
        portal, "demo", trigger="manual", analyze=False, may_spend=True, estimate=EST
    )
    assert "estimate" not in wait_run(portal, "demo", quick)["summary"]

    # Queued behind a held run: stored on the queued row, merged as section 0.3 #10.
    running = _queue_behind_a_held_scan(portal, scanner, "demo")
    quick = _request(portal, "demo", trigger="manual", analyze=False, may_spend=True)
    assert _queued(quick) is None
    full = _request(
        portal, "demo", trigger="manual", analyze=True, may_spend=True, estimate=EST
    )
    assert full == quick and _queued(full) == {
        "estimate": EST
    }  # taken when it turns full
    again = _request(
        portal,
        "demo",
        trigger="describe",
        analyze=None,
        may_spend=True,
        estimate=OTHER_EST,
    )
    later_quick = _request(
        portal, "demo", trigger="hook", analyze=None, may_spend=False
    )
    assert again == later_quick == full
    assert _queued(full) == {"estimate": EST}  # never recomputed
    queued_row = _row(full)
    assert queued_row.queued_at is not None and queued_row.started_at is None
    scanner.hold.unlink()
    assert wait_run(portal, "demo", running)["status"] == "ok"
    done = wait_run(portal, "demo", full)
    assert done["status"] == "ok" and done["summary"]["estimate"] == EST

    # A failed full run keeps it too.
    scanner.configure(exit=1)
    failed = _request(
        portal, "demo", trigger="describe", analyze=None, may_spend=True, estimate=EST
    )
    run = wait_run(portal, "demo", failed)
    assert run["status"] == "failed" and run["summary"]["estimate"] == EST


def test_cancel_records_the_canceller_and_keeps_the_estimate(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    local_project(portal, env, "demo")
    first_scan(portal, "demo")
    tess = _ids().tess
    scanner.hold.touch()
    running = _request(
        portal, "demo", trigger="manual", analyze=None, may_spend=True, estimate=EST
    )
    wait_for(lambda: len(scanner.calls()) == 2)
    queued = _request(portal, "demo", trigger="hook", analyze=None, may_spend=False)
    full = _request(
        portal,
        "demo",
        trigger="describe",
        analyze=None,
        may_spend=True,
        estimate=OTHER_EST,
    )
    assert full == queued

    # Cancelled while queued: the summary keeps the estimate, the column the user.
    assert _cancel(portal, "demo", queued, may_cancel_full=True, by=tess) == "queued"
    row = _row(queued)
    assert row.status == "cancelled" and row.cancelled_by == tess
    assert json.loads(row.summary) == {"cancelled_by": "user", "estimate": OTHER_EST}

    # Cancelled while running: the same, written when the child exits.
    assert _cancel(portal, "demo", running, may_cancel_full=True, by=tess) == "running"
    scanner.hold.unlink()
    run = wait_run(portal, "demo", running)
    assert run["status"] == "cancelled"
    assert run["summary"]["cancelled_by"] == "user"
    assert run["summary"]["estimate"] == EST
    assert _row(running).cancelled_by == tess

    # The route records the caller; the run routes return it as a person.
    scanner.hold.touch()
    held = _request(portal, "demo", trigger="hook", analyze=None, may_spend=False)
    wait_for(lambda: len(scanner.calls()) == 3)
    assert cancel(portal, "demo", held).status_code == 202
    scanner.hold.unlink()
    assert wait_run(portal, "demo", held)["status"] == "cancelled"
    assert _row(held).cancelled_by == tess
    by = portal.get(f"/api/projects/demo/scans/{held}").json()["cancelled_by"]
    assert by == {"uid": _uid(tess), "label": "Tess"}

    # Without a canceller the column stays NULL (and the payload says System).
    scanner.hold.touch()
    held = _request(portal, "demo", trigger="hook", analyze=None, may_spend=False)
    wait_for(lambda: len(scanner.calls()) == 4)
    assert _cancel(portal, "demo", held, may_cancel_full=True) == "running"
    scanner.hold.unlink()
    assert wait_run(portal, "demo", held)["cancelled_by"] is None
    assert _row(held).cancelled_by is None


def test_a_budget_stop_records_no_canceller(env: SimpleNamespace) -> None:
    with client_for() as client:
        client.post("/api/portal/setup", json={"display_name": "Tess"})
        project_id = legacy_github_project(env, "demo")
    tess = _ids().tess
    for stop_reason, expected in (("budget", None), (None, tess)):
        run_id = _insert_run(project_id, "scan", "manual", True, tess)
        job = runner_mod._Job(spec=_pending(tess, True))
        job.spec.run_id = run_id
        job.cancelled, job.cancelled_by, job.stop_reason = True, tess, stop_reason
        runner_mod._finish_run(
            job, "cancelled", {"cancelled_by": "x"}, "2026-10-09T00:00:00+00:00"
        )
        row = _row(run_id)
        assert (row.status, row.cancelled_by) == ("cancelled", expected)
        assert row.finished_at == "2026-10-09T00:00:00+00:00"


def test_recover_queued_restores_the_estimate(
    env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    with client_for() as client:
        client.post("/api/portal/setup", json={"display_name": "Tess"})
        local_project(client, env, "demo")
        local_project(client, env, "other")
        first_scan(client, "demo")
        first_scan(client, "other")
    ids, other = _ids(), _ids("other")
    # One queued full run with its estimate.
    full = _insert_run(
        ids.project_id,
        "scan",
        "describe",
        True,
        ids.tess,
        summary=json.dumps({"estimate": EST}),
    )
    # A quick run with a full one folded into it at recovery: it takes the estimate.
    quick = _insert_run(other.project_id, "scan", "hook", False, None)
    folded = _insert_run(
        other.project_id,
        "scan",
        "manual",
        True,
        ids.tess,
        summary=json.dumps({"estimate": OTHER_EST}),
    )
    specs = {spec.run_id: spec for spec in _recover_queued()}
    assert specs[full].estimate == EST
    assert specs[quick].estimate == OTHER_EST and specs[quick].analyze is True
    assert _queued(full) == {"estimate": EST}
    assert _queued(quick) == {"estimate": OTHER_EST}
    assert _row(folded).status == "cancelled"
    assert _row(full).queued_at is not None
    # A quick row cannot carry one, whatever its summary says.
    quick_row = ScanRun(
        project_id=ids.project_id,
        trigger="hook",
        analyze=False,
        summary=json.dumps({"estimate": EST}),
    )
    assert runner_mod._queued_estimate(quick_row) is None


def test_portal_summary_keys_cannot_come_from_the_child(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    local_project(portal, env, "demo")
    first = first_scan(portal, "demo")
    # The first scan's coverage snapshot: the project's live counts at its end.
    assert first["summary"]["coverage"] == {
        **portal.get("/api/projects/demo").json()["stats"],
        "at": first["finished_at"],
    }
    forged = {
        "coverage": {"commits": 999},
        "estimate": {"cost_usd": 0},
        "cloned": True,
        "scanned": True,
        "usage": {"calls": 999},
        "describe_scope": "core",
    }
    scanner.configure(result_extra=json.dumps(forged))
    run = wait_run(portal, "demo", scan(portal, "demo", trigger="hook"))
    summary = run["summary"]
    assert summary["status"] == "ok"  # the rest of the child's result is kept
    assert (
        summary["coverage"]["commits"] == 0
        and summary["coverage"]["at"] == run["finished_at"]
    )
    assert summary["usage"]["calls"] == 0
    for key in ("estimate", "cloned", "scanned", "describe_scope"):
        assert key not in summary


def test_execute_sets_portal_keys_after_the_sync_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sync's own summary is merged before the child's: it cannot set them either."""
    spec = runner_mod._Pending(
        run_id=7,
        project_id=1,
        kind="sync",
        trigger="manual",
        analyze=True,
        requested_by=None,
        scan_requested=True,
        estimate=EST,
        describe_scope="core",
    )
    runner = ScanRunner()
    recorded: list[tuple[str, dict]] = []

    def inner(job: Any) -> tuple[str, dict, Any]:
        job.scanned = True
        forged = {
            "moved": True,
            "estimate": OTHER_EST,
            "coverage": {},
            "cloned": True,
            "describe_scope": "forged",
        }
        return "ok", {**forged, "scanned": False}, runner_mod.redactor([])

    monkeypatch.setattr(runner, "_execute_inner", inner)
    monkeypatch.setattr(
        runner_mod,
        "_finish_run",
        lambda job, status, summary, now=None: recorded.append((status, summary)),
    )
    runner._execute(runner_mod._Job(spec=spec))
    ((status, summary),) = recorded
    assert status == "ok"
    assert summary["moved"] is True and summary["scanned"] is True
    assert summary["estimate"] == EST
    assert summary["describe_scope"] == "core"
    assert (
        "coverage" not in summary and "cloned" not in summary
    )  # no state: no snapshot


# ---------------------------------------------------------------------------
# The run routes and the history API (M2f-3 plan sections 4.11, 6.2 #3)
# ---------------------------------------------------------------------------


def _add_run(
    project_id: int,
    *,
    kind: str = "scan",
    trigger: str = "manual",
    analyze: bool = False,
    status: str = "ok",
    by: int | None = None,
    cancelled_by: int | None = None,
    summary: str | dict | None = None,
) -> int:
    """Insert a finished run row directly (the runner never sees it)."""
    with portal_db.get_session() as session:
        run = ScanRun(
            project_id=project_id,
            kind=kind,
            trigger=trigger,
            analyze=analyze,
            status=status,
            requested_by=by,
            cancelled_by=cancelled_by,
            queued_at="2026-10-09T10:00:00+00:00",
            started_at="2026-10-09T10:00:01+00:00",
            finished_at="2026-10-09T10:01:00+00:00",
            summary=summary if not isinstance(summary, dict) else json.dumps(summary),
        )
        session.add(run)
        session.flush()
        assert run.id is not None
        return run.id


def test_run_history_filters_pages_and_shapes(
    portal: TestClient, env: SimpleNamespace
) -> None:
    local_project(portal, env, "demo")
    local_project(portal, env, "other")
    ids = _ids()
    tess = {"uid": _uid(ids.tess), "label": "Tess"}
    usage = {"calls": 2, "cost_usd": 0.4, "cost_source": "provider"}
    full = _add_run(
        ids.project_id,
        analyze=True,
        by=ids.tess,
        summary={"status": "ok", "usage": usage, "estimate": EST},
    )
    hook = _add_run(ids.project_id, trigger="hook", status="failed")
    fetched = _add_run(ids.project_id, kind="sync", trigger="sync", summary={})
    synced = _add_run(
        ids.project_id, kind="sync", trigger="push", summary={"scanned": True}
    )
    broken = _add_run(
        ids.project_id,
        kind="sync",
        trigger="reconcile",
        status="cancelled",
        summary="not json {",
    )
    stopped = _add_run(
        ids.project_id,
        trigger="describe",
        analyze=True,
        status="cancelled",
        by=ids.tess,
        cancelled_by=ids.tess,
        summary={"cancelled_by": "user"},
    )
    mine = [stopped, broken, synced, fetched, hook, full]
    base = "/api/projects/demo/scans"

    def listed(**query: Any) -> list[int]:
        response = portal.get(base, params=query)
        assert response.status_code == 200, response.text
        return [r["id"] for r in response.json()["runs"] if r["id"] in mine]

    assert listed() == mine  # newest first
    assert listed(status="failed") == [hook]
    assert listed(status="ok,failed") == [synced, fetched, hook, full]
    assert listed(trigger="sync,push") == [synced, fetched]
    assert listed(type="full") == [stopped, full]
    # A sync that only fetched (a non-JSON summary counts as not scanned) ...
    assert listed(type="sync") == [broken, fetched]
    # ... and one that went on to scan is quick, like any structure-only scan.
    assert listed(type="quick") == [synced, hook]
    assert listed(requester=tess["uid"]) == [stopped, full]
    assert listed(requester="system") == [broken, synced, fetched, hook]
    assert listed(requester="no-such-uid") == []
    assert listed(type="full", status="cancelled", requester=tess["uid"]) == [stopped]

    # The Run shape: people as {uid, label}, System as null; cost for an admin.
    rows = {r["id"]: r for r in portal.get(base).json()["runs"]}
    assert rows[full]["requested_by"] == tess
    assert rows[full]["cancelled_by"] is None
    assert rows[full]["queued_at"] == "2026-10-09T10:00:00+00:00"
    assert (rows[full]["cost_usd"], rows[full]["estimate_usd"]) == (0.4, 0.5)
    assert rows[full]["summary"]["usage"] == usage
    assert rows[full]["summary"]["estimate"] == EST
    assert rows[stopped]["cancelled_by"] == tess
    assert (rows[stopped]["cost_usd"], rows[stopped]["estimate_usd"]) == (None, None)
    assert rows[hook]["requested_by"] is None
    assert rows[broken]["summary"] is None
    # GET /scans/{id}: the same Run; another project's run is not found.
    assert portal.get(f"{base}/{full}").json() == rows[full]
    missing = portal.get(f"/api/projects/other/scans/{full}")
    assert missing.status_code == 404
    assert missing.json() == {"error": f"run {full} not found"}

    # Paging: `next` is the next page's `before`, null on the last page.
    paged = [
        _add_run(ids.project_id, trigger="poll", status="interrupted") for _ in range(5)
    ]
    query = {"status": "interrupted", "limit": "2"}
    first = portal.get(base, params=query).json()
    assert [r["id"] for r in first["runs"]] == [paged[4], paged[3]]
    assert first["next"] == paged[3]
    second = portal.get(base, params={**query, "before": first["next"]}).json()
    assert [r["id"] for r in second["runs"]] == [paged[2], paged[1]]
    last = portal.get(base, params={**query, "before": second["next"]}).json()
    assert ([r["id"] for r in last["runs"]], last["next"]) == ([paged[0]], None)
    # The default page is 50 runs.
    for _ in range(50):
        _add_run(ids.project_id, trigger="poll", status="interrupted")
    page = portal.get(base, params={"status": "interrupted"}).json()
    assert len(page["runs"]) == 50 and page["next"] is not None

    for query, code in [
        ({"limit": "0"}, "bad_filter"),
        ({"limit": "101"}, "bad_filter"),
        ({"limit": "ten"}, "bad_filter"),
        ({"status": "done"}, "bad_filter"),
        ({"status": "ok,done"}, "bad_filter"),
        ({"trigger": "cron"}, "bad_filter"),
        ({"type": "scan"}, "bad_filter"),  # `type` is not the `kind` field
        ({"requester": "x" * 500}, "bad_filter"),
        ({"before": "abc"}, "bad_cursor"),
        ({"before": "0"}, "bad_cursor"),
        ({"before": "-3"}, "bad_cursor"),
        ({"before": "²"}, "bad_cursor"),
    ]:
        response = portal.get(base, params=query)
        assert response.status_code == 422, (query, response.text)
        assert response.json()["code"] == code, query


def test_post_scan_stores_the_describe_estimate(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    local_project(portal, env, "demo")
    # The first scan is forced structure-only: no estimate on it.
    assert "estimate" not in first_scan(portal, "demo")["summary"]
    for body in ({}, {"trigger": "describe"}, {"trigger": "manual", "analyze": True}):
        run = wait_run(portal, "demo", scan(portal, "demo", **body))
        estimate = run["summary"]["estimate"]
        assert set(estimate) == {
            "commits",
            "model",
            "cost_usd",
            "cost_low_usd",
            "cost_high_usd",
            "prices_as_of",
            "missing_key",
        }, body
        assert estimate["model"]["provider"] == "anthropic"
        assert estimate["missing_key"] == "anthropic"
        assert run["estimate_usd"] == estimate["cost_usd"]
    for body in ({"trigger": "manual", "analyze": False}, {"trigger": "hook"}):
        run = wait_run(portal, "demo", scan(portal, "demo", **body))
        assert "estimate" not in run["summary"], body
        assert run["estimate_usd"] is None


def test_post_scan_scope_is_core_only_for_describe(
    portal: TestClient,
    env: SimpleNamespace,
    scanner: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local_project(portal, env, "demo")
    first_scan(portal, "demo")
    # `scope` on any other trigger is a plain 422 with no new code, queues nothing.
    for body in ({"scope": "core"}, {"trigger": "manual", "scope": "all"}):
        refused = portal.post("/api/projects/demo/scans", json=body)
        assert refused.status_code == 422, body
        assert refused.json()["error"] == "invalid request", body
        assert "code" not in refused.json(), body
    assert (
        portal.post(
            "/api/projects/demo/scans", json={"trigger": "describe", "scope": "x"}
        ).status_code
        == 422
    )
    assert len(portal.get("/api/projects/demo/scans").json()["runs"]) == 1

    # No completed core pass: a core run stores no estimate, never the all one.
    run = wait_run(
        portal, "demo", scan(portal, "demo", trigger="describe", scope="core")
    )
    assert run["summary"]["describe_scope"] == "core"
    assert "estimate" not in run["summary"] and run["estimate_usd"] is None
    assert runner_flags(scanner.calls()[-1]) == ["--describe-core"]

    # With a core figure, the core figure is stored.
    real = routes_mod._scan_estimate

    def with_core(*args: Any, **kwargs: Any) -> dict:
        body = real(*args, **kwargs)
        body["core"] = {**body, "commits": 7, "core": None}
        return body

    monkeypatch.setattr(routes_mod, "_scan_estimate", with_core)
    run = wait_run(
        portal, "demo", scan(portal, "demo", trigger="describe", scope="core")
    )
    assert run["summary"]["estimate"]["commits"] == 7

    # Without the file slices: its own figure, scope and flags.
    def with_lean_core(*args: Any, **kwargs: Any) -> dict:
        body = with_core(*args, **kwargs)
        body["core"]["commits_only"] = {**body["core"], "commits": 4}
        return body

    monkeypatch.setattr(routes_mod, "_scan_estimate", with_lean_core)
    run = wait_run(
        portal, "demo", scan(portal, "demo", trigger="describe", scope="core_commits")
    )
    assert run["summary"]["describe_scope"] == "core_commits"
    assert run["summary"]["estimate"]["commits"] == 4
    assert runner_flags(scanner.calls()[-1]) == [
        "--describe-core",
        "--skip-file-slices",
    ]
    run = wait_run(
        portal, "demo", scan(portal, "demo", trigger="describe", scope="all")
    )
    assert "describe_scope" not in run["summary"]
    assert run["summary"]["estimate"]["commits"] != 7
    assert runner_flags(scanner.calls()[-1]) == []


def test_run_routes_answer_for_an_uninitialized_project(
    portal: TestClient, env: SimpleNamespace
) -> None:
    root = make_repo(env.shared, "fresh")
    assert add_local(portal, root)["project"]["slug"] == "fresh"
    base = "/api/projects/fresh/scans"
    assert portal.get(base).json() == {"runs": [], "next": None}
    for response in (
        portal.get(f"{base}/1"),
        portal.get(f"{base}/1/events"),
        portal.get(f"{base}/1/log"),
        portal.post(f"{base}/1/cancel"),
    ):
        assert response.status_code == 404, response.text
    refused = portal.post(base)
    assert refused.status_code == 409
    assert refused.json()["code"] == "not_initialized"
    assert not (root / ".whygraph" / "whygraph.db").exists()
    assert not history_db("fresh").exists()


# ---------------------------------------------------------------------------
# Discard an unfinished code index after a cancelled run (plan 65 section 4.7)
# ---------------------------------------------------------------------------


def _mark_index(root: Path, state: str) -> Path:
    import sqlite3

    db = root / ".codegraph" / "codegraph.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS project_metadata (key TEXT PRIMARY KEY, value TEXT)"
    )
    conn.execute(
        "INSERT OR REPLACE INTO project_metadata VALUES ('index_state', ?)", (state,)
    )
    conn.commit()
    conn.close()
    return db


def _cancelled_run(portal: TestClient, scanner: SimpleNamespace) -> None:
    scanner.hold.touch()
    running = scan(portal, "demo", trigger="hook")
    wait_for(lambda: len(scanner.calls()) == 2)
    assert cancel(portal, "demo", running).status_code == 202
    assert wait_run(portal, "demo", running)["status"] == "cancelled"
    scanner.hold.unlink()


def test_a_cancelled_run_discards_an_unfinished_index(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    root = local_project(portal, env, "demo")
    first_scan(portal, "demo")
    db = _mark_index(root, "indexing")
    _cancelled_run(portal, scanner)
    assert not db.exists()


def test_a_cancelled_run_keeps_a_complete_index(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    root = local_project(portal, env, "demo")
    first_scan(portal, "demo")
    db = _mark_index(root, "complete")
    _cancelled_run(portal, scanner)
    assert db.is_file()


def test_an_ok_run_does_not_discard(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    root = local_project(portal, env, "demo")
    first_scan(portal, "demo")
    db = _mark_index(root, "indexing")
    assert (
        wait_run(portal, "demo", scan(portal, "demo", trigger="hook"))["status"] == "ok"
    )
    assert db.is_file()


def test_the_discard_skips_when_the_writer_lock_is_held(
    portal: TestClient, env: SimpleNamespace, scanner: SimpleNamespace
) -> None:
    from whygraph.services.codegraph import writer_lock

    root = local_project(portal, env, "demo")
    first_scan(portal, "demo")
    db = _mark_index(root, "indexing")
    with writer_lock(root, wait=0) as held:
        assert held
        _cancelled_run(portal, scanner)
    assert db.is_file()


def test_the_discard_waits_for_a_live_codegraph_lock(
    portal: TestClient,
    env: SimpleNamespace,
    scanner: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runner_mod, "CODEGRAPH_LOCK_WAIT_SEC", 0.3)
    root = local_project(portal, env, "demo")
    first_scan(portal, "demo")
    db = _mark_index(root, "indexing")
    lock = root / ".codegraph" / "codegraph.lock"
    lock.write_text(str(os.getpid()))  # alive: the wait times out, nothing removed
    _cancelled_run(portal, scanner)
    assert db.is_file()
    lock.write_text("2147483646")  # not alive: proceeds
    _cancelled_run(portal, scanner)
    assert not db.exists()


def test_the_lock_file_wait(tmp_path: Path) -> None:
    from whygraph.portal.runner import _codegraph_lock_released

    (tmp_path / ".codegraph").mkdir()
    assert _codegraph_lock_released(tmp_path, 0.2) is True  # absent
    lock = tmp_path / ".codegraph" / "codegraph.lock"
    lock.write_text("2147483646")
    assert _codegraph_lock_released(tmp_path, 0.2) is True  # dead PID
    lock.write_text(str(os.getpid()))
    assert _codegraph_lock_released(tmp_path, 0.3) is False  # live PID
    lock.write_text("garbage")
    assert _codegraph_lock_released(tmp_path, 0.3) is False  # unparseable: wait


def test_stream_reads_frames_off_the_event_loop(
    env: SimpleNamespace,
    scanner: SimpleNamespace,
    portal: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Plan 65 step 7: ``_stream`` reads the run file in a worker thread."""
    import asyncio

    import whygraph.portal.runner as runner_mod

    on_loop: list[bool] = []
    real = runner_mod._read_frames

    def spy(path: Path, pos: int):
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:
            on_loop.append(False)
        return real(path, pos)

    monkeypatch.setattr(runner_mod, "_read_frames", spy)
    root = make_repo(env.shared, "demo")
    seed_codegraph(root)
    portal.post("/api/projects", json={"source": "local", "path": str(root)})
    init = portal.post("/api/projects/demo/init", json={"agents": []}).json()
    run_id = init["initial_run_id"]
    with portal.stream("GET", f"/api/projects/demo/scans/{run_id}/events") as r:
        for _ in r.iter_text():
            pass
    assert on_loop and not any(on_loop)


# ---------------------------------------------------------------------------
# The embedding sync: which scan ends ask for one (plan 75 section 5.6)
# ---------------------------------------------------------------------------


def _ended(trigger: str = "hook", **fields: Any) -> _Job:
    """A job that ran the scanner on a local project, as it is when it ends."""
    spec = _Pending(
        run_id=1,
        project_id=7,
        kind="scan",
        trigger=trigger,
        analyze=False,
        requested_by=None,
        scan_requested=True,
    )
    return _Job(spec=spec, **{"scanned": True, "source": "local", **fields})


@pytest.mark.parametrize(
    "trigger", ["hook", "poll", "push", "sync", "reconcile", "manual", "describe"]
)
def test_an_ok_scan_asks_for_an_embedding_sync(trigger: str) -> None:
    assert embed_after_scan(_ended(trigger), "ok") is True


@pytest.mark.parametrize(
    ("job", "status"),
    [
        (_ended("initial"), "ok"),  # the first scan never calls an LLM
        (_ended("forge"), "ok"),  # --github-only
        (_ended(source="platform"), "ok"),  # --codegraph-only
        (_ended("manual", downgraded=True), "ok"),  # the budget is spent
        (_ended(scanned=False), "ok"),  # a sync that found nothing new
        (_ended(), "failed"),
        (_ended(), "cancelled"),
        (_ended(), "interrupted"),
    ],
)
def test_these_scan_ends_never_ask_for_an_embedding_sync(
    job: _Job, status: str
) -> None:
    assert embed_after_scan(job, status) is False


def test_the_scan_end_asks_by_project_id_and_never_fails_a_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.portal import search_index

    asked: list[tuple] = []

    def request_sync(state: Any, project_id: int, *, reason: str, user: Any = None):
        asked.append((state, project_id, reason, user))
        raise RuntimeError("the sync could not start")

    monkeypatch.setattr(search_index, "request_sync", request_sync)
    runner = ScanRunner()
    runner._embed_after(_ended(), "ok")  # never started: no state, no request
    assert asked == []
    state = SimpleNamespace()
    runner._state = state  # type: ignore[assignment]
    runner._embed_after(_ended("initial"), "ok")
    runner._embed_after(_ended(), "failed")
    assert asked == []
    runner._embed_after(_ended(), "ok")  # the error is swallowed
    assert asked == [(state, 7, "scan", None)]


def test_is_held_reads_removals_and_held_orgs() -> None:
    runner = ScanRunner()
    assert runner.is_held(7) is False and runner.is_held(7, 3) is False
    runner._removing.add(7)
    assert runner.is_held(7) is True and runner.is_held(8) is False
    runner._removing.clear()
    runner._deleting_orgs[3] = "suspended"
    assert runner.is_held(7) is False  # the org is not named
    assert runner.is_held(7, 3) is True and runner.is_held(7, 4) is False


def test_a_removal_and_an_org_hold_stop_the_embedding_sync_first(
    portal: TestClient, env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from whygraph.portal import search_index

    local_project(portal, env, "demo")
    first_scan(portal, "demo")
    runner = portal.app.state.portal.runner
    with portal_db.get_session() as session:
        project = session.exec(select(Project).where(Project.slug == "demo")).one()
        project_id, org_id = project.id, project.org_id
    stopped: list[tuple[set[int], float]] = []
    monkeypatch.setattr(
        search_index, "stop", lambda ids, *, wait: stopped.append((set(ids), wait))
    )
    runner.org_delete_wait = 3.0
    with runner.reserve_removal(project_id):
        assert stopped == [({project_id}, 3.0)]
        assert runner.is_held(project_id) is True

    async def hold_org() -> None:
        async with runner.reserve_projects(org_id, reason="suspended") as ids:
            assert ids == {project_id}
            assert stopped[1:] == [({project_id}, 3.0)]
            assert runner.is_held(project_id, org_id) is True

    portal.portal.call(hold_org)
    assert runner.is_held(project_id, org_id) is False


def test_an_org_hold_gives_the_runs_their_whole_wait_after_the_embedding_stop(
    portal: TestClient, env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from whygraph.portal import search_index

    local_project(portal, env, "demo")
    first_scan(portal, "demo")
    runner = portal.app.state.portal.runner
    with portal_db.get_session() as session:
        project = session.exec(select(Project).where(Project.slug == "demo")).one()
        project_id, org_id = project.id, project.org_id
    runner.org_delete_wait = 0.6

    def release_request() -> None:
        with runner._claims:
            runner._requesting.pop(project_id, None)

    def slow_stop(ids: set[int], *, wait: float) -> None:
        # A sync that ends its batch late in its wait, and a run request
        # that is past the org check and needs a moment more.
        with runner._claims:
            runner._requesting[project_id] = 1
        time.sleep(0.5)
        threading.Timer(0.3, release_request).start()

    monkeypatch.setattr(search_index, "stop", slow_stop)

    async def hold_org() -> None:
        # 0.5 s for the sync, then 0.3 s for the request: each inside its
        # own wait of 0.6 s. One deadline for both would refuse the hold.
        async with runner.reserve_projects(org_id) as ids:
            assert ids == {project_id}

    try:
        portal.portal.call(hold_org)
    finally:
        release_request()
    assert runner.is_held(project_id, org_id) is False
