"""Tests for :mod:`whygraph.analyze.describe_work`.

One on-disk repository with a normal, a merge, an empty, a bulk (plain and
merge) and an unreachable commit, rows built as the git crawler builds them.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from threading import Lock
from typing import Iterator

import pytest
from rich.progress import Progress
from sqlmodel import select

from whygraph import core
from whygraph.analyze import Description, LlmDescriptor
from whygraph.analyze.describe_work import (
    CHARS_PER_FILE,
    CHARS_PER_LINE,
    CoreNotReady,
    LabelCount,
    item_chunks,
    label_counts,
    list_work,
    write_bulk_stubs,
)
from whygraph.analyze.prompt import Prompt
from whygraph.core.config import Config
from whygraph.db import engine as db_engine
from whygraph.db import ensure_initialized, get_session
from whygraph.db.models.commit import Commit as CommitRow
from whygraph.db.models.commit_file_change import CommitFileChange
from whygraph.db.models.core import CoreBulkPair, CoreCommit, CoreState
from whygraph.portal.estimate import CommitSize, _pending_pair_sizes, waiting_commits
from whygraph.scan import AnalyzeCrawler
from whygraph.scan.git_crawler import _to_row
from whygraph.services.git import Repository
from whygraph.services.git.commits import Commits
from whygraph.services.llm import CompletionResponse

LIMIT = 2


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout


def _commit(root: Path, subject: str, files: dict[str, str]) -> str:
    for name, text in files.items():
        (root / name).write_text(text)
        _git(root, "add", "--", name)
    _git(root, "commit", "-q", "--allow-empty", "-m", subject)
    return _git(root, "rev-parse", "HEAD").strip()


def _merge(root: Path, subject: str, branch: str, files: dict[str, str]) -> str:
    _git(root, "checkout", "-q", "-b", branch)
    _commit(root, f"{subject} side", files)
    _git(root, "checkout", "-q", "main")
    _git(root, "merge", "-q", "--no-ff", "-m", subject, branch)
    return _git(root, "rev-parse", "HEAD").strip()


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict]:
    """The repository, its database and the SHA of each named commit."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test User")
    _git(root, "config", "commit.gpgsign", "false")
    shas = {
        "first": _commit(root, "first", {"a.txt": "one\ntwo\n"}),
        "bulk": _commit(
            root, "bulk", {"b1.txt": "1\n", "b2.txt": "2\n", "b3.txt": "3\n"}
        ),
        "empty": _commit(root, "empty", {}),
        "merge": _merge(root, "merge", "side", {"m.txt": "m\nm\n"}),
    }
    shas["bulkmerge"] = _merge(
        root, "bulkmerge", "wide", {"w1": "1\n", "w2": "2\n", "w3": "3\n"}
    )
    shas["wideside"] = _git(root, "rev-parse", "wide").strip()
    shas["last"] = _commit(root, "last", {"[x].txt": "glob\n", "x.txt": "plain\n"})
    _git(root, "checkout", "-q", "-b", "gone")
    shas["gone"] = _commit(root, "gone", {"g.txt": "g\n"})
    _git(root, "checkout", "-q", "main")

    db_path = root / ".whygraph" / "whygraph.db"
    monkeypatch.setattr(core, "_config", Config(whygraph_db=db_path))
    db_engine._reset_engine()
    ensure_initialized()
    with get_session() as session:
        for dc in Commits(root, "main", "gone", "side", "wide"):
            session.add(_to_row(dc, scanned_at="2026-01-01T00:00:00+00:00"))
        for n in (1, 2, 3):
            session.add(
                CommitFileChange(
                    commit_sha=shas["bulk"],
                    path=f"b{n}.txt",
                    change_type="A",
                    lines_added=n,
                )
            )
    _git(root, "branch", "-q", "-D", "gone")
    try:
        yield {"root": root, **shas}
    finally:
        db_engine._reset_engine()
        core._reset_config()


def _work(world: dict, scope: str, **kwargs):
    with get_session() as session:
        return list_work(
            session,
            Repository(world["root"]),
            scope=scope,
            large_commit_file_count=LIMIT,
            **kwargs,
        )


def _keys(work) -> list[tuple[str, str | None]]:
    return [(i.sha, i.path) for i in work.items]


def _set(sha: str, text: str, label: str | None) -> None:
    with get_session() as session:
        row = session.get(CommitRow, sha)
        row.llm_description = text
        row.llm_description_model = label


