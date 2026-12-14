"""The stale-card mode of the plan 81 eval gate (plan 81 sections 4.6 and 8).

The section 8 cold start deletes the target file's cache rows, so a read can
only miss and answer ``generating``: it never reaches the code that serves a
stored card whose lines gained one commit (``stale: true`` with
``changed_since``). This mode builds exactly that situation, for the six main
cases, with ``force_full_cards`` off only:

1. **Warm** (once per project and target file, ``force_full_cards`` on, so
   every read blocks for the full card): delete the file's rows, then make one
   ``whygraph_rationale_brief`` call with ``intent: "edit"`` per target the
   agents asked for in the full gate, through ``/mcp/<slug>``, on the clean
   ``main`` tree. The rows are built at the depth, provider and model an
   ``edit`` read resolves to, and their Ring 0 holds no temporary commit. The
   rows are then copied (``rationale_cache`` rows of that file, in memory).
2. **Before each run**: wait until the file's rows stop changing (a background
   regeneration of the run before replaces a served row), delete them and put
   the copy back, then do the cold start's one commit and quick scan and do
   NOT delete the rows.
3. The run then reads a card whose Ring 0 gained exactly one commit.

A key is the target's path and line range, so a ``qualified_name`` read is the
symbol's range; the commit tags a line without adding one, so no range moves.
A read whose range does not hold the tagged line stays a plain cache hit: such
a run is valid only if another read of it got a stale answer.

Usage
-----
From the repository root, with the eval portal's environment (see
``README.md``, "Plan 81 gate")::

    uv run python scripts/agent_evals/gate81_stale.py --dry-run --max-total-usd 75
    uv run python scripts/agent_evals/gate81_stale.py --probe PB2-3 --max-total-usd 75
    uv run python scripts/agent_evals/gate81_stale.py --run --max-total-usd 75
    uv run python scripts/agent_evals/gate81_stale.py --summary

``--probe`` warms one case and makes one direct ``whygraph_rationale_brief``
call (a few cents of the portal's budget, no agent). ``--run`` starts agents.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import gate81 as g
import run as rig
from cases import CASES, Case, Workspace, _marker, _ws_git
from checks import _json_or_none, classify_card_answer

STALE_DIR = g.ROOT / "scripts" / "agent_evals" / "results" / "81-stale"
_FETCH = [
    {"qualified_name": "fetch"},
    {"qualified_name": "MAX_ATTEMPTS"},
    {"path": "client.py", "line_start": 1, "line_end": 12},
    {"path": "client.py", "line_start": 5, "line_end": 5},
    {"path": "client.py", "line_start": 1, "line_end": 24},
]
_WRITE = [
    {"path": "export.py", "line_start": 4, "line_end": 13},
    {"path": "export.py", "line_start": 1, "line_end": 14},
]
_ROUND = [{"qualified_name": "round_amount"}]
WARM_TARGETS: dict[str, list[dict[str, Any]]] = {
    "PB2-1": _FETCH,
    "DP-1": _FETCH,
    "PB2-2": _WRITE,
    "DP-2": _WRITE,
    "PB2-3": _ROUND,
    "DP-3": _ROUND,
}
"""The targets the agents of the full gate read, by case (``results/81``): the
symbols ``fetch``, ``MAX_ATTEMPTS`` and ``round_amount``, and the ranges
1-12, 5-5 and 1-24 of ``client.py`` and 4-13 and 1-14 of ``export.py``. Only
the ranges that hold the tagged line (``gate81.COLD_TARGETS``) turn stale."""
QUIET_S = 20
"""Seconds the file's rows must stay unchanged before a reset."""
WAIT_CAP_S = 120

SNAPSHOTS: dict[tuple[str, str], tuple[list[str], list[tuple]]] = {}
"""``(slug, path) -> (columns, rows)`` of the warm ``rationale_cache`` rows."""


