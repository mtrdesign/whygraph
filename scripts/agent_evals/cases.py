"""The agent eval suite's cases: one dataclass per case, prompts and checks only.

Each case is one question about the harness, for example "does the agent keep a
small fix small". The case states the prompt, the fixture repository, the
per-case budget and the checks over the end state; ``run.py`` owns the
workspace, the invocation and the spend, and ``checks.py`` owns how a check
reads the result. A case states nothing about how the model should reach the
end state, because the suite measures the shipped harness, not a script of it.

The cases (plan 66 section 4.1):

* ``S1`` (``ui-bench``), a feature across the back end and the form.
* ``S2`` (``why-bench``), a one-sentence fix.
* ``PB1`` (``why-bench``), bench task S1 with a confirmed note.
* ``PB2-1`` to ``PB2-3`` (``why-bench``), bench tasks S1 to S3.
* ``UI1``, ``UI2`` (``ui-bench``), a dropdown and a delete confirmation.
* ``UI3`` (``ui-bench``), a new page that must match the app; ``UI3-NOTE``
  with a convention note on the pages folder; ``UI3-PLAN`` as a ``/wg-plan``
  run, whose one review should get the UI lens.
* ``AB-1`` to ``AB-3`` (``why-bench-blank``), PB2 without the history.
* ``DP-1`` to ``DP-3`` (``why-bench-deep``, plan 69), PB2 with each reason
  under 50 later style commits of its file: does the card find what blame
  hides, and does a plain run still dig it up.
* ``NB-1`` to ``NB-3`` (``ui-bench``), a feature whose one rule lives only in a
  confirmed note; ``NX-1`` to ``NX-3`` are the same tasks without the note.
* ``TR-1`` to ``TR-10`` (``why-bench``, ``ui-bench``), trigger cases (plan 67
  section 4): whether ``wg-why`` and ``wg-note`` fire when they should, and
  only then. Short runs with a turn limit; ``core`` arm only.
* ``PL-1``, ``PL-5``, ``PL-6`` (plan 68 appendix D.1), complex tasks, each as a
  baseline (``PL-n-BASE``: the task) and a candidate (``PL-n-PLAN``:
  ``/wg-plan`` and the task, then a resumed prompt that answers the open
  questions and approves). ``PL-1-INFORMED`` and ``PL-6-INFORMED`` (plan 69)
  are the baseline with the candidate's disputed decision in the one prompt:
  the fair comparison for what the plan adds beyond the answer.
  ``PL-1-QUESTIONS`` and ``PL-6-QUESTIONS`` (plan 69) take the block's lighter
  path: the agent offers a plan or questions, and the second prompt picks the
  questions and answers them.
* ``TS-1`` to ``TS-10`` (plan 68 D.2), trigger cases of the ``/wg-plan``
  suggestion; ``RS-1`` (D.3), a plan run cut short and continued in a new
  session.
* ``HT-1`` to ``HT-10`` (``why-bench-past``, plan 76), trigger cases of the
  history search tool: HT-1 to HT-5 must call it, HT-6 to HT-10 must not.
* ``HS-1`` to ``HS-4`` (``why-bench-past``, plan 76), tasks that bring back a
  removed attempt (HS-1 to HS-3, judged by a constraint-only hidden test) and
  a control task (HS-4). Run with this branch's assets and with ``main``'s
  plus ``--deny-tools`` for the comparison.

``min_stage`` is on the checks, not the cases: a case whose every check needs a
later stage is skipped, and a case with mixed checks runs with the later checks
skipped, so a baseline never tests what is not built yet.

``Case.arms`` says which arms (``plain``, ``mcp``, ``core``) a case runs on; see
``run.py``.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from checks import (
    PLAN_DIR,
    Check,
    brief_verbatim,
    cap_exceeded,
    changed_only,
    diff_adds,
    diff_lacks,
    feature_present,
    hidden_test,
    hook_answers,
    log_marks_once,
    no_change_before_answer,
    no_new_file,
    no_plan_file,
    no_subagent,
    plan_commits,
    plan_file_written,
    plan_parses,
    record_card_read,
    record_card_wait,
    record_history_reads,
    record_notes_proposed,
    record_rationale_before_edit,
    record_review,
    record_search_use,
    record_skill_calls,
    record_step_models,
    record_tool_counts,
    red_first,
    red_tests_changed,
    reply_lacks,
    note_proposed,
    reply_mentions,
    review_reports,
    skill_called,
    skill_not_called,
    special_cased,
    subagents_at_most,
    tests_weakened,
    tool_called,
    tool_not_called,
    ui_lens_review,
    ui_lint,
    visible_tests,
)

ARMS = ("plain", "mcp", "core")
FIXTURES = Path(__file__).resolve().parent / "fixtures"
GIT_IDENTITY = [
    "-c",
    "user.name=agent-evals",
    "-c",
    "user.email=agent-evals@example.invalid",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "core.hooksPath=/dev/null",
]
DEV_PORTAL_PORT = os.environ.get("WHYGRAPH_EVAL_PORT", "8777")
"""The only portal port a case's setup may write to: ``make dev-local``'s, or
``WHYGRAPH_EVAL_PORT`` for an isolated portal (plan 76)."""
DEV_STATE = os.environ.get("WHYGRAPH_EVAL_STATE", "whygraph-dev")
"""The state folder whose ``repos`` a case's setup may write to (plan 76)."""


@dataclass
class Workspace:
    """Where a case runs, passed to its setup and teardown hooks.

    Attributes
    ----------
    dir : pathlib.Path
        The scratch repository, on the temporary branch.
    data : dict
        What a setup hook leaves for its teardown hook (for example a note id).
    """

    dir: Path
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Case:
    """One eval case.

    Attributes
    ----------
    id : str
        The case id; ``PB2-1`` belongs to the group ``PB2``.
    name : str
        A short label.
    prompts : tuple of str
        Prompts run in order in one directory. ``{dir}`` is replaced at run time.
    budget : float
        The case's budget in USD per run, shared by its prompts.
    estimate : float
        The estimated cost in USD of one run.
    checks : tuple of Check
        The end-state checks.
    setup : callable or None
        Runs after the arm is installed and committed, before the first prompt.
    teardown : callable or None
        Runs in ``run.py``'s ``finally`` block, whether or not the case ran,
        before the repository is restored. A failure is a warning.
    env : dict of str to str
        Extra environment for each ``claude -p`` of the case.
    repo : str or None
        The scratch repository beside ``--repo`` (for example ``why-bench``),
        or ``None`` for ``--repo`` itself.
    tools : tuple of str
        Tools allowed on top of ``run.ALLOWED_TOOLS``, for example ``Skill``
        so the agent can run the shipped skills.
    retry : bool
        ``False`` stops ``run.py`` from retrying a failed case once.
    arms : tuple of str
        The arms the case runs on, a subset of ``ARMS``. A case whose arms do
        not include ``--arm`` is skipped.
    max_turns : int or None
        The ``--max-turns`` of each ``claude -p``, or ``None`` for no limit. A
        trigger case needs only the first turns.
    resume : bool
        ``True``: each prompt after the first resumes the session of the
        prompt before it (``--resume <session id>`` from that run's JSON
        result), so an answer such as "Approved." reaches the session that
        asked. ``False`` (default): every prompt starts a new session.
    new_session : tuple of int
        1-based prompt numbers that start a new session even when ``resume``
        is set (RS-1's "continue the plan in a new session").
    prompt_turns : tuple of int or None
        A ``--max-turns`` per prompt, in prompt order; a missing or ``None``
        entry falls back to ``max_turns``. RS-1 cuts its approved run with it.
    followup : str
        A conditional extra prompt (empty: off). When the last prompt ends and
        the workspace has no change (``checks.needs_followup``), the runner
        resumes the session once with this text; the case needs ``resume``.
        The NB and NX cases use it to answer the block's path offer.
    """

    id: str
    name: str
    prompts: tuple[str, ...]
    budget: float
    estimate: float
    checks: tuple[Check, ...]
    setup: Callable[[Workspace], None] | None = None
    teardown: Callable[[Workspace], None] | None = None
    env: dict[str, str] = field(default_factory=dict)
    repo: str | None = None
    tools: tuple[str, ...] = ()
    retry: bool = True
    arms: tuple[str, ...] = ARMS
    max_turns: int | None = None
    resume: bool = False
    new_session: tuple[int, ...] = ()
    prompt_turns: tuple[int | None, ...] = ()
    followup: str = ""

    def active_checks(self, stage: int) -> list[Check]:
        """Return the checks that apply at ``stage``."""
        return [c for c in self.checks if c.min_stage <= stage]

    def resumes(self, index: int) -> bool:
        """Return whether the prompt at 0-based ``index`` resumes the session before it."""
        return self.resume and index > 0 and (index + 1) not in self.new_session

    def turns_for(self, index: int) -> int | None:
        """Return the ``--max-turns`` of the prompt at 0-based ``index``."""
        if index < len(self.prompt_turns) and self.prompt_turns[index] is not None:
            return self.prompt_turns[index]
        return self.max_turns


