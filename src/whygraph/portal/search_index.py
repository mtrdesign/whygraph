"""The embedding sync of the semantic search mode, run in the portal process.

Plan 75 section 5.6 (the sync contract). A project whose resolved
``[search].mode`` is ``semantic`` keeps one vector for each default-branch
commit (:mod:`whygraph.analyze.embeddings`). This module decides **when**
that sync runs and under which guards; the batches themselves are
:func:`whygraph.analyze.embeddings.sync_batch`.

It is not a route module: the scan runner asks for a sync when a scan ends
(:meth:`whygraph.portal.runner.ScanRunner._execute`), and the runner
imports no ``*_routes`` module. The two routes are in
:mod:`whygraph.portal.search_routes`.

The contract
------------
* **Single-flight** for each project, keyed by project **id** (a slug
  repeats across orgs). A request that arrives while a sync runs sets one
  coalesced rerun flag, and the sync runs once more after it ends, from
  the configuration of that moment.
* **At most** :data:`MAX_CONCURRENT` **batches at once**, portal-wide. A
  sync takes a slot for one batch and gives it back, and the slots go to
  the syncs in the order they asked, so two long syncs never keep a third
  project waiting for more than a batch. Each sync has its own daemon
  thread, never a thread of the request pool.
* **The context is read again before every batch**, from the portal's
  context cache by project id, and the batch runs inside
  :func:`~whygraph.core.context.use_project` with its own usage sink. A
  switch to keyword mode, another model or a removed key therefore ends
  the sync at the next batch.
* **The runner claim is held for one batch only**
  (:meth:`~whygraph.portal.runner.ScanRunner.claim_project`), so a
  removal or an org operation waits for one batch at most. Before each
  batch the sync ends (cancelled, no error) when :func:`stop` was called
  or the runner holds the project or its org
  (:meth:`~whygraph.portal.runner.ScanRunner.is_held`).
* **Attribution.** A sync that a project ``[search]`` save or "Update
  index" started is charged to that member; one that a scan end or a
  search started is System. Source ``scan``, task ``embed``.
* **Backoff.** After a failed sync (any stop code of a batch: no key, a
  refused key or request, a rate limit, a spent budget, no connection,
  ``unexpected``), requests with reason ``search`` for that project are
  ignored for :data:`SEARCH_BACKOFF_SEC` seconds. A save and "Update
  index" are not.

The state is in memory, like the scan runner's: the portal is one process.
:func:`last_error` is one of the fixed codes of
:data:`whygraph.analyze.embeddings.ERROR_CODES`, never exception text, and
no log line of this module carries a provider's answer.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from sqlmodel import col, select

from whygraph.analyze.embeddings import (
    ERROR_INPUT_REJECTED,
    ERROR_UNEXPECTED,
    SEMANTIC,
    STOP_NOT_SEMANTIC,
    STOP_SPACE_CHANGED,
    finish_sync,
    requeue_rejected,
    space_key,
    sync_batch,
)
from whygraph.core.context import ProjectContext, use_project
from whygraph.core.usage import use_usage_sink
from whygraph.services.llm import LlmError

from .context import ProjectNotFound
from .db import data_dir, get_session
from .models import Organization, Project
from .paths import check_project_db, check_project_paths
from .runner import ORG_DELETE_WAIT_SEC, ProjectBusy
from .usage import PortalUsageSink, system_sink_for, usage_sink_for

if TYPE_CHECKING:
    from .deps import PortalState
    from .security import Principal

_log = logging.getLogger(__name__)

MAX_CONCURRENT = 2
"""Batches at once, portal-wide; a sync waits for a slot before each batch."""

SEARCH_BACKOFF_SEC = 600.0
"""How long a failed sync keeps searches from starting the next one."""

SLOT_POLL_SEC = 0.2
"""How often a sync that waits for a slot looks at its stop flag."""

REASON_SAVE = "save"
"""A member saved the project's ``[search]`` (charged to that member)."""

REASON_REBUILD = "rebuild"
"""A member pressed "Update index": also tries the refused rows again."""

REASON_SCAN = "scan"
"""A scan of the project ended (System)."""

