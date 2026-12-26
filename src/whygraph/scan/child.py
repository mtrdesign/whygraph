"""The portal's scan child - ``python -m whygraph.scan.child [flags]``.

The portal runs every scan as this child process, with the repository as
``cwd`` and the project's config in ``WHYGRAPH_CONFIG_JSON``. No user types
it: it refuses to run without that variable (exit ``2``), and a full scan
also needs the config's ``whygraph_db``.

Flags (the runner passes at most the first seven):

``--skip-analyze``
    Skip the LLM-descriptions phase; the descriptor probe is bypassed too.
``--find-core``
    Run the "Core commits" phase until a pass completes (a first scan, a
    Quick rescan), capped by its wall; afterwards only when the last pass
    fell back for want of an index file and one exists now.
``--describe-core``
    A Describe core run: always run the "Core commits" phase, with no wall.
    Not with ``--skip-analyze``, ``--codegraph-only`` or ``--github-only``.
``--skip-file-slices``
    With ``--describe-core`` only: leave the per-file slices of core bulk
    commits to on-demand describing (Describe core without them).
``--no-remote``
    Skip the GitHub crawl and PR-origin recovery (offline, token-free).
``--codegraph-only``
    Refresh only the CodeGraph index (a linked project has no WhyGraph
    DB); a CodeGraph failure fails the run.
``--github-only``
    Crawl only the forge (pull requests, issues, milestones) and mirror
    the tags the portal's sync fetched: no commit walk, no CodeGraph, no
    descriptions. The runner's ``forge`` trigger. ``--find-core`` and
    ``--describe-core`` are refused with this flag and with
    ``--codegraph-only``.
``--no-codegraph``
    Hidden test seam: skip the CodeGraph refresh of a full scan.

Progress is always JSON lines on stdout (:mod:`whygraph.scan.json_progress`),
ending in a ``result`` event; the logs go to stderr at ``INFO``, which the
runner keeps as the run log. Exit status: ``0`` ok, ``1`` a crawler (or the
config) failed, ``2`` refused.
"""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import signal
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING

from .authors import AuthorResolver
from .codegraph_crawler import CodeGraphCrawler
from whygraph.services.codegraph import (
    index_predates_guard,
    index_state,
    index_unfinished,
    kill_live_codegraph,
)
from whygraph.services.codegraph.scratch_build import (
    SCAN_SOURCE_ENV,
    remove_own_scratch,
    sweep_scratch,
)

from .core_crawler import CORE_PHASE_WALL_SEC, CoreCrawler, index_file_exists
from .git_crawler import GitCrawler, TagCrawler
from .github_crawler import GitHubCrawler
from .json_progress import JsonProgress, JsonUsageSink
from .plans_crawler import PlansCrawler
from .pr_origin_enricher import PROriginEnricher
from whygraph.core.safe_paths import check_inside
from whygraph.services.git import Repository

if TYPE_CHECKING:
    from whygraph.services.github import GitHubClient

    from .crawler import Crawler

# Named explicitly: under ``python -m`` this module's ``__name__`` is
# ``__main__``, which is outside the ``whygraph`` logger the child configures.
_log = logging.getLogger("whygraph.scan.child")

_OLD_UI_INVENTORY = ".whygraph/ui-inventory.md"
"""The file 2.11.0 and 2.11.1 wrote; :func:`_remove_old_ui_inventory` deletes it."""

_LOGGER_NAME = "whygraph"
_HANDLER_FLAG = "_whygraph_scan_child"
"""Attribute that marks the stderr handler :func:`_configure_logging` adds."""


def _on_sigterm(signum: int, frame: object) -> None:
    """SIGTERM: kill the live CodeGraph builds, drop this child's scratch dirs, exit 143.

    ``os._exit`` skips every ``finally`` (the writer lock is a flock the
    kernel frees with the process); the next child's :func:`sweep_scratch`
    covers what this handler could not remove.
    """
    try:
        kill_live_codegraph()
        remove_own_scratch()
    finally:
        os._exit(143)


