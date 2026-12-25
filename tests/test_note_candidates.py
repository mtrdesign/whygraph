"""Tests for ``analyze/note_candidates.py`` (plan 72 sections 5.2 to 5.7, 11.1).

No model is called. Each test builds a small git repository and a project DB
under ``tmp_path`` from invented rows.
"""

from __future__ import annotations

import collections
import json
import math
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from sqlmodel import Session, SQLModel, create_engine

from whygraph import core
from whygraph.analyze.exceptions import AnalyzeError
from whygraph.analyze.note_candidates import (
    BUDGET_TOTAL,
    PR_MAX,
    PROJECT,
    TEXT_MAX,
    Candidate,
    HeadTree,
    Index,
    Part,
    Rule,
    SuggestInvalid,
    build_head_tree,
    build_index,
    cap,
    collect,
    cut_coderabbit,
    existing_notes,
    extract_message,
    fit_budget,
    fit_parts,
    follow,
    instruction_paths,
    judge_message,
    logins_regex,
    make_excerpt,
    parse_json_answer,
    read_fingerprints,
    reach,
    render_candidate,
    rendered_size,
    scrub,
    score,
    strip_revert_boilerplate,
    verify_rules,
)
from whygraph.analyze.rationale_generator import _clean_thread_comment
from whygraph.core.config import Config
from whygraph.db.forge_links import rebuild_pr_commits
from whygraph.db.models import Commit, CommitFileChange, Issue, ProjectNote, PullRequest
from whygraph.mcp.evidence import _linked_prs
from whygraph.services.git import Repository

KB = 1024
TAG = "repo_data_" + "0" * 16

LONG_RULE = (
    "please do not retry the courier call here, the courier charges for every request"
)
MEMBER_RULE = "this field must stay a string because the courier rejects numbers"
FILES = {
    "app/billing/importer.py": "def run():\n    send()\n    return 1\n",
    "app/billing/sync.py": "def sync():\n    pass\n",
    "app/util/helpers.py": "def helper():\n    pass\n",
    "app/web/c_views.py": "def view():\n    pass\n",
    "app/web/forms.py": "def form():\n    pass\n",
    "lib/keep.py": "x = 1\n",
    "top.py": "y = 2\n",
    "README.md": "# readme\n",
    "CLAUDE.md": "Never push to main because the deploy runs on push.\n",
    ".claude/rules/r.md": "You must run the tests because CI is slow.\n",
    "docs/secret-style.md": "# Style\nYou must never leak keys because it is bad.\n",
    "docs/adr/0001-queue.md": "# Queue\nWe use one queue only because ordering matters.\n",
    "docs/adr/0002-cache.md": "# Cache\nNever cache user pages because they differ.\n",
    "docs/guideline.md": "# Guide\nAlways write a test because bugs return.\n",
    "CONTRIBUTING.md": (
        "# Intro\n" + ("Plain filler words about the weather. " * 300) + "\n"
        "## Generated files\nNever edit generated files by hand because "
        "the build overwrites them.\n"
    ),
}


@pytest.fixture(autouse=True)
def _config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default config, never this checkout's ``whygraph.toml``."""
    monkeypatch.setattr(core, "_config", Config())


class Fx:
    """A tiny git repository, a project database and the rows tests add to it."""

    def __init__(self, root: Path) -> None:
        self.repo_dir = root / "repo"
        self.repo_dir.mkdir()
        for rel, text in FILES.items():
            path = self.repo_dir / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self._git("init", "-q", "-b", "main")
        self._git("add", "-A")
        self._git(
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@example.com",
            "commit",
            "-q",
            "-m",
            "init",
        )
        self.git = Repository(self.repo_dir)
        self.tree = build_head_tree(self.git)
        self.engine = create_engine(f"sqlite:///{root / 'x.db'}")
        SQLModel.metadata.create_all(self.engine)
        self.session = Session(self.engine)
        self._n = 0

    def _git(self, *args: str) -> None:
        subprocess.run(
            ["git", *args], cwd=self.repo_dir, check=True, capture_output=True
        )

    def sha(self) -> str:
        self._n += 1
        return f"{self._n:040x}"

    def commit(
        self,
        subject: str,
        body: str = "",
        files: Sequence[str] = (),
        *,
        date: str = "2026-12-01T00:00:00+00:00",
        parents: int = 1,
        default: int = 1,
        author: str = "Dev One",
        total: int | None = None,
        renamed: dict[str, str] | None = None,
    ) -> str:
        """Add a commit row with file rows; ``renamed`` maps new path to old path."""
        sha = self.sha()
        self.session.add(
            Commit(
                sha=sha,
                parent_shas=json.dumps([self.sha() for _ in range(parents)]),
                author_name=author,
                author_email="dev@example.com",
                authored_at=date,
                committed_at=date,
                subject=subject,
                body=body,
                files_changed=len(files) if total is None else total,
                insertions=1,
                deletions=0,
                scanned_at=date,
                on_default_branch=default,
            )
        )
        for path in files:
            self.session.add(
                CommitFileChange(
                    commit_sha=sha,
                    path=path,
                    change_type="R" if renamed and path in renamed else "M",
                    renamed_from=(renamed or {}).get(path),
                )
            )
        self.session.commit()
        return sha

    def pr(
        self,
        number: int,
        body: str = "",
        *,
        author: str = "alice",
        trusted: int | None = 1,
        merged: bool = True,
        files: Sequence[str] = ("app/billing/importer.py",),
        threads: Sequence[dict[str, Any]] = (),
        comments: Sequence[dict[str, Any]] = (),
        reviews: Sequence[dict[str, Any]] = (),
        merge_sha: str | None = None,
        commit_oids: Sequence[str] = (),
    ) -> PullRequest:
        """Add a pull request row (``trusted`` is its ``author_trusted``)."""
        row = PullRequest(
            number=number,
            title=f"PR {number}",
            body=body,
            state="closed",
            created_at="2026-11-01T00:00:00+00:00",
            updated_at="2026-11-02T00:00:00+00:00",
            merged_at="2026-11-02T00:00:00+00:00" if merged else None,
            merge_commit_sha=merge_sha,
            head_sha=self.sha(),
            base_ref="main",
            author=author,
            html_url=f"https://example.com/pull/{number}",
            labels="[]",
            fetched_at="2026-11-03T00:00:00+00:00",
            commit_titles=json.dumps(
                [{"oid": o, "headline": "x"} for o in commit_oids]
            ),
            comments=json.dumps(list(comments)),
            review_summaries=json.dumps(list(reviews)),
            files=json.dumps(list(files)),
            review_threads=json.dumps(list(threads)),
            author_trusted=trusted,
        )
        self.session.add(row)
        self.session.flush()
        rebuild_pr_commits(self.session.connection())
        self.session.commit()
        return row

    def collect(self, *, docs: bool = False, **kw: Any):
        """Run stage 1; the fixture's rule documents are left out unless ``docs``."""
        self.session.expire_all()
        got = collect(self.session, self.git, **kw)
        if not docs:
            got.items = [c for c in got.items if c.kind != "doc"]
        return got

    def kinds(self, **kw: Any) -> list[str]:
        return [c.kind for c in self.collect(**kw).items]


