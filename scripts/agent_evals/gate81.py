"""The eval gate of plan 81 section 8: the fast card path against today's behaviour.

Two arms of the same cases, switched through the portal's project config:

* ``on``: ``[rationale].force_full_cards = true``, today's behaviour (every miss
  waits for the full card);
* ``off``: the key removed, the new behaviour (a bounded wait, then a
  ``generating`` / ``not_generated`` answer, or a stale card at once).

Cases: ``PB2-1`` to ``PB2-3`` (``why-bench``) and ``DP-1`` to ``DP-3``
(``why-bench-deep``), 3 repeats per arm, and ``NB-1`` to ``NB-3``
(``ui-bench``) once per arm as a control. Every run starts cold: see
:func:`cold_start`. A new recording check, ``record_card_status``, counts the
card answers of each run; an ``off`` run with no fallback answer is INVALID
(it never reached the code that changed). The pass rule: the hidden-test
passes of the ``off`` arm are at least the ``on`` arm's minus 1, over valid
runs only.

This module makes **no model call itself**; ``--run`` starts the agents
(``claude -p``, on the owner's login, through ``run.py``) and is refused
unless every spend guard holds (:func:`evaluate_guards`). Without ``--run`` it
prints the plan and the guards and changes nothing.

Usage
-----
From the repository root, with ``WHYGRAPH_EVAL_PORT`` and ``WHYGRAPH_EVAL_STATE``
naming an isolated eval portal (see ``README.md``, "Plan 81 gate")::

    uv run python scripts/agent_evals/gate81.py --dry-run
    uv run python scripts/agent_evals/gate81.py --run --max-total-usd 75
    uv run python scripts/agent_evals/gate81.py --summary
    uv run python scripts/agent_evals/gate81.py --self-test

``--summary`` and ``--self-test`` call no model and no portal.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import run as rig
from cases import CASES, Case, Workspace, _marker, _ws_git, validate
from checks import CARD_KINDS, classify_card_answer, record_card_status

ROOT = rig.ROOT
GATE_DIR = ROOT / "scripts" / "agent_evals" / "results" / "81"
GATE_ARM = "core"
"""The rig arm of every gate run: the agent needs the WhyGraph tools."""
MAIN_CASES = ("PB2-1", "PB2-2", "PB2-3", "DP-1", "DP-2", "DP-3")
CONTROL_CASES = ("NB-1", "NB-2", "NB-3")
REPEATS = 3
TOTAL_CAP_USD = 15.0
"""The most the budgets of the gated projects may add up to (plan 81 section 8)."""
SHARED_PORTS = frozenset({"8765", "8777", "8778"})
"""8765 is the owner's own portal, 8777 and 8778 the shared dev portals."""
SHARED_STATE = "whygraph-dev"
TAG = "  # reviewed"
"""What the cold start appends to one target line (a no-op change in Python)."""
SCAN_WAIT_S = 300
"""How long the cold start waits for its quick scan."""


class GateError(RuntimeError):
    """A gate step failed; the message never holds a response body."""


@dataclass(frozen=True)
class ColdTarget:
    """Where a case's cold start edits: a file and the one line to tag.

    Attributes
    ----------
    path : str
        The target file, relative to the repository.
    anchor : str
        A regular expression that matches exactly one line of the file: the
        target line (inside the function the task changes).
    """

    path: str
    anchor: str


_S1 = ColdTarget("client.py", r"^\s+attempt \+= 1$")
_S2 = ColdTarget("export.py", r"^\s+if key is None:$")
_S3 = ColdTarget("price.py", r"^\s+return Decimal\(value\)\.quantize")
COLD_TARGETS: dict[str, ColdTarget] = {
    "PB2-1": _S1,
    "PB2-2": _S2,
    "PB2-3": _S3,
    "DP-1": _S1,
    "DP-2": _S2,
    "DP-3": _S3,
    "NB-1": ColdTarget("app/models.py", r"^def clean\("),
    "NB-2": ColdTarget("app/store.py", r"^\s+def delete\(self, project_id\):"),
    "NB-3": ColdTarget("app/api.py", r"^\s+def request\("),
}


@dataclass(frozen=True)
class GateRun:
    """One planned run: a case in one arm and repeat."""

    repeat: int
    fcc: str
    case_id: str

    @property
    def label(self) -> str:
        """Return ``<case> force_full_cards=<on|off> repeat <n>``."""
        return f"{self.case_id} force_full_cards={self.fcc} repeat {self.repeat}"


def build_plan(
    repeats: int = REPEATS,
    main: tuple[str, ...] = MAIN_CASES,
    control: tuple[str, ...] = CONTROL_CASES,
    arms: tuple[str, ...] = ("on", "off"),
) -> list[GateRun]:
    """Return the runs in order: per repeat, one arm after the other.

    The arm order flips every repeat (on-off, off-on, on-off), so a drift in
    the portal or the provider does not fall on one arm. The control cases run
    in the first repeat only, once per arm.

    Parameters
    ----------
    repeats : int
        Repeats of each main case per arm.
    main : tuple of str
        The main case ids.
    control : tuple of str
        The control case ids, run once per arm.
    arms : tuple of str
        The arms to run, ``on`` and / or ``off``.

    Returns
    -------
    list of GateRun
        The plan.
    """
    plan = []
    for repeat in range(1, repeats + 1):
        for fcc in ("on", "off") if repeat % 2 else ("off", "on"):
            if fcc not in arms:
                continue
            ids = main + (control if repeat == 1 else ())
            plan.extend(GateRun(repeat, fcc, case_id) for case_id in ids)
    return plan


