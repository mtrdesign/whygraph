"""The routes of ``/wg-describe``: ``/api/projects/{slug}/describe``.

The user's own Claude Code session writes the commit descriptions. The portal
selects the work, hands out the diffs and stores the answers; it calls no
model. The only client is the skill's ``describe_tool.py``.

Mounted by :mod:`whygraph.portal.app` with ``require_local`` first (so
production answers ``404``) and ``project_db_access(PROJECT_CONFIGURE)``
behind it, which refuses a linked project. Every route also answers
``409 beta_off`` unless ``wg-describe`` is in the project's
``[agents].beta_skills``, so a repository that ships its own copy of the skill
gets nothing.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import subprocess
from collections.abc import Callable
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, select

from whygraph.analyze.backfill import DescriptionImport
from whygraph.analyze.describe_work import (
    CoreNotReady,
    item_chunks,
    label_counts,
    list_work,
    write_bulk_stubs,
)
from whygraph.core.import_checks import ImportFormatError, clean_text
from whygraph.core.safe_paths import UnsafePathError
from whygraph.db.engine import get_session as project_session
from whygraph.db.models import Commit, CommitFileChange
from whygraph.mcp.errors import WhyGraphError
from whygraph.mcp.notes import refuse_secret_text
from whygraph.services.git import GitError, Repository

from .agent_hook_routes import _read_capped
from .audit import audit
from .authz import OrgAccess
from .deps import (
    ApiError,
    BoundProject,
    PortalState,
    Principal,
    bound_project,
    current_org,
    current_user,
    portal_state,
    unsafe_path_error,
)
from .estimate import selection_tokens
from .transfer_import import _write_batch, backup_project_db
from .transfer_routes import _claimed

_log = logging.getLogger(__name__)

BETA_SKILL = "wg-describe"
"""The ``[agents].beta_skills`` name that opens these routes."""

BACKUP_PREFIX = "whygraph-describe."
"""Name prefix of the backup of a replacing run; its own backup slots."""

ESTIMATE_MODELS = {
    "sonnet": "claude-sonnet-5-5",
    "opus": "claude-opus-4-7",
}
"""The skill's model names as ids of the estimate's measured profiles."""

RESULTS_MAX_BYTES = 8 * 1024 * 1024
"""Largest ``/results`` body (``413`` above it)."""

RESULTS_MAX_ITEMS = 200
"""Most items of one ``/results`` request."""

TEXT_MAX_CHARS = 64_000
"""Longest description, as an imported one."""

PATH_MAX_CHARS = 4_096
"""Longest path of a file slice."""

_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


class WorkBody(BaseModel):
    """``POST /work``."""

    model_config = ConfigDict(extra="forbid")

    scope: Literal["core", "missing", "all", "model"]
    label: str | None = Field(default=None, min_length=1, max_length=200)
    limit: int | None = Field(default=None, ge=1)
    model: Literal["sonnet", "opus"]
    begin: bool

    @model_validator(mode="after")
    def _label_goes_with_model_scope(self) -> "WorkBody":
        if (self.scope == "model") != (self.label is not None):
            raise ValueError("label goes with the model scope, and only with it")
        return self


class ResultsBody(BaseModel):
    """``POST /results``; each item is checked on its own."""

    model_config = ConfigDict(extra="forbid")

    model: Literal["claude-code:sonnet", "claude-code:opus"]
    replace: bool
    items: list[Any] = Field(min_length=1, max_length=RESULTS_MAX_ITEMS)


def _require_beta(request: Request) -> None:
    """``409 beta_off`` unless the project switched ``wg-describe`` on."""
    if BETA_SKILL not in bound_project(request).ctx.config.agents.beta_skills:
        raise ApiError(
            409,
            "Describe commits with Claude Code is off for this project",
            code="beta_off",
        )


describe_router = APIRouter(
    prefix="/api/projects/{slug}/describe", dependencies=[Depends(_require_beta)]
)
"""The three routes; the mount supplies ``require_local`` and the project."""


def _busy(message: str) -> ApiError:
    return ApiError(409, message, code="busy")


def _write(write: Callable[[Session], None]) -> None:
    """One ``BEGIN IMMEDIATE`` transaction; ``409 busy`` when the DB stays locked."""
    try:
        _write_batch(write, dry_run=False)
    except OperationalError as exc:
        if "locked" not in str(exc.orig):
            raise
        raise _busy("the project database is busy; try again shortly") from exc


def _audit(
    event: str,
    request: Request,
    access: OrgAccess,
    project: BoundProject,
    principal: Principal,
    **fields: Any,
) -> None:
    """One audit event: ids and counts only, never a text or a path."""
    audit(
        event,
        request,
        uid=principal.uid,
        org_id=project.org_id,
        org=access.org_slug,
        project=project.slug,
        **fields,
    )


def _backup(state: PortalState, project: BoundProject) -> dict:
    """Back the project DB up before a replacing run; say whether it worked."""
    try:
        result = backup_project_db(
            project.db_path, state.data_dir, prefix=BACKUP_PREFIX
        )
    except UnsafePathError as exc:
        raise unsafe_path_error(exc) from None
    except (OSError, sqlite3.Error):
        _log.warning("describe: the backup failed", exc_info=True)
        return {"written": False, "reason": "write_failed"}
    reason = "low_disk" if result.skipped_low_disk else None
    return {"written": result.written, "reason": reason}


@describe_router.post("/work")
def work(
    body: WorkBody,
    request: Request,
    access: OrgAccess = Depends(current_org),
    principal: Principal = Depends(current_user),
) -> dict:
    """What a run would describe; ``begin`` also prepares it.

    With ``begin`` the stubs of the commits over the file limit are written
    and, for a scope that replaces texts (``all``, ``model``), the project
    database is backed up first.

    Returns
    -------
    dict
        ``items`` (``{sha, path, size, label}``), ``labels`` (``{label,
        commits, files}``), ``skipped`` (``{bulk, empty, unreachable}``),
        ``estimate`` (``{input, output}`` tokens) and ``backup``
        (``{written, reason}``; ``null`` unless a replacing run begins).

    Raises
    ------
    ApiError
        ``409 core_not_ready`` for ``core`` without a core pass; ``409
        busy`` for ``begin`` while a scan is queued or running; ``422
        diff_failed`` when git cannot list the commits.
    """
    project = bound_project(request)
    state = portal_state(request)
    analyze = project.ctx.config.analyze
    try:
        repository = Repository(project.root)
        with project_session() as session:
            found = list_work(
                session,
                repository,
                scope=body.scope,
                label=body.label,
                limit=body.limit,
                large_commit_file_count=analyze.large_commit_file_count,
            )
            labels = [
                {"label": row.label, "commits": row.commits, "files": row.files}
                for row in label_counts(session)
            ]
        tokens = selection_tokens(
            project.root,
            shas=[item.sha for item in found.items if item.path is None],
            pairs=[(item.sha, item.path) for item in found.items if item.path],
            max_diff_chars=analyze.max_diff_chars,
            large_commit_file_count=analyze.large_commit_file_count,
            model=ESTIMATE_MODELS[body.model],
        )
    except CoreNotReady as exc:
        raise ApiError(
            409,
            "run Describe core first: there is no core analysis",
            code="core_not_ready",
        ) from exc
    except (GitError, subprocess.TimeoutExpired, UnicodeDecodeError) as exc:
        raise ApiError(
            422, "git could not read the repository", code="diff_failed"
        ) from exc

    backup = None
    if body.begin:
        with _claimed(state, project.id):
            if state.runner.is_busy(project.id):
                raise _busy("a scan or sync is queued or running for this project")
            if body.scope in ("all", "model"):
                backup = _backup(state, project)
            stubbed = [0]

            def write(session: Session) -> None:
                stubbed[0] = write_bulk_stubs(session, found.stubs)

            _write(write)
        files = sum(1 for item in found.items if item.path)
        _audit(
            "describe_run_started",
            request,
            access,
            project,
            principal,
            scope=body.scope,
            model=body.model,
            commits=len(found.items) - files,
            files=files,
            stubs=stubbed[0],
        )
    return {
        "items": [
            {"sha": i.sha, "path": i.path, "size": i.size, "label": i.label}
            for i in found.items
        ],
        "labels": labels,
        "skipped": found.skipped,
        "estimate": {"input": tokens.input_tokens, "output": tokens.output_tokens},
        "backup": backup,
    }


@describe_router.get("/diff")
def diff(sha: str, request: Request, path: str | None = None) -> dict:
    """The diff of one commit or file slice, split as the API path splits it.

    Returns
    -------
    dict
        ``chunks`` (none for an empty diff) and ``truncated``.

    Raises
    ------
    ApiError
        ``404`` for anything but the full SHA of a scanned commit, or a
        path the commit did not change; ``422`` when git cannot read it.
        Both have the code ``diff_failed``, which no other ``404`` has: the
        tool gives up the item on it, and stops the run on any other.
    """
    project = bound_project(request)
    if not _SHA.fullmatch(sha):
        raise ApiError(404, "not found", code="diff_failed")
    with project_session() as session:
        known = session.get(Commit, sha) is not None
        if known and path is not None:
            known = (
                session.exec(
                    select(CommitFileChange.id).where(
                        CommitFileChange.commit_sha == sha,
                        CommitFileChange.path == path,
                    )
                ).first()
                is not None
            )
    if not known:
        raise ApiError(404, "not found", code="diff_failed")
    try:
        chunks, truncated = item_chunks(
            Repository(project.root),
            sha,
            path,
            project.ctx.config.analyze.max_diff_chars,
        )
    except (GitError, subprocess.TimeoutExpired, UnicodeDecodeError) as exc:
        raise ApiError(422, "git could not read this diff", code="diff_failed") from exc
    return {"chunks": chunks, "truncated": truncated}


async def _results_body(request: Request) -> ResultsBody:
    """The capped, parsed ``/results`` body."""
    raw = await _read_capped(request, RESULTS_MAX_BYTES)
    try:
        return ResultsBody.model_validate(json.loads(raw))
    except (ValueError, RecursionError, ValidationError) as exc:
        # Never echo the body: it holds the descriptions.
        raise ApiError(
            422, "the request body is not valid", code="bad_request"
        ) from exc


def _echo(value: object) -> str | None:
    """A rejected item's ``sha`` / ``path`` as it can go back into JSON."""
    if not isinstance(value, str):
        return None
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return value