@pytest.fixture
def fx(tmp_path: Path):
    fixture = Fx(tmp_path)
    yield fixture
    fixture.session.close()


def thread(
    comments: Sequence[tuple[Any, ...]],
    *,
    path: str = "app/billing/importer.py",
    bot_opener: bool = False,
    resolved: bool = False,
) -> dict[str, Any]:
    """A stored thread of ``(author, body[, trusted])`` comments (trusted by default)."""
    stored = []
    for i, (author, body, *rest) in enumerate(comments):
        entry: dict[str, Any] = {"author": author, "body": body, "created_at": f"t{i}"}
        entry["trusted"] = rest[0] if rest else not (i == 0 and bot_opener)
        if i == 0:
            entry.update(bot=bot_opener, minimized=False)
        stored.append(entry)
    return {
        "path": path,
        "original_line": 3,
        "anchor": {"lines": ["return 1"], "added": True},
        "resolved": resolved,
        "outdated": False,
        "comments": stored,
    }


def note(text: str, *, trusted: Any = True, author: str = "bob") -> dict[str, Any]:
    """A stored conversation comment or review summary."""
    entry: dict[str, Any] = {
        "author": author,
        "body": text,
        "created_at": "t1",
        "submitted_at": "t1",
    }
    if trusted is not None:
        entry["trusted"] = trusted
    return entry


# --- case 1 and 12: which threads are candidates ---------------------------


def test_threads_that_are_candidates(fx: Fx) -> None:
    fx.pr(1, merged=False, threads=[thread([("bob", LONG_RULE)])])
    fx.pr(2, threads=[thread([("alice", LONG_RULE)])])
    fx.pr(3, threads=[thread([("bob", "too short")])])
    fx.pr(4, threads=[thread([("bob", "<!-- cookie-review --> " + LONG_RULE)])])
    fx.pr(5, threads=[thread([("bob", LONG_RULE)])])
    got = fx.collect().items
    by_pr = {c.pr: c for c in got if c.kind in ("thread", "reply")}
    assert set(by_pr) == {5}
    assert by_pr[5].kind == "thread" and by_pr[5].strength == 2
    assert by_pr[5].ref == "#5" and by_pr[5].path == "app/billing/importer.py"
    assert by_pr[5].fingerprints == ["thread:5:app/billing/importer.py:3:t0"]


def test_resolved_thread_is_stronger(fx: Fx) -> None:
    fx.pr(5, threads=[thread([("bob", LONG_RULE)], resolved=True)])
    assert fx.collect().items[0].strength == 3


def test_bot_opened_thread_with_a_human_reply_is_a_reply(fx: Fx) -> None:
    bot = ("coderabbitai", "Consider a retry here, the call may fail.")
    fx.pr(6, threads=[thread([bot, ("alice", LONG_RULE)], bot_opener=True)])
    fx.pr(7, threads=[thread([bot], bot_opener=True)])
    fx.pr(8, threads=[thread([bot, ("bob", LONG_RULE, False)], bot_opener=True)])
    got = fx.collect().items
    assert [c.pr for c in got] == [6]
    reply = got[0]
    assert reply.kind == "reply"
    assert [p.label for p in reply.parts] == ["bot", "author"]
    assert [p.quotable for p in reply.parts] == [False, True]


def test_untrusted_opener_is_left_out_and_member_reply_is_sent(fx: Fx) -> None:
    outsider = (
        "outsider",
        "Why not retry here? The call is flaky on my machine.",
        False,
    )
    fx.pr(9, threads=[thread([outsider, ("member", MEMBER_RULE, True)])])
    (cand,) = fx.collect().items
    assert [p.text for p in cand.parts] == [MEMBER_RULE]
    assert "outsider" not in render_candidate(cand, TAG)
    assert "flaky" not in render_candidate(cand, TAG)


def test_thread_with_only_untrusted_comments_is_dropped(fx: Fx) -> None:
    fx.pr(
        9, threads=[thread([("x", LONG_RULE, False)]), thread([("y", LONG_RULE, None)])]
    )
    assert fx.kinds() == []


# --- case 2: trust ---------------------------------------------------------


def test_comment_trust(fx: Fx) -> None:
    text = "Please keep this a string, because the courier rejects numbers outright, we tried."
    fx.pr(10, comments=[note(text, trusted=True)])
    fx.pr(11, comments=[note(text, trusted=False)])
    fx.pr(12, comments=[note(text, trusted=None)])
    fx.pr(13, reviews=[note(text, trusted=True)])
    fx.pr(14, reviews=[note(text, trusted=False)])
    got = fx.collect().items
    assert sorted(c.pr for c in got) == [10, 13]
    assert {c.fingerprints[0] for c in got} == {"comment:10:t1", "review:13:t1"}
    assert all(c.kind == "comment" and c.ref == f"#{c.pr}" for c in got)


def test_a_trusted_issue_comment_changes_nothing(fx: Fx) -> None:
    """Issue text is not read, although issues carry the trust flags."""
    fx.pr(1, body="Fixes #8", comments=[note(LONG_RULE)])
    before = [render_candidate(c, TAG) for c in fx.collect().items]
    assert before
    fx.session.add(
        Issue(
            number=8,
            title="An issue",
            body=MEMBER_RULE,
            state="closed",
            created_at="2026-11-01T00:00:00+00:00",
            updated_at="2026-11-02T00:00:00+00:00",
            author="bob",
            html_url="https://example.com/issues/8",
            labels="[]",
            fetched_at="2026-11-03T00:00:00+00:00",
            comments=json.dumps([note(MEMBER_RULE)]),
            author_trusted=1,
        )
    )
    fx.session.commit()
    assert [render_candidate(c, TAG) for c in fx.collect().items] == before


