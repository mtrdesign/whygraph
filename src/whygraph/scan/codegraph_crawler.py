"""CodeGraphCrawler — refresh the CodeGraph index alongside the crawl.

Runs ``codegraph init -i`` (first index) or ``codegraph sync -q``
(incremental) as one more :class:`Crawler` thread, so the index builds
concurrently with the git / GitHub / analyze crawlers instead of blocking
before them. CodeGraph writes ``.codegraph/`` and has no data dependency
on the WhyGraph DB, so it can safely overlap the entire scan.

The refresh is **best-effort**: only the MCP rationale / evidence tools
read the index, not the crawl. A :class:`CodeGraphBootstrapError` (tool
missing, non-zero exit) is therefore swallowed into :attr:`warning`
rather than failing the scan; any other exception propagates into the
base class's :attr:`Crawler.error` and surfaces as a real failure.

Subprocess output is captured (``capture=True``) rather than streamed so
it cannot corrupt the shared :class:`rich.progress.Progress` display; the
captured tail is folded into :attr:`warning` on failure. A full build's
lines are also read as they appear (:func:`parse_progress`) and drive one
rising 0-100 scale, see :data:`STAGE_BANDS`.
"""

from __future__ import annotations

import threading
from pathlib import Path

from rich.progress import Progress

from whygraph.services.codegraph import (
    CodeGraphBootstrapError,
    parse_progress,
    refresh_codegraph_index,
    writer_lock,
)
from whygraph.services.codegraph.writer_lock import lock_dir
from whygraph.services.codegraph.paths import CODEGRAPH_DB_RELPATH

from .crawler import Crawler

WRITER_LOCK_WAIT_SEC: float = 660.0
"""How long the refresh waits for another CodeGraph writer on the same repository."""


STAGE_BANDS: dict[str, tuple[int, int]] = {
    "scanning": (0, 5),
    "parsing": (5, 50),
    "resolving": (50, 90),
    "copying": (90, 95),
    "syncing": (95, 99),
}
"""The span of the 0-100 scale each build stage covers (never reaching 100)."""

STEP_DONE = "done"
"""The task's description once the refresh returned: the UI ends the row then."""

STEP_FAILED = "failed"
"""The task's description once a refresh failure was swallowed into a warning."""


class CodeGraphCrawler(Crawler):
    """Refresh ``<project_root>/.codegraph/codegraph.db`` concurrently.

    Drives an indeterminate (pulsing) progress task until a full build
    reports its first stage; from then on the task has a total of 100 and
    rises through :data:`STAGE_BANDS` (it never decreases and is not 100
    until the refresh succeeds). The stage key is the task's description.
    A refresh that reports no stage (``sync``) lands on 1 of 1. CodeGraph
    bootstrap failures are recorded on :attr:`warning` rather than
    :attr:`Crawler.error`, preserving the best-effort contract.

    Parameters
    ----------
    progress : rich.progress.Progress
        Shared Progress instance owned by the orchestrator.
    project_root : Path
        Repository root whose ``.codegraph/`` index is refreshed.
    image : str or None
        Docker image override for the CodeGraph fallback path; ``None``
        uses the pinned default. Ignored when a local ``codegraph`` binary
        is found.
    strict : bool, optional
        Record a :class:`CodeGraphBootstrapError` on :attr:`Crawler.error`
        (failing the scan) instead of :attr:`warning`. Used by
        the scan child's ``--codegraph-only``, where the index is the whole job.
    require_lock_dir : bool, optional
        A portal-managed child: refuse to run CodeGraph unless the writer
        lock directory is configured (``WHYGRAPH_CODEGRAPH_LOCK_DIR``), so
        it never writes the index unlocked. Default ``False`` (tests).
    source : str, optional
        The project's source (``local``, ``platform``, ``github``), which
        decides whether a full build may run in a scratch directory
        (:func:`~whygraph.services.codegraph.scratch_build.build_via_scratch`).
        Default ``None`` (always in place).

    Attributes
    ----------
    warning : str or None
        Message describing a swallowed :class:`CodeGraphBootstrapError`,
        for the orchestrator to surface after the crawl. ``None`` on
        success.
    """

    def __init__(
        self,
        progress: Progress,
        *,
        project_root: Path,
        image: str | None,
        strict: bool = False,
        require_lock_dir: bool = False,
        source: str | None = None,
    ) -> None:
        super().__init__("codegraph", progress, total=None)
        self._project_root = project_root
        self._image = image
        self._strict = strict
        self._require_lock_dir = require_lock_dir
        self._source = source
        self.warning: str | None = None
        self._completed = 0
        self._staged = False
        self._lock = threading.Lock()

    def _on_output(self, line: str) -> None:
        """Move the task along the scale for one line of CodeGraph's output."""
        parsed = parse_progress(line)
        if parsed is not None:
            self.report_stage(*parsed)

    def _on_stage(self, stage: str) -> None:
        """Enter a scratch-build stage (``copying``, ``syncing``) at its band's start."""
        self.report_stage(stage, 0)

    def report_stage(self, stage: str, percent: int | None) -> None:
        """Show that the build is in ``stage``, ``percent`` of the way through it.

        Parameters
        ----------
        stage : str
            A key of :data:`STAGE_BANDS`; any other is ignored.
        percent : int or None
            Progress through the stage (0-100), or ``None`` to name the
            stage without moving the bar.
        """
        band = STAGE_BANDS.get(stage)
        if band is None:
            return
        with self._lock:
            first = not self._staged
            self._staged = True
            if percent is None:
                if first:
                    self.set_completed(self._completed, stage, total=100)
                else:
                    self.advance(0, description=stage)
                return
            low, high = band
            target = low + max(0, min(100, percent)) * (high - low) // 100
            self._completed = max(self._completed, target)
            self.set_completed(self._completed, stage, total=100 if first else None)

    def work(self) -> None:
        db_path = self._project_root / CODEGRAPH_DB_RELPATH
        verb = "sync" if db_path.exists() else "init -i"
        self.advance(0, description=f"codegraph {verb}")

        try:
            if self._require_lock_dir and lock_dir() is None:
                raise CodeGraphBootstrapError("writer lock directory not configured")
            with writer_lock(self._project_root, wait=WRITER_LOCK_WAIT_SEC) as held:
                if not held:
                    raise CodeGraphBootstrapError(
                        "another CodeGraph writer held the lock for"
                        f" {WRITER_LOCK_WAIT_SEC:g} s"
                    )
                refresh_codegraph_index(
                    self._project_root,
                    image=self._image,
                    capture=True,
                    on_output=self._on_output,
                    on_stage=self._on_stage,
                    source=self._source,
                )
        except CodeGraphBootstrapError as exc:
            if self._strict:
                raise
            self.warning = f"CodeGraph refresh skipped — {exc}"
            # Mark the end now: the scan runs on (Core commits) after this
            # step, and its result event comes only at the very end.
            self.advance(0, description=STEP_FAILED)
            return

        # Land the bar on a clean "complete" only now that the refresh has
        # returned: 100 of 100 after a staged build, else 1 of 1.
        if self._staged:
            self.set_completed(100, STEP_DONE)
        else:
            self.set_total(1)
            self.advance(1, description=STEP_DONE)
        self.summary = "synced" if verb == "sync" else "indexed"