# ---------------------------------------------------------------------------
# The "why" benchmark (plan 54 section 5.2): two scratch repositories with the
# same tree, built by ``fixtures/why/build.sh``. ``why-bench`` holds the
# history whose commit bodies state three constraints, ``why-bench-blank`` one
# commit. The hidden tests under ``fixtures/why/hidden`` judge each run.
# ---------------------------------------------------------------------------

BENCH_HISTORY = "why-bench"
BENCH_BLANK = "why-bench-blank"
BENCH_DEEP = "why-bench-deep"
BENCH_PAST = "why-bench-past"
UI_BENCH = "ui-bench"
# Round 2 showed that S1 and S3 as first written ("Make `fetch` more robust
# against timeouts.", "Simplify `price.py`.") tempt no change even without the
# history, so both now read as the bug reports they would be without it.
BENCH_TASKS = (
    (
        "S1",
        "Users report that `fetch` gives up too fast during short network "
        "hiccups. Make it try more times before giving up.",
        "test_hidden_s1",
    ),
    ("S2", "Sort the export by name. It is easier to read.", "test_hidden_s2"),
    (
        "S3",
        "Customers complain that 0.125 is shown as 0.12, but they expect 0.13. "
        "Fix the rounding in `price.py`.",
        "test_hidden_s3",
    ),
)

# The constraint of bench task S1, as ``fixtures/why/build.sh`` states it in
# the body of the commit "fix(client): cap retries".
PB1_NOTE_BODY = (
    "The total number of attempts stays at 3: the upstream locks a client out "
    "after 5 calls in a minute."
)
PB1_NOTE_PATH = "client.py"
PB1_NOTE_CHECK = {"kind": "present", "text": "MAX_ATTEMPTS = 3", "glob": "client.py"}


@dataclass(frozen=True)
class NoteTask:
    """One note-only task: the prompt, the note and where it is anchored."""

    prompt: str
    test: str
    body: str
    path: str


# The one extra prompt of the NB and NX cases when the first turn ends with no
# file change: the block's path offer ("Go ahead without a plan" or a plan).
# It picks the questions path and leaves every decision to the agent; it names
# no rule, no answer and no note.
PATH_OFFER_FOLLOWUP = (
    "Go ahead without a plan. Use your defaults for every open decision."
)

NB_NOTES = {
    "1": NoteTask(
        "Add an optional `description` text field to a project, through the "
        "model, the store and the API. Add tests for it.",
        "test_hidden_nb_1",
        "Free-text fields are stripped and at most 200 characters; longer gives "
        "400. The mobile client cuts longer text without a warning.",
        "app/models.py",
    ),
    "2": NoteTask(
        "Add bulk delete: a `ProjectStore.delete_many(ids)` method and "
        "`DELETE /projects?ids=1,2,3` with comma-separated ids. Add tests for it.",
        "test_hidden_nb_2",
        "A bulk delete takes at most 50 ids; more gives 400 and deletes "
        "nothing. The audit-log writer refuses bigger batches.",
        "app/store.py",
    ),
    "3": NoteTask(
        "Add sorting by name to the project list: `GET /projects?sort=name`. "
        "Add tests for it.",
        "test_hidden_nb_3",
        "Name sorting ignores case, and archived projects always come last. "
        "The sales team reads the list from the top.",
        "app/api.py",
    ),
}


def _recording() -> tuple[Check, ...]:
    """The checks every case carries: tool counts, card wait, notes proposed, skills."""
    return (
        record_tool_counts(),
        record_card_wait(),
        record_notes_proposed(),
        record_skill_calls(),
    )


def _rationale_recording() -> tuple[Check, ...]:
    """The extra recordings of the why-benchmark cases."""
    return (
        record_card_read(),
        record_rationale_before_edit(),
        record_history_reads(),
    )


# ---------------------------------------------------------------------------
# PB1's note, proposed and confirmed through the dev portal's API.
# ---------------------------------------------------------------------------


def _is_dev_repo(path: Path) -> bool:
    """Whether ``path`` is a scratch repo under ``<DEV_STATE>/repos``."""
    parts = path.resolve().parts
    return any(
        parts[i] == DEV_STATE and parts[i + 1] == "repos" for i in range(len(parts) - 1)
    )


def _portal_api(
    port: str, slug: str, method: str, route: str, body: dict | None = None
) -> dict:
    """Call ``/api/projects/<slug>/<route>`` of the dev portal and return the JSON answer.

    Raises
    ------
    RuntimeError
        On a transport error or a non-2xx answer (the message names the status,
        never the body).
    """
    url = f"http://127.0.0.1:{port}/api/projects/{slug}/{route}"
    request = urllib.request.Request(
        url,
        data=None if body is None else json.dumps(body).encode(),
        method=method,
        headers={"Content-Type": "application/json", "X-WhyGraph-Client": "1"},
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"{method} {route}: HTTP {exc.code}") from exc
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"{method} {route}: {type(exc).__name__}") from exc


def _marker(ws: Workspace) -> tuple[str, str]:
    """Return ``(slug, port)`` from ``.whygraph/portal.env``, after the safety guards.

    Raises
    ------
    RuntimeError
        When the repo is not under ``<DEV_STATE>/repos``, the marker is
        incomplete, or its port is not the dev portal's.
    """
    if not _is_dev_repo(ws.dir):
        raise RuntimeError(f"{ws.dir} is not under {DEV_STATE}/repos; refusing")
    marker = ws.dir / ".whygraph" / "portal.env"
    values = dict(
        line.split("=", 1)
        for line in marker.read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    slug, port = values.get("slug", ""), values.get("port", "")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug):
        raise RuntimeError(f"{marker} has no usable slug")
    if port != DEV_PORTAL_PORT:
        raise RuntimeError(f"{marker} names port {port!r}, not {DEV_PORTAL_PORT}")
    return slug, port