REASON_SEARCH = "search"
"""A semantic search found a commit without a vector (System)."""

REASONS: tuple[str, ...] = (REASON_SAVE, REASON_REBUILD, REASON_SCAN, REASON_SEARCH)
"""Every ``reason`` :func:`request_sync` takes."""

MEMBER_REASONS: frozenset[str] = frozenset({REASON_SAVE, REASON_REBUILD})
"""The reasons whose sync is charged to the member who asked."""

STARTED = "started"
"""``request_sync``: a sync started on its own thread."""

QUEUED = "queued"
"""``request_sync``: a sync runs already; it will run once more after it ends."""

SKIPPED = "skipped"
"""``request_sync``: nothing started (not semantic, linked, unknown, the backoff,
or no thread could start)."""

_COMPLETED = "completed"  # nothing remained; the other spaces were deleted
_FAILED = "failed"  # a fixed error code ended the sync
_CANCELLED = "cancelled"  # stop(), a held project or org, or the project is gone
_SUPERSEDED = "superseded"  # the mode or the space changed during the sync


@dataclass(frozen=True)
class _Request:
    """One coalesced request: why, for whom, and whether refused rows are retried."""

    reason: str
    member: Principal | None = None
    retry_rejected: bool = False

    def merged(self, later: _Request) -> _Request:
        """This request joined with a ``later`` one (the rerun flag is one request)."""
        member = later.member if later.member is not None else self.member
        charged = later if later.member is not None or self.member is None else self
        return _Request(
            reason=charged.reason,
            member=member,
            retry_rejected=self.retry_rejected or later.retry_rejected,
        )


@dataclass
class _Run:
    """One pass of a job: its request, its stop flag and its end."""

    request: _Request
    stop: threading.Event = field(default_factory=threading.Event)
    ended: threading.Event = field(default_factory=threading.Event)


@dataclass
class _Job:
    """A project's sync in flight: the current run and the rerun flag."""

    project_id: int
    run: _Run
    rerun: _Request | None = None


@dataclass(frozen=True)
class _Target:
    """What a run reads from the project's and the org's rows at its start."""

    id: int
    org_id: int
    org_slug: str
    slug: str
    name: str


@dataclass(frozen=True)
class _Bound:
    """The fields of a bound project that :func:`usage_sink_for` reads."""

    id: int
    org_id: int
    slug: str
    name: str
    ctx: ProjectContext


@dataclass(frozen=True)
class _Outcome:
    """How a run ended; ``error`` is a fixed code or ``None``."""

    status: str
    error: str | None = None


_LOCK = threading.Lock()
"""Guards the three maps below and every job's ``run`` / ``rerun``."""

_JOBS: dict[int, _Job] = {}
"""Project id -> its sync in flight (the single-flight map)."""

_LAST_ERROR: dict[int, str] = {}
"""Project id -> the fixed code its last sync ended with, if any."""

_FAILED_AT: dict[int, float] = {}
"""Project id -> ``time.monotonic()`` of its last failed sync."""


class _Slots:
    """The batch slots: at most ``count`` held at once, given out in arrival order.

    A plain semaphore lets the thread that released a slot take it again
    before a waiting thread wakes, so two long syncs could keep every
    other project waiting. Here a waiter keeps its place in the line
    between polls, and a slot goes to the head of the line only.
    """

    def __init__(self, count: int) -> None:
        self._cond = threading.Condition()
        self._free = count
        self._line: deque[object] = deque()

    def acquire(self, halted: Callable[[], bool]) -> bool:
        """Wait for a slot; ``False`` when ``halted()`` turned true first."""
        ticket = object()
        with self._cond:
            self._line.append(ticket)
        while True:
            with self._cond:
                if self._cond.wait_for(
                    lambda: self._free > 0 and self._line[0] is ticket,
                    timeout=SLOT_POLL_SEC,
                ):
                    self._line.popleft()
                    self._free -= 1
                    # A second free slot is for the next in line.
                    self._cond.notify_all()
                    return True
            # Outside the condition: `halted` takes the runner's lock.
            if halted():
                with self._cond:
                    self._line.remove(ticket)
                    self._cond.notify_all()
                return False

    def release(self) -> None:
        """Give a slot back."""
        with self._cond:
            self._free += 1
            self._cond.notify_all()


