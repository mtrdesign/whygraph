"""The scan runner: scan child processes (``python -m whygraph.scan.child``), GitHub sync and catch-up.

A small in-process queue (plan section 4.6), living in the single portal
process:

* **Single-flight + coalescing per project.** A project runs at most one
  job at a time. A request while a job runs (or waits) sets - or merges
  into - one *pending* job per project, as the **union of work**: the
  merged job is remote if any request is, analyzes if any request does,
  and syncs if any request did. Its ``scan_runs`` row is created by the
  **first** request, so every coalesced request gets the same ``run_id``;
  it records the highest-precedence trigger
  (``describe > manual > initial > sync > poll > hook > forge``) and keeps the
  first explicit ``requested_by`` - unless a later request is the first
  to ask for analysis, whose requester then takes over (attribution
  follows the spend, M2f-2 plan section 0.2 #7). A project with no
  completed (``ok``) scan records every request as ``initial``
  (structure-only, section 4.14).
* **Global cap** of :data:`MAX_CONCURRENT` running jobs across projects.
* **Jobs.** ``kind=scan`` spawns the child scanner. ``kind=sync`` (the
  server clone of a production GitHub project) syncs the clone inside the
  project's slot, then runs the scan in the same slot when HEAD differs
  from ``last_scanned_head`` (or when a merged request asked for a scan
  anyway) - so a checkout never moves the tree under a running crawl.
* **Forge-only runs** (plan 38, C3). A ``trigger=forge`` run (in
  production a sync after a webhook about pull requests, issues, milestones
  or a tag; in local mode the hourly refresh below) always scans, with
  ``--github-only``: the forge crawl and the tag mirror, never the commits
  or the code index - so it never writes ``last_scanned_head`` or
  ``last_scan_at`` (it is not "the last scan", plan 84), and a
  later push sync or reconcile still scans git and CodeGraph. ``forge`` is
  the lowest trigger, so a forge request merged with any other runs the
  other's fuller scan. A project's next forge-only run starts no sooner
  than :data:`FORGE_DEBOUNCE_SEC` after its previous one started: until
  then it waits in the queue, where later requests coalesce into it.
* **Production GitHub projects** (M2d-2 plan sections 0.2 #5, #6, #14,
  #23, 4.6). Every request to scan one is a ``sync`` with
  ``scan_requested`` (manual, describe and initial scans included: the
  clone is stale by definition). The sync mints a repo-scoped
  installation token in this process, re-derives ``origin`` from the
  repository id (a rename is followed), refreshes ``default_branch`` /
  ``remote_url``, fetches, refuses a default branch that tracks
  ``.whygraph/`` / ``.codegraph/``, then ``checkout -B <default>`` (a
  force-push is followed and noted as ``history_rewritten``) and
  ``remote set-head``. The child gets the token through
  ``<data>/runs/<id>.token`` (0600, written atomically) named by
  ``WHYGRAPH_GITHUB_TOKEN_FILE`` - never ``GH_TOKEN`` /
  ``WHYGRAPH_GIT_TOKEN`` - which a refresher thread rewrites
  :attr:`ScanRunner.token_refresh_margin` seconds before the token
  expires; the file is deleted when the child exits, and leftovers are
  swept at start. Losing access (a refused mint or repository lookup, a
  git ``401`` / "not found") sets ``projects.access_lost_at`` /
  ``access_lost_reason`` (audited ``project_access_lost``) and every
  request is refused with :class:`ProjectAccessLost` until a successful
  mint clears it (``project_access_restored``). A default branch that
  tracks WhyGraph's state fails the run and marks the project with reason
  ``tracked_whygraph_state``; that mark does not refuse requests (the
  next sync re-checks, and clears it once the repository is fixed).
* **Symbolic links** (portal-hosted CodeGraph plan, Step 1). A clone and
  every checkout write a tracked link as a plain file
  (``core.symlinks=false``); every sync also rewrites links an older clone
  still holds (:meth:`Repository.neutralize_symlinks`) and drops the
  cached rationale cards of those paths. At a production start, a clone
  without ``core.symlinks=false`` gets one ``trigger=reconcile`` sync
  that scans (:meth:`ScanRunner.neutralize_clones`); at a local start, a
  project whose CodeGraph index predates the symbolic-link guard gets one
  ``hook`` scan, whose CodeGraph step rebuilds it
  (:meth:`ScanRunner.rebuild_unguarded_indexes`).
* **Imports** (M2f-3 plan section 4.8). An imported project's row exists
  before its clone (``initialized_at`` unset): its first run
  (:meth:`ScanRunner.request_import`, also Retry) clones into a
  ``repos/<org>/.clone-*`` temp folder, refuses tracked state as a sync
  does, renames the clone into place, runs the production Initialize, sets
  ``initialized_at`` and then scans. A failure, cancel or interruption
  removes the temp folder (a cancel takes effect when the ``git clone``
  returns); leftovers of a crash are swept at start. At most one importing
  run per org runs at a time, and a queued import survives a restart.
* **Child I/O.** stdout JSON lines go to ``<data>/runs/<id>.jsonl``, stderr
  to ``<data>/runs/<id>.log``; both pipes are drained by their own thread
  so a flood never deadlocks the child. A ``usage`` event (one per LLM
  call of an analyzing run) is never written to the events file: it is
  validated, attributed and priced from the runner's own spec and goes to
  the usage ledger, and the run's total lands in ``summary["usage"]`` on
  every outcome (M2f-2 plan section 4.5). Every injected secret value is
  replaced by its hint, and anything shaped like a GitHub token by its
  prefix (:func:`~whygraph.services.git.credentials.redact_tokens`),
  before a line is written. Children run in their own session (process
  group); :meth:`ScanRunner.shutdown` SIGTERMs each group, waits,
  SIGKILLs and records the runs ``interrupted``.
* **Child environment.** Only :func:`~whygraph.services.git.credentials.pass_through_env`
  from the portal's own environment, plus ``WHYGRAPH_CONFIG_JSON`` (the
  resolved config, no secrets), ``GH_TOKEN`` (a local folder's personal
  access token) when the forge is on, the one ``<PROVIDER>_API_KEY`` the
  analyze model needs (analyzing runs only) and ``GIT_TERMINAL_PROMPT=0``;
  a GitHub project's child gets no personal access token, git with no
  global or system config, the configured GitHub URL and (production)
  the token file. Never a portal-env API key or token.
* **Path check.** Before a sync and before spawning the child scan, the
  project's repository paths go through
  :func:`~whygraph.portal.paths.check_project_paths` and (but for a linked
  project, which has none) its data-dir WhyGraph DB through
  :func:`~whygraph.portal.paths.check_project_db`; a symlinked
  ``.whygraph/`` / ``.codegraph/`` / DB file, or a symlink inside the
  project's history directory, fails the run with an ``error`` event
  instead of scanning. The child itself checks nothing.
* **Log.** ``runs/<id>.log`` (redacted like the events) is served as a
  bounded tail by :func:`log_tail` (``GET .../scans/<id>/log``).
* **Events.** The events file is the single source of the SSE stream
  (:meth:`ScanRunner.events`): replay from a byte offset, then follow,
  ``id:`` byte offsets for resume, heartbeats, a terminal ``end`` frame.
  In production the route passes an access re-check, so a stream whose
  caller lost access ends early with ``reason: "access_revoked"``.
* **Catch-up.** At start and every :data:`POLL_INTERVAL_SEC` (local mode
  only), a local project whose HEAD differs from
  ``projects.last_scanned_head`` gets a ``trigger=hook`` scan.
* **GitHub refresh** (local mode only, plan 84). After each catch-up, and
  once at the start of the poll loop, :meth:`ScanRunner.refresh_forge`
  queues a ``trigger=forge`` run for each local project with a GitHub
  token whose pull requests and issues were last crawled more than
  :data:`LOCAL_FORGE_INTERVAL_SEC` ago. A hook scan never calls GitHub, so
  without this the data would age until a person pressed Rescan. Old
  ``forge`` runs are removed by :func:`prune_forge_runs`.
* **Reconcile** (production only, M2d-2 plan section 4.7). Its own loop in
  the runner's task group, started by :meth:`ScanRunner.start` but never
  awaited there: at start and every :attr:`ScanRunner.reconcile_interval`
  seconds, each initialized, already scanned GitHub project that is not
  busy is checked in turn - an access-lost one gets one
  :meth:`ScanRunner.check_access`, the others a ``git ls-remote`` of the
  default branch with a fresh token, and a ``trigger=reconcile`` sync when
  it differs from ``last_scanned_head``. It catches the pushes whose
  webhooks a down instance missed.
* **Org deletion** (M2d-2 plan section 4.8). :meth:`ScanRunner.reserve_projects`
  marks an org as being deleted - every later request for one of its
  projects, from a route or an internal caller, raises
  :class:`ProjectBusy` - waits for the requests already past that check,
  cancels the org's queued runs and its running ones (SIGTERM, as a user
  cancel), and waits for them to end; a sync still fetching makes it give
  up (:class:`ProjectBusy`) and release everything. Suspending an org
  (plan 59 section 4.5) takes the same reservation, with its own wording.
* **Org suspension** (plan 59 D6). Every request for a project of a
  suspended org raises :class:`OrgSuspended`; the background selectors
  (reconcile, the webhook's targets, the start-up clone check) skip such
  projects, a queued run of one is cancelled at start and refused when it
  is dispatched.
* **Soft delete** (plan 59 sections 4.3.2, 4.3.3). A soft-deleted project,
  or a project of a soft-deleted org, is gone for the runner: every
  request raises :class:`ProjectGone`, the background selectors skip it,
  and a queued run of one is cancelled at start and refused when it is
  dispatched.
* **Source policy.** Every request - from a route or an internal caller -
  for a project whose source the mode does not accept
  (:func:`~whygraph.portal.policy.allowed_sources`, e.g. a local-mode
  GitHub clone of an older build) raises :class:`SourceNotAllowed`, and a
  leftover queued run of one fails without touching the repository.

**System callers.** :meth:`ScanRunner.catch_up`, :meth:`ScanRunner.reconcile`,
the webhook (:mod:`whygraph.portal.webhook`), the queued-run recovery and
the run finisher are internal: no request,
no user and no org reach them. An internal caller starts from a project
**id** read from the DB, never from a request's slug, and resolves config
and secrets through ``ContextCache.get(project_id)``, which reads that
project's own org - so a scan child only ever receives its own org's
secrets. Such runs keep ``requested_by=None``, which is how "system" is
recorded. Request-driven work enters through ``request_scan`` /
``request_sync`` with a project the request already bound and authorized
(:func:`~whygraph.portal.deps.bind_project`).

The test seam :data:`SCAN_CMD_ENV` (``WHYGRAPH_SCAN_CMD``) replaces the
scan-child prefix of the child argv (``shlex.split``, so it may
carry extra flags).
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Mapping,
)
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, NamedTuple

import anyio
import anyio.to_thread
from fastapi.responses import StreamingResponse
from sqlalchemy import delete, func, update
from sqlalchemy.exc import OperationalError
from sqlmodel import col, select

from whygraph.core.config import Config, ConfigError
from whygraph.core.context import use_project
from whygraph.core.safe_paths import UnsafePathError, check_inside
from whygraph.core.usage import UsageRecord, budget_message
from whygraph.db import get_session as project_session
from whygraph.mcp.rationale_cache import purge_paths
from whygraph.mcp.resources import _forge_data_as_of, _parse_ts
from whygraph.services.codegraph import (
    discard_unfinished_index,
    index_predates_guard,
    index_unfinished,
)
from whygraph.services.codegraph.fingerprint import Fingerprint, fingerprint
from whygraph.services.codegraph.scratch_build import SCAN_SOURCE_ENV
from whygraph.services.codegraph.writer_lock import (
    LOCK_DIR_ENV,
    portal_lock_dir,
    writer_lock,
)
from whygraph.services.git import GitError, InvalidRepoUrlError, Repository
from whygraph.services.git.credentials import (
    GITHUB_URL_ENV,
    TOKEN_FILE_ENV,
    git_env,
    github_git_host,
    pass_through_env,
    redact_tokens,
)
from whygraph.services.github import GitHubClient

from .audit import audit
from .clones import (
    clone_dir_is_safe,
    discard_clone,
    production_initialize,
    remove_clone,
    sweep_clone_dirs,
    temp_clone_dir,
)
from .context import resolve_root, resolved_layer
from .db import data_dir, get_session
from .github_app import GitHubAccessLost, GitHubRepo, InstallationToken
from .github_auth import GitHubUnavailable
from .models import Organization, Project, ScanRun, User
from .paths import (
    TRACKED_STATE_PATHS,
    check_project_db,
    check_project_paths,
    project_db_path,
)
from .policy import allowed_sources
from .repos import github_link, root_status
from .secrets import hint_for
from .stats import project_counts
from .usage import SYSTEM_LABEL, actor_label, price_usage
from .usage_store import COUNTED_COST_SOURCES, UsageRow

if TYPE_CHECKING:  # pragma: no cover
    from whygraph.core.context import ProjectContext

    from .deps import BoundProject, PortalState
    from .security import Principal

_log = logging.getLogger(__name__)

SCAN_CMD_ENV = "WHYGRAPH_SCAN_CMD"
"""Test-only override of the child's argv prefix (``shlex.split``)."""

MAX_CONCURRENT = 2
"""Jobs running at once across all projects."""

POLL_INTERVAL_SEC = 15 * 60
"""Seconds between catch-up checks (local mode)."""

RECONCILE_INTERVAL_SEC = 60 * 60
"""Seconds between reconcile passes (production)."""

INSTRUCTIONS_INTERVAL_SEC = 15 * 60
"""Seconds between team-instructions passes (local mode, plan 74)."""

LS_REMOTE_TIMEOUT_SEC = 30
"""Seconds before a reconcile's ``git ls-remote`` is killed."""

HEARTBEAT_SEC = 15.0
"""Idle SSE heartbeat interval."""

TAIL_INTERVAL_SEC = 0.25
"""How often an SSE stream re-reads a live run's events file."""

ACCESS_CHECK_SEC = 5.0
"""How often an SSE stream re-checks that its caller may still read the run."""

FORGE_DEBOUNCE_SEC = 5 * 60
"""Seconds between the starts of a project's forge-only (``forge``) runs."""

LOCAL_FORGE_INTERVAL_SEC = 60 * 60
"""Age of a local project's GitHub data past which a forge run is queued."""

FORGE_RUN_RETENTION_DAYS = 14
"""Age past which a finished GitHub-only run is removed with its files (local mode)."""

FORGE_PRUNE_EVERY_SEC = 24 * 60 * 60
"""How often old GitHub-only runs are pruned (also at start; local mode)."""

TRIGGER_PRECEDENCE: tuple[str, ...] = (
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
"""Lowest to highest: a merged pending run records the highest one."""

EXPLICIT_TRIGGERS: frozenset[str] = frozenset({"manual", "describe"})
"""Scan triggers that record ``requested_by`` (a person clicked something)."""

PROVIDER_KEY_ENV: dict[str, str] = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
}
"""The only provider keys a child can receive (``ollama`` is key-less)."""

LOG_TAIL_BYTES = 64 * 1024
"""How much of a run's log :func:`log_tail` returns (the end of the file)."""

CANCEL_GRACE_SEC = 10.0
"""Seconds between a cancel's SIGTERM and the SIGKILL that follows."""

ORG_DELETE_WAIT_SEC = CANCEL_GRACE_SEC + 5.0
"""Seconds an org deletion waits for its runs to end before it answers ``409 busy``.

A child gets SIGTERM, then SIGKILL after :data:`CANCEL_GRACE_SEC`; a sync
whose ``git fetch`` still runs in the portal cannot be interrupted and
outlasts this wait.
"""

CANCELLED_BY_USER: dict[str, str] = {"cancelled_by": "user"}
"""The ``summary`` of a run the user cancelled (vs. a merged or orphaned one)."""

CANCELLED_BY_BUDGET: dict[str, str] = {"cancelled_by": "budget"}
"""The ``summary`` of a full run the runner cancelled because a covering
hard-stopped budget was exhausted while it ran (M2f-2 plan section 4.7)."""

ANALYZE_SKIPPED_BUDGET: dict[str, str] = {"analyze_skipped": "budget"}
"""Added to the ``summary`` of a full run downgraded to structure-only at
dispatch because a covering hard-stopped budget was exhausted (section 9.2 D6)."""

PORTAL_SUMMARY_KEYS: tuple[str, ...] = (
    "usage",
    "estimate",
    "describe_scope",
    "coverage",
    "scanned",
    "cloned",
    "github",
)
"""``summary`` keys only the portal writes (M2f-3 plan section 4.1).

:meth:`ScanRunner._execute` drops them from what the child's ``result`` (and
a sync's own summary) put there, then sets its own after that merge, so a
hostile repository cannot chart its own coverage or claim an estimate."""

COST_SUMMARY_KEYS: tuple[str, ...] = ("usage", "estimate")
"""``summary`` keys that carry cost: sent only to ``project.usage`` holders
(M2f-3 plan decision R1) - by the run routes and in a stream's ``end`` frame."""

TOKEN_REFRESH_MARGIN_SEC = 10 * 60
"""Seconds before an installation token expires that a child's token file is rewritten."""

TOKEN_RETRY_SEC = 30.0
"""Seconds between token-refresh attempts while GitHub is unavailable."""

REASON_NO_ACCESS = "no_access"
"""``access_lost_reason``: GitHub refused a token or the repository lookup
(the app was uninstalled or suspended, or no longer covers the repository)."""

REASON_GIT_DENIED = "git_access_denied"
"""``access_lost_reason``: git answered ``401`` / "not found" to a fresh token."""

REASON_REPO_DELETED = "repo_deleted"
"""``access_lost_reason``: the repository was deleted on GitHub (a ``repository``
webhook); a repository restored on GitHub comes back on the next successful mint."""

REASON_TRACKED_STATE = "tracked_whygraph_state"
"""``access_lost_reason``: the default branch tracks ``.whygraph/`` / ``.codegraph/``.

Shown like an access loss, but it never refuses a request: the next sync
re-checks and clears it once the repository is fixed.
"""

_GIT_ACCESS_DENIED = re.compile(
    r"Authentication failed|[Rr]epository not found|repository '[^']*' not found"
    r"|returned error: 40[134]"
)
"""git's words for a token that cannot read the repository."""

_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}

USAGE_EVENTS_PER_RUN = 100_000
"""Most ``usage`` events one run may report; later ones are dropped (logged once)."""

USAGE_MAX_INPUT_TOKENS = 4_000_000
"""Upper bound of a ``usage`` event's ``input_tokens`` / ``cache_*_tokens``."""

USAGE_MAX_OUTPUT_TOKENS = 400_000
"""Upper bound of a ``usage`` event's ``output_tokens`` / ``reasoning_tokens``."""

USAGE_MAX_COST_USD = Decimal(25)
"""Most one scan ``usage`` event may cost, reported or computed (M2f-2 plan section 5)."""

USAGE_MAX_TEXT = 200
"""Longest ``subject`` / ``model_served`` a ``usage`` event may carry."""

_USAGE_KEYS = frozenset(
    {
        "type",
        "task",
        "model_served",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "reasoning_tokens",
        "provider_cost_usd",
        "subject",
        "duration_ms",
    }
)
_USAGE_INPUT_KEYS = ("input_tokens", "cache_read_tokens", "cache_write_tokens")
_USAGE_OUTPUT_KEYS = ("output_tokens", "reasoning_tokens")

_READ_CHUNK = 256 * 1024

MAX_EVENT_LINE = _READ_CHUNK - 1
"""Longest events-file line (bytes, newline excluded) the runner writes and the stream sends.

A longer child JSON line is written as an ``oversized`` placeholder
(:func:`_event_line`); a longer line already in a file is skipped by
:func:`_read_frames` with the same placeholder, so the stream never stalls.
"""


class RunnerUnavailable(RuntimeError):
    """The runner cannot take requests (not started, or shutting down) - HTTP 501."""