def _set_file(sha: str, path: str, text: str, label: str) -> None:
    with get_session() as session:
        row = session.exec(
            select(CommitFileChange).where(
                CommitFileChange.commit_sha == sha, CommitFileChange.path == path
            )
        ).one()
        row.llm_description = text
        row.llm_description_model = label


def _core(world: dict, *, completed: bool = True) -> None:
    with get_session() as session:
        session.add(
            CoreState(
                id=1,
                rules_key="k",
                completed_at="2026-01-01T00:00:00+00:00" if completed else None,
            )
        )
        session.add(CoreCommit(sha=world["first"]))
        session.add(CoreCommit(sha=world["bulk"]))
        session.add(CoreBulkPair(sha=world["bulk"], path="b2.txt"))


def test_missing_lists_reachable_undescribed_commits_newest_first(world) -> None:
    work = _work(world, "missing")

    order = [c.sha for c in Repository(world["root"]).commits]
    assert [s for s, _ in _keys(work)] == sorted(
        (s for s, _ in _keys(work)), key=order.index
    )
    assert {world["first"], world["merge"], world["last"]} <= {
        i.sha for i in work.items
    }
    bulk = {world[n] for n in ("bulk", "bulkmerge", "wideside")}
    assert not (bulk | {world["empty"], world["gone"]}) & {i.sha for i in work.items}
    assert work.skipped == {"bulk": 3, "empty": 1, "unreachable": 1}
    assert {b.sha for b in work.stubs} == bulk


def test_sizes_come_from_the_stored_stats_and_merges_from_git(world) -> None:
    sizes = {i.sha: i.size for i in _work(world, "missing").items}

    assert sizes[world["first"]] == CHARS_PER_FILE + 2 * CHARS_PER_LINE
    assert sizes[world["merge"]] == CHARS_PER_FILE + 2 * CHARS_PER_LINE


def test_limit_keeps_the_newest(world) -> None:
    every = _work(world, "missing")

    two = _work(world, "missing", limit=2)

    assert two.items == every.items[:2]
    assert two.skipped == every.skipped
    assert two.stubs == every.stubs


def test_core_needs_a_completed_pass(world) -> None:
    with pytest.raises(CoreNotReady):
        _work(world, "core")
    _core(world, completed=False)
    with pytest.raises(CoreNotReady):
        _work(world, "core")


def test_core_lists_core_commits_and_slices(world) -> None:
    _core(world)

    work = _work(world, "core")

    assert _keys(work) == [(world["bulk"], "b2.txt"), (world["first"], None)]
    assert work.items[0].size == CHARS_PER_FILE + 2 * CHARS_PER_LINE
    assert [b.sha for b in work.stubs] == [world["bulk"]]
    assert work.skipped == {"bulk": 1, "empty": 0, "unreachable": 0}


def test_all_adds_labelled_commits_and_files_but_never_a_stub(world) -> None:
    _set(world["first"], "old", "api:one")
    _set(world["bulk"], "stub", None)
    _set(world["last"], "old", "api:two")
    _set_file(world["bulk"], "b1.txt", "old", "api:one")

    work = _work(world, "all")

    keys = set(_keys(work))
    assert {(world["first"], None), (world["last"], None)} <= keys
    assert (world["bulk"], "b1.txt") in keys
    assert (world["bulk"], None) not in keys
    assert (world["bulk"], "b3.txt") not in keys
    assert {i.label for i in work.items if i.sha == world["first"]} == {"api:one"}
    assert world["bulk"] not in {b.sha for b in work.stubs}


def test_all_neither_sends_nor_stubs_a_labelled_commit_over_the_limit(world) -> None:
    _set(world["bulk"], "old", "api:one")

    work = _work(world, "all")

    assert world["bulk"] not in {i.sha for i in work.items}
    assert world["bulk"] not in {b.sha for b in work.stubs}
    assert work.skipped["bulk"] == 3


def test_model_lists_rows_with_exactly_that_label(world) -> None:
    _set(world["first"], "old", "api:one")
    _set(world["last"], "old", "api:one-more")
    _set_file(world["bulk"], "b1.txt", "old", "api:one")

    work = _work(world, "model", label="api:one")

    assert set(_keys(work)) == {(world["first"], None), (world["bulk"], "b1.txt")}
    assert work.stubs == ()


def test_model_needs_a_label(world) -> None:
    with pytest.raises(ValueError):
        _work(world, "model")