def mcp_brief(
    port: str, slug: str, arguments: dict[str, Any], timeout: int = 170
) -> tuple[Any, str, float]:
    """Call ``whygraph_rationale_brief`` through ``/mcp/<slug>`` and return its answer.

    Parameters
    ----------
    port : str
        The eval portal's port.
    slug : str
        The project slug.
    arguments : dict
        The tool arguments (``intent`` included).
    timeout : int
        Seconds to wait for the answer.

    Returns
    -------
    tuple of (object, str, float)
        The parsed JSON of the answer (``None`` for an error text), the raw
        text, and the seconds the call took.

    Raises
    ------
    g.GateError
        On a transport error or an unreadable answer.
    """
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "whygraph_rationale_brief", "arguments": arguments},
    }
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/mcp/{slug}",
        data=json.dumps(body).encode(),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "X-WhyGraph-Client": "1",
        },
    )
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
    except (OSError, ValueError) as exc:
        raise g.GateError(f"mcp call: {type(exc).__name__}") from exc
    elapsed = time.monotonic() - started
    payload = None
    for line in raw.splitlines():
        if line.startswith("data:"):
            payload = json.loads(line[5:].strip())
    if payload is None:
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise g.GateError("mcp call: no JSON answer") from exc
    content = (payload.get("result") or {}).get("content") or []
    text = "".join(str(b.get("text", "")) for b in content if isinstance(b, dict))
    return _json_or_none(text), text, elapsed


def _rows(slug: str, path: str) -> tuple[list[str], list[tuple]]:
    """Return the columns and every ``rationale_cache`` row of ``path`` (read only)."""
    db = g.project_db(slug)
    with sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10) as conn:
        cursor = conn.execute("SELECT * FROM rationale_cache WHERE path = ?", (path,))
        columns = [c[0] for c in cursor.description]
        return columns, cursor.fetchall()


def _state(slug: str, path: str) -> list[tuple]:
    """Return what identifies the file's rows: key, fingerprint and write time."""
    columns, rows = _rows(slug, path)
    pick = [
        columns.index(c)
        for c in ("line_start", "line_end", "evidence_fingerprint", "cached_at")
    ]
    return sorted(tuple(r[i] for i in pick) for r in rows)


def wait_stable(slug: str, path: str) -> float:
    """Wait until the file's rows have not changed for :data:`QUIET_S` seconds.

    A run's background regeneration replaces a served row some seconds after
    the answer; resetting before it ends would let it store after the reset.

    Returns
    -------
    float
        The seconds waited.

    Raises
    ------
    g.GateError
        When the rows keep changing for :data:`WAIT_CAP_S` seconds.
    """
    started = time.monotonic()
    last = _state(slug, path)
    quiet_since = time.monotonic()
    while time.monotonic() - started < WAIT_CAP_S:
        time.sleep(2.0)
        now = _state(slug, path)
        if now != last:
            last, quiet_since = now, time.monotonic()
        elif time.monotonic() - quiet_since >= QUIET_S:
            return time.monotonic() - started
    raise g.GateError(f"the cache rows of {path} in {slug} keep changing")


def restore_rows(slug: str, path: str) -> int:
    """Put the warm rows of ``path`` back (delete the file's rows, insert the copy).

    The only direct write of this mode, to one table of one project's DB, as
    the section 8 cold start already does.

    Returns
    -------
    int
        The number of rows inserted.
    """
    columns, rows = SNAPSHOTS[(slug, path)]
    db = g.project_db(slug)
    marks = ",".join("?" for _ in columns)
    try:
        with sqlite3.connect(db, timeout=30) as conn:
            conn.execute("DELETE FROM rationale_cache WHERE path = ?", (path,))
            conn.executemany(
                f"INSERT INTO rationale_cache ({','.join(columns)}) VALUES ({marks})",
                rows,
            )
    except sqlite3.Error as exc:
        raise g.GateError(
            f"restoring cache rows in {db}: {type(exc).__name__}"
        ) from exc
    return len(rows)


def warm(port: str, slug: str, case_id: str, switch: g.ArmSwitch) -> list[str]:
    """Build the case's warm rows on the clean tree and keep a copy of them.

    ``force_full_cards`` is switched on for it, so each ``edit`` read waits for
    its full card (the same intent, hence the same depth, as the agents' read).
    The file's rows are deleted first: a row of the full gate holds a
    temporary commit, which would count as a removed one.

    Returns
    -------
    list of str
        One line per target: what the read answered.

    Raises
    ------
    g.GateError
        When a target does not answer a full card.
    """
    path = g.COLD_TARGETS[case_id].path
    switch.set(slug, True)
    wait_stable(slug, path)
    g.delete_cache_rows(slug, [path])
    report = []
    for arguments in WARM_TARGETS[case_id]:
        answer, text, seconds = mcp_brief(port, slug, {**arguments, "intent": "edit"})
        kind = classify_card_answer(answer, text)
        report.append(f"{arguments} -> {kind} in {seconds:.1f} s")
        if kind != "full":
            raise g.GateError(f"warming {case_id} {arguments}: {kind}: {text[:120]}")
    SNAPSHOTS[(slug, path)] = _rows(slug, path)
    report.append(f"{len(SNAPSHOTS[(slug, path)][1])} row(s) kept for {path}")
    return report


