"""Which commits and file slices a user-run describe would cover (no LLM).

The selection mirrors what
:class:`~whygraph.scan.analyze_crawler.AnalyzeCrawler` would describe, plus
the scopes that replace existing descriptions. Nothing here calls a model.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from sqlmodel import Session, col, func, select

from whygraph.db.models.commit import Commit as CommitRow
from whygraph.db.models.commit_file_change import CommitFileChange
from whygraph.db.models.core import CoreBulkPair, CoreCommit, CoreState
from whygraph.services.git import Repository

from .backfill import bulk_commit_stub
from .diff_split import split_into_chunks
from .exceptions import AnalyzeError
from .llm_descriptor import _TRUNCATION_MARKER

CHARS_PER_FILE = 900
"""Diff characters per touched file beyond its changed lines: the ``diff --git``,
``index`` and ``---`` / ``+++`` headers, hunk headers and context lines."""

CHARS_PER_LINE = 40
"""Diff characters per changed line (content plus the ``+`` / ``-``)."""

Scope = Literal["core", "missing", "all", "model"]


class CoreNotReady(AnalyzeError):
    """The ``core`` scope was asked for before a core pass completed."""


@dataclass(frozen=True)
class WorkItem:
    """One commit, or one file of a commit, to describe.

    Attributes
    ----------
    sha : str
        The commit.
    path : str or None
        The file of a file slice; ``None`` for the whole commit.
    size : int
        Estimated diff characters, from the stored stats.
    label : str or None
        The model label of the description the item would replace.
    """

    sha: str
    path: str | None
    size: int
    label: str | None


@dataclass(frozen=True)
class BulkCommit:
    """A commit over the file limit that still needs its stub.

    Attributes
    ----------
    sha : str
        The commit.
    files_changed : int
        Its file count (of the first-parent diff for a merge).
    """

    sha: str
    files_changed: int


@dataclass(frozen=True)
class Work:
    """What :func:`list_work` selected.

    Attributes
    ----------
    items : tuple of WorkItem
        Newest commit first; a commit's own item precedes its file slices.
    skipped : dict
        Commit counts ``bulk`` (over the file limit), ``empty`` (no diff)
        and ``unreachable`` (not in :attr:`Repository.commits`).
    stubs : tuple of BulkCommit
        The ``bulk`` commits whose description is still ``NULL``.
    """

    items: tuple[WorkItem, ...]
    skipped: dict[str, int]
    stubs: tuple[BulkCommit, ...]


@dataclass(frozen=True)
class LabelCount:
    """How many rows one model label described.

    Attributes
    ----------
    label : str
        ``<provider>:<model>``.
    commits : int
        Commit descriptions.
    files : int
        File descriptions.
    """

    label: str
    commits: int
    files: int


def list_work(
    session: Session,
    repository: Repository,
    *,
    scope: Scope,
    large_commit_file_count: int,
    label: str | None = None,
    limit: int | None = None,
) -> Work:
    """Select what one describe run covers.

    Parameters
    ----------
    session : Session
        A session on the project's WhyGraph DB.
    repository : Repository
        The project's repository: reachability, and the sizes of merges.
    scope : {"core", "missing", "all", "model"}
        ``core``: the undescribed core commits and core file slices.
        ``missing``: every undescribed commit and core file slice. ``all``:
        ``missing`` plus every commit and file a model described. ``model``:
        the commits and files described by ``label``.
    large_commit_file_count : int
        ``[analyze].large_commit_file_count``.
    label : str, optional
        The model label of the ``model`` scope.
    limit : int, optional
        Keep only the newest ``limit`` items.

    Returns
    -------
    Work
        The items, the skip counts and the bulk commits to stub.

    Raises
    ------
    CoreNotReady
        ``scope="core"`` without a completed core pass.
    ValueError
        An unknown scope, or ``model`` without a label.
    whygraph.services.git.GitError
        If git cannot list the commits or size a merge.
    """
    if scope not in ("core", "missing", "all", "model"):
        raise ValueError(f"unknown scope: {scope!r}")
    if scope == "model" and not label:
        raise ValueError("the model scope needs a label")
    state = session.get(CoreState, 1)
    core_ready = state is not None and state.completed_at is not None
    if scope == "core" and not core_ready:
        raise CoreNotReady("no completed core pass")

    core_shas: set[str] = set()
    if scope == "core":
        core_shas = set(session.exec(select(CoreCommit.sha)).all())
    wanted: dict[str, tuple] = {}
    for row in session.exec(
        select(
            CommitRow.sha,
            CommitRow.parent_shas,
            CommitRow.files_changed,
            CommitRow.insertions,
            CommitRow.deletions,
            col(CommitRow.llm_description).is_(None),
            CommitRow.llm_description_model,
        )
    ).all():
        sha, *_, empty, model = row
        if scope == "model":
            selected = model == label
        elif scope == "core":
            selected = bool(empty) and sha in core_shas
        else:
            selected = bool(empty) or (scope == "all" and model is not None)
        if selected:
            wanted[sha] = tuple(row)

    slices = _slices(session, scope, label, core_ready)
    order = {c.sha: n for n, c in enumerate(repository.commits)}
    unreachable = (wanted.keys() | slices.keys()) - order.keys()

    merges = [
        sha for sha, row in wanted.items() if sha in order and len(row[1].split()) > 1
    ]
    merge_files = repository.first_parent_file_counts(merges) if merges else {}
    small = [
        sha for sha in merges if 0 < merge_files.get(sha, 0) <= large_commit_file_count
    ]
    merge_lines = repository.first_parent_numstat(small) if small else {}

    items: list[WorkItem] = []
    stubs: list[BulkCommit] = []
    bulk = empty_diffs = 0
    for sha in sorted((wanted.keys() | slices.keys()) - unreachable, key=order.get):
        if sha in wanted:
            _, parents, files, added, deleted, empty, model = wanted[sha]
            lines = added + deleted
            if len(parents.split()) > 1:
                files = merge_files.get(sha, 0)
                lines = sum(merge_lines.get(sha, ()))
            if files > large_commit_file_count:
                bulk += 1
                if empty:
                    stubs.append(BulkCommit(sha, files))
            elif not files:
                empty_diffs += 1
            else:
                size = files * CHARS_PER_FILE + lines * CHARS_PER_LINE
                items.append(WorkItem(sha, None, size, model))
        for path, (lines, model) in sorted(slices.get(sha, {}).items()):
            size = CHARS_PER_FILE + lines * CHARS_PER_LINE
            items.append(WorkItem(sha, path, size, model))

    return Work(
        items=tuple(items if limit is None else items[:limit]),
        skipped={
            "bulk": bulk,
            "empty": empty_diffs,
            "unreachable": len(unreachable),
        },
        stubs=tuple(stubs),
    )


def _slices(
    session: Session, scope: str, label: str | None, core_ready: bool
) -> dict[str, dict[str, tuple[int, str | None]]]:
    """The file slices of a scope: ``{sha: {path: (changed lines, label)}}``."""
    columns = (
        CommitFileChange.commit_sha,
        CommitFileChange.path,
        CommitFileChange.lines_added + CommitFileChange.lines_deleted,
        CommitFileChange.llm_description_model,
    )
    rows: list = []
    if scope != "model" and core_ready:
        rows += session.exec(
            select(*columns)
            .join(
                CoreBulkPair,
                (CoreBulkPair.sha == CommitFileChange.commit_sha)  # type: ignore[arg-type]
                & (CoreBulkPair.path == CommitFileChange.path),  # type: ignore[arg-type]
            )
            .where(col(CommitFileChange.llm_description).is_(None))
        ).all()
    if scope == "all":
        rows += session.exec(
            select(*columns).where(
                col(CommitFileChange.llm_description_model).is_not(None)
            )
        ).all()
    elif scope == "model":
        rows += session.exec(
            select(*columns).where(col(CommitFileChange.llm_description_model) == label)
        ).all()
    found: dict[str, dict[str, tuple[int, str | None]]] = {}
    for sha, path, lines, model in rows:
        found.setdefault(sha, {})[path] = (lines, model)
    return found


def label_counts(session: Session) -> list[LabelCount]:
    """The model labels in use, with how many rows each described.

    Parameters
    ----------
    session : Session
        A session on the project's WhyGraph DB.

    Returns
    -------
    list of LabelCount
        One per label, sorted by label.
    """
    counts: list[dict[str, int]] = []
    for table in (CommitRow, CommitFileChange):
        column = col(table.llm_description_model)
        counts.append(
            dict(
                session.exec(
                    select(column, func.count())
                    .where(column.is_not(None))
                    .group_by(column)
                ).all()
            )
        )
    commits, files = counts
    return [
        LabelCount(label, commits.get(label, 0), files.get(label, 0))
        for label in sorted(commits.keys() | files.keys())
    ]


def write_bulk_stubs(session: Session, stubs: Sequence[BulkCommit]) -> int:
    """Write the bulk-commit stub where a description is still ``NULL``.

    The model label stays ``NULL``. Runs in the caller's session and never
    commits.

    Parameters
    ----------
    session : Session
        A session on the project's WhyGraph DB.
    stubs : sequence of BulkCommit
        :attr:`Work.stubs`.

    Returns
    -------
    int
        Rows written.
    """
    connection = session.connection()
    return sum(
        connection.exec_driver_sql(
            'UPDATE "commit" SET llm_description = ? '
            "WHERE sha = ? AND llm_description IS NULL",
            (bulk_commit_stub(stub.files_changed), stub.sha),
        ).rowcount
        for stub in stubs
    )


def item_chunks(
    repository: Repository, sha: str, path: str | None, max_diff_chars: int
) -> tuple[list[str], bool]:
    """The diff of one item, split and truncated as the descriptor would send it.

    Parameters
    ----------
    repository : Repository
        The project's repository.
    sha : str
        The commit.
    path : str or None
        Limit the diff to this path, taken literally.
    max_diff_chars : int
        ``[analyze].max_diff_chars``.

    Returns
    -------
    tuple of (list of str, bool)
        The chunks (none for an empty diff), and whether any was truncated.

    Raises
    ------
    whygraph.services.git.GitError
        If git cannot read the commit or its diff.
    """
    pathspec = None if path is None else f":(literal){path}"
    diff = repository.diff(repository.commit_metadata(sha), pathspec=pathspec)
    if not diff.strip():
        return [], False
    chunks = (
        [diff]
        if len(diff) <= max_diff_chars
        else split_into_chunks(diff, max_diff_chars)
    )
    truncated = False
    for index, chunk in enumerate(chunks):
        omitted = len(chunk) - max_diff_chars
        if omitted > 0:
            truncated = True
            chunks[index] = chunk[:max_diff_chars] + _TRUNCATION_MARKER.format(
                omitted=omitted
            )
    return chunks, truncated


__all__ = [
    "CHARS_PER_FILE",
    "CHARS_PER_LINE",
    "BulkCommit",
    "CoreNotReady",
    "LabelCount",
    "Scope",
    "Work",
    "WorkItem",
    "item_chunks",
    "label_counts",
    "list_work",
    "write_bulk_stubs",
]
