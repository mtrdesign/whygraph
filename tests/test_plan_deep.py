"""Tests for a deep plan (plan 70): the checker rules and the hooks of a run without questions.

Each hook test runs the script as Claude Code does: a child process with the
hook input as JSON on stdin, in a temporary project.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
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
FIXTURE = Path(__file__).parent / "fixtures" / "plans" / "wg-plan-deep.md"
SID = "5b0c7a52-1f0e-4a43-9d38-2f0b8d6c9a11"
QUESTION = "Approve the plan docs/plans/p.md (3 steps)?"
AUDIT = "**Audit:** 2026-12-12, 1 round, 0 open gaps\n"


def _load():
    spec = importlib.util.spec_from_file_location("deep_check", SKILL / "plan_check.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["deep_check"] = module
    old, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(module)  # no __pycache__ beside the asset
    finally:
        sys.dont_write_bytecode = old
    return module


pc = _load()


def deep(status: str = "APPROVED", log: str = "", audit: str = AUDIT, red: str = ""):
    """A deep plan: step 1 tests, steps 2 and 3 depend on step 1 only."""
    header = f"**Status:** {status}\n**Depth:** deep\n{audit}"
    if status != "PROPOSAL":
        header += "**Approved:** 2026-12-12\n**Commits:** yes\n**Base:** abc1234\n"
    if red:
        header += f"**Red:** {red}\n"
    steps = ""
    for k, files, model in (
        (1, "tests/test_a.py (new), tests/test_b.py", "lead (test)"),
        (2, "src/a.py", "sonnet (mechanical)"),
        (3, "src/b.py", "lead (implement)"),
    ):
        depends = "   - **Depends on:** 1\n" if k > 1 else ""
        steps += (
            f"{k}. **S{k}**\n   - **Files:** {files}\n   - **Change:** C.\n{depends}"
            f"   - **Covers:** 1\n   - **Model:** {model}\n   - **Verify:** `t`\n\n"
        )
    return (
        f"# Plan: P\n\n{header}**Verdict:** BUILD\n**Objective:** O.\n"
        "**Non-goals:** N.\n\n## Acceptance\n1. A. - **Check:** `t`\n\n"
        "## Assumptions\nNone.\n\n## Baseline\n- `t`: passed.\n\n"
        f"## Steps\n\n{steps}## Open questions\nNone.\n\n## Implementation log\n{log}"
    )


# --- the checker ------------------------------------------------------------


def test_the_example_plan_is_ok() -> None:
    plan = pc.read_plan(FIXTURE.read_text(encoding="utf-8"))
    assert pc.check(plan) == []
    assert pc.next_steps(plan) == [3]


def errors(text: str) -> str:
    return "\n".join(pc.check(pc.read_plan(text)))


def test_a_deep_plan_follows_the_format() -> None:
    assert errors(deep("PROPOSAL", audit="")) == ""
    assert errors(deep()) == ""


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        ("**Depth:** deep", "**Depth:** shallow", "`Depth` is not deep"),
        ("## Assumptions", "## Facts", 'no "Assumptions" section'),
        ("## Baseline", "## Before", 'no "Baseline" section'),
        (AUDIT, "", "no `Audit` line"),
        (AUDIT, "**Audit:** pending\n", "does not start with a date or lead"),
        ("**Covers:** 1", "**Covered:** 1", "has no `Covers` field"),
        ("**Covers:** 1", "**Covers:** 4", "covers item 4, which is not"),
        ("**Covers:** 1", "**Covers:** none", "no step covers acceptance item 1"),
    ],
)
def test_each_deep_rule(old: str, new: str, expected: str) -> None:
    assert expected in errors(deep().replace(old, new))


def test_parked_steps_leave_the_rest_ready() -> None:
    plan = pc.read_plan(deep(log="- [x] Step 1: ok\n- Parked: Step 2: Which text?\n"))
    assert pc.next_steps(plan) == [3]
    assert "Parked: step 2" in pc.state(plan)


def test_a_step_that_depends_on_a_parked_step_waits() -> None:
    plan = pc.read_plan(deep(log="- Parked: step 1: Why?\n"))
    assert pc.next_steps(plan) == []
    assert "Waits for a parked step: step 2, 3" in pc.state(plan)
    assert "Next: Finish with the parked steps" in pc.state(plan)


_FAILED = "- Step 1: attempt 1 failed: x\n- Step 1: attempt 2 failed: y\n"


def test_a_step_to_park_leaves_an_independent_step_in_next() -> None:
    text = deep(log=_FAILED).replace("   - **Depends on:** 1\n", "", 1)
    state = pc.state(pc.read_plan(text))
    assert any(line.startswith("PARK: step 1") for line in state)
    assert "Next: step 2" in state


def test_a_step_to_park_that_all_others_wait_for_leaves_no_next() -> None:
    state = pc.state(pc.read_plan(deep(log=_FAILED)))
    assert any(line.startswith("PARK: step 1") for line in state)
    assert not any(line.startswith("Next:") for line in state)


def test_after_the_parked_line_the_state_is_as_before() -> None:
    state = pc.state(pc.read_plan(deep(log=_FAILED + "- Parked: step 1: Why?\n")))
    assert not any(line.startswith("PARK") for line in state)
    assert "Waits for a parked step: step 2, 3" in state
    assert "Next: Finish with the parked steps" in state


def test_resumed_clears_the_parked_steps() -> None:
    log = "- [x] Step 1: ok\n- Parked: step 2: Why?\n- Resumed: 2026-12-13, answered\n"
    assert pc.next_steps(pc.read_plan(deep(log=log))) == [2, 3]


def test_two_failed_attempts_park_a_deep_plan_and_stop_another() -> None:
    log = "- Step 1: attempt 1 failed: x\n- Step 1: attempt 2 failed: y\n"
    state = "\n".join(pc.state(pc.read_plan(deep(log=log))))
    assert "PARK: step 1 failed 2 attempts" in state and "STOP" not in state
    other = deep(log=log).replace("**Depth:** deep\n", "")
    state = "\n".join(pc.state(pc.read_plan(other)))
    assert "STOP: step 1 failed 2 attempts" in state and "PARK" not in state


def test_a_plan_without_depth_ignores_parked_lines() -> None:
    log = "- [x] Step 1: ok\n- Parked: step 2: Why?\n"
    other = deep(log=log).replace("**Depth:** deep\n", "")
    assert pc.next_steps(pc.read_plan(other)) == [2, 3]


def _installed(tmp_path: Path, settings: str) -> Path:
    script = tmp_path / ".claude" / "skills" / "wg-plan-deep" / "plan_check.py"
    script.parent.mkdir(parents=True)
    (tmp_path / ".claude" / "settings.json").write_text(settings, encoding="utf-8")
    return script


def _command(mode: str) -> str:
    from whygraph.agents import _plan_hook_command

    return json.dumps({"command": _plan_hook_command(mode)})


def test_warnings_of_a_deep_proposal(tmp_path: Path) -> None:
    script = _installed(tmp_path, _command("ask"))
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").touch()
    text = deep("PROPOSAL").replace("## Baseline", "x\n" * 250 + "## Baseline")
    found = "\n".join(pc.deep_warnings(pc.read_plan(text), script))
    assert "lines above the log" in found
    assert "step 3 names `src/b.py`" in found and "tests/test_b.py" in found
    assert "test_a.py" not in found and "src/a.py" not in found
    assert "question gate" not in found


def test_the_missing_question_gate_is_a_warning(tmp_path: Path) -> None:
    script = _installed(tmp_path, _command("stop"))
    found = pc.deep_warnings(pc.read_plan(deep()), script)
    assert len(found) == 1 and "no question gate" in found[0]


# --- the hooks --------------------------------------------------------------


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / ".whygraph").mkdir(parents=True)
    (root / "docs" / "plans").mkdir(parents=True)
    return root.resolve()


def run(project: Path, mode: str, env: dict | None = None, **data) -> str:
    full = {k: v for k, v in os.environ.items() if k != "WHYGRAPH_PLAN_HOOKS"}
    full["CLAUDE_PROJECT_DIR"] = str(project)
    full.update(env or {})
    result = subprocess.run(
        [sys.executable, "-I", str(SKILL / "plan_hook.py"), mode],
        input=json.dumps({"session_id": SID, "cwd": str(project), **data}),
        capture_output=True,
        text=True,
        env=full,
        check=False,
    )
    assert (result.returncode, result.stderr) == (0, "")
    return result.stdout


def write(project: Path, text: str) -> None:
    path = project / "docs" / "plans" / "p.md"
    path.write_text(text, encoding="utf-8")
    run(project, "seen", tool_name="Edit", tool_input={"file_path": str(path)})


def check_plan(project: Path, **data) -> str:
    command = 'python3 "$S/plan_check.py" docs/plans/p.md'
    return run(
        project, "seen", tool_name="Bash", tool_input={"command": command}, **data
    )


def answer(project: Path, label: str, question: str = QUESTION, header: str = "Plan"):
    run(
        project,
        "seen",
        tool_name="AskUserQuestion",
        tool_input={},
        tool_response={
            "questions": [{"question": question, "header": header}],
            "answers": {question: label},
        },
    )


def edit(project: Path, rel: str = "src/a.py") -> str:
    return run(
        project,
        "edit",
        tool_name="Edit",
        tool_input={"file_path": str(project / rel)},
    )


def step_edit(project: Path) -> None:
    run(
        project,
        "seen",
        tool_name="Edit",
        tool_input={"file_path": str(project / "src" / "a.py"), "new_string": "x"},
    )


def ask(project: Path, **kw) -> str:
    return run(project, "ask", tool_name="AskUserQuestion", tool_input={}, **kw)


def stop(project: Path, **data) -> str:
    """A stop as Claude Code reports it after an earlier block of this hook."""
    return run(project, "stop", **{"stop_hook_active": True, **data})


def start(project: Path, log: str = "", red: str = "") -> None:
    """Approve a deep plan in the dialog and begin its run."""
    write(project, deep("PROPOSAL"))
    answer(project, "Approve (Recommended)")
    write(project, deep(log=log, red=red))


def test_questions_are_allowed_until_the_approval(project: Path) -> None:
    write(project, deep("PROPOSAL"))
    assert ask(project) == ""
    answer(project, "Approve")
    assert ask(project) == ""  # still PROPOSAL: the commits question can follow


def test_no_question_from_the_approval_to_the_end(project: Path) -> None:
    start(project)
    assert "runs without questions" in ask(project)  # before the first edit too
    for status in ("STOPPED", "DONE"):
        write(project, deep(status))
        assert ask(project) == ""


def test_the_ask_hook_can_be_switched_off(project: Path) -> None:
    start(project)
    assert ask(project, env={"WHYGRAPH_PLAN_HOOKS": "edit,red,stop"}) == ""


def test_no_approval_before_the_audit(project: Path) -> None:
    for audit in ("", "**Audit:** pending\n"):
        write(project, deep("PROPOSAL", audit=audit))
        answer(project, "Approve")
        run(project, "prompt", prompt="approve")
        write(project, deep(audit=audit))
        assert "deny" in edit(project)


def test_only_a_typed_approve_approves(project: Path) -> None:
    write(project, deep("PROPOSAL"))
    run(project, "prompt", prompt="No. Step 3 is wrong.")
    write(project, deep())
    assert "deny" in edit(project)
    run(project, "prompt", prompt="Approve, with commits")
    assert edit(project) == ""


def test_change_the_plan_takes_the_approval_back(project: Path) -> None:
    write(project, deep("PROPOSAL"))
    answer(project, "Approve")
    answer(project, "Change the plan")
    write(project, deep())
    assert "deny" in edit(project)


def test_the_stop_gate_goes_on_while_the_run_makes_progress(project: Path) -> None:
    start(project)
    log = ""
    for k in range(6):
        out = stop(project)
        assert "Continue with step 1" in out, k
        log += f"- Decided: step 1: choice {k}\n"
        write(project, deep(log=log))


def test_a_tick_in_place_is_progress(project: Path) -> None:
    start(project, "- [ ] Step 1:\n- [ ] Step 2:\n- [ ] Step 3:\n")
    assert "step 1" in stop(project) and "step 1" in stop(project)
    write(project, deep(log="- [x] Step 1: ok\n- [ ] Step 2:\n- [ ] Step 3:\n"))
    assert "Continue with step 2" in stop(project)


def test_the_stop_gate_gives_up_without_progress(project: Path) -> None:
    start(project)
    for _ in range(2):
        assert "block" in stop(project)
        check_plan(project)  # rewrites the pointer; the counters must survive
    assert stop(project) == ""


def test_the_stop_gate_has_an_absolute_limit(project: Path) -> None:
    start(project)
    blocks = 0
    for k in range(20):
        write(project, deep(log="- Decided: step 1: x\n" * (k + 1)))
        blocks += bool(stop(project))
    assert blocks == 12  # 3 for each of the 3 steps, and 3 for Finish


def test_the_stop_gate_waits_for_a_running_agent_only(project: Path) -> None:
    start(project, "- [x] Step 1: ok\n")
    agent = [{"id": "a", "type": "subagent", "status": "running"}]
    assert stop(project, background_tasks=agent) == ""
    assert "Continue with step 2" in stop(project, background_tasks=[])


def test_the_stop_gate_parks_and_finishes(project: Path) -> None:
    failed = "- Step 1: attempt 1 failed: x\n- Step 1: attempt 2 failed: y\n"
    start(project, failed)
    assert "Park step 1" in stop(project)
    write(project, deep(log=failed + "- Parked: step 1: Why?\n"))
    assert "Finish" in stop(project)


def test_the_user_can_talk_during_a_run(project: Path) -> None:
    start(project)
    step_edit(project)
    run(project, "prompt", prompt="Stop. Why did you change the API?")
    assert ask(project) == "" and stop(project) == ""
    step_edit(project)
    assert "deny" in ask(project) and "block" in stop(project)
    run(project, "prompt", prompt="/wg-plan-deep p.md")
    assert ask(project) == ""


def test_an_agent_notice_is_not_the_user(project: Path) -> None:
    start(project)
    run(project, "prompt", prompt="<task-notification>done</task-notification>")
    assert "deny" in ask(project)


def test_new_test_files_are_locked_after_red(project: Path) -> None:
    start(project, "- [x] Step 1: red\n", red="abc1234")
    for rel in ("tests/test_a.py", "tests/test_b.py"):
        out = edit(project, rel)
        assert "deny" in out and "park the step" in out
        assert "AskUserQuestion" not in out


def test_the_user_unlocks_a_wrong_test_after_the_run(project: Path) -> None:
    log = "- [x] Step 1: red\n- Parked: step 2: The test is wrong. Change it?\n"
    start(project, log, red="abc1234")
    write(project, deep("STOPPED", log=log, red="abc1234"))
    assert ask(project) == ""
    answer(project, "Change the tests", "Change test_a?", "Red tests")
    write(project, deep(log=log + "- Resumed: 2026-12-13\n", red="abc1234"))
    assert edit(project, "tests/test_a.py") == ""


def test_an_approval_of_a_stopped_plan_records_nothing(project: Path) -> None:
    write(project, deep("PROPOSAL"))
    write(project, deep("STOPPED"))
    answer(project, "Approve")
    write(project, deep())
    assert "deny" in edit(project)


@pytest.mark.parametrize("mode", ["default", "plan", "acceptEdits", "dontAsk"])
def test_the_permission_mode_is_named_before_the_approval(project, mode) -> None:
    write(project, deep("PROPOSAL"))
    assert mode in check_plan(project, permission_mode=mode)


def test_no_mode_note_when_nothing_can_stop_the_run(project: Path) -> None:
    write(project, deep("PROPOSAL"))
    assert check_plan(project, permission_mode="auto") == ""
    assert check_plan(project) == ""
    write(project, deep("PROPOSAL", audit=""))
    assert check_plan(project, permission_mode="default") == ""


ASK_STOP = {"WHYGRAPH_PLAN_HOOKS": "ask,stop"}


def test_a_typed_message_switches_the_gates_off_without_the_edit_hook(
    project: Path,
) -> None:
    """Plan 82 (F8): ``prompt`` runs whatever the list names."""
    start(project)
    step_edit(project)
    assert "deny" in ask(project, env=ASK_STOP) and "block" in stop(
        project, env=ASK_STOP
    )
    run(project, "prompt", env=ASK_STOP, prompt="Stop. Why did you change the API?")
    assert ask(project, env=ASK_STOP) == "" and stop(project, env=ASK_STOP) == ""
    step_edit(project)
    assert "deny" in ask(project, env=ASK_STOP)


def test_a_typed_approve_turns_the_ask_gate_on_without_the_edit_hook(
    project: Path,
) -> None:
    write(project, deep("PROPOSAL"))
    run(project, "prompt", env=ASK_STOP, prompt="Approve, with commits")
    write(project, deep())
    assert "runs without questions" in ask(project, env=ASK_STOP)