def main(argv: list[str] | None = None) -> int:
    """Run one portal scan and return the process exit status.

    Parameters
    ----------
    argv : list of str, optional
        The arguments after the module name; ``None`` reads ``sys.argv``.

    Returns
    -------
    int
        ``0`` when every crawler succeeded, ``1`` when one failed or the
        config is malformed, ``2`` when the child refuses to run (no
        ``WHYGRAPH_CONFIG_JSON``, or a full scan with no ``whygraph_db``).
    """
    from whygraph.core import CONFIG_JSON_ENV, get_config
    from whygraph.core.config import ConfigError

    args = _parse_args(argv)

    if not os.environ.get(CONFIG_JSON_ENV, "").strip():
        print(
            f"whygraph.scan.child: {CONFIG_JSON_ENV} is not set; this is the "
            "portal's scan child, scan from the portal instead",
            file=sys.stderr,
        )
        return 2
    try:
        config = get_config()
    except ConfigError as exc:
        print(f"whygraph.scan.child: invalid config: {exc}", file=sys.stderr)
        return 1
    if not args.codegraph_only and config.whygraph_db is None:
        print(
            "whygraph.scan.child: the config names no whygraph_db; "
            "a full scan needs one",
            file=sys.stderr,
        )
        return 2

    # A cancel is a SIGTERM to this process group; CodeGraph runs in its own
    # session, so kill it here before exiting (plan 65, section 4.3a).
    previous = signal.signal(signal.SIGTERM, _on_sigterm)
    try:
        sweep_scratch()
        return _run(args)
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_DFL if previous is None else previous)


def _run(args: argparse.Namespace) -> int:
    """Run the scan ``args`` name and log its outcome; return the exit status."""
    _log.info(
        "scan starting: mode=%s flags=%s",
        "codegraph-only"
        if args.codegraph_only
        else "github-only"
        if args.github_only
        else "full",
        " ".join(_flag_list(args)) or "(none)",
    )
    t0 = time.monotonic()
    if args.codegraph_only:
        status = _scan_codegraph_only()
    elif args.github_only:
        status = _scan_github_only()
    else:
        status = _scan(
            skip_analyze=args.skip_analyze,
            remote=args.remote,
            refresh_codegraph=args.refresh_codegraph,
            find_core=args.find_core,
            describe_core=args.describe_core,
            file_slices=not args.skip_file_slices,
        )
    _log.info(
        "scan finished: status=%s elapsed=%.1fs",
        "ok" if status == 0 else "failed",
        time.monotonic() - t0,
    )
    return status


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Parse the child's flags (``argparse`` exits ``2`` on an unknown one)."""
    parser = argparse.ArgumentParser(
        prog="python -m whygraph.scan.child",
        description="The WhyGraph portal's scan child.",
    )
    parser.add_argument("--skip-analyze", dest="skip_analyze", action="store_true")
    parser.add_argument("--find-core", dest="find_core", action="store_true")
    parser.add_argument("--describe-core", dest="describe_core", action="store_true")
    parser.add_argument(
        "--skip-file-slices", dest="skip_file_slices", action="store_true"
    )
    parser.add_argument("--no-remote", dest="remote", action="store_false")
    only = parser.add_mutually_exclusive_group()
    only.add_argument("--codegraph-only", dest="codegraph_only", action="store_true")
    only.add_argument("--github-only", dest="github_only", action="store_true")
    parser.add_argument(
        "--no-codegraph",
        dest="refresh_codegraph",
        action="store_false",
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args(argv)
    # argparse cannot put one flag in two exclusive groups: check by hand.
    only = "--codegraph-only" if args.codegraph_only else None
    if args.github_only:
        only = "--github-only"
    if args.describe_core and args.skip_analyze:
        parser.error("argument --describe-core: not allowed with --skip-analyze")
    if args.describe_core and only:
        parser.error(f"argument --describe-core: not allowed with {only}")
    if args.skip_file_slices and not args.describe_core:
        parser.error("argument --skip-file-slices: needs --describe-core")
    if args.find_core and only:
        parser.error(f"argument --find-core: not allowed with {only}")
    return args


def _flag_list(args: argparse.Namespace) -> list[str]:
    """The flags ``args`` was given, in a fixed order, for the start log line."""
    flags = []
    if args.skip_analyze:
        flags.append("--skip-analyze")
    if args.find_core:
        flags.append("--find-core")
    if args.describe_core:
        flags.append("--describe-core")
    if args.skip_file_slices:
        flags.append("--skip-file-slices")
    if not args.remote:
        flags.append("--no-remote")
    if args.codegraph_only:
        flags.append("--codegraph-only")
    if args.github_only:
        flags.append("--github-only")
    if not args.refresh_codegraph:
        flags.append("--no-codegraph")
    return flags


def _configure_logging() -> None:
    """Send the ``whygraph`` logger's ``INFO`` records to stderr, once.

    Idempotent: one marked :class:`logging.StreamHandler` at most. Nothing
    is attached to the root logger, so httpx and alembic ``INFO`` lines stay
    out of the run log. Called only from the ``__main__`` block, so
    in-process :func:`main` calls never add handlers.
    """
    from whygraph.core.logger import _FILE_FORMAT

    logger = logging.getLogger(_LOGGER_NAME)
    if not any(getattr(h, _HANDLER_FLAG, False) for h in logger.handlers):
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter(_FILE_FORMAT))
        handler.setLevel(logging.INFO)
        setattr(handler, _HANDLER_FLAG, True)
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