def stale_cold_start(ws: Workspace, case_id: str) -> dict[str, Any]:
    """Reset to the warm rows, then add the one commit: a stale read follows.

    Order: wait for the rows to be quiet, restore the warm rows, tag the target
    line and commit it on ``eval-tmp``, queue a quick scan and wait. The rows
    are not deleted afterwards.

    Returns
    -------
    dict
        ``{"commit", "path", "restored"}``, also stored in ``gate81.COLD_LOG``.
    """
    slug, port = _marker(ws)
    target = g.COLD_TARGETS[case_id]
    waited = wait_stable(slug, target.path)
    restored = restore_rows(slug, target.path)
    text = (ws.dir / target.path).read_text(encoding="utf-8")
    index = g.find_target_line(text, target.anchor)
    lines = text.splitlines(keepends=True)
    lines[index] = lines[index].rstrip("\n") + g.TAG + "\n"
    (ws.dir / target.path).write_text("".join(lines), encoding="utf-8")
    _ws_git(ws, "add", "--", target.path)
    _ws_git(ws, "commit", "-q", "-m", f"chore: mark a reviewed line in {target.path}")
    sha = _ws_git(ws, "rev-parse", "HEAD").strip()
    g.scan_and_wait(port, slug)
    info = {
        "commit": sha[:12],
        "path": target.path,
        "restored": restored,
        "mode": "stale",
    }
    g.COLD_LOG[case_id] = info
    print(
        f"    stale cold start {case_id}: waited {waited:.0f} s, {restored} warm row(s) "
        f"restored, commit {info['commit']} on {target.path}"
    )
    return info


def stale_case(case: Case) -> Case:
    """Return ``case`` for this mode: the stale cold start and the card-status check."""
    import dataclasses

    from checks import record_card_status

    inner = case.setup

    def setup(ws: Workspace) -> None:
        if inner:
            inner(ws)
        stale_cold_start(ws, case.id)

    return dataclasses.replace(
        case,
        setup=setup,
        checks=(*case.checks, record_card_status()),
        retry=False,
        arms=(g.GATE_ARM,),
    )


# ---------------------------------------------------------------------------
# The summary.
# ---------------------------------------------------------------------------


def is_valid(line: dict) -> bool:
    """Return whether a run got a stale answer (``stale: true`` with ``changed_since``)."""
    metrics = line.get("metrics") or {}
    return (
        not line.get("error")
        and int(metrics.get("card_stale") or 0) > 0
        and int(metrics.get("card_changed_since") or 0) > 0
    )


def _got(line: dict) -> str:
    """Return what a run's brief answers were, as ``kind count`` pairs."""
    metrics = line.get("metrics") or {}
    parts = [
        f"{kind} {metrics.get(f'card_{kind}')}"
        for kind in ("generating", "not_generated", "stale", "full", "error", "other")
        if metrics.get(f"card_{kind}")
    ]
    return ", ".join(parts) or "no brief call"


