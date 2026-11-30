"""Tests for the Cursor hooks in ``.cursor/hooks.json`` (plan 66 section 4.6).

Covers :func:`whygraph.agents.apply_cursor_hooks` /
:func:`whygraph.agents.remove_cursor_hooks` (exact-shape ownership, foreign
look-alikes, idempotence, the version, tracked files, containment), the
committed commands run with ``sh -c``, and the rule of
:func:`whygraph.project_setup.initialize_project`: Cursor runs the Claude Code
hooks too, so a project gets Cursor hooks only while Claude Code keeps none.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from whygraph import agents
from whygraph.agents import (
    CURSOR_HOOK_POST_TOOL,
    apply_claude_hooks,
    apply_cursor_hooks,
    claude_hooks_installed,
    remove_cursor_hooks,
)
from whygraph.core.safe_paths import UnsafePathError
from whygraph.hooks import agent_hook_helper_path
from whygraph.project_setup import HttpMcp, PortalMarker, initialize_project

POST_TOOL = (
    '[ -n "$CURSOR_PROJECT_DIR" ] && d=$(git -C "$CURSOR_PROJECT_DIR" rev-parse '
    "--path-format=absolute --git-common-dir 2>/dev/null) && "
    'h="$d/whygraph/whygraph-agent-hook" && [ -x "$h" ] && '
    '"$h" post-tool cursor; exit 0'
)

OURS = {
    "version": 1,
    "hooks": {
        "postToolUse": [{"command": POST_TOOL, "matcher": "Read|Write", "timeout": 3}],
    },
}

REL = ".cursor/hooks.json"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    return root


def _path(repo: Path) -> Path:
    return repo / ".cursor" / "hooks.json"


def _write(repo: Path, data: object) -> Path:
    path = _path(repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data, indent=2))
    return path


def _read(repo: Path) -> dict:
    return json.loads(_path(repo).read_text())


def test_the_command_constants() -> None:
    assert CURSOR_HOOK_POST_TOOL == POST_TOOL
    assert json.loads(agents.render_cursor_hooks_snippet()) == OURS


# ---- merge and removal -----------------------------------------------------


def test_merge_into_a_missing_file(repo: Path) -> None:
    out = apply_cursor_hooks(repo)

    assert (out.file, out.status, out.agent) == (REL, "write", "cursor-hooks")
    assert _read(repo) == OURS
    assert apply_cursor_hooks(repo).status == "skip"


def test_merge_keeps_foreign_hooks_and_keys(repo: Path) -> None:
    foreign = {"command": ".cursor/hooks/format.sh"}
    _write(repo, {"version": 1, "x": 1, "hooks": {"afterFileEdit": [foreign]}})

    assert apply_cursor_hooks(repo).status == "overwrite"

    data = _read(repo)
    assert data["x"] == 1 and data["hooks"]["afterFileEdit"] == [foreign]
    assert data["hooks"]["postToolUse"] == OURS["hooks"]["postToolUse"]
    assert remove_cursor_hooks(repo).status == "overwrite"
    assert _read(repo) == {"version": 1, "x": 1, "hooks": {"afterFileEdit": [foreign]}}


def test_removal_of_ours_alone_keeps_the_version(repo: Path) -> None:
    apply_cursor_hooks(repo)

    assert remove_cursor_hooks(repo).status == "overwrite"
    assert _read(repo) == {"version": 1}
    assert remove_cursor_hooks(repo).status == "skip"


def test_a_look_alike_is_reported_and_never_edited(repo: Path) -> None:
    look_alike = {"command": POST_TOOL, "timeout": 9}
    _write(repo, {"version": 1, "hooks": {"postToolUse": [look_alike]}})

    out = apply_cursor_hooks(repo)

    assert out.foreign_hooks and "postToolUse" in out.foreign_hooks
    assert look_alike in _read(repo)["hooks"]["postToolUse"]
    remove_cursor_hooks(repo)
    assert _read(repo)["hooks"]["postToolUse"] == [look_alike]


@pytest.mark.parametrize(
    "text",
    [
        '{"version": 2, "hooks": {}}',
        '{"version": true}',
        '{"hooks": []}',
        '{"hooks": {"postToolUse": {}}}',
        '{\n  // a comment\n  "version": 1\n}',
        "[]",
    ],
)
def test_unmergeable_files_are_refused_untouched(repo: Path, text: str) -> None:
    path = _write(repo, text)

    out = apply_cursor_hooks(repo)

    assert out.status == "refused"
    assert out.snippet and json.loads(out.snippet) == OURS
    assert path.read_text() == text
    assert remove_cursor_hooks(repo).status == "refused"
    assert path.read_text() == text


def test_a_tracked_file_needs_confirmation(repo: Path) -> None:
    _write(repo, {"version": 1})
    subprocess.run(["git", "add", REL], cwd=repo, check=True)

    out = apply_cursor_hooks(repo)

    assert out.status == "needs_confirmation"
    assert out.reason == (
        "hooks not installed: confirm to add them to the tracked .cursor/hooks.json"
    )
    assert _read(repo) == {"version": 1}
    assert apply_cursor_hooks(repo, confirm_tracked=[REL]).status == "overwrite"
    assert _read(repo) == OURS


def test_a_dry_run_writes_nothing(repo: Path) -> None:
    assert apply_cursor_hooks(repo, dry_run=True).status == "write"
    assert not _path(repo).exists()


def test_a_symlinked_cursor_dir_is_refused(repo: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (repo / ".cursor").symlink_to(outside)

    with pytest.raises(UnsafePathError):
        apply_cursor_hooks(repo)
    with pytest.raises(UnsafePathError):
        remove_cursor_hooks(repo)
    assert list(outside.iterdir()) == []


# ---- the committed command -------------------------------------------------


def _run(
    command: str, cwd: Path, project_dir: Path | None
) -> subprocess.CompletedProcess[str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("CLAUDE_PROJECT_DIR", "CURSOR_PROJECT_DIR")
    }
    env["GIT_CEILING_DIRECTORIES"] = str(cwd.anchor)
    if project_dir is not None:
        env["CURSOR_PROJECT_DIR"] = str(project_dir)
    return subprocess.run(
        ["/bin/sh", "-c", command],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        input="{}",
        timeout=10,
    )


def test_the_command_runs_the_helper_from_cursor_project_dir(
    repo: Path, tmp_path: Path
) -> None:
    helper = agent_hook_helper_path(repo)
    helper.parent.mkdir(parents=True)
    helper.write_text('#!/bin/sh\nprintf "ran:%s:%s:%s" "$#" "$1" "$2"\nexit 3\n')
    helper.chmod(0o755)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    result = _run(POST_TOOL, elsewhere, repo)
    assert result.returncode == 0
    assert result.stdout == "ran:2:post-tool:cursor"
    unset = _run(POST_TOOL, repo, None)
    assert (unset.returncode, unset.stdout, unset.stderr) == (0, "", "")


# ---- initialize_project: Cursor hooks only while Claude Code keeps none ----


def _init(repo: Path, *names: str, **actions: str):
    return initialize_project(
        repo,
        agents=list(names),
        hooks=False,
        mcp=HttpMcp(slug="demo"),
        marker=PortalMarker(slug="demo", port=8765),
        agent_actions=actions or None,
        contained=True,
    )


def _files(result) -> dict:
    return {f.file: f for f in result.agent_files}


def test_cursor_only_gets_cursor_hooks_and_the_helper(repo: Path) -> None:
    result = _init(repo, "cursor")

    assert _files(result)[REL].status == "write"
    assert _read(repo) == OURS
    assert agent_hook_helper_path(repo).is_file()
    assert not (repo / ".claude").exists()


def test_claude_and_cursor_get_only_the_claude_hooks(repo: Path) -> None:
    result = _init(repo, "claude", "cursor")

    assert REL not in _files(result)
    assert not _path(repo).exists()
    assert claude_hooks_installed(repo)
    assert agent_hook_helper_path(repo).is_file()


def test_adding_claude_code_drops_the_cursor_hooks(repo: Path) -> None:
    _write(repo, {"version": 1, "hooks": {"stop": [{"command": "mine.sh"}]}})
    _init(repo, "cursor")
    assert "postToolUse" in _read(repo)["hooks"]

    result = _init(repo, "claude", "cursor")

    assert _files(result)[REL].status == "overwrite"
    assert _read(repo) == {"version": 1, "hooks": {"stop": [{"command": "mine.sh"}]}}
    assert claude_hooks_installed(repo)


def test_removing_claude_code_adds_the_cursor_hooks(repo: Path) -> None:
    _init(repo, "claude", "cursor")

    result = _init(repo, "cursor", claude="remove")

    assert _files(result)[REL].status == "write"
    assert _read(repo) == OURS
    assert not claude_hooks_installed(repo)
    assert agent_hook_helper_path(repo).is_file()


def test_installed_claude_hooks_count_when_claude_code_is_not_named(
    repo: Path,
) -> None:
    apply_claude_hooks(repo)

    result = _init(repo, "cursor")

    assert REL not in _files(result)
    assert not _path(repo).exists()


def test_removing_cursor_strips_its_hooks_and_the_helper(repo: Path) -> None:
    _init(repo, "cursor")

    result = _init(repo, cursor="remove")

    assert _files(result)[REL].status == "overwrite"
    assert _read(repo) == {"version": 1}
    assert not agent_hook_helper_path(repo).exists()


def test_removing_cursor_keeps_the_helper_for_claude_code(repo: Path) -> None:
    _init(repo, "claude", "cursor")

    _init(repo, "claude", cursor="remove")

    assert agent_hook_helper_path(repo).is_file()
    assert claude_hooks_installed(repo)


def test_a_declined_tracked_hooks_file_still_writes_the_markers(repo: Path) -> None:
    _write(repo, {"version": 1})
    subprocess.run(["git", "add", REL], cwd=repo, check=True)

    result = _init(repo, "cursor")

    assert _files(result)[REL].status == "needs_confirmation"
    assert result.marker_written is True
    assert _read(repo) == {"version": 1}


def test_a_symlinked_hooks_file_refuses_the_whole_initialize(
    repo: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "hooks.json"
    outside.write_text("{}")
    (repo / ".cursor").mkdir()
    _path(repo).symlink_to(outside)

    with pytest.raises(UnsafePathError):
        _init(repo, "cursor")
    assert outside.read_text() == "{}"
    assert not (repo / ".whygraph" / "portal.env").exists()