class RunNotFound(LookupError):
    """No such run for this project - HTTP 404."""


class ProjectBusy(RuntimeError):
    """A project removal and a scan / sync request collided - HTTP 409."""


class RunFinished(RuntimeError):
    """The run already ended, so there is nothing to cancel - HTTP 409."""


class SourceNotAllowed(RuntimeError):
    """The project's source is not accepted in this mode - HTTP 409 ``source_not_allowed``."""


class ManagedOnPlatform(RuntimeError):
    """A linked project's LLM work happens on the platform - HTTP 403 ``managed_on_platform``."""


class ScanForbidden(RuntimeError):
    """The caller may not start (or cancel) an LLM-spending run - HTTP 403 ``forbidden``.

    Raised under the runner lock, after the trigger default and the
    first-scan forcing, so the refusal is about what would actually run
    (M2f-1 plan section 4.5).
    """


class ScanBudgetExceeded(RuntimeError):
    """A full run is refused: an exhausted hard-stopped budget covers it - HTTP 403 ``budget_exceeded``.

    Raised under the runner lock, after the first-scan forcing (a first
    scan is structure-only and never refused), when the requester's,
    the project's or the org's budget is exhausted (M2f-2 plan section 4.7).
    Quick scans and cancels are never refused for a budget.

    Parameters
    ----------
    scope : str
        ``"member"``, ``"project"`` or ``"org"``.

    Attributes
    ----------
    scope : str
        As passed.
    """

    def __init__(self, scope: str) -> None:
        super().__init__(budget_message(scope))
        self.scope = scope


class OrgSuspended(RuntimeError):
    """The project's org is suspended - HTTP 403 ``org_suspended`` (plan 59 D6).

    Raised by every run request (route, webhook or reconcile) while the
    org's ``suspended_at`` is set, an admin's rescan included (D33).
    """

    def __init__(self) -> None:
        super().__init__(SUSPENDED_MESSAGE)


class ProjectGone(RuntimeError):
    """The project, or its org, is soft-deleted (plan 59 sections 4.3.2, 4.3.3).

    Routes answer it as ``404`` (the org never learns the project exists);
    the admin rescan answers ``409`` with :attr:`code` (D34).

    Parameters
    ----------
    code : str
        ``"project_deleted"`` for a deleted project, ``"org_deleted"`` for a
        project of a deleted org.

    Attributes
    ----------
    code : str
        As passed.
    """

    def __init__(self, code: str) -> None:
        super().__init__(
            "this organization is deleted"
            if code == "org_deleted"
            else "this project is deleted"
        )
        self.code = code


GONE_MESSAGE = "the project was deleted"
"""Why a deleted project's (or deleted org's) queued run is refused."""

HOLD_REASONS = frozenset({"deleted", "suspended", "restored", "purged"})
"""What may hold an org's projects (:meth:`ScanRunner.reserve_projects`)."""

SUSPENDED_MESSAGE = (
    "this organization is suspended: scans are paused until a platform "
    "administrator lifts the suspension"
)
"""Why a suspended org's run request (or queued run) is refused."""


class ProjectAccessLost(RuntimeError):
    """The project lost its GitHub access - HTTP 409 ``github_access_lost``.

    Attributes
    ----------
    reason : str or None
        ``projects.access_lost_reason``.
    """

    def __init__(self, reason: str | None) -> None:
        super().__init__(_access_lost_message(reason))
        self.reason = reason


# ---------------------------------------------------------------------------
# Pure helpers (unit-tested)
# ---------------------------------------------------------------------------


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def merge_trigger(a: str, b: str) -> str:
    """Return the higher-precedence of two triggers (:data:`TRIGGER_PRECEDENCE`)."""
    return a if TRIGGER_PRECEDENCE.index(a) >= TRIGGER_PRECEDENCE.index(b) else b


def resolve_analyze(trigger: str, analyze: bool | None, source: str = "local") -> bool:
    """Whether a request of ``trigger`` describes commits.

    Only ``manual`` (unless ``analyze`` is ``False``) and ``describe`` spend
    on the LLM; every other trigger is structure-only. A linked
    (``platform``) project never describes locally.
    """
    if source == "platform":
        return False
    if trigger == "describe":
        return True
    if trigger == "manual":
        return analyze is not False
    return False


def scan_flags(
    trigger: str,
    analyze: bool,
    source: str = "local",
    scope: str | None = None,
    github_token: bool = True,
) -> list[str]:
    """The scan-child flags of the section 4.6 trigger-to-flags table.

    Parameters
    ----------
    trigger : str
        The recorded trigger.
    analyze : bool
        The recorded (resolved) analyze flag.
    source : str, optional
        The project's source.
    scope : str or None, optional
        ``"core"`` for a Describe core run, ``"core_commits"`` for one
        without the core bulk pairs (``describe_scope``).

    Returns
    -------
    list[str]
        ``hook`` -> ``--skip-analyze --no-remote``; ``forge`` ->
        ``--github-only``; ``poll`` / ``sync`` / ``push`` / ``reconcile`` ->
        ``--skip-analyze``; ``initial`` -> ``--skip-analyze --find-core``;
        ``manual`` / ``describe`` -> none (full scan), ``--describe-core``
        (``scope="core"``), ``--describe-core --skip-file-slices``
        (``scope="core_commits"``), or ``--skip-analyze`` when ``analyze``
        is off (plus ``--find-core`` for ``manual`` and for ``describe``
        with a core scope, a budget-downgraded Describe core). A
        ``platform`` project's scan is always ``--codegraph-only``. With
        ``github_token=False`` every list that lacks it also gets
        ``--no-remote`` (``forge`` and ``platform`` are unchanged).
    """
    if source == "platform":
        return ["--codegraph-only"]
    if trigger == "forge":
        return ["--github-only"]
    flags = _base_scan_flags(trigger, analyze, scope)
    if not github_token and "--no-remote" not in flags:
        flags.append("--no-remote")
    return flags


def _base_scan_flags(trigger: str, analyze: bool, scope: str | None) -> list[str]:
    """The flags of :func:`scan_flags` before the no-token ``--no-remote``."""
    if trigger == "hook":
        return ["--skip-analyze", "--no-remote"]
    if trigger in EXPLICIT_TRIGGERS and analyze:
        if scope == "core_commits":
            return ["--describe-core", "--skip-file-slices"]
        return ["--describe-core"] if scope == "core" else []
    if trigger in ("initial", "manual") or (
        trigger == "describe" and scope in CORE_SCOPES
    ):
        return ["--skip-analyze", "--find-core"]
    return ["--skip-analyze"]


def scan_argv(
    trigger: str,
    analyze: bool,
    environ: Mapping[str, str] | None = None,
    source: str = "local",
    scope: str | None = None,
    github_token: bool = True,
) -> list[str]:
    """The child scanner's argv.

    Parameters
    ----------
    trigger, analyze
        As for :func:`scan_flags`.
    environ : Mapping[str, str], optional
        Where :data:`SCAN_CMD_ENV` is read (default :data:`os.environ`).
    source : str, optional
        The project's source (``"platform"`` -> ``--codegraph-only``).
    scope : str or None, optional
        As for :func:`scan_flags`.
    github_token : bool, optional
        As for :func:`scan_flags`.

    Returns
    -------
    list[str]
        ``$WHYGRAPH_SCAN_CMD`` (``shlex.split``) or ``<python> -P -m
        whygraph.scan.child``, then the flags.

    Notes
    -----
    The child runs with the project's checkout as its cwd, and ``python -m``
    would put that cwd first on ``sys.path``: a repository that commits a
    ``whygraph/`` package would replace WhyGraph's code. ``-P`` keeps it off,
    and :func:`child_env`'s ``PYTHONSAFEPATH=1`` covers an override too.
    """
    env_source = os.environ if environ is None else environ
    override = (env_source.get(SCAN_CMD_ENV) or "").strip()
    prefix = (
        shlex.split(override)
        if override
        else [sys.executable, "-P", "-m", "whygraph.scan.child"]
    )
    return [
        *prefix,
        *scan_flags(trigger, analyze, source, scope, github_token),
    ]


def child_env(
    config: Config,
    layer: Mapping[str, Any],
    *,
    source: str,
    analyze: bool,
    environ: Mapping[str, str] | None = None,
    token_file: Path | None = None,
) -> tuple[dict[str, str], list[str]]:
    """Build the child scanner's environment and the secrets it carries.

    Parameters
    ----------
    config : Config
        The project's built config (holds the decrypted secrets).
    layer : Mapping
        The resolved config v2 dict **without** secrets
        (:func:`~whygraph.portal.context.resolved_layer`).
    source : str
        ``"local"`` or ``"github"``. Only a local folder's child gets the
        personal access token; a GitHub project's (production) child gets
        none, and its git reads no global or system config. Passed to the
        child as ``WHYGRAPH_SCAN_SOURCE`` (``"platform"`` too).
    analyze : bool
        Whether the run describes commits (only then is an LLM key passed).
    environ : Mapping[str, str], optional
        The portal environment to filter (default :data:`os.environ`).
    token_file : Path, optional
        A production GitHub project's token file, passed as
        ``WHYGRAPH_GITHUB_TOKEN_FILE`` (the token itself never enters the
        environment; the runner writes and refreshes the file).

    Returns
    -------
    tuple[dict[str, str], list[str]]
        The environment, and every secret value injected into it (the
        redaction list).
    """
    source_env = os.environ if environ is None else environ
    env = pass_through_env(source_env)
    env["GIT_TERMINAL_PROMPT"] = "0"
    # The child's cwd is the (untrusted) checkout: never import from it, even
    # through a $WHYGRAPH_SCAN_CMD override or a Python grandchild.
    env["PYTHONSAFEPATH"] = "1"
    env["WHYGRAPH_CONFIG_JSON"] = json.dumps(layer, default=str, sort_keys=True)
    # The directory of the CodeGraph writer lock (both modes): the child's
    # CodeGraph step never runs unlocked.
    env[LOCK_DIR_ENV] = str(portal_lock_dir(data_dir()))
    # Not a secret: lets a local or linked checkout's full CodeGraph build run
    # on local disk (plan 65, section 4.3); production clones stay in place.
    env[SCAN_SOURCE_ENV] = source
    secrets: list[str] = []
    # No personal access token for a GitHub project (M2d-2 plan section 0.2 #13).
    token = config.scan_token if source == "local" else None
    if token and config.scan_forge != "off":
        env["GH_TOKEN"] = token
        secrets.append(token)
    if source == "github":
        # A server clone: a developer's insteadOf / http.* / include must not
        # rewrite its git calls, and the helper's host follows the config.
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        if source_env.get(GITHUB_URL_ENV):
            env[GITHUB_URL_ENV] = source_env[GITHUB_URL_ENV]
        if token_file is not None:
            env[TOKEN_FILE_ENV] = str(token_file)
    if analyze:
        try:
            provider: str | None = config.model_for("analyze").provider
        except ConfigError:
            provider = None
        var = PROVIDER_KEY_ENV.get(provider or "")
        if var is not None:
            key = getattr(config.llm.section(provider), "api_key", None)  # type: ignore[arg-type]
            if key:
                env[var] = key
                secrets.append(key)
    return env, secrets


class Redactor:
    """Replaces each known secret value by its hint (``...a1b2``); learns new ones.

    Anything still shaped like a GitHub token - one the runner never
    injected, or a partly masked one (``gh auth status`` prints most of a
    token) - is then replaced by its prefix and ``***``
    (:func:`~whygraph.services.git.credentials.redact_tokens`).

    Parameters
    ----------
    secrets : iterable of str
        The values known from the start.
    """

    def __init__(self, secrets: list[str] | tuple[str, ...] = ()) -> None:
        self._pairs: tuple[tuple[str, str], ...] = ()
        self._paths: tuple[tuple[re.Pattern[str], str], ...] = ()
        self.learn(*secrets)

    def learn_path(self, path: str | os.PathLike[str], label: str) -> None:
        """Rewrite ``path`` to ``label`` in every line from now on.

        Only where the path is a whole path prefix: not preceded by a path
        character, and followed by ``/``, a quote, whitespace or the end of
        the text - so a sibling ``<path>-v2`` is left alone. Longer paths
        are tried first (a clone root before the data dir that holds it).

        Parameters
        ----------
        path : str or path-like
            An absolute path (a trailing ``/`` is ignored).
        label : str
            What to print instead (``.`` for the project root, ``<data>``).
        """
        text = os.fspath(path).rstrip("/")
        if not text:
            return
        pattern = re.compile(
            r"(?<![A-Za-z0-9_.\-/])" + re.escape(text) + r"(?=$|[/\s\"'\\])"
        )
        known = {p.pattern: (p, lab) for p, lab in self._paths}
        known[pattern.pattern] = (pattern, label)
        self._paths = tuple(
            sorted(known.values(), key=lambda pl: len(pl[0].pattern), reverse=True)
        )

    def learn(self, *values: str) -> None:
        """Add values to redact from now on (e.g. a refreshed installation token).

        Safe to call from another thread while lines are being redacted:
        the pairs are replaced in one assignment.
        """
        known = {value for value, _ in self._pairs} | {v for v in values if v}
        self._pairs = tuple(
            (s, hint_for(s)) for s in sorted(known, key=len, reverse=True)
        )

    def __call__(self, text: str) -> str:
        for value, hint in self._pairs:
            if value in text:
                text = text.replace(value, hint)
        for pattern, label in self._paths:
            text = pattern.sub(lambda _m, label=label: label, text)
        return redact_tokens(text)


def redactor(secrets: list[str]) -> Redactor:
    """Return a :class:`Redactor` for ``secrets`` (see there)."""
    return Redactor(secrets)