def test_comment_by_the_pr_author_is_no_candidate(fx: Fx) -> None:
    text = "Please keep this a string, because the courier rejects numbers outright, we tried."
    fx.pr(10, comments=[note(text, author="alice")])
    assert fx.kinds() == []


def test_pr_description_needs_a_trusted_author(fx: Fx) -> None:
    body = "Never call the importer twice, because the vendor bills each run and the bill is large."
    fx.pr(20, body, trusted=1)
    fx.pr(21, body, trusted=0)
    fx.pr(22, body, trusted=None)
    assert [c.pr for c in fx.collect().items] == [20]


def _fix_body() -> str:
    return (
        "The importer must never run twice because the vendor bills each run, as found. "
        * 2
    )


def test_commit_trust(fx: Fx) -> None:
    body = _fix_body()
    fx.commit("fix: bot", body, ["app/billing/sync.py"], author="ci[bot]")
    fx.commit("fix: named pr (#999)", body, ["app/billing/sync.py"])
    fx.pr(30, trusted=1)
    got = fx.collect()
    assert got.items == []
    assert got.stats.dropped["fix: unstored_pr"] == 1

    linked_bad = fx.commit("fix: linked", body, ["app/billing/sync.py"])
    fx.pr(31, trusted=0, merge_sha=linked_bad)
    linked_none = fx.commit("fix: linked null", body, ["app/billing/sync.py"])
    fx.pr(32, trusted=None, merge_sha=linked_none)
    two = fx.commit("fix: in two prs", body, ["app/billing/sync.py"])
    fx.pr(33, trusted=1, merge_sha=two)
    fx.pr(34, trusted=0, commit_oids=[two])
    ok = fx.commit("fix: in a good pr", body, ["app/billing/sync.py"])
    fx.pr(35, trusted=1, merge_sha=ok)
    got = fx.collect()
    assert [c.ref for c in got.items] == [ok]
    assert got.stats.dropped["fix: untrusted_pr"] == 3


def test_commit_naming_a_pr_is_fine_when_the_project_has_no_pr_rows(fx: Fx) -> None:
    fx.commit("fix: named pr (#999)", _fix_body(), ["app/billing/sync.py"])
    assert fx.kinds() == ["fix"]


def test_revert_reads_a_linked_pr_body_only_when_trusted(fx: Fx) -> None:
    why = "The courier charges for every request so a retry costs money, which we found out late."
    sha = fx.commit(
        'Revert "add retry"',
        "This reverts commit " + "a" * 40,
        ["app/billing/importer.py"],
    )
    fx.pr(40, why, trusted=1, merge_sha=sha)
    (cand,) = fx.collect().items
    assert cand.kind == "revert" and "courier charges" in cand.parts[0].text
    assert cand.refs == [sha, "#40"]
    fx.session.get(PullRequest, 40).author_trusted = 0
    fx.session.commit()
    assert fx.kinds() == []


# --- case 3: paths and renames ---------------------------------------------


def test_anchors_of_a_gone_file_and_renames(fx: Fx) -> None:
    fx.pr(20, threads=[thread([("bob", LONG_RULE)], path="app/billing/gone.py")])
    fx.pr(21, threads=[thread([("bob", LONG_RULE)], path="lib/gone.py")])
    fx.pr(22, threads=[thread([("bob", LONG_RULE)], path="top_gone.py")])
    fx.commit(
        "rename one",
        files=["app/web/b_views.py"],
        date="2026-10-01T00:00:00+00:00",
        renamed={"app/web/b_views.py": "app/web/a_views.py"},
    )
    fx.commit(
        "rename two",
        files=["app/web/c_views.py"],
        date="2026-10-02T00:00:00+00:00",
        renamed={"app/web/c_views.py": "app/web/b_views.py"},
    )
    fx.pr(23, threads=[thread([("bob", LONG_RULE)], path="app/web/a_views.py")])
    by_pr = {c.pr: c for c in fx.collect().items}
    assert by_pr[20].anchors == ["app/billing"]
    assert 21 not in by_pr and 22 not in by_pr
    assert by_pr[23].anchors[0] == "app/web/c_views.py"
    assert by_pr[23].path == "app/web/c_views.py"


def test_follow_ends_on_a_cycle() -> None:
    assert follow({"a": "b", "b": "c"}, "a") == "c"
    assert follow({"a": "b", "b": "a"}, "a") == "b"
    assert follow({"a": "b", "b": "c", "c": "a"}, "a") == "c"


# --- case 4 and 5: revert and fix ------------------------------------------


def test_revert_detection(fx: Fx) -> None:
    fx.commit(
        'Revert "add retry"',
        "This reverts commit " + "a" * 40 + ".\n",
        ["app/billing/importer.py"],
    )
    why = "The courier charges for every request so a retry costs money, which we found out late."
    sha = fx.commit(
        'Revert "add retry 2"',
        f"This reverts commit {'b' * 40}.\n\n{why}\nReverts #12\n",
        ["app/billing/importer.py"],
    )
    reverts = fx.collect().items
    assert len(reverts) == 1 and reverts[0].ref == sha
    text = reverts[0].parts[0].text
    assert "courier charges" in text and "This reverts" not in text
    assert "Reverts #12" not in text
    assert reverts[0].anchors[0] == "app/billing/importer.py"
    assert reverts[0].strength == 3
    assert reverts[0].fingerprints == [f"commit:{sha}"]


def test_fix_detection(fx: Fx) -> None:
    body = _fix_body()
    fx.commit(
        "fix: importer",
        body + "\nSigned-off-by: A <a@example.com>",
        ["app/billing/importer.py"],
    )
    fx.commit(
        "fix: short body",
        "Signed-off-by: A <a@example.com>\nCo-authored-by: B <b@example.com>\n" * 4,
        ["app/billing/sync.py"],
    )
    fx.commit("fix: many files", body, ["app/billing/sync.py"], total=11)
    fx.commit("fix: merge", body, ["app/billing/sync.py"], parents=2)
    fx.commit("Fixture update", body, ["app/billing/sync.py"])
    fx.commit("hotfix: off branch", body, ["app/billing/sync.py"], default=0)
    fixes = fx.collect().items
    assert len(fixes) == 1
    text = fixes[0].parts[0].text
    assert "Signed-off-by" not in text and "[email]" not in text
    assert fixes[0].kind == "fix" and fixes[0].strength == 2