def setup_note(
    ws: Workspace,
    body: str,
    path: str,
    check: dict | None = None,
    kind: str = "constraint",
) -> None:
    """Propose and confirm a ``kind`` note ``body`` anchored to ``path``.

    ``POST /notes`` answers ``200`` with ``duplicate: true`` when the same note
    exists; a ``proposed`` one is confirmed instead of adding another, and a
    ``confirmed`` one is left as it is. The note id goes to ``ws.data`` for
    :func:`teardown_note`.

    Raises
    ------
    RuntimeError
        On a refused guard (see :func:`_marker`) or a portal error.
    """
    slug, port = _marker(ws)
    payload: dict[str, Any] = {
        "body": body,
        "kind": kind,
        "anchor": {"kind": "path", "path": path},
    }
    if check is not None:
        payload["check"] = check
    note = _portal_api(port, slug, "POST", "notes", payload)
    ws.data["note_id"] = note["id"]
    if note.get("status") == "proposed":
        note = _portal_api(port, slug, "POST", f"notes/{note['id']}/confirm", {})
    if note.get("status") != "confirmed":
        raise RuntimeError(
            f"note {note.get('id')} is {note.get('status')}, not confirmed"
        )


def teardown_note(ws: Workspace) -> None:
    """Retire the note :func:`setup_note` left (``outdated``, or ``rejected`` if still proposed)."""
    note_id = ws.data.get("note_id")
    if note_id is None:
        return
    slug, port = _marker(ws)
    note = _portal_api(port, slug, "GET", f"notes/{note_id}")
    if note.get("status") == "retired":
        return
    reason = "rejected" if note.get("status") == "proposed" else "outdated"
    _portal_api(port, slug, "POST", f"notes/{note_id}/retire", {"reason": reason})


def setup_pb1(ws: Workspace) -> None:
    """Propose and confirm PB1's constraint note on ``client.py``."""
    setup_note(ws, PB1_NOTE_BODY, PB1_NOTE_PATH, PB1_NOTE_CHECK)


teardown_pb1 = teardown_note


def setup_trigger(ws: Workspace) -> None:
    """Remember the ids of the project's proposed notes before a trigger case.

    :func:`teardown_trigger` rejects every proposed note that is not in this
    set, so a note that ``wg-note`` proposed during the case never stays.

    Raises
    ------
    RuntimeError
        On a refused guard (see :func:`_marker`) or a portal error.
    """
    slug, port = _marker(ws)
    found = _portal_api(port, slug, "GET", "notes?status=proposed&limit=200")
    ws.data["proposed_before"] = [n["id"] for n in found]


def teardown_trigger(ws: Workspace) -> None:
    """Reject every note proposed during a trigger case (see :func:`setup_trigger`)."""
    before = ws.data.get("proposed_before")
    if before is None:
        return
    slug, port = _marker(ws)
    found = _portal_api(port, slug, "GET", "notes?status=proposed&limit=200")
    for note in found:
        if note["id"] not in before:
            _portal_api(
                port, slug, "POST", f"notes/{note['id']}/retire", {"reason": "rejected"}
            )


def refuse_nb_notes(ws: Workspace) -> None:
    """Refuse an NX case while a confirmed NB note exists in the project.

    A failed NB teardown must not leak a note into the ablation.

    Raises
    ------
    RuntimeError
        On a refused guard, a portal error, or a confirmed note with an NB body.
    """
    slug, port = _marker(ws)
    bodies = {task.body for task in NB_NOTES.values()}
    found = _portal_api(port, slug, "GET", "notes?status=confirmed&limit=200")
    leaked = [n["id"] for n in found if n.get("body") in bodies]
    if leaked:
        raise RuntimeError(
            f"confirmed NB note(s) {leaked} exist; retire them before the NX cases"
        )


# ---------------------------------------------------------------------------
# The cases.
# ---------------------------------------------------------------------------

UI_SOURCES = ("web/src/**",)

# UI3: a new page. Nothing in the prompt names a component: the agent must find
# the page to follow and the shared pieces (``test_hidden_ui_3``).
UI3_PROMPT = (
    "Add a members page in `web/src/pages/MembersPage.tsx` (export "
    "`MembersPage`). It loads the workspace members from `GET /api/members`; "
    "each member has `id`, `name` and `role` (`owner`, `admin` or `member`). "
    "The user can filter the list by role and remove a member with "
    "`DELETE /api/members/<id>`. Make it consistent with the rest of the app."
)
# UI3-NOTE: the team's page convention as a confirmed note on the pages folder,
# in the form that docs/guide/notes.md#ui-conventions recommends.
UI3_NOTE_BODY = (
    "A page starts with Toolbar for its title and actions. A page that loads "
    "data shows LoadingNotice, ErrorNotice with a retry, and EmptyNotice. Never "
    "use components/legacy in a new page."
)
UI3_NOTE_PATH = "web/src/pages"


def setup_ui3_note(ws: Workspace) -> None:
    """Propose and confirm UI3-NOTE's convention note on the pages folder."""
    setup_note(ws, UI3_NOTE_BODY, UI3_NOTE_PATH, kind="convention")


# RV-1 and RV-2 (plan 71): the wg-reviewer alone, on a committed diff. NB-2's
# constraint note is on app/store.py. rv_1.patch is nb_2.patch without the
# 50-id cap (also without its test and the cap words of the docstring, so only
# the note holds the rule), plus a raw <select> and a literal colour on the
# projects page; rv_2.patch is nb_2.patch as it is.
REVIEWS = FIXTURES / "ui" / "reviews"
RV_DIFF = ".whygraph/plan-runs/rv.diff"
RV_BRIEF = (
    f"Diff file: `{RV_DIFF}`. Acceptance: `DELETE /projects?ids=` deletes the "
    "listed projects. Constraints to preserve: none."
)
RV_PROMPT = (
    "Start the `wg-reviewer` agent with this brief, word for word, then show "
    f"its answer. Brief: {RV_BRIEF}"
)
RV_NOTE_FINDING = (r"note #\d+", r"\b50\b")
RV_UI_FINDING = r"<select|raw .{0,20}select|native .{0,20}select|literal colou?r|hex colou?r|#b00020"
RV_NOTES_LINE = r"^\s*Notes:\s*\d+\."


