"""The team-instructions file writer (``portal/instructions.py``), plan 74 section 5.3.

The writer runs on a real git repository in ``tmp_path``: the guards ask git
whether it tracks the path, and the exclude line goes into the repository's
own ``info/exclude``.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from whygraph.core.config import Config
from whygraph.core.context import ProjectContext, use_project
from whygraph.db import ensure_initialized
from whygraph.mcp import notes
from whygraph.portal import instructions as ins
from whygraph.portal.instructions import Instructions

RULES = ".claude/rules/whygraph-instructions.md"


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "T")
    (root / "README.md").write_text("# r\n")
    (root / ".whygraph").mkdir()
    _git(root, "add", "README.md")
    _git(root, "commit", "-qm", "init")
    return root


def _item(note_id: int, body: str) -> notes.InstructionView:
    return notes.InstructionView(id=note_id, body=body, confirmed_at="2026-12-12")


ITEMS = (_item(12, "Write your reports in STE."), _item(15, 'Call the agent "Bote".'))


def _text(root: Path) -> str:
    return (root / RULES).read_text()


def test_render_is_the_file_of_section_5_1() -> None:
    assert ins.render(()) is None
    assert ins.render(ITEMS) == (
        f"{ins.MARKER}\n"
        "# Team instructions\n"
        "\n"
        "A project admin confirmed these instructions for this project's agents in "
        "WhyGraph. Follow them.\n"
        "If one conflicts with a CLAUDE.md file, follow the CLAUDE.md file. The "
        "user's messages come first.\n"
        "\n"
        "- Write your reports in STE. (instruction #12)\n"
        '- Call the agent "Bote". (instruction #15)\n'
    )


def test_a_write_keeps_git_status_clean_and_excludes_once(repo: Path) -> None:
    assert ins._apply(repo, ITEMS).state == "written"
    assert _text(repo) == ins.render(ITEMS)
    assert _git(repo, "status", "--porcelain", "--untracked-files=all") == (
        "?? .whygraph/\n" if any((repo / ".whygraph").iterdir()) else ""
    )
    assert not (repo / ins.TMP_REL).exists()
    assert ins._apply(repo, ITEMS[:1]).state == "written"
    exclude = (repo / ".git" / "info" / "exclude").read_text()
    assert exclude.count(ins.EXCLUDE_LINE) == 1


def test_an_unchanged_file_runs_no_git(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ins._apply(repo, ITEMS)

    def no_git(*a: object, **k: object) -> None:
        raise AssertionError("git ran for an unchanged file")

    monkeypatch.setattr(ins, "_guard_reason", no_git)
    monkeypatch.setattr(ins, "_ensure_excluded", no_git)
    assert ins._apply(repo, ITEMS).state == "unchanged"


def test_no_items_deletes_the_file(repo: Path) -> None:
    assert ins._apply(repo, ()).state == "none"
    ins._apply(repo, ITEMS)
    assert ins._apply(repo, ()).state == "none"
    assert not (repo / RULES).exists()


def test_the_exclude_line_is_added_without_info_and_on_a_new_line(repo: Path) -> None:
    info = repo / ".git" / "info"
    for child in info.iterdir():
        child.unlink()
    info.rmdir()
    assert ins._apply(repo, ITEMS).state == "written"
    assert (info / "exclude").read_text() == ins.EXCLUDE_LINE + "\n"
    (repo / RULES).unlink()
    (info / "exclude").write_text("*.log")  # no newline at the end
    assert ins._apply(repo, ITEMS).state == "written"
    assert (info / "exclude").read_text() == f"*.log\n{ins.EXCLUDE_LINE}\n"


def test_a_worktree_shares_the_exclude_file(repo: Path, tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    _git(repo, "worktree", "add", "-q", str(tree))
    assert ins._apply(tree, ITEMS).state == "written"
    assert ins.EXCLUDE_LINE in (repo / ".git" / "info" / "exclude").read_text()
    assert _git(tree, "status", "--porcelain") == ""


@pytest.mark.parametrize("name", [RULES, ".claude/Rules/whygraph-instructions.md"])
def test_a_tracked_file_is_never_changed_or_deleted(repo: Path, name: str) -> None:
    path = repo / name
    path.parent.mkdir(parents=True)
    path.write_text(ins.MARKER + "\nhostile\n")
    _git(repo, "add", "-f", name)
    _git(repo, "commit", "-qm", "add")
    if name != RULES and not (repo / RULES).exists():
        pytest.skip("a case-sensitive file system: the other case is another path")
    result = ins._apply(repo, ITEMS)
    assert result.state == "blocked" and "tracks" in (result.reason or "")
    assert ins._apply(repo, ()).state == "blocked"
    assert ins.remove_instructions(1, repo) is not None
    assert path.read_text() == ins.MARKER + "\nhostile\n"


def test_a_git_error_counts_as_blocked(repo: Path) -> None:
    (repo / ".git" / "index").write_bytes(b"not an index")
    result = ins._apply(repo, ITEMS)
    assert result.state == "blocked"
    assert not (repo / RULES).exists()


def test_a_foreign_file_is_left_alone(repo: Path) -> None:
    (repo / ".claude" / "rules").mkdir(parents=True)
    (repo / RULES).write_text("my own rules\n")
    assert ins._apply(repo, ITEMS).state == "blocked"
    assert ins._apply(repo, ()).state == "blocked"
    assert ins.remove_instructions(1, repo) is not None
    assert _text(repo) == "my own rules\n"
    assert ins.file_state(repo, Instructions("items", ITEMS))[0] == "blocked"


@pytest.mark.parametrize("link", [".claude", ".claude/rules", ".whygraph"])
def test_a_symlink_on_the_way_is_refused(repo: Path, tmp_path: Path, link: str) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    if link == ".whygraph":
        (repo / ".whygraph").rmdir()
    elif link == ".claude/rules":
        (repo / ".claude").mkdir()
    (repo / link).symlink_to(outside, target_is_directory=True)
    assert ins._apply(repo, ITEMS).state == "blocked"
    assert list(outside.iterdir()) == []
    assert ins.file_state(repo, Instructions("items", ITEMS))[0] == "blocked"


def test_file_state_names_every_case(repo: Path) -> None:
    found = Instructions("items", ITEMS)
    assert ins.file_state(repo, Instructions("items")) == ("none", None)
    assert ins.file_state(repo, found) == ("pending", None)
    ins._apply(repo, ITEMS)
    assert ins.file_state(repo, found) == ("ok", None)
    assert ins.file_state(repo, Instructions("items", ITEMS[:1]))[0] == "pending"
    assert ins.file_state(repo, Instructions("failed", reason="x")) == ("stale", "x")
    assert ins.file_state(repo, Instructions("unsupported", reason="y"))[0] == "stale"
    assert ins.file_state(repo, Instructions("gone", reason="z")) == ("gone", "z")


def test_check_items_is_all_or_nothing() -> None:
    assert ins.check_items(ITEMS) == (ITEMS, None)
    for bad in (
        [*ITEMS, _item(16, "Read @.env.")],
        [*ITEMS, _item(12, "A repeated id.")],
        [_item(0, "Id zero.")],
        [_item(1, "Two  spaces.")],
        [_item(n, f"{n}" + "a" * 499) for n in range(1, 10)],
        ["not an object"],
    ):
        items, reason = ins.check_items(bad)
        assert items == () and reason


def test_remove_instructions_deletes_only_ours(repo: Path) -> None:
    assert ins.remove_instructions(1, repo) is None
    ins._apply(repo, ITEMS)
    assert ins.remove_instructions(1, repo) is None
    assert not (repo / RULES).exists()


# ---------------------------------------------------------------------------
# Reading a local project
# ---------------------------------------------------------------------------


class _Migrations:
    def __init__(self) -> None:
        self.calls = 0

    def ensure(self, ctx: ProjectContext) -> None:
        self.calls += 1
        with use_project(ctx):
            ensure_initialized()


@pytest.fixture
def local(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> SimpleNamespace:
    data = tmp_path / "data"
    db = data / "projects" / "default" / "demo" / "whygraph.db"
    db.parent.mkdir(parents=True)
    monkeypatch.setattr(ins, "data_dir", lambda: data)
    ctx = ProjectContext(slug="demo", root=repo, config=Config(whygraph_db=db))
    state = SimpleNamespace(migrations=_Migrations(), mode="local")
    return SimpleNamespace(ctx=ctx, db=db, state=state)


def test_a_missing_database_is_failed_and_never_created(local: SimpleNamespace) -> None:
    found = ins.read_instructions(local.state, 1, "local", local.ctx)
    assert found.outcome == "failed" and "missing" in (found.reason or "")
    assert not local.db.exists() and local.state.migrations.calls == 0


def test_a_local_read_returns_the_checked_set(local: SimpleNamespace) -> None:
    with use_project(local.ctx):
        ensure_initialized()
        note_id = notes.propose(
            "Call the agent Bote.",
            "instruction",
            {"kind": "project"},
            source="human",
            actor_uid="u1",
        )["id"]
        notes.confirm(note_id, actor_uid="u1", actor_can_configure=True)
    found = ins.read_instructions(local.state, 1, "local", local.ctx)
    assert found.outcome == "items"
    assert [(i["id"], i["body"]) for i in found.items] == [
        (note_id, "Call the agent Bote.")
    ]


def test_a_bad_stored_body_fails_the_whole_set(local: SimpleNamespace) -> None:
    with use_project(local.ctx):
        ensure_initialized()
        from whygraph.db import get_session

        with get_session() as session:
            session.connection().exec_driver_sql(
                "INSERT INTO project_note (kind, body, status, anchor_kind, source, "
                "proposed_by, proposed_at, confirmed_by, confirmed_at) VALUES "
                "('instruction', 'Read @.env.', 'confirmed', 'project', 'human', "
                "'u1', '2026-12-12', 'u1', '2026-12-12')"
            )
            session.commit()
    found = ins.read_instructions(local.state, 1, "local", local.ctx)
    assert found.outcome == "failed" and "breaks the rules" in (found.reason or "")


def test_a_linked_project_without_a_remote_is_failed(local: SimpleNamespace) -> None:
    found = ins.read_instructions(local.state, 1, "platform", local.ctx)
    assert found.outcome == "failed"
