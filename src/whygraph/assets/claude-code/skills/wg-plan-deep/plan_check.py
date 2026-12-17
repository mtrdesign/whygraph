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
  or a step with two failed attempts;
* for a deep plan (``Depth: deep``, plan 70): the parked steps, and
  ``PARK: <reason>`` in place of the ``STOP`` of a step with two failed attempts.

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

ADVISED_DEEP_LINES = 250
"""The advised most lines of a deep plan above its log; more is a warning."""

STATUSES = ("PROPOSAL", "APPROVED", "DONE", "STOPPED")
VERDICTS = ("BUILD", "SIMPLIFY", "DROP")
REQUIRED_HEADER = ("Status", "Verdict", "Objective", "Non-goals")
APPROVED_HEADER = ("Approved", "Commits", "Base")
REQUIRED_SECTIONS = ("Acceptance", "Steps", "Open questions", "Implementation log")
REQUIRED_FIELDS = ("Files", "Change", "Model", "Verify")
DEEP_SECTIONS = ("Assumptions", "Baseline")
_SECTION_NAMES = {name.lower(): name for name in REQUIRED_SECTIONS + DEEP_SECTIONS}

_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_H2_RE = re.compile(r"^##[ \t]+(\S.*?)[ \t]*$")
_HEADER_RE = re.compile(r"^\*\*([A-Za-z][A-Za-z -]*):\*\*[ \t]*(.*?)[ \t]*$")
_STEP_RE = re.compile(r"^(\d+)\. \*\*(.+?)\*\*")
_FIELD_RE = re.compile(r"^[ \t]*[-*] \*\*([^*\n]+?):\*\*[ \t]?")
_LOG_STEP_RE = re.compile(r"^- \[([ xX])\] Step (\d+):")
_ATTEMPT_RE = re.compile(r"^- Step (\d+): attempt \d+ failed\b")
_STOPPED_RE = re.compile(r"^- Stopped:[ \t]*(.*)$")
_RESUMED_RE = re.compile(r"^- Resumed:")
_PARKED_RE = re.compile(r"^- Parked: step (\d+):", re.I)
_AUDIT_RE = re.compile(r"^(?:\d{4}-\d{2}-\d{2}\b|lead\b)", re.I)
_ITEM_NUMBER_RE = re.compile(r"^(\d+)\.[ \t]")
_PATH_MARK_RE = re.compile(r"[ \t]*\([^()]*\)[ \t]*$")
_PATH_LINE_RE = re.compile(r":\d+(?:-\d+)?$")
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
    parked : list of int
        The steps of the ``- Parked:`` lines in the log of a deep plan, after
        the last ``- Resumed:`` line. Always empty for another plan.
    log_lines : int
        The lines of the log that are not empty.
    body_lines : int
        The lines of the file above the log.
    """

    header: dict[str, str] = field(default_factory=dict)
    sections: dict[str, list[str]] = field(default_factory=dict)
    steps: list[Step] = field(default_factory=list)
    done: dict[int, bool] = field(default_factory=dict)
    failed: dict[int, int] = field(default_factory=dict)
    stopped: list[str] = field(default_factory=list)
    parked: list[int] = field(default_factory=list)
    log_lines: int = 0
    body_lines: int = 0

    @property
    def status(self) -> str:
        """Return the first word of the ``Status`` line, upper case."""
        words = self.header.get("Status", "").split()
        return words[0].upper() if words else ""

    @property
    def deep(self) -> bool:
        """Return whether the header has ``Depth: deep`` (plan 70)."""
        return self.header.get("Depth", "").strip().lower() == "deep"

    @property
    def audited(self) -> bool:
        """Return whether the ``Audit`` line starts with a date or ``lead``."""
        return bool(_AUDIT_RE.match(self.header.get("Audit", "").strip()))

    def to_park(self) -> list[int]:
        """Return the steps with too many failed attempts, not done and not parked."""
        return [
            k
            for k, count in sorted(self.failed.items())
            if count >= MAX_ATTEMPTS and not self.is_done(k) and k not in self.parked
        ]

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
    for number, (line, fenced) in enumerate(_unfenced(lines)):
        heading = None if fenced else _H2_RE.match(line)
        if heading:
            current = heading.group(1)
            current = _SECTION_NAMES.get(current.lower(), current)
            if current.lower().startswith("implementation log"):
                plan.body_lines = number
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
        plan.log_lines += bool(line.strip())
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
        parked = _PARKED_RE.match(line)
        if parked and plan.deep and int(parked.group(1)) not in plan.parked:
            plan.parked.append(int(parked.group(1)))
        if _RESUMED_RE.match(line):
            plan.failed.clear()
            plan.stopped.clear()
            plan.parked.clear()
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
    errors += _deep_errors(plan)
    return errors


def _deep_errors(plan: Plan) -> list[str]:
    """The rules of a deep plan (plan 70); none for a plan without ``Depth``."""
    if not plan.header.get("Depth"):
        return []
    if not plan.deep:
        return ["`Depth` is not deep"]
    errors = []
    titles = {title.lower() for title in plan.sections}
    for name in DEEP_SECTIONS:
        if name.lower() not in titles:
            errors.append(f'a deep plan has no "{name}" section')
    if plan.header.get("Audit") and not plan.audited:
        errors.append("`Audit` does not start with a date or lead")
    if plan.status in ("APPROVED", "DONE") and not plan.header.get("Audit"):
        errors.append("an approved deep plan has no `Audit` line")
    items = [
        int(match.group(1))
        for match in map(_ITEM_NUMBER_RE.match, plan.sections.get("Acceptance", []))
        if match
    ]
    covered: set[int] = set()
    for step in plan.steps:
        value = step.fields.get("Covers", "")
        if not value:
            errors.append(f"step {step.k} has no `Covers` field")
        for item in map(int, _NUMBER_RE.findall(value)):
            covered.add(item)
            if item not in items:
                errors.append(
                    f"step {step.k} covers item {item}, which is not an acceptance item"
                )
    for item in items:
        if item not in covered:
            errors.append(f"no step covers acceptance item {item}")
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


def deep_warnings(plan: Plan, script: Path) -> list[str]:
    """Return the advice for a deep plan (plan 70); none for another plan.

    Parameters
    ----------
    plan : Plan
        A plan from :func:`read_plan`.
    script : Path
        This script's path. The two project checks run only for a copy in
        ``<project>/.claude/skills/<skill>/``.

    Returns
    -------
    list of str
        Empty when the plan follows the advice.
    """
    if not plan.deep:
        return []
    out = []
    if plan.body_lines > ADVISED_DEEP_LINES:
        out.append(
            f"the plan has {plan.body_lines} lines above the log, more than the "
            f"advised {ADVISED_DEEP_LINES}"
        )
    claude = script.parent.parent.parent
    if script.parent.parent.name != "skills" or claude.name != ".claude":
        return out
    if plan.status == "PROPOSAL":
        for step in plan.steps:
            for path in files_of(step, existing_only=True):
                if not (claude.parent / path).exists():
                    out.append(
                        f"step {step.k} names `{path}`, which is not in the "
                        "project; mark a new file with (new)"
                    )
    try:
        text = (claude / "settings.json").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        text = ""
    # The command ends in ``python3 -I "$f" ask; exit 0``; JSON escapes the quotes.
    if "plan_hook.py" in text and '\\"$f\\" ask;' not in text:
        out.append(
            ".claude/settings.json has no question gate; ask the user to run "
            "Update agent files in the WhyGraph portal"
        )
    return out


def files_of(step: Step, existing_only: bool = False) -> list[str]:
    """Return the paths of a step's ``Files`` field, without marks and lines.

    Parameters
    ----------
    step : Step
        A step of a plan.
    existing_only : bool
        Leave out the paths with the mark ``(new)``.

    Returns
    -------
    list of str
        ``src/a.py (new)`` and ``src/a.py:12`` both give ``src/a.py``.
    """
    paths = []
    for part in step.fields.get("Files", "").split(","):
        raw = part.strip()
        mark = _PATH_MARK_RE.search(raw)
        if mark and existing_only and "new" in mark.group(0).lower():
            continue
        raw = _PATH_MARK_RE.sub("", raw).strip().strip("`").strip()
        raw = _PATH_LINE_RE.sub("", raw)
        if raw and not raw.startswith("("):
            paths.append(raw)
    return paths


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
        if count >= MAX_ATTEMPTS and not plan.is_done(k) and not plan.deep:
            stops.append(f"STOP: step {k} failed {count} attempts. Ask the user.")
    if plan.deep:
        if plan.parked:
            out.append(f"Parked: step {', '.join(map(str, sorted(plan.parked)))}")
        waiting = [k for k in _blocked(plan) if k not in plan.parked]
        if waiting:
            out.append(f"Waits for a parked step: step {', '.join(map(str, waiting))}")
        for k in plan.to_park():
            out.append(
                f"PARK: step {k} failed {plan.failed[k]} attempts. Write "
                f'"- Parked: step {k}:" with the reason and the question.'
            )
    if not stops and plan.status not in ("DONE", "STOPPED"):
        park = plan.to_park() if plan.deep else []
        ready = [k for k in next_steps(plan) if k not in park]
        if not approved:
            out.append("Next: ask the user to approve the plan")
        elif ready:
            out.append(f"Next: step {', '.join(map(str, ready))}")
        elif plan.steps and not park:
            parked = " with the parked steps" if plan.parked else ""
            out.append(f"Next: Finish{parked}")
    return out + stops


def _blocked(plan: Plan) -> list[int]:
    """The parked steps that are not done and each open step that depends on one."""
    blocked: list[int] = []
    for step in plan.steps:
        if plan.is_done(step.k):
            continue
        if step.k in plan.parked or any(d in blocked for d in step.depends_on()):
            blocked.append(step.k)
    return blocked


def next_steps(plan: Plan) -> list[int]:
    """Return the steps that are not done and whose ``Depends on`` steps are done.

    In a deep plan a parked step and the steps that depend on it are left out.

    Parameters
    ----------
    plan : Plan
        A plan from :func:`read_plan`.

    Returns
    -------
    list of int
        Step numbers in file order.
    """
    blocked = _blocked(plan)
    return [
        step.k
        for step in plan.steps
        if not plan.is_done(step.k)
        and step.k not in blocked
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
        script = Path(__file__).resolve()
        for warning in warnings(plan) + deep_warnings(plan, script):
            print(f"WARNING: {warning}")
        hooks = hooks_warning(script)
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
