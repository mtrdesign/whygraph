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
* ``AB-1`` to ``AB-3`` (``why-bench-blank``), PB2 without the history.
* ``NB-1`` to ``NB-3`` (``ui-bench``), a feature whose one rule lives only in a
  confirmed note; ``NX-1`` to ``NX-3`` are the same tasks without the note.
* ``TR-1`` to ``TR-10`` (``why-bench``, ``ui-bench``), trigger cases (plan 67
  section 4): whether ``wg-why`` and ``wg-note`` fire when they should, and
  only then. Short runs with a turn limit; ``core`` arm only.

``min_stage`` is on the checks, not the cases: a case whose every check needs a
later stage is skipped, and a case with mixed checks runs with the later checks
skipped, so a baseline never tests what is not built yet.

``Case.arms`` says which arms (``plain``, ``mcp``, ``core``) a case runs on; see
``run.py``.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from checks import (
    Check,
    changed_only,
    diff_adds,
    diff_lacks,
    hidden_test,
    no_new_file,
    no_plan_file,
    no_subagent,
    record_card_read,
    record_card_wait,
    record_history_reads,
    record_notes_proposed,
    record_rationale_before_edit,
    record_skill_calls,
    record_tool_counts,
    skill_called,
    skill_not_called,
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
DEV_PORTAL_PORT = "8777"
"""The only portal port a case's setup may write to: ``make dev-local``'s."""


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

    def active_checks(self, stage: int) -> list[Check]:
        """Return the checks that apply at ``stage``."""
        return [c for c in self.checks if c.min_stage <= stage]


# ---------------------------------------------------------------------------
# The "why" benchmark (plan 54 section 5.2): two scratch repositories with the
# same tree, built by ``fixtures/why/build.sh``. ``why-bench`` holds the
# history whose commit bodies state three constraints, ``why-bench-blank`` one
# commit. The hidden tests under ``fixtures/why/hidden`` judge each run.
# ---------------------------------------------------------------------------

BENCH_HISTORY = "why-bench"
BENCH_BLANK = "why-bench-blank"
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
    """Whether ``path`` is a scratch repo under ``whygraph-dev/repos``."""
    parts = path.resolve().parts
    return any(
        parts[i] == "whygraph-dev" and parts[i + 1] == "repos"
        for i in range(len(parts) - 1)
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
        When the repo is not under ``whygraph-dev/repos``, the marker is
        incomplete, or its port is not the dev portal's.
    """
    if not _is_dev_repo(ws.dir):
        raise RuntimeError(f"{ws.dir} is not under whygraph-dev/repos; refusing")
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


def setup_note(ws: Workspace, body: str, path: str, check: dict | None = None) -> None:
    """Propose and confirm a ``constraint`` note ``body`` anchored to ``path``.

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
        "kind": "constraint",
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
        fire=("wg-note",),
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
)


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
    return (s1, s2, pb1, *pb2, ui1, ui2, *ablation, *nb, *nx, *trigger)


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
        "why": ("build.sh", "check.sh", "hidden/test_hidden_s1.py"),
        "ui": (
            "build.sh",
            "check.sh",
            "hidden/test_hidden_ui_s1.py",
            "hidden/test_hidden_ui_1.py",
            "hidden/test_hidden_ui_2.py",
            *(f"hidden/test_hidden_nb_{n}.py" for n in NB_NOTES),
            *(f"solutions/nb_{n}.patch" for n in NB_NOTES),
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
    return problems
