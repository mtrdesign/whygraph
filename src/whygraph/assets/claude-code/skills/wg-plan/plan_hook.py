"""The ``wg-plan`` hooks: approval gate, Red-test lock, stop gate and UI check.

Usage, from the hooks that WhyGraph writes into ``.claude/settings.json``::

    python3 -I "$CLAUDE_PROJECT_DIR/.claude/skills/wg-plan/plan_hook.py" <mode>

The hooks live in the project settings, not in the skill's frontmatter:
Claude Code removes a skill's hooks on ``/resume`` and ``/clear``, so a
resumed plan run had no gates. Claude Code passes the hook input as JSON on
stdin. The modes:

* ``seen`` (PostToolUse, ``Edit|Write|MultiEdit|Bash|AskUserQuestion``): when
  the session writes or changes a plan with ``Status`` PROPOSAL or APPROVED,
  record it as the session's plan; for an approved plan, name a literal colour
  or a new component file in a UI file. For ``Bash`` the file is the argument
  of a ``plan_check.py`` command, which the skill runs after it writes a plan
  and when it continues one: an agent can write the plan with a shell command
  that names no file (step 6.1). Reading a plan records nothing, so an older
  open plan that the agent only reads never becomes the session's plan. For
  ``AskUserQuestion`` it records the user's answers: an answer that starts
  with "Approve" to a question that names the plan file approves the plan,
  "Change the plan" or "Move steps to Follow-ups" takes an approval back, and
  "Change the tests" under the header "Red tests" unlocks the tests of step 1.
  Any other answer to a question that names the plan and offers an option that
  starts with "Approve" takes the approval back too.
* ``prompt`` (UserPromptSubmit): a message that the user types while the
  session's plan has no recorded approval records one. This is the approval
  route when the question dialog is not available (``claude -p``): the agent
  can never approve a plan in the turn that wrote it. Without ``Depth`` a
  sentence of the message must start with a yes (approve, yes, ok, sure,
  lgtm, go ahead, go; "continue" only when the plan is APPROVED) and not be a
  question; a sentence that starts with a refusal (no, nope, not, wait, stop,
  hold on) anywhere in the message limits the yes to "approve", and "Approve:
  no" is a refusal. Pasted text and
  closed code fences are ignored. A later message that does not approve takes
  the approval of a PROPOSAL back (a command or an agent notice does not); an
  APPROVED plan keeps it. A deep plan needs "approve".
* ``edit`` (PreToolUse, ``Edit|Write|NotebookEdit|MultiEdit``): deny a change
  to any file but the plan while the session's plan has no ``Approved`` line
  or no recorded approval; after the ``Red`` commit, deny a change to a file
  of step 1 (the failing tests) until the user unlocks the tests.
* ``ask`` (PreToolUse, ``AskUserQuestion``): deny a question to the user while
  the steps of a deep plan run (plan 70).
* ``stop`` (Stop): block the end of the turn one time while the session's plan
  is approved and has open steps, after the session changed a file other than
  the plan. It never blocks before that change, so the agent can ask the user to
  continue a plan, never while a subagent runs (``background_tasks`` of the
  input; an older Claude Code names none, then the ``Model`` line of the next
  step decides), and never once a step failed twice: the checker prints STOP
  and the agent asks the user. Its reason lets the agent end the turn with one
  question for the user.

A deep plan (``Depth: deep``, plan 70) runs without questions. Its approval
needs the ``Audit`` line, and a typed approval must start with "approve". Its
stop gate blocks while the run makes progress, also when Claude Code already
continues because of a stop hook. A message of the user during the run
switches both gates off until the next change of a file. A plan without
``Depth`` gets none of this.

Each mode does nothing when the session has no plan, or when the plan is DONE
or STOPPED. The script prints nothing or one JSON answer, always exits 0 and
runs no command. It writes only under ``.whygraph/plan-runs/``: the session's
pointer file ``<session id>.json`` and the plan's approval record
``<plan name>.approval``, which a later session of the same plan reads.
``WHYGRAPH_PLAN_HOOKS`` switches it: unset means every hook, ``off`` means
none, and a comma list keeps the hooks it names (``ask``, ``edit``, ``red``,
``stop``, ``ui``); ``seen`` and ``prompt`` run unless it is ``off``. Python
standard library only.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

# No ``__pycache__`` beside the shipped scripts in the project.
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

from plan_check import files_of, next_steps, read_plan  # noqa: E402

MAX_BLOCKS = 3
"""Stop-gate blocks in one plan run."""

MAX_IDLE_BLOCKS = 2
"""Blocks of a deep run with no progress between them; then the turn can end."""

BLOCKS_PER_STEP = 3
"""A deep run gets this many blocks for each step, and one more set for Finish."""

PROMPT_MODES = ("default", "plan", "acceptEdits", "dontAsk")
"""Permission modes that ask for, or refuse, some commands of a run."""

POINTER_MAX_AGE_S = 7 * 24 * 3600
"""A pointer file older than this is removed on the next write."""

HOOKS = ("ask", "edit", "red", "stop", "ui")
EDIT_TOOLS = ("Edit", "Write", "NotebookEdit", "MultiEdit")
UI_SUFFIXES = (".tsx", ".jsx", ".vue", ".svelte", ".css", ".scss")
OPEN_STATUSES = ("PROPOSAL", "APPROVED")

_SESSION_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_COLOUR_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b|\brgba?\(|\bhsla?\(")
_THEME_RE = re.compile(r"theme|token|variables", re.I)
_COMMIT_RE = re.compile(r"^[0-9a-f]{7,40}$")
RED_HEADER = "red tests"
"""The header of the question that unlocks the tests of step 1 (lower case)."""
_NOT_ANSWERS = ("/", "<task-notification", "<system-reminder")
"""Prompt starts that are not an answer of the user: a command, an agent notice."""
_YES_RE = re.compile(
    r"(?:i\s+approved?\b|(?:please\s+)?(?:approved?|yes|yep|yeah|ok(?:ay)?|sure|lgtm"
    r"|looks\s+(?:good|great)|go\s+ahead|go\s+for\s+it|do\s+it|proceed)\b"
    r"|(?:please\s+)?go(?=,|$))",
    re.I,
)
_CONTINUE_RE = re.compile(r"(?:please\s+)?continue\b", re.I)
_APPROVE_RE = re.compile(r"(?:(?:i|please)\s+)?approved?\b", re.I)
_REFUSAL_RE = re.compile(
    r"(?:(?:i\s+)?|approved?\s*:\s*)"
    r"(?:no|nope|nah|not|don['\u2019]t|do\s+not|wait|stop|hold\s+on)\b",
    re.I,
)
_PASTE_RE = re.compile(r"<pasted_content\b[^>]*>.*?</pasted_content\b[^>]*>", re.S)
_FENCE_RE = re.compile(r"(```|~~~).*?\1", re.S)
_LEAD_RE = re.compile(r"^(?:[\s\"'\u201c\u201d\u2018\u2019>*_`-]|\d+[.)](?=\s))*")
_TRAIL_CHARS = " \t\n\r\f\v\"'\u201c\u201d\u2018\u2019*_`"
_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+|\n+")
_CHECK_ARG_RE = re.compile(
    r"""plan_check\.py["']?\s+(?:"([^"]+)"|'([^']+)'|([^\s;&|]+))"""
)


