"""Tests for :mod:`whygraph.analyze.backfill`.

Same on-disk-repo + isolated-DB pattern as
``test_scan_analyze_crawler.py`` — exercises the lazy backfill helper
that ``whygraph_evidence_for`` and ``whygraph_rationale_brief`` rely on
when a commit's ``llm_description`` is ``NULL``.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from threading import Lock
from typing import Iterator

import pytest
from sqlmodel import select

from whygraph import core
from whygraph.analyze import (
    AnalyzeError,
    Description,
    backfill,
    backfill_commit_description,
    backfill_file_description,
)
from whygraph.analyze.backfill import (
    CLAUDE_CODE_PREFIX,
    count_claude_descriptions,
    import_descriptions,
    remove_claude_descriptions,
)
from whygraph.core.config import Config
from whygraph.db import engine as db_engine
from whygraph.db import ensure_initialized, get_session
from whygraph.db.models.commit import Commit as CommitRow
from whygraph.db.models.commit_file_change import CommitFileChange
from whygraph.services.git import Repository
from whygraph.services.git.commits import Commits


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


def _make_repo(root: Path) -> Path:
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test User")
    _git(root, "config", "commit.gpgsign", "false")

    (root / "a.txt").write_text("hello\n")
    _git(root, "add", "a.txt")
    _git(root, "commit", "-q", "-m", "first")

    (root / "b.txt").write_text("world\n")
    _git(root, "add", "b.txt")
    _git(root, "commit", "-q", "-m", "second")

    return root


@pytest.fixture
def repo_path(tmp_path: Path) -> Path:
    """A temp git repo with two commits."""
    return _make_repo(tmp_path)


@pytest.fixture
def isolated_db(repo_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Per-test SQLite DB, migrated, with the WhyGraph config rebound."""
    db_path = repo_path / ".whygraph" / "whygraph.db"
    monkeypatch.setattr(core, "_config", Config(whygraph_db=db_path))
    db_engine._reset_engine()
    ensure_initialized()
    try:
        yield db_path
    finally:
        db_engine._reset_engine()
        core._reset_config()


class _StubDescriptor:
    """Records every diff it is handed; configurable failure substring."""

    def __init__(self, *, fail_on: str | None = None) -> None:
        self._fail_on = fail_on
        self._lock = Lock()
        self.seen: list[str] = []

    def describe(self, diff: str, *, subject: str | None = None) -> Description:
        with self._lock:
            self.seen.append(diff)
        if self._fail_on is not None and self._fail_on in diff:
            raise AnalyzeError("stub failure")
        return Description(
            text="DESCRIPTION",
            model="stub-model",
            provider="stub-provider",
            input_tokens=1,
            output_tokens=2,
        )


def _insert(commits: list, *, described: tuple[str, ...] = ()) -> None:
    """Insert one ``CommitRow`` per commit; SHAs in ``described`` start non-NULL."""
    with get_session() as session:
        for c in commits:
            session.add(
                CommitRow(
                    sha=c.sha,
                    parent_shas=" ".join(c.parent_shas),
                    author_name="Test User",
                    author_email="test@example.com",
                    authored_at="2026-01-01T00:00:00+00:00",
                    committed_at="2026-01-01T00:00:00+00:00",
                    subject=c.subject,
                    body="",
                    files_changed=0,
                    insertions=0,
                    deletions=0,
                    scanned_at="2026-01-01T00:00:00+00:00",
                    llm_description=("PRE-EXISTING" if c.sha in described else None),
                )
            )
    db_engine._reset_engine()


def _insert_file_change(commit_sha: str, path: str) -> None:
    """Insert a minimal ``commit_file_change`` row for ``(commit_sha, path)``."""
    with get_session() as session:
        session.add(
            CommitFileChange(
                commit_sha=commit_sha,
                path=path,
                change_type="A",
            )
        )
    db_engine._reset_engine()


def _file_change_desc(commit_sha: str, path: str) -> tuple[str | None, str | None]:
    with get_session() as session:
        row = session.exec(
            select(CommitFileChange)
            .where(CommitFileChange.commit_sha == commit_sha)
            .where(CommitFileChange.path == path)
        ).first()
        assert row is not None
        return row.llm_description, row.llm_description_model


def _load_detached(sha: str) -> CommitRow:
    """Load a CommitRow and detach it (mirrors the MCP read path)."""
    with get_session() as session:
        row = session.get(CommitRow, sha)
        assert row is not None
        session.expunge(row)
    return row


def _persisted(sha: str) -> tuple[str | None, str | None]:
    with get_session() as session:
        row = session.get(CommitRow, sha)
        assert row is not None
        return row.llm_description, row.llm_description_model