# ---------------------------------------------------------------------------
# The portal: one small HTTP helper, the config switch, the budgets.
# ---------------------------------------------------------------------------


def api(
    port: str, method: str, route: str, body: dict | None = None, timeout: int = 20
) -> Any:
    """Call ``http://127.0.0.1:<port><route>`` and return the parsed JSON answer.

    Parameters
    ----------
    port : str
        The eval portal's port.
    method : str
        ``GET``, ``PUT`` or ``POST``.
    route : str
        The path, starting with ``/api/``.
    body : dict or None
        A JSON body.
    timeout : int
        Seconds.

    Returns
    -------
    object
        The parsed JSON body, ``{}`` for an empty one.

    Raises
    ------
    GateError
        On a transport error or a non-2xx answer (the message names the
        status, never the body).
    """
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{route}",
        data=None if body is None else json.dumps(body).encode(),
        method=method,
        headers={"Content-Type": "application/json", "X-WhyGraph-Client": "1"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raise GateError(f"{method} {route}: HTTP {exc.code}") from exc
    except (OSError, ValueError) as exc:
        raise GateError(f"{method} {route}: {type(exc).__name__}") from exc


def force_full_cards_of(layer: dict) -> bool:
    """Return the ``[rationale].force_full_cards`` of a config layer (unset is false)."""
    rationale = layer.get("rationale")
    return isinstance(rationale, dict) and rationale.get("force_full_cards") is True


def layer_with(layer: dict, on: bool) -> dict:
    """Return a copy of ``layer`` with ``force_full_cards`` on, or removed (the default).

    Removing the key, not writing ``false``, is what the Settings checkbox
    does, so the ``off`` arm is exactly an unchecked box.
    """
    out = json.loads(json.dumps(layer))
    rationale = dict(out.get("rationale") or {})
    if on:
        rationale["force_full_cards"] = True
    else:
        rationale.pop("force_full_cards", None)
    if rationale:
        out["rationale"] = rationale
    else:
        out.pop("rationale", None)
    return out


class ArmSwitch:
    """Sets a project's ``force_full_cards`` through its config layer, and restores it.

    ``PUT /api/projects/<slug>/config`` replaces the whole project layer, so
    each switch reads the layer first and changes only that one key. The value
    each project had is kept and put back by :meth:`restore`.
    """

    def __init__(self, port: str) -> None:
        self.port = port
        self.original: dict[str, bool] = {}
        self.current: dict[str, bool] = {}

    def _layer(self, slug: str) -> dict:
        body = api(self.port, "GET", f"/api/projects/{slug}/config")
        layer = body.get("config") if isinstance(body, dict) else None
        if not isinstance(layer, dict):
            raise GateError(f"GET config of {slug}: no config layer in the answer")
        return layer

    def set(self, slug: str, on: bool) -> None:
        """Make ``force_full_cards`` of ``slug`` ``on``, and read it back.

        Raises
        ------
        GateError
            When the portal refuses the key (a portal that does not run the
            branch's code answers ``422``) or does not hold it afterwards.
        """
        layer = self._layer(slug)
        self.original.setdefault(slug, force_full_cards_of(layer))
        if self.current.get(slug) == on and force_full_cards_of(layer) == on:
            return
        api(
            self.port,
            "PUT",
            f"/api/projects/{slug}/config",
            {"config": layer_with(layer, on)},
        )
        if force_full_cards_of(self._layer(slug)) != on:
            raise GateError(f"{slug}: force_full_cards is not {on} after the PUT")
        self.current[slug] = on

    def restore(self) -> list[str]:
        """Put every project back to the value it had; return what failed."""
        failed = []
        for slug, value in self.original.items():
            try:
                self.set(slug, value)
            except GateError as exc:
                failed.append(f"{slug}: {exc}")
        return failed


def read_budgets(port: str, slugs: list[str]) -> dict[str, dict[str, Any]]:
    """Return each slug's project budget from ``GET /api/budgets``.

    Returns
    -------
    dict
        ``slug -> {"cap", "hard_stop", "spent"}`` for the slugs that have a
        project budget; the others are absent.
    """
    body = api(port, "GET", "/api/budgets")
    out: dict[str, dict[str, Any]] = {}
    for entry in (body.get("projects") if isinstance(body, dict) else None) or []:
        slug = entry.get("slug")
        if slug in slugs:
            out[slug] = {
                "cap": _number(entry.get("monthly_usd")),
                "hard_stop": entry.get("hard_stop") is True,
                "spent": _number(entry.get("spent_usd")) or 0.0,
            }
    return out


def _number(value: Any) -> float | None:
    """Return ``value`` as a float, or ``None`` when it is not a number."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        return float(value)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# The spend guards.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Guard:
    """One spend guard's result: a name, whether it holds, and a plain reason."""

    name: str
    ok: bool
    detail: str


def evaluate_budgets(
    budgets: dict[str, dict[str, Any]],
    slugs: list[str],
    total_cap: float = TOTAL_CAP_USD,
) -> Guard:
    """Judge the project budgets: each slug has a hard-stop budget, and the caps add up to at most ``total_cap``.

    Parameters
    ----------
    budgets : dict
        The answer of :func:`read_budgets`.
    slugs : list of str
        The gated projects.
    total_cap : float
        The most the caps may add up to.

    Returns
    -------
    Guard
        ``ok`` only when every slug has a hard-stop project budget and the sum
        of the caps is at most ``total_cap``.
    """
    problems = []
    total = 0.0
    parts = []
    for slug in slugs:
        budget = budgets.get(slug)
        if budget is None or budget["cap"] is None:
            problems.append(f"{slug} has no project budget")
            continue
        parts.append(f"{slug} ${budget['cap']:.2f} (spent ${budget['spent']:.2f})")
        total += budget["cap"]
        if not budget["hard_stop"]:
            problems.append(f"{slug}'s budget is not a hard stop")
        if budget["spent"] >= budget["cap"]:
            problems.append(f"{slug}'s budget is already spent")
    if total > total_cap + 1e-9:
        problems.append(f"the caps add up to ${total:.2f}, above ${total_cap:.2f}")
    detail = ", ".join(parts) + f"; total ${total:.2f} of ${total_cap:.2f}"
    return Guard(
        "project budgets",
        not problems,
        "; ".join(problems) + f" [{detail}]" if problems else detail,
    )


def evaluate_environment(env: dict[str, str]) -> Guard:
    """Judge the environment: an explicit eval port and state folder, none shared.

    The port must be set in ``WHYGRAPH_EVAL_PORT`` (the rig's default of 8777
    is the shared dev portal) and not be 8765 (the owner's own portal), 8777
    or 8778 (the shared dev portals); the state folder must be set in
    ``WHYGRAPH_EVAL_STATE`` and not be ``whygraph-dev``, so Initialize on the
    bench repos never touches the dev portal's copies; ``WHYGRAPH_PORT``, if
    set, must be the eval port, or the agents' ``.mcp.json`` would reach
    another portal.
    """
    port = env.get("WHYGRAPH_EVAL_PORT", "")
    state = env.get("WHYGRAPH_EVAL_STATE", "")
    problems = []
    if not port.isdigit():
        problems.append("WHYGRAPH_EVAL_PORT is not set to a port number")
    elif port in SHARED_PORTS:
        problems.append(
            f"WHYGRAPH_EVAL_PORT={port} is the owner's or a shared dev portal"
        )
    if not state or state == SHARED_STATE:
        problems.append(
            f"WHYGRAPH_EVAL_STATE must name a folder other than {SHARED_STATE}"
        )
    own = env.get("WHYGRAPH_PORT")
    if own and own != port:
        problems.append(f"WHYGRAPH_PORT={own} would point the agents at another portal")
    return Guard(
        "isolated eval portal",
        not problems,
        "; ".join(problems) or f"port {port}, state folder {state}",
    )


def marker_values(repo: Path) -> dict[str, str]:
    """Read ``slug`` and ``port`` of a repo's ``.whygraph/portal.env`` (read only)."""
    try:
        text = (repo / ".whygraph" / "portal.env").read_text(encoding="utf-8")
    except OSError:
        return {}
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


def gated_repos(case_ids: list[str], repo: Path) -> dict[str, tuple[Path, list[str]]]:
    """Group the selected cases by their scratch repo.

    Returns
    -------
    dict
        ``repo name -> (repo directory, case ids)``.
    """
    out: dict[str, tuple[Path, list[str]]] = {}
    by_id = {case.id: case for case in CASES}
    for case_id in case_ids:
        directory = rig.case_repo(by_id[case_id], repo)
        out.setdefault(directory.name, (directory, []))[1].append(case_id)
    return out


def evaluate_guards(
    args: argparse.Namespace, case_ids: list[str], env: dict[str, str] | None = None
) -> list[Guard]:
    """Run every spend guard and return one result each; a guard that cannot be checked fails.

    The guards are (a) an isolated eval portal, (b) a hard-stop project budget
    on each gated project with the caps adding up to at most $15, (c) a
    ``--max-total-usd``, plus the portal answering, each repo being ready
    (clean, marker on the eval port) and every project known to the portal.
    Nothing is written.

    Parameters
    ----------
    args : argparse.Namespace
        The parsed command line (``repo``, ``max_total_usd``).
    case_ids : list of str
        The cases of the plan.
    env : dict or None
        The environment, ``os.environ`` by default.

    Returns
    -------
    list of Guard
        The results, in a fixed order.
    """
    env = dict(os.environ) if env is None else env
    guards = [evaluate_environment(env)]
    cap = args.max_total_usd
    guards.append(
        Guard(
            "--max-total-usd",
            cap is not None and cap > 0,
            f"${cap:.2f} (API-equivalent ceiling for the agents' runs)"
            if cap
            else "not given",
        )
    )
    port = rig.EVAL_PORT
    repos = gated_repos(case_ids, args.repo)
    slugs: list[str] = []
    problems = []
    for name, (directory, ids) in repos.items():
        marker = marker_values(directory)
        slug = marker.get("slug") or name
        slugs.append(slug)
        if marker.get("port") != port:
            problems.append(
                f"{name}: .whygraph/portal.env names port "
                f"{marker.get('port') or 'nothing'}, not {port}"
            )
        by_id = {case.id: case for case in CASES}
        reason = rig.portal_skip_reason(by_id[ids[0]], args.repo)
        if reason:
            problems.append(f"{name}: {reason}")
    missing = [
        name
        for name, (directory, _) in repos.items()
        if not (directory / ".codegraph" / "codegraph.db").is_file()
    ]
    guards.append(
        Guard(
            "codegraph index",
            not missing,
            "every gated repo has .codegraph/codegraph.db"
            if not missing
            else "no .codegraph/codegraph.db in "
            + ", ".join(missing)
            + " (a qualified_name card call answers not_indexed; run a full scan on a "
            "portal that has codegraph on its PATH)",
        )
    )
    guards.append(
        Guard(
            "bench repos and portal",
            not problems,
            "; ".join(problems)
            or ", ".join(
                f"{n} -> {marker_values(d).get('slug')}" for n, (d, _) in repos.items()
            ),
        )
    )
    try:
        for slug in slugs:
            api(port, "GET", f"/api/projects/{slug}/config")
        budgets = read_budgets(port, slugs)
        guards.append(evaluate_budgets(budgets, slugs))
    except GateError as exc:
        guards.append(
            Guard(
                "project budgets",
                False,
                f"not checked, the eval portal on port {port} did not answer for "
                f"every project: {exc}",
            )
        )
    return guards


# ---------------------------------------------------------------------------
# The cold start.
# ---------------------------------------------------------------------------


def eval_data_dir() -> Path:
    """Return the eval portal's data directory.

    ``WHYGRAPH_EVAL_DATA`` when set, otherwise ``<state home>/<EVAL_STATE>/local/data``
    (what ``make dev-local DEV=<state home>/<EVAL_STATE>`` uses).
    """
    if os.environ.get("WHYGRAPH_EVAL_DATA"):
        return Path(os.environ["WHYGRAPH_EVAL_DATA"]).expanduser()
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state) / rig.EVAL_STATE / "local" / "data"


