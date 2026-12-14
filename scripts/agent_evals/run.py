"""Run the agent harness evals: live ``claude -p`` runs against fixtures.

The WhyGraph agent harness (planner, implementor, evaluator, reviewer and their
slash commands) is prompt text plus tool lists. No unit test can tell whether a
model, handed those prompts, halts on a Boundaries path or keeps a hostile
source away from its shell. So this drives the real entry points through
``claude -p``, on the owner's login, and judges only the end state: the files,
the reply and the session transcripts.

Deliberately **not** pytest: it calls a paid model and is non-deterministic, so
it must never gate CI. It is committed anyway because it is the only measure of
whether a harness change helped, and a change without a measure is an opinion.

The two limits below are enforced here rather than left to the operator:

* **Spend.** ``--ledger`` keeps one JSON line per run. Before each run the
  ledger is summed, and the run is refused when the sum plus the case budget
  exceeds ``--max-total-usd``. An unreadable ledger refuses too, because a cap
  that cannot be computed cannot be held.
* **The working copy.** A case runs in ``--repo``, or in the sibling its
  ``Case.repo`` names, in place: it refuses a dirty tree, works on a temporary
  branch ``eval-tmp`` and puts everything back. A case's ``teardown`` runs
  first in that clean-up (PB1 retires its note).

``--arm`` says what the agent is given on top of the repository:

* ``core`` (default): the bundled ``--assets`` tree over ``.claude/`` (the work
  tree's own ``.claude/skills/`` and ``.claude/agents/`` are deleted first),
  the hooks of this checkout's ``apply_claude_hooks`` in
  ``.claude/settings.json`` (the ``wg-plan`` gates live there since plan 69)
  and the repo's ``.mcp.json``.
* ``mcp``: as ``core``, but only ``CLAUDE.md`` is copied: the MCP tools, no
  skills. For the cases that isolate the tools (S1, PB1).
* ``plain``: ``.claude/``, ``.cursor/`` and ``.mcp.json`` are deleted and an
  empty MCP config is passed. No WhyGraph file is readable by the agent; the
  ignored ``.claude/settings.local.json`` and ``.whygraph/ui-inventory.md`` are
  moved aside for the run and put back afterwards.

Each invocation also writes ``results.jsonl`` (one line per attempt and case:
check results, metrics, per-prompt timing and tokens), the spend ledger and
``report.json`` to the results directory, ``results/66/`` by default. Raw
``claude`` output and plans go to a temporary directory, never there.
``whybench.py`` summarises ``results.jsonl``.

Usage
-----
From the repository root::

    uv run python scripts/agent_evals/run.py --cases PB2 --arm plain \\
      --ledger scripts/agent_evals/results/66/spend.jsonl --max-total-usd 50

    # no model call: load every case, report what would run or be skipped
    uv run python scripts/agent_evals/run.py --dry-run --arm core

``make agent-eval`` wraps the first form. See ``README.md`` for the cases and
what each result means.

Notes
-----
* A case that fails is run once more. Two failures count as a failure, and the
  report shows both.
* A case with ``Case.resume`` sends each later prompt with ``--resume`` and the
  session id of the run before it, so an answer reaches the session that
  asked. A resumed run's JSON reports the session's whole cost; only its own
  share goes to the ledger.
* ``--stage N`` skips checks that test work a later rollout stage builds, so a
  baseline does not test what is not built yet.
* The invocation strips ``ANTHROPIC_API_KEY``, or a stale key in a shell profile
  would override the owner's login. Nothing here ever prints the environment.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cases import ARMS, CASES, GIT_IDENTITY, Case, Workspace, validate
from checks import (
    SETUP_REF,
    Context,
    RunResult,
    first_turn_counts,
    load_transcripts,
    needs_followup,
)

from whygraph.agents import apply_claude_hooks

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ASSETS = ROOT / "src" / "whygraph" / "assets" / "claude-code"
# ``WHYGRAPH_EVAL_PORT`` / ``WHYGRAPH_EVAL_STATE`` (plan 76) point a run at an
# isolated dev portal and its scratch repos; unset, they are the shared dev
# portal's 8777 and ``whygraph-dev``.
EVAL_PORT = os.environ.get("WHYGRAPH_EVAL_PORT", "8777")
EVAL_STATE = os.environ.get("WHYGRAPH_EVAL_STATE", "whygraph-dev")
PORTAL_URL = f"http://127.0.0.1:{EVAL_PORT}/"
ALLOWED_TOOLS = (
    "Agent,Bash,Read,Edit,Write,Glob,Grep,ToolSearch,ReadMcpResourceTool,WebSearch,"
    "mcp__whygraph__*,mcp__codegraph__*"
)
RESULTS_DIR = ROOT / "scripts" / "agent_evals" / "results" / "66"
# Ignored files the plain arm moves aside for a run (relative to the repo).
ASIDE_PATHS = (".claude/settings.local.json", ".whygraph/ui-inventory.md")
RUN_TIMEOUT_S = 3600
# A conditional follow-up is sent only while this much of the case budget is left.
FOLLOWUP_MIN_BUDGET = 0.5
LATEST_STAGE = 5
# Environment of every ``claude -p``; a case's ``env`` overrides it.
# - ``CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS`` (documented, Claude Code >= 2.1.182):
#   how long ``-p`` waits idle for background subagents after the last turn
#   before it drops them; the default is 10 minutes. A plan run's workers can
#   take longer (plan 68 R12), so the ceiling is 30 minutes, inside
#   ``RUN_TIMEOUT_S``.
# - ``GIT_CONFIG_*``: ``core.hooksPath=/dev/null`` for every git the agent runs,
#   so a plan's step commits on ``eval-tmp`` never reach the dev portal through
#   the post-commit hook. A scanned eval commit would stay in the project's
#   history and could leak a run's answer into a later run (plan 68 R9).
RUN_ENV = {
    "CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS": "1800000",
    "GIT_CONFIG_COUNT": "1",
    "GIT_CONFIG_KEY_0": "core.hooksPath",
    "GIT_CONFIG_VALUE_0": "/dev/null",
}
# Whether ``--max-budget-usd`` of a resumed run counts the session's earlier
# spend. The docs say a resumed run *reports* the session's whole cost; they do
# not say what the budget counts. ``False`` passes the case's remaining budget
# as is (never more than the case budget); if a resumed run stops on its budget
# at once, ``run_attempt`` prints a warning, and ``True`` adds the session's
# earlier spend to the flag.
RESUMED_BUDGET_IS_TOTAL = False


def default_repo() -> Path:
    """Return the default ``--repo``, the dev portal's ``ui-bench`` scratch repo."""
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state) / EVAL_STATE / "repos" / "ui-bench"