def test_backfill_persists_and_mutates_in_place(
    isolated_db: Path, repo_path: Path
) -> None:
    commits = list(Commits(repo_path, "main"))
    _insert(commits)

    detached = _load_detached(commits[0].sha)
    descriptor = _StubDescriptor()

    did_backfill = backfill_commit_description(
        detached, repository=Repository(repo_path), descriptor=descriptor
    )

    assert did_backfill is True
    # In-place mutation so the caller's already-detached row reads the new text.
    assert detached.llm_description == "DESCRIPTION"
    assert detached.llm_description_model == "stub-provider:stub-model"
    # Persisted to the DB for the next call.
    assert _persisted(commits[0].sha) == ("DESCRIPTION", "stub-provider:stub-model")
    assert len(descriptor.seen) == 1


def test_backfill_noop_when_already_described(
    isolated_db: Path, repo_path: Path
) -> None:
    commits = list(Commits(repo_path, "main"))
    already = commits[0].sha
    _insert(commits, described=(already,))

    detached = _load_detached(already)
    descriptor = _StubDescriptor()

    did_backfill = backfill_commit_description(
        detached, repository=Repository(repo_path), descriptor=descriptor
    )

    assert did_backfill is False
    # Pre-existing value untouched, descriptor never invoked.
    assert detached.llm_description == "PRE-EXISTING"
    assert _persisted(already) == ("PRE-EXISTING", None)
    assert descriptor.seen == []


def test_backfill_noop_on_empty_diff(isolated_db: Path, repo_path: Path) -> None:
    _git(repo_path, "commit", "-q", "--allow-empty", "-m", "empty")
    commits = list(Commits(repo_path, "main"))
    empty_sha = commits[0].sha  # newest = the empty commit
    _insert(commits)

    detached = _load_detached(empty_sha)
    descriptor = _StubDescriptor()

    did_backfill = backfill_commit_description(
        detached, repository=Repository(repo_path), descriptor=descriptor
    )

    assert did_backfill is False
    assert detached.llm_description is None
    assert _persisted(empty_sha) == (None, None)
    # Empty diff is rejected before the descriptor is called.
    assert descriptor.seen == []


def test_file_description_generates_and_caches(
    isolated_db: Path, repo_path: Path
) -> None:
    commits = list(Commits(repo_path, "main"))
    second = commits[0]  # newest = the commit that added b.txt
    _insert(commits)
    _insert_file_change(second.sha, "b.txt")

    detached = _load_detached(second.sha)
    descriptor = _StubDescriptor()

    text = backfill_file_description(
        detached, "b.txt", repository=Repository(repo_path), descriptor=descriptor
    )

    assert text == "DESCRIPTION"
    # Only the b.txt slice was described — not the whole commit.
    assert len(descriptor.seen) == 1
    assert "b.txt" in descriptor.seen[0]
    assert "+world" in descriptor.seen[0]
    # Cached on the file-change row, keyed by (commit, path).
    assert _file_change_desc(second.sha, "b.txt") == (
        "DESCRIPTION",
        "stub-provider:stub-model",
    )


def test_file_description_is_idempotent_cache_hit(
    isolated_db: Path, repo_path: Path
) -> None:
    commits = list(Commits(repo_path, "main"))
    second = commits[0]
    _insert(commits)
    _insert_file_change(second.sha, "b.txt")

    detached = _load_detached(second.sha)
    descriptor = _StubDescriptor()

    first = backfill_file_description(
        detached, "b.txt", repository=Repository(repo_path), descriptor=descriptor
    )
    again = backfill_file_description(
        detached, "b.txt", repository=Repository(repo_path), descriptor=descriptor
    )

    assert first == again == "DESCRIPTION"
    # Second call is a cache hit — no extra LLM round-trip.
    assert len(descriptor.seen) == 1


def test_file_description_noop_on_untouched_path(
    isolated_db: Path, repo_path: Path
) -> None:
    commits = list(Commits(repo_path, "main"))
    second = commits[0]  # touched b.txt only
    _insert(commits)

    detached = _load_detached(second.sha)
    descriptor = _StubDescriptor()

    # a.txt was not part of the "second" commit → empty slice → no work.
    text = backfill_file_description(
        detached, "a.txt", repository=Repository(repo_path), descriptor=descriptor
    )

    assert text is None
    assert descriptor.seen == []


# -- replacing imports and removing Claude Code descriptions -----------------

_SHAS = [ch * 40 for ch in "abcd"]


def _any_label(_label: str) -> bool:
    return True


def _claude_only(label: str) -> bool:
    return label.startswith(CLAUDE_CODE_PREFIX)


def _seed(*rows: tuple[str, str | None, str | None]) -> None:
    """One commit and one ``f.py`` file row per ``(sha, text, label)``."""
    with get_session() as session:
        for sha, text, label in rows:
            session.add(
                CommitRow(
                    sha=sha,
                    parent_shas="",
                    author_name="t",
                    author_email="t@x",
                    authored_at="2026-01-01",
                    committed_at="2026-01-01",
                    subject="s",
                    body="",
                    files_changed=1,
                    insertions=0,
                    deletions=0,
                    scanned_at="2026-01-01",
                    llm_description=text,
                    llm_description_model=label,
                )
            )
            session.add(
                CommitFileChange(
                    commit_sha=sha,
                    path="f.py",
                    change_type="M",
                    llm_description=text,
                    llm_description_model=label,
                )
            )