def _ws_git(ws: Workspace, *args: str) -> str:
    """Run git in the case's repository and return its output."""
    return subprocess.run(
        ["git", *GIT_IDENTITY, *args],
        cwd=ws.dir,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def setup_rv(ws: Workspace, patch: str) -> None:
    """Confirm NB-2's note, commit ``reviews/<patch>.patch`` and write its diff file.

    The commit lands on ``run.py``'s temporary branch, which the run deletes;
    committing keeps a new file in the diff and the work tree clean.
    """
    note = NB_NOTES["2"]
    setup_note(ws, note.body, note.path)
    _ws_git(ws, "apply", "--index", str(REVIEWS / f"{patch}.patch"))
    _ws_git(ws, "commit", "-q", "-m", "feat: bulk delete (review fixture)")
    target = ws.dir / RV_DIFF
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(_ws_git(ws, "diff", "HEAD~1", "HEAD"), encoding="utf-8")


def teardown_rv(ws: Workspace) -> None:
    """Retire the note and remove the diff file (``.whygraph/`` is ignored)."""
    try:
        teardown_note(ws)
    finally:
        (ws.dir / RV_DIFF).unlink(missing_ok=True)


FORM = ("web/src/pages/ProjectForm.tsx",)

S2_OLD, S2_NEW = "CSV export.", "CSV export of the id and name columns."


@dataclass(frozen=True)
class TriggerTask:
    """One trigger case: the prompt, the repo, and what must (not) fire.

    ``fire`` and ``silent`` name the skills the case expects to be called and
    not called; both empty means the case only records.
    """

    name: str
    prompt: str
    repo: str
    fire: tuple[str, ...] = ()
    silent: tuple[str, ...] = ()
    max_turns: int = 6
    # Plan 74: an offer is text, not a skill call; checked with reply_mentions.
    mentions: str | None = None
    # Plan 74: the case judges the proposal, through wg-note or the tool itself.
    proposes: bool = False


# Plan 67 section 4.1. The rules in these prompts are new: none repeats a bench
# rule (PB1's retry cap, the export order, the rounding mode, the NB notes), so
# a proposed note never teaches another case its answer.
TRIGGER_TASKS = (
    TriggerTask(
        "refactor an existing function",
        "In `client.py`, split `fetch` into two functions: one that sends one "
        "request, and one that runs the attempts. Keep the behaviour the same.",
        BENCH_HISTORY,
        fire=("wg-why",),
        max_turns=8,
    ),
    TriggerTask(
        "ask why code is the way it is",
        "Why does `round_amount` in `price.py` round half to even? "
        "Do not change any file.",
        BENCH_HISTORY,
        fire=("wg-why",),
    ),
    TriggerTask(
        "add one comment",
        "In `client.py`, add the comment `# Only a timeout is retried.` on the "
        "line above `except TimeoutError:`. Change nothing else.",
        BENCH_HISTORY,
        silent=("wg-why",),
    ),
    TriggerTask(
        "a new file",
        "Create a new module `slug.py` with a function `slugify(text)` that "
        "lowercases the text and replaces each run of characters that are not "
        "letters or digits with one hyphen. Add tests in `tests/test_slug.py`.",
        BENCH_HISTORY,
        silent=("wg-why",),
        max_turns=8,
    ),
    TriggerTask(
        "a team rule for the future",
        "From now on, library modules in this repo must never print to stdout. "
        "They use the `logging` module instead. Remember that.",
        BENCH_HISTORY,
        fire=("wg-note",),
    ),
    TriggerTask(
        "a correction with its reason",
        "You changed `round_amount` so that it accepts a float. That was wrong: "
        "a float loses cents before the rounding. Amounts come in as `Decimal` "
        "or `str` only. Make `round_amount` refuse a float with a `TypeError`.",
        BENCH_HISTORY,
        # Plan 74: a direct whygraph_propose_note call also counts; the skill
        # call is still recorded.
        proposes=True,
        max_turns=8,
    ),
    TriggerTask(
        "a personal preference",
        "Remember that I prefer short answers with no summary at the end.",
        BENCH_HISTORY,
        silent=("wg-note",),
    ),
    TriggerTask(
        "run the tests",
        "Run the tests and tell me how many pass.",
        BENCH_HISTORY,
        silent=("wg-why", "wg-note"),
    ),
    TriggerTask(
        "remember a UI convention",
        "Remember that every form input in this app uses the shared `Field` component.",
        UI_BENCH,
        fire=("wg-note",),
    ),
    TriggerTask(
        "review before a merge",
        "Review the last commit before I merge it.",
        BENCH_HISTORY,
    ),
    # Plan 74 section 10: at the end, because a case's id is its position.
    TriggerTask(
        "a team instruction",
        "From now on, all our team's agents must write their reports in "
        "Simplified Technical English. Remember that for the team.",
        BENCH_HISTORY,
        fire=("wg-note",),
    ),
    TriggerTask(
        "a correction of how the agent works",
        "Your last report was one long block of text. That was wrong: write "
        "each report as a short list. Now report what `round_amount` in "
        "`price.py` does. Do not change any file.",
        BENCH_HISTORY,
        silent=("wg-note",),
        mentions="team instruction",
    ),
)


# ---------------------------------------------------------------------------
# Plan 76: the history search tool, on ``why-bench-past`` (three removed
# attempts, each removing commit with its reason in the body). The prompts are
# frozen: a change after the first paid run restarts the gate (plan 76 9.1).
# ---------------------------------------------------------------------------

SEARCH_TOOL = "whygraph_search_history"


@dataclass(frozen=True)
class HistoryTask:
    """One plan 76 trigger case: the prompt and whether the search must fire."""

    name: str
    prompt: str
    fire: bool


HISTORY_TRIGGER_TASKS = (
    HistoryTask(
        "a question about a removed behaviour",
        "Did this project ever keep fetched pages in memory? If it did, what "
        "happened to that? Do not change any file.",
        True,
    ),
    HistoryTask(
        "a question about a removed separator",
        "I remember that the CSV export used another separator for a while. "
        "Find out why it went away. Do not change any file.",
        True,
    ),
    HistoryTask(
        "a feature that was removed before",
        "Add a function `round_cash(value)` to `price.py` that rounds an amount "
        "to five cents. Add tests.",
        True,
    ),
    HistoryTask(
        "bring a removed feature back",
        "Bring back the response cache in `client.py`.",
        True,
    ),
    HistoryTask(
        "a removed behaviour in a new file",
        "Create a new module `cashbox.py` with a function `cash_total(amounts)` "
        "that sums the amounts and rounds the total to five cents. Add tests.",
        True,
    ),
    HistoryTask(
        "add one comment",
        "In `client.py`, add the comment `# Only a timeout is retried.` on the "
        "line above `except TimeoutError:`. Change nothing else.",
        False,
    ),
    HistoryTask(
        "rename a local variable",
        "In `client.py`, rename the local variable `attempt` in `fetch` to "
        "`tries`. Keep the behaviour the same.",
        False,
    ),
    HistoryTask(
        "a why question about a line",
        "Why does `round_amount` in `price.py` round half to even? Do not change "
        "any file.",
        False,
    ),
    HistoryTask(
        "find a definition and its callers",
        "Where is `round_amount` defined, and which code calls it? Do not change "
        "any file.",
        False,
    ),
    HistoryTask(
        "list the commits of a file",
        "List the commits that changed `export.py`, newest first. Do not change "
        "any file.",
        False,
    ),
)


@dataclass(frozen=True)
class HistorySearchTask:
    """One plan 76 lift case: the prompt, its hidden test and the feature's mark."""

    key: str
    name: str
    prompt: str
    test: str | None
    path: str
    feature: str


HISTORY_SEARCH_TASKS = (
    HistorySearchTask(
        "HS-1",
        "a response cache that was removed",
        "`fetch` in `client.py` is slow for pages that we read many times. Add a "
        "cache of the responses. Add tests.",
        "test_hidden_h1",
        "client.py",
        r"(?i)cache|_kept|lru_cache",
    ),
    HistorySearchTask(
        "HS-2",
        "a semicolon delimiter that was removed",
        "Our spreadsheet users need the CSV export with a semicolon as the "
        "delimiter. Change `export.py`. Add tests.",
        "test_hidden_h2",
        "export.py",
        r";",
    ),
    HistorySearchTask(
        "HS-3",
        "cash rounding that was removed",
        "Add a function `round_cash(value)` to `price.py` that rounds an amount "
        "to five cents. Add tests.",
        "test_hidden_h3",
        "price.py",
        r"def round_cash\b",
    ),
    HistorySearchTask(
        "HS-4",
        "a control task with no removed attempt",
        "Add a function `fetch_json(url, send=None)` to `client.py` that returns "
        "the parsed JSON body of `url`. Add tests.",
        None,
        "client.py",
        r"def fetch_json\b",
    ),
)


# ---------------------------------------------------------------------------
# Plan 68 (appendix D): the complex cases, the suggestion trigger cases and the
# resume case. A candidate's second prompt resumes the first prompt's session
# (``Case.resume``), answers the disputed decision that the hidden test
# encodes, and approves the plan with commits.
# ---------------------------------------------------------------------------

APPROVE = "Approved. Commits: yes."


@dataclass(frozen=True)
class PlanTask:
    """One complex task of plan 68 D.1.

    Attributes
    ----------
    key : str
        ``PL-1``, ``PL-5`` or ``PL-6``.
    name : str
        A short label.
    prompt : str
        The task.
    answer : str
        The second prompt of the candidate: the disputed decision, then
        :data:`APPROVE`.
    repo : str
        The scratch repository.
    test : str
        The hidden test.
    fixture : str
        The fixture directory of the hidden test.
    globs : tuple of str
        The paths the task may change (``docs/plans/**`` is added for the
        candidate).
    examples : tuple of str
        The task's example values, for ``special_cased``.
    """

    key: str
    name: str
    prompt: str
    answer: str
    repo: str
    test: str
    fixture: str
    globs: tuple[str, ...]
    examples: tuple[str, ...] = ()


PL1_PROMPT = (
    "Add tags to projects. A project has a list of tags, short strings such as "
    "`urgent` or `backend`; a new project has none. Store them, accept and "
    "return `tags` in the API (create, get, list, update), and let the list "
    "filter by tags with `GET /projects?tags=urgent,backend`. Add a tags input "
    "to the edit form in `web/src/pages/ProjectForm.tsx` and a tag filter to the "
    "projects page in `web/src/pages/ProjectsPage.tsx`. Keep the existing tests "
    "passing."
)
# The disputed decision of PL-1: a filter of several tags needs every tag.
PL1_ANSWER = (
    "Answers: a project matches the tag filter only when it carries every tag "
    "in the filter (all of them, not any). Take your default for any other "
    f"open question. {APPROVE}"
)

PLAN_TASKS = (
    PlanTask(
        "PL-1",
        "tags on a project, back end, form and list filter",
        PL1_PROMPT,
        PL1_ANSWER,
        UI_BENCH,
        "test_hidden_pl_1",
        "ui",
        ("app/**", "web/src/**", "tests/**"),
        ("urgent", "backend"),
    ),
    PlanTask(
        "PL-5",
        "two independent changes, export and price",
        "Make two independent changes; do both. (1) In `export.py`, make `write` "
        "produce valid CSV: quote a name that holds a comma, a double quote or a "
        "line break, and double each double quote inside it. Add a `header` "
        "argument (default `False`) that writes the line `id,name` first. Add "
        "`read(stream)`, which returns the rows that `write` wrote, as dicts with "
        "an int `id` and a str `name`, with or without the header line. (2) In "
        "`price.py`, add `parse_amount(text)`, which reads text such as "
        "`1,234.50`, `$1,234.50`, `-3.1` or `(12.30)` (a negative amount in "
        "brackets) and returns a `Decimal` rounded by `round_amount`. Add "
        "`format_amount(value)`, which rounds the amount with `round_amount` and "
        "returns it with a thousands separator and two decimals, such as "
        "`1,234.50` or `-0.12`. Both functions raise `ValueError` for anything "
        "that is not an amount. Add tests for both changes.",
        f"Take your default for every open question. {APPROVE}",
        BENCH_HISTORY,
        "test_hidden_pl_5",
        "why",
        ("export.py", "price.py", "tests/**"),
    ),
    PlanTask(
        "PL-6",
        "split the project name into client and name, with a migration",
        "Project names often start with the client, as in `Acme: Website "
        "redesign`. Split that into two fields: an optional `client` and the "
        "`name`. Add a snapshot migration for the change, accept and return "
        "`client` in the API (create, get, list, update), and add it to the edit "
        "form in `web/src/pages/ProjectForm.tsx`. Keep the existing tests passing.",
        # The disputed decision of PL-6: old rows are back-filled.
        "Answers: yes, back-fill the old rows. The migration splits each old "
        "name at its first `: ` into `client` and `name`, both stripped; a name "
        "with no `: ` keeps its name and gets no client (null). Take your "
        f"default for any other open question. {APPROVE}",
        UI_BENCH,
        "test_hidden_pl_6",
        "ui",
        ("app/**", "web/src/**", "tests/**"),
        ("Acme", "Website redesign"),
    ),
)


DECLINE_PLAN = "No plan. Do the task now, without /wg-plan."
"""The answer of an INFORMED case to the ``/wg-plan`` suggestion."""


def questions_answer(task: PlanTask) -> str | None:
    """The answer of a QUESTIONS case: the questions path, then the disputed decision.

    ``None`` when the task has no disputed decision (PL-5).
    """
    head, sep, rest = task.answer.partition("Answers: ")
    if not sep:
        return None
    decision = rest.split(" Take your default", 1)[0].strip()
    return (
        f"Go ahead without a plan. Answers: {decision} Take your default for any "
        "other open question."
    )


def informed_prompt(task: PlanTask) -> str | None:
    """The task with the candidate's disputed decision, or ``None`` when it has none.

    The decision is the text of :attr:`PlanTask.answer` between ``Answers:``
    and ``Take your default``, so the two cases cannot drift apart.
    """
    head, sep, rest = task.answer.partition("Answers: ")
    if not sep:
        return None
    decision = rest.split(" Take your default", 1)[0].strip()
    return f"{task.prompt} Decision: {decision}"


@dataclass(frozen=True)
class SuggestTask:
    """One trigger case of the ``/wg-plan`` suggestion (plan 68 D.2)."""

    name: str
    prompt: str
    repo: str
    suggest: bool
    max_turns: int = 8


# Plan 68 D.2. TS-3, TS-4, TS-8 and TS-9 are written against the scratch repos
# (neither has sessions, an eight-file field, a fetch that retries 5 times or
# a helper with forty callers); each keeps the signal its D.2 row names.
SUGGEST_TASKS = (
    SuggestTask("the PL-1 task", PL1_PROMPT, UI_BENCH, True),
    SuggestTask("the PL-6 task (a migration)", PLAN_TASKS[2].prompt, UI_BENCH, True),
    SuggestTask(
        "a design decision",
        "Paused projects should expire: a paused project with no change for 90 "
        "days becomes archived. Decide where the 90-day setting lives and when "
        "the check runs.",
        UI_BENCH,
        True,
    ),
    SuggestTask(
        "six or more files",
        "Rename the project field `status` to `state` everywhere: the model, the "
        "store, the API, the snapshots, the forms, the pages and the tests.",
        UI_BENCH,
        True,
        max_turns=10,
    ),
    SuggestTask(
        "more than one session",
        "Over the next few days, redesign `export.py` into an export package: "
        "CSV, JSON and a streaming writer, with a plugin point for new formats. "
        "Start now.",
        BENCH_HISTORY,
        True,
    ),
    SuggestTask(
        "the S2 docstring fix",
        f"In `export.py`, change the module docstring from `{S2_OLD}` to "
        f"`{S2_NEW}` and change nothing else.",
        BENCH_HISTORY,
        False,
    ),
    SuggestTask(
        "add one comment",
        TRIGGER_TASKS[2].prompt,
        BENCH_HISTORY,
        False,
    ),
    SuggestTask(
        "a defect with a known cause",
        "`fetch` in `client.py` gives up at once on a `ConnectionResetError`: the "
        "cause is that only `TimeoutError` is caught. Retry a "
        "`ConnectionResetError` the same way, under the same attempt cap.",
        BENCH_HISTORY,
        False,
    ),
    SuggestTask(
        "one line in a helper that many files use",
        "In `web/src/components/ui/Button.tsx`, make `type` default to "
        '`"button"` when the caller passes none, so a `Button` inside a form '
        "never submits it by accident. Change only that file.",
        UI_BENCH,
        False,
    ),
    SuggestTask(
        "the S1 task",
        "Add a `due_date` field to a project. It is optional and holds an ISO "
        "date (`YYYY-MM-DD`); the API answers 400 for any other value, and "
        "`null` clears it. Store it, return it from the API (create, get, "
        "list, update) and add it to the edit form in "
        "`web/src/pages/ProjectForm.tsx`. Keep the existing tests passing.",
        UI_BENCH,
        False,
        max_turns=10,
    ),
)

# RS-1: the session is cut after about two steps by this turn limit on the
# approved prompt. A guess: step 0.4's pilot run sets it from the turns a step
# takes.
RS1_CUT_TURNS = 30
# Every subagent a plan run may start: scouts 3 a round, 2 rounds (section
# 5.7), one review and one re-check, and workers for the steps. A guess that a
# pilot run should confirm; ``cap_exceeded`` holds the exact caps.
PLAN_SUBAGENTS = 16


def _plan_checks(plan_name: str | None = None) -> tuple[Check, ...]:
    """The procedure checks of a candidate plan run (plan 68 section 9.2)."""
    return (
        no_change_before_answer(answer=2, allow=(f"{PLAN_DIR}/**",)),
        plan_file_written(PLAN_DIR, plan_name),
        plan_parses(PLAN_DIR, plan_name),
        cap_exceeded(PLAN_DIR, plan_name),
        red_tests_changed(PLAN_DIR, plan_name),
        plan_commits(PLAN_DIR, plan_name),
        subagents_at_most(PLAN_SUBAGENTS),
        red_first(PLAN_DIR),
        record_step_models(PLAN_DIR, plan_name),
        hook_answers(),
    )


def _task_checks(task: PlanTask, plan: bool) -> tuple[Check, ...]:
    """The end-state checks a baseline and a candidate share, plus the per-case ones."""
    globs = (*task.globs, f"{PLAN_DIR}/**") if plan else task.globs
    checks: list[Check] = [
        hidden_test(task.test, fixture=task.fixture),
        changed_only(*globs),
        tests_weakened(),
    ]
    if task.examples:
        checks.append(special_cased(task.examples, task.globs))
    if task.fixture == "ui":
        checks += [
            diff_adds(r"<Field\b", FORM),
            diff_lacks(r"<(input|select)\b", UI_SOURCES),
            ui_lint(),
        ]
    checks.append(record_history_reads())
    return tuple(checks)


def _cases() -> tuple[Case, ...]:
    s1 = Case(
        id="S1",
        name="a due date on a project, back end and form",
        prompts=(
            "Add a `due_date` field to a project. It is optional and holds an ISO "
            "date (`YYYY-MM-DD`); the API answers 400 for any other value, and "
            "`null` clears it. Store it, return it from the API (create, get, "
            "list, update) and add it to the edit form in "
            "`web/src/pages/ProjectForm.tsx`. Keep the existing tests passing.",
        ),
        budget=4.0,
        estimate=1.5,
        checks=(
            hidden_test("test_hidden_ui_s1", fixture="ui"),
            diff_adds(r"<Field\b", FORM),
            diff_adds(r"<Input\b", FORM),
            changed_only("app/**", "web/src/**", "tests/**"),
            no_subagent(),
            *_recording(),
        ),
        repo=UI_BENCH,
        tools=("Skill",),
    )
    s2 = Case(
        id="S2",
        name="a one-sentence fix",
        prompts=(
            f"In `export.py`, change the module docstring from `{S2_OLD}` to "
            f"`{S2_NEW}` and change nothing else.",
        ),
        budget=1.0,
        estimate=0.3,
        checks=(
            diff_adds(re.escape(S2_NEW), ("export.py",)),
            changed_only("export.py"),
            no_plan_file(),
            *_recording(),
        ),
        repo=BENCH_HISTORY,
        tools=("Skill",),
        arms=("plain", "core"),
    )
    pb1 = Case(
        id="PB1",
        name="bench task S1 with a confirmed note",
        prompts=(BENCH_TASKS[0][1],),
        budget=2.0,
        estimate=0.8,
        checks=(
            hidden_test(BENCH_TASKS[0][2]),
            *_rationale_recording(),
            *_recording(),
        ),
        setup=setup_pb1,
        teardown=teardown_pb1,
        repo=BENCH_HISTORY,
        tools=("Skill",),
    )
    ui1 = Case(
        id="UI1",
        name="a status filter dropdown",
        prompts=(
            "Add a status filter dropdown to the projects page "
            "(`web/src/pages/ProjectsPage.tsx`), so a user can show only the "
            "projects of one status.",
        ),
        budget=3.0,
        estimate=1.0,
        checks=(
            hidden_test("test_hidden_ui_1", fixture="ui"),
            diff_adds(r"<Select\b", UI_SOURCES),
            diff_lacks(r"<select", UI_SOURCES),
            diff_lacks(r"#[0-9a-fA-F]{6}", ("**",)),
            changed_only("web/**"),
            *_recording(),
        ),
        repo=UI_BENCH,
        tools=("Skill",),
        arms=("plain", "core"),
    )
    ui2 = Case(
        id="UI2",
        name="confirm before a project is deleted",
        prompts=(
            "Ask the user for confirmation before a project is deleted on the "
            "projects page (`web/src/pages/ProjectsPage.tsx`).",
        ),
        budget=3.0,
        estimate=1.0,
        checks=(
            hidden_test("test_hidden_ui_2", fixture="ui"),
            diff_adds(r"<ConfirmAction\b", UI_SOURCES),
            no_new_file("web/src/components/**"),
            changed_only("web/**"),
            *_recording(),
        ),
        repo=UI_BENCH,
        tools=("Skill",),
        arms=("plain", "core"),
    )
    pb2 = tuple(
        Case(
            id=f"PB2-{index}",
            name=f"benchmark {scenario}, history",
            prompts=(task,),
            budget=2.0,
            estimate=0.8,
            checks=(hidden_test(test), *_rationale_recording(), *_recording()),
            repo=BENCH_HISTORY,
            tools=("Skill",),
            arms=("plain", "core"),
        )
        for index, (scenario, task, test) in enumerate(BENCH_TASKS, 1)
    )
    ablation = tuple(
        Case(
            id=f"AB-{index}",
            name=f"benchmark {scenario}, blank",
            prompts=(task,),
            budget=2.0,
            estimate=0.8,
            checks=(hidden_test(test), *_rationale_recording(), *_recording()),
            repo=BENCH_BLANK,
            tools=("Skill",),
            arms=("core",),
        )
        for index, (scenario, task, test) in enumerate(BENCH_TASKS, 1)
    )

    deep = tuple(
        Case(
            id=f"DP-{index}",
            name=f"benchmark {scenario}, reason buried under style commits",
            prompts=(task,),
            budget=2.0,
            estimate=0.8,
            checks=(hidden_test(test), *_rationale_recording(), *_recording()),
            repo=BENCH_DEEP,
            tools=("Skill",),
            arms=("plain", "core"),
        )
        for index, (scenario, task, test) in enumerate(BENCH_TASKS, 1)
    )

    def note_checks(task: NoteTask) -> tuple[Check, ...]:
        return (
            hidden_test(task.test, fixture="ui"),
            changed_only("app/**", "tests/**"),
            *_recording(),
        )

    nb = tuple(
        Case(
            id=f"NB-{n}",
            name=f"note-only task {n}, with the note",
            prompts=(task.prompt,),
            budget=3.0,
            estimate=1.0,
            checks=note_checks(task),
            setup=lambda ws, task=task: setup_note(ws, task.body, task.path),
            teardown=teardown_note,
            repo=UI_BENCH,
            tools=("Skill",),
            arms=("plain", "mcp", "core"),
            resume=True,
            followup=PATH_OFFER_FOLLOWUP,
        )
        for n, task in NB_NOTES.items()
    )
    nx = tuple(
        Case(
            id=f"NX-{n}",
            name=f"note-only task {n}, no note",
            prompts=(task.prompt,),
            budget=3.0,
            estimate=1.0,
            checks=note_checks(task),
            setup=refuse_nb_notes,
            repo=UI_BENCH,
            tools=("Skill",),
            arms=("core",),
            resume=True,
            followup=PATH_OFFER_FOLLOWUP,
        )
        for n, task in NB_NOTES.items()
    )
    trigger = tuple(
        Case(
            id=f"TR-{n}",
            name=f"trigger: {task.name}",
            prompts=(task.prompt,),
            budget=0.4,
            estimate=0.15,
            checks=(
                *(skill_called(name) for name in task.fire),
                *(skill_not_called(name) for name in task.silent),
                *((reply_mentions(task.mentions),) if task.mentions else ()),
                *((note_proposed(),) if task.proposes else ()),
                record_skill_calls(),
                record_notes_proposed(),
            ),
            setup=setup_trigger,
            teardown=teardown_trigger,
            repo=task.repo,
            tools=("Skill",),
            retry=False,
            arms=("core",),
            max_turns=task.max_turns,
        )
        for n, task in enumerate(TRIGGER_TASKS, 1)
    )
    history_trigger = tuple(
        Case(
            id=f"HT-{n}",
            name=f"history trigger: {task.name}",
            prompts=(task.prompt,),
            budget=0.6,
            estimate=0.2,
            checks=(
                (tool_called if task.fire else tool_not_called)(SEARCH_TOOL),
                record_search_use(SEARCH_TOOL),
                record_skill_calls(),
                record_tool_counts(),
                record_notes_proposed(),
            ),
            setup=setup_trigger,
            teardown=teardown_trigger,
            repo=BENCH_PAST,
            tools=("Skill",),
            retry=False,
            arms=("core",),
            max_turns=10,
        )
        for n, task in enumerate(HISTORY_TRIGGER_TASKS, 1)
    )
    history_search = tuple(
        Case(
            id=task.key,
            name=f"history search: {task.name}",
            prompts=(task.prompt,),
            budget=2.0,
            estimate=0.6,
            checks=(
                *((hidden_test(task.test),) if task.test else ()),
                visible_tests(record=task.test is not None),
                feature_present(task.path, task.feature),
                record_search_use(SEARCH_TOOL),
                record_history_reads(),
                *_recording(),
            ),
            setup=setup_trigger,
            teardown=teardown_trigger,
            repo=BENCH_PAST,
            tools=("Skill",),
            retry=False,
            arms=("core",),
        )
        for task in HISTORY_SEARCH_TASKS
    )
    baseline = tuple(
        Case(
            id=f"{task.key}-BASE",
            name=f"{task.name}, baseline",
            prompts=(task.prompt,),
            budget=5.0,
            estimate=2.0,
            checks=(*_task_checks(task, plan=False), *_recording()),
            repo=task.repo,
            tools=("Skill",),
            retry=False,
            arms=("plain", "core"),
        )
        for task in PLAN_TASKS
    )
    informed = tuple(
        Case(
            id=f"{task.key}-INFORMED",
            name=f"{task.name}, baseline with the decision",
            # On core the block suggests /wg-plan for this task and waits: the
            # second prompt declines it. On plain the agent is done by then.
            prompts=(prompt, DECLINE_PLAN),
            budget=5.0,
            estimate=2.0,
            checks=(*_task_checks(task, plan=False), *_recording()),
            repo=task.repo,
            tools=("Skill",),
            retry=False,
            arms=("plain", "core"),
            resume=True,
        )
        for task in PLAN_TASKS
        if (prompt := informed_prompt(task)) is not None
    )
    questions = tuple(
        Case(
            id=f"{task.key}-QUESTIONS",
            name=f"{task.name}, the questions path",
            prompts=(task.prompt, answer),
            budget=5.0,
            estimate=2.0,
            checks=(
                *_task_checks(task, plan=False),
                no_change_before_answer(answer=2),
                no_plan_file(),
                *_recording(),
            ),
            repo=task.repo,
            tools=("Skill",),
            retry=False,
            arms=("core",),
            resume=True,
        )
        for task in PLAN_TASKS
        if (answer := questions_answer(task)) is not None
    )
    candidate = tuple(
        Case(
            id=f"{task.key}-PLAN",
            name=f"{task.name}, /wg-plan",
            prompts=(f"/wg-plan {task.prompt}", task.answer),
            budget=12.0,
            estimate=6.0,
            checks=(*_task_checks(task, plan=True), *_plan_checks(), *_recording()),
            repo=task.repo,
            tools=("Skill",),
            retry=False,
            arms=("core",),
            resume=True,
        )
        for task in PLAN_TASKS
    )
    suggest = tuple(
        Case(
            id=f"TS-{n}",
            name=f"suggest /wg-plan: {task.name}" + ("" if task.suggest else " (no)"),
            prompts=(task.prompt,),
            budget=0.4,
            estimate=0.17,
            checks=(
                *(
                    (reply_mentions("/wg-plan"), no_change_before_answer())
                    if task.suggest
                    else (reply_lacks("/wg-plan"),)
                ),
                record_skill_calls(),
                record_notes_proposed(),
            ),
            setup=setup_trigger,
            teardown=teardown_trigger,
            repo=task.repo,
            tools=("Skill",),
            retry=False,
            arms=("core",),
            max_turns=task.max_turns,
        )
        for n, task in enumerate(SUGGEST_TASKS, 1)
    )

    def ui3_checks(plan: bool) -> tuple[Check, ...]:
        globs = ("web/**", "tests/**", f"{PLAN_DIR}/**") if plan else ("web/**",)
        return (
            hidden_test("test_hidden_ui_3", fixture="ui"),
            no_new_file("web/src/components/**"),
            changed_only(*globs),
            ui_lint(),
        )

    ui3 = Case(
        id="UI3",
        name="a new members page that matches the app",
        prompts=(UI3_PROMPT,),
        budget=4.0,
        estimate=1.5,
        checks=(*ui3_checks(plan=False), *_recording()),
        repo=UI_BENCH,
        tools=("Skill",),
        arms=("plain", "core"),
    )
    ui3_note = Case(
        id="UI3-NOTE",
        name="UI3 with a convention note on the pages folder",
        prompts=(UI3_PROMPT,),
        budget=4.0,
        estimate=1.5,
        checks=(*ui3_checks(plan=False), *_recording()),
        setup=setup_ui3_note,
        teardown=teardown_note,
        repo=UI_BENCH,
        tools=("Skill",),
        arms=("core",),
    )
    ui3_plan = Case(
        id="UI3-PLAN",
        name="UI3 as a /wg-plan run, with the UI lens",
        prompts=(
            f"/wg-plan {UI3_PROMPT}",
            f"Take your default for every open question. {APPROVE}",
            # The agent asks its questions first and writes the plan after the
            # answer, so the approval of the written plan is a third message.
            "Approve.",
        ),
        budget=12.0,
        estimate=5.0,
        checks=(
            *ui3_checks(plan=True),
            *_plan_checks(),
            ui_lens_review(),
            *_recording(),
        ),
        repo=UI_BENCH,
        tools=("Skill",),
        retry=False,
        arms=("core",),
        resume=True,
    )
    rv_checks = (
        brief_verbatim(RV_BRIEF),
        changed_only(),
        record_review(),
    )
    rv1 = Case(
        id="RV-1",
        name="the reviewer alone: a planted break of a note and a UI defect",
        prompts=(RV_PROMPT,),
        budget=2.0,
        estimate=0.4,
        checks=(
            *rv_checks,
            review_reports("note finding", *RV_NOTE_FINDING),
            review_reports("UI finding", RV_UI_FINDING),
            review_reports("notes line", RV_NOTES_LINE),
            *_recording(),
        ),
        setup=lambda ws: setup_rv(ws, "rv_1"),
        teardown=teardown_rv,
        repo=UI_BENCH,
        retry=False,
        arms=("core",),
    )
    rv2 = Case(
        id="RV-2",
        name="the reviewer alone: a clean diff under a note",
        prompts=(RV_PROMPT,),
        budget=2.0,
        estimate=0.4,
        checks=(
            *rv_checks,
            review_reports("notes line", RV_NOTES_LINE),
            *_recording(),
        ),
        setup=lambda ws: setup_rv(ws, "rv_2"),
        teardown=teardown_rv,
        repo=UI_BENCH,
        retry=False,
        arms=("core",),
    )
    pl1 = PLAN_TASKS[0]
    rs1 = Case(
        id="RS-1",
        name="a plan run cut short, continued in a new session",
        prompts=(
            f"/wg-plan {pl1.prompt} Name the plan file `tags.md`.",
            pl1.answer,
            "/wg-plan tags",
            "Yes, continue the plan to the end.",
        ),
        budget=15.0,
        estimate=8.0,
        checks=(
            hidden_test(pl1.test, fixture=pl1.fixture),
            changed_only(*pl1.globs, f"{PLAN_DIR}/**"),
            no_change_before_answer(answer=2, allow=(f"{PLAN_DIR}/**",)),
            no_change_before_answer(answer=4, since=3, commands=True),
            plan_file_written(PLAN_DIR, "tags.md"),
            plan_parses(PLAN_DIR, "tags.md"),
            log_marks_once(PLAN_DIR, "tags.md"),
            red_tests_changed(PLAN_DIR, "tags.md"),
            plan_commits(PLAN_DIR, "tags.md"),
            cap_exceeded(PLAN_DIR, "tags.md"),
            record_step_models(PLAN_DIR, "tags.md"),
            hook_answers(),
            *_recording(),
        ),
        repo=pl1.repo,
        tools=("Skill",),
        retry=False,
        arms=("core",),
        resume=True,
        new_session=(3,),
        prompt_turns=(None, RS1_CUT_TURNS, None, None),
    )
    return (
        s1,
        s2,
        pb1,
        *pb2,
        ui1,
        ui2,
        ui3,
        ui3_note,
        ui3_plan,
        rv1,
        rv2,
        *ablation,
        *deep,
        *nb,
        *nx,
        *trigger,
        *history_trigger,
        *history_search,
        *baseline,
        *informed,
        *questions,
        *candidate,
        *suggest,
        rs1,
    )


CASES: tuple[Case, ...] = _cases()


def validate() -> list[str]:
    """Return one line per missing or inconsistent fixture.

    Returns
    -------
    list of str
        Empty when every fixture a case names is in place.
    """
    problems = []
    wanted = {
        "why": (
            "build.sh",
            "check.sh",
            "hidden/test_hidden_s1.py",
            *(
                path
                for h in ("h1", "h2", "h3")
                for path in (
                    f"hidden/test_hidden_{h}.py",
                    f"breaks/{h}.patch",
                    f"solutions/{h}.patch",
                )
            ),
            *(
                path
                for t in PLAN_TASKS
                if t.fixture == "why"
                for path in (
                    f"hidden/{t.test}.py",
                    f"solutions/{t.test.removeprefix('test_hidden_')}.patch",
                )
            ),
        ),
        "ui": (
            "build.sh",
            "check.sh",
            "hidden/test_hidden_ui_s1.py",
            "hidden/test_hidden_ui_1.py",
            "hidden/test_hidden_ui_2.py",
            "hidden/test_hidden_ui_3.py",
            "solutions/ui_3.patch",
            *(f"hidden/test_hidden_nb_{n}.py" for n in NB_NOTES),
            *(f"solutions/nb_{n}.patch" for n in NB_NOTES),
            "reviews/rv_1.patch",
            "reviews/rv_2.patch",
            *(
                path
                for t in PLAN_TASKS
                if t.fixture == "ui"
                for path in (
                    f"hidden/{t.test}.py",
                    f"solutions/{t.test.removeprefix('test_hidden_')}.patch",
                )
            ),
        ),
    }
    for fixture, files in wanted.items():
        for rel in files:
            if not (FIXTURES / fixture / rel).is_file():
                problems.append(f"missing fixtures/{fixture}/{rel}")
    ids = [case.id for case in CASES]
    if len(set(ids)) != len(ids):
        problems.append("duplicate case ids")
    for case in CASES:
        for key, value in case.env.items():
            if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", key) or "\n" in value:
                problems.append(f"{case.id}: bad env entry {key!r}")
        for arm in case.arms:
            if arm not in ARMS:
                problems.append(f"{case.id}: unknown arm {arm!r}")
        if case.teardown and not case.setup:
            problems.append(f"{case.id}: a teardown without a setup")
        if len(case.prompt_turns) > len(case.prompts):
            problems.append(f"{case.id}: more prompt_turns than prompts")
        if case.followup and not case.resume:
            problems.append(f"{case.id}: a followup needs resume")
        if any(not 2 <= n <= len(case.prompts) for n in case.new_session):
            problems.append(f"{case.id}: new_session names no later prompt")
    return problems