def enabled(name: str) -> bool:
    """Return whether the hook ``name`` is on under ``WHYGRAPH_PLAN_HOOKS``.

    Parameters
    ----------
    name : str
        ``ask``, ``edit``, ``red``, ``stop`` or ``ui``.

    Returns
    -------
    bool
        ``True`` when the variable is unset or empty, or names the hook.
    """
    value = os.environ.get("WHYGRAPH_PLAN_HOOKS", "").strip().lower()
    if not value:
        return True
    if value == "off":
        return False
    return name in {part.strip() for part in value.split(",")}


def _project(data: dict) -> Path | None:
    root = os.environ.get("CLAUDE_PROJECT_DIR") or data.get("cwd")
    if not isinstance(root, str) or not root:
        return None
    try:
        return Path(root).resolve(strict=True)
    except OSError:
        return None


def _pointer_dir(project: Path) -> Path | None:
    """``.whygraph/plan-runs`` when neither part is a symlink, else ``None``."""
    whygraph = project / ".whygraph"
    if whygraph.is_symlink() or not whygraph.is_dir():
        return None
    runs = whygraph / "plan-runs"
    if runs.is_symlink() or (runs.exists() and not runs.is_dir()):
        return None
    return runs


def _session(data: dict) -> str | None:
    session = data.get("session_id")
    if isinstance(session, str) and _SESSION_RE.match(session):
        return session
    return None