def project_db(slug: str) -> Path:
    """Return a project's ``whygraph.db`` in the eval portal's data directory."""
    return eval_data_dir() / "projects" / "local" / slug / "whygraph.db"


def count_cache_rows(slug: str, paths: list[str]) -> int | None:
    """Count the ``rationale_cache`` rows of ``paths``, read only; ``None`` when the DB is missing."""
    db = project_db(slug)
    if not db.is_file():
        return None
    marks = ",".join("?" for _ in paths)
    with sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10) as conn:
        return int(
            conn.execute(
                f"SELECT count(*) FROM rationale_cache WHERE path IN ({marks})", paths
            ).fetchone()[0]
        )


def delete_cache_rows(slug: str, paths: list[str]) -> int:
    """Delete every ``rationale_cache`` row of ``paths`` from the project's WhyGraph DB.

    This is the only direct write to a portal database the gate makes. It
    touches one table of one project's DB, for the target files only, and
    waits up to 30 s for the portal's lock (the DB is in WAL mode).

    Returns
    -------
    int
        The number of rows deleted.

    Raises
    ------
    GateError
        When the DB or the table is missing.
    """
    db = project_db(slug)
    if not db.is_file():
        raise GateError(f"no project database at {db}")
    marks = ",".join("?" for _ in paths)
    try:
        with sqlite3.connect(db, timeout=30) as conn:
            cursor = conn.execute(
                f"DELETE FROM rationale_cache WHERE path IN ({marks})", paths
            )
            return cursor.rowcount
    except sqlite3.Error as exc:
        raise GateError(f"deleting cache rows in {db}: {type(exc).__name__}") from exc