# --- case 6: documents -----------------------------------------------------


def test_documents(fx: Fx) -> None:
    docs = fx.collect(docs=True).items
    paths = {c.path for c in docs}
    assert "CLAUDE.md" not in paths and ".claude/rules/r.md" not in paths
    assert "docs/secret-style.md" not in paths
    assert {
        "docs/adr/0001-queue.md",
        "docs/adr/0002-cache.md",
        "docs/guideline.md",
    } <= paths
    gen = [c for c in docs if c.path == "CONTRIBUTING.md"]
    assert len(gen) == 1, "a rule after byte 10,000 is found"
    assert "generated files" in gen[0].parts[0].text.lower()
    assert all(c.anchors == [PROJECT] and c.ref is None for c in docs)
    assert all(c.fingerprints[0].startswith(f"doc:{c.path}:") for c in docs)
    assert instruction_paths(fx.tree) == ["CLAUDE.md", ".claude/rules/r.md"]


# --- case 7: reach ---------------------------------------------------------


def test_reach(fx: Fx) -> None:
    fx.commit(
        "old name", files=["app/web/a_views.py"], date="2026-06-01T00:00:00+00:00"
    )
    fx.commit(
        "rename",
        files=["app/web/c_views.py"],
        date="2026-07-01T00:00:00+00:00",
        renamed={"app/web/c_views.py": "app/web/a_views.py"},
    )
    fx.commit(
        "bulk", files=["app/web/c_views.py"], date="2026-08-01T00:00:00+00:00", total=99
    )
    fx.commit(
        "off", files=["app/web/c_views.py"], date="2026-08-02T00:00:00+00:00", default=0
    )
    fx.commit("ancient", files=["app/web/c_views.py"], date="2024-01-01T00:00:00+00:00")
    fx.commit(
        "a",
        files=["app/web/forms.py", "app/web/c_views.py"],
        date="2026-09-01T00:00:00+00:00",
    )
    fx.commit("b", files=["app/web/forms.py"], date="2026-12-01T00:00:00+00:00")
    idx = fx.collect().index
    assert reach(idx, "app/web/c_views.py") == 3
    assert reach(idx, "app/web/forms.py") == 2
    assert reach(idx, "app/web") == 4
    assert reach(idx, PROJECT) == 4
    assert idx.large_commit == Config().analyze.large_commit_file_count


def test_pr_index_answers_like_linked_prs(fx: Fx) -> None:
    s1, s2 = fx.sha(), fx.sha()
    fx.pr(40, merge_sha=s1, commit_oids=[s2])
    fx.pr(41, commit_oids=[s2])
    fx.session.expire_all()
    idx = build_index(fx.session)
    for sha in (s1, s2, "f" * 40):
        assert [p.number for p in idx.linked(sha)] == [
            p.number for p in _linked_prs(fx.session, sha)
        ]


# --- case 8: budget --------------------------------------------------------


def _cand(
    kind: str, size: int, prerank: float, *, doc: str | None = None, **extra: Any
) -> Candidate:
    return Candidate(
        kind=kind,
        parts=[Part("text", "x" * size, True)],
        anchors=["app/billing/importer.py"] if not doc else [PROJECT],
        strength=1,
        date="2026-01-01",
        unit=f"u{id(object())}",
        prerank=prerank,
        path=doc,
        **extra,
    )


def test_budget_groups_carry_over_and_total() -> None:
    cands = [_cand("thread", 1000, 10 - i / 100) for i in range(60)]
    cands += [_cand("comment", 1000, 5 - i / 100) for i in range(40)]
    cands += [_cand("pr", 600, 3 - i / 100) for i in range(10)]
    cands += [_cand("doc", 1400, 1 - i / 1000, doc="long.md") for i in range(10)]
    cands += [_cand("doc", 1400, 0.5, doc="other.md")]
    chosen = fit_budget(cands)
    assert sum(rendered_size(c) for c in chosen) <= BUDGET_TOTAL
    kinds = collections.Counter(c.kind for c in chosen)
    assert kinds["thread"] * 1.1 * KB > 32 * KB * 0.9 and kinds["thread"] < 60
    assert kinds["pr"] == 10
    docs = [c for c in chosen if c.kind == "doc"]
    assert docs[0].path == "long.md" and docs[1].path == "other.md"
    assert [c.id for c in chosen][:2] == ["c1", "c2"]
    assert rendered_size(chosen[0]) > 1000


def test_what_a_group_leaves_goes_to_the_next() -> None:
    cands = [_cand("thread", 1000, 10 - i / 100) for i in range(5)]
    cands += [_cand("pr", 1000, 3 - i / 100) for i in range(50)]
    chosen = fit_budget(cands)
    kinds = collections.Counter(c.kind for c in chosen)
    assert kinds["thread"] == 5 and kinds["pr"] > 32 * KB // (1100)


# --- case 9 and 10: verification, score, cap -------------------------------


def _answer(**over: Any) -> dict[str, Any]:
    item = {
        "from": ["c1"],
        "kind": "constraint",
        "anchor": "app/billing/importer.py",
        "body": "Do not retry the courier call. The courier charges for each request.",
        "quote": "do not retry the courier call here",
        "quote_from": "c1",
    }
    item.update(over)
    return item


def _verify_fixture():
    tree = HeadTree(
        files={"app/billing/importer.py": 10, "app/billing/sync.py": 10, "top.py": 1},
        dirs={"app", "app/billing"},
    )
    idx = Index(
        {},
        collections.Counter(
            {"app/billing/importer.py": 7, "app/billing/sync.py": 3, "top.py": 4}
        ),
        collections.Counter({"app/billing": 8}),
        20,
        {},
        {},
        set(),
        30,
    )
    cands = [
        Candidate(
            "thread",
            [
                Part("bot", "bot says do not retry the courier call here", False),
                Part("author", "author says do not retry the courier call here", False),
                Part(
                    "reviewer",
                    "Please do not   retry the courier call here, it costs.",
                    True,
                ),
                Part("reviewer", "second text with other words", True),
            ],
            ["app/billing/importer.py", "app/billing"],
            2,
            "d",
            pr=1,
            unit="pr:1",
            ref="#1",
            refs=["#1"],
            path="app/billing/importer.py",
            fingerprints=["thread:1:a:3:t0"],
            id="c1",
        ),
        Candidate(
            "thread",
            [Part("reviewer", "another reviewer text for another PR", True)],
            ["app/billing/sync.py"],
            2,
            "d",
            pr=2,
            unit="pr:2",
            ref="#2",
            refs=["#2"],
            fingerprints=["thread:2:b:3:t0"],
            id="c2",
        ),
        Candidate(
            "doc",
            [Part("text", "doc section text about generated files", True)],
            [PROJECT],
            1,
            "d",
            unit="doc:x",
            path="x.md",
            fingerprints=["doc:x.md:0123"],
            id="c3",
        ),
    ]
    return tree, idx, cands