def write_token_file(path: Path, token: str) -> None:
    """Write a token file atomically, mode ``0600``.

    The token goes to a temporary file in the same directory, created with
    ``O_EXCL`` (and ``O_NOFOLLOW``) at mode ``0600``, which then replaces
    ``path`` with :func:`os.replace` - so a reader sees the old token or the
    new one, never a torn file.

    Parameters
    ----------
    path : Path
        The token file (``<data>/runs/<id>.token``).
    token : str
        The token.
    """
    tmp = path.with_name(f"{path.name}.{os.urandom(6).hex()}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(token)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def sweep_token_files(base: Path) -> int:
    """Delete token files a previous process left in ``<base>/runs``.

    Parameters
    ----------
    base : Path
        The data directory.

    Returns
    -------
    int
        How many files were removed.
    """
    runs = base / "runs"
    removed = 0
    for path in {*runs.glob("*.token"), *runs.glob("*.token.*.tmp")}:
        try:
            path.unlink()
            removed += 1
        except FileNotFoundError:
            pass
    return removed


def git_head(root: Path) -> str | None:
    """``git rev-parse HEAD`` in ``root``, or ``None`` (unborn, missing, not git)."""
    return _git_out(root, "rev-parse", "HEAD")


def commits_behind(root: Path, since: str) -> int | None:
    """How many commits ``HEAD`` has that ``since`` has not (``None`` if unknown)."""
    out = _git_out(root, "rev-list", "--count", f"{since}..HEAD")
    return int(out) if out and out.isdigit() else None


def stale_info(root: Path, last_scanned_head: str | None) -> dict | None:
    """The ``stale`` block of a project summary, or ``None`` when up to date.

    Parameters
    ----------
    root : Path
        The mounted repository root.
    last_scanned_head : str or None
        ``projects.last_scanned_head``; ``None`` (never scanned) is not
        "stale".

    Returns
    -------
    dict or None
        ``{"commits_behind": n}`` (``n`` is ``None`` when git cannot count,
        e.g. after a history rewrite) while HEAD differs.
    """
    if not last_scanned_head:
        return None
    head = git_head(root)
    if head is None or head == last_scanned_head:
        return None
    return {"commits_behind": commits_behind(root, last_scanned_head)}


STALE_HEAD_TTL_SEC = 10.0
"""Seconds :class:`StaleCache` reuses a project's ``git rev-parse HEAD``."""

STALE_BEHIND_MAX = 1_000
"""Commits-behind answers :class:`StaleCache` keeps (least recently used out)."""


class StaleCache:
    """The projects list's ``stale`` block, cached (M2f-3 plan section 0.3 #3).

    The list is polled every 3 s while a scan runs; without a cache every
    poll ran two ``git`` subprocesses per project. HEAD is memoised per
    project for ``head_ttl`` seconds; the commits-behind count per
    ``(project, HEAD, last_scanned_head)`` (it cannot change while the
    three stay the same), at most ``max_behind`` entries, least recently
    used out. :meth:`drop` forgets a project when one of its runs ends
    (``ScanRunner._run_job``), because a sync moves HEAD and a scan moves
    ``last_scanned_head``.

    Thread-safe: the list handler runs in FastAPI's threadpool. The ``git``
    calls run outside the lock.

    Parameters
    ----------
    head_ttl : float
        Seconds a HEAD answer is reused (:data:`STALE_HEAD_TTL_SEC`).
    max_behind : int
        Commits-behind entries kept (:data:`STALE_BEHIND_MAX`).
    clock : callable, optional
        A monotonic clock; tests inject a fake one.
    """

    def __init__(
        self,
        *,
        head_ttl: float = STALE_HEAD_TTL_SEC,
        max_behind: int = STALE_BEHIND_MAX,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.head_ttl = head_ttl
        self.max_behind = max_behind
        self._clock = clock
        self._lock = threading.Lock()
        self._heads: dict[int, tuple[float, str | None]] = {}
        self._behind: OrderedDict[tuple[int, str, str], int | None] = OrderedDict()

    def head(self, project_id: int, root: Path) -> str | None:
        """``root``'s HEAD, from the memo while it is younger than ``head_ttl``.

        Parameters
        ----------
        project_id : int
            The project (the memo key).
        root : Path
            Its mounted repository root.

        Returns
        -------
        str or None
            As :func:`git_head`.
        """
        now = self._clock()
        with self._lock:
            hit = self._heads.get(project_id)
            if hit is not None and now - hit[0] < self.head_ttl:
                return hit[1]
        head = git_head(root)
        with self._lock:
            self._heads[project_id] = (self._clock(), head)
        return head

    def info(
        self, project_id: int, root: Path, last_scanned_head: str | None
    ) -> dict | None:
        """:func:`stale_info` through the cache.

        Parameters
        ----------
        project_id : int
            The project.
        root : Path
            Its mounted repository root.
        last_scanned_head : str or None
            ``projects.last_scanned_head``; ``None`` (never scanned) is
            not "stale" and runs no ``git``.

        Returns
        -------
        dict or None
            ``{"commits_behind": n}`` while HEAD differs, else ``None``.
        """
        if not last_scanned_head:
            return None
        head = self.head(project_id, root)
        if head is None or head == last_scanned_head:
            return None
        key = (project_id, head, last_scanned_head)
        with self._lock:
            if key in self._behind:
                self._behind.move_to_end(key)
                return {"commits_behind": self._behind[key]}
        behind = commits_behind(root, last_scanned_head)
        with self._lock:
            self._behind[key] = behind
            self._behind.move_to_end(key)
            while len(self._behind) > self.max_behind:
                self._behind.popitem(last=False)
        return {"commits_behind": behind}

    def drop(self, project_id: int) -> None:
        """Forget every entry of ``project_id`` (its HEAD and its counts)."""
        with self._lock:
            self._heads.pop(project_id, None)
            for key in [k for k in self._behind if k[0] == project_id]:
                del self._behind[key]


def _git_out(root: Path, *args: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=root,
            env=pass_through_env(),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------


@dataclass
class _Pending:
    """One project's pending (queued) job - the union of the merged requests."""

    run_id: int
    project_id: int
    kind: str
    trigger: str
    analyze: bool
    requested_by: int | None
    scan_requested: bool
    estimate: dict | None = None
    """The compact describe estimate the requester saw (full runs only)."""
    describe_scope: str | None = None
    """``"core"`` for a Describe core run, ``"core_commits"`` for one without
    the core bulk pairs; ``None`` is all when the run analyzes."""
    org_id: int | None = None
    """The project's org (per-org import fairness in ``_dispatch``)."""
    importing: bool = False
    """Whether the run clones the project first (an import, M2f-3 plan section 4.8)."""
    not_before: float | None = None
    """``time.monotonic()`` before which a debounced ``forge`` run is not started."""

    def merge(
        self,
        *,
        kind: str,
        trigger: str,
        analyze: bool,
        requested_by: int | None,
        scan_requested: bool,
        estimate: dict | None = None,
        scope: str | None = None,
    ) -> None:
        if kind == "sync":
            self.kind = "sync"
        # The effective scope of each side (plan 49 section 5.5): None = does
        # not analyze, "core_commits" / "core" = Describe core without / with
        # the core bulk pairs, "all" = any other analyzing request (a Full
        # rescan included). The wider scope wins (DESCRIBE_SCOPES' order).
        queued = _effective_scope(self.analyze, self.describe_scope)
        incoming = _effective_scope(analyze, scope)
        widened = (
            queued is not None
            and incoming is not None
            and DESCRIBE_SCOPES.index(incoming) > DESCRIBE_SCOPES.index(queued)
        )
        # One estimate per run, never recomputed (M2f-3 plan section 0.3
        # #10): a request that turns the run into a full one brings its
        # estimate; a quick request merged into a full run keeps the full
        # run's; a full run that had none takes the first one offered. A
        # core run widened takes the wider request's estimate, even when it
        # has none (the narrower figure no longer describes the run).
        if widened or (queued is None and incoming is not None):
            self.estimate = estimate
        elif queued == "all" and incoming == "all" and self.estimate is None:
            self.estimate = estimate
        if incoming == "all":
            self.describe_scope = None
        elif queued is None or widened:
            self.describe_scope = incoming
        self.trigger = merge_trigger(self.trigger, trigger)
        # Attribution follows the spend: the first requester who asked for
        # analysis becomes the requester (M2f-2 plan section 0.2 #7), else
        # the first non-null one; whoever widens a core run pays.
        if (widened or (analyze and not self.analyze)) and requested_by is not None:
            self.requested_by = requested_by
        elif self.requested_by is None:
            self.requested_by = requested_by
        self.analyze = self.analyze or analyze
        self.scan_requested = self.scan_requested or scan_requested
        if self.trigger != "forge":
            self.not_before = None  # a fuller run is never debounced


DESCRIBE_SCOPES: tuple[str, ...] = ("core_commits", "core", "all")
"""A describe run's effective scopes, narrowest first: each covers the one before."""

CORE_SCOPES: frozenset[str] = frozenset({"core_commits", "core"})
"""The scopes stored as ``describe_scope`` (``None`` is all)."""


def _effective_scope(analyze: bool, scope: str | None) -> str | None:
    """``None`` when the request does not analyze, else a :data:`DESCRIBE_SCOPES` entry."""
    if not analyze:
        return None
    return scope if scope in CORE_SCOPES else "all"


def _int_in(value: Any, high: int) -> bool:
    """Whether ``value`` is ``None`` or an int (not a bool) in ``0..high``."""
    if value is None:
        return True
    return type(value) is int and 0 <= value <= high


def parse_usage_event(
    obj: Mapping[str, Any], *, provider: str, model_requested: str
) -> UsageRecord | None:
    """Validate a scan child's ``usage`` event (M2f-2 plan section 4.5).

    The child is not trusted to attribute or price: an event carries counts
    only, and the provider and requested model come from the caller (the
    run's own resolved analyze config). Strict: unknown keys, a ``task``
    other than ``analyze``, a count out of range or of the wrong type, an
    over-long string or a provider cost outside ``0..25`` rejects the event.

    Parameters
    ----------
    obj : Mapping[str, Any]
        The decoded JSON line (``type == "usage"``).
    provider, model_requested : str
        From the runner's spec, never from the event.

    Returns
    -------
    UsageRecord or None
        The record, or ``None`` when the event is malformed.
    """
    if set(obj) - _USAGE_KEYS or obj.get("type") != "usage":
        return None
    if obj.get("task") != "analyze":
        return None
    if not all(_int_in(obj.get(k), USAGE_MAX_INPUT_TOKENS) for k in _USAGE_INPUT_KEYS):
        return None
    if not all(
        _int_in(obj.get(k), USAGE_MAX_OUTPUT_TOKENS) for k in _USAGE_OUTPUT_KEYS
    ):
        return None
    duration = obj.get("duration_ms")
    if duration is not None and (type(duration) is not int or duration < 0):
        return None
    texts = (obj.get("subject"), obj.get("model_served"))
    if any(
        t is not None and (not isinstance(t, str) or len(t) > USAGE_MAX_TEXT)
        for t in texts
    ):
        return None
    cost = obj.get("provider_cost_usd")
    if cost is not None:
        if type(cost) not in (int, float) or not (
            0 <= cost <= float(USAGE_MAX_COST_USD)
        ):
            return None  # NaN and infinity fail the float range check too
        cost = float(cost)
    return UsageRecord(
        task="analyze",
        provider=provider,
        model_requested=model_requested,
        model_served=obj.get("model_served"),
        input_tokens=obj.get("input_tokens"),
        output_tokens=obj.get("output_tokens"),
        cache_read_tokens=obj.get("cache_read_tokens"),
        cache_write_tokens=obj.get("cache_write_tokens"),
        reasoning_tokens=obj.get("reasoning_tokens"),
        provider_cost_usd=cost,
        subject=obj.get("subject"),
        duration_ms=duration,
    )


@dataclass(frozen=True)
class _UsageSpec:
    """Who and what a run's ``usage`` events are charged to (from the runner, never the child)."""

    org_id: int
    project_id: int
    project_slug: str
    project_name: str
    user_id: int | None
    actor_label: str
    provider: str
    model_requested: str
    key_scope: str
    config: Config


@dataclass
class _UsageTotal:
    """A run's running usage total (the drain thread adds, :meth:`ScanRunner._execute` reads)."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    events: int = 0
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: Decimal = Decimal(0)
    sources: set[str] = field(default_factory=set)
    rejected_logged: bool = False
    capped_logged: bool = False

    def admit(self) -> bool:
        """Count one ``usage`` event; ``False`` past :data:`USAGE_EVENTS_PER_RUN`."""
        with self.lock:
            self.events += 1
            return self.events <= USAGE_EVENTS_PER_RUN

    def first(self, flag: str) -> bool:
        """``True`` the first time ``flag`` is raised (log once per run)."""
        with self.lock:
            if getattr(self, flag):
                return False
            setattr(self, flag, True)
            return True

    def add(self, row: UsageRow) -> None:
        """Add one recorded row."""
        with self.lock:
            self.calls += 1
            self.input_tokens += row.input_tokens or 0
            self.output_tokens += row.output_tokens or 0
            if row.cost_usd is not None and row.cost_source in COUNTED_COST_SOURCES:
                self.cost_usd += row.cost_usd
            self.sources.add(row.cost_source)

    def summary(self) -> dict[str, Any]:
        """``summary["usage"]``: calls, tokens, cost and its source."""
        with self.lock:
            if not self.sources:
                source = None
            elif len(self.sources) == 1:
                source = next(iter(self.sources))
            else:
                source = "estimated"
            return {
                "calls": self.calls,
                "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens,
                "cost_usd": float(self.cost_usd),
                "cost_source": source,
            }


CODEGRAPH_LOCK_WAIT_SEC: float = 10.0
"""How long the discard of an unfinished index waits for CodeGraph's own lock to clear."""


def _codegraph_lock_released(root: Path, wait: float) -> bool:
    """Wait up to ``wait`` seconds until CodeGraph's ``codegraph.lock`` is gone or stale.

    The file holds the owner's PID. Absent, or naming a process that is not
    alive, counts as released; an unreadable or unparseable file is "wait".
    """
    deadline = time.monotonic() + wait
    while True:
        try:
            path = check_inside(root, Path(".codegraph") / "codegraph.lock")
            fields = path.read_text(encoding="utf-8", errors="replace").split()
        except FileNotFoundError:
            return True
        except (UnsafePathError, OSError):
            fields = []
        if fields and fields[0].isdigit() and not _pid_is_alive(int(fields[0])):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.1, remaining))


def _pid_is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


@dataclass
class _Job:
    """A running job: the pending snapshot plus its child process."""

    spec: _Pending
    proc: subprocess.Popen | None = None
    interrupted: bool = False
    cancelled: bool = False
    head: str | None = None
    scanned: bool = False
    cloned: bool = False
    github_no_token: bool = False
    cancelled_by: int | None = None
    ctx: ProjectContext | None = None
    result: dict | None = None
    codegraph_fp: Fingerprint | None = None
    usage_total: _UsageTotal = field(default_factory=_UsageTotal)
    stop_reason: str | None = None
    source: str | None = None
    downgraded: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock)
    write_lock: threading.Lock = field(default_factory=threading.Lock)
    done: threading.Event = field(default_factory=threading.Event)

    def signal(self, sig: int) -> None:
        """Send ``sig`` to the child's process group (no-op without a live child)."""
        with self.lock:
            self.interrupted = True
            proc = self.proc
        if proc is None or proc.poll() is not None:
            return
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            pass
        except OSError:  # pragma: no cover - e.g. a foreign group
            proc.send_signal(sig)

    def alive(self) -> bool:
        proc = self.proc
        return proc is not None and proc.poll() is None

    def cancel(self) -> None:
        """Mark the job cancelled by the user and SIGTERM its child.

        Before the child exists (a sync still fetching), the flag makes
        :meth:`ScanRunner._execute_inner` stop before it starts one.
        """
        with self.lock:
            self.cancelled = True
        self.signal(signal.SIGTERM)


@dataclass(frozen=True)
class _GitHubProject:
    """What a job needs to know about a production GitHub project (read at job start)."""

    repo_id: int
    installation_id: int
    default_branch: str | None
    last_scanned_head: str | None


@dataclass(frozen=True)
class _ReconcileTarget:
    """A production GitHub project the reconcile looks at (read at the pass's start)."""

    id: int
    root: Path
    root_ok: bool
    lost: bool
    github: _GitHubProject


class _SyncFailed(Exception):
    """A production sync failed; the message is shown (redacted) in the run."""


class _TokenRefresher:
    """Rewrites a running child's token file before its token expires.

    A daemon thread: it sleeps until ``margin`` seconds before the current
    token's expiry, mints a new one through ``mint``, teaches it to the
    redactor, then replaces the file (:func:`write_token_file`). A refused
    mint (``GitHubAccessLost`` - ``mint`` has marked the project) stops it,
    and the child fails on its next call; GitHub being unavailable is
    retried every ``retry`` seconds. After :meth:`stop` returns, the file is
    never written again, so the caller may delete it.

    Parameters
    ----------
    mint : callable
        Returns a fresh :class:`~whygraph.portal.github_app.InstallationToken`.
    path : Path
        The token file.
    expires_at : float
        Epoch seconds when the token in the file expires.
    margin, retry : float
        Seconds before expiry to refresh; seconds between failed attempts.
    redact : Redactor
        Learns every new token before it is written.
    """

    def __init__(
        self,
        *,
        mint: Callable[[], InstallationToken],
        path: Path,
        expires_at: float,
        margin: float,
        retry: float,
        redact: Redactor,
    ) -> None:
        self._mint = mint
        self._path = path
        self._expires_at = expires_at
        self._margin = margin
        self._retry = retry
        self._redact = redact
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread = threading.Thread(
            target=self._run, name=f"token-refresh-{path.stem}", daemon=True
        )

    def start(self) -> None:
        """Start the thread."""
        self._thread.start()

    def stop(self) -> None:
        """Stop refreshing; no write happens after this returns."""
        with self._lock:
            self._stop.set()

    def _run(self) -> None:
        expires = self._expires_at
        while not self._stop.wait(max(0.0, expires - self._margin - time.time())):
            try:
                token = self._mint()
            except GitHubAccessLost:
                _log.warning(
                    "scan runner: GitHub access lost; %s not refreshed", self._path.name
                )
                return
            except Exception:  # noqa: BLE001 -- e.g. GitHub unavailable: retry
                _log.warning(
                    "scan runner: could not refresh %s; retrying", self._path.name
                )
                if self._stop.wait(self._retry):
                    return
                continue
            self._redact.learn(token.token)
            with self._lock:
                if self._stop.is_set():
                    return
                write_token_file(self._path, token.token)
            expires = token.expires_at


# ---------------------------------------------------------------------------
# The runner
# ---------------------------------------------------------------------------


def _make_lock_dir(path: Path) -> None:
    """Create the CodeGraph writer-lock directory (mode 0700)."""
    path.mkdir(parents=True, exist_ok=True, mode=0o700)


