"""The ``wg-plan`` hooks: approval gate, stop gate and UI check (plan 68, 5.11).

Usage, from the hooks of the skill's frontmatter::

    python3 "${CLAUDE_PROJECT_DIR}/.claude/skills/wg-plan/plan_hook.py" <seen|edit|stop>

Claude Code passes the hook input as JSON on stdin. The modes:

* ``seen`` (PostToolUse, ``Edit|Write|Bash``): when the session writes or
  changes a plan with ``Status`` PROPOSAL or APPROVED, record it as the
  session's plan; for an approved plan, name a literal colour or a new
  component file in a UI file. For ``Bash`` the file is the argument of a
  ``plan_check.py`` command, which the skill runs after it writes a plan and
  when it continues one: an agent can write the plan with a shell command that
  names no file (step 6.1). Reading a plan records nothing, so an older open
  plan that the agent only reads never becomes the session's plan.
* ``edit`` (PreToolUse, ``Edit|Write|NotebookEdit``): deny a change to any
  file but the plan while the session's plan has no ``Approved`` line.
* ``stop`` (Stop): block the end of the turn one time while the session's plan
  is approved and has open steps, after the session changed a file other than
  the plan. It never blocks before that change, so the agent can ask the user to
  continue a plan, and never while an agent does the next step. Its reason lets
  the agent end the turn with one question for the user.

Each mode does nothing when the session has no plan, or when the plan is DONE
or STOPPED. The script prints nothing or one JSON answer, always exits 0, runs
no command and writes only the session's pointer file,
``.whygraph/plan-runs/<session id>.json``. ``WHYGRAPH_PLAN_HOOKS`` switches it:
unset means every hook, ``off`` means none, and a comma list keeps the hooks it
names (``edit``, ``stop``, ``ui``). Python standard library only.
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

from plan_check import next_steps, read_plan  # noqa: E402

MAX_BLOCKS = 3
"""Stop-gate blocks in one plan run."""

POINTER_MAX_AGE_S = 7 * 24 * 3600
"""A pointer file older than this is removed on the next write."""

HOOKS = ("edit", "stop", "ui")
EDIT_TOOLS = ("Edit", "Write", "NotebookEdit", "MultiEdit")
UI_SUFFIXES = (".tsx", ".jsx", ".vue", ".svelte", ".css", ".scss")
OPEN_STATUSES = ("PROPOSAL", "APPROVED")

_SESSION_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_COLOUR_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b|\brgba?\(|\bhsla?\(")
_THEME_RE = re.compile(r"theme|token|variables", re.I)
_CHECK_ARG_RE = re.compile(
    r"""plan_check\.py["']?\s+(?:"([^"]+)"|'([^']+)'|([^\s;&|]+))"""
)


def enabled(name: str) -> bool:
    """Return whether the hook ``name`` is on under ``WHYGRAPH_PLAN_HOOKS``.

    Parameters
    ----------
    name : str
        ``edit``, ``stop`` or ``ui``.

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


def _write_pointer(project: Path, session: str, pointer: dict) -> None:
    runs = _pointer_dir(project)
    if runs is None:
        return
    runs.mkdir(exist_ok=True)
    now = time.time()
    for old in runs.glob("*.json"):
        try:
            if not old.is_symlink() and now - old.stat().st_mtime > POINTER_MAX_AGE_S:
                old.unlink()
        except OSError:
            pass
    fd, tmp = tempfile.mkstemp(dir=runs, prefix=".pointer-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(pointer, handle)
        os.replace(tmp, runs / f"{session}.json")
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _plan_of(project: Path, pointer: dict | None):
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
    if plan.status not in OPEN_STATUSES:
        return None, None
    return path, plan


def _answer(payload: dict) -> None:
    print(json.dumps(payload))


def seen(data: dict, project: Path, session: str) -> None:
    """Record the session's plan, then run the UI check on a changed UI file."""
    tool_input = data.get("tool_input") or {}
    tool = data.get("tool_name")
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
            _write_pointer(
                project,
                session,
                {
                    "plan": rel,
                    "blocks": old.get("blocks", 0) if same else 0,
                    "active": bool(old.get("active")) if same else False,
                },
            )
            return
    if data.get("tool_name") in ("Edit", "Write", "MultiEdit"):
        _mark_active(project, session, path)
        if enabled("ui"):
            _ui_check(data, project, session, path)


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


def edit(data: dict, project: Path, session: str) -> None:
    """Deny a change before the approval, except to the plan file."""
    if data.get("tool_name") not in EDIT_TOOLS:
        return
    plan_path, plan = _plan_of(project, _read_pointer(project, session))
    if plan is None or plan.header.get("Approved"):
        return
    tool_input = data.get("tool_input") or {}
    target = _inside(
        project, tool_input.get("file_path") or tool_input.get("notebook_path")
    )
    if target is not None and target == plan_path:
        return
    rel = plan_path.relative_to(project).as_posix()
    _answer(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": (
                    f"plan_hook: the plan {rel} has no Approved line. Ask the user to "
                    "approve the plan before you change a file. If the user declines "
                    "the plan, change its Status to STOPPED and write the reason in "
                    "the log."
                ),
            }
        }
    )


def _delegated(model: str) -> bool:
    """Whether a ``Model`` line gives the step to an agent (not ``lead``)."""
    words = model.strip().lower().split()
    return bool(words) and words[0] != "lead"


def stop(data: dict, project: Path, session: str) -> None:
    """Block the end of a turn one time while an approved plan has open steps."""
    if data.get("stop_hook_active"):
        return
    pointer = _read_pointer(project, session)
    plan_path, plan = _plan_of(project, pointer)
    if plan is None or pointer is None or plan.status != "APPROVED":
        return
    if not plan.header.get("Approved") or plan.stopped:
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
    if ready and _delegated(by_k[ready[0]].fields.get("Model", "")):
        # The lead ends a turn while a background agent does the step; a
        # block would only make it poll (step 6.1 smoke run).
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
        One mode: ``seen``, ``edit`` or ``stop``.

    Returns
    -------
    int
        Always 0.
    """
    try:
        if len(argv) != 1 or argv[0] not in ("seen", "edit", "stop"):
            return 0
        mode = argv[0]
        if os.environ.get("WHYGRAPH_PLAN_HOOKS", "").strip().lower() == "off":
            return 0
        if mode in ("edit", "stop") and not enabled(mode):
            return 0
        data = json.loads(sys.stdin.read() or "{}")
        if not isinstance(data, dict):
            return 0
        project = _project(data)
        session = _session(data)
        if project is None or session is None:
            return 0
        {"seen": seen, "edit": edit, "stop": stop}[mode](data, project, session)
    except Exception:  # noqa: BLE001 - a hook never fails a session
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
