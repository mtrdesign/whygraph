"""Tests for the ``whygraph_evidence_for`` MCP tool and its collector.

Each test seeds an isolated WhyGraph DB and blames a chunk of a throwaway
git repo, so the blame → commit → PR → issue join runs end to end.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Collection
from pathlib import Path

import pytest
from sqlmodel import Session, col, select

from whygraph.db import get_session
from whygraph.db.forge_links import rebuild_pr_commits
from whygraph.db.models import Commit, CommitFileChange, Issue, PRIssueLink, PullRequest
from whygraph.mcp.errors import WhyGraphError
from whygraph.mcp.evidence import (
    PUSH_NOT_PUSHED,
    PushSplit,
    _commit_dict,
    _json_list,
    _linked_prs,
    _pr_dict,
    merge_linked_evidence,
    whygraph_evidence_for,
)
from whygraph.scan.refactor_score import BORING_THRESHOLD
from whygraph.services.git import BlameHunk, GitError, Repository


def _run_git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


def _db_commit(
    sha: str,
    *,
    subject: str = "a change",
    committed_at: str,
    parent_shas: str = "",
    files_changed: int = 1,
    llm_description: str | None = "Mechanical diff summary.",
) -> Commit:
    """A WhyGraph ``commit`` row with sensible defaults for tests."""
    return Commit(
        sha=sha,
        parent_shas=parent_shas,
        author_name="Test User",
        author_email="tester@example.com",
        authored_at=committed_at,
        committed_at=committed_at,
        subject=subject,
        body="",
        files_changed=files_changed,
        insertions=1,
        deletions=0,
        scanned_at="2026-05-01T00:00:00+00:00",
        llm_description=llm_description,
    )


def test_commit_dict_leads_with_the_diff_derived_description() -> None:
    """AC 10: key *order* changed to fix anchoring; the key set must not.

    ``whygraph_evidence_for`` and ``whygraph_area_history`` are registered MCP
    tools the planner subagents consume, so adding or removing a key here would
    be a contract change. Reordering is not.
    """
    payload = _commit_dict(_db_commit("abc", committed_at="2026-01-01T00:00:00+00:00"))
    assert list(payload) == [
        "sha",
        "llm_description",
        "subject",
        "body",
        "author_name",
        "author_email",
        "committed_at",
    ]
    # The model anchors on what it reads first, and the diff-derived field is
    # the one a nonsense commit message cannot corrupt.
    assert list(payload).index("llm_description") < list(payload).index("subject")
    assert payload["llm_description"] == "Mechanical diff summary."
    assert payload["subject"] == "a change"


def _db_pr(*, number: int, merge_commit_sha: str) -> PullRequest:
    """A WhyGraph ``pull_request`` row linked to ``merge_commit_sha``."""
    return PullRequest(
        number=number,
        title="A pull request",
        body="PR body.",
        state="merged",
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-02-01T00:00:00+00:00",
        merged_at="2026-02-01T00:00:00+00:00",
        merge_commit_sha=merge_commit_sha,
        head_sha="headsha",
        base_ref="main",
        author="octocat",
        html_url=f"https://example.com/pr/{number}",
        labels='["enhancement"]',
        fetched_at="2026-02-02T00:00:00+00:00",
    )


# ---- _linked_prs over pr_commit ------------------------------------------


def _linked_prs_reference(session: Session, sha: str) -> list[PullRequest]:
    """``_linked_prs`` as it was before ``pr_commit`` (the reference)."""
    stmt = select(PullRequest).where(
        (col(PullRequest.merge_commit_sha) == sha)
        | (col(PullRequest.head_sha) == sha)
        | (col(PullRequest.commit_titles).like(f"%{sha}%"))
    )
    return sorted(
        (
            pr
            for pr in session.exec(stmt).all()
            if pr.merge_commit_sha == sha
            or pr.head_sha == sha
            or any(
                isinstance(entry, dict) and entry.get("oid") == sha
                for entry in _json_list(pr.commit_titles)
            )
        ),
        key=lambda pr: pr.number,
    )


def test_linked_prs_answers_like_the_commit_titles_scan(
    whygraph_db_initialized: Path,
) -> None:
    """Plan 85 criterion 1: the same PRs, each once, in the same order."""
    a, b, c, d, m, sq, merged_head = (ch * 40 for ch in "abcdef1")
    shapes = {
        # number: (commit_titles, merge_commit_sha, head_sha)
        9: ([a, b], m, b),  # head is the last listed commit
        3: ([c], merged_head, merged_head),  # head equals the merge commit
        5: ([a, d], sq, d),  # squash-merged
        7: ([b, d], None, d),  # open
        8: ([], None, ""),  # nothing to link
    }
    with get_session() as session:
        for number, (oids, merge, head) in shapes.items():
            pr = _db_pr(number=number, merge_commit_sha=merge)
            pr.head_sha = head
            pr.commit_titles = json.dumps([{"oid": o, "headline": "x"} for o in oids])
            session.add(pr)
        session.flush()
        rebuild_pr_commits(session.connection())

    with get_session() as session:
        for sha in (a, b, c, d, m, sq, merged_head, "9" * 40):
            got = [pr.number for pr in _linked_prs(session, sha)]
            assert got == [pr.number for pr in _linked_prs_reference(session, sha)]
        assert [pr.number for pr in _linked_prs(session, b)] == [7, 9]
        assert [pr.number for pr in _linked_prs(session, merged_head)] == [3]


# ---- _pr_dict serialization ---------------------------------------------


def test_pr_dict_includes_decoded_commit_titles_and_comments() -> None:
    pr = _db_pr(number=1, merge_commit_sha="squashsha")
    pr.commit_titles = '[{"oid": "abc123", "headline": "first", "author_name": "Jane"}]'
    pr.comments = '[{"author": "alice", "body": "lgtm", "created_at": "x"}]'

    out = _pr_dict(pr)

    assert out["commit_titles"] == [
        {"oid": "abc123", "headline": "first", "author_name": "Jane"}
    ]
    assert out["comments"] == [{"author": "alice", "body": "lgtm", "created_at": "x"}]


def test_pr_dict_malformed_commit_titles_and_comments_yield_empty_lists() -> None:
    pr = _db_pr(number=1, merge_commit_sha="squashsha")
    pr.commit_titles = "not json"
    pr.comments = "{}"  # an object, not a list

    out = _pr_dict(pr)

    assert out["commit_titles"] == []
    assert out["comments"] == []


def _db_issue(*, number: int) -> Issue:
    """A WhyGraph ``issue`` row for tests."""
    return Issue(
        number=number,
        title="An issue",
        body="Issue body.",
        state="closed",
        created_at="2025-12-01T00:00:00+00:00",
        updated_at="2026-02-01T00:00:00+00:00",
        author="reporter",
        html_url=f"https://example.com/issue/{number}",
        labels='["bug"]',
        fetched_at="2026-02-02T00:00:00+00:00",
    )


def test_evidence_for_joins_commits_prs_and_issues(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    newest, oldest = list(Repository(temp_git_repo).commits)
    with get_session() as session:
        session.add(_db_commit(oldest.sha, committed_at="2026-01-01T00:00:00+00:00"))
        session.add(_db_commit(newest.sha, committed_at="2026-02-01T00:00:00+00:00"))
        session.add(_db_pr(number=5, merge_commit_sha=newest.sha))
        session.add(_db_issue(number=9))
        session.add(PRIssueLink(pr_number=5, issue_number=9, link_kind="closes"))
        session.flush()
        rebuild_pr_commits(session.connection())

    monkeypatch.chdir(temp_git_repo)
    result = whygraph_evidence_for(path="sample.py", line_start=1, line_end=3)

    assert result["target"] == {
        "path": "sample.py",
        "line_start": 1,
        "line_end": 3,
        "qualified_name": None,
    }
    evidence = result["evidence"]
    # Newest commit first.
    assert [item["sha"] for item in evidence] == [
        newest.sha,
        oldest.sha,
    ]
    assert [pr["number"] for pr in evidence[0]["pull_requests"]] == [5]
    assert [issue["number"] for issue in evidence[0]["issues"]] == [9]
    assert evidence[0]["issues"][0]["resource"] == "whygraph://issue/9"
    # The older commit owns line 3 only — no PR/issue links.
    assert evidence[1]["pull_requests"] == []
    assert evidence[1]["issues"] == []


def test_evidence_for_skips_blamed_sha_absent_from_db(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    newest, _oldest = list(Repository(temp_git_repo).commits)
    with get_session() as session:
        # Only the newest commit is scanned; the older one is absent.
        session.add(_db_commit(newest.sha, committed_at="2026-02-01T00:00:00+00:00"))

    monkeypatch.chdir(temp_git_repo)
    result = whygraph_evidence_for(path="sample.py", line_start=1, line_end=3)

    assert [item["sha"] for item in result["evidence"]] == [newest.sha]


def test_evidence_for_errors_when_db_not_initialized(
    temp_git_repo: Path,
    whygraph_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(temp_git_repo)
    with pytest.raises(WhyGraphError, match="scan from the WhyGraph portal first"):
        whygraph_evidence_for(path="sample.py", line_start=1, line_end=3)


def test_evidence_for_rejects_missing_target() -> None:
    with pytest.raises(WhyGraphError, match="pass either"):
        whygraph_evidence_for()


# ---- lazy LLM-description backfill --------------------------------------


def _install_stub_descriptor(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Patch ``LlmDescriptor`` with a recording stub; return its diff log."""
    from whygraph.analyze import Description

    seen: list[str] = []

    class _StubDescriptor:
        @classmethod
        def from_config(cls, _cfg: object) -> "_StubDescriptor":
            return cls()

        def describe(self, diff: str, *, subject: str | None = None) -> Description:
            seen.append(diff)
            return Description(
                text="backfilled summary",
                model="stub-1",
                provider="stub",
                input_tokens=1,
                output_tokens=2,
            )

    monkeypatch.setattr("whygraph.analyze.LlmDescriptor", _StubDescriptor)
    return seen