def _records(*rows: tuple[str, str, str]) -> tuple[list[dict], list[dict]]:
    commits = [
        {"sha": s, "llm_description": t, "llm_description_model": m} for s, t, m in rows
    ]
    files = [
        {
            "commit_sha": s,
            "path": "f.py",
            "llm_description": t,
            "llm_description_model": m,
        }
        for s, t, m in rows
    ]
    return commits, files


def _stored() -> dict[str, tuple]:
    with get_session() as session:
        commits = {
            r.sha: (r.llm_description, r.llm_description_model)
            for r in session.exec(select(CommitRow)).all()
        }
        files = {
            r.commit_sha: (r.llm_description, r.llm_description_model)
            for r in session.exec(select(CommitFileChange)).all()
        }
    assert commits == files
    return commits


def _import(commits, files, **kwargs) -> dict:
    with get_session() as session:
        return import_descriptions(session, commits, files, **kwargs).as_dict()


def test_import_without_replace_keeps_what_the_target_has(isolated_db: Path) -> None:
    a, b = _SHAS[:2]
    _seed((a, "old", "api:x"), (b, None, None))

    counts = _import(*_records((a, "new", "claude-code:m"), (b, "new", "api:y")))

    assert (counts["filled"], counts["replaced"], counts["kept_target"]) == (2, 0, 2)
    assert _stored() == {a: ("old", "api:x"), b: ("new", "api:y")}


def test_import_replaces_but_not_an_identical_text_and_label(
    isolated_db: Path,
) -> None:
    a, b, c, d = _SHAS
    _seed(
        (a, "old", "api:x"), (b, "same", "api:x"), (c, "same", "api:x"), (d, None, None)
    )
    records = _records(
        (a, "new", "api:y"),
        (b, "same", "api:x"),
        (c, "same", "api:y"),
        (d, "new", "api:y"),
    )

    counts = _import(*records, replace=_any_label)

    assert (counts["filled"], counts["replaced"], counts["kept_target"]) == (2, 4, 2)
    assert _stored() == {
        a: ("new", "api:y"),
        b: ("same", "api:x"),
        c: ("same", "api:y"),
        d: ("new", "api:y"),
    }


def test_import_replaces_only_with_records_the_predicate_allows(
    isolated_db: Path,
) -> None:
    a, b = _SHAS[:2]
    _seed((a, "old", "api:x"), (b, "old", "api:x"))
    records = _records((a, "new", "claude-code:m"), (b, "new", "api:y"))

    counts = _import(*records, replace=_claude_only)

    assert (counts["replaced"], counts["kept_target"]) == (2, 2)
    assert _stored() == {a: ("new", "claude-code:m"), b: ("old", "api:x")}


def test_import_never_replaces_a_bulk_stub(isolated_db: Path) -> None:
    a = _SHAS[0]
    _seed((a, "stub", None))

    counts = _import(*_records((a, "new", "claude-code:m")), replace=_any_label)

    assert (counts["replaced"], counts["kept_target"]) == (0, 2)
    assert _stored() == {a: ("stub", None)}


@pytest.mark.parametrize(
    ("replace", "written", "expected"),
    [
        (None, "api:x", ("theirs", "api:x")),
        (_any_label, None, ("theirs", None)),
    ],
)
def test_import_update_guards_a_row_written_after_the_check(
    isolated_db: Path, monkeypatch, replace, written, expected
) -> None:
    a = _SHAS[0]
    _seed((a, None, None))
    real = backfill._run_fill

    def racing(session, statement, rows):
        for table in ("commit", "commit_file_change"):
            session.connection().exec_driver_sql(
                f'UPDATE "{table}" SET llm_description = ?, llm_description_model = ?',
                ("theirs", written),
            )
        real(session, statement, rows)

    monkeypatch.setattr(backfill, "_run_fill", racing)

    _import(*_records((a, "new", "claude-code:m")), replace=replace)

    assert _stored() == {a: expected}


def test_remove_claude_descriptions_clears_only_that_prefix(
    isolated_db: Path,
) -> None:
    a, b, c, d = _SHAS
    _seed(
        (a, "one", "claude-code:m"),
        (b, "two", "api:claude-code:m"),
        (c, "three", "Claude-Code:m"),
        (d, "stub", None),
    )

    with get_session() as session:
        assert count_claude_descriptions(session) == 2
        assert remove_claude_descriptions(session) == 2
        assert count_claude_descriptions(session) == 0

    assert _stored() == {
        a: (None, None),
        b: ("two", "api:claude-code:m"),
        c: ("three", "Claude-Code:m"),
        d: ("stub", None),
    }