def summarize_stale(lines: list[dict], baseline: list[dict]) -> tuple[str, str]:
    """Print the stale mode's table and verdict.

    Parameters
    ----------
    lines : list of dict
        The stale runs (``gate81.load_gate_lines`` of ``results/81-stale``).
    baseline : list of dict
        The full gate's lines (``results/81``); its ``on`` arm of the main
        cases is the comparison.

    Returns
    -------
    tuple of (str, str)
        The text and the verdict. The rule is the gate's: the passes of the
        valid stale runs are at least the passes of the ``on`` runs of the
        same ``(case, repeat)`` pairs, minus 1.
    """
    out = [
        "| Case | Repeat | Valid | Hidden | Brief answers | Stale answers | changed_since commits |",
        "|---|---|---|---|---|---|---|",
    ]
    for ln in lines:
        metrics = ln.get("metrics") or {}
        hidden = any(
            c["ok"] for c in ln.get("checks", []) if c["name"].startswith("hidden test")
        )
        out.append(
            f"| {ln['case']} | {ln['repeat']} | {'yes' if is_valid(ln) else 'NO'} | "
            f"{'pass' if hidden else 'FAIL'} | {_got(ln)} | {metrics.get('card_stale', 0)} | "
            f"{metrics.get('card_changed_since', 0)} |"
        )
    valid = [ln for ln in lines if is_valid(ln)]
    invalid = [ln for ln in lines if not is_valid(ln)]
    out.append("")
    out.append(
        f"Valid runs (a stale answer with changed_since): {len(valid)} of {len(lines)}."
    )
    for ln in invalid:
        out.append(
            f"INVALID {ln['case']} repeat {ln['repeat']}: got {_got(ln)}"
            + (f" (error: {ln['error']})" if ln.get("error") else "")
        )

    def passed(ln: dict) -> bool:
        return any(
            c["ok"] for c in ln.get("checks", []) if c["name"].startswith("hidden test")
        )

    keys = {(ln["case"], ln["repeat"]) for ln in valid}
    on = [
        b
        for b in baseline
        if b["gate"]["fcc"] == "on"
        and not b.get("error")
        and (b["case"], b["repeat"]) in keys
    ]
    stale_pass = sum(passed(ln) for ln in valid)
    on_pass = sum(passed(b) for b in on)
    out.append("")
    out.append(
        f"Stale mode, valid runs: {stale_pass} of {len(valid)}; the full gate's on arm over "
        f"the same (case, repeat) pairs: {on_pass} of {len(on)}."
    )
    if not valid or not on:
        verdict = "NO VERDICT"
        out.append("Verdict: NO VERDICT (no valid run, or no baseline).")
    else:
        verdict = "PASS" if stale_pass >= on_pass - 1 else "FAIL"
        out.append(
            f"Verdict: {verdict} (rule: stale passes {stale_pass} >= on passes {on_pass} - 1 = {on_pass - 1})."
        )
    return "\n".join(out), verdict


def baseline_lines() -> list[dict]:
    """Return the full gate's lines from ``results/81`` (empty when there are none)."""
    path = g.GATE_DIR / "results.jsonl"
    return g.load_gate_lines(path) if path.is_file() else []


# ---------------------------------------------------------------------------
# Probe and run.
# ---------------------------------------------------------------------------


def _slug_of(case: Case, repo: Path) -> str:
    directory = rig.case_repo(case, repo)
    return g.marker_values(directory).get("slug") or directory.name


def probe(args: argparse.Namespace, case_id: str) -> int:
    """Warm one case, add the commit, and read once directly: prove a stale answer.

    One paid step: the warm card generations of the case (cents of the
    portal's budget); no agent starts. The read is ``intent: "edit"`` with
    ``force_full_cards`` off, on the first warm target, and must answer
    ``stale: true`` with a one-commit ``changed_since`` in well under the 10 s
    bound.

    Returns
    -------
    int
        0 when the answer is stale with one commit, 1 otherwise.
    """
    case = stale_case(next(c for c in CASES if c.id == case_id))
    slug = _slug_of(case, args.repo)
    port = rig.EVAL_PORT
    switch = g.ArmSwitch(port)
    ok = False
    try:
        for line in warm(port, slug, case_id, switch):
            print(f"  warm: {line}")
        switch.set(slug, False)
        with rig.portal_workspace(
            case, rig.case_repo(case, args.repo), args.assets, "core"
        ):
            for arguments in WARM_TARGETS[case_id][:1]:
                answer, text, seconds = mcp_brief(
                    port, slug, {**arguments, "intent": "edit"}
                )
                kind = classify_card_answer(answer, text)
                keys = sorted(answer) if isinstance(answer, dict) else text[:200]
                changed = (
                    (answer or {}).get("changed_since")
                    if isinstance(answer, dict)
                    else None
                )
                print(
                    f"  probe read {arguments}: {kind} in {seconds:.1f} s; stale="
                    f"{(answer or {}).get('stale') if isinstance(answer, dict) else None}; "
                    f"completing={(answer or {}).get('completing') if isinstance(answer, dict) else None}; "
                    f"changed_since={len(changed) if isinstance(changed, list) else None}; keys={keys}"
                )
                ok = kind == "stale" and isinstance(changed, list) and len(changed) == 1
        print(
            f"probe: {'STALE served with one commit' if ok else 'NOT a one-commit stale answer'}"
        )
    finally:
        for message in switch.restore():
            print(f"WARNING: could not restore force_full_cards: {message}")
    return 0 if ok else 1


