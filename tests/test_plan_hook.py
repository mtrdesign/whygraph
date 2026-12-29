"""Tests for the ``wg-plan`` hook script (plan 68, sections 5.11 and 6.12; plan 69).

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


def approve(
    project: Path,
    question: str = "Approve the plan docs/plans/p.md (2 steps)?",
    answer: str = "Approve (Recommended)",
    header: str = "Approval",
    where: str = "tool_response",
) -> str:
    """Answer the question dialog, as Claude Code reports it to a PostToolUse hook."""
    questions = [{"question": question, "header": header, "options": []}]
    payload = {"questions": questions, "answers": {question: answer}}
    data: dict = {
        "tool_name": "AskUserQuestion",
        "tool_input": {"questions": questions},
    }
    if where == "tool_response":
        data["tool_response"] = payload
    else:
        data["tool_input"] = payload
    return run(project, "seen", data)


def approval(project: Path, name: str = "p") -> dict | None:
    path = project / ".whygraph" / "plan-runs" / f"{name}.approval"
    return json.loads(path.read_text()) if path.exists() else None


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


def test_the_gate_lets_the_describe_results_pass(project: Path) -> None:
    """Plan 86: an open plan does not stop the agents of ``/wg-describe``."""
    see(project, write_plan(project, _plan("PROPOSAL", approved=False)), "Write")
    assert try_edit(project, ".whygraph/describe/r/b/out/1.wgd", "Write") == ""
    assert try_edit(project, ".whygraph/describe/../plan-runs/x", "Write")


def test_the_gate_opens_after_the_approval(project: Path) -> None:
    path = write_plan(project, _plan("PROPOSAL", approved=False))
    see(project, path)
    assert approve(project) == ""
    assert approval(project)["by"] == "dialog"
    path.write_text(_plan("APPROVED"), encoding="utf-8")
    assert try_edit(project, "src/a.py") == ""


def test_an_approved_line_that_the_agent_wrote_is_not_an_approval(
    project: Path,
) -> None:
    """Plan 69: the gate needs the user's answer, not only the line."""
    see(project, write_plan(project, _plan()))
    reason = json.loads(try_edit(project, "src/a.py"))["hookSpecificOutput"][
        "permissionDecisionReason"
    ]
    assert "has not approved the plan docs/plans/p.md" in reason
    assert "AskUserQuestion" in reason


@pytest.mark.parametrize(
    ("question", "answer", "where"),
    [
        ("Approve the plan docs/plans/other.md?", "Approve", "tool_response"),
        ("Approve the plan docs/plans/p.md?", "Change the plan", "tool_response"),
        ("Approve the plan docs/plans/p.md?", "Approve", "tool_input"),
    ],
)
def test_only_the_users_approve_answer_for_this_plan_counts(
    project: Path, question: str, answer: str, where: str
) -> None:
    path = write_plan(project, _plan("PROPOSAL", approved=False))
    see(project, path)
    approve(project, question, answer, where=where)
    assert approval(project) is None
    path.write_text(_plan(), encoding="utf-8")
    assert json.loads(try_edit(project, "src/a.py"))


@pytest.mark.parametrize(
    "named", ["docs/plans/p.md", "plans/p.md", "p.md", "the plan p"]
)
def test_the_question_can_name_the_plan_four_ways(project: Path, named: str) -> None:
    see(project, write_plan(project, _plan("PROPOSAL", approved=False)))
    approve(project, f"Approve {named}?")
    assert approval(project)["by"] == "dialog"


def test_a_typed_answer_approves_without_the_dialog(project: Path) -> None:
    """``claude -p`` has no dialog: the user's next message is the answer."""
    path = write_plan(project, _plan("PROPOSAL", approved=False))
    see(project, path)
    path.write_text(_plan(), encoding="utf-8")
    assert json.loads(try_edit(project, "src/a.py"))
    assert run(project, "prompt", {"prompt": "Approved. Commits: yes."}) == ""
    assert approval(project)["by"] == "message"
    assert try_edit(project, "src/a.py") == ""


