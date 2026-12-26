"""Tests for the portal's scan child, ``python -m whygraph.scan.child``.

Pins the phase *sequencing* - Phase 1 (git + GitHub, concurrent) -> Phase 2
(pr-origins) -> Phase 3 (authors, which needs Phase 2's rows) -> Phase 4
(analyze, the LLM long pole, last and alone) - and its numbering across
every flag combination, the JSONL event contract (``start`` first with
``phase_total``, one ``phase`` event per phase, ``task`` events, ``usage``
events, a closing ``result`` with the ``codegraph`` block), the exit codes,
the refusals (no ``WHYGRAPH_CONFIG_JSON``, a full scan with no
``whygraph_db``, a malformed config), and the stderr run log.

The crawlers are mostly stubbed, so no git / GitHub / LLM / CodeGraph work
runs in-process; one test runs a real child against a fixture repo.
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Iterator

import pytest

from whygraph import core
from whygraph.core.config import Config
from whygraph.core.usage import current_usage_sink, record_usage
from whygraph.db import ensure_initialized
from whygraph.db import engine as db_engine
from whygraph.scan import child
from whygraph.scan.codegraph_crawler import CodeGraphCrawler
from whygraph.scan.json_progress import JsonUsageSink
from whygraph.services.codegraph import GUARD_STAMP_RELPATH, CodeGraphBootstrapError
from whygraph.services.codegraph.bootstrap import GUARD_VERSION
from whygraph.services.llm import LlmError
from whygraph.services.llm.types import CompletionResponse


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


def _make_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test User")
    _git(root, "config", "commit.gpgsign", "false")
    (root / "a.txt").write_text("hello\n")
    _git(root, "add", "a.txt")
    _git(root, "commit", "-q", "-m", "first")
    return root


def _events(text: str) -> list[dict]:
    """Parse every stdout line as JSON - a spliced or stray line raises."""
    return [json.loads(line) for line in text.splitlines() if line.strip()]


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A temp git repo (no GitHub remote) as ``cwd``, with a fresh config cache."""
    root = _make_repo(tmp_path / "repo")
    monkeypatch.chdir(root)
    monkeypatch.delenv("WHYGRAPH_CONFIG_JSON", raising=False)
    core._reset_config()
    try:
        yield root
    finally:
        core._reset_config()


@pytest.fixture
def isolated_db(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Path]:
    """A migrated DB outside the repo, named by the config the child is handed.

    ``core._config`` alone is not enough: the child refuses to run unless
    ``WHYGRAPH_CONFIG_JSON`` is set, so the env var names the same DB.
    """
    db_path = tmp_path / "history" / "whygraph.db"
    monkeypatch.setenv(
        "WHYGRAPH_CONFIG_JSON", json.dumps({"whygraph_db": str(db_path)})
    )
    monkeypatch.setattr(core, "_config", Config(whygraph_db=db_path))
    db_engine._reset_engine()
    ensure_initialized()
    try:
        yield db_path
    finally:
        db_engine._reset_engine()


class _DummyClient:
    """A resolved GitHub client so Phase 1's GitHub + Phase 2 pr-origins run."""

    owner = "acme"
    name = "widgets"
    pull_requests: tuple = ()
    issues: tuple = ()


class _DummyDescriptor:
    """Non-None descriptor so the LLM phase runs (probe not exercised)."""

    @classmethod
    def from_config(cls, _cfg: object) -> "_DummyDescriptor":
        return cls()


_CLASSES = {
    "GitCrawler": "git",
    "GitHubCrawler": "github",
    "PROriginEnricher": "pr-origins",
    "AuthorResolver": "authors",
    "PlansCrawler": "plans",
    "CodeGraphCrawler": "codegraph",
    "TagCrawler": "tags",
    "CoreCrawler": "core",
}


def _stub(
    name: str,
    order: list[tuple[str, str]] | None = None,
    *,
    fail: bool = False,
    on_init=None,  # noqa: ANN001
) -> type:
    """A crawler stand-in: records start / join order, reports a 2-step task."""

    class _Stub:
        constructed = 0
        last_kwargs: dict | None = None

        def __init__(self, progress: object, **kwargs: object) -> None:
            type(self).constructed += 1
            type(self).last_kwargs = kwargs
            self.name = name
            self.error: BaseException | None = None
            self.warning = None
            self.summary = f"{name} ok"
            self._progress = progress
            self._task = progress.add_task(name, total=2)  # type: ignore[attr-defined]
            self._thread: threading.Thread | None = None
            if on_init is not None:
                on_init(self)

        def _work(self) -> None:
            self._progress.update(self._task, advance=1)  # type: ignore[attr-defined]
            self._progress.update(self._task, advance=1)  # type: ignore[attr-defined]
            if fail:
                self.error = RuntimeError("boom")

        def advance(self, n: int = 1, description: str | None = None) -> None:
            self._progress.update(  # type: ignore[attr-defined]
                self._task, advance=n, description=description
            )

        def start(self) -> None:
            if order is not None:
                order.append(("start", name))
            self._thread = threading.Thread(target=self._work)
            self._thread.start()

        def join(self, timeout: float | None = None) -> None:
            if order is not None:
                order.append(("join", name))
            assert self._thread is not None
            self._thread.join(timeout)

    return _Stub


def _patch_crawlers(
    monkeypatch: pytest.MonkeyPatch,
    order: list[tuple[str, str]] | None = None,
    *,
    failing: tuple[str, ...] = (),
) -> dict[str, type]:
    """Replace every crawler class the child touches with a stub."""
    stubs = {}
    for attr, name in _CLASSES.items():
        stubs[name] = _stub(name, order, fail=name in failing)
        monkeypatch.setattr(child, attr, stubs[name])
    # AnalyzeCrawler is imported lazily inside the child - patch its source.
    stubs["analyze"] = _stub("analyze", order, fail="analyze" in failing)
    monkeypatch.setattr("whygraph.scan.AnalyzeCrawler", stubs["analyze"])
    return stubs


def _with_github(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(child, "_select_github_client", lambda *a, **k: _DummyClient())


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, list[dict], str]:
    """``main(argv)`` -> (exit status, stdout events, stderr)."""
    status = child.main(list(argv))
    out, err = capsys.readouterr()
    return status, _events(out), err


def _idx(order: list[tuple[str, str]], event: tuple[str, str]) -> int:
    return order.index(event)


# --------------------------------------------------------------------------- #
# Phases
# --------------------------------------------------------------------------- #