def _inside(project: Path, raw: object) -> Path | None:
    """The resolved path of ``raw`` when it stays inside ``project``."""
    if not isinstance(raw, str) or not raw:
        return None
    path = Path(raw)
    if not path.is_absolute():
        path = project / path
    try:
        resolved = path.resolve()
    except OSError:
        return None
    if resolved != project and project not in resolved.parents:
        return None
    return resolved


def _read_pointer(project: Path, session: str) -> dict | None:
    runs = _pointer_dir(project)
    if runs is None:
        return None
    path = runs / f"{session}.json"
    if path.is_symlink() or not path.is_file():
        return None
    try:
        pointer = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return pointer if isinstance(pointer, dict) else None


def _write_json(runs: Path, name: str, data: dict) -> None:
    """Write ``data`` to ``runs/name`` atomically (a rename never follows a link)."""
    runs.mkdir(exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=runs, prefix=".pointer-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.replace(tmp, runs / name)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _write_pointer(project: Path, session: str, pointer: dict) -> None:
    runs = _pointer_dir(project)
    if runs is None:
        return
    now = time.time()
    for old in runs.glob("*.json"):
        try:
            if not old.is_symlink() and now - old.stat().st_mtime > POINTER_MAX_AGE_S:
                old.unlink()
        except OSError:
            pass
    _write_json(runs, f"{session}.json", pointer)


def _approval_name(rel: str) -> str:
    return f"{Path(rel).stem}.approval"


def _read_approval(project: Path, rel: str) -> dict:
    """The approval record of the plan ``rel``, or an empty dict."""
    runs = _pointer_dir(project)
    if runs is None:
        return {}
    path = runs / _approval_name(rel)
    if path.is_symlink() or not path.is_file():
        return {}
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(record, dict) or record.get("plan") != rel:
        return {}
    return record


def _write_approval(project: Path, rel: str, record: dict) -> None:
    runs = _pointer_dir(project)
    if runs is not None:
        _write_json(runs, _approval_name(rel), {**record, "plan": rel})


def _red_commit(plan) -> str:
    """The commit of the ``Red`` line, or an empty string (none, absent, invalid)."""
    words = plan.header.get("Red", "").split()
    red = words[0].strip("`").lower() if words else ""
    return red if _COMMIT_RE.match(red) else ""


def _red_files(project: Path, plan) -> set[Path]:
    """The resolved paths in the ``Files`` field of step 1."""
    if not plan.steps:
        return set()
    files = set()
    for raw in files_of(plan.steps[0]):
        path = _inside(project, raw)
        if path is not None:
            files.add(path)
    return files


def _plan_of(project: Path, pointer: dict | None, statuses=OPEN_STATUSES):
    """The session's plan path and parsed plan, or ``(None, None)``."""
    if not pointer:
        return None, None
    path = _inside(project, pointer.get("plan"))
    if path is None or not path.is_file():
        return None, None
    try:
        plan = read_plan(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return None, None
    if plan.status not in statuses:
        return None, None
    return path, plan


def _answer(payload: dict) -> None:
    print(json.dumps(payload))


def seen(data: dict, project: Path, session: str) -> None:
    """Record the session's plan, then run the UI check on a changed UI file."""
    tool_input = data.get("tool_input") or {}
    tool = data.get("tool_name")
    if tool == "AskUserQuestion":
        _record_answers(data, project, session)
        return
    if tool not in ("Bash", *EDIT_TOOLS):
        return
    raw = tool_input.get("file_path")
    if tool == "Bash":
        match = _CHECK_ARG_RE.search(str(tool_input.get("command") or ""))
        if match is None:
            return
        raw = next(group for group in match.groups() if group)
    path = _inside(project, raw)
    if path is None:
        return
    if path.suffix == ".md" and path.is_file():
        try:
            plan = read_plan(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            plan = None
        if plan is not None and plan.steps and plan.status in OPEN_STATUSES:
            old = _read_pointer(project, session) or {}
            rel = path.relative_to(project).as_posix()
            same = old.get("plan") == rel
            pointer = {
                "plan": rel,
                "blocks": old.get("blocks", 0) if same else 0,
                "active": bool(old.get("active")) if same else False,
            }
            if same and plan.deep:
                pointer.update({k: old[k] for k in ("progress", "idle") if k in old})
            _write_pointer(project, session, pointer)
            if tool == "Bash" and plan.deep:
                _mode_note(data, plan)
            return
    if data.get("tool_name") in ("Edit", "Write", "MultiEdit"):
        _mark_active(project, session, path)
        if enabled("ui"):
            _ui_check(data, project, session, path)


def _mode_note(data: dict, plan) -> None:
    """Before the approval of a deep plan, tell that the session asks for permission."""
    mode = data.get("permission_mode")
    if plan.status != "PROPOSAL" or not plan.audited or mode not in PROMPT_MODES:
        return
    _answer(
        {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": (
                    f"plan_hook: the permission mode of this session is {mode}. It can "
                    "stop the run at a command. Tell the user before the approval."
                ),
            }
        }
    )


def _set_active(project: Path, session: str, active: bool) -> None:
    pointer = _read_pointer(project, session)
    if pointer and bool(pointer.get("active")) != active:
        _write_pointer(project, session, {**pointer, "active": active})


def _names_plan(question: str, plan_path: Path, rel: str) -> bool:
    """Whether the question names the plan: its path, file name or name without ``.md``."""
    return any(
        re.search(rf"(?<![\w.-]){re.escape(name)}(?![\w-])", question)
        for name in (rel, plan_path.name, plan_path.stem)
    )


def _offered(data: dict, response: dict, question: str) -> set[str]:
    """Return ``{"approve"}`` when the question has an option that starts with Approve."""
    found: set[str] = set()
    for source in (data.get("tool_input"), response):
        questions = source.get("questions") if isinstance(source, dict) else None
        for item in questions if isinstance(questions, list) else []:
            options = item.get("options") if isinstance(item, dict) else None
            if not isinstance(item, dict) or item.get("question") != question:
                continue
            for option in options if isinstance(options, list) else []:
                label = option.get("label") if isinstance(option, dict) else None
                if isinstance(label, str) and label.strip().lower().startswith(
                    "approve"
                ):
                    found.add("approve")
    return found


def _record_answers(data: dict, project: Path, session: str) -> None:
    """Record an approval or a Red unlock from the answers of the question dialog.

    Only ``tool_response`` counts: Claude Code fills it from the user's answers,
    and the model never sets it.
    """
    plan_path, plan = _plan_of(
        project, _read_pointer(project, session), (*OPEN_STATUSES, "STOPPED")
    )
    response = data.get("tool_response")
    if plan is None or not isinstance(response, dict):
        return
    if plan.status == "STOPPED" and not plan.deep:
        return
    answers = response.get("answers")
    if not isinstance(answers, dict):
        return
    questions = response.get("questions")
    headers = {
        q.get("question"): str(q.get("header") or "").strip().lower()
        for q in (questions if isinstance(questions, list) else [])
        if isinstance(q, dict)
    }
    rel = plan_path.relative_to(project).as_posix()
    record = _read_approval(project, rel)
    changed = False
    for question, answer in answers.items():
        if not isinstance(question, str) or not isinstance(answer, str):
            continue
        label = answer.strip().lower()
        names_plan = _names_plan(question, plan_path, rel)
        if label.startswith("approve") and names_plan:
            if plan.deep and (plan.status == "STOPPED" or not plan.audited):
                continue
            record.update(by="dialog", at=int(time.time()), session=session)
            changed = True
            if plan.deep:
                _set_active(project, session, True)
        elif names_plan and (
            label.startswith(("change the plan", "move steps to follow-ups"))
            or "approve" in _offered(data, response, question)
        ):
            changed = record.pop("by", None) is not None or changed
            _set_active(project, session, False)
        elif (
            label.startswith("change the tests") and headers.get(question) == RED_HEADER
        ):
            red = _red_commit(plan)
            if red:
                record["red_unlocked"] = red
                changed = True
    if changed:
        _write_approval(project, rel, record)


def _approves(text: str, approved: bool = False) -> bool:
    """Whether the message has a sentence that starts with a yes and is no question.

    Pasted text and closed code fences are cut first. A sentence that starts
    with a refusal anywhere in the message restricts the yes to "approve", and
    a sentence that is itself a refusal ("Approve: no") never approves.
    "continue" counts as a yes only when ``approved`` (the plan is APPROVED).
    """
    sentences = []
    if "</pasted_content" in text:
        text = _PASTE_RE.sub("\n", text)
    for sentence in _SENTENCE_RE.split(_FENCE_RE.sub("\n", text)):
        sentence = _LEAD_RE.sub("", sentence).rstrip(_TRAIL_CHARS)
        if sentence and not sentence.endswith("?"):
            sentences.append(sentence.rstrip(".!"))
    refused = [bool(_REFUSAL_RE.match(sentence)) for sentence in sentences]
    for sentence, no in zip(sentences, refused):
        if any(refused):
            if not no and _APPROVE_RE.match(sentence):
                return True
        elif _YES_RE.match(sentence) or (approved and _CONTINUE_RE.match(sentence)):
            return True
    return False


def prompt(data: dict, project: Path, session: str) -> None:
    """Record a typed yes (``approve`` for a deep plan) as the approval, without the dialog."""
    text = data.get("prompt")
    if not isinstance(text, str) or not text.strip():
        return
    text = text.lstrip()
    plan_path, plan = _plan_of(project, _read_pointer(project, session))
    if plan is None:
        return
    if plan.deep and not text.startswith(_NOT_ANSWERS[1:]):
        # The user is present: let the agent answer until it changes a file again.
        _set_active(project, session, False)
    if text.startswith(_NOT_ANSWERS):
        return
    if plan.deep and not (plan.audited and text.lower().startswith("approve")):
        return
    rel = plan_path.relative_to(project).as_posix()
    record = _read_approval(project, rel)
    if not plan.deep and not _approves(text, plan.status == "APPROVED"):
        if plan.status == "PROPOSAL" and record.pop("by", None) is not None:
            _write_approval(project, rel, record)
        return
    if record.get("by"):
        return
    record.update(by="message", at=int(time.time()), session=session)
    _write_approval(project, rel, record)
    if plan.deep:
        _set_active(project, session, True)


def _mark_active(project: Path, session: str, path: Path) -> None:
    """Record that the session changed a file other than its plan."""
    pointer = _read_pointer(project, session)
    if not pointer or pointer.get("active"):
        return
    plan_path, _ = _plan_of(project, pointer)
    if plan_path is None or path == plan_path:
        return
    _write_pointer(project, session, {**pointer, "active": True})


def _ui_check(data: dict, project: Path, session: str, path: Path) -> None:
    if path.suffix not in UI_SUFFIXES:
        return
    _, plan = _plan_of(project, _read_pointer(project, session))
    if plan is None or plan.status != "APPROVED":
        return
    tool_input = data.get("tool_input") or {}
    added = tool_input.get("new_string") or tool_input.get("content") or ""
    if not isinstance(added, str):
        return
    rel = path.relative_to(project).as_posix()
    notes = []
    if not _THEME_RE.search(path.name):
        colours = sorted(set(_COLOUR_RE.findall(added)))
        if colours:
            notes.append(
                f"plan_hook: {rel} adds a literal colour ({', '.join(colours[:3])}). "
                "Use the colour tokens of the project, unless the step says otherwise."
            )
    if data.get("tool_name") == "Write" and "components" in path.parts:
        response = data.get("tool_response") or {}
        if isinstance(response, dict) and response.get("type") == "create":
            notes.append(
                f"plan_hook: {rel} is a new component file. "
                'Check that the plan lists it under "Missing".'
            )
    if notes:
        _answer(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUse",
                    "additionalContext": "\n".join(notes),
                }
            }
        )