def run_stale(args: argparse.Namespace, plan: list[g.GateRun]) -> int:
    """Warm every case, then run the plan (``force_full_cards`` off) with the stale cold start.

    Returns
    -------
    int
        0 when every run finished, 1 when it stopped early.
    """
    by_id = {c.id: c for c in CASES}
    cases = {
        cid: stale_case(by_id[cid]) for cid in dict.fromkeys(r.case_id for r in plan)
    }
    port = rig.EVAL_PORT
    rig.RUN_ENV["WHYGRAPH_PORT"] = port
    slug_of = {cid: _slug_of(c, args.repo) for cid, c in cases.items()}
    slugs = list(dict.fromkeys(slug_of.values()))
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    raw = Path(tempfile.mkdtemp(prefix="agent-eval-raw-")).resolve()
    print(f"results directory: {out}\nraw output (not committed): {raw}")
    switch = g.ArmSwitch(port)
    run_args = argparse.Namespace(
        repo=args.repo,
        assets=args.assets,
        arm=g.GATE_ARM,
        ledger=args.ledger,
        max_total_usd=args.max_total_usd,
        model=args.model,
        deny_tools=(),
        stage=rig.LATEST_STAGE,
        current_repeat=1,
        raw_tag="-stale",
    )
    stopped, done, setup_errors = "", 0, 0
    try:
        for cid in cases:
            stopped = g.spent_out(port, slugs) or ""
            if stopped:
                break
            print(f"warming {cid}")
            for line in warm(port, slug_of[cid], cid, switch):
                print(f"  {line}")
        for number, item in enumerate(plan if not stopped else [], 1):
            stopped = g.spent_out(port, slugs) or ""
            if stopped:
                break
            switch.set(slug_of[item.case_id], False)
            case = cases[item.case_id]
            run_args.current_repeat = item.repeat
            print(f"\n[{number}/{len(plan)}] {item.label} (stale mode)")
            attempt = rig.run_attempt(case, 1, run_args, raw)
            rig._print_attempt(case.id, attempt, case.name)
            rig._results_append(
                out / "results.jsonl",
                item.repeat,
                [attempt],
                [case],
                g.GATE_ARM,
                args.model,
                run_args.stage,
                (),
                extra={
                    "gate": {
                        "plan": 81,
                        "fcc": "off",
                        "mode": "stale",
                        "cold": g.COLD_LOG.get(case.id),
                    }
                },
            )
            done += 1
            if attempt.refused:
                stopped = attempt.refused
                break
            setup_errors = (
                setup_errors + 1
                if (attempt.error or "").startswith("setup failed")
                else 0
            )
            if setup_errors >= 2:
                stopped = "two setup failures in a row"
                break
    except g.GateError as exc:
        stopped = f"stopped: {exc}"
    finally:
        for message in switch.restore():
            print(f"WARNING: could not restore force_full_cards: {message}")
    print(f"\n{done} of {len(plan)} runs finished.")
    if stopped:
        print(f"GATE STOPPED: {stopped}")
    path = out / "results.jsonl"
    if path.is_file():
        text, _ = summarize_stale(g.load_gate_lines(path), baseline_lines())
        print("\n" + text)
    return 1 if stopped else 0