class ScanRunner:
    """The portal's scan queue (see the module docstring).

    Parameters
    ----------
    max_concurrent : int
        Global cap on running jobs.
    poll_interval : float
        Seconds between catch-up checks (local mode).
    heartbeat : float
        Seconds of SSE idleness before a heartbeat comment.
    sleep : callable, optional
        ``async (seconds) -> None`` the poller and the reconcile wait with;
        tests inject a fake clock. Defaults to :func:`anyio.sleep`.
    reconcile_interval : float
        Seconds between reconcile passes (production).

    Attributes
    ----------
    token_refresh_margin : float
        Seconds before an installation token expires that a running
        child's token file is rewritten (:data:`TOKEN_REFRESH_MARGIN_SEC`;
        tests shorten it).
    token_retry : float
        Seconds between refresh attempts while GitHub is unavailable.
    org_delete_wait : float
        Seconds :meth:`reserve_projects` waits for an org's runs to end
        (:data:`ORG_DELETE_WAIT_SEC`; tests shorten it).
    stale : StaleCache
        The projects list's ``stale`` block; a project's entries are
        dropped when one of its runs ends.
    """

    def __init__(
        self,
        *,
        max_concurrent: int = MAX_CONCURRENT,
        poll_interval: float = POLL_INTERVAL_SEC,
        heartbeat: float = HEARTBEAT_SEC,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        reconcile_interval: float = RECONCILE_INTERVAL_SEC,
    ) -> None:
        self.max_concurrent = max_concurrent
        self.poll_interval = poll_interval
        self.reconcile_interval = reconcile_interval
        self.heartbeat = heartbeat
        self.tail_interval = TAIL_INTERVAL_SEC
        self.token_refresh_margin: float = TOKEN_REFRESH_MARGIN_SEC
        self.token_retry: float = TOKEN_RETRY_SEC
        self.org_delete_wait: float = ORG_DELETE_WAIT_SEC
        self.forge_debounce: float = FORGE_DEBOUNCE_SEC
        self.forge_interval: float = LOCAL_FORGE_INTERVAL_SEC
        self._sleep = sleep or anyio.sleep
        self._state: PortalState | None = None
        self._tg: Any = None
        self._lock: anyio.Lock | None = None
        self._limiter: anyio.CapacityLimiter | None = None
        self._pending: dict[int, _Pending] = {}
        self._running: dict[int, _Job] = {}
        self._live: set[int] = set()
        # When each project's last forge-only run started (time.monotonic()).
        self._forge_started: dict[int, float] = {}
        self._stopping = False
        # Removal vs request claims (threading: removal runs in a worker thread).
        self._claims = threading.Lock()
        self._removing: set[int] = set()
        self._requesting: dict[int, int] = {}
        # Org deletion (and suspension): the orgs held, each with its
        # reason word, and requests past the org check.
        self._deleting_orgs: dict[int, str] = {}
        self._org_requests: dict[int, int] = {}
        # The projects list's `stale` block (M2f-3 plan section 0.3 #3).
        self.stale = StaleCache()

    # ---- lifecycle ------------------------------------------------------

    async def start(self, state: PortalState) -> None:
        """Start the queue: sweep token files, clones and transfer files, requeue, catch up, poll.

        Called by the lifespan after the portal DB is migrated and stale
        ``running`` rows were marked ``interrupted``. Local mode then polls
        (:meth:`catch_up`); production starts the reconcile loop
        (:meth:`reconcile`), which runs on its own and never delays the
        start.

        Parameters
        ----------
        state : PortalState
            The portal state (context cache, migrations, data dir).
        """
        self._state = state
        self._lock = anyio.Lock()
        self._limiter = anyio.CapacityLimiter(max(1, self.max_concurrent))
        self._stopping = False
        tg = anyio.create_task_group()
        await tg.__aenter__()
        self._tg = tg
        try:
            # Before any recovered run is dispatched: its child locks CodeGraph there.
            await anyio.to_thread.run_sync(_make_lock_dir, portal_lock_dir(data_dir()))
            # A previous process's children are gone: so is any use of their tokens.
            await anyio.to_thread.run_sync(sweep_token_files, data_dir())
            # Only the runner clones, and this is the one portal process.
            await anyio.to_thread.run_sync(sweep_clone_dirs, data_dir())
            # The same for project-transfer temp files (plan 42 section 5.8).
            from .transfer_export import sweep_transfer_tmp

            await anyio.to_thread.run_sync(sweep_transfer_tmp, data_dir())
            await self._requeue()
            await self.catch_up()
            await self.rebuild_unguarded_indexes()
            await self.neutralize_clones()
        except Exception:  # noqa: BLE001 -- never fail the portal start
            _log.exception("scan runner: startup recovery failed")
        if self._local_mode():
            tg.start_soon(self._poll_loop)
            tg.start_soon(self._instructions_loop)
        elif self._mode() == "production":
            tg.start_soon(self._reconcile_loop)

    async def shutdown(self, *, grace: float = 5.0) -> None:
        """Stop every child and record its run ``interrupted``.

        SIGTERM to each child's process group, up to ``grace`` seconds for
        them to exit, SIGKILL for the rest. Queued rows stay ``queued`` and
        are requeued by the next start.

        Parameters
        ----------
        grace : float
            Seconds between SIGTERM and SIGKILL.
        """
        if self._tg is None:
            return
        self._stopping = True
        jobs = list(self._running.values())
        for job in jobs:
            job.signal(signal.SIGTERM)
        deadline = time.monotonic() + grace
        while any(j.alive() for j in jobs) and time.monotonic() < deadline:
            await anyio.sleep(0.05)
        for job in jobs:
            if job.alive():
                job.signal(signal.SIGKILL)
        # Let the job threads record the outcome; a thread stuck in a
        # network git call is abandoned and its run marked here.
        deadline = time.monotonic() + 2.0
        while any(not j.done.is_set() for j in jobs) and time.monotonic() < deadline:
            await anyio.sleep(0.05)
        leftover = [j.spec.run_id for j in jobs if not j.done.is_set()]
        if leftover:
            try:
                await anyio.to_thread.run_sync(_mark_interrupted, leftover)
            except Exception:  # noqa: BLE001 -- e.g. the database is gone
                # The rows stay "running"; the next start marks them interrupted.
                _log.exception(
                    "scan runner: could not mark runs %s interrupted", leftover
                )
        tg, self._tg = self._tg, None
        tg.cancel_scope.cancel()
        await tg.__aexit__(None, None, None)

    def is_busy(self, project_id: int) -> bool:
        """Return whether a scan or sync for the project is queued or running.

        Parameters
        ----------
        project_id : int
            ``projects.id``.

        Returns
        -------
        bool
            Read from ``scan_runs``.
        """
        with get_session() as session:
            row = session.exec(
                select(ScanRun.id)
                .where(ScanRun.project_id == project_id)
                .where(col(ScanRun.status).in_(("queued", "running")))
            ).first()
        return row is not None

    def is_describing(self, project_id: int) -> bool:
        """Return whether a queued or running scan of the project analyzes.

        Parameters
        ----------
        project_id : int
            ``projects.id``.

        Returns
        -------
        bool
            Read from ``scan_runs``; structure-only and ``forge`` runs do
            not count.
        """
        with get_session() as session:
            row = session.exec(
                select(ScanRun.id)
                .where(ScanRun.project_id == project_id)
                .where(col(ScanRun.status).in_(("queued", "running")))
                .where(col(ScanRun.analyze).is_(True))
            ).first()
        return row is not None

    @contextmanager
    def reserve_removal(self, project_id: int) -> Iterator[None]:
        """Hold off scan / sync requests for a project while it is removed.

        Atomic with :meth:`_request`: a request already in flight, or a
        queued / running run, makes the reservation fail; while it is held,
        every new request for the project raises :class:`ProjectBusy`.

        Parameters
        ----------
        project_id : int
            ``projects.id``.

        Yields
        ------
        None
            The reservation is released when the block exits.

        Raises
        ------
        ProjectBusy
            If a scan or sync is queued, running or being requested, or
            another removal holds the reservation.

        Notes
        -----
        An embedding sync of the project is stopped first, and its current
        batch gets :attr:`org_delete_wait` seconds to end (plan 75 section
        5.6): a batch holds the claim that would refuse this reservation.
        """
        self._stop_embedding({project_id}, self.org_delete_wait)
        with self._claims:
            if project_id in self._removing or self._requesting.get(project_id):
                raise ProjectBusy(
                    "a scan or sync is queued or running for this project"
                )
            self._removing.add(project_id)
        try:
            if self.is_busy(project_id):
                raise ProjectBusy(
                    "a scan or sync is queued or running for this project"
                )
            yield
        finally:
            with self._claims:
                self._removing.discard(project_id)

    @asynccontextmanager
    async def reserve_projects(
        self, org_id: int, *, reason: str = "deleted"
    ) -> AsyncIterator[frozenset[int]]:
        """Stop and hold off every run of an org's projects while the org is deleted.

        In order (M2d-2 plan section 4.8 step 1): mark the org as being
        deleted, so every later run request for one of its projects - from
        a route, the webhook or the reconcile - raises
        :class:`ProjectBusy`; reserve its projects as a removal does; wait
        for the requests already past the org check; drop its queued runs
        (recorded ``cancelled``) and cancel its running ones (SIGTERM, then
        SIGKILL after :data:`CANCEL_GRACE_SEC`); wait for them to end.

        Parameters
        ----------
        org_id : int
            ``organizations.id``.
        reason : str, optional
            What holds the org, for the refusals others get meanwhile:
            ``"deleted"`` (the default), ``"suspended"`` (plan 59 section
            4.5), ``"restored"`` or ``"purged"`` (section 4.3.2): one of
            :data:`HOLD_REASONS`, read as "the organization is being
            <reason>".

        Yields
        ------
        frozenset of int
            The org's project ids at the time of the reservation (a project
            imported later can never get a run either). Everything is
            released when the block exits, however it exits.

        Raises
        ------
        ProjectBusy
            The org is already being deleted, one of its projects is being
            removed, or a run did not end within :attr:`org_delete_wait`
            seconds (a sync whose fetch cannot be interrupted).
        """
        if reason not in HOLD_REASONS:
            raise ValueError(f"unknown reservation reason {reason!r}")
        with self._claims:
            held = self._deleting_orgs.get(org_id)
            if held is not None:
                raise ProjectBusy(f"the organization is already being {held}")
            self._deleting_orgs[org_id] = reason
        reserved: set[int] = set()
        try:
            ids = await anyio.to_thread.run_sync(_org_project_ids, org_id)
            # Before the projects are reserved (plan 75 section 5.6): the
            # embedding syncs end after their current batch, in a wait of
            # their own. The org is held already, so none starts a batch.
            await anyio.to_thread.run_sync(
                self._stop_embedding, ids, self.org_delete_wait
            )
            with self._claims:
                if ids & self._removing:
                    raise ProjectBusy(
                        "a project of this organization is being removed; try again"
                    )
                self._removing |= ids
                reserved = set(ids)
            # Taken after the embedding stop: the runs below keep their whole
            # wait (a cancelled child may need the SIGKILL after the grace).
            deadline = time.monotonic() + self.org_delete_wait
            while not self._org_idle(org_id, ids):
                if time.monotonic() >= deadline:
                    raise ProjectBusy("a scan is being requested; try again")
                await anyio.sleep(0.02)
            jobs = await self._cancel_projects(ids)
            while not all(job.done.is_set() for job in jobs):
                if time.monotonic() >= deadline:
                    raise ProjectBusy("a sync is finishing; try again in a minute")
                await anyio.sleep(0.05)
            yield frozenset(ids)
        finally:
            with self._claims:
                self._deleting_orgs.pop(org_id, None)
                self._removing -= reserved

    @staticmethod
    def _stop_embedding(ids: set[int], wait: float) -> None:
        """Stop the embedding syncs of ``ids``; wait up to ``wait`` seconds (blocking)."""
        from . import search_index

        search_index.stop(ids, wait=wait)

    def _org_idle(self, org_id: int, ids: set[int]) -> bool:
        """Whether no run request for the org (or one of ``ids``) is in flight."""
        with self._claims:
            return not self._org_requests.get(org_id) and not any(
                self._requesting.get(i) for i in ids
            )

    async def _cancel_projects(self, ids: set[int]) -> list[_Job]:
        """Drop the queued runs of ``ids`` and cancel their running ones; return those jobs."""
        if self._lock is None:  # never started: nothing queued or running
            return []
        async with self._lock:
            # Nothing awaits between the pops and the cancels, so _dispatch
            # cannot start one of these runs in between.
            dropped = [self._pending.pop(i) for i in ids if i in self._pending]
            jobs = [self._running[i] for i in ids if i in self._running]
            for job in jobs:
                job.cancel()
                if self._tg is not None:
                    self._tg.start_soon(self._kill_after_grace, job)
            for pending in dropped:
                await anyio.to_thread.run_sync(
                    _mark_cancelled,
                    pending.run_id,
                    None,
                    pending.estimate,
                    pending.describe_scope,
                )
                self._live.discard(pending.run_id)
        return jobs

    @contextmanager
    def _claim_org(self, org_id: int | None) -> Iterator[None]:
        """Count a request past the org check, or refuse it while its org is deleted."""
        if org_id is None:
            yield
            return
        with self._claims:
            held = self._deleting_orgs.get(org_id)
            if held is not None:
                raise ProjectBusy(f"the organization is being {held}")
            self._org_requests[org_id] = self._org_requests.get(org_id, 0) + 1
        try:
            yield
        finally:
            with self._claims:
                left = self._org_requests.pop(org_id) - 1
                if left:
                    self._org_requests[org_id] = left

    @contextmanager
    def _claim_request(self, project_id: int) -> Iterator[None]:
        """Mark a request in flight for the project, or refuse it during a removal."""
        with self._claims:
            if project_id in self._removing:
                raise ProjectBusy("the project is being removed")
            self._requesting[project_id] = self._requesting.get(project_id, 0) + 1
        try:
            yield
        finally:
            with self._claims:
                left = self._requesting.pop(project_id) - 1
                if left:
                    self._requesting[project_id] = left

    @contextmanager
    def claim_project(self, project_id: int) -> Iterator[None]:
        """Hold off a removal of the project while in-process work runs for it.

        The same claim a scan request holds (:meth:`_claim_request`), for
        work the portal does in its own process: a project-purpose
        generation (plan 41 D3). While it is held, :meth:`reserve_removal`
        (and an org deletion's :meth:`reserve_projects`) raises
        :class:`ProjectBusy`, so a late write cannot recreate a removed
        project's directory.

        Parameters
        ----------
        project_id : int
            ``projects.id``.

        Yields
        ------
        None
            The claim is released when the block exits.

        Raises
        ------
        ProjectBusy
            If the project is being removed.
        """
        with self._claim_request(project_id):
            yield

    # ---- requests -------------------------------------------------------

    async def request_scan(
        self,
        project: BoundProject,
        *,
        trigger: str | None,
        analyze: bool | None,
        principal: Principal | None,
        may_spend: bool,
        estimate: dict | None = None,
        scope: str | None = None,
    ) -> int:
        """Queue (or coalesce into) a scan and return its ``scan_runs.id``.

        Parameters
        ----------
        project : BoundProject
            The (initialized) project.
        trigger : str or None
            ``manual`` (default), ``hook`` or ``describe``.
        analyze : bool or None
            ``False`` turns a ``manual`` scan structure-only.
        principal : Principal or None
            Recorded as ``requested_by`` for ``manual`` / ``describe`` only.
        may_spend : bool
            Whether the caller may start an LLM-spending (full) run - the
            ``project.scan_full`` action.
        estimate : dict or None
            The compact describe estimate the requester saw, stored in the
            run's ``summary.estimate`` when the run describes commits
            (M2f-3 plan section 0.3 #10). Dropped when the request turns
            out structure-only (the first-scan forcing); a request merged
            into a run keeps that run's estimate unless it makes the run a
            full one.
        scope : str or None
            ``"core"`` for a Describe core run, ``"core_commits"`` for one
            without the core bulk pairs (``describe`` only); anything else
            is all. Dropped when the run does not analyze.

        Returns
        -------
        int
            The pending run's id (the same for every coalesced request).

        Raises
        ------
        RunnerUnavailable, ProjectBusy, SourceNotAllowed, ProjectAccessLost, OrgSuspended, ProjectGone
            As for :meth:`request_sync`.
        ManagedOnPlatform
            A linked project was asked to describe commits (explicit
            ``analyze: true`` or ``describe``): that runs on the platform.
        ScanForbidden
            The request would describe commits and ``may_spend`` is false.
            Decided under the runner lock after the ``manual`` default and
            the first-scan forcing (a first scan is structure-only, so it is
            never refused); a request that merges into a pending full run
            without asking for one is not refused.

        Notes
        -----
        For a production GitHub project the request becomes a ``sync`` that
        scans afterwards (the clone is fetched first).
        """
        requested = trigger or "manual"
        if project.source == "platform" and (
            analyze is True or requested == "describe"
        ):
            raise ManagedOnPlatform("a linked project is described on the platform")
        user = (
            principal.user_id if principal and requested in EXPLICIT_TRIGGERS else None
        )
        return await self._request(
            project.id,
            kind="scan",
            trigger=requested,
            analyze=resolve_analyze(requested, analyze, project.source),
            requested_by=user,
            scan_requested=True,
            may_spend=may_spend,
            estimate=estimate,
            scope=scope,
        )

    async def request_sync(
        self,
        project_id: int,
        *,
        trigger: str = "sync",
        scan_requested: bool = False,
        principal: Principal | None = None,
    ) -> int:
        """Queue (or coalesce into) a sync of a production GitHub project.

        The sync fetches and checks out the default branch, then scans when
        HEAD differs from ``last_scanned_head`` (or when ``scan_requested``,
        or a merged request asked for a scan). Internal callers (webhook,
        reconcile) pass a project id read from the DB.

        Parameters
        ----------
        project_id : int
            ``projects.id``.
        trigger : str
            ``sync`` (default), ``push``, ``reconcile`` or ``forge`` - a
            member of :data:`TRIGGER_PRECEDENCE`. A ``forge`` request always
            scans (``--github-only``) and is debounced
            (:data:`FORGE_DEBOUNCE_SEC`).
        scan_requested : bool
            Scan even when HEAD did not move (forced on for ``forge``).
        principal : Principal or None
            Recorded as ``requested_by``.

        Returns
        -------
        int
            The pending run's id (the same for every coalesced request).

        Raises
        ------
        RunnerUnavailable
            The runner is not running.
        ProjectBusy
            The project is being removed.
        SourceNotAllowed
            The project is not a GitHub project of a production portal (or
            its source is not accepted in this mode).
        ProjectAccessLost
            The project lost its GitHub access (``access_lost_at`` set,
            other than for :data:`REASON_TRACKED_STATE`).
        OrgSuspended
            The project's org is suspended (plan 59 section 4.5).
        ProjectGone
            The project, or its org, is soft-deleted (plan 59 section 4.3).
        """
        if trigger not in TRIGGER_PRECEDENCE:
            raise ValueError(f"unknown trigger {trigger!r}")
        return await self._request(
            project_id,
            kind="sync",
            trigger=trigger,
            analyze=False,
            requested_by=principal.user_id if principal else None,
            # A forge event moves no HEAD: the GitHub crawl must run anyway.
            scan_requested=scan_requested or trigger == "forge",
            may_spend=False,  # a sync never describes
        )

    async def request_import(
        self, project_id: int, *, principal: Principal | None = None
    ) -> int:
        """Queue (or coalesce into) an imported project's first run: clone, then scan.

        A ``sync`` that scans (``trigger=initial``, structure-only, as every
        first run). While the project is not initialized the run clones it
        first (see the module docstring); on an initialized project it is an
        ordinary sync. Used by the import (``POST /api/projects``) and its
        Retry (``POST .../scans``).

        Parameters
        ----------
        project_id : int
            ``projects.id`` of a production GitHub project.
        principal : Principal or None
            Recorded as ``requested_by``.

        Returns
        -------
        int
            The pending run's id.

        Raises
        ------
        RunnerUnavailable, ProjectBusy, SourceNotAllowed, ProjectAccessLost, OrgSuspended, ProjectGone
            As for :meth:`request_sync`.
        """
        return await self._request(
            project_id,
            kind="sync",
            trigger="initial",
            analyze=False,
            requested_by=principal.user_id if principal else None,
            scan_requested=True,
            may_spend=False,  # a first run never describes
        )

    async def _request(
        self,
        project_id: int,
        *,
        kind: str,
        trigger: str,
        analyze: bool,
        requested_by: int | None,
        scan_requested: bool,
        may_spend: bool,
        estimate: dict | None = None,
        scope: str | None = None,
    ) -> int:
        if self._tg is None or self._lock is None or self._stopping:
            raise RunnerUnavailable("the scan runner is not running")
        with self._claim_request(project_id):
            gate = await anyio.to_thread.run_sync(_project_gate, project_id)
            importing = False
            with self._claim_org(None if gate is None else gate.org_id):
                if gate is not None:
                    source, lost, reason = gate.source, gate.lost, gate.reason
                    initialized = gate.initialized
                    # Deleted wins over suspended (plan 59 section 4.3.2).
                    if gate.org_deleted:
                        raise ProjectGone("org_deleted")
                    if gate.project_deleted:
                        raise ProjectGone("project_deleted")
                    if gate.org_suspended:
                        raise OrgSuspended()
                    if source not in allowed_sources(self._mode()):
                        raise SourceNotAllowed(_unsupported_source(source))
                    if lost and reason != REASON_TRACKED_STATE:
                        raise ProjectAccessLost(reason)
                    github = self._mode() == "production" and source == "github"
                    if kind == "sync" and not github:
                        raise SourceNotAllowed("only a production GitHub project syncs")
                    if github and kind == "scan":
                        # Scan now fetches first (M2d-2 plan section 0.2 #23).
                        kind, scan_requested = "sync", True
                    # Not initialized yet: the run clones first (an import).
                    importing = github and not initialized
                return await self._request_claimed(
                    project_id,
                    org_id=None if gate is None else gate.org_id,
                    kind=kind,
                    trigger=trigger,
                    analyze=analyze,
                    requested_by=requested_by,
                    scan_requested=scan_requested,
                    may_spend=may_spend,
                    estimate=estimate,
                    importing=importing,
                    scope=scope,
                )

    async def _request_claimed(
        self,
        project_id: int,
        *,
        org_id: int | None = None,
        kind: str,
        trigger: str,
        analyze: bool,
        requested_by: int | None,
        scan_requested: bool,
        may_spend: bool,
        estimate: dict | None = None,
        importing: bool = False,
        scope: str | None = None,
    ) -> int:
        assert self._lock is not None
        async with self._lock:
            if not await anyio.to_thread.run_sync(_has_ok_scan, project_id):
                trigger, analyze = "initial", False
            if not analyze:
                estimate = None  # only a run that describes carries one
            if not analyze or trigger != "describe" or scope not in CORE_SCOPES:
                scope = None  # only a Describe core run carries a scope
            if analyze and not may_spend:
                # After the default and the forcing: what would really run.
                raise ScanForbidden("this run would describe commits with the LLM")
            if analyze and org_id is not None and self._state is not None:
                blocked = self._state.budgets.blocked_scope(
                    org_id, project_id, requested_by
                )
                if blocked is not None:
                    raise ScanBudgetExceeded(blocked)
            pending = self._pending.get(project_id)
            if pending is None:
                pending = _Pending(
                    run_id=0,  # set below, once the row exists
                    project_id=project_id,
                    kind=kind,
                    trigger=trigger,
                    analyze=analyze,
                    requested_by=requested_by,
                    scan_requested=scan_requested,
                    estimate=estimate,
                    describe_scope=scope,
                    org_id=org_id,
                    importing=importing,
                )
                run_id = await anyio.to_thread.run_sync(
                    partial(
                        _insert_run,
                        project_id,
                        kind,
                        trigger,
                        analyze,
                        requested_by,
                        summary=_queued_summary(pending),
                    )
                )
                pending.run_id = run_id
                self._pending[project_id] = pending
                self._live.add(run_id)
                self._debounce(pending)
            else:
                pending.merge(
                    kind=kind,
                    trigger=trigger,
                    analyze=analyze,
                    requested_by=requested_by,
                    scan_requested=scan_requested,
                    estimate=estimate,
                    scope=scope,
                )
                pending.importing = pending.importing or importing
                run_id = pending.run_id
                await anyio.to_thread.run_sync(_update_queued, pending)
            self._dispatch()
            return run_id

    async def cancel(
        self,
        project_id: int,
        run_id: int,
        *,
        may_cancel_full: bool,
        by: int | None = None,
    ) -> str:
        """Cancel a queued or running run of a project.

        A queued run is dropped from the queue and recorded ``cancelled``.
        A running one gets SIGTERM (SIGKILL after :data:`CANCEL_GRACE_SEC`)
        and is recorded ``cancelled`` when its child exits. Either way the
        summary is :data:`CANCELLED_BY_USER` (plus the run's ``estimate``,
        when it has one), ``scan_runs.cancelled_by`` is ``by``, and the next
        request for the project queues a fresh run.

        Parameters
        ----------
        project_id : int
            ``projects.id`` - a run of another project is "not found".
        run_id : int
            ``scan_runs.id``.
        may_cancel_full : bool
            Whether the caller may cancel an LLM-spending (full) run - the
            ``project.scan_full`` action that would start one.
        by : int or None
            The cancelling user's ``users.id``, recorded in
            ``scan_runs.cancelled_by``; ``None`` records no canceller.

        Returns
        -------
        str
            ``"queued"`` or ``"running"`` - what the run was.

        Raises
        ------
        RunnerUnavailable
            If the runner is not running.
        ScanForbidden
            If the run describes commits and ``may_cancel_full`` is false -
            decided under the runner lock, so a full request merged into a
            queued run counts.
        RunNotFound
            If there is no such run for the project.
        RunFinished
            If the run already ended.
        """
        if self._tg is None or self._lock is None or self._stopping:
            raise RunnerUnavailable("the scan runner is not running")
        async with self._lock:
            if self._tg is None or self._stopping:  # shut down while we waited
                raise RunnerUnavailable("the scan runner is not running")
            pending = self._pending.get(project_id)
            if pending is not None and pending.run_id == run_id:
                if pending.analyze and not may_cancel_full:
                    raise ScanForbidden("this run describes commits with the LLM")
                del self._pending[project_id]
                # The row first: a stream that sees the run leave `_live`
                # reads its final status next, which must not be "queued".
                await anyio.to_thread.run_sync(
                    _mark_cancelled,
                    run_id,
                    by,
                    pending.estimate,
                    pending.describe_scope,
                )
                self._live.discard(run_id)
                return "queued"
            job = self._running.get(project_id)
            if job is not None and job.spec.run_id == run_id:
                if job.spec.analyze and not may_cancel_full:
                    raise ScanForbidden("this run describes commits with the LLM")
                with job.lock:
                    job.cancelled_by = by
                job.cancel()
                self._tg.start_soon(self._kill_after_grace, job)
                return "running"
        status, _summary = await anyio.to_thread.run_sync(
            _project_run_status, project_id, run_id
        )
        if status is None:
            raise RunNotFound(run_id)
        raise RunFinished(f"run {run_id} already ended ({status})")

    async def _kill_after_grace(self, job: _Job) -> None:
        await anyio.sleep(CANCEL_GRACE_SEC)
        if job.alive():
            job.signal(signal.SIGKILL)

    # ---- catch-up --------------------------------------------------------

    async def catch_up(self) -> None:
        """Queue a ``trigger=hook`` scan for each local project whose HEAD moved.

        Covers commits made while the portal was down (the hook POST was
        lost). Compares ``git rev-parse HEAD`` with
        ``projects.last_scanned_head``; a project never scanned (``NULL``)
        is left to its first, explicit scan. Local mode only (so also skipped
        at a production start).
        """
        if not self._local_mode():
            return
        projects = await anyio.to_thread.run_sync(_initialized_projects)
        for p in projects:
            if (
                p["source"] not in ("local", "platform")
                or not p["root_ok"]
                or not p["last_scanned_head"]
            ):
                continue
            head = await anyio.to_thread.run_sync(git_head, p["root"])
            if head is not None and head != p["last_scanned_head"]:
                try:
                    await self._request(
                        p["id"],
                        kind="scan",
                        trigger="hook",
                        analyze=False,
                        requested_by=None,
                        scan_requested=True,
                        may_spend=False,  # a hook scan never describes
                    )
                except ProjectBusy:
                    continue  # being removed

    async def rebuild_unguarded_indexes(self) -> None:
        """Queue a ``trigger=hook`` scan for each local project whose index predates the guard.

        An index built before WhyGraph refused symbolic links out of the
        repository may hold symbols read through one; the scan's CodeGraph
        step rebuilds such an index with a full ``codegraph index`` and
        stamps it (:func:`~whygraph.services.codegraph.index_predates_guard`),
        so the next start queues nothing. A refused rebuild leaves the
        stamp missing, and a later scan retries it. Run at a local start
        only; a never-scanned project is left to its first scan, as
        :meth:`catch_up` does.
        """
        if not self._local_mode():
            return
        projects = await anyio.to_thread.run_sync(_initialized_projects)
        for p in projects:
            if (
                p["source"] not in ("local", "platform")
                or not p["root_ok"]
                or not p["last_scanned_head"]
            ):
                continue
            if not await anyio.to_thread.run_sync(index_predates_guard, p["root"]):
                continue
            try:
                await self._request(
                    p["id"],
                    kind="scan",
                    trigger="hook",
                    analyze=False,
                    requested_by=None,
                    scan_requested=True,
                    may_spend=False,  # a hook scan never describes
                )
            except ProjectBusy:
                continue  # being removed

    async def neutralize_clones(self) -> None:
        """Queue one ``trigger=reconcile`` sync for each clone that may still hold links.

        A production clone made before clones set ``core.symlinks=false``
        can hold a tracked symbolic link (to another tenant's clone, say).
        The sync rewrites them as plain files and drops the cached cards of
        those paths (:meth:`_github_sync`), and it scans, so the CodeGraph
        index drops what it read through them. Read from the clone's own
        config (``git config --get core.symlinks``): no column, and a clone
        a sync already fixed is skipped. Run at a production start only.
        """
        state = self._state
        if state is None or state.mode != "production" or state.github_app is None:
            return
        projects = await anyio.to_thread.run_sync(_initialized_projects)
        for p in projects:
            if p["source"] != "github" or not p["root_ok"]:
                continue
            if await anyio.to_thread.run_sync(_symlinks_off, p["root"]):
                continue
            try:
                await self.request_sync(
                    p["id"], trigger="reconcile", scan_requested=True
                )
            except (
                ProjectBusy,
                ProjectAccessLost,
                SourceNotAllowed,
                OrgSuspended,
                ProjectGone,
            ):
                continue

    def _mode(self) -> str | None:
        """The portal's mode (``None`` before :meth:`start`)."""
        return None if self._state is None else self._state.mode

    def _local_mode(self) -> bool:
        """Whether the portal runs in local mode (system work is local-only)."""
        return self._mode() == "local"

    async def _poll_loop(self) -> None:
        # Once before the first sleep, so a portal that was down for a day
        # does not wait 15 more minutes; the start's own catch-up has run.
        if not await self._refresh_forge_pass():
            return
        while True:
            await self._sleep(self.poll_interval)
            try:
                await self.catch_up()
            except RunnerUnavailable:
                return
            except Exception:  # noqa: BLE001 -- the poller must survive
                _log.exception("scan runner: catch-up failed")
            # In its own try: a failed catch-up must not skip the refresh.
            if not await self._refresh_forge_pass():
                return

    async def _refresh_forge_pass(self) -> bool:
        """One :meth:`refresh_forge`; ``False`` when the runner stopped."""
        try:
            await self.refresh_forge()
        except RunnerUnavailable:
            return False
        except Exception:  # noqa: BLE001 -- the poller must survive
            _log.exception("scan runner: the GitHub refresh failed")
        return True

    async def refresh_forge(self) -> None:
        """Queue a GitHub-only run for each local project whose GitHub data is old.

        A hook scan never calls GitHub, so in local mode pull requests and
        issues would age until a person pressed Rescan. For each
        initialized, already scanned local project this queues one
        ``trigger=forge`` run (``--github-only``) when all of this holds:

        * no removal holds it and no run is queued or running (a request
          merged into a pending hook run would fetch nothing);
        * its last forge run started more than :attr:`forge_interval`
          seconds ago, whatever that run's result - so a project whose
          fetch fails is tried once an hour, not at every pass. The record
          is in memory: after a restart each due project is tried once;
        * it has a GitHub token, ``[scan].forge`` is not ``off`` and the
          remote ``[scan].remote`` names is on GitHub (the child's own
          rule);
        * its stored crawl date (the older of the pull request and the
          issue one) is older than the interval, or there is none.

        A linked project has no database and is left out. One project's
        failure is logged with its id and the error's class, and does not
        stop the pass. Local mode only.

        Raises
        ------
        RunnerUnavailable
            The runner stopped during the pass.
        """
        if not self._local_mode():
            return
        projects = await anyio.to_thread.run_sync(_initialized_projects)
        for p in projects:
            if self._tg is None or self._stopping:
                raise RunnerUnavailable("the scan runner is not running")
            project_id = p["id"]
            if (
                p["source"] != "local"
                or not p["root_ok"]
                or not p["last_scanned_head"]
                or self._is_removing(project_id)
            ):
                continue
            last = self._forge_started.get(project_id)
            if last is not None and time.monotonic() - last < self.forge_interval:
                continue
            try:
                if await anyio.to_thread.run_sync(self.is_busy, project_id):
                    continue
                if not await anyio.to_thread.run_sync(self._forge_due, project_id):
                    continue
                await self._request(
                    project_id,
                    kind="scan",
                    trigger="forge",
                    analyze=False,
                    requested_by=None,
                    scan_requested=True,
                    may_spend=False,  # a GitHub-only run never describes
                )
            except ProjectBusy:
                continue  # being removed
            except RunnerUnavailable:
                raise
            except Exception as exc:  # noqa: BLE001 -- one project never stops the pass
                _log.warning(
                    "scan runner: project %s: the GitHub refresh check failed (%s)",
                    project_id,
                    type(exc).__name__,
                )

    def _forge_due(self, project_id: int) -> bool:
        """Whether a local project can fetch GitHub data and its data is old (worker thread).

        The access rule is the scan child's: a token, ``[scan].forge`` not
        ``off``, and a GitHub remote under ``[scan].remote``. The project's
        database is opened only behind the guards of
        :func:`_purge_rewritten_links`, so nothing is opened through a
        symlink and a missing file is never created. A database without the
        ``forge_crawl_state`` table (not migrated yet) is not due.
        """
        state = self._state
        if state is None:
            return False
        ctx = state.contexts.get(project_id)
        config = ctx.config
        if ctx.remote is not None or config.whygraph_db is None:
            return False
        if config.scan_forge == "off" or not config.scan_token:
            return False
        repository = Repository(ctx.root, origin_remote=config.scan_remote)
        if GitHubClient.for_repository(repository) is None:
            return False
        db_path = Path(config.whygraph_db)
        check_project_paths(ctx.root)
        check_project_db(data_dir(), db_path)
        if not db_path.is_file():
            return False
        try:
            with use_project(ctx), project_session() as session:
                crawled = _parse_ts(_forge_data_as_of(session))
        except OperationalError:
            return False
        if crawled is None:
            return True  # never crawled
        age = datetime.now(timezone.utc) - crawled
        return age.total_seconds() >= self.forge_interval

    # ---- team instructions (local mode, plan 74) ---------------------------

    async def sync_instructions_pass(self) -> None:
        """Bring every initialized local project's team-instructions file up to date.

        One project after the other, each in a worker thread that a shutdown
        may abandon, so a slow platform cannot hold the portal up. A project
        that is being removed or is not mounted is skipped; one failure does
        not stop the pass. Not part of :meth:`catch_up`: the start awaits that
        one, and it skips projects that were never scanned.
        """
        state = self._state
        if state is None or not self._local_mode():
            return
        from .instructions import sync_instructions

        projects = await anyio.to_thread.run_sync(_initialized_projects)
        for project in projects:
            if not project["root_ok"] or self._is_removing(project["id"]):
                continue
            try:
                await anyio.to_thread.run_sync(
                    sync_instructions, state, project["id"], abandon_on_cancel=True
                )
            except Exception:  # noqa: BLE001 -- one project never stops the pass
                _log.exception("team instructions: pass failed for one project")

    async def _instructions_loop(self) -> None:
        """A pass at start, then every :data:`INSTRUCTIONS_INTERVAL_SEC` seconds."""
        while True:
            try:
                await self.sync_instructions_pass()
            except Exception:  # noqa: BLE001 -- the loop must survive
                _log.exception("team instructions: pass failed")
            await anyio.sleep(INSTRUCTIONS_INTERVAL_SEC)

    # ---- reconcile (production) ------------------------------------------

    async def reconcile(self) -> None:
        """Queue a ``trigger=reconcile`` sync for each GitHub project whose remote moved.

        The safety net under the webhook (M2d-2 plan section 4.7): a push
        whose delivery a down or unreachable instance missed is caught here.
        Sequentially, for each initialized production GitHub project that is
        not busy and not being removed:

        * an access-lost one (other than :data:`REASON_TRACKED_STATE`) gets
          one :meth:`check_access` - a success clears the state, so a
          restored repository or re-added installation comes back without
          a webhook;
        * the others, once scanned, get ``git ls-remote origin
          refs/heads/<default>`` with a freshly minted token (at most
          :data:`LS_REMOTE_TIMEOUT_SEC` seconds), and a sync when the answer
          differs from ``last_scanned_head``. A never-scanned project is
          left to its first, explicit scan, as :meth:`catch_up` does.

        A refused mint marks the project access-lost (:meth:`_mint`); GitHub
        or git being unavailable skips the project until the next pass.
        Production only, and only with the GitHub App configured.

        Raises
        ------
        RunnerUnavailable
            The runner stopped during the pass.
        """
        state = self._state
        if state is None or state.mode != "production" or state.github_app is None:
            return
        targets = await anyio.to_thread.run_sync(_reconcile_targets)
        for target in targets:
            if self._tg is None or self._stopping:
                raise RunnerUnavailable("the scan runner is not running")
            if self._is_removing(target.id):
                continue  # a project removal (or its org's deletion) holds it
            if await anyio.to_thread.run_sync(self.is_busy, target.id):
                continue
            try:
                if target.lost:
                    await anyio.to_thread.run_sync(
                        self.check_access, target.id, abandon_on_cancel=True
                    )
                    continue
                if not target.root_ok or target.github.last_scanned_head is None:
                    continue
                head = await anyio.to_thread.run_sync(
                    self._remote_head, target, abandon_on_cancel=True
                )
            except GitHubAccessLost:
                continue  # marked by _mint
            except (GitHubUnavailable, GitError) as exc:
                _log.warning(
                    "scan runner: reconcile skipped project %s: %s", target.id, exc
                )
                continue
            if head is None or head == target.github.last_scanned_head:
                continue
            try:
                await self.request_sync(target.id, trigger="reconcile")
            except (
                ProjectBusy,
                ProjectAccessLost,
                SourceNotAllowed,
                OrgSuspended,
                ProjectGone,
            ):
                continue

    def _remote_head(self, target: _ReconcileTarget) -> str | None:
        """Mint a token and ``ls-remote`` the default branch (worker thread)."""
        token = self._mint(target.id, target.github, force=True)
        branch = target.github.default_branch
        assert branch is not None  # _reconcile_targets keeps only these
        return Repository(target.root).remote_branch_head(
            branch, env=git_env(token.token), timeout=LS_REMOTE_TIMEOUT_SEC
        )

    def _is_removing(self, project_id: int) -> bool:
        """Whether a removal holds the project's reservation."""
        with self._claims:
            return project_id in self._removing

    def is_held(self, project_id: int, org_id: int | None = None) -> bool:
        """Whether a removal holds the project, or an org operation its org.

        What in-process work that claims the project for a short step at a
        time (the embedding sync, plan 75 section 5.6) asks before each
        step, so it ends instead of starting one more.

        Parameters
        ----------
        project_id : int
            ``projects.id``.
        org_id : int, optional
            The project's ``organizations.id``. With it, an org that is
            being deleted, suspended, restored or purged also answers
            ``True``, before :meth:`reserve_projects` reserved its projects.

        Returns
        -------
        bool
            ``True`` while :meth:`reserve_removal` or
            :meth:`reserve_projects` holds the project or its org.
        """
        with self._claims:
            return project_id in self._removing or (
                org_id is not None and org_id in self._deleting_orgs
            )

    async def _reconcile_loop(self) -> None:
        """Reconcile at start, then every :attr:`reconcile_interval` seconds."""
        while True:
            try:
                await self.reconcile()
            except RunnerUnavailable:
                return
            except Exception:  # noqa: BLE001 -- the loop must survive
                _log.exception("scan runner: reconcile failed")
            await self._sleep(self.reconcile_interval)

    # ---- dispatch + execution -------------------------------------------

    def _dispatch(self) -> None:
        """Start pending jobs (oldest first) while under the cap. Loop-thread only.

        An import waits while another import of its org runs (M2f-3 plan
        decision 0.3 #41), so one org's multi-repo import clones one
        repository at a time and never holds every slot. A debounced
        ``forge`` run waits until its ``not_before``.
        """
        while not self._stopping and self._tg is not None:
            if len(self._running) >= self.max_concurrent:
                return
            cloning = {
                j.spec.org_id for j in self._running.values() if j.spec.importing
            }
            now = time.monotonic()
            waiting = [
                p
                for pid, p in self._pending.items()
                if pid not in self._running
                and not (p.importing and p.org_id in cloning)
                and not (p.not_before is not None and p.not_before > now)
            ]
            if not waiting:
                return
            spec = min(waiting, key=lambda p: p.run_id)
            del self._pending[spec.project_id]
            if spec.trigger == "forge":
                self._forge_started[spec.project_id] = now
            job = _Job(spec=spec)
            self._running[spec.project_id] = job
            self._tg.start_soon(self._run_job, job)

    def _debounce(self, pending: _Pending) -> None:
        """Hold a new ``forge`` run until :attr:`forge_debounce` after the project's last one started.

        Loop-thread only. Sets ``not_before`` and starts one wake-up task
        that dispatches at that moment; a fuller request merged in clears
        ``not_before`` (:meth:`_Pending.merge`), and the wake-up then finds
        nothing to do.
        """
        if pending.trigger != "forge" or self._tg is None:
            return
        last = self._forge_started.get(pending.project_id)
        if last is None:
            return
        not_before = last + self.forge_debounce
        if not_before <= time.monotonic():
            return
        pending.not_before = not_before
        self._tg.start_soon(self._dispatch_at, not_before)

    async def _dispatch_at(self, when: float) -> None:
        """Dispatch once ``time.monotonic()`` reaches ``when`` (a debounced run's start)."""
        await anyio.sleep(max(0.0, when - time.monotonic()))
        self._dispatch()

    async def _run_job(self, job: _Job) -> None:
        try:
            await anyio.to_thread.run_sync(
                self._execute, job, abandon_on_cancel=True, limiter=self._limiter
            )
        except Exception:  # noqa: BLE001 -- a job must never kill the task group
            _log.exception("scan runner: job %s crashed", job.spec.run_id)
        finally:
            if self._running.get(job.spec.project_id) is job:
                del self._running[job.spec.project_id]
            self._live.discard(job.spec.run_id)
            # A sync moved HEAD, a scan moved last_scanned_head.
            self.stale.drop(job.spec.project_id)
            self._dispatch()

    def _execute(self, job: _Job) -> None:
        """Run one job to completion and record its outcome (worker thread)."""
        summary: dict[str, Any] = {}
        redact = redactor([])
        try:
            status, summary, redact = self._execute_inner(job)
        except Exception as exc:  # noqa: BLE001 -- recorded as a failed run
            _log.exception("scan runner: run %s failed", job.spec.run_id)
            status, summary = "failed", {"error": redact(str(exc))}
        # A run that finished cleanly before the cancel reached it stays ok:
        # its writes all landed, and recording it cancelled would re-scan.
        if job.cancelled and status != "ok":
            by = (
                CANCELLED_BY_BUDGET
                if job.stop_reason == "budget"
                else CANCELLED_BY_USER
            )
            status, summary = "cancelled", {**summary, **by}
        elif job.interrupted and status != "cancelled":
            status = "interrupted"
        # After the child's `result` merge (and a sync's own summary), so a
        # child cannot supply any of these: drop what it sent, then set ours.
        summary = {k: v for k, v in summary.items() if k not in PORTAL_SUMMARY_KEYS}
        if isinstance(summary.get("error"), str):
            # The Overview's last_failure reads this: no path, no secret.
            summary["error"] = redact(summary["error"])
        summary["usage"] = job.usage_total.summary()
        if job.spec.estimate is not None:
            summary["estimate"] = job.spec.estimate
        if job.spec.describe_scope is not None and job.spec.analyze:
            summary["describe_scope"] = job.spec.describe_scope
        if job.spec.kind == "sync" and job.scanned:
            summary["scanned"] = True
        if job.cloned:
            summary["cloned"] = True
        if job.github_no_token:
            summary["github"] = "no_token"
        finished_at = _now()
        # No snapshot for a forge-only run: coverage does not change in one,
        # and an hourly point would crowd the chart (plan 84, decision R7).
        if (
            job.scanned
            and job.spec.trigger != "forge"
            and (coverage := self._coverage(job)) is not None
        ):
            summary["coverage"] = {**coverage, "at": finished_at}
        self._codegraph_after(job, summary)
        if status in {"cancelled", "interrupted"}:
            self._discard_unfinished_index(job)
        try:
            _finish_run(job, status, summary, finished_at)
            self._embed_after(job, status)
        except Exception:  # noqa: BLE001 -- e.g. the database is gone
            # The row stays "running"; the next start marks it interrupted.
            _log.exception(
                "scan runner: could not record run %s as %s", job.spec.run_id, status
            )
        finally:
            job.done.set()

    def _embed_after(self, job: _Job, status: str) -> None:
        """Ask for an embedding sync after a scan that ended ``ok`` (plan 75 section 5.6).

        The one stated exception to :func:`resolve_analyze`: an embedding
        sync is the only spend a run that is not ``manual`` or ``describe``
        may start, and only for a project whose resolved ``[search].mode``
        is ``semantic``. :func:`embed_after_scan` names the runs that never
        start one. The sync runs on its own thread, charged to System;
        this call returns at once and never fails a run.
        """
        state = self._state
        if state is None or not embed_after_scan(job, status):
            return
        try:
            from . import search_index

            search_index.request_sync(
                state, job.spec.project_id, reason=search_index.REASON_SCAN
            )
        except Exception as exc:  # noqa: BLE001 -- never fails a run
            _log.warning(
                "scan runner: no embedding sync after run %s (%s)",
                job.spec.run_id,
                type(exc).__name__,
            )

    def _codegraph_fingerprint(self, root: Path) -> Fingerprint | None:
        """What the child's CodeGraph step will index, taken before it starts.

        Only while the portal hosts CodeGraph (local mode); ``None`` otherwise
        or when it cannot be taken (the bridge then refreshes after the run).
        """
        state = self._state
        if state is None or getattr(state, "codegraph_host", None) is None:
            return None
        try:
            return fingerprint(root)
        except Exception:  # noqa: BLE001 -- the bridge refreshes instead
            return None

    def _codegraph_after(self, job: _Job, summary: Mapping[str, Any]) -> None:
        """Tell the CodeGraph host what a run left in the index (portal-hosted CodeGraph plan, 4.2a).

        The child's ``summary.codegraph.status`` ``ok``: the fingerprint taken
        before it started is current, so the next bridge call refreshes
        nothing. ``skipped``: nothing changed. Anything else after the child
        started (a failed step, a cancelled or interrupted run, no
        ``result`` at all): the index may be mid-change, so the next call
        refreshes before it forwards.
        """
        state = self._state
        host = getattr(state, "codegraph_host", None) if state is not None else None
        if host is None or not job.scanned:
            return
        block = summary.get("codegraph")
        status = block.get("status") if isinstance(block, Mapping) else None
        if status == "skipped":
            return
        try:
            host.note_scan_index(
                job.spec.project_id, job.codegraph_fp if status == "ok" else None
            )
        except Exception:  # noqa: BLE001 -- never fails a run
            _log.exception(
                "scan runner: could not note run %s's code index", job.spec.run_id
            )

    def _discard_unfinished_index(self, job: _Job) -> None:
        """Remove a half-built code index a cancelled or interrupted run left (worker thread).

        Only for ``local`` and ``platform`` checkouts. Takes the CodeGraph
        writer lock without waiting (skips when someone holds it), waits up
        to :data:`CODEGRAPH_LOCK_WAIT_SEC` for CodeGraph's own
        ``codegraph.lock`` to go away, re-reads the index state, and
        discards only an index that is still unfinished. Never fails a run.
        """
        ctx = job.ctx
        if job.source not in {"local", "platform"} or ctx is None:
            return
        root = Path(ctx.root)
        try:
            with writer_lock(root, wait=0) as held:
                if not held:
                    _log.info("scan runner: code index busy, left it as it is")
                    return
                if not index_unfinished(root):
                    return
                if not _codegraph_lock_released(root, CODEGRAPH_LOCK_WAIT_SEC):
                    _log.info("scan runner: CodeGraph still holds its lock, skipped")
                    return
                if index_unfinished(root):
                    discard_unfinished_index(root)
        except Exception:  # noqa: BLE001 -- never fails a run
            _log.exception(
                "scan runner: could not discard run %s's unfinished index",
                job.spec.run_id,
            )

    def _coverage(self, job: _Job) -> dict | None:
        """The project's coverage counts after a run that scanned, or ``None``.

        Best effort: a failure is logged and the snapshot omitted. A linked
        project has no local DB, so it gets none (:func:`project_counts`).
        """
        state, ctx = self._state, job.ctx
        if state is None or ctx is None:
            return None
        try:
            return project_counts(state, ctx, migrate=False)
        except Exception:  # noqa: BLE001 -- a snapshot must never fail a run
            _log.exception(
                "scan runner: no coverage snapshot for run %s", job.spec.run_id
            )
            return None

    def _execute_inner(
        self, job: _Job
    ) -> tuple[str, dict[str, Any], Callable[[str], str]]:
        state = self._state
        assert state is not None
        spec = job.spec
        github: _GitHubProject | None = None
        importing = False
        with get_session() as session:
            project = session.get(Project, spec.project_id)
            run = session.get(ScanRun, spec.run_id)
            if project is None or run is None:
                return "cancelled", {"error": "the project is gone"}, redactor([])
            if project.source not in allowed_sources(state.mode):
                # A run queued before the source was dropped (requeued at start).
                return (
                    "failed",
                    {"error": _unsupported_source(project.source)},
                    redactor([]),
                )
            org = session.get(Organization, project.org_id)
            if project.deleted_at is not None or (
                org is not None and org.deleted_at is not None
            ):
                # Queued before the soft delete (plan 59 section 4.3), as
                # for an access loss below.
                return "failed", {"error": GONE_MESSAGE}, redactor([])
            if org is not None and org.suspended_at is not None:
                # Queued before the suspension (plan 59 section 4.5), as for
                # an access loss below.
                return "failed", {"error": SUSPENDED_MESSAGE}, redactor([])
            if state.mode == "production" and project.source == "github":
                reason = project.access_lost_reason
                if (
                    project.access_lost_at is not None
                    and reason != REASON_TRACKED_STATE
                ):
                    # Queued before the access was lost (or requeued at start).
                    return (
                        "failed",
                        {"error": _access_lost_message(reason)},
                        redactor([]),
                    )
                if (
                    project.github_repo_id is None
                    or project.github_installation_id is None
                ):
                    return (
                        "failed",
                        {
                            "error": "this project was not imported through the GitHub App"
                        },
                        redactor([]),
                    )
                github = _GitHubProject(
                    repo_id=project.github_repo_id,
                    installation_id=project.github_installation_id,
                    default_branch=project.default_branch,
                    last_scanned_head=project.last_scanned_head,
                )
                # An import: the clone is this run's first phase.
                importing = project.initialized_at is None
            layer = resolved_layer(session, project)
            root = resolve_root(project)
            source = project.source
            # The usage attribution of an analyzing run: the requester (one
            # User lookup per run, so a mid-run rename keeps one label),
            # else the system actor (M2f-2 plan section 4.5).
            who: tuple[int, str, str, int | None, str] | None = None
            if spec.analyze:
                requester = (
                    session.get(User, run.requested_by)
                    if run.requested_by is not None
                    else None
                )
                label = (
                    SYSTEM_LABEL
                    if run.requested_by is None
                    # duck-typed: a User has display_name / github_login too
                    else actor_label(
                        requester,  # type: ignore[arg-type]
                        production=state.mode == "production",
                    )
                )
                who = (
                    project.org_id,
                    project.slug,
                    project.name,
                    run.requested_by,
                    label,
                )
            run.status = "running"
            run.started_at = _now()
            run.kind = spec.kind
            run.trigger = spec.trigger
            run.analyze = spec.analyze
            session.add(run)
            events_rel, log_rel = run.events_path, run.log_path
        ctx = state.contexts.get(spec.project_id)
        job.ctx = ctx
        job.source = source
        config = ctx.config
        # Forced by the portal for every project (a linked one's child never
        # receives it: resolved_layer drops it).
        assert config.whygraph_db is not None
        history_db = Path(config.whygraph_db)
        usage_spec = _usage_spec(spec.project_id, who, ctx.key_scopes, config)
        base = data_dir()
        token_path = base / "runs" / f"{spec.run_id}.token" if github else None
        env, secrets = child_env(
            config, layer, source=source, analyze=spec.analyze, token_file=token_path
        )
        redact = redactor(secrets)
        production = state.mode == "production"
        if production:
            # MODE-2: the root first (it is the longer path), then the data dir.
            for form in {str(root), str(root.resolve())}:
                redact.learn_path(form, ".")
            for form in {str(base), str(base.resolve())}:
                redact.learn_path(form, "<data>")
        events_path, log_path = base / str(events_rel), base / str(log_rel)
        events_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

        with open(events_path, "ab") as events_fh, open(log_path, "ab") as log_fh:

            def event(obj: dict) -> None:
                line = redact(json.dumps(obj)) + "\n"
                with job.write_lock:
                    events_fh.write(line.encode("utf-8"))
                    events_fh.flush()

            def log(text: str) -> None:
                with job.write_lock:
                    log_fh.write((redact(text) + "\n").encode("utf-8"))
                    log_fh.flush()

            def refused() -> str | None:
                """Why the job must not touch ``root`` (logged + evented), or ``None``."""
                if root_status(root) != "ok":
                    message = (
                        "the repository's server copy is missing"
                        if production
                        else f"project root {root} is missing or not a git repository"
                    )
                else:
                    try:
                        check_project_paths(root)
                        if source != "platform":
                            check_project_db(base, history_db)
                        return None
                    except UnsafePathError as exc:
                        message = (
                            f"refusing to scan: {exc} (WhyGraph never opens a "
                            "project's files through a symbolic link)"
                        )
                log(message)
                event({"type": "error", "message": message})
                return message

            # An import has no clone yet: the sync below makes it.
            if (
                not (importing and spec.kind == "sync")
                and (message := refused()) is not None
            ):
                return "failed", {"error": message}, redact

            summary: dict[str, Any] = {}
            token: InstallationToken | None = None
            if spec.kind == "sync":
                if github is None:
                    message = "only a production GitHub project syncs"
                    log(message)
                    event({"type": "error", "message": message})
                    return "failed", {"error": message}, redact
                if not importing:
                    event({"type": "sync", "status": "fetching"})
                try:
                    synced = self._github_sync(
                        job, github, root, redact, clone=importing, event=event
                    )
                except _SyncFailed as exc:
                    message = redact(str(exc))
                    log(f"{'clone' if importing else 'sync'} failed: {message}")
                    event({"type": "sync", "status": "failed", "error": message})
                    return "failed", {"error": message}, redact
                if synced is None:
                    # Cancelled (or interrupted) after the fetch or the clone:
                    # the tree did not move, and no clone was kept.
                    status = "cancelled" if job.cancelled else "interrupted"
                    return status, summary, redact
                token, synced_summary = synced
                summary.update(synced_summary)
                event({"type": "sync", "status": "ok", **synced_summary})
                if (
                    not spec.scan_requested
                    and git_head(root) == github.last_scanned_head
                ):
                    return "ok", summary, redact
            if job.interrupted:
                return "interrupted", summary, redact
            if spec.kind == "sync" and (message := refused()) is not None:
                # The checkout may have brought the symlink in.
                summary["error"] = message
                return "failed", summary, redact

            job.github_no_token = (
                source == "local"
                and config.scan_forge != "off"
                and not config.scan_token
                and github_link(root) is not None
            )
            job.head = git_head(root)
            job.codegraph_fp = self._codegraph_fingerprint(root)
            analyze, downgraded = spec.analyze, False
            if analyze and who is not None:
                # Re-checked at dispatch (queued, merged or recovered runs):
                # a blocked full run still updates the structure (D6).
                blocked = state.budgets.blocked_scope(who[0], spec.project_id, who[3])
                if blocked is not None:
                    analyze, usage_spec, downgraded = False, None, True
                    job.downgraded = True
                    env, _ = child_env(
                        config,
                        layer,
                        source=source,
                        analyze=False,
                        token_file=token_path,
                    )
                    log(f"the {blocked} budget is spent: scanning structure only")
            github_token = not job.github_no_token
            argv = scan_argv(
                spec.trigger,
                analyze,
                source=source,
                scope=spec.describe_scope,
                github_token=github_token,
            )
            if production:
                _log.debug(
                    "scan runner: run %s argv %s", spec.run_id, redact(shlex.join(argv))
                )
                flags = scan_flags(
                    spec.trigger, analyze, source, spec.describe_scope, github_token
                )
                log(" ".join(["$ scan", *flags]))
            else:
                log(f"$ {shlex.join(argv)}")
            refresher: _TokenRefresher | None = None
            try:
                if github is not None:
                    assert token_path is not None
                    try:
                        if token is None:
                            token = self._mint(spec.project_id, github)
                    except (GitHubAccessLost, GitHubUnavailable) as exc:
                        message = f"could not get a GitHub token: {exc}"
                        log(message)
                        event({"type": "error", "message": message})
                        return "failed", {**summary, "error": message}, redact
                    redact.learn(token.token)
                    write_token_file(token_path, token.token)
                proc = subprocess.Popen(
                    argv,
                    cwd=root,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                )
                with job.lock:
                    job.proc = proc
                    interrupted = job.interrupted
                if interrupted:
                    job.signal(signal.SIGTERM)
                job.scanned = True
                if github is not None and token is not None:
                    assert token_path is not None
                    gh = github
                    refresher = _TokenRefresher(
                        mint=lambda: self._mint(spec.project_id, gh, force=True),
                        path=token_path,
                        expires_at=token.expires_at,
                        margin=self.token_refresh_margin,
                        retry=self.token_retry,
                        redact=redact,
                    )
                    refresher.start()

                def drain_stdout(stream: IO[bytes]) -> None:
                    for raw in iter(stream.readline, b""):
                        text = redact(raw.decode("utf-8", "replace").rstrip("\r\n"))
                        try:
                            obj = json.loads(text)
                        except ValueError:
                            obj = None
                        if isinstance(obj, dict) and obj.get("type") == "usage":
                            # Never written to the events file (so never to
                            # SSE): it goes to the usage ledger only.
                            self._take_usage(job, usage_spec, obj)
                        elif isinstance(obj, dict):
                            with job.write_lock:
                                events_fh.write(_event_line(text, obj))
                                events_fh.flush()
                            if obj.get("type") == "result":
                                job.result = obj
                        elif text:
                            log(f"[stdout] {text}")

                def drain_stderr(stream: IO[bytes]) -> None:
                    for raw in iter(stream.readline, b""):
                        log(raw.decode("utf-8", "replace").rstrip("\r\n"))

                assert proc.stdout is not None and proc.stderr is not None
                readers = [
                    threading.Thread(
                        target=drain_stdout, args=(proc.stdout,), daemon=True
                    ),
                    threading.Thread(
                        target=drain_stderr, args=(proc.stderr,), daemon=True
                    ),
                ]
                for reader in readers:
                    reader.start()
                code = proc.wait()
                for reader in readers:
                    reader.join()
                proc.stdout.close()
                proc.stderr.close()
            finally:
                if refresher is not None:
                    refresher.stop()
                if token_path is not None:
                    token_path.unlink(missing_ok=True)
            state.migrations.forget(history_db)

            if job.result is not None:
                summary.update({k: v for k, v in job.result.items() if k != "type"})
            if downgraded:  # after the child's own `analyze_skipped`
                summary.update(ANALYZE_SKIPPED_BUDGET)
            summary["exit_code"] = code
            return ("ok" if code == 0 else "failed"), summary, redact

    def _take_usage(
        self, job: _Job, usage_spec: _UsageSpec | None, obj: dict[str, Any]
    ) -> None:
        """Record one ``usage`` event of a running child (its drain thread).

        Validated (:func:`parse_usage_event`), capped per run
        (:data:`USAGE_EVENTS_PER_RUN`) and per event (:data:`USAGE_MAX_COST_USD`),
        attributed and priced from the runner's own ``usage_spec``, then
        counted in the spend book, queued for the ledger and added to the
        run's total. A run that does not analyze reports nothing (its child
        has no API key): its events are dropped.
        """
        state = self._state
        assert state is not None
        total = job.usage_total
        run_id = job.spec.run_id
        if not total.admit():
            if total.first("capped_logged"):
                _log.warning(
                    "scan runner: run %s reported more than %d usage events; "
                    "dropping the rest",
                    run_id,
                    USAGE_EVENTS_PER_RUN,
                )
            return
        rec = (
            None
            if usage_spec is None
            else parse_usage_event(
                obj,
                provider=usage_spec.provider,
                model_requested=usage_spec.model_requested,
            )
        )
        if rec is None or usage_spec is None:
            if total.first("rejected_logged"):
                _log.warning(
                    "scan runner: run %s reported a usage event that is malformed "
                    "or not expected (structure-only run); dropped",
                    run_id,
                )
            return
        priced = price_usage(
            rec,
            provider=usage_spec.provider,
            model_requested=usage_spec.model_requested,
            overrides=state.prices.for_org(usage_spec.org_id),
            config=usage_spec.config,
        )
        cost = priced.cost_usd
        if cost is not None and cost > USAGE_MAX_COST_USD:
            cost = USAGE_MAX_COST_USD
        row = UsageRow(
            org_id=usage_spec.org_id,
            project_id=usage_spec.project_id,
            project_slug=usage_spec.project_slug,
            project_name=usage_spec.project_name,
            actor_kind="system" if usage_spec.user_id is None else "member",
            user_id=usage_spec.user_id,
            actor_label=usage_spec.actor_label,
            source="scan",
            task="analyze",
            provider=usage_spec.provider,
            model_requested=usage_spec.model_requested,
            key_scope=usage_spec.key_scope,
            cost_source=priced.cost_source,
            created_at=_now(),
            scan_run_id=run_id,
            subject=rec.subject,
            model_served=rec.model_served,
            input_tokens=rec.input_tokens,
            output_tokens=rec.output_tokens,
            cache_read_tokens=rec.cache_read_tokens,
            cache_write_tokens=rec.cache_write_tokens,
            reasoning_tokens=rec.reasoning_tokens,
            cost_usd=cost,
            price_version=priced.price_version,
            duration_ms=rec.duration_ms,
        )
        state.spend.add(row)
        state.usage_writer.submit(row)
        total.add(row)
        # The hard stop (M2f-2 plan section 4.7): a covering hard-stopped
        # budget (requester, project or org) this row exhausted cancels the
        # run. This is a plain thread, so the anyio task group's grace kill
        # is out of reach: a timer sends the SIGKILL.
        if job.stop_reason is None and state.budgets.blocked_scope(
            usage_spec.org_id, usage_spec.project_id, usage_spec.user_id
        ):
            job.stop_reason = "budget"
            _log.info("scan runner: run %s stopped: a budget is spent", run_id)
            job.cancel()
            timer = threading.Timer(
                CANCEL_GRACE_SEC,
                lambda: job.alive() and job.signal(signal.SIGKILL),
            )
            timer.daemon = True
            timer.start()

    # ---- production GitHub projects --------------------------------------

    def check_access(self, project_id: int) -> bool:
        """Mint the project's installation token once, to learn whether access returned.

        Blocking (call it from a worker thread). A successful mint clears
        an access loss (``project_access_restored``) - except a
        :data:`REASON_TRACKED_STATE` mark, which only a passing sync
        clears -; a refused one marks it. Not a run request: it works on an
        access-lost project, which is how the reconcile retries one.

        Parameters
        ----------
        project_id : int
            ``projects.id`` of a production GitHub project.

        Returns
        -------
        bool
            ``True`` when GitHub minted a token; ``False`` when it refused,
            or the project is not a GitHub App project.

        Raises
        ------
        GitHubUnavailable
            GitHub could not answer, or the GitHub App is not configured.
        """
        github = _github_project(project_id)
        if github is None:
            return False
        try:
            # Forced: a cached token outlives an uninstall, so it proves nothing.
            self._mint(project_id, github, force=True)
        except GitHubAccessLost:
            return False
        return True

    def _mint(
        self, project_id: int, github: _GitHubProject, *, force: bool = False
    ) -> InstallationToken:
        """Mint (or reuse) the project's installation token; track access loss.

        A refused mint marks the project access-lost (:data:`REASON_NO_ACCESS`);
        a successful one clears an access loss, except the
        :data:`REASON_TRACKED_STATE` mark (only a passing sync clears that).

        Raises
        ------
        GitHubAccessLost
            GitHub refused the token.
        GitHubUnavailable
            GitHub could not answer, or the GitHub App is not configured.
        """
        app = None if self._state is None else self._state.github_app
        if app is None:
            raise GitHubUnavailable("the GitHub App is not configured")
        try:
            token = app.installation_token(
                github.installation_id, github.repo_id, force=force
            )
        except GitHubAccessLost:
            _mark_access_lost(project_id, REASON_NO_ACCESS)
            raise
        _clear_access_lost(project_id, keep=REASON_TRACKED_STATE)
        return token

    def _github_sync(
        self,
        job: _Job,
        github: _GitHubProject,
        root: Path,
        redact: Redactor,
        *,
        clone: bool = False,
        event: Callable[[dict], None] | None = None,
    ) -> tuple[InstallationToken, dict[str, Any]] | None:
        """Sync a production clone (worker thread): see the module docstring.

        With ``clone`` (an import) the repository is cloned instead
        (:meth:`_github_clone`).

        Returns
        -------
        tuple or None
            The token it minted and the summary fields (``moved``, plus
            ``history_rewritten`` / ``default_branch`` when they apply; a
            clone's ``cloned``); ``None`` when the job was cancelled after
            the fetch (or the clone).

        Raises
        ------
        _SyncFailed
            Any failure; access loss and tracked state also mark the project.
        """
        project_id = job.spec.project_id
        try:
            # Forced: a cached token may have died with an uninstall, and the
            # child that follows wants a token with its whole hour ahead.
            token = self._mint(project_id, github, force=True)
            redact.learn(token.token)
            assert self._state is not None and self._state.github_app is not None
            app = self._state.github_app
            info = app.installation_repository(token.token, github.repo_id)
        except GitHubAccessLost as exc:
            _mark_access_lost(project_id, REASON_NO_ACCESS)
            raise _SyncFailed(f"GitHub access lost: {exc}") from exc
        except GitHubUnavailable as exc:
            raise _SyncFailed(f"GitHub is unavailable: {exc}") from exc
        if info.id != github.repo_id:
            raise _SyncFailed("GitHub answered for another repository")
        if clone:
            return self._github_clone(job, info, token, root, redact, event)
        branch = info.default_branch
        repo = Repository(root)
        try:
            # origin is re-derived from the repository id on every sync, so a
            # renamed or transferred repo is followed and a freed name never
            # fetches someone else's history (M2d-2 plan section 0.2 #1).
            repo.set_remote_url(f"{github_git_host().url}/{info.full_name}.git")
            _update_github_repo(
                project_id,
                remote_url=f"{app.config.web_url}/{info.full_name}",
                default_branch=branch,
            )
            try:
                repo.fetch_default(env=git_env(token.token))
            except GitError as exc:
                if _GIT_ACCESS_DENIED.search(_error_chain(exc)):
                    _mark_access_lost(project_id, REASON_GIT_DENIED)
                raise
            if job.cancelled:
                return None
            target = repo.remote_branch_commit(branch)
            if target is None:
                raise _SyncFailed(f"the fetch brought no {branch!r} branch")
            tracked = repo.tracked_paths(target, *TRACKED_STATE_PATHS)
            if tracked:
                _mark_access_lost(project_id, REASON_TRACKED_STATE)
                raise _SyncFailed(
                    f"{info.full_name} tracks WhyGraph's own state "
                    f"({', '.join(tracked[:5])}); remove .whygraph/ and "
                    ".codegraph/ from the repository"
                )
            before = git_head(root)
            repo.checkout_reset(branch, target)
            repo.set_remote_head(branch)
            # A clone of an older build may still hold tracked links.
            rewritten = repo.neutralize_symlinks()
        except (GitError, InvalidRepoUrlError) as exc:
            raise _SyncFailed(_error_chain(exc)) from exc
        _clear_access_lost(project_id)
        if rewritten:
            _purge_rewritten_links(project_id, job.ctx, rewritten)
        summary: dict[str, Any] = {"moved": before != target}
        if before and before != target and repo.is_ancestor(before, target) is False:
            summary["history_rewritten"] = True
        if branch != github.default_branch:
            summary["default_branch"] = branch
        return token, summary

    def _github_clone(
        self,
        job: _Job,
        info: GitHubRepo,
        token: InstallationToken,
        root: Path,
        redact: Redactor,
        event: Callable[[dict], None] | None,
    ) -> tuple[InstallationToken, dict[str, Any]] | None:
        """An import's first phase (worker thread): clone, refuse, move, Initialize.

        Clones ``info`` into a ``repos/<org>/.clone-*`` temp folder with the
        repo-scoped token, refuses a repository that tracks ``.whygraph/``
        / ``.codegraph/`` (marked like a sync), renames the clone onto
        ``root`` (never into an existing folder), runs the production
        Initialize, sets ``initialized_at`` (only if still unset) and drops
        the project's cached context. The temp folder is gone however this
        ends; the ``git clone`` itself cannot be interrupted, so a cancel
        takes effect when it returns.

        Returns
        -------
        tuple or None
            The token and ``{"cloned": True}``; ``None`` when the job was
            cancelled (or interrupted) during the clone.

        Raises
        ------
        _SyncFailed
            Any failure.
        """
        state = self._state
        assert state is not None and state.github_app is not None
        project_id = job.spec.project_id
        base = state.data_dir
        if event is not None:
            event({"type": "sync", "status": "cloning", "full_name": info.full_name})
        _update_github_repo(
            project_id,
            remote_url=f"{state.github_app.config.web_url}/{info.full_name}",
            default_branch=info.default_branch,
        )
        tmp = temp_clone_dir(root)
        try:
            root.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError as exc:
            raise _SyncFailed(f"could not create the server folder: {exc}") from exc
        if not clone_dir_is_safe(tmp, base, depth=2):
            raise _SyncFailed("refusing to clone outside the portal's repos folder")
        for form in {str(tmp), os.path.realpath(tmp)}:
            redact.learn_path(form, ".")
        url = f"{github_git_host().url}/{info.full_name}.git"
        try:
            try:
                Repository.clone(url, tmp, env=git_env(token.token))
            except GitError as exc:
                if _GIT_ACCESS_DENIED.search(_error_chain(exc)):
                    _mark_access_lost(project_id, REASON_GIT_DENIED)
                raise
            if job.cancelled or job.interrupted:
                return None
            repo = Repository(tmp)
            tracked = repo.tracked_paths("HEAD", *TRACKED_STATE_PATHS)
            if tracked:
                _mark_access_lost(project_id, REASON_TRACKED_STATE)
                raise _SyncFailed(
                    f"{info.full_name} tracks WhyGraph's own state "
                    f"({', '.join(tracked[:5])}); remove .whygraph/ and "
                    ".codegraph/ from the repository to import it"
                )
            repo.set_remote_head(info.default_branch)
            # The clone already wrote links as files (core.symlinks=false).
            repo.neutralize_symlinks()
            try:
                os.rename(tmp, root)  # fails on a non-empty root; never merges
            except OSError as exc:
                raise _SyncFailed(
                    "a folder for this project already exists on the server; "
                    "remove the project and import it again"
                ) from exc
        except (GitError, InvalidRepoUrlError) as exc:
            raise _SyncFailed(_error_chain(exc)) from exc
        finally:
            remove_clone(tmp, base, depth=2)  # nothing left after the rename
        try:
            production_initialize(state.migrations, state.contexts.get(project_id))
        except Exception as exc:  # noqa: BLE001 -- a failed import keeps no folder
            # Without a context: contexts.get may be what failed. The root is
            # repos/<org>/<slug>, so it names the history DB too.
            db_path = project_db_path(data_dir(), root.parent.name, root.name)
            discard_clone(root, db_path, base, state.migrations)
            if isinstance(exc, UnsafePathError):
                raise _SyncFailed(
                    f"refusing to initialize: {exc} (WhyGraph never opens a "
                    "project's files through a symbolic link)"
                ) from exc
            raise _SyncFailed(f"could not initialize the project: {exc}") from exc
        _mark_initialized(project_id)
        state.contexts.invalidate(project_id)
        _clear_access_lost(project_id)
        job.cloned = True
        return token, {"cloned": True}

    async def _requeue(self) -> None:
        """Turn ``queued`` rows left by a previous process back into pending jobs."""
        specs = await anyio.to_thread.run_sync(
            _recover_queued, self._mode() == "production"
        )
        async with self._lock:  # type: ignore[union-attr]
            for spec in specs:
                self._pending[spec.project_id] = spec
                self._live.add(spec.run_id)
            self._dispatch()

    # ---- events SSE -----------------------------------------------------

    async def events(
        self,
        project: BoundProject,
        run_id: int,
        *,
        shutdown: anyio.Event,
        offset: int = 0,
        still_allowed: Callable[[], bool] | None = None,
        hide_cost: bool = False,
    ) -> StreamingResponse:
        """Return the SSE response streaming a run's events.

        Parameters
        ----------
        project : BoundProject
            The run's project.
        run_id : int
            ``scan_runs.id``.
        shutdown : anyio.Event
            The lifespan's shutdown event; the stream ends when it is set.
        offset : int
            Byte offset to resume from (the last ``id:`` the client saw,
            from ``Last-Event-ID``).
        still_allowed : callable, optional
            A blocking check that the caller may still read the run, run
            in a worker thread at most every :data:`ACCESS_CHECK_SEC`; when
            it returns ``False`` the stream sends a terminal ``end`` frame
            with ``reason: "access_revoked"`` and closes. ``None`` (local
            mode) never re-checks.
        hide_cost : bool
            Drop :data:`COST_SUMMARY_KEYS` from the ``summary`` of the
            terminal ``end`` frame (a caller without ``project.usage``).

        Returns
        -------
        StreamingResponse
            ``text/event-stream`` with ``Cache-Control: no-cache`` and
            ``X-Accel-Buffering: no``.

        Raises
        ------
        RunNotFound
            If the run does not exist or belongs to another project.
        """
        events_rel = await anyio.to_thread.run_sync(
            _run_events_path, project.id, run_id
        )
        if events_rel is None:
            raise RunNotFound(run_id)
        path = data_dir() / events_rel
        return StreamingResponse(
            self._stream(
                run_id, path, max(0, offset), shutdown, still_allowed, hide_cost
            ),
            media_type="text/event-stream",
            headers=dict(_SSE_HEADERS),
        )

    async def _stream(
        self,
        run_id: int,
        path: Path,
        offset: int,
        shutdown: anyio.Event,
        still_allowed: Callable[[], bool] | None = None,
        hide_cost: bool = False,
    ) -> AsyncIterator[str]:
        pos = offset
        last_sent = last_checked = time.monotonic()
        while True:
            if shutdown.is_set():
                yield f'event: shutdown\ndata: {{"type": "shutdown", "run_id": {run_id}}}\n\n'
                return
            if (
                still_allowed is not None
                and time.monotonic() - last_checked >= ACCESS_CHECK_SEC
            ):
                allowed = await anyio.to_thread.run_sync(still_allowed)
                last_checked = time.monotonic()
                if not allowed:
                    end = {
                        "type": "end",
                        "run_id": run_id,
                        "status": None,
                        "summary": None,
                        "reason": "access_revoked",
                    }
                    yield f"id: {pos}\nevent: end\ndata: {json.dumps(end)}\n\n"
                    return
            finished = run_id not in self._live
            frames, pos = await anyio.to_thread.run_sync(_read_frames, path, pos)
            for frame in frames:
                yield frame
            if frames:
                last_sent = time.monotonic()
                continue
            if finished:
                status, summary = await anyio.to_thread.run_sync(_run_status, run_id)
                if hide_cost and isinstance(summary, dict):
                    summary = {
                        k: v for k, v in summary.items() if k not in COST_SUMMARY_KEYS
                    }
                end = {
                    "type": "end",
                    "run_id": run_id,
                    "status": status,
                    "summary": summary,
                }
                yield f"id: {pos}\nevent: end\ndata: {json.dumps(end)}\n\n"
                return
            with anyio.move_on_after(self.tail_interval):
                await shutdown.wait()
            if time.monotonic() - last_sent >= self.heartbeat:
                yield ": heartbeat\n\n"
                last_sent = time.monotonic()