def test_evidence_for_backfills_null_llm_description(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A commit whose ``llm_description`` is NULL gets a fresh summary
    generated, returned, and persisted to the DB."""
    newest, oldest = list(Repository(temp_git_repo).commits)
    with get_session() as session:
        # The oldest commit already has a description — must NOT be re-described.
        session.add(_db_commit(oldest.sha, committed_at="2026-01-01T00:00:00+00:00"))
        # The newest commit's description is NULL — backfill should fill it in.
        session.add(
            _db_commit(
                newest.sha,
                committed_at="2026-02-01T00:00:00+00:00",
                parent_shas=oldest.sha,
                llm_description=None,
            )
        )

    seen = _install_stub_descriptor(monkeypatch)
    monkeypatch.chdir(temp_git_repo)

    result = whygraph_evidence_for(path="sample.py", line_start=1, line_end=3)

    by_sha = {item["sha"]: item for item in result["evidence"]}
    assert by_sha[newest.sha]["llm_description"] == "backfilled summary"
    assert by_sha[oldest.sha]["llm_description"] == "Mechanical diff summary."
    # The pre-described commit was skipped — only one descriptor call total.
    assert len(seen) == 1
    # Persisted, so the next read does not re-call the LLM.
    with get_session() as session:
        row = session.get(Commit, newest.sha)
        assert row.llm_description == "backfilled summary"
        assert row.llm_description_model == "stub:stub-1"


def test_evidence_for_bulk_commit_uses_per_file_description(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bulk commit is described per-file against the queried path; the
    file-specific text is returned and cached on the file-change row, while
    the commit row keeps its cheap stub."""
    newest, oldest = list(Repository(temp_git_repo).commits)
    bulk_stub = "Bulk commit touching 50 files — per-file on demand."
    with get_session() as session:
        session.add(_db_commit(oldest.sha, committed_at="2026-01-01T00:00:00+00:00"))
        # The newest commit is "bulk" (files_changed over the default
        # threshold of 30) and carries only the stub at the commit level.
        session.add(
            _db_commit(
                newest.sha,
                committed_at="2026-02-01T00:00:00+00:00",
                parent_shas=oldest.sha,
                files_changed=50,
                llm_description=bulk_stub,
            )
        )
        # The scan recorded that the bulk commit touched sample.py.
        session.add(
            CommitFileChange(
                commit_sha=newest.sha,
                path="sample.py",
                change_type="M",
                lines_added=1,
                lines_deleted=0,
            )
        )

    seen = _install_stub_descriptor(monkeypatch)
    monkeypatch.chdir(temp_git_repo)

    result = whygraph_evidence_for(path="sample.py", line_start=1, line_end=3)

    by_sha = {item["sha"]: item for item in result["evidence"]}
    # The returned description for the bulk commit is the per-file text,
    # not the stub.
    assert by_sha[newest.sha]["llm_description"] == "backfilled summary"
    # Exactly one descriptor call, and it was scoped to sample.py.
    assert len(seen) == 1
    assert "sample.py" in seen[0]

    with get_session() as session:
        # The commit row keeps its stub — per-file text lives on the
        # file-change row instead.
        commit_row = session.get(Commit, newest.sha)
        assert commit_row.llm_description == bulk_stub
        fc = session.exec(
            select(CommitFileChange)
            .where(CommitFileChange.commit_sha == newest.sha)
            .where(CommitFileChange.path == "sample.py")
        ).first()
        assert fc.llm_description == "backfilled summary"
        assert fc.llm_description_model == "stub:stub-1"


def test_evidence_for_merges_area_history_when_blame_is_thin(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the blame-derived list has slack under ``limit``, the remainder
    is filled from ``commit_file_change`` rows — including commits that
    touched the *predecessor* path of a renamed file."""
    newest, oldest = list(Repository(temp_git_repo).commits)
    # An older commit that touched a now-renamed predecessor file. It is
    # NOT blamed because the predecessor file no longer exists at HEAD.
    predecessor_sha = "deadbeef" * 5  # 40 chars
    with get_session() as session:
        session.add(_db_commit(oldest.sha, committed_at="2026-01-01T00:00:00+00:00"))
        session.add(_db_commit(newest.sha, committed_at="2026-02-01T00:00:00+00:00"))
        session.add(
            _db_commit(
                predecessor_sha,
                subject="legacy edit",
                committed_at="2024-06-01T00:00:00+00:00",
            )
        )
        # Rename chain: legacy_sample.py → sample.py
        session.add(
            CommitFileChange(
                commit_sha=predecessor_sha,
                path="legacy_sample.py",
                change_type="M",
                renamed_from=None,
                similarity=None,
                lines_added=1,
                lines_deleted=0,
            )
        )
        session.add(
            CommitFileChange(
                commit_sha=oldest.sha,
                path="sample.py",
                change_type="R",
                renamed_from="legacy_sample.py",
                similarity=100,
                lines_added=0,
                lines_deleted=0,
            )
        )

    monkeypatch.chdir(temp_git_repo)
    result = whygraph_evidence_for(path="sample.py", line_start=1, line_end=3)

    shas = [item["sha"] for item in result["evidence"]]
    # Newest first; the predecessor-touching commit comes through the
    # area-history merge despite never appearing in blame.
    assert newest.sha in shas
    assert oldest.sha in shas
    assert predecessor_sha in shas


def test_evidence_for_does_not_duplicate_when_blame_and_area_agree(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A SHA produced by both blame and the area-history index appears once."""
    newest, oldest = list(Repository(temp_git_repo).commits)
    with get_session() as session:
        session.add(_db_commit(oldest.sha, committed_at="2026-01-01T00:00:00+00:00"))
        session.add(_db_commit(newest.sha, committed_at="2026-02-01T00:00:00+00:00"))
        # Both blamed commits also have file-change rows for sample.py.
        session.add(
            CommitFileChange(
                commit_sha=newest.sha,
                path="sample.py",
                change_type="M",
                lines_added=1,
                lines_deleted=0,
            )
        )
        session.add(
            CommitFileChange(
                commit_sha=oldest.sha,
                path="sample.py",
                change_type="A",
                lines_added=2,
                lines_deleted=0,
            )
        )

    monkeypatch.chdir(temp_git_repo)
    result = whygraph_evidence_for(path="sample.py", line_start=1, line_end=3)

    shas = [item["sha"] for item in result["evidence"]]
    assert sorted(shas) == sorted({newest.sha, oldest.sha})


def _bootstrap_repo(repo: Path) -> None:
    """Init a throwaway repo with deterministic identity configured."""
    repo.mkdir()
    _run_git(repo, "init")
    _run_git(repo, "config", "user.email", "tester@example.com")
    _run_git(repo, "config", "user.name", "Test User")
    _run_git(repo, "config", "commit.gpgsign", "false")


def _seed_commit_row(
    session,
    *,
    sha: str,
    parent_shas: str,
    subject: str,
    committed_at: str,
    refactor_score: int = 0,
) -> None:
    row = Commit(
        sha=sha,
        parent_shas=parent_shas,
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
    row.refactor_score = refactor_score
    session.add(row)


def test_evidence_for_walks_past_refactor_heavy_commit(
    tmp_path: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A boring commit between today's line and its real author is walked
    past so the original author surfaces under ``source="blame-walked"``."""
    repo = tmp_path / "repo"
    _bootstrap_repo(repo)

    sample = repo / "sample.py"
    sample.write_text("x = 1\n")
    _run_git(repo, "add", "sample.py")
    _run_git(repo, "commit", "-m", "feat: author x")
    original_sha = _run_git(repo, "rev-parse", "HEAD").strip()

    sample.write_text("x = 42\n")
    _run_git(repo, "add", "sample.py")
    _run_git(repo, "commit", "-m", "refactor: bulk-rename constants")
    boring_sha = _run_git(repo, "rev-parse", "HEAD").strip()

    with get_session() as session:
        _seed_commit_row(
            session,
            sha=original_sha,
            parent_shas="",
            subject="feat: author x",
            committed_at="2026-01-01T00:00:00+00:00",
        )
        _seed_commit_row(
            session,
            sha=boring_sha,
            parent_shas=original_sha,
            subject="refactor: bulk-rename constants",
            committed_at="2026-02-01T00:00:00+00:00",
            refactor_score=BORING_THRESHOLD + 10,
        )

    monkeypatch.chdir(repo)
    result = whygraph_evidence_for(path="sample.py", line_start=1, line_end=1)

    by_sha = {item["sha"]: item for item in result["evidence"]}
    assert by_sha[boring_sha]["source"] == "blame"
    assert original_sha in by_sha
    assert by_sha[original_sha]["source"] == "blame-walked"


def test_evidence_for_surfaces_predecessor_blame_via_rename(
    tmp_path: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rename that also significantly rewrites the file hides the original
    author from plain blame. Predecessor-blame re-blames the old path at the
    rename event's parent and surfaces the original commit anyway."""
    repo = tmp_path / "repo"
    _bootstrap_repo(repo)

    (repo / "old.py").write_text("x = 1\n")
    _run_git(repo, "add", "old.py")
    _run_git(repo, "commit", "-m", "feat: author x")
    original_sha = _run_git(repo, "rev-parse", "HEAD").strip()

    # Rename + heavy rewrite in one commit. Git's blame -M -C similarity
    # detector should NOT follow the rename back because the contents are
    # essentially different.
    _run_git(repo, "rm", "old.py")
    (repo / "new.py").write_text(
        "# completely different file\n"
        "def fetch_users():\n"
        "    return database.query('SELECT * FROM users')\n"
    )
    _run_git(repo, "add", "new.py")
    _run_git(repo, "commit", "-m", "refactor: replace constant with users module")
    rewrite_sha = _run_git(repo, "rev-parse", "HEAD").strip()

    with get_session() as session:
        _seed_commit_row(
            session,
            sha=original_sha,
            parent_shas="",
            subject="feat: author x",
            committed_at="2026-01-01T00:00:00+00:00",
        )
        _seed_commit_row(
            session,
            sha=rewrite_sha,
            parent_shas=original_sha,
            subject="refactor: replace constant with users module",
            committed_at="2026-02-01T00:00:00+00:00",
        )
        # An explicit rename record drives predecessor-blame even though
        # git's blame -M -C wouldn't follow the move on its own.
        session.add(
            CommitFileChange(
                commit_sha=rewrite_sha,
                path="new.py",
                change_type="R",
                renamed_from="old.py",
                similarity=10,
                lines_added=3,
                lines_deleted=1,
            )
        )

    monkeypatch.chdir(repo)
    result = whygraph_evidence_for(path="new.py", line_start=1, line_end=1)

    sources = {item["sha"]: item["source"] for item in result["evidence"]}
    assert original_sha in sources
    assert sources[original_sha] == "predecessor-blame"


def test_evidence_for_silent_noop_when_analyze_misconfigured(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Misconfigured analyze provider must not blow up the evidence response —
    the JSON simply keeps ``llm_description: null``."""
    from whygraph.services.llm import LlmError

    newest, oldest = list(Repository(temp_git_repo).commits)
    with get_session() as session:
        session.add(
            _db_commit(
                oldest.sha,
                committed_at="2026-01-01T00:00:00+00:00",
                llm_description=None,
            )
        )
        session.add(
            _db_commit(
                newest.sha,
                committed_at="2026-02-01T00:00:00+00:00",
                parent_shas=oldest.sha,
                llm_description=None,
            )
        )

    class _AlwaysFails:
        @classmethod
        def from_config(cls, _cfg: object):
            raise LlmError("no provider configured")

    monkeypatch.setattr("whygraph.analyze.LlmDescriptor", _AlwaysFails)
    monkeypatch.chdir(temp_git_repo)

    result = whygraph_evidence_for(path="sample.py", line_start=1, line_end=3)

    for item in result["evidence"]:
        assert item["llm_description"] is None
    with get_session() as session:
        for sha in (newest.sha, oldest.sha):
            assert session.get(Commit, sha).llm_description is None


# ---- result budget: detail, describe, the bounded backfill (plan 5.4) ------


def _seed_pr_world(repo_root: Path) -> tuple[str, str]:
    """Both commits scanned; the newest in PR #5 (long discussion) closing #9."""
    import json

    newest, oldest = list(Repository(repo_root).commits)
    pr = _db_pr(number=5, merge_commit_sha=newest.sha)
    pr.comments = json.dumps(
        [{"author": "alice", "body": "x" * 600, "created_at": "t"}]
        + [{"author": "bob", "body": f"c{n}", "created_at": "t"} for n in range(21)]
    )
    pr.commit_titles = json.dumps(
        [{"oid": f"oid{n}", "headline": f"h{n}", "author_name": "J"} for n in range(31)]
    )
    with get_session() as session:
        session.add(_db_commit(oldest.sha, committed_at="2026-01-01T00:00:00+00:00"))
        session.add(_db_commit(newest.sha, committed_at="2026-02-01T00:00:00+00:00"))
        session.add(pr)
        session.add(_db_issue(number=9))
        session.add(PRIssueLink(pr_number=5, issue_number=9, link_kind="closes"))
        session.flush()
        rebuild_pr_commits(session.connection())
    return newest.sha, oldest.sha


def test_evidence_for_defaults_to_the_compact_shape(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    newest, _ = _seed_pr_world(temp_git_repo)
    monkeypatch.chdir(temp_git_repo)

    result = whygraph_evidence_for(path="sample.py", line_start=1, line_end=3)

    assert set(result) == {"target", "evidence", "describing"}
    assert result["describing"] == 0
    item = result["evidence"][0]
    assert list(item) == [
        "sha",
        "llm_description",
        "subject",
        "author",
        "date",
        "lines",
        "source",
        "pull_requests",
        "issues",
    ]
    assert (item["sha"], item["author"]) == (newest, "Test User")
    assert item["date"] == "2026-02-01T00:00:00+00:00"
    assert item["pull_requests"] == [
        {
            "number": 5,
            "title": "A pull request",
            "html_url": "https://example.com/pr/5",
            "resource": "whygraph://pr/5",
        }
    ]
    assert item["issues"] == [
        {
            "number": 9,
            "title": "An issue",
            "html_url": "https://example.com/issue/9",
            "resource": "whygraph://issue/9",
        }
    ]
    blob = json.dumps(result)
    for prose in ("PR body.", "Issue body.", "x" * 50, "oid0", '"text"'):
        assert prose not in blob


def test_evidence_for_full_groups_prose_under_text_and_caps_it(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    newest, oldest = _seed_pr_world(temp_git_repo)
    monkeypatch.chdir(temp_git_repo)

    result = whygraph_evidence_for(
        path="sample.py", line_start=1, line_end=3, detail="full"
    )

    assert set(result) == {
        "target",
        "evidence",
        "describing",
        "pull_requests",
        "issues",
    }
    by_sha = {item["sha"]: item for item in result["evidence"]}
    item = by_sha[newest]
    assert item["text"] == {"body": ""}
    # The item carries only the link refs, the same as compact.
    assert item["pull_requests"] == [
        {
            "number": 5,
            "title": "A pull request",
            "html_url": "https://example.com/pr/5",
            "resource": "whygraph://pr/5",
        }
    ]
    assert item["issues"][0]["resource"] == "whygraph://issue/9"
    assert "text" not in item["issues"][0]
    # The prose lives once, in the top-level maps keyed by number.
    pr = result["pull_requests"]["5"]
    assert pr["text"]["body"] == "PR body."
    comments = pr["text"]["comments"]
    assert len(comments) == 20  # pr_discussion_max_comments
    assert comments[0]["body"] == "x" * 500 + "..."  # pr_comment_max_chars
    assert comments[1] == {"author": "bob", "body": "c0", "created_at": "t"}
    assert len(pr["commit_titles"]) == 30  # pr_roster_max_commits
    assert pr["omitted"] == {
        "comments": 2,
        "commit_titles": 1,
        "body_chars": 0,
        "review_summaries": 0,
        "review_comments": 0,
        "review_threads_elsewhere": 0,
    }
    assert result["issues"] == {"9": {"text": {"body": "Issue body.", "comments": []}}}
    # A commit with no PR has nothing to omit.
    assert by_sha[oldest]["pull_requests"] == []


def test_full_pr_without_clipping_carries_no_omitted() -> None:
    from whygraph.mcp.evidence import _evidence_dict, shape_evidence
    from whygraph.analyze import CommitEvidence

    commit = _db_commit("abc", committed_at="2026-01-01T00:00:00+00:00")
    pr = _db_pr(number=1, merge_commit_sha="abc")
    pr.comments = '[{"author": "a", "body": "ok", "created_at": "t"}]'
    item = _evidence_dict(CommitEvidence(commit=commit, pull_requests=(pr,)))

    shaped = shape_evidence([item], "full")

    assert "omitted" not in shaped["pull_requests"]["1"]
    assert shaped["pull_requests"]["1"]["text"]["comments"][0]["body"] == "ok"
    assert shaped["evidence"][0]["lines"] is None  # no lines: null, not missing


def test_full_emits_a_shared_pr_once_and_both_items_point_at_it(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    newest, oldest = list(Repository(temp_git_repo).commits)
    pr = _db_pr(number=5, merge_commit_sha=newest.sha)
    pr.commit_titles = json.dumps(
        [
            {"oid": oldest.sha, "headline": "first", "author_name": "J"},
            {"oid": newest.sha, "headline": "second", "author_name": "J"},
        ]
    )
    pr.body = "The one PR body."
    with get_session() as session:
        session.add(_db_commit(oldest.sha, committed_at="2026-01-01T00:00:00+00:00"))
        session.add(_db_commit(newest.sha, committed_at="2026-02-01T00:00:00+00:00"))
        session.add(pr)
        session.add(_db_issue(number=9))
        session.add(PRIssueLink(pr_number=5, issue_number=9, link_kind="closes"))
        session.flush()
        rebuild_pr_commits(session.connection())
    monkeypatch.chdir(temp_git_repo)

    result = whygraph_evidence_for(
        path="sample.py", line_start=1, line_end=3, detail="full"
    )

    assert len(result["evidence"]) == 2
    for item in result["evidence"]:
        assert [p["resource"] for p in item["pull_requests"]] == ["whygraph://pr/5"]
        assert [i["resource"] for i in item["issues"]] == ["whygraph://issue/9"]
    assert list(result["pull_requests"]) == ["5"]
    assert list(result["issues"]) == ["9"]
    blob = json.dumps(result)
    assert blob.count("The one PR body.") == 1
    assert blob.count("Issue body.") == 1
    assert blob.count('"headline": "first"') == 1


def test_full_caps_pr_and_issue_bodies() -> None:
    from whygraph.analyze import CommitEvidence
    from whygraph.mcp.evidence import (
        PROSE_BODY_MAX_CHARS,
        _evidence_dict,
        shape_evidence,
    )

    commit = _db_commit("abc", committed_at="2026-01-01T00:00:00+00:00")
    commit.body = "c" * (PROSE_BODY_MAX_CHARS + 10)
    pr = _db_pr(number=1, merge_commit_sha="abc")
    pr.body = "p" * (PROSE_BODY_MAX_CHARS + 7)
    issue = _db_issue(number=2)
    issue.body = "i" * (PROSE_BODY_MAX_CHARS + 3)
    item = _evidence_dict(
        CommitEvidence(commit=commit, pull_requests=(pr,), issues=(issue,))
    )

    shaped = shape_evidence([item], "full")

    pr_out = shaped["pull_requests"]["1"]
    assert pr_out["text"]["body"] == "p" * PROSE_BODY_MAX_CHARS + "..."
    assert pr_out["omitted"] == {
        "comments": 0,
        "commit_titles": 0,
        "body_chars": 7,
        "review_summaries": 0,
        "review_comments": 0,
        "review_threads_elsewhere": 0,
    }
    issue_out = shaped["issues"]["2"]
    assert issue_out["text"]["body"] == "i" * PROSE_BODY_MAX_CHARS + "..."
    assert issue_out["omitted"] == {"body_chars": 3, "comments": 0}
    # The commit body is unique per item and stays whole.
    assert shaped["evidence"][0]["text"]["body"] == commit.body


def test_full_keeps_the_first_entry_for_a_repeated_number() -> None:
    from whygraph.mcp.evidence import shape_evidence

    first = {"commit": {"sha": "a"}, "pull_requests": [{"number": 3, "body": "one"}]}
    second = {"commit": {"sha": "b"}, "pull_requests": [{"number": 3, "body": "two"}]}

    shaped = shape_evidence([first, second], "full")

    assert shaped["pull_requests"]["3"]["text"]["body"] == "one"


def test_compact_shape_evidence_adds_no_maps() -> None:
    from whygraph.mcp.evidence import shape_evidence

    item = {"commit": {"sha": "a"}, "pull_requests": [{"number": 3, "body": "x"}]}

    assert set(shape_evidence([item])) == {"evidence"}


def test_the_evidence_tools_default_to_ten_items() -> None:
    import asyncio
    import inspect

    from whygraph.mcp.area_history import whygraph_area_history
    from whygraph.mcp.server import mcp

    for tool in (whygraph_evidence_for, whygraph_area_history):
        params = inspect.signature(tool).parameters
        assert params["limit"].default == 10
        assert (params["detail"].default, params["describe"].default) == (
            "compact",
            True,
        )
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    for name in ("whygraph_evidence_for", "whygraph_area_history"):
        props = tools[name].inputSchema["properties"]
        assert props["limit"]["default"] == 10
        assert props["detail"]["enum"] == ["compact", "full"]
        assert props["describe"]["default"] is True


def test_describe_false_never_calls_an_llm_and_reports_describing(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    newest, oldest = list(Repository(temp_git_repo).commits)
    with get_session() as session:
        for sha, at in ((oldest.sha, "2026-01-01"), (newest.sha, "2026-02-01")):
            session.add(
                _db_commit(
                    sha, committed_at=f"{at}T00:00:00+00:00", llm_description=None
                )
            )

    class _Refuse:
        @classmethod
        def from_config(cls, _cfg: object) -> None:
            raise AssertionError("an LLM client was built")

    monkeypatch.setattr("whygraph.analyze.LlmDescriptor", _Refuse)
    monkeypatch.chdir(temp_git_repo)

    result = whygraph_evidence_for(
        path="sample.py", line_start=1, line_end=3, describe=False
    )

    assert result["describing"] == 2
    assert all(item["llm_description"] is None for item in result["evidence"])


def _undescribed(count: int, *, files_changed: int = 1) -> list:
    """``count`` undescribed in-memory evidence items, newest first."""
    from whygraph.analyze import CommitEvidence

    return [
        CommitEvidence(
            commit=_db_commit(
                f"sha{n}",
                committed_at=f"2026-01-{30 - n:02d}T00:00:00+00:00",
                files_changed=files_changed,
                llm_description=None,
            )
        )
        for n in range(count)
    ]


class _FakeLlm:
    """What the fakes of :func:`_fake_backfill` record and how they behave.

    ``described`` lists each ``describe()`` call's SHA, in call order;
    ``peak`` is the most calls running at once. ``diffs`` maps a SHA to its
    diff (``""`` is an empty diff) or an exception the diff raises;
    ``errors`` maps a SHA to an exception ``describe()`` raises.
    """

    def __init__(self, sleep: float) -> None:
        import threading

        self.sleep = sleep
        self.described: list[str] = []
        self.projects: list[str | None] = []
        self.diffs: dict[str, object] = {}
        self.errors: dict[str, BaseException] = {}
        self.started = threading.Event()
        self.running = 0
        self.peak = 0
        self.lock = threading.Lock()

    def diff(self, sha: str) -> str:
        value = self.diffs.get(sha, "diff")
        if isinstance(value, BaseException):
            raise value
        return str(value)

    def describe(self, sha: str):  # noqa: ANN201
        import time

        from whygraph.analyze import Description
        from whygraph.core.context import current_project

        with self.lock:
            self.running += 1
            self.peak = max(self.peak, self.running)
            self.described.append(sha)
            ctx = current_project()
            self.projects.append(None if ctx is None else ctx.slug)
        self.started.set()
        try:
            time.sleep(self.sleep)
            if sha in self.errors:
                raise self.errors[sha]
            return Description(text=f"described {sha}", model="m", provider="fake")
        finally:
            with self.lock:
                self.running -= 1


def _fake_backfill(monkeypatch: pytest.MonkeyPatch, *, sleep: float = 0.0) -> _FakeLlm:
    """Stub the descriptor and the two ``backfill_*`` recipes, minus git.

    The fakes follow the real recipes: their own empty-diff check, then
    ``descriptor.describe(...)`` (the backfill's guard), then the DB write
    and the local row. ``describe`` records the commit's SHA.
    """
    import whygraph.analyze as analyze_pkg
    from whygraph.mcp import evidence as ev

    llm = _FakeLlm(sleep)

    class _Descriptor:
        @classmethod
        def from_config(cls, _cfg: object) -> "_Descriptor":
            return cls()

        def describe(self, diff: str, *, subject: str | None = None):  # noqa: ANN201
            return llm.describe(str(subject))

    def backfill_commit(commit, *, repository, descriptor) -> bool:  # noqa: ANN001
        if commit.llm_description is not None:
            return False
        if not llm.diff(commit.sha).strip():
            return False
        text = descriptor.describe("diff", subject=commit.sha).text
        with get_session() as session:
            row = session.get(Commit, commit.sha)
            if row is not None:
                row.llm_description = text
        commit.llm_description = text
        return True

    def backfill_file(commit, path, *, repository, descriptor) -> str | None:  # noqa: ANN001
        cached = ev._cached_file_description(commit.sha, path)
        if cached is not None:
            return cached
        if not llm.diff(commit.sha).strip():
            return None
        text = descriptor.describe("diff", subject=commit.sha).text
        with get_session() as session:
            for row in session.exec(
                select(CommitFileChange).where(
                    CommitFileChange.commit_sha == commit.sha,
                    CommitFileChange.path == path,
                )
            ):
                row.llm_description = text
        return text

    monkeypatch.setattr(analyze_pkg, "LlmDescriptor", _Descriptor)
    monkeypatch.setattr(analyze_pkg, "backfill_commit_description", backfill_commit)
    monkeypatch.setattr(analyze_pkg, "backfill_file_description", backfill_file)
    return llm


def _join_workers() -> None:
    """Wait for the tracked describe threads, leaving the claims as they are."""
    from whygraph.mcp import evidence as ev

    for thread in list(ev._threads):
        thread.join(5)


def _released() -> bool:
    """Once the workers ended: no claim is held and every slot is free."""
    from whygraph.mcp import evidence as ev

    _join_workers()
    return ev._claims == set() and ev._DESCRIBE_SLOTS._value == 8  # type: ignore[attr-defined]


def test_backfill_describes_at_most_five_commits_newest_first(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.mcp import evidence as ev

    assert (ev.MAX_BACKFILL_PER_CALL, ev.BACKFILL_WALL_SEC) == (5, 20)
    llm = _fake_backfill(monkeypatch)
    monkeypatch.chdir(temp_git_repo)
    items = _undescribed(7)
    started: list[int] = []

    outcome = ev.backfill_evidence_descriptions(
        items, target_path="sample.py", workers=1, on_start=started.append
    )

    assert llm.described == [f"sha{n}" for n in range(5)]
    assert (outcome.left, outcome.described, started) == (2, 5, [5])
    assert outcome.waiting == {"sha5", "sha6"}
    assert [i.commit.llm_description for i in items[5:]] == [None, None]


def test_backfill_starts_no_description_past_the_wall_clock(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow descriptor: the wall returns the call; a running describe finishes."""
    from whygraph.mcp import evidence as ev

    llm = _fake_backfill(monkeypatch, sleep=0.3)
    monkeypatch.chdir(temp_git_repo)

    outcome = ev.backfill_evidence_descriptions(
        _undescribed(4), target_path="sample.py", wall_sec=0.45, workers=1
    )

    # sha1 was still running at the wall: waiting, but it finishes.
    assert outcome.left == 3
    assert outcome.waiting == {"sha1", "sha2", "sha3"}
    assert ev.drain_describes(timeout=5)
    assert llm.described == ["sha0", "sha1"]


def test_evidence_for_reports_what_the_bound_left(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.mcp import evidence as ev

    newest, oldest = list(Repository(temp_git_repo).commits)
    with get_session() as session:
        for sha, at in ((oldest.sha, "2026-01-01"), (newest.sha, "2026-02-01")):
            session.add(
                _db_commit(
                    sha, committed_at=f"{at}T00:00:00+00:00", llm_description=None
                )
            )
    llm = _fake_backfill(monkeypatch)
    monkeypatch.setattr(ev, "MAX_BACKFILL_PER_CALL", 1)
    monkeypatch.chdir(temp_git_repo)

    result = whygraph_evidence_for(path="sample.py", line_start=1, line_end=3)

    assert llm.described == [newest.sha]  # newest first
    assert result["describing"] == 1
    # Acceptance 7: the tool starts no background work.
    assert ev._threads == set()


# ---- plan 49 section 4.1: classification ----------------------------------


def test_backfill_classifies_each_result(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty diff and GitError are terminal; AnalyzeError and a diff timeout wait."""
    from whygraph.analyze import AnalyzeError
    from whygraph.mcp import evidence as ev
    from whygraph.services.git import GitError

    llm = _fake_backfill(monkeypatch)
    llm.diffs = {
        "sha1": "",
        "sha2": GitError("bad object"),
        "sha3": subprocess.TimeoutExpired(["git", "diff"], 1),
    }
    llm.errors = {"sha4": AnalyzeError("provider failed")}
    monkeypatch.chdir(temp_git_repo)
    asked: list[bool] = []

    outcome = ev.backfill_evidence_descriptions(
        _undescribed(5),
        target_path="sample.py",
        max_commits=5,
        workers=1,
        allow=lambda: asked.append(True) or True,
    )

    assert outcome.described == 1
    assert outcome.terminal == {"sha1", "sha2"}
    assert outcome.waiting == {"sha3", "sha4"}
    # Only the two commits that reached an LLM call asked the budget.
    assert llm.described == ["sha0", "sha4"]
    assert len(asked) == 2
    assert _released()


def test_a_bulk_commit_off_the_path_is_terminal(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.mcp import evidence as ev

    llm = _fake_backfill(monkeypatch)
    llm.diffs = {"sha0": ""}
    monkeypatch.chdir(temp_git_repo)
    items = _undescribed(1, files_changed=500)

    outcome = ev.backfill_evidence_descriptions(items, target_path="sample.py")

    assert (outcome.terminal, outcome.waiting, llm.described) == ({"sha0"}, set(), [])


def test_real_recipes_classify_an_empty_diff_and_a_bad_object_as_terminal(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real ``backfill_*`` recipes: no LLM call and no ``allow()`` for either."""
    from whygraph.analyze import CommitEvidence
    from whygraph.mcp import evidence as ev

    _run_git(temp_git_repo, "commit", "--allow-empty", "-m", "empty")
    empty = _run_git(temp_git_repo, "rev-parse", "HEAD").strip()
    parent = _run_git(temp_git_repo, "rev-parse", "HEAD~1").strip()
    with get_session() as session:
        session.add(
            _db_commit(
                empty,
                committed_at="2026-03-01T00:00:00+00:00",
                parent_shas=parent,
                llm_description=None,
            )
        )
    seen = _install_stub_descriptor(monkeypatch)
    monkeypatch.chdir(temp_git_repo)
    asked: list[bool] = []
    items = [
        CommitEvidence(
            commit=_db_commit(
                empty,
                committed_at="2026-03-01T00:00:00+00:00",
                parent_shas=parent,
                llm_description=None,
            )
        ),
        *_undescribed(1),  # "sha0" is no git object
    ]

    outcome = ev.backfill_evidence_descriptions(
        items, target_path="sample.py", allow=lambda: asked.append(True) or True
    )

    assert outcome.terminal == {empty, "sha0"}
    assert (outcome.left, seen, asked) == (0, [], [])


def test_rejected_credentials_stop_the_queue(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.analyze import AnalyzeError
    from whygraph.mcp import evidence as ev
    from whygraph.services.llm import LlmAuthError

    llm = _fake_backfill(monkeypatch)
    rejected = AnalyzeError("describe failed")
    rejected.__cause__ = LlmAuthError("invalid key")
    llm.errors = {"sha0": rejected}
    monkeypatch.chdir(temp_git_repo)

    outcome = ev.backfill_evidence_descriptions(
        _undescribed(3), target_path="sample.py", workers=1
    )

    assert llm.described == ["sha0"]
    assert outcome.waiting == {"sha0", "sha1", "sha2"}


# ---- plan 49 section 4.1: the guard's refusals -----------------------------


class _BlockedSink:
    """A usage sink whose hard-stopped budget is spent after ``after`` checks."""

    def __init__(self, *, after: int = 0) -> None:
        from whygraph.core.usage import UsageScope

        self.scope = UsageScope(source="chat")
        self.after = after
        self.checks = 0

    def record(self, rec: object) -> None:
        pass

    def blocked_scope(self) -> str | None:
        self.checks += 1
        return "member" if self.checks > self.after else None


def test_a_spent_budget_leaves_the_rest_waiting(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guard asks the sink before each LLM call (M2f-2 plan section 4.7)."""
    from whygraph.core.usage import use_usage_sink
    from whygraph.mcp import evidence as ev

    llm = _fake_backfill(monkeypatch)
    monkeypatch.chdir(temp_git_repo)

    # Open for the first check, spent from the second on.
    with use_usage_sink(_BlockedSink(after=1)):
        outcome = ev.backfill_evidence_descriptions(
            _undescribed(3), target_path="sample.py", workers=1
        )

    assert llm.described == ["sha0"]
    assert (outcome.described, outcome.waiting) == (1, {"sha1", "sha2"})
    assert outcome.terminal == set()
    assert _released()


def test_the_bound_refuses_past_max_commits(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.mcp import evidence as ev

    llm = _fake_backfill(monkeypatch, sleep=0.1)
    monkeypatch.chdir(temp_git_repo)

    outcome = ev.backfill_evidence_descriptions(
        _undescribed(5), target_path="sample.py", max_commits=2, workers=4
    )

    assert len(llm.described) == 2
    assert (outcome.described, outcome.left, outcome.terminal) == (2, 3, set())
    assert _released()


def test_allow_refusal_leaves_the_commit_waiting(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.mcp import evidence as ev

    llm = _fake_backfill(monkeypatch)
    monkeypatch.chdir(temp_git_repo)
    answers = iter([True, False])

    outcome = ev.backfill_evidence_descriptions(
        _undescribed(2),
        target_path="sample.py",
        workers=1,
        allow=lambda: next(answers),
    )

    assert llm.described == ["sha0"]
    assert (outcome.waiting, outcome.terminal) == ({"sha1"}, set())
    assert _released()


def test_a_held_claim_times_out_into_waiting(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.mcp import evidence as ev

    llm = _fake_backfill(monkeypatch)
    monkeypatch.chdir(temp_git_repo)
    held = (whygraph_db_initialized.resolve(), "sha0", None)
    ev._claims.add(held)
    try:
        outcome = ev.backfill_evidence_descriptions(
            _undescribed(1), target_path="sample.py", wall_sec=0.3
        )
        _join_workers()
    finally:
        ev._claims.discard(held)

    assert (outcome.waiting, outcome.terminal, llm.described) == ({"sha0"}, set(), [])
    assert _released()


def test_a_slot_timeout_leaves_the_commit_waiting(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    from whygraph.mcp import evidence as ev

    llm = _fake_backfill(monkeypatch)
    monkeypatch.chdir(temp_git_repo)
    full = threading.BoundedSemaphore(1)
    assert full.acquire()
    monkeypatch.setattr(ev, "_DESCRIBE_SLOTS", full)

    outcome = ev.backfill_evidence_descriptions(
        _undescribed(1), target_path="sample.py", wall_sec=0.3
    )

    _join_workers()
    assert (outcome.waiting, outcome.terminal, llm.described) == ({"sha0"}, set(), [])
    assert ev._claims == set()
    full.release()  # the guard released nothing it did not take


def test_a_stored_description_is_applied_without_allow(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guard's re-read: another caller described it, so no budget is asked."""
    from whygraph.mcp import evidence as ev

    with get_session() as session:
        session.add(
            _db_commit(
                "sha0",
                committed_at="2026-01-30T00:00:00+00:00",
                llm_description="written meanwhile",
            )
        )
    llm = _fake_backfill(monkeypatch)
    monkeypatch.chdir(temp_git_repo)
    asked: list[bool] = []
    items = _undescribed(1)  # the local row still has no description

    outcome = ev.backfill_evidence_descriptions(
        items, target_path="sample.py", allow=lambda: asked.append(True) or True
    )

    assert (outcome.described, outcome.left, llm.described, asked) == (1, 0, [], [])
    assert items[0].commit.llm_description == "written meanwhile"
    assert _released()


# ---- plan 49 section 4.1: parallel workers, claims -------------------------


def test_parallel_workers_describe_all_under_the_project_context(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.core.config import Config
    from whygraph.core.context import ProjectContext, use_project
    from whygraph.mcp import evidence as ev

    llm = _fake_backfill(monkeypatch, sleep=0.05)
    ctx = ProjectContext(
        slug="parallel",
        root=temp_git_repo,
        config=Config(whygraph_db=whygraph_db_initialized),
    )

    with use_project(ctx):
        outcome = ev.backfill_evidence_descriptions(
            _undescribed(8), target_path="sample.py", max_commits=8, workers=4
        )

    assert (outcome.described, outcome.left) == (8, 0)
    assert sorted(llm.described) == sorted(f"sha{n}" for n in range(8))
    assert llm.projects == ["parallel"] * 8
    assert llm.peak <= 4


def test_the_default_pool_size_is_analyze_max_workers(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.core import get_config
    from whygraph.mcp import evidence as ev

    llm = _fake_backfill(monkeypatch, sleep=0.2)
    monkeypatch.chdir(temp_git_repo)

    outcome = ev.backfill_evidence_descriptions(
        _undescribed(8), target_path="sample.py", max_commits=8
    )

    assert outcome.left == 0
    assert llm.peak == get_config().analyze.max_workers


def _seed_undescribed(count: int, *, files_changed: int = 1) -> None:
    """DB rows for :func:`_undescribed`'s SHAs, undescribed, touching sample.py."""
    from whygraph.analyze import bulk_commit_stub

    with get_session() as session:
        for item in _undescribed(count, files_changed=files_changed):
            commit = item.commit
            if files_changed > 1:
                commit.llm_description = bulk_commit_stub(files_changed)
            session.add(commit)
            session.add(
                CommitFileChange(
                    commit_sha=commit.sha,
                    path="sample.py",
                    change_type="M",
                    lines_added=1,
                    lines_deleted=0,
                )
            )


def _in_parallel(*calls) -> list:  # noqa: ANN002
    """Run each call on its own thread (one shared global config); their results."""
    import threading

    results: list = [None] * len(calls)

    def run(index: int) -> None:
        results[index] = calls[index]()

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(calls))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    return results


def test_two_callers_on_the_same_commits_describe_each_once(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The claim: the second caller waits, re-reads, and copies the text."""
    from whygraph.mcp import evidence as ev

    _seed_undescribed(4)
    llm = _fake_backfill(monkeypatch, sleep=0.2)
    monkeypatch.chdir(temp_git_repo)
    first, second = _undescribed(4), _undescribed(4)

    outcomes = _in_parallel(
        lambda: ev.backfill_evidence_descriptions(
            first, target_path="sample.py", workers=4
        ),
        lambda: ev.backfill_evidence_descriptions(
            second, target_path="sample.py", workers=4
        ),
    )

    assert sorted(llm.described) == [f"sha{n}" for n in range(4)]
    assert [o.left for o in outcomes] == [0, 0]
    for items in (first, second):
        assert [i.commit.llm_description for i in items] == [
            f"described sha{n}" for n in range(4)
        ]
    assert _released()


@pytest.mark.parametrize("bulk", [False, True])
def test_a_claim_waiter_copies_the_stored_text_onto_its_row(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
    bulk: bool,
) -> None:
    """Normal commit: the commit's text; bulk commit: the per-file text, not the stub."""
    from whygraph.mcp import evidence as ev

    files = 500 if bulk else 1
    _seed_undescribed(1, files_changed=files)
    llm = _fake_backfill(monkeypatch, sleep=0.3)
    monkeypatch.chdir(temp_git_repo)
    first, second = (
        _undescribed(1, files_changed=files),
        _undescribed(1, files_changed=files),
    )
    if bulk:
        for items in (first, second):
            items[0].commit.llm_description = "stub"

    def late_second():  # noqa: ANN202
        # Start once the first caller's describe is running, so this one
        # passes its own cache check and waits on the claim.
        assert llm.started.wait(5)
        return ev.backfill_evidence_descriptions(second, target_path="sample.py")

    outcomes = _in_parallel(
        lambda: ev.backfill_evidence_descriptions(first, target_path="sample.py"),
        late_second,
    )

    assert llm.described == ["sha0"]
    assert [(o.described, o.left) for o in outcomes] == [(1, 0), (1, 0)]
    assert first[0].commit.llm_description == "described sha0"
    assert second[0].commit.llm_description == "described sha0"
    if bulk:
        assert ev._cached_file_description("sha0", "sample.py") == "described sha0"
        with get_session() as session:
            assert session.get(Commit, "sha0").llm_description != "described sha0"


def test_stop_describes_stops_pulling_and_drops_a_late_result(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.mcp import evidence as ev

    _seed_undescribed(3)
    llm = _fake_backfill(monkeypatch, sleep=0.3)
    monkeypatch.chdir(temp_git_repo)

    def stop_soon():  # noqa: ANN202
        assert llm.started.wait(5)
        ev.stop_describes(whygraph_db_initialized)

    outcome, _ = _in_parallel(
        lambda: ev.backfill_evidence_descriptions(
            _undescribed(3), target_path="sample.py", workers=1
        ),
        stop_soon,
    )

    assert llm.described == ["sha0"]
    assert outcome.waiting == {"sha0", "sha1", "sha2"}
    with get_session() as session:
        assert session.get(Commit, "sha0").llm_description is None
    # A later call gets a fresh event (a re-added project works).
    again = ev.backfill_evidence_descriptions(_undescribed(1), target_path="sample.py")
    assert again.left == 0


# ---- plan 49 Step 7: the core rules cover the collector (acceptance 11) ----

_CORE_SOURCES = frozenset({"blame", "predecessor-blame", "area"})
"""The evidence sources the core rules must cover (walk-past and pr-origin may miss)."""

_BULK_FILES = 3
"""The fixture's bulk threshold: a commit touching more files than this is bulk."""


def _commit_files(root: Path, message: str, files: dict[str, str | bytes]) -> str:
    """Write ``files`` (text or raw bytes), commit them, and return the SHA."""
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content)
        _run_git(root, "add", "--", rel)
    _run_git(root, "commit", "-q", "-m", message)
    return _run_git(root, "rev-parse", "HEAD").strip()


def _numbered(prefix: str, count: int, *, changed: range = range(0)) -> str:
    """``count`` distinct lines; the ones in ``changed`` carry an edit."""
    return "".join(
        f"{prefix}{i} = {i}{' * 2' if i in changed else ''}\n"
        for i in range(1, count + 1)
    )


def _build_core_fixture(root: Path) -> dict[str, str]:
    """A repo with a shrinking rename, a bulk commit, a merge, ignore-revs,
    a squash merge and a Latin-1 file, all on ``main``."""
    _bootstrap_repo(root)
    _run_git(root, "checkout", "-q", "-b", "main")
    sha: dict[str, str] = {}
    sha["init"] = _commit_files(
        root,
        "feat: initial layout",
        {
            "lib/old_util.py": _numbered("u", 30),
            "app.py": _numbered("x", 10),
            "notes.txt": "one\ntwo\nthree\n",
            "legacy.txt": b"caf\xe9\nna\xefve\n",
        },
    )
    sha["tail"] = _commit_files(
        root,
        "fix: the tail of the util module",
        {"lib/old_util.py": _numbered("u", 30, changed=range(20, 26))},
    )
    # A rename that keeps only the first 18 lines: the predecessor is longer
    # than the file, so only a ``line_end > n`` target reaches ``tail``.
    _run_git(root, "mv", "lib/old_util.py", "lib/util.py")
    sha["rename"] = _commit_files(
        root, "refactor: move util", {"lib/util.py": _numbered("u", 18)}
    )
    sha["bulk"] = _commit_files(
        root,
        "chore: generated files",
        {
            **{f"gen/g{i}.txt": f"generated {i}\n" for i in range(_BULK_FILES + 1)},
            "app.py": _numbered("x", 10).replace("x1 = 1", "x1 = 100"),
        },
    )
    _run_git(root, "checkout", "-q", "-b", "topic")
    sha["topic"] = _commit_files(
        root,
        "feat: topic edit",
        {"app.py": (root / "app.py").read_text().replace("x5 = 5", "x5 = 55")},
    )
    _run_git(root, "checkout", "-q", "main")
    sha["side"] = _commit_files(
        root, "docs: four", {"notes.txt": "one\ntwo\nthree\nfour\n"}
    )
    _run_git(root, "merge", "-q", "--no-ff", "-m", "merge topic", "topic")
    sha["merge"] = _run_git(root, "rev-parse", "HEAD").strip()
    sha["noise"] = _commit_files(
        root,
        "style: annotate x8",
        {"app.py": (root / "app.py").read_text().replace("x8 = 8", "x8 = 8  # noqa")},
    )
    sha["ignore"] = _commit_files(
        root, "chore: ignore the noise", {".git-blame-ignore-revs": f"{sha['noise']}\n"}
    )
    _run_git(root, "checkout", "-q", "-b", "sq")
    util = root / "lib" / "util.py"
    _commit_files(
        root, "wip 1", {"lib/util.py": util.read_text().replace("u2 = 2", "u2 = 22")}
    )
    _commit_files(
        root, "wip 2", {"lib/util.py": util.read_text().replace("u3 = 3", "u3 = 33")}
    )
    _run_git(root, "checkout", "-q", "main")
    _run_git(root, "merge", "-q", "--squash", "sq")
    _run_git(root, "commit", "-q", "-m", "feat: squashed util edits")
    sha["squash"] = _run_git(root, "rev-parse", "HEAD").strip()
    return sha


def _scan_fixture(root: Path) -> None:
    """Record the fixture's history the way a scan does."""
    from rich.progress import Progress

    from whygraph.scan.git_crawler import GitCrawler

    crawler = GitCrawler(Progress(), repository=Repository(root, default_branch="main"))
    crawler.run()
    assert crawler.error is None


def _core_pass(root: Path) -> set[str]:
    """Record the history, run one complete core pass, and return ``core_commit``.

    Step 8's oracle (plan 49 section 9 item 12): the core set the scan
    stored, with the fixture's bulk threshold.
    """
    from rich.progress import Progress

    from whygraph.db.models import CoreCommit
    from whygraph.scan.core_crawler import CoreCrawler

    _scan_fixture(root)
    crawler = CoreCrawler(
        Progress(),
        repository=Repository(root, default_branch="main"),
        large_commit_file_count=_BULK_FILES,
        wall_sec=None,
    )
    crawler.run()
    assert crawler.error is None and crawler.completed, crawler.warning
    with get_session() as session:
        return set(session.exec(select(CoreCommit.sha)).all())


def _non_merge_bulk() -> set[str]:
    with get_session() as session:
        return {
            row.sha
            for row in session.exec(select(Commit)).all()
            if row.files_changed > _BULK_FILES and len(row.parent_shas.split()) <= 1
        }


def _assert_core_covers_collector(
    root: Path, paths: Collection[str] | None = None
) -> dict[str, set[str]]:
    """Every core-sourced evidence SHA of every target is in ``core_commit`` ∪ bulk.

    Runs a core pass first. Targets: every one-line range and one
    ``1..n+1000`` range per file of ``paths`` (default: every tracked
    file). Returns the SHAs seen per source, so a caller can check the run
    was not vacuous.
    """
    from whygraph.mcp.evidence import collect_evidence
    from whygraph.mcp.targets import Target

    oracle = _core_pass(root)
    bulk = _non_merge_bulk()
    assert not oracle & bulk
    seen: dict[str, set[str]] = {source: set() for source in _CORE_SOURCES}
    if paths is None:
        paths = _run_git(root, "ls-files").splitlines()
    for path in paths:
        lines = (root / path).read_bytes().count(b"\n")
        targets = [Target(path, i, i, None) for i in range(1, lines + 1)]
        targets.append(Target(path, 1, lines + 1000, None))
        for target in targets:
            for item in collect_evidence(target, limit=20):
                if item.source not in _CORE_SOURCES:
                    continue
                sha = item.commit.sha
                assert sha in oracle or sha in bulk, (target, item.source, sha)
                seen[item.source].add(sha)
    return seen


def test_core_rules_cover_every_core_sourced_evidence_item(
    tmp_path: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance 11, the fallback form (no index, every file is core): every
    fixture file, on ``main`` after a squash merge and again after a branch
    switch."""
    root = tmp_path / "repo"
    sha = _build_core_fixture(root)
    monkeypatch.chdir(root)

    seen = _assert_core_covers_collector(root)
    # Not vacuous: every source showed up, the bulk commit was blamed, and
    # the predecessor tail came only through the ``1..n+1000`` target.
    assert all(seen.values()), seen
    assert sha["tail"] in seen["predecessor-blame"]
    assert sha["squash"] in seen["blame"]
    assert sha["bulk"] in seen["blame"]

    # A branch switch: unmerged work, and a rename only this branch knows.
    _run_git(root, "checkout", "-q", "-b", "feature")
    (root / "docs").mkdir()
    _run_git(root, "mv", "notes.txt", "docs/notes.txt")
    feature_rename = _commit_files(
        root, "docs: move notes", {"docs/notes.txt": "one\ntwo\nthree\nfour\nfive\n"}
    )
    feature_edit = _commit_files(
        root,
        "feat: feature edit",
        {"app.py": (root / "app.py").read_text().replace("x3 = 3", "x3 = 33")},
    )
    seen = _assert_core_covers_collector(root)
    assert {feature_rename, feature_edit} <= seen["blame"]
    assert sha["side"] in seen["blame"] | seen["predecessor-blame"]


def test_core_commit_covers_the_selected_files(
    tmp_path: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance 11, the selected-file form: the index ranks two files, and
    every core-sourced item of a target in them is in ``core_commit``."""
    from conftest import build_fake_codegraph_db

    root = tmp_path / "repo"
    sha = _build_core_fixture(root)
    monkeypatch.chdir(root)

    def node(node_id: str, path: str) -> dict:
        return {
            "id": node_id,
            "kind": "function",
            "name": node_id,
            "qualified_name": node_id,
            "file_path": path,
            "language": "python",
            "start_line": 1,
            "end_line": 1,
        }

    (root / ".codegraph").mkdir()
    build_fake_codegraph_db(
        root / ".codegraph" / "codegraph.db",
        nodes=[
            node("c", "elsewhere.py"),
            node("a", "app.py"),
            node("u", "lib/util.py"),
        ],
        edges=[("c", "a", "calls")] * 50
        + [("c", "u", "imports")] * 40
        + [("a", "u", "references")] * 5,
    )
    selected = ("app.py", "lib/util.py")

    seen = _assert_core_covers_collector(root, selected)
    assert seen["blame"] and seen["area"] and seen["predecessor-blame"]
    assert sha["tail"] in seen["predecessor-blame"]
    from whygraph.db.models import CoreState

    with get_session() as session:
        state = session.get(CoreState, 1)
        assert state is not None
        assert (state.selection, state.files_selected) == ("codegraph", 2)

    # After a branch switch the selected files are still covered.
    _run_git(root, "checkout", "-q", "-b", "feature")
    edit = _commit_files(
        root,
        "feat: feature edit",
        {"app.py": (root / "app.py").read_text().replace("x3 = 3", "x3 = 33")},
    )
    seen = _assert_core_covers_collector(root, selected)
    assert edit in seen["blame"]


def test_reachable_and_predecessor_shas_on_the_core_fixture(
    tmp_path: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§9 item 11: whole-file blame at HEAD, and the whole predecessor - which
    reaches a SHA the query-time range blame of ``1..n`` does not."""
    from whygraph.mcp.evidence import (
        _predecessor_blame,
        _rename_events_for,
        predecessor_shas,
        reachable_shas_for_file,
    )
    from whygraph.mcp.targets import Target

    root = tmp_path / "repo"
    sha = _build_core_fixture(root)
    _scan_fixture(root)
    monkeypatch.chdir(root)
    repo = Repository(root)

    # ``noise`` is listed in .git-blame-ignore-revs, so blame walks past it.
    assert reachable_shas_for_file(repo, "app.py") == {
        sha["init"],
        sha["bulk"],
        sha["topic"],
    }
    assert reachable_shas_for_file(repo, "lib/util.py") == {sha["init"], sha["squash"]}
    assert reachable_shas_for_file(repo, "lib/util.py", rev=sha["rename"]) == {
        sha["init"]
    }

    events = _rename_events_for("lib/util.py", current_branch=None)
    assert events == [(sha["rename"], "lib/old_util.py")]
    assert predecessor_shas(repo, *events[0]) == {sha["init"], sha["tail"]}
    # The query-time rule blames only the target's range in the predecessor.
    short = _predecessor_blame(repo, Target("lib/util.py", 1, 18, None))
    assert sha["tail"] not in {h.sha for h in short}
    long = _predecessor_blame(repo, Target("lib/util.py", 1, 1018, None))
    assert sha["tail"] in {h.sha for h in long}

    # An unknown rename commit has no parent to blame at.
    assert predecessor_shas(repo, "f" * 40, "lib/old_util.py") == set()
    with pytest.raises(GitError):
        predecessor_shas(repo, sha["rename"], "lib/never_there.py")
    with pytest.raises(GitError):
        reachable_shas_for_file(repo, "never_there.py")


def test_rename_events_resolve_the_branch_only_when_not_given(
    tmp_path: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whygraph.mcp import path_history
    from whygraph.mcp.evidence import _rename_events_for

    root = tmp_path / "repo"
    sha = _build_core_fixture(root)
    _scan_fixture(root)
    monkeypatch.chdir(root)
    calls: list[None] = []
    real = path_history.current_branch_scope

    def counting() -> str | None:
        calls.append(None)
        return real()

    monkeypatch.setattr(path_history, "current_branch_scope", counting)

    expected = [(sha["rename"], "lib/old_util.py")]
    assert _rename_events_for("lib/util.py") == expected
    assert len(calls) == 1
    assert _rename_events_for("lib/util.py", current_branch="main") == expected
    assert _rename_events_for("lib/util.py", current_branch=None) == expected
    assert len(calls) == 1


def test_walk_past_survives_an_argv_too_long_for_the_os(
    temp_git_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A huge ``-L`` list can exceed ARG_MAX: the hunk stays unwalked."""
    from whygraph.mcp.evidence import _Blamer, _blame_hunk_at_its_sha
    from whygraph.mcp.targets import Target
    from whygraph.services.git import BlameHunk, BlameOrigin

    repo = Repository(temp_git_repo)
    newest = list(repo.commits)[0]

    def too_long(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        raise OSError(7, "Argument list too long")

    monkeypatch.setattr(Repository, "blame", too_long)
    hunk = BlameHunk(
        newest.sha, 1, None, None, None, None, (BlameOrigin("sample.py", 3, 3, 3),)
    )
    out = _blame_hunk_at_its_sha(
        _Blamer(repo), Target("sample.py", 3, 3, None), hunk, {newest.sha}
    )
    assert out == []


def test_drain_never_joins_a_describe_thread_before_it_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A drain between ``_spawn``'s tracking and its ``start`` must not raise."""
    import threading

    import whygraph.mcp.evidence as ev

    errors: list[BaseException] = []
    original_start = threading.Thread.start

    def drain_first(self: threading.Thread) -> None:
        if self.name == "whygraph-describe":
            # Drain from another thread while this one is tracked but not started.
            def drain() -> None:
                try:
                    ev.drain_describes(timeout=5)
                except BaseException as exc:  # noqa: BLE001 - the race under test
                    errors.append(exc)

            helper = threading.Thread(target=drain)
            original_start(helper)
            helper.join(0.2)
        original_start(self)

    monkeypatch.setattr(threading.Thread, "start", drain_first)
    ev._spawn(lambda: None)
    monkeypatch.setattr(threading.Thread, "start", original_start)
    assert ev.drain_describes(timeout=5)
    assert errors == []


# ---- review discussion (plan 62 section 4.6) -----------------------------


def _thread(path: str, anchor: list[str] | None, *bodies: str, **kw) -> dict:
    """A stored review thread (the section 5 shape) with one comment per body."""
    return {
        "path": path,
        "original_line": 3,
        "anchor": None if anchor is None else {"lines": anchor, "added": True},
        "resolved": kw.get("resolved", False),
        "outdated": kw.get("outdated", False),
        "comments": [
            {"author": "jane", "body": body, "created_at": "2026-01-02T00:00:00Z"}
            for body in bodies
        ],
        "comments_total": kw.get("comments_total", len(bodies)),
    }


def _discussed_pr(number: int = 5, **fields) -> PullRequest:
    import json

    pr = _db_pr(number=number, merge_commit_sha=f"m{number}")
    for key, value in fields.items():
        setattr(pr, key, json.dumps(value) if isinstance(value, list) else value)
    return pr


_PR_KEYS = [
    "number",
    "title",
    "body",
    "state",
    "merged_at",
    "author",
    "html_url",
    "labels",
    "commit_titles",
    "comments",
    "review_summaries",
    "review_threads",
    "review_threads_elsewhere",
    "review_threads_total",
]


def test_review_scope_reads_the_file_and_follows_renames(
    tmp_path: Path, whygraph_db_initialized: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from whygraph.db.models import CommitFileChange
    from whygraph.mcp import path_history
    from whygraph.mcp.evidence import review_scope

    monkeypatch.setattr(path_history, "current_branch_scope", lambda: None)
    root = tmp_path / "checkout"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_text("one\ntwo\n")
    with get_session() as session:
        session.add(_db_commit("r1", committed_at="2026-01-01T00:00:00+00:00"))
        session.add(
            CommitFileChange(
                commit_sha="r1",
                path="src/a.py",
                change_type="R",
                renamed_from="src/old.py",
                similarity=100,
            )
        )
    with get_session() as session:
        scope = review_scope(session, root, "src/a.py")
        exact = review_scope(session, root, "src/a.py", include_renames=False)
        missing = review_scope(session, root, "src/gone.py")
    assert scope.paths == frozenset({"src/a.py", "src/old.py"})
    assert scope.current_lines == ("one", "two", "")
    assert exact.paths == frozenset({"src/a.py"})
    assert missing.paths == frozenset({"src/gone.py"})
    assert missing.current_lines == ()


def test_review_scope_reader_keeps_blame_line_numbers(tmp_path: Path) -> None:
    from whygraph.mcp.evidence import ANCHOR_FILE_MAX_BYTES, _current_file_lines

    root = tmp_path / "checkout"
    root.mkdir()
    (root / "crlf.py").write_bytes(b"a\r\nb\r\n")
    (root / "odd.py").write_bytes("x y\fz\nlast\n".encode())
    (root / "bin.dat").write_bytes(b"abc\0def")
    (root / "big.txt").write_bytes(b"x" * (ANCHOR_FILE_MAX_BYTES + 1))
    (root / "bad.py").write_bytes(b"ok\n\xff\n")
    outside = tmp_path / "secret.py"
    outside.write_text("secret\n")
    (root / "link.py").symlink_to(outside)

    assert _current_file_lines(root, "crlf.py") == ("a\r", "b\r", "")
    # Only "\n" splits, so U+2028 and \f stay inside their line (as in git).
    assert _current_file_lines(root, "odd.py") == ("x y\fz", "last", "")
    assert _current_file_lines(root, "bad.py") == ("ok", "�", "")
    assert _current_file_lines(root, "missing.py") == ()
    assert _current_file_lines(root, "bin.dat") is None
    assert _current_file_lines(root, "big.txt") is None
    assert _current_file_lines(root, "link.py") is None
    assert _current_file_lines(root, "../secret.py") is None


def test_pr_dict_drops_the_stored_trusted_flag() -> None:
    import json

    from whygraph.mcp.evidence import ReviewScope

    def stored(body: str) -> dict:
        return {"author": "a", "body": body, "created_at": "t", "trusted": True}

    pr = _discussed_pr(
        comments=[stored("c")],
        review_summaries=[{**stored("s"), "state": "APPROVED"}],
        review_threads=[
            {
                "path": "src/a.py",
                "original_line": 3,
                "anchor": None,
                "comments": [stored("opener"), stored("reply")],
                "comments_total": 2,
            }
        ],
        review_threads_total=1,
    )

    out = _pr_dict(pr, ReviewScope(frozenset({"src/a.py"}), ()))

    assert out["comments"] == [{"author": "a", "body": "c", "created_at": "t"}]
    assert "trusted" not in json.dumps(out)
    assert len(out["review_threads"][0]["comments"]) == 2


def test_pr_dict_emits_the_review_keys_in_order_without_anchor() -> None:
    from whygraph.mcp.evidence import ReviewScope

    lines = ("def f(x):", "    return compute_the_value(x)", "", "y = f(1)")
    gone = ["return something_removed_long_ago(x)"]
    pr = _discussed_pr(
        review_summaries=[
            {"author": "omar", "state": "APPROVED", "body": "ok", "submitted_at": "t"}
        ],
        review_threads=[
            _thread("src/a.py", ["def f(x):", "return compute_the_value(x)"], "why"),
            _thread("src/a.py", gone, "gone"),
            _thread("src/a.py", None, "file level"),
            _thread("src/ab.py", ["def f(x):"], "sibling"),
            _thread("src/old.py", ["return compute_the_value(x)"], "renamed"),
        ],
        review_threads_total=7,
    )
    scope = ReviewScope(frozenset({"src/a.py", "src/old.py"}), lines)

    out = _pr_dict(pr, scope)

    assert list(out) == _PR_KEYS
    assert out["review_summaries"][0]["body"] == "ok"
    threads = out["review_threads"]
    assert [t["comments"][0]["body"] for t in threads] == [
        "why",
        "gone",
        "file level",
        "renamed",
    ]
    assert [t["current"] for t in threads] == [True, False, None, True]
    assert all("anchor" not in t for t in threads)
    assert list(threads[0]) == [
        "path",
        "original_line",
        "resolved",
        "outdated",
        "current",
        "comments",
        "comments_total",
    ]
    # `src/ab.py` shares a prefix with `src/a.py` but is another file.
    assert out["review_threads_elsewhere"] == 1
    assert out["review_threads_total"] == 7


def test_pr_dict_current_is_null_for_a_repeated_anchor_or_unread_file() -> None:
    from whygraph.mcp.evidence import ReviewScope

    anchor = ["return compute_the_value(x)"]
    pr = _discussed_pr(review_threads=[_thread("a.py", anchor, "c")])
    twice = ReviewScope(frozenset({"a.py"}), (anchor[0], "x", anchor[0]))
    unread = ReviewScope(frozenset({"a.py"}), None)
    missing = ReviewScope(frozenset({"a.py"}), ())

    assert _pr_dict(pr, twice)["review_threads"][0]["current"] is None
    assert _pr_dict(pr, unread)["review_threads"][0]["current"] is None
    assert _pr_dict(pr, missing)["review_threads"][0]["current"] is False


def test_pr_and_issue_dicts_without_scope_or_totals() -> None:
    from whygraph.mcp.evidence import _issue_dict

    pr = _discussed_pr(review_threads=[_thread("a.py", None, "c"), _thread("b", None)])
    issue = _db_issue(number=9)
    issue.comments = '[{"author": "a", "body": "hi", "created_at": "t"}]'

    out = _pr_dict(pr)
    issue_out = _issue_dict(issue)

    assert out["review_summaries"] == [] and out["review_threads"] == []
    assert out["review_threads_elsewhere"] == 0
    # A row not re-crawled yet (NULL total) reports the stored length.
    assert pr.review_threads_total is None and out["review_threads_total"] == 2
    assert list(issue_out)[-2:] == ["comments", "comments_total"]
    assert issue_out["comments"] == [{"author": "a", "body": "hi", "created_at": "t"}]
    assert issue_out["comments_total"] == 1


def test_pr_dict_bounds_the_discussion_per_pr() -> None:
    from whygraph.mcp.evidence import (
        PR_COMMENTS_MAX,
        PROSE_BODY_MAX_CHARS,
        ReviewScope,
        _issue_dict,
    )

    long = "b" * (PROSE_BODY_MAX_CHARS + 5)
    pr = _discussed_pr(
        review_summaries=[{"author": "o", "body": long}] * (PR_COMMENTS_MAX + 10),
        review_threads=[_thread("a.py", None, *["c"] * 10) for _ in range(6)],
        review_threads_total=6,
    )
    issue = _db_issue(number=9)
    issue.comments = '[{"author": "a", "body": "' + long + '"}]'
    issue.comments_total = 130

    out = _pr_dict(pr, ReviewScope(frozenset({"a.py"}), ()))

    assert len(out["review_summaries"]) == PR_COMMENTS_MAX
    assert out["review_summaries"][0]["body"] == "b" * PROSE_BODY_MAX_CHARS + "..."
    kept = [len(t["comments"]) for t in out["review_threads"]]
    assert sum(kept) == PR_COMMENTS_MAX and kept == [10, 10, 10, 10, 10]
    assert out["review_threads"][0]["comments_total"] == 10
    issue_out = _issue_dict(issue)
    assert issue_out["comments"][0]["body"].endswith("...")
    assert issue_out["comments_total"] == 130  # GitHub's, not what is stored


def test_pr_dict_serves_old_rows_as_stored() -> None:
    """Rows written before the v2 crawl keep their bot comments (no filter here)."""
    pr = _discussed_pr(
        comments=[{"author": "dependabot", "body": "rebased", "created_at": "t"}]
    )
    assert _pr_dict(pr)["comments"][0]["author"] == "dependabot"


def _items_sharing(pr: PullRequest, issue: Issue, count: int) -> list:
    from whygraph.analyze import CommitEvidence

    return [
        CommitEvidence(
            commit=_db_commit(f"s{n}", committed_at="2026-01-01T00:00:00+00:00"),
            pull_requests=(pr,),
            issues=(issue,),
        )
        for n in range(count)
    ]


def test_evidence_dicts_fill_each_discussion_once() -> None:
    from whygraph.mcp.evidence import ReviewScope, evidence_dicts

    pr = _discussed_pr(
        comments=[{"author": "a", "body": "conv"}],
        review_summaries=[{"author": "o", "body": "summary"}],
        review_threads=[
            _thread("a.py", ["x" * 30], "in scope"),
            _thread("b.py", None, "elsewhere"),
        ],
        review_threads_total=4,
    )
    issue = _db_issue(number=9)
    issue.comments = '[{"author": "a", "body": "issue talk"}]'
    issue.comments_total = 3

    first, second = evidence_dicts(
        _items_sharing(pr, issue, 2), ReviewScope(frozenset({"a.py"}), ())
    )

    assert first["pull_requests"][0]["review_threads"][0]["comments"][0]["body"] == (
        "in scope"
    )
    assert first["issues"][0]["comments"][0]["body"] == "issue talk"
    repeat_pr, repeat_issue = second["pull_requests"][0], second["issues"][0]
    assert list(repeat_pr) == _PR_KEYS
    assert repeat_pr["review_summaries"] == [] and repeat_pr["review_threads"] == []
    assert repeat_pr["review_threads_elsewhere"] == 1
    assert repeat_pr["review_threads_total"] == 4
    assert repeat_pr["comments"] == [{"author": "a", "body": "conv"}]  # unchanged
    assert repeat_issue["comments"] == [] and repeat_issue["comments_total"] == 3


def test_evidence_dicts_cap_the_discussion_per_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import whygraph.mcp.evidence as ev
    from whygraph.analyze import CommitEvidence

    monkeypatch.setattr(ev, "DISCUSSION_RESPONSE_MAX_CHARS", 25)
    prs = [
        _discussed_pr(
            n,
            review_summaries=[{"author": "o", "body": "s" * 10}],
            review_threads=[_thread("a.py", None, "t" * 10, "u" * 10)],
            review_threads_total=1,
        )
        for n in (1, 2)
    ]
    issue = _db_issue(number=9)
    issue.comments = '[{"author": "a", "body": "i"}]'
    issue.comments_total = 1
    items = [
        CommitEvidence(
            commit=_db_commit(f"s{n}", committed_at="2026-01-01T00:00:00+00:00"),
            pull_requests=(pr,),
            issues=(issue,) if n else (),
        )
        for n, pr in enumerate(prs)
    ]

    first, second = ev.evidence_dicts(items, ev.ReviewScope(frozenset({"a.py"}), ()))

    kept = first["pull_requests"][0]
    assert [s["body"] for s in kept["review_summaries"]] == ["s" * 10]
    # 10 + 10 fit; the second thread comment would pass 25: spent from here on.
    assert [c["body"] for c in kept["review_threads"][0]["comments"]] == ["t" * 10]
    late = second["pull_requests"][0]
    assert late["review_summaries"] == [] and late["review_threads"] == []
    assert late["review_threads_total"] == 1
    assert second["issues"][0]["comments"] == []
    assert second["issues"][0]["comments_total"] == 1


def test_shape_evidence_keeps_the_copy_with_the_most_discussion() -> None:
    from whygraph.mcp.evidence import shape_evidence

    empty = {"number": 3, "body": "one", "review_summaries": [], "review_threads": []}
    full = {
        "number": 3,
        "body": "two",
        "review_summaries": [{"author": "o", "body": "s"}],
        "review_threads": [],
    }
    issue_empty = {"number": 4, "body": "first", "comments": []}
    issue_full = {"number": 4, "body": "second", "comments": [{"body": "c"}]}
    items = [
        {"commit": {"sha": "a"}, "pull_requests": [empty], "issues": [issue_empty]},
        {"commit": {"sha": "b"}, "pull_requests": [full], "issues": [issue_full]},
        {"commit": {"sha": "c"}, "pull_requests": [{**full, "body": "tie"}]},
    ]

    shaped = shape_evidence(items, "full")

    assert shaped["pull_requests"]["3"]["text"]["body"] == "two"
    assert shaped["issues"]["4"]["text"]["body"] == "second"


def test_full_prose_caps_review_discussion_and_counts_it() -> None:
    from whygraph.mcp.evidence import ReviewScope, evidence_dicts, shape_evidence

    pr = _discussed_pr(
        review_summaries=[{"author": "o", "body": "s" * 600}] * 22,
        review_threads=[
            _thread("a.py", None, *["c" * 600] * 8),
            _thread("a.py", None, *["d"] * 8),
            _thread("a.py", None, *["e"] * 8),
            _thread("b.py", None, "x"),
        ],
        review_threads_total=4,
    )
    issue = _db_issue(number=9)
    issue.comments = (
        "["
        + ",".join('{"author": "a", "body": "' + "i" * 600 + '"}' for _ in range(21))
        + "]"
    )
    [item] = evidence_dicts(
        _items_sharing(pr, issue, 1), ReviewScope(frozenset({"a.py"}), ())
    )

    shaped = shape_evidence([item], "full")

    text = shaped["pull_requests"]["5"]["text"]
    assert len(text["review_summaries"]) == 20
    assert text["review_summaries"][0]["body"] == "s" * 500 + "..."
    per_thread = [len(t["comments"]) for t in text["review_threads"]]
    assert per_thread == [8, 8, 4]  # 20 thread comments in total
    assert text["review_threads"][0]["comments"][0]["body"] == "c" * 500 + "..."
    assert "current" in text["review_threads"][0]
    assert shaped["pull_requests"]["5"]["omitted"] == {
        "comments": 0,
        "commit_titles": 0,
        "body_chars": 0,
        "review_summaries": 2,
        "review_comments": 4,
        "review_threads_elsewhere": 1,
    }
    issue_out = shaped["issues"]["9"]
    assert len(issue_out["text"]["comments"]) == 20
    assert issue_out["text"]["comments"][0]["body"] == "i" * 500 + "..."
    assert issue_out["omitted"] == {"body_chars": 0, "comments": 1}


def test_evidence_for_full_scopes_threads_to_the_file_and_compact_is_unchanged(
    temp_git_repo: Path,
    whygraph_db_initialized: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance 3: threads only for the file; compact output is untouched."""
    import json

    newest, _ = _seed_pr_world(temp_git_repo)
    monkeypatch.chdir(temp_git_repo)
    compact_before = json.dumps(
        whygraph_evidence_for(path="sample.py", line_start=1, line_end=3)
    )
    with get_session() as session:
        pr = session.get(PullRequest, 5)
        pr.review_summaries = json.dumps([{"author": "o", "body": "nice"}])
        pr.review_threads = json.dumps(
            [
                _thread("sample.py", ["line one", "line two", "line three"], "why"),
                _thread("sample.py", ["no such code in this file"], "stale"),
                _thread("other.py", None, "elsewhere"),
            ]
        )
        pr.review_threads_total = 3
        session.add(pr)

    compact_after = json.dumps(
        whygraph_evidence_for(path="sample.py", line_start=1, line_end=3)
    )
    full = whygraph_evidence_for(
        path="sample.py", line_start=1, line_end=3, detail="full"
    )

    assert compact_after == compact_before
    text = full["pull_requests"]["5"]["text"]
    assert [t["path"] for t in text["review_threads"]] == ["sample.py", "sample.py"]
    assert [t["current"] for t in text["review_threads"]] == [True, False]
    assert text["review_summaries"] == [{"author": "o", "body": "nice"}]
    assert full["pull_requests"]["5"]["omitted"]["review_threads_elsewhere"] == 1
    assert "anchor" not in json.dumps(full)


# ---------------------------------------------------------------------------
# merge_linked_evidence: the origin guarantee (plan 62 step B1)
# ---------------------------------------------------------------------------


def _msha(n: int) -> str:
    return f"{n + 1:040x}"


def _mday(n: int) -> str:
    return f"2025-01-{n + 1:02d}T00:00:00+00:00"


def _platform_item(n: int, source: str, *, dated: bool = True) -> dict:
    return {
        "commit": {"sha": _msha(n), "committed_at": _mday(n) if dated else None},
        "pull_requests": [],
        "issues": [],
        "source": source,
        "lines": None,
    }


def _local_split(*days: int) -> PushSplit:
    hunks = tuple(
        BlameHunk(_msha(n), 1, "Dev", "dev@example.com", f"c{n}", _mday(n))
        for n in days
    )
    return PushSplit(local=tuple((h, PUSH_NOT_PUSHED) for h in hunks))


def _merged(items: list[dict]) -> list[tuple[int, str]]:
    day_of = {_msha(n): n for n in range(31)}
    return [(day_of[item["commit"]["sha"]], item["source"]) for item in items]


def test_merge_linked_evidence_local_items_count_as_line_level() -> None:
    """Platform ``blame`` / ``pr-origin`` plus two ``local`` hunks exceed the
    limit only with the locals counted: the old ``blame`` item stays, the
    newer ``area`` item does not, and the locals are kept newest first."""
    platform = [
        _platform_item(0, "blame"),
        *(_platform_item(n, "pr-origin") for n in (5, 6, 7)),
        _platform_item(12, "area"),
    ]
    got = merge_linked_evidence(platform, [], _local_split(10, 11), limit=4)
    assert _merged(got) == [
        (11, "local"),
        (10, "local"),
        (7, "pr-origin"),
        (0, "blame"),
    ]


def test_merge_linked_evidence_oldest_dated_slot() -> None:
    """The oldest *dated* item survives the cut; an undated one never takes it."""
    platform = [
        _platform_item(9, "blame"),
        _platform_item(20, "blame-walked", dated=False),
        *(_platform_item(n, "pr-origin") for n in range(1, 6)),
    ]
    got = merge_linked_evidence(platform, [], PushSplit(), limit=4)
    assert _merged(got) == [
        (9, "blame"),
        (5, "pr-origin"),
        (4, "pr-origin"),
        (1, "pr-origin"),
    ]


def test_merge_linked_evidence_under_limit_without_area_pressure_is_unchanged() -> None:
    """With room for everything the merge is today's: newest first over all
    items, ``area`` included."""
    platform = [
        _platform_item(0, "blame"),
        _platform_item(3, "pr-origin"),
        _platform_item(12, "area"),
        _platform_item(13, "area"),
    ]
    got = merge_linked_evidence(platform, [], _local_split(10), limit=10)
    assert _merged(got) == [
        (13, "area"),
        (12, "area"),
        (10, "local"),
        (3, "pr-origin"),
        (0, "blame"),
    ]


def test_merge_linked_evidence_area_fills_only_the_remaining_slots() -> None:
    """Under ``limit`` line-level items, newer ``area`` items never push one
    out: every line-level item stays and area fills what is left, newest
    first, and the list stays newest first."""
    platform = [
        _platform_item(0, "blame"),
        _platform_item(2, "pr-origin"),
        _platform_item(14, "area"),
        _platform_item(13, "area"),
        _platform_item(12, "area"),
    ]
    split = _local_split(1, 10)
    got = merge_linked_evidence(platform, [], split, limit=5)
    assert _merged(got) == [
        (14, "area"),
        (10, "local"),
        (2, "pr-origin"),
        (1, "local"),
        (0, "blame"),
    ]
    # Exactly ``limit`` line-level items: no area slot at all.
    got = merge_linked_evidence(platform, [], split, limit=4)
    assert _merged(got) == [(10, "local"), (2, "pr-origin"), (1, "local"), (0, "blame")]


def test_merge_linked_evidence_limit_one_keeps_the_newest() -> None:
    platform = [
        _platform_item(0, "blame"),
        _platform_item(3, "pr-origin"),
        _platform_item(9, "area"),
    ]
    got = merge_linked_evidence(platform, [], _local_split(5), limit=1)
    assert _merged(got) == [(5, "local")]