def _scan(
    *,
    skip_analyze: bool,
    remote: bool,
    refresh_codegraph: bool,
    find_core: bool = False,
    describe_core: bool = False,
    file_slices: bool = True,
) -> int:
    """Run the full, phased scan and emit its events; return the exit status."""
    from whygraph.analyze import LlmDescriptor
    from whygraph.core import get_config
    from whygraph.core.usage import use_usage_sink
    from whygraph.db import ensure_initialized
    from whygraph.services.git import Repository
    from whygraph.services.llm import LlmError

    from . import AnalyzeCrawler

    ensure_initialized()
    config = get_config()
    repository = Repository(
        Path.cwd(),
        origin_remote=config.scan_remote,
        default_branch=config.scan_default_branch,
    )
    github_client = (
        _select_github_client(config.scan_forge, repository) if remote else None
    )
    forge_repo = _forge_repo(repository)

    if skip_analyze:
        # Bypass the LlmDescriptor probe entirely so a broken `[analyze]`
        # config still allows a fast scan; descriptions backfill lazily.
        descriptor = None
        analyze_skip: str | None = "--skip-analyze"
    else:
        try:
            descriptor = LlmDescriptor.from_config(config)
            analyze_skip = None
        except LlmError as exc:
            descriptor = None
            analyze_skip = str(exc)

    # Which optional phases have work - decided up front so the phases are
    # numbered against the count of phases that actually run.
    run_pr_origins = github_client is not None
    run_core = _run_core(
        find_core=find_core, describe_core=describe_core, root=repository.root
    )
    run_analyze = descriptor is not None
    # Author resolution always runs: local-only, no network, no token, so it
    # is valid under --no-remote and for the auto-rescan git hooks.
    # The Plans phase always runs too: it reads HEAD's git objects only, and
    # its "disabled" / "no HEAD" exits are cheap.
    phase_total = 1 + int(run_pr_origins) + 1 + 1 + int(run_core) + int(run_analyze)
    phase_titles = [
        "Structural crawl",
        *(["PR-origin recovery"] if run_pr_origins else []),
        "Author identity",
        "Plans",
        *(["Core commits"] if run_core else []),
        *(["LLM descriptions"] if run_analyze else []),
    ]

    phase_timings: dict[str, float] = {}
    ran: list[Crawler] = []
    scan_t0 = time.monotonic()
    # The usage sink is bound before any crawler is built, because crawler
    # threads snapshot the context at construction: each LLM call becomes a
    # `usage` event the runner writes to the ledger.
    with JsonProgress() as progress, use_usage_sink(JsonUsageSink(progress)):
        progress.start_event(phase_total, phase_titles)

        # CodeGraph refresh - a background crawler. It writes .codegraph/
        # and has no data dependency on the WhyGraph DB, so it overlaps the
        # entire crawl (started before Phase 1, joined last). Best-effort:
        # failures land on .warning, not .error.
        codegraph_crawler = (
            CodeGraphCrawler(
                progress,
                project_root=repository.root,
                image=None,
                require_lock_dir=True,
                source=os.environ.get(SCAN_SOURCE_ENV),
            )
            if refresh_codegraph
            else None
        )
        # Recorded before the refresh starts: `codegraph init` creates the
        # file before it indexes, so a later check could see a half-built
        # index (plan 49 section 5.3 step 0).
        index_existed = index_file_exists(repository.root)
        # An index without the guard stamp (one that predates the guard, or
        # one an interrupted build left behind) is rebuilt from scratch by
        # the refresh, so it is as half-built as a missing one meanwhile.
        index_complete = (
            index_existed
            and not index_predates_guard(repository.root)
            and not index_unfinished(repository.root)
        )
        if codegraph_crawler is not None:
            codegraph_crawler.start()

        n = 0

        # Phase 1 - Structural crawl: git + GitHub, concurrent.
        n += 1
        progress.phase(n, "Structural crawl")
        t0 = time.monotonic()
        phase1: list[Crawler] = [
            GitCrawler(progress, repository=repository, forge_repo=forge_repo)
        ]
        if github_client is not None:
            phase1.append(GitHubCrawler(progress, client=github_client))
        ran += phase1
        for c in phase1:
            c.start()
        for c in phase1:
            c.join()
        phase_timings["Structural crawl"] = time.monotonic() - t0
        branch = asdict(repository.branch_status())

        # Phase 2 - PR-origin recovery: needs Phase 1's git + PR rows. Gated
        # on a resolved client, which is None under --no-remote.
        if run_pr_origins:
            n += 1
            progress.phase(n, "PR-origin recovery")
            t0 = time.monotonic()
            enricher = PROriginEnricher(
                progress,
                repository=repository,
                min_commits=config.analyze.pr_origin_min_commits,
                large_commit_file_count=config.analyze.large_commit_file_count,
                forge_repo=forge_repo,
            )
            ran.append(enricher)
            enricher.start()
            enricher.join()
            phase_timings["PR-origin recovery"] = time.monotonic() - t0

        # Phase 3 - Author identity: needs Phase 1's commits AND Phase 2's
        # PR-origin rows; an address can appear ONLY in on_default_branch=0
        # commits, so running before Phase 2 would miss that identity.
        n += 1
        progress.phase(n, "Author identity")
        t0 = time.monotonic()
        resolver = AuthorResolver(progress, repository=repository)
        ran.append(resolver)
        resolver.start()
        resolver.join()
        phase_timings["Author identity"] = time.monotonic() - t0

        # Phase 4 - Plans: index the committed plans at HEAD and link them to
        # the commits and PRs that Phases 1 and 2 stored (plan 61).
        n += 1
        progress.phase(n, "Plans")
        t0 = time.monotonic()
        plans = PlansCrawler(
            progress, repository=repository, plans_dir=config.plans.dir
        )
        ran.append(plans)
        plans.start()
        plans.join()
        phase_timings["Plans"] = time.monotonic() - t0

        # Phase 5 - Core commits: needs the commit rows and the code index.
        # With no complete index at scan start (a first scan, or an index
        # the refresh rebuilds), wait for the CodeGraph build first; the
        # core task has no total meanwhile, and its wall starts after the
        # wait. A complete index is read as is while it syncs.
        if run_core:
            n += 1
            progress.phase(n, "Core commits")
            t0 = time.monotonic()
            core = CoreCrawler(
                progress,
                repository=repository,
                large_commit_file_count=config.analyze.large_commit_file_count,
                wall_sec=None if describe_core else CORE_PHASE_WALL_SEC,
            )
            ran.append(core)
            if not index_complete and codegraph_crawler is not None:
                core.advance(0, description="waiting_index")
                codegraph_crawler.join()
            core.start()
            core.join()
            phase_timings["Core commits"] = time.monotonic() - t0

        # Phase 6 - LLM descriptions: the slow, token-heavy long pole, run
        # strictly last and alone. It describes commits reachable from the
        # current branch (reachability, not on_default_branch), so PR-origin
        # rows stay lazy because their objects are unreachable.
        if run_analyze:
            n += 1
            progress.phase(n, "LLM descriptions")
            t0 = time.monotonic()
            analyzer = AnalyzeCrawler(
                progress,
                repository=repository,
                descriptor=descriptor,
                max_workers=config.analyze.max_workers,
                large_commit_file_count=config.analyze.large_commit_file_count,
                core_only=describe_core,
                file_slices=file_slices,
            )
            ran.append(analyzer)
            analyzer.start()
            analyzer.join()
            phase_timings["LLM descriptions"] = time.monotonic() - t0

        if codegraph_crawler is not None:
            codegraph_crawler.join()
        _remove_old_ui_inventory(repository.root)
        full_check = checks_commit_fts(skip_analyze=skip_analyze, find_core=find_core)
        if full_check:
            repair_commit_fts()
        repair_discussion_index(full=full_check or _docs_need_full_check(phase1))

        crawlers = list(ran)
        if codegraph_crawler is not None:
            crawlers.append(codegraph_crawler)
        progress.flush()
        progress.emit(
            _result_event(
                crawlers=crawlers,
                phase_timings=phase_timings,
                total_elapsed=time.monotonic() - scan_t0,
                analyze_skip=analyze_skip,
                codegraph=_codegraph_summary(codegraph_crawler, repository.root),
                branch=branch,
            )
        )

    failed = [c for c in crawlers if c.error is not None]
    for c in failed:
        print(f"crawler {c.name!r} failed: {c.error}", file=sys.stderr)
    return 1 if failed else 0