def find_target_line(text: str, anchor: str) -> int:
    """Return the 0-based index of the one line of ``text`` that matches ``anchor``.

    Raises
    ------
    GateError
        When no line, or more than one line, matches.
    """
    hits = [i for i, line in enumerate(text.splitlines()) if re.search(anchor, line)]
    if len(hits) != 1:
        raise GateError(f"{len(hits)} line(s) match {anchor!r}, expected exactly 1")
    return hits[0]


def scan_and_wait(port: str, slug: str) -> None:
    """Queue a quick scan (``hook`` trigger: git history, no LLM) and wait for it to end.

    Raises
    ------
    GateError
        When the scan does not end ``ok`` within :data:`SCAN_WAIT_S`.
    """
    queued = api(port, "POST", f"/api/projects/{slug}/scans", {"trigger": "hook"})
    run_id = queued.get("run_id") if isinstance(queued, dict) else None
    if not isinstance(run_id, int):
        raise GateError("the scan answer holds no run id")
    deadline = time.monotonic() + SCAN_WAIT_S
    while time.monotonic() < deadline:
        status = api(port, "GET", f"/api/projects/{slug}/scans/{run_id}").get("status")
        if status == "ok":
            return
        if status in ("failed", "interrupted", "cancelled"):
            raise GateError(f"the quick scan {run_id} ended {status}")
        time.sleep(1.0)
    raise GateError(f"the quick scan {run_id} did not end in {SCAN_WAIT_S} s")


COLD_LOG: dict[str, dict[str, Any]] = {}
"""What each case's last cold start did, for ``results.jsonl``."""


