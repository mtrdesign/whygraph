"""Tests for the ``wg-plan`` checker script (plan 68, section 6.10).

The script ships in the Claude Code asset tree and runs in a project without
WhyGraph, so it is loaded from its file, not imported as a module of the
package.
"""

from __future__ import annotations

import ast
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

from whygraph.mcp import plans

SCRIPT = (
    Path(__file__).resolve().parent.parent
    / "src"
    / "whygraph"
    / "assets"
    / "claude-code"
    / "skills"
    / "wg-plan"
    / "plan_check.py"
)
FIXTURE = Path(__file__).parent / "fixtures" / "plans" / "wg-plan.md"


def _load():
    spec = importlib.util.spec_from_file_location("plan_check", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["plan_check"] = module
    # Compile from source: an import would leave a ``__pycache__`` in the
    # asset tree.
    source = SCRIPT.read_text(encoding="utf-8")
    exec(compile(source, str(SCRIPT), "exec"), module.__dict__)
    return module


pc = _load()


def _plan(
    *,
    header: str = (
        "**Status:** APPROVED\n**Approved:** 2026-12-11\n**Commits:** yes\n"
        "**Base:** abc1234\n**Verdict:** BUILD - a reason.\n**Objective:** O.\n"
        "**Non-goals:** None.\n"
    ),
    acceptance: str = "1. A behaviour. - **Check:** `make test`\n",
    steps: str = "",
    log: str = "",
) -> str:
    if not steps:
        steps = "".join(
            f"{k}. **Step {k}**\n   - **Files:** tests/test_a{k}.py\n   - **Change:** C.\n"
            f"   - **Model:** lead\n   - **Verify:** `make test`\n\n"
            for k in (1, 2)
        )
    return (
        f"# Plan: P\n\n{header}\n## Acceptance\n{acceptance}\n## Steps\n\n{steps}"
        f"## Open questions\nNone.\n\n## Implementation log\n{log}"
    )


def _errors(text: str) -> list[str]:
    return pc.check(pc.read_plan(text))


def _state(text: str) -> list[str]:
    return pc.state(pc.read_plan(text))


def test_the_fixture_passes_and_reads_like_the_plans_parser() -> None:
    text = FIXTURE.read_text(encoding="utf-8")
    plan = pc.read_plan(text)
    assert pc.check(plan) == []
    doc = plans._Doc(text)
    assert [step.k for step in plan.steps] == [step.k for step in doc.steps]
    assert [step.name for step in plan.steps] == [step.name for step in doc.steps]
    assert plan.done == plans._log_marks(doc)
    assert plan.failed == {2: 1}
    assert pc.state(plan) == [
        "Status: APPROVED",
        "Approved: 2026-12-11",
        "Done: 1, 2 of 4 steps",
        "Failed attempts: step 2: 1",
        "Next: step 3",
    ]


def test_a_minimal_plan_passes() -> None:
    assert _errors(_plan()) == []
    assert _state(_plan())[-1] == "Next: step 1, 2"


@pytest.mark.parametrize(
    ("text", "error"),
    [
        (_plan(header="**Status:** PROPOSAL\n"), "the header has no `Verdict` line"),
        (
            _plan(
                header="**Status:** MAYBE\n**Verdict:** BUILD\n**Objective:** O.\n**Non-goals:** N.\n"
            ),
            "`Status` is not one of PROPOSAL, APPROVED, DONE, STOPPED",
        ),
        (
            _plan(
                header="**Status:** APPROVED\n**Verdict:** BUILD\n**Objective:** O.\n**Non-goals:** N.\n"
            ),
            "an approved plan has no `Base` line",
        ),
        (
            _plan(
                header="**Status:** PROPOSAL\n**Verdict:** MAYBE\n**Objective:** O.\n**Non-goals:** N.\n"
            ),
            "`Verdict` does not start with BUILD, SIMPLIFY, DROP",
        ),
        (
            _plan(acceptance="1. A behaviour with no check.\n"),
            "acceptance item has no `Check`: A behaviour with no check.",
        ),
        (
            _plan(
                steps="1. **One**\n   - **Files:** a.py\n   - **Change:** C.\n   - **Model:** lead\n\n"
            ),
            "step 1 has no `Verify` field",
        ),
        (
            _plan(
                steps="1. **One**\n   - **Files:** a.py\n   - **Change:** C.\n   - **Depends on:** 2\n"
                "   - **Model:** lead\n   - **Verify:** `t`\n\n"
            ),
            "step 1 depends on 2, which is not an earlier step",
        ),
        (
            _plan(
                steps="1. **One**\n   - **Files:** a.py\n   - **Change:** C.\n   - **Model:** lead\n"
                "   - **Verify:** `t`\n\n3. **Three**\n   - **Files:** b.py\n   - **Change:** C.\n"
                "   - **Model:** lead\n   - **Verify:** `t`\n\n"
            ),
            "the steps are not numbered 1, 2, 3 and so on",
        ),
    ],
)
def test_errors(text: str, error: str) -> None:
    assert error in _errors(text)


def _steps(count: int) -> str:
    return "".join(
        f"{k}. **S{k}**\n   - **Files:** a.py\n   - **Change:** C.\n   - **Model:** lead\n"
        f"   - **Verify:** `t`\n\n"
        for k in range(1, count + 1)
    )


def test_more_than_fifteen_steps_is_a_warning_not_an_error() -> None:
    plan = pc.read_plan(_plan(steps=_steps(16)))
    assert pc.warnings(plan) == [
        "the plan has 16 steps, more than the advised 15; "
        "name the number in the approval question"
    ]
    assert not [e for e in pc.check(plan) if "steps" in e and "16" in e]


def test_fifteen_steps_is_no_warning() -> None:
    assert pc.warnings(pc.read_plan(_plan(steps=_steps(15)))) == []


def test_main_prints_the_warning_and_ok(tmp_path: Path, capsys) -> None:
    path = tmp_path / "p.md"
    path.write_text(_plan(steps=_steps(16)), encoding="utf-8")
    pc.main([str(path)])
    out = capsys.readouterr().out
    assert "WARNING: the plan has 16 steps" in out
    assert not [line for line in out.splitlines() if "ERROR" in line and "16" in line]


def test_missing_sections_are_errors() -> None:
    errors = _errors("# Plan: P\n\n**Status:** PROPOSAL\n")
    assert 'the plan has no "Steps" section' in errors
    assert 'the plan has no "Implementation log" section' in errors


def test_a_step_like_line_in_a_fence_is_not_a_step() -> None:
    steps = (
        "1. **One**\n   - **Files:** a.py\n   - **Change:** C.\n   - **Model:** lead\n"
        "   - **Verify:** `t`\n\n```\n2. **Not a step**\n```\n\n"
    )
    plan = pc.read_plan(_plan(steps=steps))
    assert [step.k for step in plan.steps] == [1]


def test_continuation_lines_join_the_field() -> None:
    steps = (
        "1. **One**\n   - **Files:** a.py\n   - **Change:** C.\n   - **Model:** lead\n"
        "   - **Verify:** `make\n     test`\n\n"
    )
    plan = pc.read_plan(_plan(steps=steps))
    assert plan.steps[0].fields["Verify"] == "`make test`"


def test_an_unapproved_plan_asks_for_the_approval() -> None:
    text = _plan(
        header="**Status:** PROPOSAL\n**Verdict:** BUILD\n**Objective:** O.\n**Non-goals:** N.\n"
    )
    assert _state(text)[-1] == "Next: ask the user to approve the plan"


def test_two_failed_attempts_stop_the_run() -> None:
    log = (
        "- Step 1: attempt 1 failed: x\n- Step 1: attempt 2 failed: y\n- [ ] Step 1:\n"
    )
    assert _state(_plan(log=log))[-1] == "STOP: step 1 failed 2 attempts. Ask the user."


def test_a_step_done_after_one_failure_does_not_stop() -> None:
    log = "- Step 1: attempt 1 failed: x\n- [x] Step 1: done (ran on: lead)\n"
    assert _state(_plan(log=log))[-1] == "Next: step 2"


def test_a_stopped_line_stops_the_run() -> None:
    state = _state(_plan(log="- Stopped: the user declined\n"))
    assert state[-1] == "STOP: the log says: the user declined"


def test_the_last_mark_counts_and_all_done_means_finish() -> None:
    log = "- [x] Step 1: a\n- [x] Step 2: b\n- [ ] Step 2:\n"
    assert _state(_plan(log=log))[-1] == "Next: step 2"
    log = "- [x] Step 1: a\n- [x] Step 2: b\n"
    assert _state(_plan(log=log))[-1] == "Next: Finish"


def test_depends_on_orders_the_next_steps() -> None:
    steps = "".join(
        f"{k}. **S{k}**\n   - **Files:** a{k}.py\n   - **Change:** C.\n"
        + ("   - **Depends on:** 1\n" if k == 3 else "")
        + "   - **Model:** lead\n   - **Verify:** `t`\n\n"
        for k in (1, 2, 3)
    )
    assert pc.next_steps(pc.read_plan(_plan(steps=steps))) == [1, 2]


def test_section_names_are_read_in_any_case() -> None:
    text = (
        _plan()
        .replace("## Acceptance", "## acceptance")
        .replace("## Steps", "## steps")
    )
    assert [s.k for s in pc.read_plan(text).steps] == [1, 2]
    assert _errors(text) == []
    assert _state(text)[-1] == "Next: step 1, 2"


def test_an_acceptance_item_without_check_is_an_error_under_any_case() -> None:
    text = _plan(acceptance="1. A behaviour.\n").replace(
        "## Acceptance", "## acceptance"
    )
    assert "acceptance item has no `Check`: A behaviour." in _errors(text)


def test_main_always_exits_zero(tmp_path: Path, capsys, monkeypatch) -> None:
    assert pc.main([]) == 0
    assert pc.main([str(tmp_path / "missing.md")]) == 0
    assert "ERROR: cannot read" in capsys.readouterr().out
    path = tmp_path / "p.md"
    path.write_text(_plan(), encoding="utf-8")
    monkeypatch.setattr(pc, "check", lambda plan: 1 / 0)
    assert pc.main([str(path)]) == 0
    assert "ERROR: plan_check failed: ZeroDivisionError" in capsys.readouterr().out


def test_the_script_runs_alone_and_imports_only_the_standard_library() -> None:
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    names = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        node.module.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
    }
    assert names <= set(sys.stdlib_module_names) | {"__future__"}
    result = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), str(FIXTURE)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert result.stdout.splitlines()[0] == "OK"