def _run_core(*, find_core: bool, describe_core: bool, root: Path) -> bool:
    """Whether this scan runs the "Core commits" phase (plan 49 section 5.3).

    ``--describe-core`` always does. ``--find-core`` does until a pass
    completes, and again once when the last complete pass fell back because
    no index file existed and one exists now (section 5.1 rule 7).
    """
    if describe_core:
        return True
    if not find_core:
        return False
    from whygraph.db import get_session
    from whygraph.db.models import CoreState

    with get_session() as session:
        state = session.get(CoreState, 1)
        if state is None or state.completed_at is None:
            return True
        return state.fallback_reason == "no_index" and index_file_exists(root)


def _scan_codegraph_only() -> int:
    """Refresh the CodeGraph index and nothing else (``--codegraph-only``).

    Never opens or creates the WhyGraph DB. Unlike a full scan, a CodeGraph
    failure is the run's failure: exit ``1`` with the usual ``result`` event
    (``status: failed``).
    """
    from whygraph.core import _resolve_root
    from whygraph.core.usage import use_usage_sink

    root = _resolve_root()
    t0 = time.monotonic()
    with JsonProgress() as progress, use_usage_sink(JsonUsageSink(progress)):
        progress.start_event(1, ["Code index"])
        progress.phase(1, "CodeGraph")
        crawler = CodeGraphCrawler(
            progress,
            project_root=root,
            image=None,
            strict=True,
            require_lock_dir=True,
            source=os.environ.get(SCAN_SOURCE_ENV),
        )
        crawler.start()
        crawler.join()
        _remove_old_ui_inventory(root)

        elapsed = time.monotonic() - t0
        progress.flush()
        progress.emit(
            _result_event(
                crawlers=[crawler],
                phase_timings={"CodeGraph": elapsed},
                total_elapsed=elapsed,
                analyze_skip="--codegraph-only",
                codegraph=_codegraph_summary(crawler, root),
            )
        )
    if crawler.error is not None:
        print(f"crawler {crawler.name!r} failed: {crawler.error}", file=sys.stderr)
        return 1
    return 0