_SLOTS = _Slots(MAX_CONCURRENT)
"""The portal-wide cap on batches in flight."""


def request_sync(
    state: PortalState,
    project_id: int,
    *,
    reason: str,
    user: Principal | None = None,
) -> str:
    """Ask for an embedding sync of one project; returns at once.

    Parameters
    ----------
    state : PortalState
        The portal state (context cache, runner, usage books).
    project_id : int
        ``projects.id``.
    reason : str
        One of :data:`REASONS`. ``save`` and ``rebuild`` charge ``user``
        and pass the backoff; ``rebuild`` also tries the refused rows
        again. ``scan`` and ``search`` are System.
    user : Principal, optional
        The member who asked, for ``save`` and ``rebuild``. Ignored for
        the other reasons; ``None`` charges System.

    Returns
    -------
    str
        :data:`STARTED` when a sync started on its own thread;
        :data:`QUEUED` when one runs already and the rerun flag is now
        set; :data:`SKIPPED` when nothing was done: the project is
        unknown or linked, its resolved mode is not ``semantic``, a
        ``search`` request arrived within :data:`SEARCH_BACKOFF_SEC`
        seconds of a failed sync, or the sync's thread could not start
        (logged; the next request tries again).

    Raises
    ------
    ValueError
        For an unknown ``reason``.

    Notes
    -----
    The sync itself re-reads everything: the project and its org (a
    deleted or suspended one never embeds), the context before each batch
    and the budget before each call. Nothing here opens the project's
    database or calls a provider on the caller's thread.
    """
    if reason not in REASONS:
        raise ValueError(f"unknown sync reason {reason!r}")
    try:
        ctx = state.contexts.get(project_id)
    except Exception as exc:  # noqa: BLE001 -- unknown project, invalid config
        _log.info(
            "search index: no sync for project %s (%s)",
            project_id,
            type(exc).__name__,
        )
        return SKIPPED
    if ctx.remote is not None or ctx.config.search.mode != SEMANTIC:
        return SKIPPED
    member = user if reason in MEMBER_REASONS else None
    request = _Request(
        reason=reason, member=member, retry_rejected=reason == REASON_REBUILD
    )
    with _LOCK:
        if reason == REASON_SEARCH:
            failed_at = _FAILED_AT.get(project_id)
            if (
                failed_at is not None
                and time.monotonic() - failed_at < SEARCH_BACKOFF_SEC
            ):
                return SKIPPED
        job = _JOBS.get(project_id)
        if job is not None:
            job.rerun = request if job.rerun is None else job.rerun.merged(request)
            return QUEUED
        job = _Job(project_id=project_id, run=_Run(request))
        _JOBS[project_id] = job
    try:
        threading.Thread(
            target=_work,
            args=(state, job),
            name=f"search-index-{project_id}",
            daemon=True,
        ).start()
    except Exception as exc:  # noqa: BLE001 -- e.g. no thread can start
        # The job never ran: leave no trace of it, so the next request starts one.
        with _LOCK:
            if _JOBS.get(project_id) is job:
                del _JOBS[project_id]
            job.run.ended.set()
        _log.warning(
            "search index: no sync thread for project %s (%s)",
            project_id,
            type(exc).__name__,
        )
        return SKIPPED
    return STARTED


def stop(project_ids: Iterable[int], *, wait: float = ORG_DELETE_WAIT_SEC) -> bool:
    """Stop the syncs of ``project_ids`` and wait for their current batch to end.

    Each sync ends before its next batch, as cancelled and without an
    error; its rerun flag is cleared. No vector is deleted. A request that
    arrives afterwards starts a new sync from the configuration of that
    moment.

    Parameters
    ----------
    project_ids : Iterable[int]
        ``projects.id`` values; one without a sync in flight is ignored.
    wait : float, optional
        Seconds to wait, in total, for the current batches to end. The
        default is the runner's
        :data:`~whygraph.portal.runner.ORG_DELETE_WAIT_SEC`; ``0`` only
        sets the flags.

    Returns
    -------
    bool
        ``True`` when no sync of ``project_ids`` is in a batch any more;
        ``False`` when the wait ran out first.
    """
    with _LOCK:
        ended: list[threading.Event] = []
        for project_id in set(project_ids):
            job = _JOBS.get(project_id)
            if job is None:
                continue
            job.rerun = None
            job.run.stop.set()
            ended.append(job.run.ended)
    deadline = time.monotonic() + max(0.0, wait)
    done = True
    for event in ended:
        if not event.wait(max(0.0, deadline - time.monotonic())):
            done = False
    return done