def test_each_check_drops_exactly_its_item() -> None:
    tree, _, cands = _verify_fixture()

    def run(item: dict[str, Any]) -> tuple[int, dict[str, int]]:
        rules, drops = verify_rules({"rules": [item]}, cands, tree, TAG)
        return len(rules), dict(drops)

    assert run(_answer())[0] == 1
    doc = {
        "from": ["c3"],
        "quote_from": "c3",
        "quote": "doc section text about generated",
    }
    cases = {
        "ids": [
            _answer(**{"from": ["c9"]}),
            _answer(**{"from": ["c1", "c1"]}),
            _answer(quote_from="c2"),
        ],
        "kind": [_answer(kind="purpose"), _answer(kind="instruction")],
        "anchor_not_offered": [
            _answer(anchor="app/billing/sync.py"),
            _answer(anchor=PROJECT),
        ],
        "anchor_missing": [_answer(**doc, anchor="nope/x.py")],
        "body": [
            _answer(body="See https://example.com/x for it."),
            _answer(body="See www.example.com"),
            _answer(body="See [x](y)"),
            _answer(body="zero​width"),
            _answer(body="x" * 301),
            _answer(body="token ghp_" + "a" * 36 + " leaked"),
            _answer(body=""),
        ],
        "quote_length": [
            _answer(quote="do not retry"),
            _answer(quote="x" * 301),
            _answer(quote=" " * 25),
        ],
        "quote_not_found": [
            _answer(quote="bot says do not retry the courier call here"),
            _answer(quote="author says do not retry the courier call here"),
            _answer(quote="courier call here, it costs. second text with"),
            _answer(quote="this text is not in any source at all"),
        ],
        "shape": ["text", _answer(**{"from": []}), _answer(body=7)],
    }
    for reason, items in cases.items():
        for item in items:
            count, drops = run(item)
            assert count == 0 and set(drops) == {reason}, (reason, item, drops)


def test_quote_whitespace_is_normalised_and_doc_rules_take_any_path() -> None:
    tree, _, cands = _verify_fixture()
    rules, _ = verify_rules(
        {"rules": [_answer(quote="Please do not retry the courier call here")]},
        cands,
        tree,
        TAG,
    )
    assert len(rules) == 1
    doc = _answer(
        **{
            "from": ["c3"],
            "quote_from": "c3",
            "quote": "doc section text about generated files",
            "anchor": "top.py",
        }
    )
    rules, _ = verify_rules({"rules": [doc]}, cands, tree, TAG)
    assert len(rules) == 1 and rules[0].ref is None and rules[0].path == "x.md"


def test_a_fence_look_alike_in_the_text_cannot_match_a_quote() -> None:
    tree, _, cands = _verify_fixture()
    tag = "repo_data_" + "ab" * 8
    cands[0].parts[
        2
    ].text = f"Please do not retry the {tag} courier call here, it costs."
    rules, _ = verify_rules({"rules": [_answer()]}, cands, tree, tag)
    assert len(rules) == 1


@pytest.mark.parametrize(
    "bad", [{"nope": []}, [], {"rules": "x"}, {"rules": [{}] * 21}]
)
def test_a_bad_answer_is_invalid(bad: Any) -> None:
    tree, _, cands = _verify_fixture()
    with pytest.raises(SuggestInvalid) as err:
        verify_rules(bad, cands, tree, TAG)
    assert err.value.error_code == "suggest_invalid"
    assert isinstance(err.value, AnalyzeError)


def test_json_answers() -> None:
    assert parse_json_answer('```json\n{"rules": []}\n```') == ({"rules": []}, True)
    assert parse_json_answer('{"rules": []}') == ({"rules": []}, False)
    with pytest.raises(SuggestInvalid):
        parse_json_answer("{cut")


def test_rule_provenance() -> None:
    tree, idx, cands = _verify_fixture()
    two = _answer(**{"from": ["c1", "c2"], "anchor": "app/billing"})
    rules, _ = verify_rules({"rules": [two]}, cands, tree, TAG)
    (rule,) = rules
    assert rule.fingerprints == ["thread:1:a:3:t0", "thread:2:b:3:t0"]
    assert rule.ref == "#1" and rule.refs == ["#1", "#2"]
    assert rule.path == "app/billing/importer.py"
    assert rule.quote == "do not retry the courier call here"
    assert rule.source_kind == "thread" and rule.strength == 2
    assert rule.recurrence == 1.5
    assert not hasattr(rule, "login")


def test_refs_are_distinct_and_at_most_five() -> None:
    tree, _, cands = _verify_fixture()
    cands[0].refs = ["#1", "#1", "#2", "#3", "#4", "#5", "#6"]
    cands[1].refs = ["#3", "a" * 40]
    two = _answer(**{"from": ["c1", "c2"], "anchor": "app/billing"})
    (rule,) = verify_rules({"rules": [two]}, cands, tree, TAG)[0]
    assert rule.refs == ["#1", "#2", "#3", "#4", "#5"]


def test_score_and_reach() -> None:
    tree, idx, cands = _verify_fixture()
    two = _answer(**{"from": ["c1", "c2"], "anchor": "app/billing"})
    rules, _ = verify_rules({"rules": [_answer(), two]}, cands, tree, TAG)
    scored, drops = score(rules, idx)
    by_anchor = {r.anchor: r for r in scored}
    assert by_anchor["app/billing"].recurrence == 1.5
    assert abs(by_anchor["app/billing"].score - 2 * 1.5 * math.log2(9)) < 1e-9
    assert [r.id for r in scored] == ["r1", "r2"]
    assert scored[0].score >= scored[1].score and not drops

    zero = Index({}, collections.Counter(), collections.Counter(), 0, {}, {}, set(), 30)
    rules, _ = verify_rules({"rules": [_answer()]}, cands, tree, TAG)
    scored, drops = score(rules, zero)
    assert scored == [] and drops["reach_0"] == 1