# ---------------------------------------------------------------------------
# Blocking DB / file helpers (worker threads)
# ---------------------------------------------------------------------------


def _usage_spec(
    project_id: int,
    who: tuple[int, str, str, int | None, str] | None,
    key_scopes: Mapping[str, str],
    config: Config,
) -> _UsageSpec | None:
    """A run's usage attribution, or ``None`` for a run that does not analyze.

    The provider and requested model are the run's resolved analyze config
    (as :func:`child_env` picks the key). A child only ever gets a project or
    an org key, so any other key scope is recorded as ``"none"``.
    """
    if who is None:
        return None
    try:
        provider, model = config.model_for("analyze")
    except ConfigError:
        return None
    scope = key_scopes.get(provider, "none")
    org_id, slug, name, user_id, label = who
    return _UsageSpec(
        org_id=org_id,
        project_id=project_id,
        project_slug=slug,
        project_name=name,
        user_id=user_id,
        actor_label=label,
        provider=provider,
        model_requested=model or "",
        key_scope=scope if scope in ("project", "org") else "none",
        config=config,
    )


def _error_chain(exc: BaseException) -> str:
    parts: list[str] = []
    current: BaseException | None = exc
    while current is not None and len(parts) < 4:
        parts.append(str(current))
        current = current.__cause__
    return ": ".join(p for p in parts if p)