def _scan_github_only() -> int:
    """Crawl the forge and mirror the tags, nothing else (``--github-only``).

    The GitHub crawl (when ``[scan].forge`` resolves a client) and the tag
    mirror (:class:`~whygraph.scan.git_crawler.TagCrawler`) run
    concurrently: no commit walk, no PR-origin recovery, no author
    resolution, no CodeGraph refresh and no LLM. A crawler failure fails
    the run, as in a full scan.
    """
    from whygraph.core import get_config
    from whygraph.core.usage import use_usage_sink
    from whygraph.db import ensure_initialized
    from whygraph.services.git import Repository

    ensure_initialized()
    config = get_config()
    repository = Repository(
        Path.cwd(),
        origin_remote=config.scan_remote,
        default_branch=config.scan_default_branch,
    )
    github_client = _select_github_client(config.scan_forge, repository)
    t0 = time.monotonic()
    with JsonProgress() as progress, use_usage_sink(JsonUsageSink(progress)):
        progress.start_event(1, ["Forge crawl"])
        progress.phase(1, "Forge crawl")
        crawlers: list[Crawler] = [TagCrawler(progress, repository=repository)]
        if github_client is not None:
            crawlers.append(GitHubCrawler(progress, client=github_client))
        for c in crawlers:
            c.start()
        for c in crawlers:
            c.join()
        # After the crawlers have joined, whatever their result: a crawl that
        # failed can have left PR rows without their search rows.
        repair_discussion_index(full=_docs_need_full_check(crawlers))

        elapsed = time.monotonic() - t0
        progress.flush()
        progress.emit(
            _result_event(
                crawlers=crawlers,
                phase_timings={"Forge crawl": elapsed},
                total_elapsed=elapsed,
                analyze_skip="--github-only",
            )
        )
    failed = [c for c in crawlers if c.error is not None]
    for c in failed:
        print(f"crawler {c.name!r} failed: {c.error}", file=sys.stderr)
    return 1 if failed else 0