@pytest.mark.parametrize(
    ("reply", "approves"),
    [
        ("Approved. Commits: yes.", True),
        ("OK, no commits", True),
        ("go", True),
        ("Answers: A, B. Take your default. Approved.", True),
        ("Take your default for every open question. Approved. Commits: yes.", True),
        ("yes, but change step 3", True),  # known limit: the agent reads the rest
        ('"Approve"', True),
        ("\u201cApprove\u201d", True),
        ("**Approve**", True),
        ("- Approve", True),
        ("1) Approve", True),
        ("I approve the plan.", True),
        ("Please go ahead", True),
        ("go for it", True),
        ("go, commits yes", True),
        ("yep", True),
        ("yeah", True),
        ("proceed", True),
        ("continue", False),  # only a plan that is already APPROVED
        ("please continue", False),
        ("Approve: yes", True),
        ("Approve, no commits.", True),
        ("Approved, no commits", True),
        ("Approve - no commits", True),
        ("Approve", True),
        ("nope", False),
        ("nah", False),
        ("hold on, change step 3", False),
        ("Approve: no, change step 3. Commits: yes.", False),
        ("Approved: not yet", False),
        ("Yes. No commits.", False),
        ("Yes. Wait, change step 3.", False),
        ("Looks great, go ahead", True),
        ("No commits. Approved.", True),
        ("No. Yes to commits.", False),
        ("1. No, change step 3.\n2. Yes", False),
        ("Not yet. OK for the commits.", False),
        ("I don't approve. Do it later.", False),
        ("I do it myself", False),
        ("go through step 3 again", False),
        (
            'what does step 3 do?\n<pasted_content id="x">\nok  github.com/x/y 0.012s\n'
            '</pasted_content id="x">',
            False,
        ),
        ("what does step 3 do?\n```\nOK (12 tests, 34 assertions)\n```", False),
        ("no, change step 3", False),
        ("Not yet.", False),
        ("wait", False),
        ("what does step 3 do?", False),
        ("ok, but what about step 3?", False),
        ("1", False),
        ("da", False),
    ],
)
def test_a_typed_reply_approves_only_with_a_yes(
    project: Path, reply: str, approves: bool
) -> None:
    """Plan 82 (F2): a sentence that starts with a yes and is no question."""
    path = write_plan(project, _plan("PROPOSAL", approved=False))
    see(project, path)
    run(project, "prompt", {"prompt": reply})
    path.write_text(_plan(), encoding="utf-8")  # an Approved line alone opens nothing
    if approves:
        assert approval(project)["by"] == "message"
        assert try_edit(project, "src/a.py") == ""
    else:
        assert approval(project) is None
        reason = json.loads(try_edit(project, "src/a.py"))["hookSpecificOutput"][
            "permissionDecisionReason"
        ]
        assert 'starts with "Approve"' in reason


def test_change_the_plan_takes_a_typed_approval_back(project: Path) -> None:
    path = write_plan(project, _plan("PROPOSAL", approved=False))
    see(project, path)
    run(project, "prompt", {"prompt": "ok"})
    assert approval(project)["by"] == "message"
    approve(project, answer="Change the plan")
    assert "by" not in approval(project)
    path.write_text(_plan(), encoding="utf-8")
    assert json.loads(try_edit(project, "src/a.py"))


@pytest.mark.parametrize("filler", [" ", "*"])
def test_the_typed_reply_check_is_linear_in_the_message(
    project: Path, filler: str
) -> None:
    """The hook has a 3 second limit: a long run of one character must be cheap."""
    see(project, write_plan(project, _plan("PROPOSAL", approved=False)))
    started = time.monotonic()
    run(project, "prompt", {"prompt": "x" + filler * 60000 + "y"})
    assert time.monotonic() - started < 2
    assert approval(project) is None


@pytest.mark.parametrize("reply", ["continue", "Please continue"])
def test_continue_approves_a_plan_that_is_already_approved(
    project: Path, reply: str
) -> None:
    see(project, write_plan(project, _plan()))
    run(project, "prompt", {"prompt": reply})
    assert approval(project)["by"] == "message"


def _answer(project: Path, question: str, answer, options, header: str = "Plan"):
    """Answer a question whose options are in the tool input, as Claude Code sends it."""
    questions = [{"question": question, "header": header, "options": options}]
    return run(
        project,
        "seen",
        {
            "tool_name": "AskUserQuestion",
            "tool_input": {"questions": questions},
            "tool_response": {"questions": questions, "answers": {question: answer}},
        },
    )


_Q = "Approve the plan docs/plans/p.md (2 steps)?"
_OFFER = [{"label": "Approve (Recommended)"}, {"label": "Change the plan"}]


def _typed_yes(project: Path) -> None:
    see(project, write_plan(project, _plan("PROPOSAL", approved=False)))
    run(project, "prompt", {"prompt": "ok"})
    assert approval(project)["by"] == "message"


def test_a_free_text_answer_takes_the_approval_back(project: Path) -> None:
    _typed_yes(project)
    _answer(project, _Q, "Make step 2 smaller", _OFFER)
    assert "by" not in approval(project)