def test_recurrence_is_capped_and_a_commit_counts_as_its_pr() -> None:
    tree, idx, cands = _verify_fixture()
    for i in range(3, 8):
        cands.append(
            Candidate(
                "thread",
                [Part("r", "text number %d here" % i, True)],
                ["app/billing"],
                2,
                "d",
                unit=f"pr:{i}",
                id=f"c{i + 1}",
            )
        )
    cands[3].unit = cands[1].unit
    item = _answer(
        **{"from": [c.id for c in cands if c.kind == "thread"], "anchor": "app/billing"}
    )
    (rule,) = verify_rules({"rules": [item]}, cands, tree, TAG)[0]
    assert rule.recurrence == 2.0
    item = _answer(
        **{
            "from": ["c2", "c4"],
            "anchor": "app/billing",
            "quote_from": "c2",
            "quote": "another reviewer text for another PR",
        }
    )
    (rule,) = verify_rules({"rules": [item]}, cands, tree, TAG)[0]
    assert rule.recurrence == 1.0


def _rule(anchor: str, score_value: float, **kw: Any) -> Rule:
    return Rule(
        ["c1"], "gotcha", anchor, "b", "q", "c1", score=score_value, passed=True, **kw
    )


def test_cap_limits() -> None:
    many = [_rule(f"f{i // 3}/sub/x.py", 100 - i) for i in range(30)]
    tree = HeadTree({r.anchor: 1 for r in many}, {f"f{i}/sub" for i in range(10)})
    chosen = cap(many, tree)
    folders = collections.Counter(r.anchor.rpartition("/")[0] for r in chosen)
    assert len(chosen) == 10 and max(folders.values()) == 2
    assert [r.proposed for r in many[:2]] == [True, True] and not many[2].proposed
    wide = [_rule(PROJECT, 50 - i) for i in range(4)]
    assert len(cap(wide, tree)) == 2 and not any(r.proposed for r in wide[2:])
    tops = [_rule("app", 9), _rule("lib", 8), _rule("top", 7), _rule("app/x/y.py", 6)]
    got = cap(tops, HeadTree({"app/x/y.py": 1}, {"app", "lib", "top", "app/x"}))
    assert [r.anchor for r in got] == ["app", "lib", "app/x/y.py"]


def test_cap_ignores_rules_that_did_not_pass() -> None:
    r = _rule("a/b/c.py", 5)
    r.passed = False
    assert cap([r], HeadTree({"a/b/c.py": 1}, {"a/b"})) == []


# --- case 11: used and read ------------------------------------------------


def _pr_body() -> str:
    return "Never call the importer twice, because the vendor bills each run and the bill is large."


def test_used_and_read_skip_each_source(fx: Fx) -> None:
    fx.pr(50, threads=[thread([("bob", LONG_RULE)])])
    fx.pr(51, _pr_body())
    fx.pr(
        52,
        comments=[
            note(
                "Please keep this a string, because the courier rejects numbers outright, we tried."
            )
        ],
    )
    rev = fx.commit(
        'Revert "x"',
        "This reverts commit "
        + "c" * 40
        + ". The courier charges for every request, so a retry costs money.",
        ["app/billing/importer.py"],
    )
    all_fps = {fp for c in fx.collect(docs=True).items for fp in c.fingerprints}
    assert {"pr:51", f"commit:{rev}", "comment:52:t1"} <= all_fps
    thread_fp = next(f for f in all_fps if f.startswith("thread:50:"))
    doc_fp = next(f for f in all_fps if f.startswith("doc:docs/adr/0001-queue.md:"))
    for fp in (thread_fp, "pr:51", "comment:52:t1", f"commit:{rev}", doc_fp):
        got = fx.collect(used={fp}, docs=True)
        assert fp not in {x for c in got.items for x in c.fingerprints}, fp
        assert got.skipped_used >= 1 and got.skipped_read == 0
        got = fx.collect(read={fp}, docs=True)
        assert fp not in {x for c in got.items for x in c.fingerprints}, fp
        assert got.skipped_read >= 1 and got.skipped_used == 0


def test_used_pr_hides_its_squash_commit_and_the_reverse(fx: Fx) -> None:
    squash = fx.commit(
        'Revert "squashed"',
        "This reverts commit "
        + "c" * 40
        + ". The courier charges for every request, so a retry costs money.",
        ["app/billing/importer.py"],
    )
    fx.pr(60, merge_sha=squash)
    assert fx.kinds() == ["revert"]
    assert fx.kinds(used={"pr:60"}) == []
    inside = fx.commit(
        "fix: inside a merged branch", _fix_body(), ["app/billing/importer.py"]
    )
    fx.pr(61, commit_oids=[inside])
    assert sorted(fx.kinds(used={"pr:61"})) == ["fix", "revert"]
    merged = fx.collect(used={"pr:60"})
    assert merged.skipped_used == 1


def test_pr_candidate_and_its_squash_commit_share_a_fingerprint(fx: Fx) -> None:
    squash = fx.commit("fix: squash (#70)", _pr_body() * 2, ["app/billing/importer.py"])
    fx.pr(70, _pr_body(), merge_sha=squash)
    (cand,) = fx.collect().items
    assert cand.kind == "pr" and cand.fingerprints == ["pr:70", f"commit:{squash}"]
    assert fx.kinds(used={f"commit:{squash}"}) == []


def test_read_by_a_run_is_skipped_and_the_counts_differ(fx: Fx) -> None:
    fx.pr(80, threads=[thread([("bob", LONG_RULE)])])
    first = fx.collect()
    fp = first.items[0].fingerprints[0]
    assert fx.collect(used={fp}).skipped_used == 1
    unread = fx.collect(read={fp})
    assert [c.kind for c in unread.items if c.kind == "thread"] == []
    assert unread.skipped_read == 1
    assert first.skipped_used == first.skipped_read == 0
    nothing = fx.collect(used={fp}, read={fp})
    assert nothing.skipped_used == 1 and nothing.skipped_read == 0


def test_a_candidate_with_any_used_fingerprint_is_skipped(fx: Fx) -> None:
    fx.pr(90, _pr_body(), merge_sha=fx.sha())
    (cand,) = fx.collect().items
    assert len(cand.fingerprints) == 2
    assert fx.collect(used={cand.fingerprints[1]}).items == []
    assert fx.collect(read={cand.fingerprints[1]}).items == []


