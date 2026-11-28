"""Tests for :class:`whygraph.scan.codegraph_crawler.CodeGraphCrawler`.

The crawler wraps :func:`refresh_codegraph_index` in a progress-reporting
thread. These tests monkeypatch the refresh so no real ``codegraph`` /
Docker is needed, and drive the crawler via :meth:`Crawler.run` (the
thread entry point, run synchronously here) to exercise the base class's
error capture alongside the crawler's own best-effort handling.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from rich.progress import Progress

from whygraph.services.codegraph.bootstrap import parse_progress

from whygraph.scan import codegraph_crawler
from whygraph.scan.codegraph_crawler import CodeGraphCrawler
from whygraph.services.codegraph.exceptions import CodeGraphBootstrapError


def test_work_completes_bar_on_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: dict[str, object] = {}

    def fake_refresh(
        project_root: Path,
        *,
        image: str | None = None,
        capture: bool = False,
        **_kw: object,
    ) -> Path:
        calls["project_root"] = project_root
        calls["capture"] = capture
        return project_root / ".codegraph" / "codegraph.db"

    monkeypatch.setattr(codegraph_crawler, "refresh_codegraph_index", fake_refresh)

    with Progress() as progress:
        crawler = CodeGraphCrawler(progress, project_root=tmp_path, image=None)
        crawler.run()
        task = progress.tasks[0]

    assert calls["project_root"] == tmp_path
    # The crawler always captures so output can't corrupt the live display.
    assert calls["capture"] is True
    assert crawler.error is None
    assert crawler.warning is None
    assert task.total == 1
    assert task.completed == 1
    assert task.finished


def test_bootstrap_error_swallowed_into_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_refresh(
        project_root: Path,
        *,
        image: str | None = None,
        capture: bool = False,
        **_kw: object,
    ) -> Path:
        raise CodeGraphBootstrapError("neither `codegraph` nor `docker` is on PATH")

    monkeypatch.setattr(codegraph_crawler, "refresh_codegraph_index", fake_refresh)

    with Progress() as progress:
        crawler = CodeGraphCrawler(progress, project_root=tmp_path, image=None)
        crawler.run()

    # Best-effort: a CodeGraph failure is a warning, never a scan failure.
    assert crawler.error is None
    assert crawler.warning is not None
    assert "CodeGraph refresh skipped" in crawler.warning
    assert "neither `codegraph`" in crawler.warning


def test_unexpected_error_propagates_to_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_refresh(
        project_root: Path,
        *,
        image: str | None = None,
        capture: bool = False,
        **_kw: object,
    ) -> Path:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(codegraph_crawler, "refresh_codegraph_index", fake_refresh)

    with Progress() as progress:
        crawler = CodeGraphCrawler(progress, project_root=tmp_path, image=None)
        crawler.run()

    # Only known bootstrap failures are best-effort; anything else is a
    # real crawler failure that should fail the scan.
    assert crawler.warning is None
    assert isinstance(crawler.error, RuntimeError)


def test_refresh_runs_under_the_writer_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from whygraph.services.codegraph import writer_lock

    held: list[bool] = []

    def fake_refresh(project_root: Path, **_kw: object) -> Path:
        with writer_lock(project_root, wait=0) as again:
            held.append(not again)  # a second taker is refused while we run
        return project_root / ".codegraph" / "codegraph.db"

    monkeypatch.setattr(codegraph_crawler, "refresh_codegraph_index", fake_refresh)
    monkeypatch.delenv("WHYGRAPH_CODEGRAPH_LOCK_DIR", raising=False)

    with Progress() as progress:
        crawler = CodeGraphCrawler(progress, project_root=tmp_path, image=None)
        crawler.run()

    assert held == [True]
    assert crawler.error is None and crawler.warning is None


def test_a_busy_writer_lock_is_a_warning_or_a_strict_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from whygraph.services.codegraph import writer_lock

    monkeypatch.setattr(codegraph_crawler, "WRITER_LOCK_WAIT_SEC", 0.05)
    monkeypatch.setattr(
        codegraph_crawler,
        "refresh_codegraph_index",
        lambda *a, **k: pytest.fail("must not run without the lock"),
    )
    monkeypatch.delenv("WHYGRAPH_CODEGRAPH_LOCK_DIR", raising=False)

    with writer_lock(tmp_path, wait=0), Progress() as progress:
        lax = CodeGraphCrawler(progress, project_root=tmp_path, image=None)
        lax.run()
        strict = CodeGraphCrawler(
            progress, project_root=tmp_path, image=None, strict=True
        )
        strict.run()

    assert lax.error is None and lax.warning and "writer" in lax.warning
    assert strict.error is not None


@pytest.mark.parametrize("strict", [False, True])
def test_a_managed_child_without_the_lock_dir_never_runs_codegraph(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, strict: bool
) -> None:
    monkeypatch.delenv("WHYGRAPH_CODEGRAPH_LOCK_DIR", raising=False)
    monkeypatch.setattr(
        codegraph_crawler,
        "refresh_codegraph_index",
        lambda *a, **k: pytest.fail("CodeGraph must not run unlocked"),
    )

    with Progress() as progress:
        crawler = CodeGraphCrawler(
            progress,
            project_root=tmp_path,
            image=None,
            strict=strict,
            require_lock_dir=True,
        )
        crawler.run()

    message = crawler.error if strict else crawler.warning
    assert message is not None and "writer lock directory not configured" in str(
        message
    )


def _frame(label: str, percent: int | None = None) -> str:
    """One CodeGraph progress frame, with the escapes the real ones carry."""
    tail = f"  \x1b[2m\u2591\u2591\x1b[0m  {percent}%" if percent is not None else ""
    return (
        f"\x1b[K\x1b[2m\u2502\x1b[0m  \x1b[38;2;206;146;23m\u00b7\x1b[0m {label}{tail}"
    )


def test_a_full_build_rises_through_the_bands_and_lands_on_100_at_the_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lines = [
        "\u250c  Initializing CodeGraph",
        _frame("Scanning files \u2014 3,971 found"),
        _frame("Parsing code", 0),
        _frame("Parsing code", 44),
        _frame("Parsing code", 30),  # a frame out of order never moves the bar back
        _frame("Parsing code \u2014 done"),
        _frame("Resolving refs"),  # names the stage only
        _frame("Resolving refs", 10),
        _frame("Resolving refs", 100),
        "\u25c7  Indexed 3971 files",
    ]
    seen: list[tuple[int, int | None, str]] = []

    def fake_refresh(project_root: Path, *, on_output, **_kw: object) -> Path:  # noqa: ANN001
        task = progress.tasks[0]
        seen.append((task.completed, task.total, task.description))
        for line in lines:
            on_output(line)
            task = progress.tasks[0]
            seen.append((task.completed, task.total, task.description))
        return project_root / ".codegraph" / "codegraph.db"

    monkeypatch.setattr(codegraph_crawler, "refresh_codegraph_index", fake_refresh)

    with Progress() as progress:
        crawler = CodeGraphCrawler(progress, project_root=tmp_path, image=None)
        crawler.run()
        final = progress.tasks[0]

    assert crawler.error is None and crawler.warning is None
    # Before the first stage: today's pulsing task, named after the command.
    assert seen[0] == (0, None, "codegraph init -i")
    during = seen[1:]
    completed = [c for c, _t, _d in during]
    assert completed == sorted(completed)  # never decreases
    assert max(completed) < 100  # never 100 before success
    assert [d for _c, _t, d in during][0] == "codegraph init -i"  # banner: no change
    # Stage keys only, never CodeGraph's own text; the totals are the scale.
    assert {d for _c, t, d in during if t is not None} == {
        "scanning",
        "parsing",
        "resolving",
    }
    assert {t for _c, t, _d in during if t is not None} == {100}
    # Bands: parsing 44% = 5 + 44 * 45 // 100; resolving 10% = 50 + 4.
    assert (24, 100, "parsing") in during
    assert (54, 100, "resolving") in during
    # A stage named without a percentage changes only the description.
    named = during.index(next(s for s in during if s[2] == "resolving"))
    assert during[named][0] == during[named - 1][0] == 50
    assert (final.completed, final.total) == (100, 100)
    # The step's end is marked at once: the scan keeps running after it.
    assert final.description == "done"


def test_the_stage_scale_is_short_of_100_when_the_refresh_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_refresh(project_root: Path, *, on_output, **_kw: object) -> Path:  # noqa: ANN001
        on_output(_frame("Parsing code", 90))
        raise CodeGraphBootstrapError("`codegraph init -i` failed (exit 1)")

    monkeypatch.setattr(codegraph_crawler, "refresh_codegraph_index", fake_refresh)
    done: list[tuple[int, int | None]] = []

    with Progress() as progress:
        crawler = CodeGraphCrawler(progress, project_root=tmp_path, image=None)
        # `run` marks every task complete on exit, so look before it does.
        original = crawler.report_stage

        def spy(stage: str, percent: int | None) -> None:
            original(stage, percent)
            task = progress.tasks[0]
            done.append((task.completed, task.total))

        crawler.report_stage = spy  # type: ignore[method-assign]
        crawler.run()

    assert done == [(45, 100)]  # 90% of parsing: short of 100 when it failed
    assert crawler.warning is not None and "failed (exit 1)" in crawler.warning
    # The failure is marked on the task as soon as the step ends.
    assert progress.tasks[0].description == "failed"


def test_a_sync_reports_no_stage_and_lands_on_one_of_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_refresh(project_root: Path, *, on_output, **_kw: object) -> Path:  # noqa: ANN001
        on_output("not a progress line")
        return project_root / ".codegraph" / "codegraph.db"

    monkeypatch.setattr(codegraph_crawler, "refresh_codegraph_index", fake_refresh)

    with Progress() as progress:
        crawler = CodeGraphCrawler(progress, project_root=tmp_path, image=None)
        crawler.run()
        task = progress.tasks[0]

    assert (task.completed, task.total) == (1, 1)
    assert task.description == "done"


def test_the_stage_bands_are_contiguous_and_stop_short_of_100() -> None:
    bands = [
        codegraph_crawler.STAGE_BANDS[k]
        for k in ("scanning", "parsing", "resolving", "copying", "syncing")
    ]
    assert bands[0][0] == 0 and bands[-1][1] < 100
    assert all(a[1] == b[0] for a, b in zip(bands, bands[1:]))
    assert parse_progress(_frame("Parsing code", 44)) == ("parsing", 44)


def test_scratch_stages_and_the_source_reach_the_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plan 65 step 3: ``copying`` / ``syncing`` enter their bands; the source is passed."""
    seen: list[tuple[int, str]] = []
    got: dict[str, object] = {}

    def fake_refresh(project_root: Path, *, on_output, on_stage, source, **_kw):  # noqa: ANN001, ANN202
        got["source"] = source
        on_output(_frame("Resolving refs", 100))
        for stage in ("copying", "syncing", "bogus"):
            on_stage(stage)
            task = progress.tasks[0]
            seen.append((task.completed, task.description))
        return project_root / ".codegraph" / "codegraph.db"

    monkeypatch.setattr(codegraph_crawler, "refresh_codegraph_index", fake_refresh)

    with Progress() as progress:
        crawler = CodeGraphCrawler(
            progress, project_root=tmp_path, image=None, source="local"
        )
        crawler.run()

    assert got["source"] == "local"
    # An unknown stage is ignored: the scale stays on syncing.
    assert seen == [(90, "copying"), (95, "syncing"), (95, "syncing")]