def test_label_counts(world) -> None:
    _set(world["first"], "old", "api:one")
    _set(world["last"], "old", "api:two")
    _set_file(world["bulk"], "b1.txt", "old", "api:one")

    with get_session() as session:
        assert label_counts(session) == [
            LabelCount("api:one", commits=1, files=1),
            LabelCount("api:two", commits=1, files=0),
        ]


def test_write_bulk_stubs_fills_only_null_rows(world) -> None:
    stubs = _work(world, "missing").stubs
    _set(world["bulk"], "mine", "api:one")

    with get_session() as session:
        assert write_bulk_stubs(session, stubs) == 2

    with get_session() as session:
        mine = session.get(CommitRow, world["bulk"])
        stubbed = session.get(CommitRow, world["bulkmerge"])
        assert mine.llm_description == "mine"
        assert "3 files" in stubbed.llm_description
        assert stubbed.llm_description_model is None


class _Recorder:
    def __init__(self) -> None:
        self.seen: list[str] = []
        self._lock = Lock()

    def describe(self, diff: str, *, subject: str | None = None) -> Description:
        with self._lock:
            self.seen.append(diff)
        return Description(
            text="D", model="m", provider="p", input_tokens=1, output_tokens=1
        )


def test_missing_selects_exactly_what_the_crawler_describes(world) -> None:
    _core(world)
    _set(world["first"], "old", "api:one")
    repository = Repository(world["root"])
    work = _work(world, "missing")
    chunks = [
        chunk
        for i in work.items
        for chunk in item_chunks(repository, i.sha, i.path, 100_000)[0]
    ]

    recorder = _Recorder()
    with Progress(disable=True) as progress:
        AnalyzeCrawler(
            progress,
            repository=Repository(world["root"]),
            descriptor=recorder,  # type: ignore[arg-type]
            max_workers=1,
            large_commit_file_count=LIMIT,
        ).work()

    assert sorted(chunks) == sorted(recorder.seen)
    assert (world["bulk"], "b2.txt") in _keys(work)
    with get_session() as session:
        stubbed = session.exec(
            select(CommitRow.sha).where(
                CommitRow.llm_description.is_not(None),
                CommitRow.llm_description_model.is_(None),
            )
        ).all()
    assert set(stubbed) == {b.sha for b in work.stubs}


class _Client:
    provider = "p"
    model = "m"

    def __init__(self) -> None:
        self.tasks: list[str] = []

    def complete(self, request):
        self.tasks.append(request.messages[-1].content)
        return CompletionResponse(text="D", model="m", provider="p")


@pytest.mark.parametrize("cap", [100_000, 250, 40])
def test_item_chunks_match_what_the_descriptor_sends(world, cap: int) -> None:
    repository = Repository(world["root"])
    commit = repository.commit_metadata(world["bulk"])
    client = _Client()
    LlmDescriptor(
        client,
        max_diff_chars=cap,
        describe_prompt=Prompt(system="s", task="{{DIFF}}"),
        synthesis_prompt=Prompt(system="s", task="{{DESCRIPTIONS}}"),
    ).describe(repository.diff(commit))

    chunks, truncated = item_chunks(repository, world["bulk"], None, cap)

    sent = client.tasks if len(chunks) == 1 else client.tasks[:-1]
    assert chunks == sent
    assert truncated is any("[truncated:" in c for c in chunks)


def test_item_chunks_takes_the_path_literally(world) -> None:
    chunks, truncated = item_chunks(
        Repository(world["root"]), world["last"], "[x].txt", 100_000
    )

    assert truncated is False
    assert len(chunks) == 1
    assert "+glob" in chunks[0]
    assert "+plain" not in chunks[0]


def test_item_chunks_of_an_empty_diff_is_empty(world) -> None:
    repository = Repository(world["root"])

    assert item_chunks(repository, world["empty"], None, 100) == ([], False)


def test_the_estimate_sizes_a_selection_instead_of_the_waiting_rows(world) -> None:
    _set(world["first"], "old", "api:one")
    _set_file(world["bulk"], "b1.txt", "old", "api:one")
    limits = {"max_diff_chars": 100_000, "large_commit_file_count": LIMIT}

    sizes = waiting_commits(
        world["root"], **limits, shas={world["first"], world["merge"]}
    )

    assert sizes == {
        world["first"]: CommitSize(1, (2,)),
        world["merge"]: CommitSize(1, (2,)),
    }
    assert world["first"] not in waiting_commits(world["root"], **limits)
    assert _pending_pair_sizes({(world["bulk"], "b1.txt")}) == [CommitSize(1, (1,))]
    assert _pending_pair_sizes() == []