def checks_commit_fts(*, skip_analyze: bool, find_core: bool) -> bool:
    """Whether this scan ends with the ``commit_fts`` integrity check.

    The check reads every commit and holds the database's write lock while
    it runs, so the quick scans skip it: a run with ``--skip-analyze`` and
    without ``--find-core``. Those are the automatic runs of the runner's
    flag table (:func:`whygraph.portal.runner.scan_flags`): ``hook``, and
    also ``poll``, ``sync``, ``push`` and ``reconcile``, which the child
    cannot tell from a hook run by its flags. They can end many times an
    hour. A run that a person started (``manual``, ``describe``) and the
    first scan keep the check.

    Parameters
    ----------
    skip_analyze : bool
        The scan's ``--skip-analyze`` flag.
    find_core : bool
        The scan's ``--find-core`` flag.

    Returns
    -------
    bool
        ``True`` when :func:`repair_commit_fts` must run.
    """
    return not skip_analyze or find_core


def repair_commit_fts() -> None:
    """Check the ``commit_fts`` index and rebuild it when it is out of step.

    Runs the strong (``rank=1``) integrity check at the end of a scan that
    :func:`checks_commit_fts` names; on a failure it rebuilds the index and
    logs one warning. Skipped silently when the table does not exist. Never
    raises: the scan result must not change.
    """
    try:
        from sqlalchemy import text

        from whygraph.db import get_engine
        from whygraph.db.search_index import commit_fts_ok, rebuild_commit_fts

        with get_engine().begin() as conn:
            found = conn.execute(
                text("SELECT 1 FROM sqlite_master WHERE name = 'commit_fts'")
            ).first()
            if found is None or commit_fts_ok(conn):
                return
        with get_engine().begin() as conn:
            rebuild_commit_fts(conn)
        _log.warning("the commit_fts index was out of step; rebuilt it")
    except Exception as exc:  # noqa: BLE001 - the scan result must not change
        _log.warning("could not check the commit_fts index (%s)", exc)


