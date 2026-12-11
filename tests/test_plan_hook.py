"""Tests for the ``wg-plan`` hook script (plan 68, sections 5.11 and 6.12).

Each test runs the script as Claude Code does: a child process with the hook
input as JSON on stdin, in a temporary project.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

SKILL = (
    Path(__file__).resolve().parent.parent
    / "src"
    / "whygraph"
    / "assets"
    / "claude-code"
    / "skills"
    / "wg-plan"
)
SCRIPT = SKILL / "plan_hook.py"
SID = "5b0c7a52-1f0e-4a43-9d38-2f0b8d6c9a11"


def _plan(status: str = "APPROVED", approved: bool = True, log: str = "") -> str:
    header = f"**Status:** {status}\n"
    if approved:
        header += "**Approved:** 2026-12-11\n**Commits:** yes\n**Base:** abc1234\n"
    return (
        f"# Plan: P\n\n{header}**Verdict:** BUILD\n**Objective:** O.\n**Non-goals:** N.\n\n"
        "## Acceptance\n1. A. - **Check:** `t`\n\n## Steps\n\n"
        "1. **Tests**\n   - **Files:** tests/test_a.py\n   - **Change:** C.\n"
        "   - **Model:** lead (test)\n   - **Verify:** `t`\n\n"
        "2. **Code**\n   - **Files:** src/a.py\n   - **Change:** C.\n   - **Depends on:** 1\n"
        "   - **Model:** lead (implement)\n   - **Verify:** `t`\n\n"
        f"## Open questions\nNone.\n\n## Implementation log\n{log}"
    )


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / ".whygraph").mkdir(parents=True)
    (root / "docs" / "plans").mkdir(parents=True)
    return root.resolve()


def run(
    project: Path,
    mode: str,
    data: dict,
    env: dict[str, str] | None = None,
) -> str:
    full_env = {k: v for k, v in os.environ.items() if k != "WHYGRAPH_PLAN_HOOKS"}
    full_env["CLAUDE_PROJECT_DIR"] = str(project)
    full_env.update(env or {})
    result = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), mode],
        input=json.dumps({"session_id": SID, "cwd": str(project), **data}),
        capture_output=True,
        text=True,
        env=full_env,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    return result.stdout


def write_plan(project: Path, text: str, name: str = "p.md") -> Path:
    path = project / "docs" / "plans" / name
    path.write_text(text, encoding="utf-8")
    return path


def see(project: Path, path: Path, tool: str = "Write", **tool_input: str) -> str:
    return run(
        project,
        "seen",
        {"tool_name": tool, "tool_input": {"file_path": str(path), **tool_input}},
    )


def try_edit(project: Path, rel: str, tool: str = "Edit") -> str:
    return run(
        project,
        "edit",
        {"tool_name": tool, "tool_input": {"file_path": str(project / rel)}},
    )


def act(project: Path) -> None:
    """Change a file other than the plan, as a step of the run does."""
    see(project, project / "src" / "a.py", "Edit", new_string="x = 1")


def pointer(project: Path) -> dict:
    return json.loads((project / ".whygraph" / "plan-runs" / f"{SID}.json").read_text())


# --- no plan run: every hook is silent -------------------------------------------------


def test_without_a_pointer_every_hook_is_silent(project: Path) -> None:
    assert try_edit(project, "src/a.py") == ""
    assert run(project, "stop", {}) == ""
    assert see(project, project / "src" / "a.tsx", "Write", content="#fff") == ""


def test_a_file_that_is_not_a_plan_sets_no_pointer(project: Path) -> None:
    readme = project / "README.md"
    readme.write_text("# Readme\n")
    see(project, readme)
    assert not (project / ".whygraph" / "plan-runs").exists()


@pytest.mark.parametrize("status", ["DONE", "STOPPED"])
def test_a_closed_plan_is_never_the_sessions_plan(project: Path, status: str) -> None:
    path = write_plan(project, _plan(status))
    see(project, path)
    assert try_edit(project, "src/a.py") == ""
    assert run(project, "stop", {}) == ""


def test_a_plan_closed_after_the_pointer_silences_the_hooks(project: Path) -> None:
    path = write_plan(project, _plan("PROPOSAL", approved=False))
    see(project, path)
    path.write_text(_plan("STOPPED", approved=False), encoding="utf-8")
    assert try_edit(project, "src/a.py") == ""


# --- the approval gate -----------------------------------------------------------------


def test_the_gate_denies_a_change_before_the_approval(project: Path) -> None:
    path = write_plan(project, _plan("PROPOSAL", approved=False))
    see(project, path, "Write")
    assert pointer(project) == {"plan": "docs/plans/p.md", "blocks": 0, "active": False}
    answer = json.loads(try_edit(project, "src/a.py"))
    output = answer["hookSpecificOutput"]
    assert output["hookEventName"] == "PreToolUse"
    assert output["permissionDecision"] == "deny"
    assert "docs/plans/p.md has no Approved line" in output["permissionDecisionReason"]
    assert json.loads(try_edit(project, "src/b.py", "Write"))
    assert try_edit(project, "docs/plans/p.md") == ""


def test_the_gate_opens_after_the_approval(project: Path) -> None:
    path = write_plan(project, _plan("PROPOSAL", approved=False))
    see(project, path)
    path.write_text(_plan("APPROVED"), encoding="utf-8")
    assert try_edit(project, "src/a.py") == ""


def test_other_tools_are_never_gated(project: Path) -> None:
    see(project, write_plan(project, _plan("PROPOSAL", approved=False)))
    assert try_edit(project, "src/a.py", "Bash") == ""


# --- the stop gate ---------------------------------------------------------------------


def test_the_stop_gate_blocks_once_per_stop_and_three_times_a_run(
    project: Path,
) -> None:
    see(project, write_plan(project, _plan(log="- [x] Step 1: done (ran on: lead)\n")))
    act(project)
    answer = json.loads(run(project, "stop", {}))
    assert answer["decision"] == "block"
    assert "Continue with step 2" in answer["reason"]
    assert run(project, "stop", {"stop_hook_active": True}) == ""
    assert json.loads(run(project, "stop", {}))
    assert json.loads(run(project, "stop", {}))
    assert run(project, "stop", {}) == ""
    assert pointer(project)["blocks"] == 3


def test_the_stop_gate_asks_for_finish_when_every_step_is_done(project: Path) -> None:
    log = "- [x] Step 1: a (ran on: lead)\n- [x] Step 2: b (ran on: lead)\n"
    see(project, write_plan(project, _plan(log=log)))
    act(project)
    assert "Finish" in json.loads(run(project, "stop", {}))["reason"]


@pytest.mark.parametrize(
    "text",
    [
        _plan("PROPOSAL", approved=False),
        _plan(log="- Stopped: the user declined\n"),
    ],
)
def test_the_stop_gate_lets_a_proposal_or_a_stopped_run_end(
    project: Path, text: str
) -> None:
    see(project, write_plan(project, text))
    assert run(project, "stop", {}) == ""


def test_reading_an_open_plan_records_nothing(project: Path) -> None:
    """D1 of the side review: an older open plan that the agent reads stays aside."""
    see(project, write_plan(project, _plan("PROPOSAL", approved=False)))
    old = write_plan(project, _plan(), "old.md")
    see(project, old, "Read")
    assert pointer(project)["plan"] == "docs/plans/p.md"
    assert json.loads(try_edit(project, "src/a.py"))


def test_the_stop_reason_allows_one_question(project: Path) -> None:
    see(project, write_plan(project, _plan(log="- [x] Step 1: done (ran on: lead)\n")))
    act(project)
    reason = json.loads(run(project, "stop", {}))["reason"]
    assert "end the turn with one question" in reason


def test_a_resumed_run_is_gated_again(project: Path) -> None:
    log = "- [x] Step 1: done (ran on: lead)\n- Stopped: ask\n"
    path = write_plan(project, _plan(log=log))
    see(project, path)
    act(project)
    assert run(project, "stop", {}) == ""
    path.write_text(_plan(log=log + "- Resumed: 2026-12-11 go on\n"), encoding="utf-8")
    assert json.loads(run(project, "stop", {}))["decision"] == "block"


def test_a_new_plan_resets_the_block_count(project: Path) -> None:
    see(project, write_plan(project, _plan()))
    act(project)
    run(project, "stop", {})
    see(project, write_plan(project, _plan(), "q.md"))
    assert pointer(project) == {"plan": "docs/plans/q.md", "blocks": 0, "active": False}


# --- the UI check ----------------------------------------------------------------------


def test_the_ui_check_names_a_literal_colour(project: Path) -> None:
    see(project, write_plan(project, _plan()))
    out = see(
        project, project / "web" / "Page.tsx", "Edit", new_string="color: #ff0000"
    )
    context = json.loads(out)["hookSpecificOutput"]
    assert context["hookEventName"] == "PostToolUse"
    assert (
        "web/Page.tsx adds a literal colour (#ff0000)" in context["additionalContext"]
    )


def test_the_ui_check_skips_a_theme_file_and_a_proposal(project: Path) -> None:
    see(project, write_plan(project, _plan()))
    assert see(project, project / "web" / "theme.css", "Edit", new_string="#fff") == ""
    see(project, write_plan(project, _plan("PROPOSAL", approved=False), "q.md"))
    assert see(project, project / "web" / "Page.tsx", "Edit", new_string="#fff") == ""


def test_the_ui_check_names_a_new_component_file(project: Path) -> None:
    see(project, write_plan(project, _plan()))
    out = run(
        project,
        "seen",
        {
            "tool_name": "Write",
            "tool_input": {
                "file_path": str(project / "web" / "components" / "Tag.tsx"),
                "content": "export const Tag = 1\n",
            },
            "tool_response": {"type": "create"},
        },
    )
    assert (
        "new component file"
        in json.loads(out)["hookSpecificOutput"]["additionalContext"]
    )


# --- switches and safety ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "edit_on", "stop_on"),
    [("off", False, False), ("stop", False, True), ("edit,ui", True, False)],
)
def test_the_switch(project: Path, value: str, edit_on: bool, stop_on: bool) -> None:
    env = {"WHYGRAPH_PLAN_HOOKS": value}
    path = write_plan(project, _plan("PROPOSAL", approved=False))
    run(
        project,
        "seen",
        {"tool_name": "Write", "tool_input": {"file_path": str(path)}},
        env,
    )
    denied = run(
        project,
        "edit",
        {"tool_name": "Edit", "tool_input": {"file_path": str(project / "a.py")}},
        env,
    )
    assert bool(denied) is edit_on
    path.write_text(_plan(), encoding="utf-8")
    act(project)
    assert bool(run(project, "stop", {}, env)) is stop_on


def test_a_symlinked_whygraph_folder_gets_no_pointer(
    project: Path, tmp_path: Path
) -> None:
    (project / ".whygraph").rmdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (project / ".whygraph").symlink_to(elsewhere)
    see(project, write_plan(project, _plan("PROPOSAL", approved=False)))
    assert list(elsewhere.iterdir()) == []
    assert try_edit(project, "src/a.py") == ""


def test_a_bad_session_id_and_bad_input_are_ignored(project: Path) -> None:
    path = write_plan(project, _plan("PROPOSAL", approved=False))
    out = run(
        project,
        "seen",
        {
            "session_id": "../../x",
            "tool_name": "Write",
            "tool_input": {"file_path": str(path)},
        },
    )
    assert out == "" and not (project / ".whygraph" / "plan-runs").exists()
    result = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "edit"],
        input="not json",
        capture_output=True,
        text=True,
        env={**os.environ, "CLAUDE_PROJECT_DIR": str(project)},
        check=False,
    )
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")


def test_a_plan_outside_the_project_is_never_recorded(
    project: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside.md"
    outside.write_text(_plan("PROPOSAL", approved=False))
    see(project, outside)
    assert not (project / ".whygraph" / "plan-runs").exists()
    runs = project / ".whygraph" / "plan-runs"
    runs.mkdir()
    (runs / f"{SID}.json").write_text(
        json.dumps({"plan": "../outside.md", "blocks": 0})
    )
    assert try_edit(project, "src/a.py") == ""


def test_an_old_pointer_is_removed_on_the_next_write(project: Path) -> None:
    runs = project / ".whygraph" / "plan-runs"
    runs.mkdir()
    old = runs / "old-session.json"
    old.write_text("{}")
    past = time.time() - 8 * 24 * 3600
    os.utime(old, (past, past))
    see(project, write_plan(project, _plan()))
    assert not old.exists()


def test_the_script_leaves_no_bytecode_cache() -> None:
    assert not (SKILL / "__pycache__").exists()


def test_a_plan_check_command_records_the_plan(project: Path) -> None:
    """Step 6.1: an agent wrote the plan with a heredoc; the checker run names it."""
    write_plan(project, _plan("PROPOSAL", approved=False))
    for command in (
        'python3 "$X/plan_check.py" docs/plans/p.md',
        "cd /x && python3 .claude/skills/wg-plan/plan_check.py 'docs/plans/p.md' | head",
        'python3 plan_check.py "docs/plans/p.md"; echo done',
    ):
        runs = project / ".whygraph" / "plan-runs"
        if runs.exists():
            for f in runs.iterdir():
                f.unlink()
        run(project, "seen", {"tool_name": "Bash", "tool_input": {"command": command}})
        assert pointer(project) == {
            "plan": "docs/plans/p.md",
            "blocks": 0,
            "active": False,
        }, command


def test_another_bash_command_records_nothing(project: Path) -> None:
    write_plan(project, _plan("PROPOSAL", approved=False))
    run(
        project,
        "seen",
        {"tool_name": "Bash", "tool_input": {"command": "cat docs/plans/p.md"}},
    )
    assert not (project / ".whygraph" / "plan-runs").exists()


def test_the_stop_gate_waits_while_an_agent_does_the_next_step(project: Path) -> None:
    """Step 6.1: the lead ends its turn while a background worker runs."""
    text = _plan().replace(
        "   - **Model:** lead (test)\n", "   - **Model:** sonnet (test)\n"
    )
    see(project, write_plan(project, text))
    assert run(project, "stop", {}) == ""
    assert pointer(project)["blocks"] == 0


def test_the_stop_gate_lets_a_continue_run_wait_for_the_answer(project: Path) -> None:
    """RS-1: a new session reads an approved plan and asks the user to continue."""
    see(project, write_plan(project, _plan(log="- [x] Step 1: done (ran on: lead)\n")))
    assert run(project, "stop", {}) == ""
    see(project, project / "docs" / "plans" / "p.md", "Edit", new_string="x")
    assert run(project, "stop", {}) == ""
    assert pointer(project)["active"] is False
    act(project)
    assert pointer(project)["active"] is True
    assert json.loads(run(project, "stop", {}))["decision"] == "block"