def running(project_id: int) -> bool:
    """Whether a sync of the project is in flight (waiting for a slot counts).

    Parameters
    ----------
    project_id : int
        ``projects.id``.

    Returns
    -------
    bool
        ``True`` from :func:`request_sync`'s :data:`STARTED` until the
        last run of that job ended.
    """
    with _LOCK:
        return project_id in _JOBS


def last_error(project_id: int) -> str | None:
    """The fixed code the project's last sync ended with, or ``None``.

    Parameters
    ----------
    project_id : int
        ``projects.id``.

    Returns
    -------
    str or None
        One of :data:`whygraph.analyze.embeddings.ERROR_CODES`. A complete
        sync clears it, or leaves ``input_rejected`` when the provider
        refused a text. ``bad_request`` means the provider refused the
        request itself (for example an unknown model): no commit was
        marked as refused. A cancelled sync, and one that ended because the
        mode or the space changed, leave it as it was. Lost when the
        portal restarts.
    """
    with _LOCK:
        return _LAST_ERROR.get(project_id)


def _work(state: PortalState, job: _Job) -> None:
    """A job's thread: one run, then one more for each rerun flag."""
    project_id = job.project_id
    while True:
        run = job.run
        try:
            outcome = _run(state, project_id, run)
        except Exception as exc:  # noqa: BLE001 -- recorded as a fixed code
            # Never the message or a traceback: it can carry a provider's answer.
            _log.warning(
                "search index: sync of project %s failed: code=%s (%s)",
                project_id,
                ERROR_UNEXPECTED,
                type(exc).__name__,
            )
            outcome = _Outcome(_FAILED, ERROR_UNEXPECTED)
        with _LOCK:
            _note(project_id, outcome)
            run.ended.set()
            rerun, job.rerun = job.rerun, None
            if (
                rerun is not None
                and outcome.status == _FAILED
                and rerun.reason == REASON_SEARCH
            ):
                rerun = None  # the backoff: a search starts nothing after a failure
            if rerun is None:
                if _JOBS.get(project_id) is job:
                    del _JOBS[project_id]
                return
            job.run = _Run(rerun)


def _note(project_id: int, outcome: _Outcome) -> None:
    """Record how a run ended (the caller holds :data:`_LOCK`)."""
    if outcome.status == _COMPLETED:
        _FAILED_AT.pop(project_id, None)
        if outcome.error is None:
            _LAST_ERROR.pop(project_id, None)
        else:
            _LAST_ERROR[project_id] = outcome.error
    elif outcome.status == _FAILED:
        _LAST_ERROR[project_id] = outcome.error or ERROR_UNEXPECTED
        _FAILED_AT[project_id] = time.monotonic()


def _target(project_id: int) -> _Target | None:
    """The project a run works on, or ``None`` when it must not embed.

    ``None`` for a missing, linked, uninitialized or soft-deleted project,
    and for a project of a soft-deleted or suspended org.
    """
    with get_session() as session:
        row = session.exec(
            select(Project, Organization)
            .join(Organization, col(Organization.id) == col(Project.org_id))
            .where(Project.id == project_id)
        ).first()
        if row is None:
            return None
        project, org = row
        if (
            project.id is None
            or org.id is None
            or project.source == "platform"
            or project.initialized_at is None
            or project.deleted_at is not None
            or org.deleted_at is not None
            or org.suspended_at is not None
        ):
            return None
        return _Target(
            id=project.id,
            org_id=org.id,
            org_slug=org.slug,
            slug=project.slug,
            name=project.name,
        )