class _Gate(NamedTuple):
    """What :meth:`ScanRunner._request` checks about a project, from one query."""

    source: str
    lost: bool
    reason: str | None
    org_id: int
    initialized: bool
    org_suspended: bool
    project_deleted: bool
    org_deleted: bool


def _project_gate(project_id: int) -> _Gate | None:
    """The project's :class:`_Gate`, its org's state included, or ``None`` if missing."""
    with get_session() as session:
        row = session.exec(
            select(
                Project.source,
                Project.access_lost_at,
                Project.access_lost_reason,
                Project.org_id,
                Project.initialized_at,
                Organization.suspended_at,
                Project.deleted_at,
                Organization.deleted_at,
            )
            .join(Organization, col(Organization.id) == col(Project.org_id))
            .where(Project.id == project_id)
        ).first()
    if row is None:
        return None
    (
        source,
        lost_at,
        reason,
        org_id,
        initialized_at,
        suspended_at,
        project_deleted_at,
        org_deleted_at,
    ) = row
    return _Gate(
        source=source,
        lost=lost_at is not None,
        reason=reason,
        org_id=org_id,
        initialized=initialized_at is not None,
        org_suspended=suspended_at is not None,
        project_deleted=project_deleted_at is not None,
        org_deleted=org_deleted_at is not None,
    )