# --- test-first rules (plan 68 phase 1c) -------------------------------------------------


_NO_TEST_STEPS = (
    "1. **Code**\n   - **Files:** src/a.py\n   - **Change:** C.\n   - **Model:** lead\n"
    "   - **Verify:** `t`\n\n"
)
_HEADER = (
    "**Status:** APPROVED\n**Approved:** 2026-12-11\n**Commits:** yes\n"
    "**Base:** abc1234\n**Verdict:** BUILD\n**Objective:** O.\n**Non-goals:** N.\n"
)


def test_step_1_must_write_tests_unless_red_is_none() -> None:
    error = (
        "step 1 writes no test file; write `Red: none` when no acceptance item "
        "can have a test"
    )
    assert error in _errors(_plan(steps=_NO_TEST_STEPS))
    red_none = _plan(header=_HEADER + "**Red:** none\n", steps=_NO_TEST_STEPS)
    assert _errors(red_none) == []


def test_a_done_step_1_needs_the_red_line_when_commits_is_yes() -> None:
    done = _plan(log="- [x] Step 1: tests fail (ran on: lead)\n")
    assert "step 1 is done but the plan has no `Red` line" in _errors(done)
    with_red = _plan(
        header=_HEADER + "**Red:** 3f1c2aa\n",
        log="- [x] Step 1: tests fail (ran on: lead)\n",
    )
    assert _errors(with_red) == []
    no_commits = _plan(
        header=_HEADER.replace("yes", "no"),
        log="- [x] Step 1: tests fail (ran on: lead)\n",
    )
    assert _errors(no_commits) == []


