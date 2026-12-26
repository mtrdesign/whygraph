"""Tests for the ``whygraph_area_history`` MCP tool and its underlying
rename-chain alias resolver.

Each test seeds an isolated WhyGraph DB with ``commit_file_change`` rows
(and matching ``commit`` rows) so the tool's path → alias → commit join
runs end to end without needing a real working tree.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlmodel import select

from whygraph.db import get_session
from whygraph.db.forge_links import rebuild_pr_commits
from whygraph.db.models import Commit, CommitFileChange
from whygraph.mcp.area_history import whygraph_area_history
from whygraph.mcp.errors import WhyGraphError
from whygraph.mcp.path_history import resolve_path_aliases


def _commit(
    sha: str,
    *,
    subject: str,
    committed_at: str,
) -> Commit:
    return Commit(
        sha=sha,
        parent_shas="",
        author_name="Test User",
        author_email="tester@example.com",
        authored_at=committed_at,
        committed_at=committed_at,
        subject=subject,
        body="",
        files_changed=1,
        insertions=1,
        deletions=0,
        scanned_at="2026-05-26T00:00:00+00:00",
        llm_description="diff summary",
    )


def _change(
    *,
    commit_sha: str,
    path: str,
    change_type: str = "M",
    renamed_from: str | None = None,
    similarity: int | None = None,
) -> CommitFileChange:
    return CommitFileChange(
        commit_sha=commit_sha,
        path=path,
        change_type=change_type,
        renamed_from=renamed_from,
        similarity=similarity,
        lines_added=1,
        lines_deleted=0,
    )


def _seed_rename_history(session) -> tuple[str, str, str, str]:
    """Seed a 4-commit history: legacy.py → mid.py → final.py.

    Commits, oldest to newest:
        c_old        — A legacy.py
        c_mid        — M legacy.py     (an edit while still named legacy.py)
        c_rename1    — R legacy.py → mid.py
        c_rename2    — R mid.py → final.py
        c_recent     — M final.py
    """
    session.add(
        _commit(
            "sha_old", subject="add legacy", committed_at="2025-01-01T00:00:00+00:00"
        )
    )
    session.add(
        _commit(
            "sha_mid", subject="tweak legacy", committed_at="2025-02-01T00:00:00+00:00"
        )
    )
    session.add(
        _commit(
            "sha_rename1",
            subject="rename to mid",
            committed_at="2025-03-01T00:00:00+00:00",
        )
    )
    session.add(
        _commit(
            "sha_rename2",
            subject="rename to final",
            committed_at="2025-04-01T00:00:00+00:00",
        )
    )
    session.add(
        _commit(
            "sha_recent", subject="edit final", committed_at="2025-05-01T00:00:00+00:00"
        )
    )

    session.add(_change(commit_sha="sha_old", path="legacy.py", change_type="A"))
    session.add(_change(commit_sha="sha_mid", path="legacy.py", change_type="M"))
    session.add(
        _change(
            commit_sha="sha_rename1",
            path="mid.py",
            change_type="R",
            renamed_from="legacy.py",
            similarity=100,
        )
    )
    session.add(
        _change(
            commit_sha="sha_rename2",
            path="final.py",
            change_type="R",
            renamed_from="mid.py",
            similarity=100,
        )
    )
    session.add(_change(commit_sha="sha_recent", path="final.py", change_type="M"))

    return "sha_old", "sha_mid", "sha_rename1", "sha_recent"


def test_resolve_path_aliases_walks_rename_chain(
    whygraph_db_initialized: Path,
) -> None:
    with get_session() as session:
        _seed_rename_history(session)
        session.commit()
        aliases = resolve_path_aliases(session, "final.py")

    assert aliases == {"final.py", "mid.py", "legacy.py"}


def test_resolve_path_aliases_returns_only_seed_when_no_renames(
    whygraph_db_initialized: Path,
) -> None:
    with get_session() as session:
        session.add(
            _commit("sha", subject="add", committed_at="2025-01-01T00:00:00+00:00")
        )
        session.add(_change(commit_sha="sha", path="foo.py", change_type="A"))
        session.commit()
        aliases = resolve_path_aliases(session, "foo.py")

    assert aliases == {"foo.py"}


def test_area_history_tool_traverses_renames(
    whygraph_db_initialized: Path,
) -> None:
    """Asking for area-history of the current path surfaces commits that
    only ever touched the predecessor paths."""
    with get_session() as session:
        _seed_rename_history(session)
        session.commit()

    result = whygraph_area_history("final.py")

    shas = [item["sha"] for item in result["evidence"]]
    # Newest first.
    assert shas == ["sha_recent", "sha_rename2", "sha_rename1", "sha_mid", "sha_old"]
    assert result["path"] == "final.py"
    assert result["include_renames"] is True


def test_area_history_tool_can_skip_rename_chain(
    whygraph_db_initialized: Path,
) -> None:
    with get_session() as session:
        _seed_rename_history(session)
        session.commit()

    result = whygraph_area_history("final.py", include_renames=False)

    shas = [item["sha"] for item in result["evidence"]]
    # Only commits that literally touched ``final.py`` — predecessors omitted.
    assert shas == ["sha_recent", "sha_rename2"]


def test_area_history_tool_respects_limit(
    whygraph_db_initialized: Path,
) -> None:
    with get_session() as session:
        _seed_rename_history(session)
        session.commit()

    result = whygraph_area_history("final.py", limit=2)

    assert len(result["evidence"]) == 2
    assert result["evidence"][0]["sha"] == "sha_recent"


def test_area_history_tool_rejects_invalid_inputs() -> None:
    with pytest.raises(WhyGraphError, match="path is required"):
        whygraph_area_history("")
    with pytest.raises(WhyGraphError, match="limit must be >= 1"):
        whygraph_area_history("foo.py", limit=0)


def test_area_history_error_text_carries_the_prefix_and_no_code() -> None:
    """A bad argument reads ``[WhyGraph] ...`` with no code suffix (§5.3)."""
    from mcp.server.fastmcp.exceptions import ToolError

    from whygraph.mcp.errors import log_tool_errors

    tool = log_tool_errors(whygraph_area_history)
    with pytest.raises(ToolError) as caught:
        tool("foo.py", limit=0)
    assert str(caught.value) == "[WhyGraph] limit must be >= 1"


def test_area_history_advertises_the_limit_bound() -> None:
    """The schema carries the 1..100 bound, not just the body check (§5.3)."""
    import asyncio

    from whygraph.mcp.server import mcp

    tools = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}
    limit = tools["whygraph_area_history"].inputSchema["properties"]["limit"]
    assert (limit["minimum"], limit["maximum"]) == (1, 100)


# --- D8: alias scope (default branch OR current branch) ----------------------


def _seed_unmerged_rename(session) -> None:
    """A rename made on an unmerged feature branch.

    ``old.py`` exists on the default branch; the rename to ``new.py`` was
    made on ``feature/x`` and has not landed, so its commit is flag 0.
    """
    session.add(_commit("c_main", subject="add old.py", committed_at="2026-06-01"))
    session.add(_change(commit_sha="c_main", path="old.py", change_type="A"))
    branch_commit = _commit(
        "c_branch", subject="rename old.py -> new.py", committed_at="2026-06-02"
    )
    branch_commit.on_default_branch = 0
    branch_commit.first_seen_ref = "feature/x"
    session.add(branch_commit)
    session.add(
        _change(
            commit_sha="c_branch",
            path="new.py",
            change_type="R",
            renamed_from="old.py",
            similarity=100,
        )
    )
    session.commit()


def test_alias_scope_includes_the_current_branch(whygraph_db_initialized: Path) -> None:
    """Case 47a(i) — the in-flight rename is visible while you are on it."""
    with get_session() as session:
        _seed_unmerged_rename(session)
        aliases = resolve_path_aliases(session, "new.py", current_branch="feature/x")

    assert aliases == {"new.py", "old.py"}


def test_alias_scope_excludes_another_branch(whygraph_db_initialized: Path) -> None:
    """Case 47a(ii) — switching away drops the old branch's aliases at once."""
    with get_session() as session:
        _seed_unmerged_rename(session)
        aliases = resolve_path_aliases(session, "new.py", current_branch="feature/y")

    assert aliases == {"new.py"}