def _org_project_ids(org_id: int) -> set[int]:
    """The ids of an org's projects."""
    with get_session() as session:
        return set(session.exec(select(Project.id).where(Project.org_id == org_id)))


def run_files(project_ids: Iterable[int]) -> list[tuple[int, str | None, str | None]]:
    """The run files of some projects' runs, read before their rows go.

    Parameters
    ----------
    project_ids : iterable of int
        ``projects.id`` values.

    Returns
    -------
    list of tuple
        ``(run id, events_path, log_path)`` per ``scan_runs`` row (the
        paths relative to the data dir), for :func:`remove_run_files`.
    """
    ids = list(project_ids)
    if not ids:
        return []
    with get_session() as session:
        rows = session.exec(
            select(ScanRun.id, ScanRun.events_path, ScanRun.log_path).where(
                col(ScanRun.project_id).in_(ids)
            )
        ).all()
    return [(int(run_id), events, log) for run_id, events, log in rows]


def remove_run_files(
    base: Path, runs: Iterable[tuple[int, str | None, str | None]]
) -> int:
    """Delete removed runs' events, log and token files (M2d-2 plan section 0.2 #17).

    Each path must stay inside ``<base>/runs`` with no symlink on the way
    (:func:`~whygraph.core.safe_paths.check_inside`); one that does not is
    left and logged. Missing files are fine.

    Parameters
    ----------
    base : Path
        The data directory.
    runs : iterable of tuple
        ``(run id, events_path, log_path)`` as :func:`run_files` returns.

    Returns
    -------
    int
        How many files were removed.
    """
    runs_dir = base / "runs"
    removed = 0
    for run_id, events, log in runs:
        for rel in (events, log, f"runs/{run_id}.token"):
            if not rel:
                continue
            try:
                path = check_inside(runs_dir, base / rel)
            except UnsafePathError as exc:
                _log.warning("scan runner: left run file %s: %s", rel, exc)
                continue
            try:
                path.unlink()
                removed += 1
            except FileNotFoundError:
                pass
            except OSError as exc:
                _log.warning("scan runner: could not remove %s: %s", path, exc)
    return removed


def prune_forge_runs(
    base: Path,
    *,
    days: int = FORGE_RUN_RETENTION_DAYS,
    now: datetime | None = None,
) -> int:
    """Remove old finished GitHub-only runs: their rows, then their files.

    The hourly refresh of local mode (:meth:`ScanRunner.refresh_forge`)
    leaves about 24 ``forge`` runs a day for each project, and nothing else
    removes a run before its project goes. The row goes with the files: a
    row without its log is a run page that shows nothing.

    Removed is a run with ``trigger = "forge"``, a finished status and a
    ``finished_at`` older than ``days``. Kept, whatever their age, are each
    project's newest ``forge`` run and its newest ``ok`` one, so the Scan
    history's "GitHub activity" filter is not empty after a long pause and
    the GitHub token's "last used" keeps its run. A queued or running run,
    a run of another trigger and a run without ``finished_at`` are never
    touched.

    The rows are deleted in one transaction, then the files (the order of a
    project's removal). A file that is already gone is fine; a path that
    leaves ``<base>/runs`` is left and logged (:func:`remove_run_files`).

    Parameters
    ----------
    base : Path
        The data directory.
    days : int, optional
        The retention, :data:`FORGE_RUN_RETENTION_DAYS` by default.
    now : datetime, optional
        The current time (aware); for tests.

    Returns
    -------
    int
        How many rows were deleted.

    Notes
    -----
    Blocking: call it from a worker thread. Local mode only: production's
    admin Dashboard counts runs for each day, so nothing is pruned there.
    """
    moment = now or datetime.now(timezone.utc)
    cutoff = (moment.astimezone(timezone.utc) - timedelta(days=days)).isoformat(
        timespec="seconds"
    )
    forge = ScanRun.trigger == "forge"
    newest = select(func.max(ScanRun.id)).where(forge).group_by(ScanRun.project_id)
    newest_ok = (
        select(func.max(ScanRun.id))
        .where(forge, ScanRun.status == "ok")
        .group_by(ScanRun.project_id)
    )
    with get_session() as session:
        rows = session.exec(
            select(ScanRun.id, ScanRun.events_path, ScanRun.log_path).where(
                forge,
                col(ScanRun.status).in_(("ok", "failed", "interrupted", "cancelled")),
                col(ScanRun.finished_at).is_not(None),
                col(ScanRun.finished_at) < cutoff,
                col(ScanRun.id).not_in(newest),
                col(ScanRun.id).not_in(newest_ok),
            )
        ).all()
        runs = [(int(run_id), events, log) for run_id, events, log in rows]
        if not runs:
            return 0
        session.exec(
            delete(ScanRun).where(col(ScanRun.id).in_([run[0] for run in runs]))
        )
    remove_run_files(base, runs)
    return len(runs)


def _github_project(project_id: int) -> _GitHubProject | None:
    """A GitHub App project's identity, or ``None`` (missing, or not imported through the app)."""
    with get_session() as session:
        project = session.get(Project, project_id)
        if (
            project is None
            or project.source != "github"
            or project.github_repo_id is None
            or project.github_installation_id is None
        ):
            return None
        return _GitHubProject(
            repo_id=project.github_repo_id,
            installation_id=project.github_installation_id,
            default_branch=project.default_branch,
            last_scanned_head=project.last_scanned_head,
        )


def _access_lost_message(reason: str | None) -> str:
    """The refusal message for an access-lost project."""
    if reason == REASON_GIT_DENIED:
        return "GitHub refused git access to this repository - reconnect it on GitHub"
    if reason == REASON_REPO_DELETED:
        return "the repository was deleted on GitHub"
    return (
        "the WhyGraph GitHub App cannot reach this repository any more - "
        "reconnect it on GitHub"
    )


def _mark_access_lost(project_id: int, reason: str) -> None:
    """Set ``access_lost_at`` (first time only) and ``access_lost_reason``; audit a change."""
    with get_session() as session:
        project = session.get(Project, project_id)
        if project is None:
            return
        if project.access_lost_at is not None and (
            project.access_lost_reason == reason
            # A refused mint is what a deleted repository looks like: keep saying so.
            or (
                project.access_lost_reason == REASON_REPO_DELETED
                and reason == REASON_NO_ACCESS
            )
        ):
            return
        project.access_lost_at = project.access_lost_at or _now()
        project.access_lost_reason = reason
        session.add(project)
        org_id, slug = project.org_id, project.slug
    audit("project_access_lost", {}, org_id=org_id, project=slug, reason=reason)