def test_red_must_name_a_commit() -> None:
    assert "`Red` is not a commit or none" in _errors(
        _plan(header=_HEADER + "**Red:** later\n")
    )


# --- a stopped run that the user lets go on --------------------------------------------


def test_a_resumed_line_clears_the_stops_and_attempts_before_it() -> None:
    log = (
        "- Step 1: attempt 1 failed: x\n- Step 1: attempt 2 failed: y\n"
        "- Stopped: step 1 failed two attempts\n"
        "- Resumed: 2026-12-11 the user gave a new approach\n"
    )
    plan = pc.read_plan(_plan(log=log))
    assert plan.failed == {}
    assert plan.stopped == []
    assert _state(_plan(log=log))[-1] == "Next: step 1, 2"


def test_a_stop_after_the_resumed_line_still_stops() -> None:
    log = (
        "- Stopped: first\n- Resumed: 2026-12-11 go on\n"
        "- Step 1: attempt 1 failed: x\n- Step 1: attempt 2 failed: y\n"
    )
    state = _state(_plan(log=log))
    assert state[-1] == "STOP: step 1 failed 2 attempts. Ask the user."
    assert not any("first" in line for line in state)


def test_an_old_waves_line_is_ignored() -> None:
    text = _plan().replace("**Commits:** yes\n", "**Commits:** yes\n**Waves:** maybe\n")
    assert "**Waves:** maybe" in text
    assert _errors(text) == []


# --- the hooks warning (plan 69) ---------------------------------------------------------


def _installed(tmp_path: Path, settings: str | None) -> Path:
    """A copy of the script where the asset install puts it in a project."""
    skill = tmp_path / "proj" / ".claude" / "skills" / "wg-plan"
    skill.mkdir(parents=True)
    copy = skill / "plan_check.py"
    copy.write_text(SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
    if settings is not None:
        (skill.parent.parent / "settings.json").write_text(settings, encoding="utf-8")
    return copy


@pytest.mark.parametrize(
    ("settings", "warned"),
    [
        (None, True),
        ('{"hooks": {}}', True),
        (
            '{"hooks": {"Stop": [{"hooks": [{"command": "python3 -I '
            '\\"$f\\" stop # .claude/skills/wg-plan/plan_hook.py"}]}]}}',
            False,
        ),
    ],
)
def test_an_installed_copy_warns_when_the_settings_have_no_plan_hooks(
    tmp_path: Path, settings: str | None, warned: bool
) -> None:
    result = subprocess.run(
        [sys.executable, "-I", str(_installed(tmp_path, settings)), str(FIXTURE)],
        capture_output=True,
        text=True,
        check=False,
    )
    lines = result.stdout.splitlines()
    assert (
        "WARNING: .claude/settings.json has no wg-plan hooks" in result.stdout
    ) is warned
    assert "OK" in lines


def test_the_packaged_copy_never_warns_about_hooks() -> None:
    assert pc.hooks_warning(SCRIPT) is None
