"""Check a ``wg-plan`` plan file and print its state (plan 68, section 6.10).

Usage: ``python3 plan_check.py <plan file>``.

The script reads the plan and prints, one per line:

* ``ERROR: <text>`` for each rule the plan breaks;
* ``WARNING: <text>`` for advice the plan does not follow (more steps than
  advised), and when the project's ``.claude/settings.json`` has no
  ``plan_hook.py`` hook (plan 69: the gates live there); a warning never
  blocks the plan;
* the state: the status, the approval, the steps that are done, the failed
  attempts per step and the steps that can run next;
* ``STOP: <reason>`` when the run must stop: a ``- Stopped:`` line in the log,
  or a step with two failed attempts.

A ``- Resumed:`` line in the log, written when the user lets a stopped run go
on, clears the stops and the failed attempts before it.

It reads the plan file and, when it runs from a project's
``.claude/skills/wg-plan/``, that project's ``.claude/settings.json``. It
writes nothing, runs no command and always exits 0, so a failure here never blocks a session. Python standard library
only: the script ships into a project and runs there, without WhyGraph.

The regular expressions for steps, fields and log marks are copies of
``_STEP_RE``, ``_FIELD_RE`` and ``_LOG_STEP_RE`` in ``whygraph/mcp/plans.py``;
``tests/test_plan_check.py`` reads one fixture with both, so they cannot drift
apart unseen.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

ADVISED_STEPS = 15
"""The advised most steps of one plan; more is a warning, not an error."""

MAX_ATTEMPTS = 2
"""Failed attempts after which a step stops the run."""

STATUSES = ("PROPOSAL", "APPROVED", "DONE", "STOPPED")
VERDICTS = ("BUILD", "SIMPLIFY", "DROP")
REQUIRED_HEADER = ("Status", "Verdict", "Objective", "Non-goals")
APPROVED_HEADER = ("Approved", "Commits", "Base")
REQUIRED_SECTIONS = ("Acceptance", "Steps", "Open questions", "Implementation log")
REQUIRED_FIELDS = ("Files", "Change", "Model", "Verify")

_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_H2_RE = re.compile(r"^##[ \t]+(\S.*?)[ \t]*$")
_HEADER_RE = re.compile(r"^\*\*([A-Za-z][A-Za-z -]*):\*\*[ \t]*(.*?)[ \t]*$")
_STEP_RE = re.compile(r"^(\d+)\. \*\*(.+?)\*\*")
_FIELD_RE = re.compile(r"^[ \t]*[-*] \*\*([^*\n]+?):\*\*[ \t]?")
_LOG_STEP_RE = re.compile(r"^- \[([ xX])\] Step (\d+):")
_ATTEMPT_RE = re.compile(r"^- Step (\d+): attempt \d+ failed\b")
_STOPPED_RE = re.compile(r"^- Stopped:[ \t]*(.*)$")
_RESUMED_RE = re.compile(r"^- Resumed:")
_ITEM_RE = re.compile(r"^\d+\.[ \t]+(.*)$")
_NUMBER_RE = re.compile(r"\d+")
_COMMIT_RE = re.compile(r"^[0-9a-f]{7,40}$")
_TEST_PATH_RE = re.compile(r"test|spec", re.I)


@dataclass
class Step:
    """One numbered step under ``## Steps``.

    Attributes
    ----------
    k : int
        The step number.
    name : str
        The bold step name.
    fields : dict of str to str
        ``- **Label:** value`` fields, with continuation lines joined.
    """

    k: int
    name: str
    fields: dict[str, str] = field(default_factory=dict)

    def depends_on(self) -> list[int]:
        """Return the step numbers of the ``Depends on`` field."""
        return [int(n) for n in _NUMBER_RE.findall(self.fields.get("Depends on", ""))]


@dataclass
class Plan:
    """What ``plan_check`` reads from a plan file.

    Attributes
    ----------
    header : dict of str to str
        The ``**Label:** value`` lines above the first section.
    sections : dict of str to list of str
        The lines under each ``##`` heading, fences included.
    steps : list of Step
        The steps in file order.
    done : dict of int to bool
        The last ``- [x]`` or ``- [ ]`` mark of each step in the log.
    failed : dict of int to int
        The ``attempt <k> failed`` lines of each step in the log, after the
        last ``- Resumed:`` line.
    stopped : list of str
        The reasons of the ``- Stopped:`` lines in the log, after the last
        ``- Resumed:`` line.
    """

    header: dict[str, str] = field(default_factory=dict)
    sections: dict[str, list[str]] = field(default_factory=dict)
    steps: list[Step] = field(default_factory=list)
    done: dict[int, bool] = field(default_factory=dict)
    failed: dict[int, int] = field(default_factory=dict)
    stopped: list[str] = field(default_factory=list)

    @property
    def status(self) -> str:
        """Return the first word of the ``Status`` line, upper case."""
        words = self.header.get("Status", "").split()
        return words[0].upper() if words else ""

    def is_done(self, k: int) -> bool:
        """Return whether step ``k`` has a last mark of ``[x]``."""
        return self.done.get(k, False)


def _unfenced(lines: list[str]) -> list[tuple[str, bool]]:
    """Return ``(line, fenced)`` pairs; a fence line counts as fenced."""
    out: list[tuple[str, bool]] = []
    fence: tuple[str, int] | None = None
    for line in lines:
        match = _FENCE_RE.match(line)
        if (
            fence is None
            and match
            and not (match.group(1)[0] == "`" and "`" in match.group(2))
        ):
            fence = (match.group(1)[0], len(match.group(1)))
            out.append((line, True))
        elif fence is not None:
            out.append((line, True))
            if (
                match
                and match.group(1)[0] == fence[0]
                and len(match.group(1)) >= fence[1]
                and not match.group(2).strip()
            ):
                fence = None
        else:
            out.append((line, False))
    return out


def read_plan(text: str) -> Plan:
    """Parse the text of a plan file.

    Parameters
    ----------
    text : str
        The plan file's text.

    Returns
    -------
    Plan
        The header, sections, steps and log state.
    """
    plan = Plan()
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    current: str | None = None
    for line, fenced in _unfenced(lines):
        heading = None if fenced else _H2_RE.match(line)
        if heading:
            current = heading.group(1)
            plan.sections.setdefault(current, [])
            continue
        if current is None:
            match = None if fenced else _HEADER_RE.match(line)
            if match:
                plan.header.setdefault(match.group(1).strip(), match.group(2))
            continue
        plan.sections[current].append(line if not fenced else "\x00" + line)
    plan.steps = _steps(plan.sections.get("Steps", []))
    for line in _log_lines(plan):
        mark = _LOG_STEP_RE.match(line)
        if mark:
            plan.done[int(mark.group(2))] = mark.group(1) in "xX"
        attempt = _ATTEMPT_RE.match(line)
        if attempt:
            k = int(attempt.group(1))
            plan.failed[k] = plan.failed.get(k, 0) + 1
        stop = _STOPPED_RE.match(line)
        if stop:
            plan.stopped.append(stop.group(1) or "no reason given")
        if _RESUMED_RE.match(line):
            plan.failed.clear()
            plan.stopped.clear()
    return plan


def _log_lines(plan: Plan) -> list[str]:
    for title, lines in plan.sections.items():
        if title.lower().startswith("implementation log"):
            return [line for line in lines if not line.startswith("\x00")]
    return []


def _steps(lines: list[str]) -> list[Step]:
    steps: list[Step] = []
    label: str | None = None
    for line in lines:
        if line.startswith("\x00"):
            label = None
            continue
        start = _STEP_RE.match(line)
        if start:
            steps.append(Step(int(start.group(1)), start.group(2).strip()))
            label = None
            continue
        if not steps:
            continue
        match = _FIELD_RE.match(line)
        if match:
            label = match.group(1).strip()
            steps[-1].fields[label] = line[match.end() :].strip()
        elif label and line.strip() and line[:1].isspace():
            steps[-1].fields[label] += " " + line.strip()
        else:
            label = None
    return steps


def check(plan: Plan) -> list[str]:
    """Return the rules that the plan breaks, one text each.

    Parameters
    ----------
    plan : Plan
        A plan from :func:`read_plan`.

    Returns
    -------
    list of str
        Empty when the plan follows the format.
    """
    errors: list[str] = []
    for label in REQUIRED_HEADER:
        if not plan.header.get(label):
            errors.append(f"the header has no `{label}` line")
    if plan.header.get("Status") and plan.status not in STATUSES:
        errors.append(f"`Status` is not one of {', '.join(STATUSES)}")
    verdict = plan.header.get("Verdict", "").split()
    if verdict and verdict[0].upper().rstrip(".:-") not in VERDICTS:
        errors.append(f"`Verdict` does not start with {', '.join(VERDICTS)}")
    if plan.status in ("APPROVED", "DONE"):
        for label in APPROVED_HEADER:
            if not plan.header.get(label):
                errors.append(f"an approved plan has no `{label}` line")
    commits = plan.header.get("Commits", "").lower()
    if commits and commits not in ("yes", "no"):
        errors.append("`Commits` is not yes or no")
    titles = {title.lower() for title in plan.sections}
    for name in REQUIRED_SECTIONS:
        if name.lower() not in titles:
            errors.append(f'the plan has no "{name}" section')
    errors += _acceptance_errors(plan)
    errors += _step_errors(plan)
    errors += _red_errors(plan)
    return errors


def _red_errors(plan: Plan) -> list[str]:
    """The test-first rules (plan 68 revision 5): step 1 writes the failing tests."""
    red = plan.header.get("Red", "").strip().strip("`")
    if red.lower() == "none" or not plan.steps:
        return []
    errors = []
    if red and not _COMMIT_RE.match(red):
        errors.append("`Red` is not a commit or none")
    first = plan.steps[0]
    if not _TEST_PATH_RE.search(first.fields.get("Files", "")):
        errors.append(
            "step 1 writes no test file; write `Red: none` when no acceptance "
            "item can have a test"
        )
    commits = plan.header.get("Commits", "").lower() == "yes"
    if commits and not red and plan.is_done(first.k):
        errors.append("step 1 is done but the plan has no `Red` line")
    return errors


def _acceptance_errors(plan: Plan) -> list[str]:
    errors = []
    for line in plan.sections.get("Acceptance", []):
        item = _ITEM_RE.match(line)
        if item and "**Check:**" not in item.group(1):
            errors.append(f"acceptance item has no `Check`: {item.group(1)[:60]}")
    return errors


def _step_errors(plan: Plan) -> list[str]:
    errors = []
    if not plan.steps:
        return ["the plan has no steps"] if "Steps" in plan.sections else []
    numbers = [step.k for step in plan.steps]
    if numbers != list(range(1, len(numbers) + 1)):
        errors.append("the steps are not numbered 1, 2, 3 and so on")
    for step in plan.steps:
        for label in REQUIRED_FIELDS:
            if not step.fields.get(label):
                errors.append(f"step {step.k} has no `{label}` field")
        for dep in step.depends_on():
            if dep not in numbers or dep >= step.k:
                errors.append(
                    f"step {step.k} depends on {dep}, which is not an earlier step"
                )
    return errors


def warnings(plan: Plan) -> list[str]:
    """Return the advice that the plan does not follow; a warning never blocks it.

    Parameters
    ----------
    plan : Plan
        A plan from :func:`read_plan`.

    Returns
    -------
    list of str
        Empty when the plan follows the advice.
    """
    if len(plan.steps) > ADVISED_STEPS:
        return [
            f"the plan has {len(plan.steps)} steps, more than the advised "
            f"{ADVISED_STEPS}; name the number in the approval question"
        ]
    return []


def hooks_warning(script: Path) -> str | None:
    """Return a warning when the project's settings hold no ``wg-plan`` hook.

    Parameters
    ----------
    script : Path
        This script's path. Only a copy in ``<project>/.claude/skills/wg-plan/``
        looks for the settings; any other copy returns ``None``.

    Returns
    -------
    str or None
        The warning text, or ``None`` when the hooks are there.
    """
    skills = script.parent.parent
    claude = skills.parent
    if skills.name != "skills" or claude.name != ".claude":
        return None
    try:
        text = (claude / "settings.json").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        text = ""
    if "plan_hook.py" in text:
        return None
    return (
        ".claude/settings.json has no wg-plan hooks, so no hook guards the plan; "
        "ask the user to run Update agent files in the WhyGraph portal"
    )


def state(plan: Plan) -> list[str]:
    """Return the state lines: status, approval, progress, next steps and stops.

    Parameters
    ----------
    plan : Plan
        A plan from :func:`read_plan`.

    Returns
    -------
    list of str
        ``STOP:`` lines come last.
    """
    out = [f"Status: {plan.status or 'unknown'}"]
    approved = plan.header.get("Approved")
    out.append(f"Approved: {approved}" if approved else "Approved: no")
    done = [step.k for step in plan.steps if plan.is_done(step.k)]
    out.append(
        f"Done: {', '.join(map(str, done)) or 'none'} of {len(plan.steps)} steps"
    )
    for k in sorted(plan.failed):
        out.append(f"Failed attempts: step {k}: {plan.failed[k]}")
    stops = [f"STOP: the log says: {reason}" for reason in plan.stopped]
    for k, count in sorted(plan.failed.items()):
        if count >= MAX_ATTEMPTS and not plan.is_done(k):
            stops.append(f"STOP: step {k} failed {count} attempts. Ask the user.")
    if not stops and plan.status not in ("DONE", "STOPPED"):
        ready = next_steps(plan)
        if not approved:
            out.append("Next: ask the user to approve the plan")
        elif ready:
            out.append(f"Next: step {', '.join(map(str, ready))}")
        elif plan.steps:
            out.append("Next: Finish")
    return out + stops


def next_steps(plan: Plan) -> list[int]:
    """Return the steps that are not done and whose ``Depends on`` steps are done.

    Parameters
    ----------
    plan : Plan
        A plan from :func:`read_plan`.

    Returns
    -------
    list of int
        Step numbers in file order.
    """
    return [
        step.k
        for step in plan.steps
        if not plan.is_done(step.k)
        and all(plan.is_done(dep) for dep in step.depends_on())
    ]


def main(argv: list[str]) -> int:
    """Print the check of the plan file named in ``argv``; always return 0.

    Parameters
    ----------
    argv : list of str
        The command line arguments after the script name.

    Returns
    -------
    int
        Always 0.
    """
    if len(argv) != 1:
        print("ERROR: give the path of one plan file")
        return 0
    try:
        with open(argv[0], encoding="utf-8") as handle:
            plan = read_plan(handle.read())
    except (OSError, UnicodeDecodeError) as exc:
        print(f"ERROR: cannot read {argv[0]}: {exc.__class__.__name__}")
        return 0
    try:
        errors = check(plan)
        for error in errors:
            print(f"ERROR: {error}")
        for warning in warnings(plan):
            print(f"WARNING: {warning}")
        hooks = hooks_warning(Path(__file__).resolve())
        if hooks:
            print(f"WARNING: {hooks}")
        if not errors:
            print("OK")
        for line in state(plan):
            print(line)
    except Exception as exc:  # noqa: BLE001 - the checker never fails a session
        print(f"ERROR: plan_check failed: {exc.__class__.__name__}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