@pytest.mark.parametrize(
    ("question", "options", "header"),
    [
        (_Q, [{"label": "Yes"}, {"label": "No"}], "Plan"),  # no Approve option
        ("Which commits for the work?", _OFFER, "Plan"),  # not a question of the plan
        (
            "Unlock the tests of docs/plans/p.md?",
            [{"label": "Change the tests"}],
            "Red tests",
        ),
    ],
)
def test_another_question_keeps_the_approval(
    project: Path, question: str, options: list, header: str
) -> None:
    _typed_yes(project)
    _answer(project, question, "Make step 2 smaller", options, header)
    assert approval(project)["by"] == "message"


@pytest.mark.parametrize(
    "options", ["Approve", [None, 3, {"label": None}, {"label": ["Approve"]}], {"a": 1}]
)
def test_an_unexpected_question_shape_never_crashes(project: Path, options) -> None:
    _typed_yes(project)
    _answer(project, _Q, ["Approve", "x"], options)
    _answer(project, _Q, "free text", options)
    assert approval(project)["by"] == "message"


def test_a_typed_no_after_a_typed_yes_takes_the_approval_back(project: Path) -> None:
    path = write_plan(project, _plan("PROPOSAL", approved=False))
    see(project, path)
    run(project, "prompt", {"prompt": "ok"})
    assert approval(project)["by"] == "message"
    run(project, "prompt", {"prompt": "No, change step 3 first."})
    assert "by" not in approval(project)
    path.write_text(_plan(), encoding="utf-8")
    assert json.loads(try_edit(project, "src/a.py"))


def test_a_command_after_a_typed_yes_keeps_the_approval(project: Path) -> None:
    see(project, write_plan(project, _plan("PROPOSAL", approved=False)))
    run(project, "prompt", {"prompt": "ok"})
    run(project, "prompt", {"prompt": "/wg-plan docs/plans/p.md"})
    assert approval(project)["by"] == "message"


def test_a_question_keeps_the_approval_of_an_approved_plan(project: Path) -> None:
    path = write_plan(project, _plan("PROPOSAL", approved=False))
    see(project, path)
    run(project, "prompt", {"prompt": "ok"})
    path.write_text(_plan(), encoding="utf-8")
    run(project, "prompt", {"prompt": "what does step 3 do?"})
    assert approval(project)["by"] == "message"
    assert try_edit(project, "src/a.py") == ""


def test_move_steps_to_follow_ups_takes_a_typed_approval_back(project: Path) -> None:
    see(project, write_plan(project, _plan("PROPOSAL", approved=False)))
    run(project, "prompt", {"prompt": "ok"})
    approve(project, answer="Move steps to Follow-ups")
    assert "by" not in approval(project)


def test_change_the_plan_during_a_run_gates_both_hooks(project: Path) -> None:
    path = write_plan(project, _plan("PROPOSAL", approved=False))
    see(project, path)
    approve(project)
    path.write_text(_plan(), encoding="utf-8")
    see(project, path)
    act(project)
    assert pointer(project)["active"] is True
    approve(project, answer="Change the plan")
    assert json.loads(try_edit(project, "src/a.py"))
    assert run(project, "stop", {}) == ""


@pytest.mark.parametrize(
    "text",
    ["/wg-plan docs/plans/p.md", "<task-notification>done</task-notification>", ""],
)
def test_a_command_or_a_notice_is_not_an_answer(project: Path, text: str) -> None:
    see(project, write_plan(project, _plan("PROPOSAL", approved=False)))
    run(project, "prompt", {"prompt": text})
    assert approval(project) is None


def test_a_message_before_the_plan_approves_nothing(project: Path) -> None:
    run(project, "prompt", {"prompt": "/wg-plan add tags"})
    run(project, "prompt", {"prompt": "go"})
    see(project, write_plan(project, _plan()))
    assert approval(project) is None
    assert json.loads(try_edit(project, "src/a.py"))


def test_the_approval_holds_in_a_later_session(project: Path) -> None:
    path = write_plan(project, _plan("PROPOSAL", approved=False))
    see(project, path)
    approve(project)
    path.write_text(_plan(), encoding="utf-8")
    other = "0d4b8a2e-9c1f-4e7a-b3d6-5f2a1c8e7b90"
    run(
        project,
        "seen",
        {
            "session_id": other,
            "tool_name": "Edit",
            "tool_input": {"file_path": str(path)},
        },
    )
    answer = run(
        project,
        "edit",
        {
            "session_id": other,
            "tool_name": "Edit",
            "tool_input": {"file_path": str(project / "src" / "a.py")},
        },
    )
    assert answer == ""