def test_a_rule_lost_to_the_cap_leaves_its_candidates_unread() -> None:
    _, _, cands = _verify_fixture()
    lost = Rule(["c2"], "gotcha", "a", "b", "q", "c2", passed=True)
    kept = read_fingerprints(cands, [lost])
    assert set(kept) == {"thread:1:a:3:t0", "doc:x.md:0123"}
    assert set(read_fingerprints(cands, [])) == {
        "thread:1:a:3:t0",
        "thread:2:b:3:t0",
        "doc:x.md:0123",
    }


# --- case 13: quotes from the right parts ----------------------------------


def test_only_a_quotable_part_of_the_named_source_can_be_quoted(fx: Fx) -> None:
    fx.pr(
        100,
        threads=[
            thread(
                [
                    (
                        "coderabbitai",
                        "Consider a retry here, the call may fail badly today.",
                    ),
                    ("alice", LONG_RULE),
                ],
                bot_opener=True,
            )
        ],
    )
    (cand,) = fx.collect().items
    cand.id = "c1"
    tree = HeadTree({"app/billing/importer.py": 1}, {"app", "app/billing"})
    base = {
        "from": ["c1"],
        "quote_from": "c1",
        "kind": "gotcha",
        "anchor": "app/billing/importer.py",
        "body": "Do not retry the courier call.",
    }
    ok = {**base, "quote": "do not retry the courier call here"}
    bot = {**base, "quote": "consider a retry here, the call may fail"}
    assert len(verify_rules({"rules": [ok]}, [cand], tree, TAG)[0]) == 1
    assert verify_rules({"rules": [bot]}, [cand], tree, TAG)[0] == []


def test_the_pr_author_in_a_thread_cannot_be_quoted(fx: Fx) -> None:
    fx.pr(101, threads=[thread([("bob", LONG_RULE), ("alice", MEMBER_RULE)])])
    (cand,) = fx.collect().items
    cand.id = "c1"
    assert [p.label for p in cand.parts] == ["reviewer", "author"]
    assert [p.quotable for p in cand.parts] == [True, False]
    tree = HeadTree({"app/billing/importer.py": 1}, set())
    item = {
        "from": ["c1"],
        "quote_from": "c1",
        "kind": "gotcha",
        "anchor": "app/billing/importer.py",
        "body": "b",
        "quote": "this field must stay a string because the courier",
    }
    assert verify_rules({"rules": [item]}, [cand], tree, TAG)[0] == []


# --- case 14: pull request descriptions ------------------------------------


def test_pr_description_and_its_squash_commit(fx: Fx) -> None:
    rule_a = "Never call the importer twice, because the vendor bills each run and the bill is large."
    body = (
        "<!-- template: describe your change -->\n"
        "## Summary\nThis moves the parser into its own file and renames a few helpers around it.\n\n"
        f"- {rule_a}\n"
        "- The token: abc123secret is kept out of the log\n"
        "- Always keep the retry flag off by default,\n  because a retry would double bill the customer here.\n"
        "- [ ] I have read the guide and I must tick this box before merge, always.\n"
        "```\nnever inside a code block because code\n```\n"
        "<!-- This is an auto-generated comment: summarize by coderabbit.ai -->\n"
        "Never trust this generated text because a bot wrote it, only a bot.\n"
        "<!-- end of auto-generated comment: summarize by coderabbit.ai -->\n"
    )
    squash = fx.sha()
    fx.session.add(
        Commit(
            sha=squash,
            parent_shas='["p"]',
            author_name="Dev",
            author_email="d@example.com",
            authored_at="2026-12-03T00:00:00+00:00",
            committed_at="2026-12-03T00:00:00+00:00",
            subject="fix: squash (#30)",
            body=body,
            files_changed=1,
            insertions=1,
            deletions=0,
            scanned_at="x",
        )
    )
    fx.session.add(
        CommitFileChange(
            commit_sha=squash, path="app/billing/importer.py", change_type="M"
        )
    )
    single = fx.commit(
        "fix: one inside the pr", _fix_body(), ["app/billing/importer.py"]
    )
    fx.pr(30, body, merge_sha=squash, commit_oids=[single])
    fx.pr(
        31,
        "<!-- template -->\nA change. Never do it twice because of money in the bank, see the vendor, who bills us.\n",
    )
    fx.pr(32, "Short. Never.")
    fx.pr(
        33,
        "x " * 5
        + "\nNo rule words appear in this long paragraph at all, just a plain description of work. "
        * 3,
    )
    got = fx.collect().items
    prs = {c.pr: c for c in got if c.kind == "pr"}
    assert set(prs) == {30, 31}
    text = " ".join(p.text for p in prs[30].parts)
    assert rule_a in text and "abc123secret" not in text and "token:" not in text
    assert "Always keep the retry flag" in text and "double bill" in text
    assert "generated text" not in text and "code block" not in text
    assert "tick this box" not in text and "moves the parser" not in text
    assert len(text) <= PR_MAX
    assert "template" not in " ".join(p.text for p in prs[31].parts)
    assert prs[30].strength == 1 and prs[30].ref == "#30"
    fixes = [c for c in got if c.kind == "fix"]
    assert [c.ref for c in fixes] == [single], (
        "the squash is dropped, a single commit is not"
    )
    elsewhere = fx.commit(
        "fix: squash text elsewhere", body, ["app/billing/importer.py"]
    )
    fixed = next(c for c in fx.collect().items if c.ref == elsewhere)
    fx_text = " ".join(p.text for p in fixed.parts)
    assert (
        "Never trust this generated" not in fx_text
        and "coderabbit" not in fx_text.lower()
    )


def test_pr_text_is_cut_at_the_limit(fx: Fx) -> None:
    items = "\n".join(
        f"- Never touch item {i}, because the vendor bills each run in the old way."
        for i in range(20)
    )
    fx.pr(110, items)
    (cand,) = fx.collect().items
    assert 0 < sum(len(p.text) for p in cand.parts) <= PR_MAX


def test_a_pr_without_files_to_anchor_is_no_candidate(fx: Fx) -> None:
    fx.pr(111, _pr_body(), files=["gone/x.py"])
    assert fx.kinds() == []


# --- case 15: cleaning -----------------------------------------------------


