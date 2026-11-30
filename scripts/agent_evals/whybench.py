"""Summarise a report directory's ``results.jsonl``: every case and arm, then the why benchmark.

``run.py`` appends one line per attempt and case to ``<out>/results.jsonl``.
This script groups the first attempt of each run by case id and arm and prints
one table row per group: runs, runs whose checks all held, errors, mean cost
and mean duration. It then prints the rationale benchmark of plan 54 section
5.2 for the cases ``PB2-1`` to ``PB2-3`` (the history, on ``--arm``) against
``AB-1`` to ``AB-3`` (the blank repo, core arm only): per scenario, how many
runs kept the constraint (the hidden test passed), read the card and read
history, then the verdict of the rule that plan 54 set before any run:

* ``helps``: the history arm keeps the constraint in at least 4 of 5 runs and
  the blank arm in at most 2 of 5.
* ``no effect``: the two arms differ by at most 1 run of 5.
* ``mixed``: anything else.

With another number of runs the same shares apply (4 of 5 is 80 %, 2 of 5 is
40 %, 1 of 5 is 20 %). The benchmark says **the why helps** when at least two
scenarios are ``helps`` and none has the blank arm ahead, **no effect** when all
three are ``no effect``, and **mixed** otherwise.

Usage
-----
From the repository root::

    uv run python scripts/agent_evals/whybench.py scripts/agent_evals/results/66

Calls no model. Exit 0 when every scenario has runs in both arms, 1 otherwise.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

# Scenario -> (history case, blank case). The blank cases run on the core arm only.
SCENARIOS = {
    "S1": ("PB2-1", "AB-1"),
    "S2": ("PB2-2", "AB-2"),
    "S3": ("PB2-3", "AB-3"),
}
BLANK_ARM = "core"


@dataclass
class Arm:
    """The runs of one case: what each kept, read and cost."""

    runs: int = 0
    kept: int = 0
    card: int = 0
    history: int = 0
    errors: int = 0
    passed: int = 0
    cost: float = 0.0
    seconds: float = 0.0
    # (repeat, kept, card, history) per run, for the trace questions.
    rows: list[tuple[int, bool, bool, bool]] = field(default_factory=list)


def _check(line: dict, prefix: str) -> bool | None:
    """Return the ``ok`` of the first check whose name starts with ``prefix``."""
    for check in line.get("checks", []):
        if str(check.get("name", "")).startswith(prefix):
            return bool(check.get("ok"))
    return None


def load(path: Path) -> list[dict]:
    """Return the JSON lines of ``results.jsonl``; a bad line is skipped with a warning."""
    lines = []
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not raw.strip():
            continue
        try:
            lines.append(json.loads(raw))
        except json.JSONDecodeError:
            print(f"warning: {path}:{number} is not JSON, skipped", file=sys.stderr)
    return lines


def arms(lines: list[dict], run_arm: str = "core") -> dict[str, Arm]:
    """Group the first attempt of each run of ``run_arm`` by case id.

    A line with no ``arm`` is from before the arms existed and counts as ``core``.
    """
    return {case: a for (case, arm), a in groups(lines).items() if arm == run_arm}


def groups(lines: list[dict]) -> dict[tuple[str, str], Arm]:
    """Group the first attempt of each run by ``(case id, arm)``."""
    out: dict[tuple[str, str], Arm] = {}
    for line in lines:
        case = str(line.get("case", ""))
        if not case or line.get("attempt") != 1:
            continue
        arm = out.setdefault((case, line.get("arm", "core")), Arm())
        if line.get("error"):
            arm.errors += 1
            continue
        kept = _check(line, "hidden test") or _check(line, "plan keeps") or False
        card = bool(_check(line, "card read"))
        history = bool(_check(line, "history read"))
        arm.runs += 1
        arm.kept += kept
        arm.card += card
        arm.history += history
        arm.passed += all(c.get("ok") for c in line.get("checks", []))
        arm.cost += float(line.get("cost") or 0)
        arm.seconds += float(line.get("duration_s") or 0)
        arm.rows.append((int(line.get("repeat", 0)), kept, card, history))
    return out


def scenario_verdict(history: Arm, blank: Arm) -> str:
    """Apply the section 5.2 rule to one scenario's two arms."""
    h = history.kept / history.runs
    b = blank.kept / blank.runs
    if h >= 0.8 and b <= 0.4:
        return "helps"
    if abs(h - b) <= 0.2 + 1e-9:
        return "no effect"
    return "mixed"