def self_test() -> int:
    """Check the summary and the arm helpers offline.

    Returns
    -------
    int
        0 when every assertion held.
    """

    def line(
        case: str, repeat: int, hidden: bool, stale: int, changed: int, **kinds: int
    ) -> dict:
        metrics = {"card_stale": stale, "card_changed_since": changed}
        metrics.update({f"card_{k}": v for k, v in kinds.items()})
        return {
            "case": case,
            "repeat": repeat,
            "attempt": 1,
            "gate": {"fcc": "off"},
            "metrics": metrics,
            "checks": [{"name": "hidden test x", "ok": hidden}],
        }

    base = [
        {
            "case": c,
            "repeat": 1,
            "attempt": 1,
            "gate": {"fcc": "on"},
            "metrics": {},
            "checks": [{"name": "hidden test x", "ok": True}],
        }
        for c in ("PB2-1", "PB2-2", "PB2-3")
    ]
    lines = [
        line("PB2-1", 1, True, 1, 1, full=1),
        line("PB2-2", 1, False, 0, 0, generating=1),
        line("PB2-3", 1, True, 1, 1),
    ]
    assert [is_valid(x) for x in lines] == [True, False, True]
    text, verdict = summarize_stale(lines, base)
    assert verdict == "PASS" and "INVALID PB2-2 repeat 1: got generating 1" in text, (
        text
    )
    bad = [line("PB2-1", 1, False, 1, 1), line("PB2-3", 1, False, 1, 1)]
    assert summarize_stale(bad, base)[1] == "FAIL"
    assert summarize_stale([], base)[1] == "NO VERDICT"
    for case_id in g.MAIN_CASES:
        assert WARM_TARGETS[case_id] and case_id in g.COLD_TARGETS
    plan = g.build_plan(3, arms=("off",), control=())
    assert len(plan) == 18 and all(r.fcc == "off" for r in plan)
    print("self-test (stale): ok")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Parse the command line and run the stale mode.

    Returns
    -------
    int
        0 on success, 1 when a guard fails (dry run) or the mode stopped early, 2 on a refusal.
    """
    parser = argparse.ArgumentParser(description="The plan 81 gate, stale-card mode.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument(
        "--probe",
        metavar="CASE",
        help="Warm one case and read it once (small paid step, no agent).",
    )
    mode.add_argument("--run", action="store_true", help="Start the agents (paid).")
    mode.add_argument("--summary", action="store_true")
    mode.add_argument("--self-test", action="store_true")
    parser.add_argument("--max-total-usd", type=float)
    parser.add_argument("--ledger", type=Path, default=STALE_DIR / "spend.jsonl")
    parser.add_argument("--out", type=Path, default=STALE_DIR)
    parser.add_argument("--repeat", type=int, default=g.REPEATS)
    parser.add_argument("--model", default="opus")
    parser.add_argument("--assets", type=Path, default=rig.DEFAULT_ASSETS)
    parser.add_argument("--repo", type=Path, default=rig.default_repo())
    args = parser.parse_args(argv)
    if args.self_test:
        return self_test()
    args.out = args.out.expanduser()
    if args.summary:
        path = args.out / "results.jsonl"
        if not path.is_file():
            print(f"no {path}")
            return 1
        print(summarize_stale(g.load_gate_lines(path), baseline_lines())[0])
        return 0
    args.assets = args.assets.resolve()
    args.repo = args.repo.expanduser().resolve()
    args.ledger = args.ledger.expanduser()
    plan = g.build_plan(args.repeat, arms=("off",), control=())
    case_ids = list(dict.fromkeys(r.case_id for r in plan))
    if args.probe:
        if args.probe not in WARM_TARGETS:
            parser.error(f"--probe takes one of {', '.join(WARM_TARGETS)}")
        case_ids = [args.probe]
    print(
        f"Plan 81 gate, stale mode, eval portal port {rig.EVAL_PORT}, state folder {rig.EVAL_STATE}"
    )
    print(
        f"Run plan: {len(plan)} agent runs, force_full_cards off, core arm, no retries"
    )
    for number, item in enumerate(plan, 1):
        print(f"  {number:>2}. {item.case_id} repeat {item.repeat}")
    print("\nWarm targets (force_full_cards on, intent edit, clean main), per case")
    for cid in case_ids:
        target = g.COLD_TARGETS[cid]
        print(
            f"  {cid}: {WARM_TARGETS[cid]}; then per run: wait quiet {QUIET_S} s, "
            f"delete {target.path}'s rows and put the warm copy back, tag line "
            f"{target.anchor!r}, one commit, one quick scan; rows kept"
        )
    guards = g.evaluate_guards(args, case_ids)
    guards_ok = g.print_guards(guards)
    if args.dry_run:
        print(
            "\ndry run: no agent started, no config changed, no row deleted, no commit made"
        )
        return 0 if guards_ok else 1
    if not guards_ok:
        print("\nrefused: no agent was started and nothing was changed")
        return 2
    if args.probe:
        return probe(args, args.probe)
    return run_stale(args, plan)


if __name__ == "__main__":
    sys.exit(main())