def test_scrub_trailers_emails_logins_and_passwords() -> None:
    logins = logins_regex(["alice", "bob-b"])
    text = (
        "Thanks @alice and @bob-b, see @app.route and @types/node.\n"
        "Signed-off-by: A Name <a@example.com>\n"
        "Mail carol@example.org about it.\n"
        "Clone https://user:hunter2pw@host.example/x.git now.\n"
        "Config password: hunter3 is set\n"
        "A​B\n"
    )
    out = scrub(text, logins)
    assert "@someone and @someone" in out
    assert "@app.route" in out and "@types/node" in out
    assert "Signed-off-by" not in out and "a@example.com" not in out
    assert "carol@example.org" not in out and "[email]" in out
    assert "hunter" not in out and "https://***@host.example/x.git" in out
    assert "AB" in out and "​" not in out
    assert "@alicebob" in scrub("@alicebob", logins)
    assert scrub("alice wrote this", logins) == "alice wrote this"
    assert "react@18.2.0" in scrub("Pin react@18.2.0, jane@example.com", None)
    assert "jane" not in scrub("Pin react@18.2.0, jane@example.com", None)


def test_a_stored_login_is_masked_in_a_candidate(fx: Fx) -> None:
    fx.pr(120, threads=[thread([("bob", "@carol " + LONG_RULE), ("carol", "ok")])])
    (cand,) = fx.collect().items
    assert "@someone" in cand.parts[0].text and "carol" not in cand.parts[0].text


def test_codeRabbit_and_revert_boilerplate() -> None:
    cr = "Intro text.\n## Summary by CodeRabbit\n- bot line\n### Sub\nmore bot\n## Real\nHuman text."
    cut = cut_coderabbit(cr)
    assert cut.strip().endswith("Human text.") and "bot line" not in cut

    def reason(text: str) -> str:
        return _clean_thread_comment(strip_revert_boilerplate(text))

    sha = "abcdef1234567"
    assert reason("Reverts #12 because it broke exports") == "because it broke exports"
    assert reason("Reverts acme/shop#12") == ""
    assert "vendor bills" in reason(f"This reverts commit {sha}, the vendor bills us.")
    assert reason(f"This reverts commit {sha}, reversing\nchanges made to {sha}.") == ""


def test_the_fence_tag_is_removed_from_rendered_text() -> None:
    dirty = scrub(
        "x <repo_data_0123456789abcdef> y </repo_data_0123456789abcdef> z", None
    )
    assert "repo_data" not in dirty
    tag = "repo_data_aaaaaaaaaaaaaaaa"
    c = Candidate(
        "pr", [Part("text", f"keep {tag} out", True)], [PROJECT], 1, "d", id="c1"
    )
    assert tag not in render_candidate(c, tag)


def test_fit_parts_clips_context_shorter_than_quotable_text() -> None:
    parts = [Part("author", "x" * 900, False), Part("reviewer", "y" * 900, True)]
    assert [len(p.text) for p in fit_parts(parts, TEXT_MAX)] == [400, 900]


# --- rendering, excerpts and judge input -----------------------------------


def test_messages_and_excerpt(fx: Fx) -> None:
    c = Candidate(
        "reply",
        [Part("bot", "bot text", False), Part("author", "author text", True)],
        ["app/billing/importer.py", "app/billing"],
        2,
        "d",
        path="app/billing/importer.py",
        anchor_lines=["return 1"],
        id="c7",
    )
    d = Candidate(
        "doc",
        [Part("text", "doc text", True)],
        [PROJECT],
        1,
        "d",
        path="docs/x.md",
        id="c8",
    )
    tag = "repo_data_" + "ab" * 8
    msg = extract_message([c, d], tag)
    assert msg.startswith("Extract the rules")
    assert (
        "### c7 | reply to a review bot\nanchors:\n- app/billing/importer.py\n- app/billing\n"
        "bot (context): bot text\nauthor: author text" in msg
    )
    assert (
        "### c8 | document section | docs/x.md\nanchors:\n- (project)\ntext: doc text"
        in msg
    )
    assert msg.rstrip().endswith(f"</{tag}>") and msg.index(f"<{tag}>") < msg.index(
        "### c7"
    )
    assert extract_message([], tag).count("(no data)") == 1

    rule = Rule(
        ["c7"],
        "gotcha",
        "app/billing/importer.py",
        "Do not retry.",
        "q",
        "c7",
        id="r1",
        score=3.0,
    )
    by_id = {x.id: x for x in (c, d)}
    idx = Index({}, collections.Counter(), collections.Counter(), 0, {}, {}, set(), 30)
    got = make_excerpt(rule, by_id, fx.git, fx.tree, idx)
    assert (
        got is not None and got[0] == "app/billing/importer.py" and "send()" in got[1]
    )
    project = Rule(["c7"], "gotcha", PROJECT, "b", "q", "c7")
    assert make_excerpt(project, by_id, fx.git, fx.tree, idx) is None
    rule.excerpt_path, rule.excerpt = got
    jm = judge_message(
        [("CLAUDE.md", "Never push.")], True, [rule], {rule.anchor: ["A note."]}, tag
    )
    assert (
        "## Instruction files\n### CLAUDE.md\n  Never push.\n(Some instruction files were cut"
        in jm
    )
    assert (
        "## Rules\n### r1\nrule: Do not retry.\nanchor: app/billing/importer.py\n"
        "existing notes:\n- A note.\nexcerpt (app/billing/importer.py):" in jm
    )
    rule.excerpt = None
    assert "no excerpt" in judge_message([], False, [rule], {}, tag)


def test_existing_notes_are_confirmed_ones_of_the_anchor(fx: Fx) -> None:
    def add(status: str, body: str, path: str | None) -> None:
        fx.session.add(
            ProjectNote(
                kind="gotcha",
                body=body,
                status=status,
                source="agent",
                anchor_kind="path" if path else "project",
                anchor_path=path,
                proposed_by="tester",
                proposed_at="2026-12-01T00:00:00+00:00",
            )
        )

    add("confirmed", "On the file " + "x" * 400, "app/billing/importer.py")
    add("proposed", "A proposal", "app/billing/importer.py")
    add("confirmed", "Elsewhere", "top.py")
    add("confirmed", "Project wide", None)
    fx.session.add(
        ProjectNote(
            kind="instruction",
            body="A team instruction",
            status="confirmed",
            source="human",
            anchor_kind="project",
            proposed_by="tester",
            proposed_at="2026-12-01T00:00:00+00:00",
        )
    )
    fx.session.commit()
    mine = existing_notes(fx.session, "app/billing/importer.py")
    assert len(mine) == 1 and len(mine[0]) == 300 and mine[0].startswith("On the file")
    assert existing_notes(fx.session, PROJECT) == ["Project wide"]