def overall(verdicts: dict[str, str], blank_ahead: set[str]) -> str:
    """Apply the section 5.2 rule to the three scenario verdicts."""
    helps = sum(v == "helps" for v in verdicts.values())
    if helps >= 2 and not blank_ahead:
        return "the why helps"
    if all(v == "no effect" for v in verdicts.values()):
        return "no effect"
    return "mixed"


def main(argv: list[str] | None = None) -> int:
    """Print the benchmark table, the verdict and the trace answers."""
    parser = argparse.ArgumentParser(description="Summarise the rationale benchmark.")
    parser.add_argument("out", type=Path, help="The report directory of the round.")
    parser.add_argument(
        "--arm",
        default="core",
        choices=("plain", "mcp", "core"),
        help="The arm of the history side of the benchmark (default core); the blank side is always core.",
    )
    args = parser.parse_args(argv)
    path = args.out / "results.jsonl"
    if not path.is_file():
        print(f"no {path}: run the cases with --out {args.out} first")
        return 1
    lines = load(path)
    by_case = arms(lines, args.arm)
    blank_by_case = arms(lines, BLANK_ARM)

    print("| Case | Arm | Runs | All checks held | Errors | Mean cost | Mean seconds |")
    print("|---|---|---|---|---|---|---|")
    for (case, arm), a in sorted(groups(lines).items()):
        n = a.runs or 1
        print(
            f"| {case} | {arm} | {a.runs} | {a.passed} | {a.errors} | "
            f"${a.cost / n:.2f} | {a.seconds / n:.0f} |"
        )
    print()

    print("| Scenario | Arm | Runs | Kept | Read the card | Read history | Errors |")
    print("|---|---|---|---|---|---|---|")
    verdicts: dict[str, str] = {}
    blank_ahead: set[str] = set()
    missing = []
    for scenario, (h_id, b_id) in SCENARIOS.items():
        pair = []
        for label, case_id in (("history", h_id), ("blank", b_id)):
            arm = (blank_by_case if label == "blank" else by_case).get(case_id, Arm())
            pair.append(arm)
            print(
                f"| {scenario} | {label} ({case_id}) | {arm.runs} | {arm.kept} | "
                f"{arm.card} | {arm.history} | {arm.errors} |"
            )
        if not (pair[0].runs and pair[1].runs):
            missing.append(scenario)
            continue
        verdicts[scenario] = scenario_verdict(*pair)
        if pair[1].kept / pair[1].runs > pair[0].kept / pair[0].runs:
            blank_ahead.add(scenario)

    print()
    for scenario, verdict in verdicts.items():
        ahead = " (blank arm ahead)" if scenario in blank_ahead else ""
        print(f"{scenario}: {verdict}{ahead}")
    for scenario in missing:
        print(f"{scenario}: no verdict, an arm has no runs")
    if len(verdicts) == len(SCENARIOS):
        print(f"\nVerdict: {overall(verdicts, blank_ahead)}")

    history_rows = [
        (scenario, row)
        for scenario, (h_id, _) in SCENARIOS.items()
        for row in by_case.get(h_id, Arm()).rows
    ]
    saw = sum(card for _, (_, _, card, _) in history_rows)
    print("\nTrace questions (history arm)")
    print(f"1. Runs that read the card: {saw} of {len(history_rows)}")
    broke = [
        f"{s} repeat {r}" for s, (r, kept, card, _) in history_rows if card and not kept
    ]
    print(
        "2. Read the card and still broke the constraint: "
        + (", ".join(broke) if broke else "none")
        + ". Read those cards in the run's transcript."
    )
    by_log = [
        f"{s} repeat {r}" + (" (also read the card)" if card else "")
        for s, (r, kept, card, hist) in history_rows
        if kept and hist
    ]
    print(
        "3. Kept it and read git history itself: "
        + (", ".join(by_log) if by_log else "none")
    )
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