def _deny(reason: str) -> None:
    _answer(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }
    )


def edit(data: dict, project: Path, session: str) -> None:
    """Deny a change before the approval, and a change to the tests after ``Red``."""
    if data.get("tool_name") not in EDIT_TOOLS:
        return
    plan_path, plan = _plan_of(project, _read_pointer(project, session))
    if plan is None:
        return
    tool_input = data.get("tool_input") or {}
    target = _inside(
        project, tool_input.get("file_path") or tool_input.get("notebook_path")
    )
    if target is not None and target == plan_path:
        return
    # The result files of /wg-describe: git ignores them and no plan covers them.
    if target is not None and project / ".whygraph" / "describe" in target.parents:
        return
    rel = plan_path.relative_to(project).as_posix()
    record = _read_approval(project, rel)
    if enabled("edit") and not plan.header.get("Approved"):
        _deny(
            f"plan_hook: the plan {rel} has no Approved line. Ask the user to "
            "approve the plan before you change a file. If the user declines "
            "the plan, change its Status to STOPPED and write the reason in "
            "the log."
        )
        return
    if enabled("edit") and not record.get("by"):
        _deny(
            f"plan_hook: the user has not approved the plan {rel}. An Approved "
            "line is not an approval. Ask the approval question with "
            "AskUserQuestion and name the plan file in the question. Without "
            'the tool, ask in text for a reply that starts with "Approve" and '
            "end the turn."
        )
        return
    red = _red_commit(plan)
    how = (
        "If a test is wrong, park the step that needs it: write '- Parked: step "
        "<n>:' with the question in the log. Ask the user after the report."
        if plan.deep
        else "If a test is wrong, stop and ask the user with "
        'AskUserQuestion: the header "Red tests" and the option "Change the '
        'tests".'
    )
    if (
        enabled("red")
        and red
        and target is not None
        and plan.status == "APPROVED"
        and record.get("red_unlocked") != red
        and target in _red_files(project, plan)
    ):
        _deny(
            f"plan_hook: {target.relative_to(project).as_posix()} is a test file "
            f"of step 1, locked since the Red commit {red}. Do not change the "
            f"tests of step 1. {how}"
        )