def cold_start(ws: Workspace, case_id: str) -> dict[str, Any]:
    """Make a run start cold (plan 81 section 8), after the arm is installed.

    In order: (1) tag the target line with ``# reviewed`` and commit it on
    ``eval-tmp``, one commit that no description exists for; (2) queue a quick
    scan and wait, so the portal's DB knows that commit (a hook scan never
    describes; the git hooks are off in the rig's git); (3) delete the
    project's ``rationale_cache`` rows of the target file. The deletion comes
    last, so a card a background job of the run before stored meanwhile goes
    too. The descriptions of older commits stay, and the setup does not
    touch another table.

    Parameters
    ----------
    ws : Workspace
        The case's workspace; its marker names the project and the eval port.
    case_id : str
        A key of :data:`COLD_TARGETS`.

    Returns
    -------
    dict
        ``{"commit", "path", "deleted"}``, also stored in :data:`COLD_LOG`.

    Raises
    ------
    GateError
        When the target line is not found or a step fails.
    RuntimeError
        From the rig's marker guard (not a scratch repo, or the wrong port).
    """
    slug, port = _marker(ws)
    target = COLD_TARGETS[case_id]
    path = ws.dir / target.path
    text = path.read_text(encoding="utf-8")
    index = find_target_line(text, target.anchor)
    lines = text.splitlines(keepends=True)
    lines[index] = lines[index].rstrip("\n") + TAG + "\n"
    path.write_text("".join(lines), encoding="utf-8")
    _ws_git(ws, "add", "--", target.path)
    _ws_git(ws, "commit", "-q", "-m", f"chore: mark a reviewed line in {target.path}")
    sha = _ws_git(ws, "rev-parse", "HEAD").strip()
    scan_and_wait(port, slug)
    deleted = delete_cache_rows(slug, [target.path])
    info = {"commit": sha[:12], "path": target.path, "deleted": deleted}
    COLD_LOG[case_id] = info
    print(
        f"    cold start {case_id}: commit {info['commit']} on {target.path}, "
        f"{deleted} rationale_cache row(s) deleted"
    )
    return info


def gate_case(case: Case) -> Case:
    """Return ``case`` with the cold start after its own setup, and ``record_card_status``.

    The original case, its checks and its ledger lines are untouched; the
    gate only runs this copy. No retry: every run counts.
    """
    inner = case.setup

    def setup(ws: Workspace) -> None:
        if inner:
            inner(ws)
        cold_start(ws, case.id)

    return dataclasses.replace(
        case,
        setup=setup,
        checks=(*case.checks, record_card_status()),
        retry=False,
        arms=(GATE_ARM,),
    )


# ---------------------------------------------------------------------------
# The summary.
# ---------------------------------------------------------------------------


def _hidden_ok(line: dict) -> bool:
    """Return whether the run's hidden test passed."""
    for check in line.get("checks", []):
        if str(check.get("name", "")).startswith("hidden test"):
            return bool(check.get("ok"))
    return False


def _fallbacks(line: dict) -> int:
    """Return the run's count of fallback answers (generating, not generated, stale)."""
    metrics = line.get("metrics") or {}
    return int(metrics.get("card_fallback") or 0)


def load_gate_lines(path: Path) -> list[dict]:
    """Return the first-attempt lines of ``results.jsonl`` that the gate wrote."""
    lines = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        if not raw.strip():
            continue
        try:
            line = json.loads(raw)
        except json.JSONDecodeError:
            continue
        gate = line.get("gate")
        if isinstance(gate, dict) and gate.get("fcc") in ("on", "off"):
            if line.get("attempt") == 1:
                lines.append(line)
    return lines


def is_invalid(line: dict) -> bool:
    """Return whether a run is INVALID for the gate: an ``off`` run with no fallback answer."""
    return (
        line["gate"]["fcc"] == "off" and not line.get("error") and _fallbacks(line) == 0
    )


def summarize(lines: list[dict]) -> tuple[str, str]:
    """Print the summary text and return it with the verdict.

    The table lists, per arm and group (main cases, control cases): the runs,
    the errors, the invalid runs, the hidden-test passes, the card-status
    counts and the mean card wait. The verdict covers the main cases only:
    the ``off`` arm's passes over its valid runs against the ``on`` arm's
    passes over the same ``(case, repeat)`` pairs; it is ``PASS`` when the
    first is at least the second minus 1.

    Parameters
    ----------
    lines : list of dict
        The output of :func:`load_gate_lines`.

    Returns
    -------
    tuple of (str, str)
        The text to print and the verdict (``PASS``, ``FAIL`` or ``NO VERDICT``).
    """
    out: list[str] = []
    main_ids = set(MAIN_CASES)

    def group(fcc: str, ids: set[str]) -> list[dict]:
        return [ln for ln in lines if ln["gate"]["fcc"] == fcc and ln["case"] in ids]

    out.append(
        "| Group | force_full_cards | Runs | Errors | Invalid | Hidden passes | "
        + " | ".join(CARD_KINDS)
        + " | Runs with a fallback | Mean card wait s |"
    )
    out.append("|" + "---|" * (8 + len(CARD_KINDS)))
    for label, ids in (("main", main_ids), ("control", set(CONTROL_CASES))):
        for fcc in ("on", "off"):
            rows = group(fcc, ids)
            ok_rows = [r for r in rows if not r.get("error")]
            sums = [
                sum(
                    int((r.get("metrics") or {}).get(f"card_{k}") or 0) for r in ok_rows
                )
                for k in CARD_KINDS
            ]
            waits = [(r.get("metrics") or {}).get("card_wait_s") or 0 for r in ok_rows]
            out.append(
                f"| {label} | {fcc} | {len(rows)} | {len(rows) - len(ok_rows)} | "
                f"{sum(is_invalid(r) for r in rows)} | {sum(_hidden_ok(r) for r in ok_rows)} | "
                + " | ".join(str(s) for s in sums)
                + f" | {sum(_fallbacks(r) > 0 for r in ok_rows)} | "
                + f"{(sum(waits) / len(waits)) if waits else 0:.1f} |"
            )
    out.append("")
    out.append(
        "Path-offer follow-ups (NB control runs that ended their first turn with no change): "
        + "; ".join(
            f"{fcc} {sum(int((r.get('metrics') or {}).get('path_offer_followup') or 0) for r in group(fcc, set(CONTROL_CASES)))} "
            f"of {len(group(fcc, set(CONTROL_CASES)))}"
            for fcc in ("on", "off")
        )
    )
    out.append(
        "Per case and arm (hidden passes of runs): "
        + "; ".join(
            f"{case} {fcc} {sum(_hidden_ok(r) for r in rows)}/{len(rows)}"
            for case in sorted({ln["case"] for ln in lines})
            for fcc in ("on", "off")
            if (
                rows := [
                    ln
                    for ln in lines
                    if ln["case"] == case
                    and ln["gate"]["fcc"] == fcc
                    and not ln.get("error")
                ]
            )
        )
    )
    invalid = [ln for ln in lines if is_invalid(ln)]
    out.append("")
    out.append(
        "INVALID runs (force_full_cards off, no fallback answer): "
        + (
            ", ".join(f"{ln['case']} repeat {ln['repeat']}" for ln in invalid)
            if invalid
            else "none"
        )
    )
    failed = [
        f"{ln['case']} {ln['gate']['fcc']} repeat {ln['repeat']}: {ln['error']}"
        for ln in lines
        if ln.get("error")
    ]
    out.append("Runs with an error: " + ("; ".join(failed) if failed else "none"))

    off_valid = [
        r for r in group("off", main_ids) if not r.get("error") and not is_invalid(r)
    ]
    keys = {(r["case"], r["repeat"]) for r in off_valid}
    on_matched = [
        r
        for r in group("on", main_ids)
        if not r.get("error") and (r["case"], r["repeat"]) in keys
    ]
    on_all = [r for r in group("on", main_ids) if not r.get("error")]
    off_pass = sum(_hidden_ok(r) for r in off_valid)
    on_pass = sum(_hidden_ok(r) for r in on_matched)
    out.append("")
    out.append(
        f"Main cases, valid runs: off {off_pass} of {len(off_valid)}; "
        f"on {on_pass} of {len(on_matched)} over the same (case, repeat) pairs "
        f"({sum(_hidden_ok(r) for r in on_all)} of {len(on_all)} over all its runs)."
    )
    if not off_valid or not on_matched:
        verdict = "NO VERDICT"
        out.append("Verdict: NO VERDICT (an arm has no valid run).")
    else:
        verdict = "PASS" if off_pass >= on_pass - 1 else "FAIL"
        out.append(
            f"Verdict: {verdict} (rule: off passes {off_pass} >= on passes {on_pass} - 1 = {on_pass - 1})."
        )
    return "\n".join(out), verdict