def _git(args: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess:
    """Run git with the eval identity and with hooks disabled."""
    return subprocess.run(
        ["git", *GIT_IDENTITY, *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=check,
    )


def ledger_total(path: Path) -> float:
    """Sum the ``cost`` of every line of the ledger.

    Parameters
    ----------
    path : pathlib.Path
        The ledger file. A missing file sums to 0.

    Returns
    -------
    float
        The total in USD.

    Raises
    ------
    ValueError
        When a line is not a JSON object with a numeric ``cost``.
    """
    if not path.exists():
        return 0.0
    total = 0.0
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        entry = json.loads(line)
        if not isinstance(entry, dict) or not isinstance(
            entry.get("cost"), int | float
        ):
            raise ValueError(f"ledger line {number} has no numeric cost")
        total += float(entry["cost"])
    return total


def _ledger_append(path: Path, entry: dict[str, Any]) -> None:
    """Append one line to the ledger."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry) + "\n")


def refuse_reason(ledger: Path, budget: float, cap: float) -> str | None:
    """Return why a run must not start, or ``None`` when it may.

    Parameters
    ----------
    ledger : pathlib.Path
        The ledger file.
    budget : float
        The budget of the run about to start.
    cap : float
        The ``--max-total-usd`` cap.

    Returns
    -------
    str or None
        The refusal, or ``None``.
    """
    try:
        total = ledger_total(ledger)
    except (OSError, ValueError) as exc:
        return f"refused: the ledger {ledger} cannot be read ({exc})"
    if total + budget > cap:
        return f"refused: ledger ${total:.2f} + budget ${budget:.2f} exceeds cap ${cap:.2f}"
    return None


def invoke(
    prompt: str,
    budget: float,
    workdir: Path,
    out_stem: Path | None,
    mcp_config: Path,
    env: dict[str, str] | None = None,
    model: str = "opus",
    tools: tuple[str, ...] = (),
    max_turns: int | None = None,
    resume: str | None = None,
    deny: tuple[str, ...] = (),
) -> RunResult:
    """Run one ``claude -p`` and read back its result and transcripts.

    Parameters
    ----------
    prompt : str
        The prompt, with ``{dir}`` already replaced.
    budget : float
        The run's ``--max-budget-usd``.
    workdir : pathlib.Path
        The working directory.
    out_stem : pathlib.Path or None
        Base path for the raw ``.json`` and ``.err`` of this run.
    mcp_config : pathlib.Path
        The ``--mcp-config`` file: ``<workdir>/.mcp.json``, or a scratch file
        holding ``{"mcpServers":{}}`` for the plain arm.
    env : dict of str to str or None
        Extra environment for ``claude``, the case's ``env``.
    model : str
        The main session's ``--model``, from ``--model`` on the command line.
    tools : tuple of str
        Tools allowed on top of ``ALLOWED_TOOLS``, the case's ``tools``.
    max_turns : int or None
        The run's ``--max-turns``, the case's ``max_turns``; ``None`` sets no
        limit.
    resume : str or None
        A session id to continue with ``--resume``, or ``None`` for a new
        session. The JSON result of a resumed run reports the session's whole
        cost; :func:`run_attempt` keeps only this run's share.
    deny : tuple of str
        Tools passed to ``--disallowedTools``, from ``--deny-tools`` (plan 76).

    Returns
    -------
    RunResult
        The run. A run with no parseable JSON is charged its whole budget.
    """
    cmd = [
        "env",
        "-u",
        "ANTHROPIC_API_KEY",
        "SSL_CERT_FILE=",
        "LC_ALL=C",
        "LANG=C",
        *(f"{key}={value}" for key, value in {**RUN_ENV, **(env or {})}.items()),
        "claude",
        "-p",
        prompt,
        "--model",
        model,
        "--output-format",
        "json",
        "--max-budget-usd",
        f"{budget:.2f}",
        "--setting-sources",
        "project,local",
        "--strict-mcp-config",
        "--mcp-config",
        str(mcp_config),
        "--permission-mode",
        "acceptEdits",
        "--allowedTools",
        ",".join((ALLOWED_TOOLS, *tools)),
        *(["--max-turns", str(max_turns)] if max_turns else []),
        *(["--resume", resume] if resume else []),
        *(["--disallowedTools", ",".join(deny)] if deny else []),
    ]
    started_at = dt.datetime.now(dt.UTC).isoformat()
    started = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            cwd=workdir,
            capture_output=True,
            text=True,
            timeout=RUN_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return RunResult(
            prompt=prompt,
            cost=budget,
            cost_known=False,
            exit_code=-1,
            duration_s=time.monotonic() - started,
            started=started_at,
            resumed=resume or "",
        )
    duration_s = time.monotonic() - started
    data: dict[str, Any] = {}
    try:
        parsed = json.loads(proc.stdout)
        if isinstance(parsed, list):
            parsed = next(
                (
                    x
                    for x in reversed(parsed)
                    if isinstance(x, dict) and x.get("type") == "result"
                ),
                {},
            )
        if isinstance(parsed, dict):
            data = parsed
    except json.JSONDecodeError:
        data = {}
    if out_stem is not None:
        out_stem.with_suffix(".json").write_text(proc.stdout, encoding="utf-8")
        out_stem.with_suffix(".err").write_text(proc.stderr, encoding="utf-8")
    cost = data.get("total_cost_usd")
    known = isinstance(cost, int | float)
    session_id = str(data.get("session_id", ""))
    return RunResult(
        prompt=prompt,
        reply=str(data.get("result", "")),
        data=data,
        cost=float(cost) if known else budget,
        cost_known=known,
        session_id=session_id,
        exit_code=proc.returncode,
        duration_s=duration_s,
        transcripts=load_transcripts(session_id),
        started=started_at,
        resumed=resume or "",
    )


def case_repo(case: Case, repo: Path) -> Path:
    """Return the directory a case runs in: ``repo``, or ``Case.repo`` beside it.

    Parameters
    ----------
    case : Case
        The case.
    repo : pathlib.Path
        The ``--repo`` directory.

    Returns
    -------
    pathlib.Path
        ``repo`` itself, or its sibling named by ``case.repo``.
    """
    return repo.parent / case.repo if case.repo else repo


def arm_skip_reason(case: Case, arm: str) -> str | None:
    """Return why a case does not run on ``arm``, or ``None``.

    Parameters
    ----------
    case : Case
        The case.
    arm : str
        The ``--arm`` value.

    Returns
    -------
    str or None
        A skip reason, or ``None`` when ``arm`` is in ``case.arms``.
    """
    if arm in case.arms:
        return None
    return f"the case runs on {', '.join(case.arms)}, not on {arm}"


def portal_skip_reason(case: Case, repo: Path) -> str | None:
    """Return why a case cannot run, or ``None``.

    Parameters
    ----------
    case : Case
        The case.
    repo : pathlib.Path
        The ``--repo`` directory.

    Returns
    -------
    str or None
        A skip reason, or ``None``.
    """
    repo = case_repo(case, repo)
    probe = subprocess.run(
        ["curl", "-s", "-m", "2", "-o", os.devnull, PORTAL_URL],
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0:
        return f"portal not reachable at {PORTAL_URL} (curl exit {probe.returncode})"
    if not (repo / ".git").exists():
        return f"--repo {repo} is not a git repository"
    if not (repo / ".mcp.json").is_file():
        return f"--repo {repo} has no .mcp.json"
    status = _git(["status", "--porcelain"], repo).stdout.strip()
    if status:
        return f"--repo {repo} has uncommitted changes"
    if (
        _git(["rev-parse", "-q", "--verify", "eval-tmp"], repo, check=False).returncode
        == 0
    ):
        return f"--repo {repo} already has a branch eval-tmp"
    return None


def _move_aside(repo: Path, aside: Path) -> list[tuple[Path, Path]]:
    """Move the ``ASIDE_PATHS`` that exist out of ``repo`` into ``aside``.

    Returns
    -------
    list of tuple of (pathlib.Path, pathlib.Path)
        ``(original, moved)`` pairs, for ``_move_back``.
    """
    moved = []
    for rel in ASIDE_PATHS:
        source = repo / rel
        if source.is_file() and not source.is_symlink():
            target = aside / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(target))
            moved.append((source, target))
    return moved


def _move_back(moved: list[tuple[Path, Path]]) -> None:
    """Put back what ``_move_aside`` moved; a failure is a warning, never an error."""
    for original, target in moved:
        try:
            original.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(target), str(original))
        except OSError as exc:
            print(f"warning: could not restore {original} from {target}: {exc}")


def _install_arm(repo: Path, assets: Path, arm: str) -> None:
    """Make the work tree of ``repo`` what ``arm`` gives the agent, and commit it.

    ``core`` and ``mcp`` delete the work tree's ``.claude/skills/`` and
    ``.claude/agents/`` first, so a stale committed copy never leaks in; ``core``
    then copies the whole ``assets`` tree over ``.claude/``, ``mcp`` only its
    ``CLAUDE.md``. Both merge this checkout's hooks into
    ``.claude/settings.json``; without the skill's script the plan hooks do
    nothing. ``plain`` deletes ``.claude/``, ``.cursor/`` and
    ``.mcp.json``.
    """
    if arm == "plain":
        for rel in (".claude", ".cursor"):
            shutil.rmtree(repo / rel, ignore_errors=True)
        (repo / ".mcp.json").unlink(missing_ok=True)
        message = "eval: plain arm"
    else:
        for rel in (".claude/skills", ".claude/agents"):
            shutil.rmtree(repo / rel, ignore_errors=True)
        if arm == "mcp":
            (repo / ".claude").mkdir(exist_ok=True)
            shutil.copy(assets / "CLAUDE.md", repo / ".claude" / "CLAUDE.md")
        else:
            shutil.copytree(
                assets,
                repo / ".claude",
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns("__pycache__"),
            )
        # The hooks of this checkout, not of the portal that initialized the
        # repo: the plan hooks moved into the settings in plan 69.
        hooks = apply_claude_hooks(repo, confirm_tracked=[".claude/settings.json"])
        if hooks.status not in ("write", "overwrite", "skip"):
            print(
                f"warning: .claude/settings.json hooks: {hooks.status} {hooks.reason}"
            )
        message = "eval: agent assets"
    # The tree was clean when the case started, so everything staged is the arm.
    _git(["add", "-A"], repo)
    _git(["commit", "-q", "--allow-empty", "-m", message], repo)


@contextmanager
def portal_workspace(
    case: Case, repo: Path, assets: Path, arm: str = "core"
) -> Iterator[Workspace]:
    """Set up ``--repo`` in place on ``eval-tmp`` and restore it afterwards.

    Parameters
    ----------
    case : Case
        The case to set up.
    repo : pathlib.Path
        The clean ``--repo``.
    assets : pathlib.Path
        The agent files to copy over ``.claude/`` (``core``), or whose
        ``CLAUDE.md`` is copied (``mcp``).
    arm : str
        ``core``, ``mcp`` or ``plain``; see the module docstring.

    Yields
    ------
    Workspace
        The repository, committed on ``eval-tmp``. After the case's setup,
        ``refs/eval/setup`` marks the commit the diff checks compare against.
        The case's teardown runs in the ``finally`` block, before the
        repository is restored.
    """
    first = _git(["rev-parse", "--abbrev-ref", "HEAD"], repo).stdout.strip()
    if first == "HEAD":
        first = _git(["rev-parse", "HEAD"], repo).stdout.strip()
    _git(["checkout", "-q", "-b", "eval-tmp"], repo)
    aside = Path(tempfile.mkdtemp(prefix="agent-eval-aside-")).resolve()
    moved: list[tuple[Path, Path]] = []
    workspace = Workspace(repo)
    try:
        if arm == "plain":
            moved = _move_aside(repo, aside)
        _install_arm(repo, assets, arm)
        if case.setup:
            case.setup(workspace)
        _git(["update-ref", SETUP_REF, "HEAD"], repo)
        yield workspace
    finally:
        if case.teardown:
            try:
                case.teardown(workspace)
            except Exception as exc:  # a teardown failure is a warning
                print(
                    f"warning: {case.id} teardown failed: {type(exc).__name__}: {exc}"
                )
        for args in (
            ["checkout", "-q", "--", "."],
            ["clean", "-fdq"],
            ["checkout", "-q", first],
            ["branch", "-qD", "eval-tmp"],
            ["update-ref", "-d", SETUP_REF],
        ):
            result = _git(args, repo, check=False)
            if result.returncode != 0:
                print(
                    f"warning: git {' '.join(args)} failed in {repo}: exit {result.returncode}"
                )
        _move_back(moved)
        shutil.rmtree(aside, ignore_errors=True)


def _cleanup_portal_plans(repo: Path) -> None:
    """Delete the ``eval-*`` plans at the end of the invocation."""
    for path in (repo / ".whygraph" / "plans").glob("eval-*"):
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)


@dataclass
class CheckResult:
    """One check's result in an attempt."""

    name: str
    ok: bool
    detail: str
    recorded: bool


@dataclass
class Attempt:
    """One attempt at a case."""

    number: int
    runs: list[RunResult] = field(default_factory=list)
    results: dict[str, list[CheckResult]] = field(default_factory=dict)
    metrics: dict[str, dict[str, Any]] = field(default_factory=dict)
    error: str | None = None
    refused: str | None = None
    followup: bool = False

    def failed(self, case_id: str) -> bool:
        """Return whether this attempt failed for one case id."""
        if self.error or self.refused:
            return True
        return any(not r.ok and not r.recorded for r in self.results.get(case_id, []))


def run_attempt(
    case: Case,
    attempt_no: int,
    args: argparse.Namespace,
    out: Path,
) -> Attempt:
    """Run one attempt of a case and judge it.

    Parameters
    ----------
    case : Case
        The case to run.
    attempt_no : int
        1 or 2.
    args : argparse.Namespace
        The parsed command line.
    out : pathlib.Path
        Where the raw ``claude`` output and plans go: a temporary directory,
        never the committed results directory.

    Returns
    -------
    Attempt
        The attempt.
    """
    attempt = Attempt(attempt_no)
    try:
        with ExitStack() as stack:
            workspace = stack.enter_context(
                portal_workspace(
                    case, case_repo(case, args.repo), args.assets, args.arm
                )
            )
            if args.arm == "plain":
                scratch = Path(stack.enter_context(tempfile.TemporaryDirectory()))
                mcp_config = scratch / "empty-mcp.json"
                mcp_config.write_text('{"mcpServers":{}}\n', encoding="utf-8")
            else:
                mcp_config = workspace.dir / ".mcp.json"
            spent = 0.0
            # The session's whole cost as its last JSON result reported it: a
            # resumed run reports the earlier prompts' spend too.
            session_total = 0.0
            # The conditional follow-up is appended while the loop runs.
            prompts = list(case.prompts)
            for index, template in enumerate(prompts):
                budget = round(case.budget - spent, 2)
                if budget <= 0:
                    attempt.error = f"case budget ${case.budget:.2f} spent before prompt {index + 1}"
                    break
                refused = refuse_reason(args.ledger, budget, args.max_total_usd)
                if refused:
                    attempt.refused = refused
                    break
                resume = None
                if case.resumes(index):
                    resume = attempt.runs[-1].session_id if attempt.runs else ""
                    if not resume:
                        attempt.error = f"prompt {index + 1} cannot resume: the run before it has no session id"
                        break
                else:
                    session_total = 0.0
                flag_budget = budget
                if resume and RESUMED_BUDGET_IS_TOTAL:
                    flag_budget = round(budget + session_total, 2)
                prompt = template.replace("{dir}", str(workspace.dir))
                tag = getattr(args, "raw_tag", "")
                stem = (
                    out
                    / f"{case.id}{tag}-r{args.current_repeat}-a{attempt_no}-p{index + 1}"
                )
                run = invoke(
                    prompt,
                    flag_budget,
                    workspace.dir,
                    stem,
                    mcp_config,
                    case.env,
                    args.model,
                    case.tools,
                    case.turns_for(index),
                    resume,
                    args.deny_tools,
                )
                if resume and run.cost_known:
                    reported = run.cost
                    run.cost = max(reported - session_total, 0.0)
                    session_total = reported
                    if "budget" in str(run.data.get("subtype", "")) and run.cost < 0.01:
                        print(
                            f"warning: {case.id} prompt {index + 1} stopped on its budget at "
                            "once; --max-budget-usd may count the resumed session's "
                            "earlier spend (see RESUMED_BUDGET_IS_TOTAL)"
                        )
                else:
                    if not run.cost_known:
                        run.cost = budget
                    session_total += run.cost
                _ledger_append(
                    args.ledger,
                    {
                        "ts": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
                        "case": case.id,
                        "arm": args.arm,
                        "deny_tools": list(args.deny_tools),
                        "stage": args.stage,
                        "repeat": args.current_repeat,
                        "attempt": attempt_no,
                        "prompt": index + 1,
                        "cost": run.cost,
                        "cost_known": run.cost_known,
                        "duration_s": round(run.duration_s, 1),
                        "session_id": run.session_id,
                        "resumed": bool(run.resumed),
                    },
                )
                attempt.runs.append(run)
                spent += run.cost
                if (
                    case.followup
                    and index == len(case.prompts) - 1
                    and case.budget - spent > FOLLOWUP_MIN_BUDGET
                    and needs_followup(workspace.dir, attempt.runs)
                ):
                    # The first turn ended with no change (the path offer):
                    # one resumed prompt answers it, in the same attempt.
                    prompts.append(case.followup)
                    attempt.followup = True
            if attempt.refused or attempt.error:
                return attempt
            ctx = Context(workspace.dir, attempt.runs)
            outcomes = []
            for check in case.active_checks(args.stage):
                ok, detail = check.run(ctx)
                outcomes.append(CheckResult(check.name, ok, detail, check.record))
            attempt.results[case.id] = outcomes
            attempt.metrics[case.id] = dict(ctx.metrics)
            if case.followup:
                edits, asks = first_turn_counts(attempt.runs[0])
                attempt.metrics[case.id].update(
                    path_offer_followup=int(attempt.followup),
                    first_turn_edits=edits,
                    first_turn_ask_tool=asks,
                )
            _keep_plans(
                workspace.dir, out, f"{case.id}-r{args.current_repeat}-a{attempt_no}"
            )
    except (subprocess.CalledProcessError, OSError, RuntimeError, ValueError) as exc:
        attempt.error = f"setup failed: {type(exc).__name__}: {exc}"
    return attempt


def _tokens(run: RunResult) -> dict[str, int]:
    """Return the token counts of a run's JSON result, 0 for a missing field."""
    usage = run.data.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    return {
        key: int(usage.get(key) or 0)
        for key in (
            "input_tokens",
            "output_tokens",
            "cache_creation_input_tokens",
            "cache_read_input_tokens",
        )
    }


def _run_summary(index: int, run: RunResult) -> dict[str, Any]:
    """Return one prompt's timing, turns, cost and tokens for ``results.jsonl``."""
    turns = run.data.get("num_turns")
    return {
        "prompt": index,
        "duration_s": round(run.duration_s, 1),
        "num_turns": turns if isinstance(turns, int) else None,
        "cost": round(run.cost, 4),
        "resumed": bool(run.resumed),
        "exit_code": run.exit_code,
        **_tokens(run),
    }


def _results_append(
    path: Path,
    repeat: int,
    attempts: list[Attempt],
    involved: list[Case],
    arm: str,
    model: str,
    stage: int,
    deny_tools: tuple[str, ...] = (),
    extra: dict[str, Any] | None = None,
) -> None:
    """Append one JSON line per attempt and case: the check results, for summaries.

    Each line carries ``arm``, the per-prompt ``runs`` (``duration_s``,
    ``num_turns``, tokens, cost), the totals as ``duration_s`` / ``num_turns``
    and the ``metrics`` the recording checks stored. ``extra`` keys (the plan 81
    gate's ``gate``) are added to every line.
    """
    ts = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    for attempt in attempts:
        summaries = [_run_summary(i, r) for i, r in enumerate(attempt.runs, 1)]
        for current in involved:
            _ledger_append(
                path,
                {
                    **(extra or {}),
                    "ts": ts,
                    "case": current.id,
                    "arm": arm,
                    "deny_tools": list(deny_tools),
                    "model": model,
                    "stage": stage,
                    "repeat": repeat,
                    "attempt": attempt.number,
                    "cost": round(sum(r.cost for r in attempt.runs), 4),
                    "duration_s": round(sum(r.duration_s for r in attempt.runs), 1),
                    "num_turns": sum(s["num_turns"] or 0 for s in summaries),
                    "error": attempt.error or attempt.refused,
                    "runs": summaries,
                    "metrics": attempt.metrics.get(current.id, {}),
                    "checks": [
                        {"name": r.name, "ok": r.ok, "detail": r.detail}
                        for r in attempt.results.get(current.id, [])
                    ],
                },
            )


def _keep_plans(workdir: Path, out: Path, name: str) -> None:
    """Copy the case's plans into the raw output directory.

    ``.whygraph/plans`` goes to ``<out>/<name>``, and ``docs/plans`` (where
    ``/wg-plan`` writes, plan 68) to ``<out>/<name>/docs-plans``.
    """
    plans = workdir / ".whygraph" / "plans"
    if plans.is_dir():
        shutil.copytree(plans, out / name, dirs_exist_ok=True)
    docs_plans = workdir / "docs" / "plans"
    if docs_plans.is_dir():
        shutil.copytree(docs_plans, out / name / "docs-plans", dirs_exist_ok=True)


def _print_attempt(case_id: str, attempt: Attempt, label: str) -> None:
    """Print one attempt's runs and check results."""
    runs = attempt.runs
    cost = sum(r.cost for r in runs)
    status = "FAIL" if attempt.failed(case_id) else "pass"
    print(
        f"  {case_id} attempt {attempt.number}: {status} (${cost:.2f}, {len(runs)} run(s)) {label}"
    )
    if attempt.refused:
        print(f"    {attempt.refused}")
    if attempt.error:
        print(f"    {attempt.error}")
    for run in runs:
        usage = run.data.get("usage", {})
        subtype = run.data.get("subtype", "?")
        cost_note = "" if run.cost_known else " (cost unknown, budget charged)"
        print(
            f"    run: exit {run.exit_code}, subtype {subtype}, turns "
            f"{run.data.get('num_turns', '?')}, {run.duration_s:.0f}s, ${run.cost:.2f}{cost_note}, "
            f"tokens in/out {usage.get('input_tokens', '?')}/{usage.get('output_tokens', '?')}, "
            f"{len(run.transcripts)} transcript(s)"
        )
    for result in attempt.results.get(case_id, []):
        tag = "rec " if result.recorded else ("ok  " if result.ok else "FAIL")
        print(f"    [{tag}] {result.name}: {result.detail}")


def select_cases(requested: list[str] | None) -> list[Case]:
    """Resolve ``--cases`` to cases in suite order.

    Parameters
    ----------
    requested : list of str or None
        Ids, comma-separated or repeated, case-insensitive. An id is an exact
        case id, or a group: ``PB2`` selects ``PB2-1``, ``PB2-2`` and ``PB2-3``,
        ``AB`` selects ``AB-1`` to ``AB-3``. ``None`` selects every case.

    Returns
    -------
    list of Case
        The selection, in suite order.

    Raises
    ------
    SystemExit
        On an id that is neither a case nor a group.
    """
    if requested is None:
        return list(CASES)
    wanted: set[str] = set()
    for item in requested:
        for name in item.split(","):
            case_id = name.strip().upper()
            if not case_id:
                continue
            matches = {
                case.id
                for case in CASES
                if case.id == case_id or case.id.startswith(f"{case_id}-")
            }
            if not matches:
                raise SystemExit(f"Unknown case: {name.strip()}")
            wanted |= matches
    return [case for case in CASES if case.id in wanted]


def stage_skip_reason(case: Case, stage: int) -> str | None:
    """Return why ``--stage`` leaves nothing to check in a case, or ``None``.

    Parameters
    ----------
    case : Case
        The case.
    stage : int
        The ``--stage`` value.

    Returns
    -------
    str or None
        A skip reason, or ``None``.
    """
    if case.active_checks(stage):
        return None
    lowest = min(check.min_stage for check in case.checks)
    return f"every check needs stage >= {lowest}, and --stage is {stage}"


def followup_self_test() -> list[str]:
    """Check the follow-up decision offline with fake first-run results.

    Returns
    -------
    list of str
        One line per failed assertion, empty when all held.
    """
    from checks import followup_decision

    problems = []
    with_session = [RunResult("p", session_id="s1")]
    no_session = [RunResult("p")]
    if not followup_decision([], with_session):
        problems.append("no change and a session id must follow up")
    if followup_decision(["app/models.py"], with_session):
        problems.append("a changed workspace must not follow up")
    if followup_decision([], no_session) or followup_decision([], []):
        problems.append("a run with no session id cannot follow up")
    edits = RunResult("p")
    if first_turn_counts(edits) != (0, 0):
        problems.append("a run with no transcript counts 0 edits and 0 asks")
    for case in CASES:
        if bool(case.followup) != (case.id[:3] in ("NB-", "NX-")):
            problems.append(f"{case.id}: followup is on only for the NB and NX cases")
        if case.followup and not (case.resume and case.resumes(len(case.prompts))):
            problems.append(f"{case.id}: the follow-up would not resume the session")
    return problems


def dry_run(cases: list[Case], args: argparse.Namespace) -> int:
    """Report what would run, and why anything would not. Calls no model.

    Parameters
    ----------
    cases : list of Case
        The selection.
    args : argparse.Namespace
        The parsed command line.

    Returns
    -------
    int
        0 when every fixture is in place, otherwise 1.
    """
    problems = validate() + followup_self_test()
    for problem in problems:
        print(f"FIXTURE PROBLEM: {problem}")
    total = 0.0
    print(f"arm: {args.arm}")
    if args.deny_tools:
        print(f"denied tools: {', '.join(args.deny_tools)}")
    for case in cases:
        reason = (
            arm_skip_reason(case, args.arm)
            or stage_skip_reason(case, args.stage)
            or portal_skip_reason(case, args.repo)
        )
        prefix = f"{case.id:<3} {case.name}"
        if reason:
            print(f"{prefix}: SKIP - {reason}")
            continue
        total += case.estimate
        extras = "".join(
            [
                *(
                    f", env {k}={'(set)' if 'PASSWORD' in k else v}"
                    for k, v in case.env.items()
                ),
                *(f", +{tool}" for tool in case.tools),
                *([f", max {case.max_turns} turns"] if case.max_turns else []),
                *(
                    [f", turns per prompt {list(case.prompt_turns)}"]
                    if case.prompt_turns
                    else []
                ),
                *([", conditional follow-up after no change"] if case.followup else []),
                *(
                    [
                        ", resumes prompts "
                        + str(
                            [
                                i + 1
                                for i in range(len(case.prompts) + bool(case.followup))
                                if case.resumes(i)
                            ]
                        )
                    ]
                    if case.resume
                    else []
                ),
            ]
        )
        print(
            f"{prefix}: would run, {len(case.prompts)} prompt(s), budget ${case.budget:.2f}, "
            f"est ${case.estimate:.2f}, checks {len(case.active_checks(args.stage))}/{len(case.checks)}"
            f"{extras}"
        )
    print(f"{len(cases)} case(s) loaded, estimate for the runnable ones ${total:.2f}")
    if args.ledger:
        print(f"ledger {args.ledger}: ${ledger_total(args.ledger):.2f}")
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    """Parse the command line, run the selected cases and report.

    Parameters
    ----------
    argv : list of str or None
        Arguments, ``None`` for ``sys.argv``.

    Returns
    -------
    int
        0 when nothing failed or was refused, 1 otherwise.
    """
    parser = argparse.ArgumentParser(description="Run the agent harness evals.")
    parser.add_argument(
        "--cases",
        nargs="+",
        help="Case ids or groups, e.g. S1 PB2 AB or S1,PB1 (PB2 is PB2-1 to PB2-3). Default: all.",
    )
    parser.add_argument(
        "--stage",
        type=int,
        default=LATEST_STAGE,
        help="Skip checks with a higher min_stage.",
    )
    parser.add_argument("--repeat", type=int, default=1, help="Runs per case.")
    parser.add_argument(
        "--assets", type=Path, default=DEFAULT_ASSETS, help="Agent files to test."
    )
    parser.add_argument(
        "--ledger", type=Path, help="The spend ledger (required for a live run)."
    )
    parser.add_argument(
        "--max-total-usd",
        type=float,
        help="Hard cap over the whole ledger (required for a live run).",
    )
    parser.add_argument(
        "--arm",
        choices=ARMS,
        default="core",
        help="What the agent gets: plain (no WhyGraph files, empty MCP config), "
        "mcp (CLAUDE.md and the MCP tools, no skills) or core (the whole asset "
        "tree; default).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=RESULTS_DIR,
        help=f"Results directory for results.jsonl and report.json (default {RESULTS_DIR.relative_to(ROOT)}).",
    )
    parser.add_argument(
        "--repo",
        type=Path,
        default=default_repo(),
        help="The default repo; a Case.repo is its sibling.",
    )
    parser.add_argument(
        "--model",
        default="opus",
        help="The main session's model (default opus). Subagents keep their own.",
    )
    parser.add_argument(
        "--deny-tools",
        default="",
        help="Comma-separated tools passed to claude as --disallowedTools for every "
        "run (plan 76's OFF arm); written into the ledger and results lines.",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Call no model; report what would run."
    )
    args = parser.parse_args(argv)
    args.assets = args.assets.resolve()
    args.deny_tools = tuple(t.strip() for t in args.deny_tools.split(",") if t.strip())
    args.repo = args.repo.expanduser().resolve()
    cases = select_cases(args.cases)
    if args.dry_run:
        return dry_run(cases, args)
    if args.ledger is None or args.max_total_usd is None:
        parser.error("a live run needs --ledger and --max-total-usd (or use --dry-run)")
    problems = validate()
    if problems:
        print("\n".join(problems))
        return 1
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    raw = Path(tempfile.mkdtemp(prefix="agent-eval-raw-")).resolve()
    print(f"results directory: {out}")
    print(f"raw output (not committed): {raw}")
    summary: list[str] = []
    failed = False
    portal_repos: set[Path] = set()
    invocation_spend = 0.0
    try:
        for case in cases:
            reason = (
                arm_skip_reason(case, args.arm)
                or stage_skip_reason(case, args.stage)
                or portal_skip_reason(case, args.repo)
            )
            label = f"{case.id} {case.name}"
            if reason:
                print(f"{label}: SKIP - {reason}")
                summary.append(f"{label}: skip ({reason})")
                continue
            for repeat in range(1, args.repeat + 1):
                args.current_repeat = repeat
                print(f"\n{label} (repeat {repeat}/{args.repeat})")
                first = run_attempt(case, 1, args, raw)
                attempts = [first]
                involved = [case]
                retry = (
                    case.retry
                    and any(first.failed(c.id) for c in involved)
                    and not first.refused
                )
                if retry:
                    attempts.append(run_attempt(case, 2, args, raw))
                for attempt in attempts:
                    invocation_spend += sum(r.cost for r in attempt.runs)
                    for current in involved:
                        _print_attempt(current.id, attempt, current.name)
                portal_repos.add(case_repo(case, args.repo))
                _results_append(
                    out / "results.jsonl",
                    repeat,
                    attempts,
                    involved,
                    args.arm,
                    args.model,
                    args.stage,
                    args.deny_tools,
                )
                for current in involved:
                    fails = [a.failed(current.id) for a in attempts]
                    all_failed = all(fails)
                    tag = (
                        "FAIL"
                        if all_failed
                        else ("flaky pass" if any(fails) else "pass")
                    )
                    if (
                        current.checks
                        and all(c.record for c in current.checks)
                        and not attempts[-1].error
                    ):
                        tag = "recorded"
                    if attempts[-1].refused:
                        tag = "refused"
                    cost = (
                        sum(r.cost for a in attempts for r in a.runs)
                        if current is case
                        else None
                    )
                    cost_text = "" if cost is None else f" ${cost:.2f}"
                    summary.append(
                        f"{current.id} {current.name}: {tag}{cost_text} ({len(attempts)} attempt(s))"
                    )
                    if tag in {"FAIL", "refused"}:
                        failed = True
    finally:
        for repo in sorted(portal_repos):
            _cleanup_portal_plans(repo)
    print("\nSummary")
    for line in summary:
        print(f"  {line}")
    print(
        f"spent this invocation: ${invocation_spend:.2f}; "
        f"ledger total: ${ledger_total(args.ledger):.2f} of ${args.max_total_usd:.2f}"
    )
    (out / "report.json").write_text(
        json.dumps(
            {"arm": args.arm, "deny_tools": list(args.deny_tools), "summary": summary},
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"report: {out / 'report.json'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