def test_four_phases_run_in_order_with_llm_last(
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    order: list[tuple[str, str]] = []
    stubs = _patch_crawlers(monkeypatch, order)
    _with_github(monkeypatch)
    monkeypatch.setattr("whygraph.analyze.LlmDescriptor", _DummyDescriptor)

    status, events, _ = _run(capsys)

    assert status == 0
    # All seven crawlers constructed exactly once.
    for name in (
        "git",
        "github",
        "pr-origins",
        "authors",
        "plans",
        "analyze",
        "codegraph",
    ):
        assert stubs[name].constructed == 1, name

    # Numbered phase events for all five phases.
    assert [(e["phase"], e["title"]) for e in events if e["type"] == "phase"] == [
        (1, "Structural crawl"),
        (2, "PR-origin recovery"),
        (3, "Author identity"),
        (4, "Plans"),
        (5, "LLM descriptions"),
    ]

    # CodeGraph is a background task: started first, joined last.
    assert order[0] == ("start", "codegraph")
    assert order[-1] == ("join", "codegraph")

    # Phase 1 (git + github) both start before Phase 2 (pr-origins).
    assert _idx(order, ("start", "git")) < _idx(order, ("start", "pr-origins"))
    assert _idx(order, ("start", "github")) < _idx(order, ("start", "pr-origins"))
    # Phase 1 both joined before Phase 2 starts.
    assert _idx(order, ("join", "git")) < _idx(order, ("start", "pr-origins"))
    assert _idx(order, ("join", "github")) < _idx(order, ("start", "pr-origins"))
    # Author resolution runs after PR-origin recovery: an address can appear
    # only in the on_default_branch=0 rows Phase 2 writes.
    assert _idx(order, ("join", "pr-origins")) < _idx(order, ("start", "authors"))
    # Plans run after author resolution: they need Phase 1 and 2's commits
    # and PRs.
    assert _idx(order, ("join", "authors")) < _idx(order, ("start", "plans"))
    # LLM is strictly last and alone.
    assert _idx(order, ("join", "plans")) < _idx(order, ("start", "analyze"))

    assert events[-1]["type"] == "result" and events[-1]["status"] == "ok"


@pytest.mark.parametrize(
    ("flags", "remote", "titles"),
    [
        pytest.param(
            [],
            True,
            [
                "Structural crawl",
                "PR-origin recovery",
                "Author identity",
                "Plans",
                "LLM descriptions",
            ],
            id="default",
        ),
        pytest.param(
            ["--skip-analyze"],
            True,
            ["Structural crawl", "PR-origin recovery", "Author identity", "Plans"],
            id="skip-analyze",
        ),
        pytest.param(
            ["--no-remote"],
            False,
            ["Structural crawl", "Author identity", "Plans", "LLM descriptions"],
            id="no-remote",
        ),
        pytest.param(
            ["--no-remote", "--skip-analyze"],
            False,
            ["Structural crawl", "Author identity", "Plans"],
            id="no-remote-skip-analyze",  # the git-hook path
        ),
    ],
)
def test_phases_are_listed_and_numbered_across_flag_combinations(
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    remote: bool,
    titles: list[str],
) -> None:
    """``phase_total`` is computed, so every combination is pinned - a stale
    count would mislabel every phase. The ``start`` event names every phase
    up front, in run order."""
    stubs = _patch_crawlers(monkeypatch)
    if remote:
        _with_github(monkeypatch)
    monkeypatch.setattr("whygraph.analyze.LlmDescriptor", _DummyDescriptor)

    status, events, _ = _run(capsys, *flags)

    assert status == 0
    assert events[0] == {"type": "start", "phase_total": len(titles), "phases": titles}
    assert [e for e in events if e["type"] == "phase"] == [
        {"type": "phase", "phase": i, "title": t} for i, t in enumerate(titles, 1)
    ]
    # Author resolution and plans are local-only, so they run under every
    # combination.
    assert stubs["authors"].constructed == 1
    assert stubs["plans"].constructed == 1


def test_codegraph_only_start_event_sends_code_index(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("WHYGRAPH_CONFIG_JSON", "{}")
    _patch_crawlers(monkeypatch)

    status, events, _ = _run(capsys, "--codegraph-only")

    assert status == 0
    assert events[0] == {"type": "start", "phase_total": 1, "phases": ["Code index"]}


# --------------------------------------------------------------------------- #
# The event stream and exit codes
# --------------------------------------------------------------------------- #


def test_skip_analyze_no_remote_emits_three_phases_and_a_result(
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _patch_crawlers(monkeypatch)

    status, events, _ = _run(capsys, "--skip-analyze", "--no-remote")

    assert status == 0
    assert events[0] == {
        "type": "start",
        "phase_total": 3,
        "phases": ["Structural crawl", "Author identity", "Plans"],
    }
    assert events[-1]["type"] == "result"
    assert events[-1]["status"] == "ok"
    assert events[-1]["analyze_skipped"] == "--skip-analyze"
    assert {c["name"] for c in events[-1]["crawlers"]} == {
        "git",
        "authors",
        "plans",
        "codegraph",
    }
    # The stubs' tasks were reported, finishing at 2/2.
    tasks = [e for e in events if e["type"] == "task"]
    assert {t["name"] for t in tasks} == {"git", "authors", "plans", "codegraph"}
    assert all(
        [t for t in tasks if t["name"] == n][-1]["completed"] == 2
        for n in ("git", "authors", "plans", "codegraph")
    )


def test_failed_crawler_is_reported_in_result_and_exit_code(
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _patch_crawlers(monkeypatch, failing=("authors",))

    status, events, err = _run(capsys, "--skip-analyze", "--no-remote")

    assert status == 1
    assert events[-1]["type"] == "result"
    assert events[-1]["status"] == "failed"
    authors = next(c for c in events[-1]["crawlers"] if c["name"] == "authors")
    assert authors["status"] == "failed" and authors["error"] == "boom"
    assert "crawler 'authors' failed: boom" in err


def test_result_keeps_a_crawler_warning(
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``scripts/smoke.sh`` reads the CodeGraph "symbolic link" warning here."""
    _patch_crawlers(monkeypatch)

    def warn(crawler: object) -> None:
        crawler.warning = "refusing a symbolic link"  # type: ignore[attr-defined]

    monkeypatch.setattr(child, "CodeGraphCrawler", _stub("codegraph", on_init=warn))

    status, events, _ = _run(capsys, "--skip-analyze", "--no-remote")

    assert status == 0
    codegraph = next(c for c in events[-1]["crawlers"] if c["name"] == "codegraph")
    assert codegraph["warning"] == "refusing a symbolic link"
    assert events[-1]["codegraph"] == {
        "status": "failed",
        "error": "refusing a symbolic link",
        "index_state": None,
    }


@pytest.mark.parametrize(
    ("flags", "failing", "expected"),
    [
        ([], (), {"status": "ok", "files": None, "index_state": None}),
        (
            [],
            ("codegraph",),
            {"status": "failed", "error": "boom", "index_state": None},
        ),
        (["--no-codegraph"], (), {"status": "skipped"}),
    ],
)
def test_result_reports_the_codegraph_step(
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    failing: tuple[str, ...],
    expected: dict,
) -> None:
    """``summary.codegraph`` (portal-hosted CodeGraph plan, 4.2a / 4.2c)."""
    _patch_crawlers(monkeypatch, failing=failing)

    _, events, _ = _run(capsys, "--skip-analyze", "--no-remote", *flags)

    assert events[-1]["type"] == "result"
    assert events[-1]["codegraph"] == expected


def test_a_full_scan_result_carries_the_branch_status(
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Plan 64 - the checkout's branch status rides on a full scan's result."""
    _patch_crawlers(monkeypatch)

    _, events, _ = _run(capsys, "--skip-analyze", "--no-remote")

    assert events[-1]["branch"] == {
        "current": "main",
        "default": None,
        "ahead": None,
        "behind": None,
    }


def test_codegraph_only_and_github_only_results_have_no_branch(
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _patch_crawlers(monkeypatch)
    _with_github(monkeypatch)

    for flag in ("--codegraph-only", "--github-only"):
        _, events, _ = _run(capsys, flag)
        assert events[-1]["type"] == "result"
        assert "branch" not in events[-1], flag


def test_result_counts_the_indexed_files(
    isolated_db: Path,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import sqlite3

    (repo / ".codegraph").mkdir()
    with sqlite3.connect(repo / ".codegraph" / "codegraph.db") as conn:
        conn.execute("CREATE TABLE files (path TEXT)")
        conn.executemany("INSERT INTO files VALUES (?)", [("a.py",), ("b.py",)])
    _patch_crawlers(monkeypatch)

    _, events, _ = _run(capsys, "--skip-analyze", "--no-remote")

    assert events[-1]["codegraph"] == {
        "status": "ok",
        "files": 2,
        "index_state": None,
    }


def test_a_full_scan_refreshes_codegraph_under_the_writer_lock(
    isolated_db: Path,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``require_lock_dir=True`` always: no index write without the portal's lock."""
    stubs = _patch_crawlers(monkeypatch)
    # The runner names the project's source (plan 65: scratch builds).
    monkeypatch.setenv("WHYGRAPH_SCAN_SOURCE", "local")

    status, _, _ = _run(capsys, "--skip-analyze", "--no-remote")

    assert status == 0
    assert stubs["codegraph"].last_kwargs == {
        "project_root": repo,
        "image": None,
        "require_lock_dir": True,
        "source": "local",
    }


def test_a_codegraph_only_scan_is_strict_under_the_writer_lock(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("WHYGRAPH_CONFIG_JSON", "{}")
    stubs = _patch_crawlers(monkeypatch)
    monkeypatch.setenv("WHYGRAPH_SCAN_SOURCE", "platform")

    status, _, _ = _run(capsys, "--codegraph-only")

    assert status == 0
    assert stubs["codegraph"].last_kwargs == {
        "project_root": repo,
        "image": None,
        "strict": True,
        "require_lock_dir": True,
        "source": "platform",
    }


def test_no_scan_log_is_written(
    isolated_db: Path,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """D10: the run log (stderr) replaces ``scan.log``, in the repo and beside the DB."""
    _patch_crawlers(monkeypatch)

    status, _, _ = _run(capsys, "--skip-analyze", "--no-remote")

    assert status == 0
    assert not (repo / ".whygraph" / "scan.log").exists()
    assert not (isolated_db.parent / "scan.log").exists()


# --------------------------------------------------------------------------- #
# --skip-analyze and the descriptor probe
# --------------------------------------------------------------------------- #


@pytest.fixture
def no_github(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force the "origin is not a GitHub remote" branch."""
    monkeypatch.setattr(
        "whygraph.services.github.GitHubClient.for_repository",
        classmethod(lambda cls, _repo: None),
    )


def test_skip_analyze_bypasses_the_descriptor_probe(
    isolated_db: Path,
    no_github: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """With the flag set: no AnalyzeCrawler and no LlmDescriptor probe."""
    stubs = _patch_crawlers(monkeypatch)
    probe_calls = []

    class _RecordProbe:
        @classmethod
        def from_config(cls, cfg):  # noqa: ANN001
            probe_calls.append(cfg)
            return cls()

    monkeypatch.setattr("whygraph.analyze.LlmDescriptor", _RecordProbe)

    status, events, _ = _run(capsys, "--skip-analyze")

    assert status == 0
    assert stubs["git"].constructed == 1
    assert stubs["analyze"].constructed == 0
    assert probe_calls == []  # descriptor probe bypassed entirely
    assert events[-1]["analyze_skipped"] == "--skip-analyze"


def test_skip_analyze_tolerates_broken_analyze_config(
    isolated_db: Path,
    no_github: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A broken `[analyze]` provider must not block a flag-scan."""
    stubs = _patch_crawlers(monkeypatch)

    class _AlwaysFails:
        @classmethod
        def from_config(cls, _cfg):  # noqa: ANN001
            raise LlmError("provider 'broken' is not registered")

    monkeypatch.setattr("whygraph.analyze.LlmDescriptor", _AlwaysFails)

    status, _, _ = _run(capsys, "--skip-analyze")

    assert status == 0
    assert stubs["analyze"].constructed == 0


def test_a_failed_descriptor_probe_skips_the_llm_phase(
    isolated_db: Path,
    no_github: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stubs = _patch_crawlers(monkeypatch)

    class _AlwaysFails:
        @classmethod
        def from_config(cls, _cfg):  # noqa: ANN001
            raise LlmError("provider 'broken' is not registered")

    monkeypatch.setattr("whygraph.analyze.LlmDescriptor", _AlwaysFails)

    status, events, _ = _run(capsys)

    assert status == 0
    assert stubs["analyze"].constructed == 0
    assert events[0]["phases"] == ["Structural crawl", "Author identity", "Plans"]
    assert events[-1]["analyze_skipped"] == "provider 'broken' is not registered"


def test_scan_without_flag_still_constructs_analyze_crawler(
    isolated_db: Path,
    no_github: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Regression pin: default behaviour still runs the LLM phase."""
    stubs = _patch_crawlers(monkeypatch)
    monkeypatch.setattr("whygraph.analyze.LlmDescriptor", _DummyDescriptor)

    status, _, _ = _run(capsys)

    assert status == 0
    assert stubs["analyze"].constructed == 1


# --------------------------------------------------------------------------- #
# [scan].forge -> GitHub client
# --------------------------------------------------------------------------- #


def test_provider_off_returns_none_without_calling_for_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[object] = []

    def _boom(cls, repo):  # noqa: ANN001  # pragma: no cover - must never run
        calls.append(repo)
        raise AssertionError("for_repository must not be called when provider=off")

    monkeypatch.setattr(
        "whygraph.services.github.GitHubClient.for_repository",
        classmethod(_boom),
    )

    assert child._select_github_client("off", repository=object()) is None
    assert calls == []


@pytest.mark.parametrize("provider", ["github", "auto"])
def test_provider_delegates_to_for_repository(
    monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    sentinel = object()
    seen: list[object] = []

    def _resolve(cls, repo):  # noqa: ANN001
        seen.append(repo)
        return sentinel

    monkeypatch.setattr(
        "whygraph.services.github.GitHubClient.for_repository",
        classmethod(_resolve),
    )

    repo = object()
    assert child._select_github_client(provider, repository=repo) is sentinel
    assert seen == [repo]


# --------------------------------------------------------------------------- #
# Usage events
# --------------------------------------------------------------------------- #


class _MeteredAnalyze:
    """An ``AnalyzeCrawler`` stand-in that makes one metered call per commit.

    Like the real crawler, its thread runs in the context captured at
    construction (where the child binds the usage sink).
    """

    SHAS = ("a" * 40, "b" * 40)

    def __init__(self, progress: object, **_kwargs: object) -> None:
        self.name = "analyze"
        self.error: BaseException | None = None
        self.warning = None
        self.summary = "2 described"
        self._context = contextvars.copy_context()
        self._thread: threading.Thread | None = None

    def _work(self) -> None:
        for sha in self.SHAS:
            record_usage(
                "analyze",
                CompletionResponse(
                    text="d",
                    model="claude-served",
                    provider="anthropic",
                    input_tokens=100,
                    output_tokens=20,
                    cache_read_tokens=10,
                ),
                provider="anthropic",
                model_requested="claude-asked",
                subject=sha,
            )

    def start(self) -> None:
        self._thread = threading.Thread(target=self._context.run, args=(self._work,))
        self._thread.start()

    def join(self, timeout: float | None = None) -> None:
        assert self._thread is not None
        self._thread.join(timeout)


def test_each_llm_call_is_reported_as_a_usage_event(
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _patch_crawlers(monkeypatch)
    monkeypatch.setattr("whygraph.scan.AnalyzeCrawler", _MeteredAnalyze)
    monkeypatch.setattr("whygraph.analyze.LlmDescriptor", _DummyDescriptor)

    status, events, _ = _run(capsys, "--no-remote")

    assert status == 0
    usage = [e for e in events if e["type"] == "usage"]
    assert [e["subject"] for e in usage] == list(_MeteredAnalyze.SHAS)
    assert usage[0] == {
        "type": "usage",
        "task": "analyze",
        "model_served": "claude-served",
        "input_tokens": 100,
        "output_tokens": 20,
        "cache_read_tokens": 10,
        "cache_write_tokens": None,
        "reasoning_tokens": None,
        "provider_cost_usd": None,
        "subject": "a" * 40,
        "duration_ms": None,
    }
    # Counts only: the runner, not the child, names the provider and model.
    assert "provider" not in usage[0] and "model_requested" not in usage[0]
    types = [e["type"] for e in events]
    assert types[-1] == "result"
    assert max(i for i, t in enumerate(types) if t == "usage") < len(types) - 1


@pytest.mark.parametrize(
    ("flags", "probe"),
    [
        (["--skip-analyze", "--no-remote"], "git"),
        (["--codegraph-only"], "codegraph"),
    ],
)
def test_the_usage_sink_is_bound_in_every_run(
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    probe: str,
) -> None:
    """Bound before any crawler is built - no ``--managed-by-portal`` gate."""
    _patch_crawlers(monkeypatch)
    seen: list[object] = []
    attr = next(a for a, n in _CLASSES.items() if n == probe)
    monkeypatch.setattr(
        child, attr, _stub(probe, on_init=lambda _c: seen.append(current_usage_sink()))
    )

    status, _, _ = _run(capsys, *flags)

    assert status == 0
    assert len(seen) == 1 and isinstance(seen[0], JsonUsageSink)
    assert current_usage_sink() is None  # unbound again after the run


# --------------------------------------------------------------------------- #
# Refusals (D23)
# --------------------------------------------------------------------------- #


def test_no_config_json_exits_2_and_writes_nothing(
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "history" / "whygraph.db"
    # Even a cached config naming a DB does not stand in for the env var.
    monkeypatch.setattr(core, "_config", Config(whygraph_db=db_path))
    stubs = _patch_crawlers(monkeypatch)

    status = child.main(["--skip-analyze", "--no-remote"])
    out, err = capsys.readouterr()

    assert status == 2
    assert out == ""
    assert err.count("\n") == 1 and "WHYGRAPH_CONFIG_JSON" in err
    assert stubs["git"].constructed == 0
    assert not db_path.exists()
    assert not (repo / ".whygraph").exists()


def test_a_full_scan_without_whygraph_db_exits_2_and_writes_nothing(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("WHYGRAPH_CONFIG_JSON", json.dumps({"scan": {"forge": "off"}}))
    stubs = _patch_crawlers(monkeypatch)

    status = child.main(["--skip-analyze", "--no-remote"])
    out, err = capsys.readouterr()

    assert status == 2
    assert out == ""
    assert err.count("\n") == 1 and "whygraph_db" in err
    assert stubs["git"].constructed == 0
    assert not (repo / ".whygraph").exists()


@pytest.mark.parametrize("payload", ["{not json", "[1, 2]"])
def test_a_malformed_config_fails_with_one_line(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    payload: str,
) -> None:
    monkeypatch.setenv("WHYGRAPH_CONFIG_JSON", payload)

    status = child.main([])
    out, err = capsys.readouterr()

    assert status == 1
    assert out == ""
    assert err.count("\n") == 1 and "WHYGRAPH_CONFIG_JSON" in err
    assert payload not in err


def test_unknown_flags_are_refused(capsys: pytest.CaptureFixture[str]) -> None:
    for flag in ("--managed-by-portal", "--progress"):
        with pytest.raises(SystemExit) as exc:
            child.main([flag])
        assert exc.value.code == 2
    capsys.readouterr()


def test_codegraph_only_and_github_only_are_exclusive(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exc:
        child.main(["--codegraph-only", "--github-only"])
    assert exc.value.code == 2
    capsys.readouterr()


# --------------------------------------------------------------------------- #
# --github-only (the runner's ``forge`` trigger)
# --------------------------------------------------------------------------- #


def test_github_only_runs_the_forge_crawl_and_the_tags_only(
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stubs = _patch_crawlers(monkeypatch)
    _with_github(monkeypatch)

    status, events, _ = _run(capsys, "--github-only")

    assert status == 0
    assert events[0] == {"type": "start", "phase_total": 1, "phases": ["Forge crawl"]}
    assert stubs["github"].constructed == 1 and stubs["tags"].constructed == 1
    for skipped in ("git", "pr-origins", "authors", "codegraph", "analyze"):
        assert stubs[skipped].constructed == 0, skipped
    result = events[-1]
    assert result["type"] == "result" and result["status"] == "ok"
    assert {c["name"] for c in result["crawlers"]} == {"github", "tags"}
    assert result["analyze_skipped"] == "--github-only"
    assert result["codegraph"] == {"status": "skipped"}


def test_github_only_without_a_forge_still_mirrors_tags(
    isolated_db: Path,
    repo: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The real tag crawler: the tag table refreshes, no commit is crawled."""
    from sqlmodel import select

    from whygraph.db import get_session
    from whygraph.db.models.commit import Commit as CommitRow
    from whygraph.db.models.tag import Tag as TagRow

    _git(repo, "config", "tag.gpgsign", "false")
    _git(repo, "tag", "v1")

    status, events, _ = _run(capsys, "--github-only")

    assert status == 0
    assert [c["name"] for c in events[-1]["crawlers"]] == ["tags"]
    assert events[-1]["crawlers"][0]["summary"] == "1 tag"
    with get_session() as session:
        assert [t.name for t in session.exec(select(TagRow)).all()] == ["v1"]
        assert session.exec(select(CommitRow)).all() == []

    _git(repo, "tag", "-d", "v1")
    _git(repo, "tag", "v2")
    status, _, _ = _run(capsys, "--github-only")

    assert status == 0
    with get_session() as session:
        assert [t.name for t in session.exec(select(TagRow)).all()] == ["v2"]


def test_github_only_fails_when_the_forge_crawl_fails(
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _patch_crawlers(monkeypatch, failing=("github",))
    _with_github(monkeypatch)

    status, events, err = _run(capsys, "--github-only")

    assert status == 1
    assert events[-1]["status"] == "failed"
    assert "crawler 'github' failed" in err


# --------------------------------------------------------------------------- #
# The discussion index check at the end of a scan (plan 84, section 5.2)
# --------------------------------------------------------------------------- #


def _raw(db_path: Path) -> sqlite3.Connection:
    return sqlite3.connect(db_path)


def _insert_pr(db_path: Path, number: int, title: str) -> None:
    conn = _raw(db_path)
    conn.execute(
        "INSERT INTO pull_request (number, title, state, created_at, updated_at, "
        "head_sha, base_ref, html_url, labels, fetched_at) "
        "VALUES (?, ?, 'open', 'x', 'x', 'h', 'main', 'u', '[]', 'x')",
        (number, title),
    )
    conn.commit()
    conn.close()


def _doc_titles(db_path: Path, word: str) -> list[int]:
    conn = _raw(db_path)
    try:
        rows = conn.execute(
            "SELECT d.number FROM discussion_fts JOIN discussion_doc d "
            "ON d.id = discussion_fts.rowid WHERE discussion_fts MATCH ?",
            (f'"{word}"',),
        ).fetchall()
    finally:
        conn.close()
    return sorted(r[0] for r in rows)


def test_the_repair_rebuilds_a_dropped_index(isolated_db: Path) -> None:
    _insert_pr(isolated_db, 4, "quokka title")
    conn = _raw(isolated_db)
    conn.execute("DROP TABLE discussion_fts")
    conn.commit()
    conn.close()

    child.repair_discussion_index(full=False)

    assert _doc_titles(isolated_db, "quokka") == [4]


def test_the_repair_rebuilds_on_a_count_mismatch(isolated_db: Path) -> None:
    """A PR row without docs: what a crawl that could not write them leaves."""
    _insert_pr(isolated_db, 4, "quokka title")
    assert _doc_titles(isolated_db, "quokka") == []

    child.repair_discussion_index(full=False)

    assert _doc_titles(isolated_db, "quokka") == [4]


def test_only_the_full_repair_sees_a_damaged_index(isolated_db: Path) -> None:
    from whygraph.db.discussion_index import DISCUSSION_FTS_TRIGGERS

    _insert_pr(isolated_db, 4, "quokka title")
    child.repair_discussion_index(full=False)
    conn = _raw(isolated_db)
    for name in DISCUSSION_FTS_TRIGGERS:
        conn.execute(f"DROP TRIGGER {name}")
    conn.execute("UPDATE discussion_doc SET title = 'wombat title'")
    conn.commit()
    conn.close()

    child.repair_discussion_index(full=False)  # the counts agree: nothing done
    assert _doc_titles(isolated_db, "quokka") == [4]  # the index is still stale

    child.repair_discussion_index(full=True)
    assert _doc_titles(isolated_db, "quokka") == [4]  # rebuilt from pull_request
    conn = _raw(isolated_db)
    try:
        assert conn.execute("SELECT title FROM discussion_doc").fetchall() == [
            ("quokka title",)
        ]
        triggers = conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE type = 'trigger' "
            "AND name LIKE 'discussion_fts_%'"
        ).fetchone()
    finally:
        conn.close()
    assert triggers == (3,)


def test_the_repair_is_silent_without_the_table_and_never_raises(
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    conn = _raw(isolated_db)
    for name in ("discussion_fts_ai", "discussion_fts_ad", "discussion_fts_au"):
        conn.execute(f"DROP TRIGGER {name}")
    conn.execute("DROP TABLE discussion_fts")
    conn.execute("DROP TABLE discussion_doc")
    conn.commit()
    conn.close()
    with caplog.at_level("WARNING"):
        child.repair_discussion_index(full=True)
    assert caplog.text == ""

    def boom():  # noqa: ANN202
        raise RuntimeError("secret statement text")

    monkeypatch.setattr("whygraph.db.get_engine", boom)
    with caplog.at_level("WARNING"):
        child.repair_discussion_index(full=True)  # no raise
    assert "could not check the discussion index (RuntimeError)" in caplog.text
    assert "secret statement text" not in caplog.text


@pytest.mark.parametrize(
    ("argv", "failing", "full"),
    [
        ((), (), True),  # a scan a person started: the full check
        (("--skip-analyze", "--no-remote"), (), False),  # a quick scan
        (("--skip-analyze",), ("github",), True),  # a quick scan, failed crawl
        (("--github-only",), (), False),
        (("--github-only",), ("github",), True),
    ],
)
def test_every_scan_path_ends_with_the_discussion_index_check(
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: tuple[str, ...],
    failing: tuple[str, ...],
    full: bool,
) -> None:
    stubs = _patch_crawlers(monkeypatch, failing=failing)
    stubs["github"].docs_failed = False
    _with_github(monkeypatch)
    monkeypatch.setattr(child, "repair_commit_fts", lambda: None)
    ran: list[bool] = []
    monkeypatch.setattr(
        child, "repair_discussion_index", lambda *, full: ran.append(full)
    )

    _run(capsys, *argv)

    assert ran == [full]


def test_a_crawl_that_could_not_write_its_docs_gets_the_full_check(
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stubs = _patch_crawlers(monkeypatch)
    stubs["github"].docs_failed = True
    _with_github(monkeypatch)
    ran: list[bool] = []
    monkeypatch.setattr(
        child, "repair_discussion_index", lambda *, full: ran.append(full)
    )

    status, _, _ = _run(capsys, "--github-only")

    assert status == 0 and ran == [True]


class _ForgeClient:
    """A GitHub client with one PR, for the real crawler in ``--github-only``."""

    owner = "acme"
    name = "widgets"

    class _PRs:
        def __init__(self, prs: list) -> None:
            self._prs = prs
            self.refused: set[str] = set()

        def __len__(self) -> int:
            return len(self._prs)

        def __iter__(self):  # noqa: ANN204
            return iter(self._prs)

        def updates_since(self, mark: str):  # noqa: ANN201
            return iter(())  # the second, incremental crawl: nothing changed

        def by_numbers(self, numbers):  # noqa: ANN001, ANN201
            return iter(())

        def review_threads(self, numbers, *, point_floor):  # noqa: ANN001, ANN201
            raise AssertionError("no PR has threads")

    class _Issues(tuple):
        def updated_since(self, mark: str):  # noqa: ANN201
            return iter(())

    def __init__(self, prs: list) -> None:
        self.pull_requests = self._PRs(prs)
        self.issues = self._Issues()
        self.milestones = ()
        self.releases = ()

    def is_private(self) -> bool:
        return False


def test_github_only_with_a_real_crawl_moves_crawled_at_and_indexes(
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Criterion 15: the run a local refresh queues moves ``crawled_at``."""
    from sqlmodel import select

    from whygraph.db import get_session
    from whygraph.db.models import ForgeCrawlState
    from whygraph.services.github.pull_request import PullRequest as PullRequestDC

    pr = PullRequestDC(
        number=7,
        title="Tune the numbat cache",
        body="",
        state="open",
        draft=False,
        created_at="2026-10-01T10:00:00Z",
        updated_at="2026-10-01T10:00:00Z",
        closed_at=None,
        merged_at=None,
        merge_commit_sha=None,
        head_sha="h",
        head_ref="f",
        base_ref="main",
        author="dev",
        html_url="u",
        labels=(),
        commits=(),
        closing_issue_numbers=(),
        comments=(),
    )
    monkeypatch.setattr(
        "whygraph.scan.github_crawler.GitHubClient.check_auth",
        staticmethod(lambda env=None: None),
    )
    monkeypatch.setattr(
        child, "_select_github_client", lambda *a, **k: _ForgeClient([pr])
    )

    status, events, _ = _run(capsys, "--github-only")

    assert status == 0 and events[-1]["status"] == "ok"
    with get_session() as session:
        first = {
            s.kind: s.crawled_at for s in session.exec(select(ForgeCrawlState)).all()
        }
    assert first["pull_request"]
    assert _doc_titles(isolated_db, "numbat") == [7]

    status, _, _ = _run(capsys, "--github-only")

    assert status == 0
    with get_session() as session:
        second = {
            s.kind: s.crawled_at for s in session.exec(select(ForgeCrawlState)).all()
        }
    assert second["pull_request"] > first["pull_request"]


# --------------------------------------------------------------------------- #
# --codegraph-only with the real crawler
# --------------------------------------------------------------------------- #


@pytest.fixture
def codegraph_only_repo(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """A linked project's child: config without ``whygraph_db``, a lock dir."""
    monkeypatch.setenv("WHYGRAPH_CONFIG_JSON", "{}")
    monkeypatch.setenv("WHYGRAPH_CODEGRAPH_LOCK_DIR", str(tmp_path / "locks"))
    return repo


@pytest.fixture
def child_logging() -> Iterator[None]:
    """Clear the ``whygraph`` logger's handlers, then restore the logger.

    The test calls :func:`child._configure_logging` itself, in its body, so
    the handler binds the ``sys.stderr`` that ``capsys`` reads.
    """
    logger = logging.getLogger("whygraph")
    saved = (list(logger.handlers), logger.level, logger.propagate)
    for h in saved[0]:
        logger.removeHandler(h)
    try:
        yield
    finally:
        for h in list(logger.handlers):
            logger.removeHandler(h)
        for h in saved[0]:
            logger.addHandler(h)
        logger.setLevel(saved[1])
        logger.propagate = saved[2]


def test_codegraph_only_scan_creates_no_whygraph_db(
    codegraph_only_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    child_logging: None,
) -> None:
    calls: list[Path] = []
    monkeypatch.setattr(
        "whygraph.scan.codegraph_crawler.refresh_codegraph_index",
        lambda root, **kw: calls.append(root),
    )
    child._configure_logging()

    status, events, err = _run(capsys, "--codegraph-only")

    assert status == 0
    assert calls == [codegraph_only_repo]
    assert events[0] == {"type": "start", "phase_total": 1, "phases": ["Code index"]}
    assert events[-1]["type"] == "result" and events[-1]["status"] == "ok"
    assert [c["name"] for c in events[-1]["crawlers"]] == ["codegraph"]
    assert events[-1]["codegraph"] == {
        "status": "ok",
        "files": None,
        "index_state": None,
    }
    # No WhyGraph DB and no scan.log: the run log is stderr.
    assert not (codegraph_only_repo / ".whygraph").exists()
    assert "INFO" in err and "mode=codegraph-only" in err


def test_codegraph_only_scan_fails_on_codegraph_error(
    codegraph_only_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def boom(root: Path, **kw: object) -> None:
        raise CodeGraphBootstrapError("codegraph exited with status 3")

    monkeypatch.setattr("whygraph.scan.codegraph_crawler.refresh_codegraph_index", boom)

    status, events, err = _run(capsys, "--codegraph-only")

    assert status == 1
    last = events[-1]
    assert last["type"] == "result" and last["status"] == "failed"
    assert last["crawlers"][0]["status"] == "failed"
    assert "status 3" in last["crawlers"][0]["error"]
    assert last["codegraph"]["status"] == "failed"
    assert "status 3" in err
    assert not (codegraph_only_repo / ".whygraph").exists()


# --------------------------------------------------------------------------- #
# The old UI inventory is removed (plan 66 decision 39)
# --------------------------------------------------------------------------- #

_OLD = ".whygraph/ui-inventory.md"


def _plant_inventory(root: Path) -> Path:
    path = root / _OLD
    path.parent.mkdir(exist_ok=True)
    path.write_text("# Shared UI components\n")
    return path


def test_a_full_scan_removes_the_old_inventory(
    isolated_db: Path,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _patch_crawlers(monkeypatch)
    old = _plant_inventory(repo)

    status, events, _ = _run(capsys, "--skip-analyze", "--no-remote")

    assert status == 0
    assert not old.exists()
    # Not a phase: the titles and the phase count do not move.
    assert events[0]["phases"] == ["Structural crawl", "Author identity", "Plans"]


# --------------------------------------------------------------------------- #
# The commit_fts check at the end of a scan
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("trigger", "analyze", "scope", "token", "checked"),
    [
        # The automatic quick scans: the check holds the write lock, and
        # these can end many times an hour.
        ("hook", False, None, True, False),
        ("hook", False, None, False, False),
        ("poll", False, None, True, False),
        ("sync", False, None, True, False),
        ("push", False, None, True, False),
        ("reconcile", False, None, False, False),
        # The first scan and the runs that a person starts keep it.
        ("initial", False, None, True, True),
        ("manual", False, None, True, True),
        ("manual", False, None, False, True),
        ("manual", True, None, True, True),
        ("manual", True, "core", True, True),
        ("describe", True, "core_commits", True, True),
        ("describe", False, "core", True, True),
    ],
)
def test_the_index_check_runs_for_every_scan_but_the_quick_ones(
    trigger: str, analyze: bool, scope: str | None, token: bool, checked: bool
) -> None:
    from whygraph.portal.runner import scan_flags

    flags = scan_flags(trigger, analyze, scope=scope, github_token=token)
    args = child._parse_args(flags)
    assert (
        child.checks_commit_fts(
            skip_analyze=args.skip_analyze, find_core=args.find_core
        )
        is checked
    ), flags


@pytest.mark.parametrize(
    ("argv", "checked"),
    [
        (("--skip-analyze", "--no-remote"), False),
        (("--skip-analyze",), False),
        (("--skip-analyze", "--find-core", "--no-remote"), True),
    ],
)
def test_a_quick_scan_ends_without_the_index_check(
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: tuple[str, ...],
    checked: bool,
) -> None:
    _patch_crawlers(monkeypatch)
    _with_github(monkeypatch)
    ran: list[str] = []
    monkeypatch.setattr(child, "repair_commit_fts", lambda: ran.append("check"))

    status, _events_, _ = _run(capsys, *argv)

    assert status == 0
    assert ran == (["check"] if checked else [])


def test_a_codegraph_only_scan_removes_the_old_inventory(
    codegraph_only_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "whygraph.scan.codegraph_crawler.refresh_codegraph_index",
        lambda root, **kw: None,
    )
    old = _plant_inventory(codegraph_only_repo)

    status, _, _ = _run(capsys, "--codegraph-only")

    assert status == 0
    assert not old.exists()


def test_a_tracked_case_variant_is_left_alone(repo: Path) -> None:
    variant = repo / ".WhyGraph" / "UI-Inventory.md"
    variant.parent.mkdir()
    variant.write_text("committed\n")
    if not (repo / _OLD).exists():
        pytest.skip("the file system is case-sensitive")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)

    child._remove_old_ui_inventory(repo)

    assert variant.read_text() == "committed\n"


def test_a_symlinked_whygraph_dir_is_not_followed(repo: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "ui-inventory.md").write_text("keep\n")
    (repo / ".whygraph").symlink_to(outside)

    child._remove_old_ui_inventory(repo)

    assert (outside / "ui-inventory.md").read_text() == "keep\n"


def test_a_cleanup_failure_leaves_the_scan_result_unchanged(
    isolated_db: Path,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _patch_crawlers(monkeypatch)
    _, baseline, _ = _run(capsys, "--skip-analyze", "--no-remote")

    def boom(root: Path, rel: str) -> Path:
        raise RuntimeError("cleanup exploded")

    monkeypatch.setattr(child, "check_inside", boom)
    _plant_inventory(repo)
    status, events, _ = _run(capsys, "--skip-analyze", "--no-remote")

    assert status == 0
    assert events[-1]["status"] == "ok"
    assert events[-1]["codegraph"] == baseline[-1]["codegraph"]
    assert (repo / _OLD).exists()


# --------------------------------------------------------------------------- #
# The run log (stderr)
# --------------------------------------------------------------------------- #


def test_configure_logging_is_idempotent(child_logging: None) -> None:
    child._configure_logging()
    child._configure_logging()

    logger = logging.getLogger("whygraph")
    assert len(logger.handlers) == 1
    (handler,) = logger.handlers
    assert isinstance(handler, logging.StreamHandler)
    assert handler.level == logging.INFO
    assert logger.level == logging.INFO
    assert logger.propagate is False
    # Nothing on the root logger.
    assert handler not in logging.getLogger().handlers


def test_main_does_not_configure_logging(
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Only the ``__main__`` block does, so in-process runs add no handlers."""
    _patch_crawlers(monkeypatch)
    logger = logging.getLogger("whygraph")
    before = list(logger.handlers)

    _run(capsys, "--skip-analyze", "--no-remote")

    assert logger.handlers == before


def test_the_run_log_has_start_and_end_lines_and_no_httpx(
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    child_logging: None,
) -> None:
    _patch_crawlers(monkeypatch)

    def chatty(_crawler: object) -> None:
        logging.getLogger("httpx").info("HTTP Request: POST https://example.test/v1")
        logging.getLogger("whygraph.scan.git_crawler").info("git crawl begins")

    monkeypatch.setattr(child, "GitCrawler", _stub("git", on_init=chatty))
    child._configure_logging()

    status, _, err = _run(capsys, "--skip-analyze", "--no-remote")

    assert status == 0
    lines = err.splitlines()
    assert any(
        "INFO" in line
        and "scan starting: mode=full flags=--skip-analyze --no-remote" in line
        for line in lines
    )
    assert any("scan finished: status=ok elapsed=" in line for line in lines)
    assert "git crawl begins" in err
    assert "httpx" not in err and "HTTP Request" not in err


# --------------------------------------------------------------------------- #
# End to end: a real child scan of a fixture repo
# --------------------------------------------------------------------------- #


def _child_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")}
    src = str(Path(__file__).resolve().parent.parent / "src")
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [src, env.get("PYTHONPATH")]))
    env.pop("WHYGRAPH_CONFIG_JSON", None)
    env.update(extra)
    return env


def test_real_child_scan_of_a_fixture_repo_emits_valid_jsonl(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path / "repo")
    db_path = tmp_path / "history" / "w.db"

    proc = subprocess.run(
        [
            sys.executable,
            "-P",
            "-m",
            "whygraph.scan.child",
            "--no-codegraph",
            "--skip-analyze",
            "--no-remote",
        ],
        cwd=repo,
        env=_child_env(
            WHYGRAPH_CONFIG_JSON=json.dumps(
                {"scan": {"forge": "off"}, "whygraph_db": str(db_path)}
            )
        ),
        capture_output=True,
        text=True,
        timeout=180,
    )

    assert proc.returncode == 0, proc.stderr
    events = _events(proc.stdout)  # every line valid JSON, nothing else on stdout
    assert events[0] == {
        "type": "start",
        "phase_total": 3,
        "phases": ["Structural crawl", "Author identity", "Plans"],
    }
    phases = [e for e in events if e["type"] == "phase"]
    assert len(phases) == events[0]["phase_total"]
    assert events[-1]["type"] == "result" and events[-1]["status"] == "ok"
    assert events[-1]["codegraph"] == {"status": "skipped"}
    git_tasks = [e for e in events if e["type"] == "task" and e["name"] == "git"]
    assert git_tasks and git_tasks[-1]["completed"] == git_tasks[-1]["total"]
    # The history landed where the config said; the run log is stderr.
    assert db_path.is_file()
    assert "scan starting: mode=full" in proc.stderr
    assert "scan finished: status=ok" in proc.stderr
    # The config came from the env: nothing was written into the checkout.
    assert not (repo / "whygraph.toml").exists()
    assert not (repo / ".whygraph").exists()


# --------------------------------------------------------------------------- #
# The "Core commits" phase (plan 49 section 9 items 13b and 16)
# --------------------------------------------------------------------------- #


def _complete_core_state(fallback_reason: str | None = None) -> None:
    from whygraph.db import get_session
    from whygraph.db.models import CoreState

    with get_session() as session:
        session.add(
            CoreState(
                id=1,
                rules_key="k",
                selection="all_text" if fallback_reason else "codegraph",
                fallback_reason=fallback_reason,
                files_selected=1,
                files_total=1,
                files_done=1,
                completed_at="2026-11-11T00:00:00+00:00",
                completed_head="0" * 40,
            )
        )


@pytest.mark.parametrize(
    ("flags", "wall"),
    [(["--find-core"], child.CORE_PHASE_WALL_SEC), (["--describe-core"], None)],
)
def test_the_core_phase_runs_after_authors_and_before_descriptions(
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    wall: float | None,
) -> None:
    order: list[tuple[str, str]] = []
    stubs = _patch_crawlers(monkeypatch, order)
    monkeypatch.setattr("whygraph.analyze.LlmDescriptor", _DummyDescriptor)

    status, events, _ = _run(capsys, "--no-remote", *flags)

    assert status == 0
    titles = [
        "Structural crawl",
        "Author identity",
        "Plans",
        "Core commits",
        "LLM descriptions",
    ]
    assert events[0] == {"type": "start", "phase_total": 5, "phases": titles}
    assert [e["title"] for e in events if e["type"] == "phase"] == titles
    assert stubs["core"].constructed == 1
    assert stubs["core"].last_kwargs["wall_sec"] == wall  # type: ignore[index]
    assert _idx(order, ("join", "plans")) < _idx(order, ("start", "core"))
    assert _idx(order, ("join", "core")) < _idx(order, ("start", "analyze"))
    assert "core" in {c["name"] for c in events[-1]["crawlers"]}
    # The start log line names the flag.
    assert child._flag_list(child._parse_args([*flags, "--no-remote"])) == [
        *flags,
        "--no-remote",
    ]


def test_find_core_after_a_completed_pass_runs_no_phase(
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stubs = _patch_crawlers(monkeypatch)
    _complete_core_state()

    status, events, _ = _run(capsys, "--skip-analyze", "--no-remote", "--find-core")

    assert status == 0
    assert "Core commits" not in events[0]["phases"]
    assert stubs["core"].constructed == 0


def test_describe_core_runs_after_a_completed_pass(
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stubs = _patch_crawlers(monkeypatch)
    _complete_core_state()

    status, events, _ = _run(capsys, "--no-remote", "--describe-core")

    assert status == 0
    assert stubs["core"].constructed == 1
    assert stubs["core"].last_kwargs["wall_sec"] is None  # type: ignore[index]


def test_skip_file_slices_reaches_the_analyze_crawler(
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stubs = _patch_crawlers(monkeypatch)
    monkeypatch.setattr("whygraph.analyze.LlmDescriptor", _DummyDescriptor)
    flags = ["--describe-core", "--skip-file-slices", "--no-remote"]
    assert child._flag_list(child._parse_args(flags)) == flags
    with pytest.raises(SystemExit) as exc:
        child.main(["--skip-file-slices"])
    assert exc.value.code == 2
    assert "needs --describe-core" in capsys.readouterr().err

    seen = []
    for argv in (flags, ["--describe-core", "--no-remote"]):
        assert _run(capsys, *argv)[0] == 0
        seen.append(stubs["analyze"].last_kwargs["file_slices"])  # type: ignore[index]
    assert seen == [False, True]


@pytest.mark.parametrize(
    ("reason", "index", "runs"),
    [
        ("no_index", True, True),
        ("no_index", False, False),
        ("unusable", True, False),
        (None, True, False),
    ],
)
def test_a_no_index_fallback_reruns_once_an_index_exists(
    isolated_db: Path,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    reason: str | None,
    index: bool,
    runs: bool,
) -> None:
    """Section 5.1 rule 7: only a "no_index" fallback re-runs."""
    stubs = _patch_crawlers(monkeypatch)
    _complete_core_state(reason)
    if index:
        (repo / ".codegraph").mkdir()
        (repo / ".codegraph" / "codegraph.db").write_bytes(b"")

    _run(capsys, "--skip-analyze", "--no-remote", "--find-core")

    assert stubs["core"].constructed == int(runs)


@pytest.mark.parametrize(
    "argv",
    [
        ["--describe-core", "--skip-analyze"],
        ["--describe-core", "--codegraph-only"],
        ["--describe-core", "--github-only"],
        ["--find-core", "--codegraph-only"],
        ["--find-core", "--github-only"],
    ],
)
def test_core_flags_refuse_the_runs_they_do_not_fit(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        child.main(argv)
    assert exc.value.code == 2
    assert "not allowed with" in capsys.readouterr().err


class _TimedCodeGraph:
    """A CodeGraph refresh that creates the index file at once, then takes a while."""

    log: list[tuple[str, float]] = []
    delay = 0.4

    def __init__(
        self, progress: object, *, project_root: Path, **kwargs: object
    ) -> None:
        self.name = "codegraph"
        self.error: BaseException | None = None
        self.warning = None
        self.summary = "indexed"
        self._root = project_root
        progress.add_task("codegraph", total=None)  # type: ignore[attr-defined]
        self._thread: threading.Thread | None = None

    def _work(self) -> None:
        db = self._root / ".codegraph" / "codegraph.db"
        db.parent.mkdir(exist_ok=True)
        db.write_bytes(b"")
        time.sleep(self.delay)
        type(self).log.append(("codegraph finished", time.monotonic()))

    def start(self) -> None:
        self._thread = threading.Thread(target=self._work)
        self._thread.start()

    def join(self, timeout: float | None = None) -> None:
        assert self._thread is not None
        self._thread.join(timeout)


class _TimedCore:
    """A core crawler that records when it was built and started."""

    log: list[tuple[str, float]] = []

    def __init__(self, progress: object, **kwargs: object) -> None:
        self.name = "core"
        self.error: BaseException | None = None
        self.warning = None
        self.summary = "core ok"
        self._progress = progress
        self._task = progress.add_task("core", total=None)  # type: ignore[attr-defined]
        type(self).log.append(("core built", time.monotonic()))

    def advance(self, n: int = 1, description: str | None = None) -> None:
        self._progress.update(  # type: ignore[attr-defined]
            self._task, advance=n, description=description
        )

    def start(self) -> None:
        type(self).log.append(("core started", time.monotonic()))
        self._progress.update(self._task, total=1, completed=1)  # type: ignore[attr-defined]

    def join(self, timeout: float | None = None) -> None:
        pass


@pytest.mark.parametrize("index_at_start", ["none", "complete", "unstamped"])
def test_the_core_phase_waits_for_a_full_index_build_only(
    isolated_db: Path,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    index_at_start: str,
) -> None:
    """Acceptance 18: with no index file at scan start the core work starts
    after the CodeGraph crawler finished, even though the file appeared at
    once; with a complete (stamped) one present it does not wait. An index
    without the guard stamp - one an interrupted build left behind - is
    rebuilt from scratch, so the core work waits for it too."""
    _patch_crawlers(monkeypatch)
    log: list[tuple[str, float]] = []
    monkeypatch.setattr(_TimedCodeGraph, "log", log)
    monkeypatch.setattr(_TimedCore, "log", log)
    monkeypatch.setattr(child, "CodeGraphCrawler", _TimedCodeGraph)
    monkeypatch.setattr(child, "CoreCrawler", _TimedCore)
    if index_at_start != "none":
        (repo / ".codegraph").mkdir()
        (repo / ".codegraph" / "codegraph.db").write_bytes(b"")
    if index_at_start == "complete":
        (repo / GUARD_STAMP_RELPATH).write_text(GUARD_VERSION + "\n")

    status, events, _ = _run(capsys, "--skip-analyze", "--no-remote", "--find-core")

    assert status == 0
    at = dict(log)
    if index_at_start == "complete":
        assert at["core started"] < at["codegraph finished"]
    else:
        assert at["core built"] < at["codegraph finished"] <= at["core started"]
    # The phase is announced, and the core task has no total, during the wait.
    phase = next(i for i, e in enumerate(events) if e.get("title") == "Core commits")
    core_tasks = [i for i, e in enumerate(events) if e.get("name") == "core"]
    assert phase < core_tasks[0]
    assert events[core_tasks[0]]["total"] is None


def test_the_core_phase_waits_for_an_unfinished_index(
    isolated_db: Path,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A stamped index whose recorded state is ``indexing`` is half built."""
    _patch_crawlers(monkeypatch)
    log: list[tuple[str, float]] = []
    monkeypatch.setattr(_TimedCodeGraph, "log", log)
    monkeypatch.setattr(_TimedCore, "log", log)
    monkeypatch.setattr(child, "CodeGraphCrawler", _TimedCodeGraph)
    monkeypatch.setattr(child, "CoreCrawler", _TimedCore)
    (repo / ".codegraph").mkdir()
    conn = sqlite3.connect(repo / ".codegraph" / "codegraph.db")
    conn.execute("CREATE TABLE project_metadata (key TEXT, value TEXT)")
    conn.execute("INSERT INTO project_metadata VALUES ('index_state', 'indexing')")
    conn.commit()
    conn.close()
    (repo / GUARD_STAMP_RELPATH).write_text(GUARD_VERSION + "\n")

    status, _, _ = _run(capsys, "--skip-analyze", "--no-remote", "--find-core")

    assert status == 0
    at = dict(log)
    assert at["core built"] < at["codegraph finished"] <= at["core started"]


def test_real_child_scan_finds_core_commits_once(tmp_path: Path) -> None:
    """``--find-core`` runs the phase until a pass completes, then not again."""
    repo = _make_repo(tmp_path / "repo")
    db_path = tmp_path / "history" / "w.db"
    argv = [
        sys.executable,
        "-P",
        "-m",
        "whygraph.scan.child",
        "--no-codegraph",
        "--skip-analyze",
        "--no-remote",
        "--find-core",
    ]
    env = _child_env(
        WHYGRAPH_CONFIG_JSON=json.dumps(
            {"scan": {"forge": "off"}, "whygraph_db": str(db_path)}
        )
    )

    first = subprocess.run(
        argv, cwd=repo, env=env, capture_output=True, text=True, timeout=180
    )
    assert first.returncode == 0, first.stderr
    events = _events(first.stdout)
    assert events[0]["phases"] == [
        "Structural crawl",
        "Author identity",
        "Plans",
        "Core commits",
    ]
    core = next(c for c in events[-1]["crawlers"] if c["name"] == "core")
    assert core["status"] == "ok" and "warning" not in core
    assert core["summary"].startswith("1 core commits and 0 bulk file slices")
    assert "no usable code index" in core["summary"]

    second = subprocess.run(
        argv, cwd=repo, env=env, capture_output=True, text=True, timeout=180
    )
    assert second.returncode == 0, second.stderr
    assert "Core commits" not in _events(second.stdout)[0]["phases"]


_FAKE_PROGRESS_CODEGRAPH = """#!{python}
import os, sqlite3, sys, time

def frame(text):
    sys.stdout.write("\\r\\x1b[K\\x1b[2m\\u2502\\x1b[0m  " + text + "\\n")
    sys.stdout.flush()
    time.sleep(0.3)

if sys.argv[1] == "init":
    frame("Scanning files \\u2014 3 found")
    frame("Parsing code  \\u2591\\u2591  0%")
    frame("Parsing code  \\u2588\\u2591  60%")
    frame("Parsing code \\u2014 done")
    frame("Resolving refs  \\u2588\\u2591  40%")
    frame("Resolving refs \\u2014 done")
    os.makedirs(".codegraph", exist_ok=True)
    conn = sqlite3.connect(".codegraph/codegraph.db")
    conn.execute("CREATE TABLE project_metadata (key TEXT, value TEXT)")
    conn.execute("INSERT INTO project_metadata VALUES ('index_state', 'complete')")
    conn.commit()
    conn.close()
"""


def test_a_full_scan_streams_the_code_index_stages_and_the_core_task_waits(
    isolated_db: Path,
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Plan 65 test 11: the CodeGraph task rises on one 0-100 scale with stage
    keys as descriptions (never 100 before the end), and the core task says
    ``waiting_index`` while it has no total."""
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    exe = bindir / "codegraph"
    exe.write_text(_FAKE_PROGRESS_CODEGRAPH.format(python=sys.executable))
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("WHYGRAPH_CODEGRAPH_LOCK_DIR", str(tmp_path / "locks"))
    _patch_crawlers(monkeypatch)
    monkeypatch.setattr(child, "CodeGraphCrawler", CodeGraphCrawler)
    monkeypatch.setattr(child, "CoreCrawler", _TimedCore)
    monkeypatch.setattr(_TimedCore, "log", [])

    status, events, _ = _run(capsys, "--skip-analyze", "--no-remote", "--find-core")

    assert status == 0
    cg = [e for e in events if e.get("type") == "task" and e["name"] == "codegraph"]
    assert (cg[0]["completed"], cg[0]["total"]) == (0, None)
    assert cg[1]["description"] == "codegraph init -i"
    staged = [e for e in cg if e["total"] == 100]
    assert {e["description"] for e in staged} >= {"scanning", "parsing", "resolving"}
    assert {e["description"] for e in staged[:-1]} <= {
        "scanning",
        "parsing",
        "resolving",
    }
    completed = [e["completed"] for e in staged]
    assert completed == sorted(completed)
    assert 5 <= max(completed[:-1]) < 100  # parsing and resolving were seen
    # The end of the step is marked on its own task, before the scan ends.
    assert (cg[-1]["completed"], cg[-1]["total"]) == (100, 100)
    assert cg[-1]["description"] == "done"
    # Core: announced with no total, then "waiting_index", before the index is done.
    core_events = [(i, e) for i, e in enumerate(events) if e.get("name") == "core"]
    assert core_events[0][1]["total"] is None
    waiting = next(i for i, e in core_events if e["description"] == "waiting_index")
    assert events[waiting]["total"] is None
    assert waiting < events.index(cg[-1])
    assert events[-1]["codegraph"]["status"] == "ok"
    assert (repo / ".codegraph" / "codegraph.db").is_file()


# --------------------------------------------------------------------------- #
# The repository the commit writers read mention URLs for (plan 85, 5.2)
# --------------------------------------------------------------------------- #


def test_the_commit_writers_get_the_github_repo_without_a_github_client(
    isolated_db: Path,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``[scan].forge = off`` and ``--no-remote``: the URL is still parsed."""
    _git(repo, "remote", "add", "origin", "git@github.com:Acme/Rocket.git")
    monkeypatch.setenv(
        "WHYGRAPH_CONFIG_JSON",
        json.dumps({"whygraph_db": str(isolated_db), "scan": {"forge": "off"}}),
    )
    monkeypatch.setattr(core, "_config", None)
    stubs = _patch_crawlers(monkeypatch)

    status, _, _ = _run(capsys, "--skip-analyze", "--no-remote", "--no-codegraph")

    assert status == 0
    assert stubs["github"].constructed == 0
    assert stubs["git"].last_kwargs["forge_repo"] == ("Acme", "Rocket")


def test_pr_origin_recovery_gets_the_same_repo(
    isolated_db: Path,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _git(repo, "remote", "add", "origin", "https://github.com/acme/rocket")
    stubs = _patch_crawlers(monkeypatch)
    _with_github(monkeypatch)

    status, _, _ = _run(capsys, "--skip-analyze", "--no-codegraph")

    assert status == 0
    for name in ("git", "pr-origins"):
        assert stubs[name].last_kwargs["forge_repo"] == ("acme", "rocket")


def test_a_failed_remote_lookup_does_not_fail_the_scan(
    isolated_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _boom(cls, _repo):  # noqa: ANN001
        raise RuntimeError("no git")

    monkeypatch.setattr(
        "whygraph.services.github.GitHubClient.for_repository", classmethod(_boom)
    )
    stubs = _patch_crawlers(monkeypatch)

    status, _, _ = _run(capsys, "--skip-analyze", "--no-remote", "--no-codegraph")

    assert status == 0
    assert stubs["git"].last_kwargs["forge_repo"] is None


def test_a_hook_like_scan_writes_url_mentions_of_new_commits(
    isolated_db: Path,
    repo: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _git(repo, "remote", "add", "origin", "git@github.com:acme/rocket.git")
    (repo / "b.txt").write_text("b\n")
    _git(repo, "add", "b.txt")
    _git(repo, "commit", "-q", "-m", "https://github.com/acme/rocket/pull/7")

    status, _, _ = _run(capsys, "--skip-analyze", "--no-remote", "--no-codegraph")

    assert status == 0
    with _raw(isolated_db) as conn:
        rows = conn.execute("SELECT src_kind, dst_number FROM forge_mention").fetchall()
    assert rows == [("commit", 7)]