def _run(state: PortalState, project_id: int, run: _Run) -> _Outcome:
    """One pass: run batches, each in its own slot, until one says to end."""
    target = _target(project_id)
    if target is None:
        return _Outcome(_CANCELLED)

    def halted() -> bool:
        return run.stop.is_set() or state.runner.is_held(target.id, target.org_id)

    return _batches(state, target, run, halted)


def _sink(
    state: PortalState, target: _Target, ctx: ProjectContext, member: Principal | None
) -> PortalUsageSink:
    """The usage sink of one batch: the member's, or System."""
    if member is None:
        return system_sink_for(
            state,
            org_id=target.org_id,
            org_slug=target.org_slug,
            project_id=target.id,
            project_slug=target.slug,
            project_name=target.name,
            ctx=ctx,
        )
    bound = _Bound(
        id=target.id, org_id=target.org_id, slug=target.slug, name=target.name, ctx=ctx
    )
    return usage_sink_for(
        state,
        bound,  # type: ignore[arg-type]  # the fields usage_sink_for reads
        source="scan",
        org_slug=target.org_slug,
        principal=member,
        user_id=member.user_id,
    )


def _database_ready(state: PortalState, ctx: ProjectContext) -> bool:
    """Whether the project's database exists, checked and migrated; never creates it."""
    if ctx.config.whygraph_db is None:
        return False
    db_path = Path(ctx.config.whygraph_db)
    check_project_paths(ctx.root)
    check_project_db(data_dir(), db_path)
    if not db_path.is_file():
        return False
    state.migrations.ensure(ctx)
    return True


def _batches(
    state: PortalState, target: _Target, run: _Run, halted: Callable[[], bool]
) -> _Outcome:
    """Run batches, each under its own slot, context, usage sink and runner claim."""
    space: str | None = None
    first = True
    refused = False
    while True:
        # The slot is held for one batch, like the claim, so a long sync
        # gives the other projects a turn after each batch. It is taken
        # before the claim: a sync that waits for a slot holds off no removal.
        slots = _SLOTS
        if not slots.acquire(halted):
            return _Outcome(_CANCELLED)
        try:
            if halted():
                return _Outcome(_CANCELLED)
            try:
                ctx = state.contexts.get(target.id)
            except ProjectNotFound:
                return _Outcome(_CANCELLED)
            if ctx.remote is not None or ctx.config.search.mode != SEMANTIC:
                return _Outcome(_SUPERSEDED)
            sink = _sink(state, target, ctx, run.request.member)
            try:
                # The claim covers every write of the batch, and nothing else:
                # a removal waits for one batch at most.
                with (
                    state.runner.claim_project(target.id),
                    use_project(ctx),
                    use_usage_sink(sink),
                ):
                    if first:
                        if not _database_ready(state, ctx):
                            return _Outcome(_CANCELLED)
                        if run.request.retry_rejected:
                            try:
                                requeue_rejected(space_key(ctx.config))
                            except LlmError:
                                pass  # the batch reports it
                        first = False
                    result = sync_batch(expected_space=space)
                    # A batch that did nothing never loops: the sync is over.
                    done = result.stop is None and not (
                        result.remaining and (result.embedded or result.rejected)
                    )
                    if done and result.space is not None:
                        finish_sync(result.space)
            except ProjectBusy:
                return _Outcome(_CANCELLED)
        finally:
            slots.release()
        if space is None:
            space = result.space
        if result.error == ERROR_INPUT_REJECTED:
            refused = True
        if result.stop in (STOP_NOT_SEMANTIC, STOP_SPACE_CHANGED):
            return _Outcome(_SUPERSEDED)
        if result.stop is not None:
            return _Outcome(_FAILED, result.stop)
        if done:
            return _Outcome(_COMPLETED, ERROR_INPUT_REJECTED if refused else None)


__all__ = [
    "MAX_CONCURRENT",
    "MEMBER_REASONS",
    "QUEUED",
    "REASONS",
    "REASON_REBUILD",
    "REASON_SAVE",
    "REASON_SCAN",
    "REASON_SEARCH",
    "SEARCH_BACKOFF_SEC",
    "SKIPPED",
    "STARTED",
    "last_error",
    "request_sync",
    "running",
    "stop",
]