def _checked_item(item: object) -> tuple[str, str | None, str] | str:
    """``(sha, path, text)``, or the reason code that refuses the item."""
    if not isinstance(item, dict):
        return "bad_item"
    sha, path, text = item.get("sha"), item.get("path"), item.get("text")
    if not isinstance(sha, str) or not _SHA.fullmatch(sha):
        return "bad_sha"
    if path is not None:
        try:
            if (
                not path
                or clean_text(path, multiline=False, max_chars=PATH_MAX_CHARS) is None
            ):
                return "bad_path"
        except ImportFormatError:
            return "bad_path"
    if not isinstance(text, str):
        return "bad_item"
    cleaned = clean_text(text, multiline=True, max_chars=TEXT_MAX_CHARS)
    if cleaned is None:
        return "too_long"
    if not cleaned.strip():
        return "empty"
    try:
        refuse_secret_text(cleaned)
    except WhyGraphError:
        return "secret_like"
    return sha, path, cleaned


@describe_router.post("/results")
def results(
    request: Request,
    body: ResultsBody = Depends(_results_body),
    access: OrgAccess = Depends(current_org),
    principal: Principal = Depends(current_user),
) -> dict:
    """Store the descriptions a run wrote.

    A bad item is listed in ``rejected`` and never fails the others. Without
    ``replace`` only an empty description is filled.

    Returns
    -------
    dict
        ``filled``, ``replaced``, ``kept_target``, ``missing_commit`` and
        ``rejected`` (``{sha, path, reason}``).

    Raises
    ------
    ApiError
        ``409 busy`` while a describing scan is queued or running or the
        database stays locked; ``413 body_too_large``; ``422 bad_request``.
    """
    project = bound_project(request)
    state = portal_state(request)
    commits: list[tuple[str, str, str]] = []
    files: list[tuple[str, str, str, str]] = []
    rejected: list[dict] = []
    seen: set[tuple[str, str | None]] = set()
    for item in body.items:
        checked = _checked_item(item)
        if not isinstance(checked, str) and checked[:2] in seen:
            checked = "duplicate"
        if isinstance(checked, str):
            source = item if isinstance(item, dict) else {}
            rejected.append(
                {
                    "sha": _echo(source.get("sha")),
                    "path": _echo(source.get("path")),
                    "reason": checked,
                }
            )
            continue
        sha, path, text = checked
        seen.add((sha, path))
        if path is None:
            commits.append((sha, text, body.model))
        else:
            files.append((sha, path, text, body.model))

    job = DescriptionImport((lambda _: True) if body.replace else None)

    def write(session: Session) -> None:
        job.fill_commits(session, commits)
        job.fill_files(session, files)

    with _claimed(state, project.id):
        if state.runner.is_describing(project.id):
            raise _busy("a scan that describes commits is queued or running")
        _write(write)
    counts = {
        "filled": job.result.filled,
        "replaced": job.result.replaced,
        "kept_target": job.result.kept_target,
        "missing_commit": job.result.missing_commit,
    }
    _audit(
        "descriptions_posted",
        request,
        access,
        project,
        principal,
        rejected=len(rejected),
        **counts,
    )
    return {**counts, "rejected": rejected}


__all__ = ["BACKUP_PREFIX", "describe_router"]