def test_alias_scope_excludes_on_detached_head(whygraph_db_initialized: Path) -> None:
    """Case 47a(iii) — ``None`` (detached HEAD / GitError) is the safe direction."""
    with get_session() as session:
        _seed_unmerged_rename(session)
        aliases = resolve_path_aliases(session, "new.py", current_branch=None)

    assert aliases == {"new.py"}


def test_alias_scope_after_merge_is_branch_independent(
    whygraph_db_initialized: Path,
) -> None:
    """Case 47a — merging promotes the row, so the alias stands on its own."""
    with get_session() as session:
        _seed_unmerged_rename(session)
        # What the reconcile pass does once the branch lands.
        merged = session.get(Commit, "c_branch")
        merged.on_default_branch = 1
        session.add(merged)
        session.commit()

        assert resolve_path_aliases(session, "new.py", current_branch=None) == {
            "new.py",
            "old.py",
        }
        assert resolve_path_aliases(session, "new.py", current_branch="unrelated") == {
            "new.py",
            "old.py",
        }


def test_area_history_commit_set_stays_default_branch_only(
    whygraph_db_initialized: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Case 47c — the alias set widens, the commit set does not."""
    with get_session() as session:
        _seed_unmerged_rename(session)

    monkeypatch.setattr(
        "whygraph.mcp.path_history.current_branch_scope", lambda: "feature/x"
    )
    result = whygraph_area_history(path="new.py")

    shas = {item["sha"] for item in result["evidence"]}
    # c_main is reached only *through* the branch-local rename alias...
    assert "c_main" in shas
    # ...but the unmerged commit itself never enters a default-branch view.
    assert "c_branch" not in shas


# --- result budget (plan section 5.4) ----------------------------------------


def test_area_history_returns_compact_items_with_null_lines(
    whygraph_db_initialized: Path,
) -> None:
    with get_session() as session:
        _seed_rename_history(session)
        session.commit()

    result = whygraph_area_history("final.py", limit=1)

    assert set(result) == {"path", "include_renames", "evidence", "describing"}
    item = result["evidence"][0]
    assert item["sha"] == "sha_recent"
    assert item["lines"] is None  # area items are not blame-derived
    assert item["source"] == "area"
    assert "text" not in item and "commit" not in item


def test_area_history_full_adds_the_commit_body_under_text(
    whygraph_db_initialized: Path,
) -> None:
    with get_session() as session:
        _seed_rename_history(session)
        session.commit()

    result = whygraph_area_history("final.py", limit=1, detail="full")

    assert result["evidence"][0]["text"] == {"body": ""}


def test_area_history_payload_keeps_the_nested_explorer_shape(
    whygraph_db_initialized: Path,
) -> None:
    """The Explorer's History tab reads ``item.commit.sha`` (plan 5.4)."""
    from whygraph.mcp.area_history import area_history_payload

    with get_session() as session:
        _seed_rename_history(session)
        session.commit()

    result = area_history_payload("final.py", limit=1)

    assert result["evidence"][0]["commit"]["sha"] == "sha_recent"
    assert result["describing"] == 0


def test_area_history_describes_at_most_five_and_starts_no_background_work(
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance 7 of plan 49: the per-call bound, then ``describing``, nothing left running."""
    import whygraph.analyze as analyze_pkg
    from whygraph.analyze import Description
    from whygraph.mcp import evidence as ev

    with get_session() as session:
        _seed_rename_history(session)
        for n in range(2):
            sha = f"sha_more{n}"
            session.add(
                _commit(
                    sha, subject="edit", committed_at=f"2025-06-0{n + 1}T00:00:00+00:00"
                )
            )
            session.add(_change(commit_sha=sha, path="final.py"))
        session.commit()
        for row in session.exec(select(Commit)):
            row.llm_description = None
    seen: list[str] = []

    class _Descriptor:
        @classmethod
        def from_config(cls, _cfg: object) -> _Descriptor:
            return cls()

        def describe(self, diff: str, *, subject: str | None = None) -> Description:
            seen.append(str(subject))
            return Description(text="described", model="m", provider="fake")

    def backfill_commit(commit, *, repository, descriptor) -> bool:  # noqa: ANN001
        commit.llm_description = descriptor.describe("diff", subject=commit.sha).text
        return True

    monkeypatch.setattr(analyze_pkg, "LlmDescriptor", _Descriptor)
    monkeypatch.setattr(analyze_pkg, "backfill_commit_description", backfill_commit)

    result = whygraph_area_history("final.py", limit=10)

    assert len(result["evidence"]) == 7
    assert len(seen) == 5
    assert result["describing"] == 2
    assert ev._threads == set()


def test_area_history_full_emits_a_shared_pr_once(
    whygraph_db_initialized: Path,
) -> None:
    """Two commits of one PR: both items carry the ref, the prose appears once."""
    import json

    from whygraph.db.models import PullRequest

    with get_session() as session:
        _seed_rename_history(session)
        session.add(
            PullRequest(
                number=7,
                title="Rename and edit",
                body="The shared PR body.",
                state="merged",
                created_at="2025-03-01T00:00:00+00:00",
                updated_at="2025-05-01T00:00:00+00:00",
                merged_at="2025-05-01T00:00:00+00:00",
                merge_commit_sha="sha_recent",
                head_sha="headsha",
                base_ref="main",
                author="octocat",
                html_url="https://example.com/pr/7",
                labels="[]",
                commit_titles=json.dumps(
                    [
                        {
                            "oid": "sha_rename2",
                            "headline": "rename",
                            "author_name": "J",
                        },
                        {"oid": "sha_recent", "headline": "edit", "author_name": "J"},
                    ]
                ),
                fetched_at="2025-05-02T00:00:00+00:00",
            )
        )
        session.flush()
        rebuild_pr_commits(session.connection())
        session.commit()

    result = whygraph_area_history("final.py", limit=2, detail="full")

    assert [item["sha"] for item in result["evidence"]] == [
        "sha_recent",
        "sha_rename2",
    ]
    for item in result["evidence"]:
        assert [pr["resource"] for pr in item["pull_requests"]] == ["whygraph://pr/7"]
        assert "text" not in item["pull_requests"][0]
    assert list(result["pull_requests"]) == ["7"]
    assert result["issues"] == {}
    assert json.dumps(result).count("The shared PR body.") == 1


# ---- plan 49 section 5.2: the SHA-only area rule ----------------------------


def test_area_history_shas_matches_area_history_commits_for_every_path(
    whygraph_db_initialized: Path,
) -> None:
    """One rule, one home: the collector's fill and the SHA query agree."""
    from whygraph.mcp.path_history import area_history_commits, area_history_shas

    with get_session() as session:
        _seed_rename_history(session)
        session.commit()

    for path in ("legacy.py", "mid.py", "final.py", "never.py"):
        for limit in range(1, 7):
            for exclude in (set(), {"sha_recent"}, {"sha_mid", "sha_old"}):
                with get_session() as session:
                    aliases = resolve_path_aliases(session, path)
                    shas = area_history_shas(
                        session, aliases, limit=limit, exclude=exclude
                    )
                items = area_history_commits(path, limit=limit, exclude_shas=exclude)
                assert shas == [item.commit.sha for item in items], (path, limit)


def test_area_history_shas_breaks_timestamp_ties_by_sha(
    whygraph_db_initialized: Path,
) -> None:
    """Same ``committed_at``: ``sha desc``, so the cut at ``limit`` is stable."""
    from whygraph.mcp.path_history import area_history_shas

    when = "2025-01-01T00:00:00+00:00"
    with get_session() as session:
        for sha in ("sha_b", "sha_c", "sha_a"):
            session.add(_commit(sha, subject=sha, committed_at=when))
            session.add(_change(commit_sha=sha, path="tie.py"))
        session.add(
            _commit("sha_new", subject="new", committed_at="2025-02-01T00:00:00+00:00")
        )
        session.add(_change(commit_sha="sha_new", path="tie.py"))
        # Two aliases touched by one commit still give it once.
        session.add(_change(commit_sha="sha_new", path="tie_old.py"))
        session.commit()

        aliases = {"tie.py", "tie_old.py"}
        assert area_history_shas(session, aliases, limit=10) == [
            "sha_new",
            "sha_c",
            "sha_b",
            "sha_a",
        ]
        assert area_history_shas(session, aliases, limit=2) == ["sha_new", "sha_c"]
        # ``exclude`` applies before the limit.
        assert area_history_shas(session, aliases, limit=2, exclude={"sha_c"}) == [
            "sha_new",
            "sha_b",
        ]
        assert area_history_shas(session, set(), limit=10) == []