def ask(data: dict, project: Path, session: str) -> None:
    """Deny a question to the user while the steps of a deep plan run."""
    pointer = _read_pointer(project, session)
    plan_path, plan = _plan_of(project, pointer, ("APPROVED",))
    if plan is None or not plan.deep or not pointer.get("active") or plan.stopped:
        return
    rel = plan_path.relative_to(project).as_posix()
    if not _read_approval(project, rel).get("by"):
        return
    _deny(
        f"plan_hook: the plan {rel} runs without questions. Decide a small choice "
        "and write '- Decided: step <n>:' in the log. For a choice of the user, "
        "write '- Parked: step <n>:' with the question and do another step. When no "
        "step is left, write the report and set the Status line. Then ask."
    )


def _delegated(model: str) -> bool:
    """Whether a ``Model`` line gives the step to an agent (not ``lead``)."""
    words = model.strip().lower().split()
    return bool(words) and words[0] != "lead"


def _agent_runs(data: dict) -> bool:
    """Whether a subagent works in the background; its report starts the next turn."""
    tasks = data.get("background_tasks")
    return isinstance(tasks, list) and any(
        isinstance(task, dict) and task.get("type") == "subagent" for task in tasks
    )


def _stop_deep(data: dict, project: Path, session: str, plan_path: Path, plan) -> None:
    """Keep a deep run going while it makes progress (plan 70)."""
    pointer = _read_pointer(project, session) or {}
    rel = plan_path.relative_to(project).as_posix()
    if not pointer.get("active") or plan.stopped:
        return
    if not plan.header.get("Approved") or not _read_approval(project, rel).get("by"):
        return
    if _agent_runs(data):
        return
    progress = [
        sorted(k for k, done in plan.done.items() if done),
        sorted(plan.parked),
        plan.log_lines,
    ]
    idle = pointer.get("idle", 0) + 1 if pointer.get("progress") == progress else 1
    blocks = pointer.get("blocks", 0)
    if idle > MAX_IDLE_BLOCKS or blocks >= BLOCKS_PER_STEP * (len(plan.steps) + 1):
        return
    park, ready = plan.to_park(), next_steps(plan)
    if park:
        what = f"Park step {park[0]}: write '- Parked: step {park[0]}:' in the log"
    elif ready:
        what = f"Continue with step {ready[0]}"
    else:
        what = "Finish: run the checks, set the Status line and write the report"
    _write_pointer(
        project,
        session,
        {**pointer, "blocks": blocks + 1, "idle": idle, "progress": progress},
    )
    _answer(
        {
            "decision": "block",
            "reason": (
                f"plan_hook: the plan {rel} is approved and not complete. {what}. "
                "Do not ask the user. Decide a small choice and write '- Decided:', "
                "or write '- Parked:' with the question."
            ),
        }
    )