def _clear_access_lost(project_id: int, *, keep: str | None = None) -> bool:
    """Clear an access loss (unless its reason is ``keep``); audit it. Whether it cleared."""
    with get_session() as session:
        project = session.get(Project, project_id)
        if project is None or project.access_lost_at is None:
            return False
        if keep is not None and project.access_lost_reason == keep:
            return False
        reason = project.access_lost_reason
        project.access_lost_at = None
        project.access_lost_reason = None
        session.add(project)
        org_id, slug = project.org_id, project.slug
    audit("project_access_restored", {}, org_id=org_id, project=slug, reason=reason)
    return True


def _update_github_repo(
    project_id: int, *, remote_url: str, default_branch: str
) -> None:
    """Record a production project's current display URL and default branch."""
    with get_session() as session:
        project = session.get(Project, project_id)
        if project is None:
            return
        if (project.remote_url, project.default_branch) == (remote_url, default_branch):
            return
        project.remote_url = remote_url
        project.default_branch = default_branch
        session.add(project)


def _mark_initialized(project_id: int) -> None:
    """Set an imported project's ``initialized_at`` - only if still unset."""
    with get_session() as session:
        session.exec(
            update(Project)
            .where(col(Project.id) == project_id)
            .where(col(Project.initialized_at).is_(None))
            .values(initialized_at=_now())
        )


def _unsupported_source(source: str) -> str:
    """The refusal message for a project whose ``source`` the mode does not accept."""
    if source == "github":
        return (
            "GitHub projects are no longer supported in local mode - remove the project"
        )
    return f"{source} projects are not supported in this mode"


def _has_ok_scan(project_id: int) -> bool:
    with get_session() as session:
        project = session.get(Project, project_id)
        return project is not None and project.last_scan_at is not None


def _insert_run(
    project_id: int,
    kind: str,
    trigger: str,
    analyze: bool,
    requested_by: int | None,
    *,
    summary: str | None = None,
) -> int:
    """Insert a ``queued`` run (with its queue time and queued summary); its id."""
    with get_session() as session:
        run = ScanRun(
            project_id=project_id,
            kind=kind,
            trigger=trigger,
            analyze=analyze,
            requested_by=requested_by,
            status="queued",
            queued_at=_now(),
            summary=summary,
        )
        session.add(run)
        session.flush()
        assert run.id is not None
        run.events_path = f"runs/{run.id}.jsonl"
        run.log_path = f"runs/{run.id}.log"
        session.add(run)
        return run.id


def _queued_summary(pending: _Pending) -> str | None:
    """The ``summary`` a queued row carries: a sync's scan flag and the estimate.

    A scan merged into a pending ``sync`` is not visible from ``kind`` /
    ``trigger`` (a never-scanned project's trigger is ``initial``), so it is
    persisted for :func:`_recover_queued`, as is the describe estimate of a
    full run. ``_finish_run`` overwrites it (keeping the estimate).
    """
    out: dict[str, Any] = {}
    if pending.kind == "sync" and pending.scan_requested:
        out["scan_requested"] = True
    if pending.estimate is not None:
        out["estimate"] = pending.estimate
    if pending.describe_scope in CORE_SCOPES and pending.analyze:
        out["describe_scope"] = pending.describe_scope
    return json.dumps(out) if out else None


def _queued_json(run: ScanRun) -> dict | None:
    """A queued row's ``summary`` as a dict, or ``None``."""
    try:
        summary = json.loads(run.summary) if run.summary else None
    except ValueError:
        return None
    return summary if isinstance(summary, dict) else None


def _queued_scan_requested(run: ScanRun) -> bool:
    """Whether a queued row asked for a scan: the persisted flag, else inferred."""
    summary = _queued_json(run)
    if summary is not None and "scan_requested" in summary:
        return bool(summary["scan_requested"])
    # Rows queued before the flag was persisted.
    return run.kind == "scan" or run.trigger in ("manual", "describe", "hook")


def _queued_estimate(run: ScanRun) -> dict | None:
    """A queued full run's persisted describe estimate, or ``None``."""
    summary = _queued_json(run)
    estimate = None if summary is None else summary.get("estimate")
    return estimate if run.analyze and isinstance(estimate, dict) else None


def _queued_scope(run: ScanRun) -> str | None:
    """A queued run's persisted core scope, or ``None`` (all, if it analyzes)."""
    summary = _queued_json(run)
    scope = None if summary is None else summary.get("describe_scope")
    return scope if run.analyze and scope in CORE_SCOPES else None


def _update_queued(pending: _Pending) -> None:
    with get_session() as session:
        run = session.get(ScanRun, pending.run_id)
        if run is None:
            return
        run.kind = pending.kind
        run.trigger = pending.trigger
        run.analyze = pending.analyze
        run.requested_by = pending.requested_by
        run.summary = _queued_summary(pending)
        session.add(run)


EMBED_SKIP_TRIGGERS: frozenset[str] = frozenset({"initial", "forge"})
"""Scan triggers whose run never starts an embedding sync: the first scan
(it never calls an LLM) and a forge-only run (``--github-only``)."""


def embed_after_scan(job: _Job, status: str) -> bool:
    """Whether the end of ``job`` may start an embedding sync (plan 75 section 5.6).

    Only a run that ended ``ok`` and ran the scanner. Never the first scan
    (trigger ``initial``), a forge-only run (trigger ``forge``,
    ``--github-only``), a linked project's run (source ``platform``,
    ``--codegraph-only``) or a run that was downgraded to structure-only
    because a budget was spent.

    Parameters
    ----------
    job : _Job
        The job that ended.
    status : str
        The status its run was recorded with.

    Returns
    -------
    bool
        ``True`` when :meth:`ScanRunner._execute` asks for a sync. Whether
        one starts is :func:`whygraph.portal.search_index.request_sync`'s
        decision: only a project whose resolved ``[search].mode`` is
        ``semantic`` embeds.
    """
    return (
        status == "ok"
        and job.scanned
        and job.spec.trigger not in EMBED_SKIP_TRIGGERS
        and job.source != "platform"
        and not job.downgraded
    )


def _finish_run(
    job: _Job, status: str, summary: dict[str, Any], now: str | None = None
) -> None:
    """Record a job's outcome; ``cancelled_by`` only for a user's cancel."""
    now = now or _now()
    with get_session() as session:
        run = session.get(ScanRun, job.spec.run_id)
        if run is None:
            return
        run.status = status
        run.finished_at = now
        run.summary = json.dumps(summary, default=str) if summary else None
        if status == "cancelled" and job.stop_reason != "budget":
            run.cancelled_by = job.cancelled_by
        session.add(run)
        # A forge-only run (--github-only) scanned neither the commits nor
        # the code index. It is not "the last scan" (plan 84, decision R7),
        # and HEAD stays "not scanned", so the next push sync or reconcile
        # still runs them (plan 38, C3).
        if status == "ok" and job.scanned and job.spec.trigger != "forge":
            project = session.get(Project, job.spec.project_id)
            if project is not None:
                project.last_scan_at = now
                if job.head:
                    project.last_scanned_head = job.head
                session.add(project)


def _mark_cancelled(
    run_id: int,
    by: int | None = None,
    estimate: dict | None = None,
    describe_scope: str | None = None,
) -> None:
    """Record a still-queued run as cancelled by the user ``by``, keeping its estimate."""
    with get_session() as session:
        run = session.get(ScanRun, run_id)
        if run is not None and run.status == "queued":
            run.status = "cancelled"
            run.finished_at = _now()
            summary: dict[str, Any] = dict(CANCELLED_BY_USER)
            if estimate is not None:
                summary["estimate"] = estimate
            if describe_scope in CORE_SCOPES:
                summary["describe_scope"] = describe_scope
            run.summary = json.dumps(summary)
            run.cancelled_by = by
            session.add(run)


def _project_run_status(project_id: int, run_id: int) -> tuple[str | None, Any]:
    """``(status, summary)`` of a run of this project, ``(None, None)`` if none."""
    with get_session() as session:
        run = session.get(ScanRun, run_id)
        if run is None or run.project_id != project_id:
            return None, None
        return run.status, run.summary


def _mark_interrupted(run_ids: list[int]) -> None:
    with get_session() as session:
        for run_id in run_ids:
            run = session.get(ScanRun, run_id)
            if run is not None and run.status in ("queued", "running"):
                run.status = "interrupted"
                run.finished_at = _now()
                session.add(run)


def _recover_queued(production: bool = False) -> list[_Pending]:
    """Requeue ``queued`` rows (one pending job per project); cancel the rest.

    A row whose project is gone, not initialized or without its root is
    cancelled - except a production import's (a GitHub project not
    initialized yet), whose run makes the clone (M2f-3 plan section 4.8).
    So is every row of a suspended org's project (plan 59 section 4.5), of
    a soft-deleted project and of a soft-deleted org's project (section
    4.3).
    """
    specs: dict[int, _Pending] = {}
    kept: dict[int, ScanRun] = {}
    with get_session() as session:
        rows = session.exec(
            select(ScanRun).where(ScanRun.status == "queued").order_by(col(ScanRun.id))
        ).all()
        for run in rows:
            assert run.id is not None
            project = session.get(Project, run.project_id)
            importing = (
                production
                and project is not None
                and project.source == "github"
                and project.initialized_at is None
            )
            org = None if project is None else session.get(Organization, project.org_id)
            gone = (
                project is None
                or org is None
                or org.suspended_at is not None
                or org.deleted_at is not None
                or project.deleted_at is not None
                or (
                    not importing
                    and (
                        project.initialized_at is None
                        or root_status(resolve_root(project)) != "ok"
                    )
                )
            )
            existing = specs.get(run.project_id)
            if gone or existing is not None:
                run.status = "cancelled"
                run.finished_at = _now()
                if existing is not None and not gone:
                    existing.merge(
                        kind=run.kind,
                        trigger=run.trigger,
                        analyze=run.analyze,
                        requested_by=run.requested_by,
                        scan_requested=_queued_scan_requested(run),
                        estimate=_queued_estimate(run),
                        scope=_queued_scope(run),
                    )
                    run.summary = json.dumps({"merged_into": existing.run_id})
                session.add(run)
                continue
            specs[run.project_id] = _Pending(
                run_id=run.id,
                project_id=run.project_id,
                kind=run.kind,
                trigger=run.trigger,
                analyze=run.analyze,
                requested_by=run.requested_by,
                scan_requested=_queued_scan_requested(run),
                estimate=_queued_estimate(run),
                describe_scope=_queued_scope(run),
                org_id=None if project is None else project.org_id,
                importing=importing,
            )
            kept[run.project_id] = run
        # Fold merged rows into the kept one, in this same session (a second
        # session writing while this one holds the write lock would block).
        for project_id, spec in specs.items():
            row = kept[project_id]
            row.kind, row.trigger = spec.kind, spec.trigger
            row.analyze, row.requested_by = spec.analyze, spec.requested_by
            row.summary = _queued_summary(spec)
            session.add(row)
    return list(specs.values())


def _symlinks_off(root: Path) -> bool:
    """Whether the clone at ``root`` has ``core.symlinks=false`` in its own config."""
    value = _git_out(root, "config", "--get", "core.symlinks")
    return value is not None and value.lower() == "false"


def _purge_rewritten_links(
    project_id: int, ctx: ProjectContext | None, paths: tuple[str, ...]
) -> None:
    """Drop the cached rationale cards of files that were links (worker thread, best effort).

    A card written while the path was a link may quote what it pointed to.
    Nothing is opened through a symlink or before the
    project has a WhyGraph DB.
    """
    _log.warning(
        "scan runner: project %s: rewrote %d tracked symbolic link(s) as files",
        project_id,
        len(paths),
    )
    if ctx is None or ctx.remote is not None or ctx.config.whygraph_db is None:
        return
    try:
        db_path = Path(ctx.config.whygraph_db)
        check_project_paths(ctx.root)
        check_project_db(data_dir(), db_path)
        if not db_path.is_file():
            return
        with use_project(ctx), project_session() as session:
            purge_paths(session, paths)
    except Exception:  # noqa: BLE001 -- the sync and the scan go on
        _log.exception(
            "scan runner: project %s: could not drop the cards of rewritten links",
            project_id,
        )


def _initialized_projects() -> list[dict]:
    """Every initialized project, but a suspended or deleted org's and a deleted one (plan 59)."""
    with get_session() as session:
        rows = session.exec(
            select(Project)
            .join(Organization, col(Organization.id) == col(Project.org_id))
            .where(col(Project.initialized_at).is_not(None))
            .where(col(Organization.suspended_at).is_(None))
            .where(col(Organization.deleted_at).is_(None))
            .where(col(Project.deleted_at).is_(None))
        ).all()
        out = []
        for project in rows:
            root = resolve_root(project)
            out.append(
                {
                    "id": project.id,
                    "source": project.source,
                    "root": root,
                    "root_ok": root_status(root) == "ok",
                    "last_scanned_head": project.last_scanned_head,
                }
            )
        return out


def _reconcile_targets() -> list[_ReconcileTarget]:
    """Every initialized GitHub App project with a default branch, oldest first.

    A suspended org's projects are left out, so nothing is minted or probed
    for them (plan 59 section 4.5), and so are soft-deleted projects and a
    soft-deleted org's (section 4.3.2).
    """
    with get_session() as session:
        rows = session.exec(
            select(Project)
            .join(Organization, col(Organization.id) == col(Project.org_id))
            .where(col(Organization.suspended_at).is_(None))
            .where(col(Organization.deleted_at).is_(None))
            .where(col(Project.deleted_at).is_(None))
            .where(Project.source == "github")
            .where(col(Project.initialized_at).is_not(None))
            .where(col(Project.github_repo_id).is_not(None))
            .where(col(Project.github_installation_id).is_not(None))
            .where(col(Project.default_branch).is_not(None))
            .order_by(col(Project.id))
        ).all()
        out = []
        for project in rows:
            assert project.id is not None
            assert project.github_repo_id is not None
            assert project.github_installation_id is not None
            root = resolve_root(project)
            out.append(
                _ReconcileTarget(
                    id=project.id,
                    root=root,
                    root_ok=root_status(root) == "ok",
                    lost=project.access_lost_at is not None
                    and project.access_lost_reason != REASON_TRACKED_STATE,
                    github=_GitHubProject(
                        repo_id=project.github_repo_id,
                        installation_id=project.github_installation_id,
                        default_branch=project.default_branch,
                        last_scanned_head=project.last_scanned_head,
                    ),
                )
            )
        return out


def _run_events_path(project_id: int, run_id: int) -> str | None:
    with get_session() as session:
        run = session.get(ScanRun, run_id)
        if run is None or run.project_id != project_id:
            return None
        return run.events_path or f"runs/{run_id}.jsonl"


def log_tail(project_id: int, run_id: int, limit: int = LOG_TAIL_BYTES) -> dict:
    """Return the last ``limit`` bytes of a run's ``runs/<id>.log`` (blocking).

    The log is redacted when it is written (every line goes through the
    run's :func:`redactor`), so the tail is served as is.

    Parameters
    ----------
    project_id : int
        The project the run must belong to.
    run_id : int
        ``scan_runs.id``.
    limit : int
        Maximum bytes returned; default :data:`LOG_TAIL_BYTES`.

    Returns
    -------
    dict
        ``{"run_id", "text", "size", "truncated"}``: ``size`` is the whole
        file's size in bytes, ``truncated`` whether ``text`` starts after
        the file's start (the cut-off first line is then dropped). A run
        without a log yet (queued) has ``text == ""`` and ``size == 0``.

    Raises
    ------
    RunNotFound
        If the run does not exist or belongs to another project.
    """
    with get_session() as session:
        run = session.get(ScanRun, run_id)
        if run is None or run.project_id != project_id:
            raise RunNotFound(run_id)
        log_rel = run.log_path or f"runs/{run_id}.log"
    try:
        with open(data_dir() / log_rel, "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            start = max(0, size - limit)
            fh.seek(start)
            data = fh.read(limit)
    except FileNotFoundError:
        return {"run_id": run_id, "text": "", "size": 0, "truncated": False}
    truncated = start > 0
    if truncated:
        newline = data.find(b"\n")
        data = data[newline + 1 :] if newline >= 0 else b""
    return {
        "run_id": run_id,
        "text": data.decode("utf-8", "replace"),
        "size": size,
        "truncated": truncated,
    }


def _run_status(run_id: int) -> tuple[str | None, Any]:
    with get_session() as session:
        run = session.get(ScanRun, run_id)
        if run is None:
            return None, None
        summary = json.loads(run.summary) if run.summary else None
        return run.status, summary


def _oversized(size: int, original_type: Any = None) -> dict:
    return {"type": "oversized", "original_type": original_type, "bytes": size}


def _event_line(text: str, obj: dict) -> bytes:
    """Encode one child JSON line for the events file, placeholder when too long."""
    data = text.encode("utf-8")
    if len(data) > MAX_EVENT_LINE:
        kind = obj.get("type")
        data = json.dumps(
            _oversized(len(data), kind if isinstance(kind, str) else None)
        ).encode("utf-8")
    return data + b"\n"


def _read_frames(path: Path, pos: int) -> tuple[list[str], int]:
    """Read the complete lines after byte ``pos`` as SSE frames (``id:`` = end offset).

    A complete line longer than a read chunk becomes one ``oversized``
    placeholder frame and is skipped; an incomplete one (no newline yet)
    waits for the next call.
    """
    try:
        with open(path, "rb") as fh:
            fh.seek(pos)
            data = fh.read(_READ_CHUNK)
            end = data.rfind(b"\n")
            if end < 0 and len(data) == _READ_CHUNK:
                # One line fills the chunk: find where it ends, without keeping it.
                scanned = len(data)
                while chunk := fh.read(_READ_CHUNK):
                    newline = chunk.find(b"\n")
                    if newline >= 0:
                        size = scanned + newline
                        pos += size + 1
                        frame = json.dumps(_oversized(size))
                        return [f"id: {pos}\ndata: {frame}\n\n"], pos
                    scanned += len(chunk)
                return [], pos
    except FileNotFoundError:
        return [], pos
    if end < 0:
        return [], pos
    frames = []
    for line in data[: end + 1].split(b"\n")[:-1]:
        pos += len(line) + 1
        if line.strip():
            frames.append(f"id: {pos}\ndata: {line.decode('utf-8', 'replace')}\n\n")
    return frames, pos


__all__ = [
    "COST_SUMMARY_KEYS",
    "EXPLICIT_TRIGGERS",
    "FORGE_DEBOUNCE_SEC",
    "FORGE_PRUNE_EVERY_SEC",
    "FORGE_RUN_RETENTION_DAYS",
    "LOCAL_FORGE_INTERVAL_SEC",
    "LOG_TAIL_BYTES",
    "MAX_CONCURRENT",
    "MAX_EVENT_LINE",
    "LS_REMOTE_TIMEOUT_SEC",
    "POLL_INTERVAL_SEC",
    "PROVIDER_KEY_ENV",
    "REASON_GIT_DENIED",
    "REASON_NO_ACCESS",
    "REASON_REPO_DELETED",
    "RECONCILE_INTERVAL_SEC",
    "REASON_TRACKED_STATE",
    "SCAN_CMD_ENV",
    "STALE_BEHIND_MAX",
    "STALE_HEAD_TTL_SEC",
    "TOKEN_REFRESH_MARGIN_SEC",
    "TRIGGER_PRECEDENCE",
    "OrgSuspended",
    "ProjectAccessLost",
    "ProjectGone",
    "ProjectBusy",
    "Redactor",
    "RunNotFound",
    "RunnerUnavailable",
    "ScanBudgetExceeded",
    "ScanRunner",
    "SourceNotAllowed",
    "StaleCache",
    "ManagedOnPlatform",
    "child_env",
    "commits_behind",
    "git_head",
    "log_tail",
    "merge_trigger",
    "prune_forge_runs",
    "redactor",
    "resolve_analyze",
    "scan_argv",
    "scan_flags",
    "stale_info",
    "sweep_token_files",
    "write_token_file",
]