def _docs_need_full_check(crawlers: list[Crawler]) -> bool:
    """Whether a GitHub crawl of this run failed, or could not write its docs."""
    return any(
        c.error is not None or getattr(c, "docs_failed", False)
        for c in crawlers
        if isinstance(c, GitHubCrawler)
    )


def repair_discussion_index(*, full: bool) -> None:
    """Check the discussion docs and their index; rebuild them when out of step.

    Runs at the end of every scan path that can write pull requests or
    issues, the ``--github-only`` run included. Skipped silently when
    ``discussion_doc`` does not exist. Never raises: the scan result must
    not change. It logs class names only, because a database error's text
    holds the statement and its parameters.

    Parameters
    ----------
    full : bool
        Also run the FTS integrity check, which reads every doc under the
        write lock. ``False`` for a quick run whose GitHub crawl ended
        well: then only the cheap check runs (the index exists, and every
        PR and issue has docs).
    """
    try:
        from sqlalchemy import text

        from whygraph.db import get_engine
        from whygraph.db.discussion_index import (
            discussion_index_ok,
            rebuild_discussion_docs,
        )

        with get_engine().begin() as conn:
            found = conn.execute(
                text(
                    "SELECT 1 FROM sqlite_master "
                    "WHERE type = 'table' AND name = 'discussion_doc'"
                )
            ).first()
            if found is None or discussion_index_ok(conn, full=full):
                return
        with get_engine().begin() as conn:
            rebuild_discussion_docs(conn)
        _log.warning("the discussion index was out of step; rebuilt it")
    except Exception as exc:  # noqa: BLE001 - the scan result must not change
        _log.warning("could not check the discussion index (%s)", type(exc).__name__)


def _remove_old_ui_inventory(root: Path) -> None:
    """Delete the ``.whygraph/ui-inventory.md`` that 2.11.0 and 2.11.1 wrote.

    The UI inventory was dropped (plan 66 decision 39), so no skill reads the
    file any more and a stale copy must not stay behind. A symlinked path is
    refused, and a file git tracks (in any letter case, since a repository can
    commit ``.WhyGraph/UI-Inventory.md`` on a case-insensitive disk) is left
    alone. Never raises. Remove this cleanup in a later release.
    """
    try:
        target = check_inside(root, _OLD_UI_INVENTORY)
        if target.is_symlink() or not target.is_file():
            return
        if Repository(root).index_paths(f":(top,icase){_OLD_UI_INVENTORY}"):
            return
        target.unlink()
        _log.info("removed the old %s", _OLD_UI_INVENTORY)
    except Exception as exc:  # noqa: BLE001 - the scan result must not change
        _log.warning("could not remove the old %s (%s)", _OLD_UI_INVENTORY, exc)


def _codegraph_summary(crawler: Crawler | None, root: Path) -> dict:
    """The ``codegraph`` block of the ``result`` event (the run's ``summary.codegraph``).

    ``{"status": "skipped"}`` when the step did not run;
    ``{"status": "failed", "error": ...}`` when it failed, including a
    non-strict failure the scan itself survives (its ``warning``);
    ``{"status": "ok", "files": n}`` otherwise, ``n`` being the indexed
    file count (``None`` when it cannot be read). The portal reads it to
    tell whether the index is current after the run.
    """
    if crawler is None:
        return {"status": "skipped"}
    error = (
        crawler.error
        if crawler.error is not None
        else getattr(crawler, "warning", None)
    )
    if error:
        return {
            "status": "failed",
            "error": str(error),
            "index_state": index_state(root),
        }
    return {
        "status": "ok",
        "files": _index_file_count(root),
        "index_state": index_state(root),
    }