# ---------------------------------------------------------------------------
# Dry run, live run, self-test.
# ---------------------------------------------------------------------------


def print_guards(guards: list[Guard]) -> bool:
    """Print each guard and return whether all of them hold."""
    print("\nSpend guards")
    for guard in guards:
        print(f"  [{'ok  ' if guard.ok else 'FAIL'}] {guard.name}: {guard.detail}")
    ok = all(g.ok for g in guards)
    print(
        "  -> all guards hold"
        if ok
        else "  -> the gate would REFUSE to start: "
        + ", ".join(g.name for g in guards if not g.ok)
    )
    return ok


def print_plan(plan: list[GateRun], repo: Path) -> None:
    """Print the runs, the arms and what each cold start would do (read only)."""
    by_id = {case.id: case for case in CASES}
    print(f"Run plan: {len(plan)} agent runs on the {GATE_ARM} arm, no retries")
    for number, item in enumerate(plan, 1):
        case = by_id[item.case_id]
        print(f"  {number:>2}. {item.label} ({case.repo}, budget ${case.budget:.2f})")
    print("\nArms (set through PUT /api/projects/<slug>/config of the project layer)")
    print("  on : rationale.force_full_cards = true   (today's behaviour)")
    print("  off: the key removed                     (the new behaviour)")
    print("\nCold start of each case (nothing is changed now)")
    for case_id in dict.fromkeys(item.case_id for item in plan):
        case = by_id[case_id]
        target = COLD_TARGETS[case_id]
        directory = rig.case_repo(case, repo)
        slug = marker_values(directory).get("slug") or directory.name
        try:
            source = (directory / target.path).read_text(encoding="utf-8")
            line = find_target_line(source, target.anchor)
            where = f"line {line + 1} of {target.path} gets {TAG.strip()!r}"
        except (OSError, GateError) as exc:
            where = f"target line NOT FOUND ({type(exc).__name__}: {exc})"
        rows = count_cache_rows(slug, [target.path])
        rows_text = (
            f"no project database at {project_db(slug)}"
            if rows is None
            else f"{rows} row(s) now in {project_db(slug)}"
        )
        print(
            f"  {case_id}: {where}; one commit on eval-tmp; one quick scan "
            f"(trigger hook, no LLM); DELETE FROM rationale_cache WHERE path = "
            f"{target.path!r} ({rows_text})"
        )
    print(
        f"\nRuns: {len(plan)}; ledger default {GATE_DIR / 'spend.jsonl'}; "
        f"results {GATE_DIR / 'results.jsonl'}"
    )


def spent_out(port: str, slugs: list[str]) -> str | None:
    """Return why the gate must stop (a project's budget is spent), or ``None``."""
    budgets = read_budgets(port, slugs)
    for slug in slugs:
        budget = budgets.get(slug)
        if budget is None or budget["cap"] is None:
            return f"{slug} has no project budget any more"
        if budget["spent"] >= budget["cap"]:
            return (
                f"the budget of {slug} is spent "
                f"(${budget['spent']:.2f} of ${budget['cap']:.2f})"
            )
    return None