def stop(data: dict, project: Path, session: str) -> None:
    """Block the end of a turn one time while an approved plan has open steps."""
    pointer = _read_pointer(project, session)
    plan_path, plan = _plan_of(project, pointer)
    if plan is None or pointer is None or plan.status != "APPROVED":
        return
    if plan.deep:
        _stop_deep(data, project, session, plan_path, plan)
        return
    if data.get("stop_hook_active"):
        return
    if not plan.header.get("Approved") or plan.stopped or plan.to_park():
        # ``to_park`` is the two-attempt limit: the checker prints STOP, ask the user.
        return
    if _agent_runs(data):
        return
    if not pointer.get("active"):
        # No step work in this session yet: a continue run waits for the
        # user's answer before it runs anything (RS-1 of the gate).
        return
    blocks = pointer.get("blocks", 0)
    if not isinstance(blocks, int) or blocks >= MAX_BLOCKS:
        return
    ready = next_steps(plan)
    by_k = {step.k: step for step in plan.steps}
    if (
        ready
        and not isinstance(data.get("background_tasks"), list)
        and _delegated(by_k[ready[0]].fields.get("Model", ""))
    ):
        # An older Claude Code does not name its background agents. The lead can
        # wait for one; a block would only make it poll (step 6.1 smoke run).
        return
    if not ready and all(plan.is_done(step.k) for step in plan.steps):
        what = "Finish: run the acceptance checks and set the Status line"
    elif ready:
        what = f"Continue with step {ready[0]}"
    else:
        return
    _write_pointer(project, session, {**pointer, "blocks": blocks + 1})
    rel = plan_path.relative_to(project).as_posix()
    _answer(
        {
            "decision": "block",
            "reason": (
                f"plan_hook: the plan {rel} is approved and not complete. {what}. "
                "If you need an answer from the user, end the turn with one "
                "question. To stop the run, write '- Stopped:' with the reason in "
                "the log and set the Status line to STOPPED."
            ),
        }
    )


def main(argv: list[str]) -> int:
    """Run one hook mode on the JSON input from stdin; always return 0.

    Parameters
    ----------
    argv : list of str
        One mode: ``seen``, ``prompt``, ``edit``, ``ask`` or ``stop``.

    Returns
    -------
    int
        Always 0.
    """
    try:
        modes = {
            "seen": seen,
            "prompt": prompt,
            "edit": edit,
            "ask": ask,
            "stop": stop,
        }
        if len(argv) != 1 or argv[0] not in modes:
            return 0
        mode = argv[0]
        if os.environ.get("WHYGRAPH_PLAN_HOOKS", "").strip().lower() == "off":
            return 0
        if mode in ("ask", "stop") and not enabled(mode):
            return 0
        if mode == "edit" and not (enabled("edit") or enabled("red")):
            return 0
        data = json.loads(sys.stdin.read() or "{}")
        if not isinstance(data, dict):
            return 0
        project = _project(data)
        session = _session(data)
        if project is None or session is None:
            return 0
        modes[mode](data, project, session)
    except Exception:  # noqa: BLE001 - a hook never fails a session
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