def test_a_record_of_another_plan_with_the_same_name_does_not_count(
    project: Path,
) -> None:
    runs = project / ".whygraph" / "plan-runs"
    runs.mkdir()
    (runs / "p.approval").write_text(json.dumps({"plan": "old/p.md", "by": "dialog"}))
    see(project, write_plan(project, _plan()))
    assert json.loads(try_edit(project, "src/a.py"))


# --- the Red-test lock -----------------------------------------------------------------


def _red_plan(red: str = "3f1c2aa") -> str:
    return _plan().replace(
        "**Base:** abc1234\n", f"**Base:** abc1234\n**Red:** {red}\n"
    )


def _approved_red(project: Path, red: str = "3f1c2aa") -> Path:
    path = write_plan(project, _plan("PROPOSAL", approved=False))
    see(project, path)
    approve(project)
    path.write_text(_red_plan(red), encoding="utf-8")
    return path


def test_the_red_tests_are_locked_after_the_red_commit(project: Path) -> None:
    _approved_red(project)
    reason = json.loads(try_edit(project, "tests/test_a.py"))["hookSpecificOutput"][
        "permissionDecisionReason"
    ]
    assert "tests/test_a.py is a test file of step 1" in reason
    assert '"Red tests"' in reason
    assert try_edit(project, "src/a.py") == ""
    assert try_edit(project, "tests/test_b.py") == ""


def test_the_user_can_unlock_the_red_tests(project: Path) -> None:
    _approved_red(project)
    approve(project, "Change the tests of step 1?", "Change the tests", "Red tests")
    assert approval(project)["red_unlocked"] == "3f1c2aa"
    assert try_edit(project, "tests/test_a.py") == ""


def test_an_unlock_under_another_header_does_not_count(project: Path) -> None:
    _approved_red(project)
    approve(project, "Change the tests of step 1?", "Change the tests", "Tests")
    assert json.loads(try_edit(project, "tests/test_a.py"))


def test_a_new_red_commit_locks_the_tests_again(project: Path) -> None:
    path = _approved_red(project)
    approve(project, "Change the tests?", "Change the tests", "Red tests")
    path.write_text(_red_plan("9e8d7c6"), encoding="utf-8")
    assert json.loads(try_edit(project, "tests/test_a.py"))


@pytest.mark.parametrize("red", ["none", "not-a-commit"])
def test_without_a_red_commit_nothing_is_locked(project: Path, red: str) -> None:
    _approved_red(project, red)
    assert try_edit(project, "tests/test_a.py") == ""


def test_a_files_line_with_line_numbers_is_locked_too(project: Path) -> None:
    path = _approved_red(project)
    text = _red_plan().replace(
        "**Files:** tests/test_a.py", "**Files:** `tests/test_a.py:12`"
    )
    path.write_text(text, encoding="utf-8")
    assert json.loads(try_edit(project, "tests/test_a.py"))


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
    [
        ("off", False, False),
        ("stop", False, True),
        ("edit,ui", True, False),
        ("red,stop", False, True),
    ],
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
    act(project)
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


_AGENT = [{"id": "a", "type": "subagent", "status": "running"}]
_SHELL = [{"id": "b", "type": "shell", "status": "running"}]
_TWO_FAILED = "- Step 1: attempt 1 failed: x\n- Step 1: attempt 2 failed: y\n"


@pytest.mark.parametrize(
    ("log", "blocks"),
    [
        ("- Step 1: attempt 1 failed: x\n", True),
        (_TWO_FAILED, False),
        (_TWO_FAILED + "- Resumed: the user let it go\n", True),
    ],
)
def test_the_stop_gate_follows_the_two_attempt_limit(
    project: Path, log: str, blocks: bool
) -> None:
    """Plan 82 (F4): the checker prints STOP, so the gate lets the agent ask."""
    see(project, write_plan(project, _plan(log=log)))
    act(project)
    assert bool(run(project, "stop", {})) is blocks


@pytest.mark.parametrize(
    ("tasks", "waits"),
    [
        ({"background_tasks": _AGENT}, True),
        ({"background_tasks": []}, False),
        ({"background_tasks": _SHELL}, False),
        ({}, True),
    ],
)
def test_the_stop_gate_trusts_the_running_agents_when_it_can(
    project: Path, tasks: dict, waits: bool
) -> None:
    """Plan 82 (F7): the Model line decides only when the input names no tasks."""
    text = _plan().replace(
        "   - **Model:** lead (test)\n", "   - **Model:** sonnet (test)\n"
    )
    see(project, write_plan(project, text))
    act(project)
    assert (run(project, "stop", tasks) == "") is waits
