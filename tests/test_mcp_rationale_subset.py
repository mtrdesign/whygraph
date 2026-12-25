"""Plan 81 section 4.5: the subset rule (D3).

A card whose stored Ring 0 lost commits only to uncommitted edits is a hit.
Blame runs for real on ``temp_git_repo``'s working tree; only the LLM is
stubbed. ``sample.py`` holds three lines: lines 1-2 from commit A, line 3
from commit B (``HEAD``).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from sqlalchemy import event, update
from sqlmodel import select

from test_mcp_rationale import (
    _FakeGenerator,
    _counting_generator,
    _db_commit,
    _seed_two_commits,
)
from whygraph.analyze import CommitEvidence, Rationale
from whygraph.core import get_config
from whygraph.core.config import Config
from whygraph.core.context import ProjectContext, use_project
from whygraph.db import get_session
from whygraph.db.engine import get_engine
from whygraph.db.forge_links import rebuild_pr_commits
from whygraph.db.models import (
    Commit,
    CommitFileChange,
    PullRequest,
    RationaleCache,
)
from whygraph.mcp.evidence import (
    EvidenceResult,
    collect_evidence,
    collect_evidence_result,
    drain_describes,
)
from whygraph.mcp.rationale import (
    rationale_card,
    subset_acceptor,
    subset_removed_reachable,
    subset_same_symbol,
)
from whygraph.mcp.rationale_cache import (
    CachedCard,
    _follow,
    _model_key,
    lookup_card,
    lookup_exact,
    ring0_fingerprint,
    store_cached,
)
from whygraph.mcp.targets import Target
from whygraph.services.git import Repository

SYM = Target("sample.py", 1, 3, "sample.f")
LINES = Target("sample.py", 1, 3, None)
EDITED = "line one\nline two\nline three edited\n"


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()


def _shas(root: Path) -> tuple[str, str]:
    """``(A, B)``: the oldest and the newest commit of ``temp_git_repo``."""
    newest, oldest = list(Repository(root).commits)
    return oldest.sha, newest.sha


def _ctx(root: Path, db: Path, head: str | None = "HEAD") -> ProjectContext:
    """A bound project whose last scanned head is ``head`` (a rev, read now)."""
    scanned = None if head is None else _git(root, "rev-parse", head)
    return ProjectContext(
        slug="subset",
        root=root,
        config=Config(whygraph_db=db),
        scanned_head=lambda: scanned,
    )


def _read(target: Target, **kwargs: object) -> dict:
    """One local read the way the MCP tool makes it (with the subset rule)."""
    result = collect_evidence_result(target, limit=20)
    return rationale_card(
        target,
        result.evidence,
        mark_generated=True,
        accept_subset=subset_acceptor(target, result),
        **kwargs,
    )


def _row(target: Target) -> CachedCard | None:
    return lookup_exact(target, *get_config().cache_identity("rationale"))


@pytest.fixture
def repo(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    _seed_two_commits(temp_git_repo)
    monkeypatch.chdir(temp_git_repo)
    return temp_git_repo


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    return _counting_generator(monkeypatch)


def _build(target: Target = SYM) -> None:
    """Generate and store the card of ``target`` from the committed lines."""
    rationale_card(target, collect_evidence(target, limit=20))


# ---- hits -------------------------------------------------------------------


def test_an_uncommitted_overwrite_of_a_commits_lines_is_a_hit(
    repo: Path, whygraph_db_initialized: Path, calls: list[int]
) -> None:
    a, b = _shas(repo)
    with use_project(_ctx(repo, whygraph_db_initialized)):
        _build()
        assert len(calls) == 1
        stored = _row(SYM)
        (repo / "sample.py").write_text(EDITED)

        card = _read(SYM)

    assert len(calls) == 1  # no LLM call
    assert card["purpose"] == "Holds two sample lines."
    assert (card["generated"], card["completing"]) == (False, False)
    assert card.get("stale", False) is False
    assert _row(SYM) == stored  # nothing rewrote the row
    assert stored is not None and stored.ring0_shas == " ".join(sorted([a, b]))
    assert stored.built_head == b  # HEAD when the card was stored


def test_cached_only_gets_the_subset_hit_as_fresh(
    repo: Path, whygraph_db_initialized: Path, calls: list[int]
) -> None:
    with use_project(_ctx(repo, whygraph_db_initialized)):
        _build()
        (repo / "sample.py").write_text(EDITED)
        card = _read(SYM, cached_only=True)
    assert (card["match"], card["stale"]) == ("exact", False)


def test_a_moved_symbol_is_followed_under_the_rule(
    repo: Path, whygraph_db_initialized: Path, calls: list[int]
) -> None:
    moved = Target("sample.py", 2, 4, "sample.f")
    with use_project(_ctx(repo, whygraph_db_initialized)):
        _build()
        fingerprint = _row(SYM).evidence_fingerprint
        (repo / "sample.py").write_text("header\n" + EDITED)

        card = _read(moved)

    assert len(calls) == 1
    assert card["purpose"] == "Holds two sample lines."
    assert _row(SYM) is None
    assert _row(moved).evidence_fingerprint == fingerprint


def test_a_squash_unit_whose_merge_commit_is_an_ancestor_is_a_hit(
    repo: Path, whygraph_db_initialized: Path, calls: list[int]
) -> None:
    a, b = _shas(repo)
    feature = _feature_commit(repo, a)
    _squash_pr(feature, merge_commit_sha=b)
    with use_project(_ctx(repo, whygraph_db_initialized)):
        _build()
        assert set(_row(SYM).ring0_shas.split()) == {a, b, feature}
        (repo / "sample.py").write_text(EDITED)

        card = _read(SYM)

    assert len(calls) == 1
    assert card["purpose"] == "Holds two sample lines."


def test_a_subset_hit_on_a_partial_row_starts_no_completion(
    repo: Path,
    whygraph_db_initialized: Path,
    calls: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a, _b = _shas(repo)
    started: list[object] = []
    monkeypatch.setattr(
        "whygraph.mcp.rationale._start_completion",
        lambda *args, **kwargs: started.append(args) or True,
    )
    with use_project(_ctx(repo, whygraph_db_initialized)):
        _build()
        with get_session() as session:
            session.exec(
                update(RationaleCache).values(deferred_shas=a)  # type: ignore[call-overload]
            )
        before = _row(SYM)
        (repo / "sample.py").write_text(EDITED)

        card = _read(SYM)
        assert drain_describes(timeout=30)

    assert (card["partial"], card["describing"], card["completing"]) == (
        True,
        1,
        False,
    )
    assert started == []
    assert len(calls) == 1
    assert _row(SYM) == before


def test_the_card_read_log_line_says_hit_subset(
    repo: Path,
    whygraph_db_initialized: Path,
    calls: list[int],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from whygraph.mcp import rationale

    monkeypatch.setattr(rationale, "resolve_target", lambda **kwargs: SYM)
    monkeypatch.setattr(rationale, "notes_for_target", lambda target: [])
    monkeypatch.setattr(rationale, "guarded_plans_for", lambda *a, **k: [])
    caplog.set_level("INFO", logger="whygraph.mcp.rationale")
    with use_project(_ctx(repo, whygraph_db_initialized)):
        _build()
        (repo / "sample.py").write_text(EDITED)
        card = rationale._rationale_brief_tool(qualified_name="sample.f")
        rationale._rationale_brief_tool(qualified_name="sample.f", intent="edit")

    lines = [
        r.getMessage() for r in caplog.records if r.getMessage().startswith("card read")
    ]
    assert len(calls) == 1
    assert card["generated"] is False
    assert lines[0].startswith("card read outcome=hit_subset intent=none ")
    assert lines[1].startswith("card read outcome=hit_subset intent=edit ")


def test_the_explorer_read_hits_under_the_rule(
    repo: Path,
    whygraph_db_initialized: Path,
    calls: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.serve import routes

    monkeypatch.setattr(routes, "resolve_target", lambda **kwargs: SYM)
    monkeypatch.setattr(routes, "guarded_plans_for", lambda *a, **k: [])
    with use_project(_ctx(repo, whygraph_db_initialized)):
        _build()
        (repo / "sample.py").write_text(EDITED)
        body = routes.rationale_read(qualified_name="sample.f")
    assert body["status"] == "cached"
    assert body["purpose"] == "Holds two sample lines."
    assert len(calls) == 1


def test_chats_get_rationale_hits_under_the_rule(
    repo: Path,
    whygraph_db_initialized: Path,
    calls: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.chat import tools as chat_tools

    monkeypatch.setattr(chat_tools, "resolve_target", lambda **kwargs: SYM)
    monkeypatch.setattr(chat_tools, "notes_for_target", lambda target: [])
    registry = chat_tools.ToolRegistry(max_rationale_generations=0)
    with use_project(_ctx(repo, whygraph_db_initialized)):
        _build()
        (repo / "sample.py").write_text(EDITED)
        result = json.loads(
            registry.dispatch("get_rationale", {"qualified_name": "sample.f"})
        )
    assert result["status"] == "cached"
    assert result["purpose"] == "Holds two sample lines."
    assert len(calls) == 1


# ---- misses -----------------------------------------------------------------


def test_a_path_lines_target_never_uses_the_rule(
    repo: Path, whygraph_db_initialized: Path, calls: list[int]
) -> None:
    with use_project(_ctx(repo, whygraph_db_initialized)):
        _build(LINES)
        (repo / "sample.py").write_text(EDITED)
        card = _read(LINES)
    assert len(calls) == 2
    assert card["generated"] is True


def test_a_commit_that_deleted_the_lines_is_a_miss(
    repo: Path, whygraph_db_initialized: Path, calls: list[int]
) -> None:
    shrunk = Target("sample.py", 1, 2, "sample.f")
    with use_project(_ctx(repo, whygraph_db_initialized)):
        _build()
        (repo / "sample.py").write_text("line one\nline two\n")
        _git(repo, "commit", "-am", "drop line three")
        deleting = _git(repo, "rev-parse", "HEAD")
        with get_session() as session:
            commit = _db_commit(deleting, committed_at="2026-03-01T00:00:00+00:00")
            commit.scanned_at = "2099-01-01T00:00:00+00:00"  # after the card
            session.add(commit)
            session.add(
                CommitFileChange(commit_sha=deleting, path="sample.py", change_type="M")
            )
    # HEAD is the deleting commit, and that is the last scan.
    with use_project(_ctx(repo, whygraph_db_initialized)):
        (repo / "sample.py").write_text("line one edited\nline two\n")
        card = _read(shrunk)
    assert len(calls) == 2
    assert card["generated"] is True


def test_without_the_deleting_commit_the_same_shrink_is_a_hit(
    repo: Path, whygraph_db_initialized: Path, calls: list[int]
) -> None:
    """The control of the test above: only the scanned commit differs."""
    shrunk = Target("sample.py", 1, 2, "sample.f")
    with use_project(_ctx(repo, whygraph_db_initialized)):
        _build()
        (repo / "sample.py").write_text("line one edited\nline two\n")
        card = _read(shrunk)
    assert len(calls) == 1
    assert card["generated"] is False


def test_an_unscanned_commit_in_the_blame_is_a_miss(
    repo: Path, whygraph_db_initialized: Path, calls: list[int]
) -> None:
    with use_project(_ctx(repo, whygraph_db_initialized)):
        _build()
    (repo / "sample.py").write_text("line one changed\nline two\nline three\n")
    _git(repo, "commit", "-am", "not scanned")
    with use_project(_ctx(repo, whygraph_db_initialized)):
        (repo / "sample.py").write_text("line one changed\nline two\nline 3\n")
        result = collect_evidence_result(SYM, limit=20)
        assert result.uncommitted and result.unknown
        assert subset_acceptor(SYM, result) is None
        card = _read(SYM)
    assert len(calls) == 2
    assert card["generated"] is True


@pytest.mark.parametrize("scanned", ["HEAD~1", None])
def test_a_head_that_is_not_the_last_scanned_head_is_a_miss(
    repo: Path, whygraph_db_initialized: Path, calls: list[int], scanned: str | None
) -> None:
    with use_project(_ctx(repo, whygraph_db_initialized)):
        _build()
    (repo / "sample.py").write_text(EDITED)
    with use_project(_ctx(repo, whygraph_db_initialized, head=scanned)):
        card = _read(SYM)
    assert len(calls) == 2
    assert card["generated"] is True


def test_no_bound_project_is_a_miss(
    repo: Path, whygraph_db_initialized: Path, calls: list[int]
) -> None:
    _build()
    (repo / "sample.py").write_text(EDITED)
    card = _read(SYM)
    assert len(calls) == 2
    assert card["generated"] is True


def test_stored_shas_on_a_branch_without_the_missing_commit_are_a_miss(
    repo: Path, whygraph_db_initialized: Path, calls: list[int]
) -> None:
    a, _b = _shas(repo)
    with use_project(_ctx(repo, whygraph_db_initialized)):
        _build()
    _git(repo, "checkout", "-q", "-b", "other", a)
    (repo / "sample.py").write_text("line one\nline two\nline three\n")
    _git(repo, "commit", "-am", "line three again")
    other = _git(repo, "rev-parse", "HEAD")
    with get_session() as session:
        commit = _db_commit(other, committed_at="2026-03-01T00:00:00+00:00")
        commit.on_default_branch = 0
        commit.first_seen_ref = "other"
        session.add(commit)
    with use_project(_ctx(repo, whygraph_db_initialized)):
        (repo / "sample.py").write_text(EDITED)
        card = _read(SYM)
    assert len(calls) == 2
    assert card["generated"] is True


def test_a_detached_head_at_an_older_commit_is_a_miss(
    repo: Path, whygraph_db_initialized: Path, calls: list[int]
) -> None:
    a, _b = _shas(repo)
    with use_project(_ctx(repo, whygraph_db_initialized)):
        _build()
    _git(repo, "checkout", "-q", "--detach", a)
    (repo / "sample.py").write_text(EDITED)
    with use_project(_ctx(repo, whygraph_db_initialized)):
        card = _read(SYM)
    assert len(calls) == 2
    assert card["generated"] is True


@pytest.mark.parametrize("forged", ["", "forged"])
def test_an_empty_or_forged_ring0_shas_never_hits(
    repo: Path, whygraph_db_initialized: Path, calls: list[int], forged: str
) -> None:
    a, b = _shas(repo)
    value = "" if forged == "" else " ".join(sorted([a, b, "f" * 40]))
    with use_project(_ctx(repo, whygraph_db_initialized)):
        _build()
        with get_session() as session:
            session.exec(
                update(RationaleCache).values(ring0_shas=value)  # type: ignore[call-overload]
            )
        (repo / "sample.py").write_text(EDITED)
        card = _read(SYM)
    assert len(calls) == 2
    assert card["generated"] is True


def test_a_caller_without_an_acceptor_keeps_todays_miss(
    repo: Path, whygraph_db_initialized: Path, calls: list[int]
) -> None:
    """``/api/v1`` and the background job pass no ``accept_subset``."""
    with use_project(_ctx(repo, whygraph_db_initialized)):
        _build()
        (repo / "sample.py").write_text(EDITED)
        card = rationale_card(SYM, collect_evidence(SYM, limit=20))
    assert len(calls) == 2
    assert "generated" not in card  # the /api/v1 shape


def test_the_v1_route_passes_no_acceptor() -> None:
    import inspect

    from whygraph.portal import v1_routes

    assert "accept_subset" not in inspect.getsource(v1_routes)


# ---- evidence plumbing ------------------------------------------------------


def test_collect_evidence_still_returns_a_list(repo: Path) -> None:
    assert isinstance(collect_evidence(SYM, limit=20), list)
    clean = collect_evidence_result(SYM, limit=20)
    assert isinstance(clean, EvidenceResult)
    assert (clean.uncommitted, clean.unknown) == (False, [])
    (repo / "sample.py").write_text(EDITED)
    dirty = collect_evidence_result(SYM, limit=20)
    assert dirty.uncommitted is True
    assert [i.commit.sha for i in dirty.evidence] == [
        i.commit.sha for i in collect_evidence(SYM, limit=20)
    ]


# ---- the condition helpers step 7 reuses -----------------------------------


def _card_row(qualified_name: str | None) -> CachedCard:
    return CachedCard(
        rationale=Rationale("p", "w", (), (), (), "m", "fake"),
        cached_at="2026-04-01T00:00:00+00:00",
        line_start=1,
        line_end=3,
        qualified_name=qualified_name,
        evidence_fingerprint="x",
        depth=1,
    )


def test_subset_same_symbol() -> None:
    assert subset_same_symbol(SYM, _card_row("sample.f"))
    assert not subset_same_symbol(SYM, _card_row("sample.g"))
    assert not subset_same_symbol(SYM, _card_row(None))
    assert not subset_same_symbol(LINES, _card_row(None))


def _feature_commit(root: Path, parent: str) -> str:
    """A commit object no branch holds (a squash unit's feature commit); scanned."""
    sha = _git(root, "commit-tree", "HEAD^{tree}", "-p", parent, "-m", "feature")
    with get_session() as session:
        commit = _db_commit(sha, committed_at="2026-01-15T00:00:00+00:00")
        commit.on_default_branch = 0
        commit.first_seen_ref = "refs/pull/7/head"
        session.add(commit)
    return sha


def _squash_pr(feature: str, *, merge_commit_sha: str | None, number: int = 7) -> None:
    with get_session() as session:
        session.add(
            PullRequest(
                number=number,
                title="feature",
                state="MERGED",
                created_at="2026-01-10T00:00:00Z",
                updated_at="2026-01-20T00:00:00Z",
                merge_commit_sha=merge_commit_sha,
                head_sha=feature,
                base_ref="main",
                html_url=f"https://x/pull/{number}",
                labels="[]",
                fetched_at="2026-01-20T00:00:00Z",
                commit_titles=json.dumps([{"oid": feature, "title": "feature"}]),
            )
        )
        session.flush()
        rebuild_pr_commits(session.connection())


def test_subset_removed_reachable(repo: Path) -> None:
    a, b = _shas(repo)
    feature = _feature_commit(repo, a)
    assert subset_removed_reachable({a, b})
    assert subset_removed_reachable(set())
    assert not subset_removed_reachable({feature})  # no pull request: itself
    _squash_pr(feature, merge_commit_sha=None)
    assert not subset_removed_reachable({feature})  # no merge commit: fails
    _squash_pr(feature, merge_commit_sha=b, number=8)
    assert subset_removed_reachable({feature, a})  # stands for its merge commit
    other = _feature_commit(repo, b)
    _squash_pr(other, merge_commit_sha=feature, number=9)
    assert not subset_removed_reachable({other})  # merge commit not an ancestor
    assert not subset_removed_reachable({"e" * 40})  # no commit row
    assert not subset_removed_reachable({f"{n:040x}" for n in range(21)})


def test_repository_reachable_from_head(repo: Path) -> None:
    from whygraph.services.git import GitError

    a, b = _shas(repo)
    git = Repository(repo)
    assert git.reachable_from_head([a, b])
    feature = _git(repo, "commit-tree", "HEAD^{tree}", "-p", a, "-m", "x")
    assert not git.reachable_from_head([a, feature])
    with pytest.raises(GitError):
        git.reachable_from_head(["HEAD"])
    with pytest.raises(GitError):
        git.reachable_from_head(["d" * 40])  # unknown object


# ---- the cache side: ring0_delta and _follow --------------------------------


def _item(sha: str, source: str = "blame") -> CommitEvidence:
    with get_session() as session:
        row = session.get(Commit, sha)
        session.expunge_all()
    return CommitEvidence(commit=row, source=source)


def test_ring0_delta(repo: Path) -> None:
    a, b = _shas(repo)
    both = [_item(a), _item(b)]
    store_cached(LINES, both, _FakeGenerator().generate(both), "fake", None, depth=1)
    row = _row_any()
    assert row.ring0_delta(both) == (frozenset(), frozenset())
    assert row.ring0_delta([_item(a)]) == (frozenset(), frozenset({b}))
    assert row.ring0_delta([_item(a), _item(b, "area")]) == (
        frozenset(),
        frozenset({b}),
    )
    feature = _feature_commit(repo, a)
    assert row.ring0_delta([_item(a), _item(feature, "pr-origin")]) == (
        frozenset({feature}),
        frozenset({b}),
    )
    from dataclasses import replace

    assert replace(row, depth=None).ring0_delta([_item(a)]) is None  # legacy
    assert replace(row, ring0_shas="").ring0_delta([_item(a)]) is None
    assert replace(row, ring0_shas=a).ring0_delta([_item(a)]) is None  # forged


def _row_any() -> CachedCard:
    with get_session() as session:
        return CachedCard.from_row(session.exec(select(RationaleCache)).one())


def _follow_rows(repo: Path) -> tuple[list[CommitEvidence], list[CommitEvidence]]:
    """A row of ``SYM`` at 1-3 over (A, B); return (that evidence, A only)."""
    a, b = _shas(repo)
    both = [_item(a), _item(b)]
    store_cached(SYM, both, _FakeGenerator().generate(both), "fake", None, depth=1)
    return both, [_item(a)]


def test_follow_without_an_acceptor_runs_todays_query(
    repo: Path, whygraph_db_initialized: Path
) -> None:
    both, only_a = _follow_rows(repo)
    moved = Target("sample.py", 2, 4, "sample.f")
    ring0 = ring0_fingerprint(only_a)
    statements: list[str] = []

    def capture(conn, cursor, statement, params, context, executemany) -> None:  # noqa: ANN001
        statements.append(statement)

    engine = get_engine()
    today = (
        select(RationaleCache)
        .where(
            RationaleCache.path == moved.path,
            RationaleCache.provider == "fake",
            RationaleCache.model == _model_key(None),
            RationaleCache.qualified_name == moved.qualified_name,
            RationaleCache.evidence_fingerprint == ring0,
            RationaleCache.depth.is_not(None),  # type: ignore[union-attr]
        )
        .compile(engine)
    )
    event.listen(engine, "before_cursor_execute", capture)
    try:
        with get_session() as session:
            assert _follow(session, moved, "fake", "default", ring0, None) is None
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert statements == [str(today)]
    # ... and a Ring-0-unequal row never follows without an acceptor.
    found = lookup_card(moved, only_a, "fake", None, min_depth="low")
    assert found.card is None and lookup_exact(moved, "fake", None) is None


def test_follow_with_an_acceptor_moves_only_an_accepted_row(
    repo: Path, whygraph_db_initialized: Path
) -> None:
    _both, only_a = _follow_rows(repo)
    moved = Target("sample.py", 2, 4, "sample.f")
    asked: list[CachedCard] = []

    def refuse(card: CachedCard) -> bool:
        asked.append(card)
        return False

    found = lookup_card(
        moved, only_a, "fake", None, min_depth="low", accept_subset=refuse
    )
    assert found.card is None and lookup_exact(moved, "fake", None) is None
    assert [(c.line_start, c.line_end) for c in asked] == [(1, 3)]

    found = lookup_card(
        moved, only_a, "fake", None, min_depth="low", accept_subset=lambda c: True
    )
    assert found.card is not None
    assert (found.card.line_start, found.card.line_end) == (2, 4)
    assert lookup_exact(SYM, "fake", None) is None


def test_follow_prefers_a_ring0_equal_row_over_an_accepted_one(
    repo: Path, whygraph_db_initialized: Path
) -> None:
    a, _b = _shas(repo)
    _follow_rows(repo)
    only_a = [_item(a)]
    equal_at = Target("sample.py", 5, 7, "sample.f")
    store_cached(
        equal_at, only_a, _FakeGenerator().generate(only_a), "fake", None, depth=1
    )
    moved = Target("sample.py", 2, 4, "sample.f")
    asked: list[CachedCard] = []

    def accept(card: CachedCard) -> bool:
        asked.append(card)
        return True

    found = lookup_card(
        moved, only_a, "fake", None, min_depth="low", accept_subset=accept
    )
    assert found.card is not None
    assert found.card.evidence_fingerprint == ring0_fingerprint(only_a)
    assert asked == []
    assert lookup_exact(equal_at, "fake", None) is None
    assert lookup_exact(SYM, "fake", None) is not None


# ---- condition 6: the file is the same in built_head and HEAD --------------


def test_a_pure_deletion_committed_on_another_branch_is_a_miss(
    repo: Path, whygraph_db_initialized: Path, calls: list[int]
) -> None:
    """The step 6 false hit: the deletion was scanned before the card was built."""
    main = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    _git(repo, "checkout", "-q", "-b", "feature")
    (repo / "sample.py").write_text("line one\nline two\n")
    _git(repo, "commit", "-am", "drop line three")
    deleting = _git(repo, "rev-parse", "HEAD")
    with get_session() as session:
        commit = _db_commit(deleting, committed_at="2026-03-01T00:00:00+00:00")
        commit.on_default_branch = 0
        commit.first_seen_ref = "feature"
        session.add(commit)  # scanned (2026-05-01) before the card is built
        session.add(
            CommitFileChange(commit_sha=deleting, path="sample.py", change_type="M")
        )
    _git(repo, "checkout", "-q", main)
    with use_project(_ctx(repo, whygraph_db_initialized)):
        _build()
    _git(repo, "checkout", "-q", "feature")
    shrunk = Target("sample.py", 1, 2, "sample.f")
    with use_project(_ctx(repo, whygraph_db_initialized)):
        (repo / "sample.py").write_text("line one edited\nline two\n")
        card = _read(shrunk)
    assert len(calls) == 2
    assert card["generated"] is True


def test_a_commit_to_other_lines_of_the_file_after_the_card_is_a_miss(
    repo: Path, whygraph_db_initialized: Path, calls: list[int]
) -> None:
    with use_project(_ctx(repo, whygraph_db_initialized)):
        _build()
    (repo / "sample.py").write_text("line one\nline two\nline three\nline four\n")
    _git(repo, "commit", "-am", "line four")
    later = _git(repo, "rev-parse", "HEAD")
    with get_session() as session:
        session.add(_db_commit(later, committed_at="2026-03-01T00:00:00+00:00"))
    with use_project(_ctx(repo, whygraph_db_initialized)):
        (repo / "sample.py").write_text(
            "line one\nline two\nline three edited\nline four\n"
        )
        card = _read(SYM)
    assert len(calls) == 2
    assert card["generated"] is True


@pytest.mark.parametrize("built_head", ["", "d" * 40, "not a sha"])
def test_a_row_without_a_usable_built_head_never_hits(
    repo: Path, whygraph_db_initialized: Path, calls: list[int], built_head: str
) -> None:
    with use_project(_ctx(repo, whygraph_db_initialized)):
        _build()
        with get_session() as session:
            session.exec(
                update(RationaleCache).values(built_head=built_head)  # type: ignore[call-overload]
            )
        (repo / "sample.py").write_text(EDITED)
        card = _read(SYM)
    assert len(calls) == 2
    assert card["generated"] is True


def test_a_card_stored_after_head_moved_has_no_built_head(
    repo: Path, whygraph_db_initialized: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``HEAD`` moving between the evidence and the store leaves ``built_head`` empty."""
    from whygraph.mcp import rationale

    a, b = _shas(repo)
    heads = iter([b, a])  # the evidence's HEAD, then another at store time
    monkeypatch.setattr(rationale, "_head_sha", lambda: next(heads))
    monkeypatch.setattr(rationale, "RationaleGenerator", _FakeGenerator)
    with use_project(_ctx(repo, whygraph_db_initialized)):
        rationale_card(SYM, collect_evidence(SYM, limit=20))
        assert _row(SYM).built_head == ""


def test_repository_unchanged_between(repo: Path) -> None:
    from whygraph.services.git import GitError

    a, b = _shas(repo)
    git = Repository(repo)
    assert git.unchanged_between(b, b, ["sample.py"])
    assert not git.unchanged_between(a, b, ["sample.py"])
    assert git.unchanged_between(a, b, ["missing.py"])  # neither tracks it
    assert not git.unchanged_between(a, b, ["missing.py", "sample.py"])
    with pytest.raises(GitError):
        git.unchanged_between("d" * 40, b, ["sample.py"])  # unknown commit
    with pytest.raises(GitError):
        git.unchanged_between("HEAD", b, ["sample.py"])
    with pytest.raises(GitError):
        git.unchanged_between(a, b, [])


# ---- built_head: HEAD is read before the blame (review fix) ----------------


def _commit_line_four(root: Path) -> str:
    """Commit one more line below the symbol (a pull landing); the new ``HEAD``."""
    sample = root / "sample.py"
    lines = sample.read_text().splitlines()
    sample.write_text("\n".join([*lines, f"line {len(lines) + 1}"]) + "\n")
    _git(root, "commit", "-am", "one more line")
    return _git(root, "rev-parse", "HEAD")


def test_collect_evidence_result_returns_the_head(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _a, b = _shas(repo)
    assert collect_evidence_result(SYM, limit=20).head == b
    monkeypatch.setattr(Repository, "head_commit", lambda self: None)
    assert collect_evidence_result(SYM, limit=20).head == ""


def test_the_head_the_evidence_was_collected_at_is_stored(
    repo: Path, whygraph_db_initialized: Path, calls: list[int]
) -> None:
    _a, b = _shas(repo)
    with use_project(_ctx(repo, whygraph_db_initialized)):
        result = collect_evidence_result(SYM, limit=20)
        rationale_card(SYM, result.evidence, evidence_head=result.head)
        assert _row(SYM).built_head == b


def test_head_moving_between_the_evidence_and_the_card_stores_no_built_head(
    repo: Path, whygraph_db_initialized: Path, calls: list[int]
) -> None:
    with use_project(_ctx(repo, whygraph_db_initialized)):
        result = collect_evidence_result(SYM, limit=20)
        _commit_line_four(repo)  # a pull landing after the blame
        rationale_card(SYM, result.evidence, evidence_head=result.head)
        assert _row(SYM).built_head == ""


def test_a_caller_without_an_evidence_head_reads_head_late_as_before(
    repo: Path, whygraph_db_initialized: Path, calls: list[int]
) -> None:
    with use_project(_ctx(repo, whygraph_db_initialized)):
        evidence = collect_evidence(SYM, limit=20)
        moved = _commit_line_four(repo)
        rationale_card(SYM, evidence)
        assert _row(SYM).built_head == moved


def test_the_tool_stores_the_head_read_before_its_blame(
    repo: Path,
    whygraph_db_initialized: Path,
    calls: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.mcp import rationale

    def collect_then_pull(target: Target, *, limit: int = 20) -> EvidenceResult:
        result = collect_evidence_result(target, limit=limit)
        _commit_line_four(repo)
        return result

    monkeypatch.setattr(rationale, "resolve_target", lambda **kwargs: SYM)
    monkeypatch.setattr(rationale, "notes_for_target", lambda target: [])
    monkeypatch.setattr(rationale, "guarded_plans_for", lambda *a, **k: [])
    monkeypatch.setattr(rationale, "collect_evidence_result", collect_then_pull)
    with use_project(_ctx(repo, whygraph_db_initialized)):
        rationale._rationale_brief_tool(qualified_name="sample.f", intent="plan")
        assert _row(SYM).built_head == ""
        _row_delete()
        rationale.whygraph_rationale_brief(qualified_name="sample.f")
        assert _row(SYM).built_head == ""


def _row_delete() -> None:
    from sqlalchemy import delete

    with get_session() as session:
        session.exec(delete(RationaleCache))  # type: ignore[call-overload]