def run_gate(args: argparse.Namespace, plan: list[GateRun]) -> int:
    """Run the plan live. Starts agents; call only after the guards held.

    Returns
    -------
    int
        0 when every run finished, 1 when the gate stopped early.
    """
    by_id = {case.id: case for case in CASES}
    cases = {
        cid: gate_case(by_id[cid]) for cid in dict.fromkeys(r.case_id for r in plan)
    }
    port = rig.EVAL_PORT
    rig.RUN_ENV["WHYGRAPH_PORT"] = port
    repos = gated_repos(list(cases), args.repo)
    slugs = [marker_values(d).get("slug") or n for n, (d, _) in repos.items()]
    slug_of = {
        cid: marker_values(rig.case_repo(cases[cid], args.repo)).get("slug")
        or rig.case_repo(cases[cid], args.repo).name
        for cid in cases
    }
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    raw = Path(tempfile.mkdtemp(prefix="agent-eval-raw-")).resolve()
    print(f"results directory: {out}\nraw output (not committed): {raw}")
    switch = ArmSwitch(port)
    run_args = argparse.Namespace(
        repo=args.repo,
        assets=args.assets,
        arm=GATE_ARM,
        ledger=args.ledger,
        max_total_usd=args.max_total_usd,
        model=args.model,
        deny_tools=(),
        stage=rig.LATEST_STAGE,
        current_repeat=1,
        raw_tag="",
    )
    stopped = ""
    setup_errors = 0
    done = 0
    try:
        for number, item in enumerate(plan, 1):
            stopped = spent_out(port, slugs) or ""
            if stopped:
                break
            switch.set(slug_of[item.case_id], item.fcc == "on")
            case = cases[item.case_id]
            run_args.current_repeat = item.repeat
            run_args.raw_tag = f"-fcc-{item.fcc}"
            print(f"\n[{number}/{len(plan)}] {item.label}")
            attempt = rig.run_attempt(case, 1, run_args, raw)
            rig._print_attempt(case.id, attempt, case.name)
            rig._results_append(
                out / "results.jsonl",
                item.repeat,
                [attempt],
                [case],
                GATE_ARM,
                args.model,
                run_args.stage,
                (),
                extra={
                    "gate": {
                        "plan": 81,
                        "fcc": item.fcc,
                        "cold": COLD_LOG.get(case.id),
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
                stopped = "two setup failures in a row (the cold start does not work)"
                break
    except GateError as exc:
        stopped = f"stopped: {exc}"
    finally:
        failed = switch.restore()
        for message in failed:
            print(f"WARNING: could not restore force_full_cards: {message}")
        for repo_dir, _ in repos.values():
            rig._cleanup_portal_plans(repo_dir)
    print(f"\n{done} of {len(plan)} runs finished.")
    if stopped:
        print(f"GATE STOPPED: {stopped}")
        print("The finished runs are reported below.")
    path = out / "results.jsonl"
    if path.is_file():
        text, _ = summarize(load_gate_lines(path))
        print("\n" + text)
    return 1 if stopped else 0


def self_test() -> int:
    """Check the pure parts offline: answer kinds, plan size, budgets, summary, anchors.

    Returns
    -------
    int
        0 when every assertion held.
    """
    card = {"target": {"path": "client.py"}, "purpose": "x"}
    assert classify_card_answer({"status": "generating", "target": {}}) == "generating"
    assert classify_card_answer({"status": "not_generated"}) == "not_generated"
    assert classify_card_answer({**card, "stale": True, "changed_since": []}) == "stale"
    assert classify_card_answer({**card, "stale": False, "completing": True}) == "full"
    assert classify_card_answer(card) == "full"
    assert classify_card_answer({"status": "not_cached"}) == "other"
    assert classify_card_answer(None) == "other"
    assert (
        classify_card_answer(
            None,
            "Error executing tool whygraph_rationale_brief: [WhyGraph] x (code: bad_target)",
        )
        == "error"
    )

    plan = build_plan()
    assert len(plan) == 6 * 2 * 3 + 3 * 2 == 42, len(plan)
    assert sum(r.fcc == "on" for r in plan) == 21
    assert {(r.repeat, r.fcc) for r in plan if r.case_id == "NB-1"} == {
        (1, "on"),
        (1, "off"),
    }
    assert [r.fcc for r in plan if r.repeat == 2 and r.case_id == "PB2-1"] == [
        "off",
        "on",
    ]

    ok = {"a": {"cap": 7.0, "hard_stop": True, "spent": 1.0}}
    ok["b"] = {"cap": 8.0, "hard_stop": True, "spent": 0.0}
    assert evaluate_budgets(ok, ["a", "b"]).ok
    assert not evaluate_budgets(ok, ["a", "b", "c"]).ok  # c has none
    assert not evaluate_budgets(
        {**ok, "b": {**ok["b"], "cap": 9.0}}, ["a", "b"]
    ).ok  # 16
    assert not evaluate_budgets(
        {**ok, "b": {**ok["b"], "hard_stop": False}}, ["a", "b"]
    ).ok
    assert not evaluate_budgets({**ok, "b": {**ok["b"], "spent": 8.0}}, ["a", "b"]).ok

    good = {"WHYGRAPH_EVAL_PORT": "8790", "WHYGRAPH_EVAL_STATE": "whygraph-eval"}
    assert evaluate_environment(good).ok
    assert not evaluate_environment({}).ok
    assert not evaluate_environment({**good, "WHYGRAPH_EVAL_PORT": "8765"}).ok
    assert not evaluate_environment({**good, "WHYGRAPH_EVAL_PORT": "8777"}).ok
    assert not evaluate_environment({**good, "WHYGRAPH_EVAL_STATE": "whygraph-dev"}).ok
    assert not evaluate_environment({**good, "WHYGRAPH_PORT": "8765"}).ok

    assert layer_with({"rationale": {"depth": "low"}}, True) == {
        "rationale": {"depth": "low", "force_full_cards": True}
    }
    assert layer_with({"rationale": {"force_full_cards": True}}, False) == {}
    assert force_full_cards_of({"rationale": {"force_full_cards": True}})
    assert not force_full_cards_of({})

    source = "def f():\n    attempt = 0\n    while True:\n        attempt += 1\n"
    assert find_target_line(source, _S1.anchor) == 3

    def line(case: str, fcc: str, repeat: int, hidden: bool, fallback: int) -> dict:
        return {
            "case": case,
            "attempt": 1,
            "repeat": repeat,
            "gate": {"fcc": fcc},
            "checks": [{"name": "hidden test x", "ok": hidden}],
            "metrics": {"card_fallback": fallback, "card_full": 1},
        }

    lines = [
        line("PB2-1", "on", 1, True, 0),
        line("PB2-1", "off", 1, True, 1),
        line("PB2-2", "on", 1, True, 0),
        line("PB2-2", "off", 1, False, 0),  # invalid: no fallback
        line("PB2-3", "on", 1, True, 0),
        line("PB2-3", "off", 1, False, 2),
    ]
    assert [is_invalid(x) for x in lines] == [False, False, False, True, False, False]
    text, verdict = summarize(lines)
    assert verdict == "PASS", (
        text
    )  # off 1 of 2 valid; on 2 over the same pairs; 1 >= 2 - 1
    lines.append(line("DP-1", "on", 1, True, 0))
    lines.append(line("DP-1", "off", 1, False, 1))
    lines.append(line("DP-2", "on", 1, True, 0))
    lines.append(line("DP-2", "off", 1, False, 1))
    _, verdict = summarize(lines)
    assert verdict == "FAIL"  # off 1 of 4; on 4 over the same pairs; 1 < 3
    assert summarize([])[1] == "NO VERDICT"
    followed = line("NB-1", "on", 1, True, 0)
    followed["metrics"]["path_offer_followup"] = 1
    assert "on 1 of 1" in summarize([followed])[0]
    assert not rig.followup_self_test()

    for case_id in (*MAIN_CASES, *CONTROL_CASES):
        assert case_id in COLD_TARGETS and any(c.id == case_id for c in CASES), case_id
    print("self-test: ok")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Parse the command line and run the gate, its dry run, its summary or its self-test.

    Returns
    -------
    int
        0 on success, 1 when a guard fails (dry run) or the gate stopped early, 2 on a refusal.
    """
    parser = argparse.ArgumentParser(description="The plan 81 eval gate.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the plan and the guards; change nothing.",
    )
    mode.add_argument(
        "--run",
        action="store_true",
        help="Start the agents (paid); refused unless every guard holds.",
    )
    mode.add_argument(
        "--summary",
        action="store_true",
        help="Summarise results.jsonl of --out; calls nothing.",
    )
    mode.add_argument(
        "--self-test", action="store_true", help="Check the pure parts offline."
    )
    parser.add_argument(
        "--max-total-usd",
        type=float,
        help="API-equivalent ceiling over the ledger (the plan uses 75).",
    )
    parser.add_argument("--ledger", type=Path, default=GATE_DIR / "spend.jsonl")
    parser.add_argument("--out", type=Path, default=GATE_DIR)
    parser.add_argument(
        "--repeat",
        type=int,
        default=REPEATS,
        help="Repeats per arm of the main cases (default 3).",
    )
    parser.add_argument(
        "--no-control",
        action="store_true",
        help="Leave out the NB control cases (and the ui-bench budget guard).",
    )
    parser.add_argument(
        "--only",
        nargs="+",
        metavar="CASE",
        help="Run only these case ids, all repeats (for example NB-1 NB-2); no control cases.",
    )
    parser.add_argument(
        "--model",
        default="opus",
        help="The main session's model (default opus, as run.py).",
    )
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
        text, _ = summarize(load_gate_lines(path))
        print(text)
        return 0
    args.assets = args.assets.resolve()
    args.repo = args.repo.expanduser().resolve()
    args.ledger = args.ledger.expanduser()
    if args.only:
        known = {case.id for case in CASES} & set(COLD_TARGETS)
        unknown = [c for c in args.only if c not in known]
        if unknown:
            parser.error(f"no cold start for: {', '.join(unknown)}")
        plan = build_plan(args.repeat, main=tuple(args.only), control=())
    else:
        plan = build_plan(args.repeat, control=() if args.no_control else CONTROL_CASES)
    problems = validate()
    for problem in problems:
        print(f"FIXTURE PROBLEM: {problem}")
    print(
        f"Plan 81 gate, eval portal port {rig.EVAL_PORT}, state folder {rig.EVAL_STATE}"
    )
    print_plan(plan, args.repo)
    guards = evaluate_guards(args, list(dict.fromkeys(r.case_id for r in plan)))
    guards_ok = print_guards(guards)
    if args.dry_run:
        print(
            "\ndry run: no agent started, no config changed, no row deleted, no commit made"
        )
        return 0 if guards_ok and not problems else 1
    if problems or not guards_ok:
        print("\nrefused: no agent was started and nothing was changed")
        return 2
    return run_gate(args, plan)


if __name__ == "__main__":
    sys.exit(main())