def _index_file_count(root: Path) -> int | None:
    """``SELECT count(*) FROM files`` of ``root``'s CodeGraph index, read-only."""
    import sqlite3

    from whygraph.core.safe_paths import UnsafePathError, check_inside
    from whygraph.services.codegraph.paths import CODEGRAPH_DB_RELPATH

    try:
        db = check_inside(root, CODEGRAPH_DB_RELPATH)
        if not db.is_file():
            return None
        with contextlib.closing(
            sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        ) as conn:
            return int(conn.execute("SELECT count(*) FROM files").fetchone()[0])
    except (UnsafePathError, OSError, sqlite3.Error, TypeError, ValueError):
        return None


def _result_event(
    *,
    crawlers: list[Crawler],
    phase_timings: dict[str, float],
    total_elapsed: float,
    analyze_skip: str | None,
    codegraph: dict | None = None,
    branch: dict | None = None,
) -> dict:
    """Build the closing ``result`` event.

    Overall status, elapsed time, per-phase timings and one entry per
    crawler (status, summary, error / warning), plus the CodeGraph step's
    outcome (:func:`_codegraph_summary`) and, for a full scan, the
    checkout's ``branch`` status (plan 64).
    """
    entries = []
    for c in crawlers:
        entry: dict = {
            "name": c.name,
            "status": "failed" if c.error is not None else "ok",
            "summary": c.summary,
        }
        if c.error is not None:
            entry["error"] = str(c.error)
        warning = getattr(c, "warning", None)
        if warning:
            entry["warning"] = warning
        entries.append(entry)
    event: dict = {
        "type": "result",
        "status": "failed" if any(c.error is not None for c in crawlers) else "ok",
        "elapsed_sec": round(total_elapsed, 3),
        "phase_timings": {k: round(v, 3) for k, v in phase_timings.items()},
        "crawlers": entries,
        "analyze_skipped": analyze_skip,
        "codegraph": codegraph if codegraph is not None else {"status": "skipped"},
    }
    if branch is not None:
        event["branch"] = branch
    return event


def _select_github_client(provider: str, repository: Repository) -> GitHubClient | None:
    """Resolve the GitHub client for the configured ``[scan].forge``.

    Returns ``None`` when ``provider`` is ``"off"`` (remote crawling
    disabled). For ``"github"`` and ``"auto"`` it delegates to
    :meth:`GitHubClient.for_repository`, which inspects the repository's
    remote URL and returns ``None`` if it is not a GitHub remote - so a
    misconfigured ``"github"`` or a non-GitHub ``"auto"`` both degrade to
    "no crawl" rather than erroring.

    Parameters
    ----------
    provider : str
        The validated ``[scan].forge`` value (``"off"`` / ``"github"``
        / ``"auto"``).
    repository : Repository
        The repository whose remote URL is inspected.

    Returns
    -------
    GitHubClient or None
        A configured client, or ``None`` when crawling is off or the
        remote is not a recognized GitHub URL.
    """
    if provider == "off":
        return None
    from whygraph.services.github import GitHubClient

    return GitHubClient.for_repository(repository)


def _forge_repo(repository: Repository) -> tuple[str, str] | None:
    """The GitHub ``(owner, name)`` of the remote URL, for commit mention URLs.

    Independent of ``[scan].forge`` and ``--no-remote``: it only parses the
    URL, with no network. ``None`` for no GitHub remote; never raises.
    """
    from whygraph.services.github import GitHubClient

    try:
        client = GitHubClient.for_repository(repository)
    except Exception as exc:  # noqa: BLE001 - the scan must not fail for this
        _log.warning("could not read the remote URL (%s)", type(exc).__name__)
        return None
    return (client.owner, client.name) if client else None


if __name__ == "__main__":
    _configure_logging()
    sys.exit(main())
