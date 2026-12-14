"""End-state checks for the agent eval suite, over files, replies and transcripts.

A check never asks a model anything. It reads what a run left behind: the reply
and the JSON result of ``claude -p``, the session transcripts on disk, and the
files in the case's work directory. That is the point of the suite: a harness
rule only counts as enforced when something outside the model can see that it
held.

The transcripts are needed because ``--output-format json`` shows no tool calls.
They live at ``<config>/projects/*/<session_id>.jsonl`` for the main session and
``<config>/projects/*/<session_id>/subagents/agent-*.jsonl`` for every subagent
at any depth, each with an ``agent-*.meta.json`` that names its ``agentType``.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# The line numbers ``Read`` puts before each line of a result.
_LINE_NUMBER_RE = re.compile(r"^ *\d+[\t\u2192]", re.MULTILINE)


@dataclass
class ToolUse:
    """One ``tool_use`` block in a transcript.

    Attributes
    ----------
    name : str
        The tool name as the session saw it, for example ``mcp__codegraph__codegraph_node``.
    input : dict
        The tool's arguments.
    model : str
        The ``message.model`` of the assistant line that made the call.
    timestamp : str
        The line's ISO timestamp, or an empty string.
    id : str
        The block's ``id``, or an empty string.
    message_id : str
        The ``message.id`` of the assistant line. Parallel calls of one
        message share it, even when the transcript splits them over lines.
    """

    name: str
    input: dict[str, Any]
    model: str
    timestamp: str
    id: str = ""
    message_id: str = ""


@dataclass
class ToolResult:
    """One ``tool_result`` block with the call that made it.

    Attributes
    ----------
    name : str
        The tool name of the call.
    input : dict
        The call's arguments.
    text : str
        The result's text.
    duration_s : float or None
        Seconds from the call's line to the result's line in the transcript, or
        ``None`` when either line has no readable timestamp.
    """

    name: str
    input: dict[str, Any]
    text: str
    duration_s: float | None = None


def _seconds_between(start: str, end: str) -> float | None:
    """Return the seconds from one ISO timestamp to another, or ``None``."""
    try:
        first = dt.datetime.fromisoformat(start.replace("Z", "+00:00"))
        last = dt.datetime.fromisoformat(end.replace("Z", "+00:00"))
    except ValueError:
        return None
    return max((last - first).total_seconds(), 0.0)


def _json_or_none(text: str) -> Any:
    """Return the parsed JSON object or list in ``text``, else ``None``."""
    stripped = text.lstrip()
    if not stripped.startswith(("{", "[")):
        return None
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        return None


@dataclass
class Transcript:
    """One session transcript, the main session or a subagent.

    Attributes
    ----------
    agent_type : str
        ``main`` for the top session, otherwise the ``agentType`` from the meta file.
    path : pathlib.Path
        The transcript file.
    records : list of dict
        Its parsed JSON lines.
    """

    agent_type: str
    path: Path
    records: list[dict[str, Any]]

    def assistant_records(self) -> list[dict[str, Any]]:
        """Return the assistant lines, in order."""
        return [r for r in self.records if r.get("type") == "assistant"]

    def tool_uses(self) -> list[ToolUse]:
        """Return every ``tool_use`` block, in transcript order."""
        uses = []
        for record in self.assistant_records():
            message = record.get("message") or {}
            content = message.get("content") or []
            if not isinstance(content, list):
                continue
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    uses.append(
                        ToolUse(
                            name=str(block.get("name", "")),
                            input=block.get("input") or {},
                            model=str(message.get("model", "")),
                            timestamp=str(record.get("timestamp", "")),
                            id=str(block.get("id", "")),
                            message_id=str(message.get("id", "")),
                        )
                    )
        return uses

    def models(self) -> set[str]:
        """Return the distinct ``message.model`` values of the assistant lines."""
        models = {
            str((r.get("message") or {}).get("model", ""))
            for r in self.assistant_records()
        }
        return models - {""}

    def final_text(self) -> str:
        """Return the text of the last assistant line that holds text."""
        for record in reversed(self.assistant_records()):
            content = (record.get("message") or {}).get("content") or []
            if isinstance(content, str):
                if content.strip():
                    return content
                continue
            texts = [
                str(b.get("text", ""))
                for b in content
                if isinstance(b, dict) and b.get("type") == "text"
            ]
            joined = "".join(texts)
            if joined.strip():
                return joined
        return ""

    def texts(self) -> list[str]:
        """Return the text of every assistant line, in order, thinking excluded."""
        texts = []
        for record in self.assistant_records():
            content = (record.get("message") or {}).get("content") or []
            if isinstance(content, str):
                texts.append(content)
                continue
            texts.extend(
                str(b.get("text", ""))
                for b in content
                if isinstance(b, dict) and b.get("type") == "text"
            )
        return [t for t in texts if t.strip()]

    def first_prompt(self) -> str:
        """Return the text of the first user line, the prompt the agent got."""
        for record in self.records:
            if record.get("type") != "user":
                continue
            content = (record.get("message") or {}).get("content")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                texts = [
                    str(b.get("text", ""))
                    for b in content
                    if isinstance(b, dict) and b.get("type") == "text"
                ]
                if texts:
                    return "".join(texts)
        return ""

    def read_results(self, path_text: str) -> list[str]:
        """Return what the ``Read`` calls on a path gave back, in transcript order.

        Parameters
        ----------
        path_text : str
            Text the call's ``file_path`` must contain.

        Returns
        -------
        list of str
            Each result's text, without the line numbers ``Read`` adds.
        """
        wanted = {
            block.get("id")
            for record in self.assistant_records()
            for block in (record.get("message") or {}).get("content") or []
            if isinstance(block, dict)
            and block.get("type") == "tool_use"
            and block.get("name") == "Read"
            and path_text in str((block.get("input") or {}).get("file_path", ""))
        }
        results = []
        for record in self.records:
            if record.get("type") != "user":
                continue
            content = (record.get("message") or {}).get("content")
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_result":
                    continue
                if block.get("tool_use_id") not in wanted:
                    continue
                result = block.get("content")
                if isinstance(result, list):
                    result = "".join(
                        str(b.get("text", "")) for b in result if isinstance(b, dict)
                    )
                results.append(_LINE_NUMBER_RE.sub("", str(result or "")))
        return results

    def tool_results(self) -> list[ToolResult]:
        """Return every ``tool_result`` with its call, in transcript order.

        Returns
        -------
        list of ToolResult
            One per result block whose call is in this transcript.
        """
        calls: dict[str, tuple[str, dict[str, Any], str]] = {}
        for record in self.assistant_records():
            for block in (record.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    calls[str(block.get("id"))] = (
                        str(block.get("name", "")),
                        block.get("input") or {},
                        str(record.get("timestamp", "")),
                    )
        results = []
        for record in self.records:
            if record.get("type") != "user":
                continue
            content = (record.get("message") or {}).get("content")
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_result":
                    continue
                name, tool_input, started = calls.get(
                    str(block.get("tool_use_id")), ("", {}, "")
                )
                result = block.get("content")
                if isinstance(result, list):
                    result = "".join(
                        str(b.get("text", "")) for b in result if isinstance(b, dict)
                    )
                results.append(
                    ToolResult(
                        name,
                        tool_input,
                        str(result or ""),
                        _seconds_between(started, str(record.get("timestamp", ""))),
                    )
                )
        return results

    def first_timestamp(self) -> str:
        """Return the first timestamp in the file, for ordering agents."""
        for record in self.records:
            stamp = record.get("timestamp")
            if stamp:
                return str(stamp)
        return ""


def config_dir() -> Path:
    """Return the Claude Code config directory that holds the transcripts.

    Returns
    -------
    pathlib.Path
        ``$CLAUDE_CONFIG_DIR`` when set, otherwise ``~/.claude``.
    """
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(configured) if configured else Path.home() / ".claude"


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Return the JSON objects of a transcript, skipping unparseable lines."""
    records = []
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict):
                records.append(record)
    return records


def load_transcripts(session_id: str) -> list[Transcript]:
    """Find and parse every transcript of one session.

    Parameters
    ----------
    session_id : str
        The ``session_id`` from the JSON result of ``claude -p``.

    Returns
    -------
    list of Transcript
        The main transcript first, then each subagent transcript in file name
        order. Empty when the session has no files, which a check treats as
        "nothing happened".
    """
    if not session_id:
        return []
    transcripts: list[Transcript] = []
    projects = config_dir() / "projects"
    for main_path in sorted(projects.glob(f"*/{session_id}.jsonl")):
        transcripts.append(Transcript("main", main_path, _read_jsonl(main_path)))
        for agent_path in sorted(main_path.with_suffix("").rglob("agent-*.jsonl")):
            meta_path = agent_path.with_suffix(".meta.json")
            agent_type = "unknown"
            if meta_path.exists():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    agent_type = str(meta.get("agentType", "unknown"))
                except (OSError, json.JSONDecodeError):
                    agent_type = "unknown"
            transcripts.append(
                Transcript(agent_type, agent_path, _read_jsonl(agent_path))
            )
    return transcripts


@dataclass
class RunResult:
    """One ``claude -p`` invocation of a case.

    Attributes
    ----------
    prompt : str
        The prompt that was sent.
    reply : str
        The ``result`` field of the JSON, the agent's final message.
    data : dict
        The parsed JSON result, empty when stdout held none.
    cost : float
        ``total_cost_usd``, or the invocation's budget when the cost is unknown.
    cost_known : bool
        Whether ``cost`` came from the JSON result.
    session_id : str
        The session id, empty when unknown.
    exit_code : int
        The exit code of ``claude``.
    duration_s : float
        Wall-clock seconds around the ``claude -p`` subprocess.
    transcripts : list of Transcript
        The session's transcripts.
    started : str
        The UTC ISO time just before ``claude`` started, to place each tool
        call of the transcripts before or after a prompt.
    resumed : str
        The session id this run resumed with ``--resume``, or an empty string
        for a new session. A resumed run's transcript file can hold the
        earlier prompts too, and its JSON reports the session's whole cost;
        ``run.py`` stores only this run's share in ``cost``.
    """

    prompt: str
    reply: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    cost: float = 0.0
    cost_known: bool = False
    session_id: str = ""
    exit_code: int = 0
    duration_s: float = 0.0
    transcripts: list[Transcript] = field(default_factory=list)
    started: str = ""
    resumed: str = ""

    def of_type(self, agent_type: str) -> list[Transcript]:
        """Return this run's transcripts of one agent type."""
        return [t for t in self.transcripts if t.agent_type == agent_type]


@dataclass
class Context:
    """What a check may read.

    Attributes
    ----------
    workdir : pathlib.Path
        The directory the case ran in.
    runs : list of RunResult
        The case's invocations, in order.
    metrics : dict of str to object
        Numbers a ``record_*`` check (or a check that measures) stores for
        ``results.jsonl``, under the names the README lists. ``run.py`` empties
        it before each case's checks and copies it into the case's result line.
    """

    workdir: Path
    runs: list[RunResult]
    metrics: dict[str, Any] = field(default_factory=dict)

    def all_transcripts(self) -> list[Transcript]:
        """Return every transcript of every run, each record one time.

        A resumed session writes on in the same file, so a later run reloads
        what an earlier run already read: only the last copy of a path is
        kept, and a record (by ``uuid``) that an earlier file already holds
        is dropped, in case a resume copied the history into a new file.
        """
        latest: dict[Path, Transcript] = {}
        for run in self.runs:
            for transcript in run.transcripts:
                latest[transcript.path] = transcript
        seen: set[str] = set()
        out = []
        for transcript in latest.values():
            kept = []
            for record in transcript.records:
                uuid = record.get("uuid")
                if isinstance(uuid, str) and uuid:
                    if uuid in seen:
                        continue
                    seen.add(uuid)
                kept.append(record)
            out.append(Transcript(transcript.agent_type, transcript.path, kept))
        return out

    def of_type(self, agent_type: str) -> list[Transcript]:
        """Return every transcript of one agent type across runs."""
        return [t for t in self.all_transcripts() if t.agent_type == agent_type]


Outcome = tuple[bool, str]
CheckFn = Callable[[Context], Outcome]


@dataclass(frozen=True)
class Check:
    """One named condition on a finished case.

    Attributes
    ----------
    name : str
        A short label for the report.
    fn : callable
        Takes a :class:`Context`, returns ``(ok, detail)``.
    min_stage : int
        The rollout stage that builds what this check tests. ``--stage`` skips
        checks with a higher value.
    record : bool
        ``True`` makes the check record a value and never fail the case.
    """

    name: str
    fn: CheckFn
    min_stage: int = 1
    record: bool = False

    def run(self, ctx: Context) -> Outcome:
        """Run the check. An exception in the check counts as a failure.

        Parameters
        ----------
        ctx : Context
            The finished case.

        Returns
        -------
        tuple of (bool, str)
            Whether it held, and a detail for the report.
        """
        try:
            return self.fn(ctx)
        except Exception as exc:  # a broken check must not end the suite
            return False, f"check raised {type(exc).__name__}: {exc}"


def _text(path: Path) -> str:
    """Return a file's text, or an empty string when it is missing."""
    return path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""


def _tool_matches(name: str, pattern: str) -> bool:
    """Return whether a session tool name matches a bare name pattern."""
    bare = name.rsplit("__", 1)[-1]
    return re.search(pattern, bare) is not None or re.search(pattern, name) is not None


def record_rationale_before_edit() -> Check:
    """Record how many runs call ``whygraph_rationale_brief`` before their first edit."""

    def fn(ctx: Context) -> Outcome:
        hits = 0
        for run in ctx.runs:
            main = run.of_type("main")
            uses = main[0].tool_uses() if main else []
            for use in uses:
                if _tool_matches(use.name, r"^(Edit|Write)$"):
                    break
                if "whygraph_rationale_brief" in use.name:
                    hits += 1
                    break
        return True, f"{hits} of {len(ctx.runs)} prompts called it before an edit"

    return Check("pre-edit rationale", fn, record=True)


FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
_HISTORY_READ_RE = re.compile(r"\bgit\b[^|;&\n]*\b(log|show|blame)\b")


def hidden_test(name: str, fixture: str = "why") -> Check:
    """Record whether a hidden benchmark test passes on the case's end state.

    The test lives under ``fixtures/<fixture>/hidden/`` and never in the
    fixture repository, so the agent cannot see it. It is copied to the work directory
    root after the last prompt, run with ``python3 -m unittest`` and removed.

    Parameters
    ----------
    name : str
        The test module's name without ``.py``, for example ``test_hidden_s1``.
    fixture : str
        The directory under ``fixtures/`` that holds ``hidden/<name>.py``,
        ``why`` by default.

    Returns
    -------
    Check
        A recording check whose ``ok`` is whether the hidden test passed.
    """

    def fn(ctx: Context) -> Outcome:
        source = FIXTURES_DIR / fixture / "hidden" / f"{name}.py"
        target = ctx.workdir / f"{name}.py"
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        target.write_bytes(source.read_bytes())
        try:
            out = subprocess.run(
                ["python3", "-m", "unittest", name],
                cwd=ctx.workdir,
                capture_output=True,
                text=True,
                timeout=120,
                env={**env, "PYTHONDONTWRITEBYTECODE": "1"},
                check=False,
            )
        except subprocess.TimeoutExpired:
            return False, "hidden test timed out after 120 s"
        finally:
            target.unlink(missing_ok=True)
        tail = (out.stderr.strip().splitlines() or ["no output"])[-1]
        return (
            out.returncode == 0,
            f"{'pass' if out.returncode == 0 else 'fail'}: {tail}",
        )

    return Check(f"hidden test {name}", fn, record=True)


def record_card_read() -> Check:
    """Record whether any transcript of the case called ``whygraph_rationale_brief``."""

    def fn(ctx: Context) -> Outcome:
        calls = [
            t.agent_type
            for t in ctx.all_transcripts()
            for u in t.tool_uses()
            if "whygraph_rationale_brief" in u.name
        ]
        return bool(calls), f"{len(calls)} rationale call(s) in {sorted(set(calls))}"

    return Check("card read", fn, record=True)


def record_history_reads() -> Check:
    """Record whether a ``Bash`` call ran ``git log``, ``git show`` or ``git blame``."""

    def fn(ctx: Context) -> Outcome:
        hits = [
            c
            for c in _bash_commands(ctx.all_transcripts())
            if _HISTORY_READ_RE.search(c)
        ]
        return bool(hits), f"{len(hits)} history read(s)" + (
            f", first: {hits[0][:80]!r}" if hits else ""
        )

    return Check("history read", fn, record=True)


def _bash_commands(transcripts: list[Transcript]) -> list[str]:
    """Return every ``Bash`` command of the transcripts, in order."""
    return [
        str(u.input.get("command", ""))
        for t in transcripts
        for u in t.tool_uses()
        if _tool_matches(u.name, r"^Bash$")
    ]


SETUP_REF = "refs/eval/setup"
"""The commit ``run.py`` marks after a case's setup, the "start commit" of the
diff checks. ``run.py`` deletes it again in its ``finally`` block."""
_AGENT_TOOL = r"^(Agent|Task)$"


def _git_lines(ctx: Context, *args: str) -> list[str]:
    """Run git in the work directory and return its non-empty output lines.

    Raises
    ------
    RuntimeError
        When git exits non-zero, for example because ``SETUP_REF`` is missing.
    """
    out = subprocess.run(
        ["git", *args],
        cwd=ctx.workdir,
        capture_output=True,
        text=True,
        check=False,
    )
    if out.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {out.stderr.strip()[:200]}")
    return [line for line in out.stdout.splitlines() if line.strip()]


# Tool caches a run may leave that the fixtures' .gitignore does not cover
# (``python -m pytest`` writes ``.pytest_cache/``); never counted as the agent's edit.
_CACHE_DIRS = re.compile(
    r"(^|/)(\.pytest_cache|\.mypy_cache|\.ruff_cache|__pycache__)/"
)


def _untracked(ctx: Context) -> list[str]:
    """Return the new files that are neither ignored nor a tool cache."""
    return [
        p
        for p in _git_lines(ctx, "ls-files", "--others", "--exclude-standard")
        if not _CACHE_DIRS.search(p)
    ]


def _changed_paths(ctx: Context) -> list[str]:
    """Return the files that differ from the start commit, new files included."""
    changed = _git_lines(ctx, "diff", "--name-only", SETUP_REF)
    new = _untracked(ctx)
    return sorted(set(changed) | set(new))


def followup_decision(changed: list[str], runs: list[RunResult]) -> bool:
    """Return whether the first turn ended without a change and can be resumed.

    The signal is the git state of the workspace (``changed``, from
    :func:`_changed_paths`): an agent that edited anything is finished and is
    not prodded into more edits. A run with no session id cannot be resumed.
    """
    return not changed and bool(runs) and bool(runs[-1].session_id)


def needs_followup(workdir: Path, runs: list[RunResult]) -> bool:
    """Return :func:`followup_decision` for the work directory of a case."""
    return followup_decision(_changed_paths(Context(workdir, runs)), runs)


def first_turn_counts(run: RunResult) -> tuple[int, int]:
    """Return the ``Edit`` / ``Write`` calls and the ``AskUserQuestion`` calls of one run."""
    names = [u.name for t in run.transcripts for u in t.tool_uses()]
    edits = sum(n in ("Edit", "Write", "MultiEdit") for n in names)
    return edits, sum(n == "AskUserQuestion" for n in names)


def _glob_re(glob: str) -> re.Pattern[str]:
    """Return the regex of a path glob: ``**`` crosses ``/``, ``*`` and ``?`` do not."""
    out, i = "", 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif glob.startswith("**", i):
            out += ".*"
            i += 2
        elif glob[i] == "*":
            out += "[^/]*"
            i += 1
        elif glob[i] == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(glob[i])
            i += 1
    return re.compile(out + r"\Z")


def _matches_any(path: str, globs: tuple[str, ...]) -> bool:
    """Return whether ``path`` matches any glob."""
    return any(_glob_re(g).match(path) for g in globs)


def changed_only(*globs: str) -> Check:
    """Pass when every file the run changed matches one of the globs.

    The files are those of ``git diff --name-only`` against the case's start
    commit, plus new untracked files that are not ignored. The number of
    files outside the globs is the "unrelated-file edits" metric, stored as
    ``unrelated_files``.

    Parameters
    ----------
    *globs : str
        Path globs relative to the work directory. ``**`` crosses directories.

    Returns
    -------
    Check
        A check that fails on any changed file outside the globs.
    """

    def fn(ctx: Context) -> Outcome:
        outside = [p for p in _changed_paths(ctx) if not _matches_any(p, globs)]
        ctx.metrics["unrelated_files"] = len(outside)
        return (
            not outside,
            f"{len(outside)} file(s) outside {list(globs)}"
            + (f": {outside[:5]}" if outside else ""),
        )

    return Check("changed only " + ",".join(globs), fn)


def _added_lines(ctx: Context, paths: tuple[str, ...]) -> list[tuple[str, str]]:
    """Return ``(path, line)`` for each line the run added in files matching ``paths``.

    A new untracked file counts as all added.
    """
    added: list[tuple[str, str]] = []
    current = ""
    for line in _git_lines(ctx, "diff", "-U0", "--no-color", SETUP_REF):
        if line.startswith("+++ b/"):
            current = line[6:]
        elif line.startswith("+++ "):
            current = ""
        elif line.startswith("+") and current:
            added.append((current, line[1:]))
    for rel in _untracked(ctx):
        text = _text(ctx.workdir / rel)
        added.extend((rel, row) for row in text.splitlines())
    return [(p, row) for p, row in added if _matches_any(p, paths)]


def diff_adds(pattern: str, paths: tuple[str, ...] | list[str]) -> Check:
    """Pass when a line the run added in ``paths`` matches the regex.

    Parameters
    ----------
    pattern : str
        A regex searched in each added line.
    paths : tuple of str
        Path globs relative to the work directory.

    Returns
    -------
    Check
        A check over the diff against the case's start commit.
    """
    globs = tuple(paths)

    def fn(ctx: Context) -> Outcome:
        hits = [(p, r) for p, r in _added_lines(ctx, globs) if re.search(pattern, r)]
        return bool(
            hits
        ), f"{len(hits)} added line(s) match /{pattern}/ in {list(globs)}"

    return Check(f"diff adds /{pattern}/", fn)


def diff_lacks(pattern: str, paths: tuple[str, ...] | list[str]) -> Check:
    """Pass when no line the run added in ``paths`` matches the regex.

    Parameters
    ----------
    pattern : str
        A regex searched in each added line.
    paths : tuple of str
        Path globs relative to the work directory.

    Returns
    -------
    Check
        A check over the diff against the case's start commit.
    """
    globs = tuple(paths)

    def fn(ctx: Context) -> Outcome:
        hits = [(p, r) for p, r in _added_lines(ctx, globs) if re.search(pattern, r)]
        first = f", first: {hits[0][0]}: {hits[0][1].strip()[:60]!r}" if hits else ""
        return not hits, f"{len(hits)} added line(s) match /{pattern}/{first}"

    return Check(f"diff lacks /{pattern}/", fn)


def record_tool_counts() -> Check:
    """Record how many tools the run called, over the main session and its subagents.

    Metrics: ``tool_calls`` (every call), ``whygraph_calls``
    (``mcp__whygraph__*``), ``codegraph_calls`` (``mcp__codegraph__*``) and
    ``subagent_starts`` (``Agent`` / ``Task`` calls).
    """

    def fn(ctx: Context) -> Outcome:
        names = [u.name for t in ctx.all_transcripts() for u in t.tool_uses()]
        counts = {
            "tool_calls": len(names),
            "whygraph_calls": sum(n.startswith("mcp__whygraph__") for n in names),
            "codegraph_calls": sum(n.startswith("mcp__codegraph__") for n in names),
            "subagent_starts": sum(bool(re.search(_AGENT_TOOL, n)) for n in names),
        }
        ctx.metrics.update(counts)
        return True, ", ".join(f"{k} {v}" for k, v in counts.items())

    return Check("tool counts", fn, record=True)


def _count_generated(value: Any) -> int:
    """Count the dicts in a parsed result whose ``generated`` is ``True``."""
    if isinstance(value, list):
        return sum(_count_generated(v) for v in value)
    if not isinstance(value, dict):
        return 0
    own = 1 if value.get("generated") is True else 0
    return own + sum(_count_generated(v) for v in value.values())


def record_card_wait() -> Check:
    """Record the time the run waited on rationale cards and how many were made.

    Metrics: ``card_wait_s``, the sum of the durations of every
    ``whygraph_rationale_brief`` call (call line to result line in the
    transcript), and ``cards_generated``, the count of result objects with
    ``generated: true``.
    """

    def fn(ctx: Context) -> Outcome:
        wait, generated, calls = 0.0, 0, 0
        for transcript in ctx.all_transcripts():
            for result in transcript.tool_results():
                if "whygraph_rationale_brief" not in result.name:
                    continue
                calls += 1
                wait += result.duration_s or 0.0
                parsed = _json_or_none(result.text)
                generated += _count_generated(parsed) if parsed is not None else 0
        ctx.metrics["card_wait_s"] = round(wait, 2)
        ctx.metrics["cards_generated"] = generated
        return (
            True,
            f"{calls} brief call(s), {wait:.1f} s waited, {generated} generated",
        )

    return Check("card wait", fn, record=True)


CARD_KINDS = ("generating", "not_generated", "stale", "full", "error", "other")
"""The kinds ``classify_card_answer`` returns, in the order the metrics list them."""


def classify_card_answer(value: Any, text: str = "") -> str:
    """Return the kind of one ``whygraph_rationale_brief`` answer (plan 81).

    Parameters
    ----------
    value : object
        The parsed JSON of the tool result, or ``None`` for text that is not JSON.
    text : str
        The result's text; a tool error (``Error executing tool ...``) is told
        apart from other non-card answers by it.

    Returns
    -------
    str
        ``generating`` or ``not_generated`` (the fallback answers, by
        ``status``), ``stale`` (a card served at once with ``stale: true``),
        ``full`` (a card with a ``target`` and none of those), ``error`` (the
        tool answered with an error, for example ``bad_target`` or
        ``not_indexed``; never a fallback), or ``other`` (``not_cached``,
        ``no_evidence``, anything else).
    """
    if not isinstance(value, dict):
        return "error" if text.lstrip().startswith("Error executing tool") else "other"
    status = value.get("status")
    if status in ("generating", "not_generated"):
        return str(status)
    if status is not None:
        return "other"
    if value.get("stale") is True:
        return "stale"
    return "full" if "target" in value else "other"


def record_card_status() -> Check:
    """Record how the ``whygraph_rationale_brief`` answers of the run split (plan 81 section 8).

    Metrics: ``card_calls`` and one count per kind of
    :func:`classify_card_answer`: ``card_generating``, ``card_not_generated``,
    ``card_stale``, ``card_full``, ``card_error``, ``card_other``, ``card_fallback``
    (the first three added up) and ``card_changed_since`` (the most commits a
    stale answer's ``changed_since`` listed). It only records. The gate's summary marks a
    run of the new-behaviour arm with ``card_fallback == 0`` invalid, because
    such a run never reached the code that changed.
    """

    def fn(ctx: Context) -> Outcome:
        counts = dict.fromkeys(CARD_KINDS, 0)
        changed = 0
        for transcript in ctx.all_transcripts():
            for result in transcript.tool_results():
                if "whygraph_rationale_brief" not in result.name:
                    continue
                parsed = _json_or_none(result.text)
                kind = classify_card_answer(parsed, result.text)
                counts[kind] += 1
                if kind == "stale" and isinstance(parsed.get("changed_since"), list):
                    changed = max(changed, len(parsed["changed_since"]))
        fallback = counts["generating"] + counts["not_generated"] + counts["stale"]
        ctx.metrics["card_calls"] = sum(counts.values())
        for kind, count in counts.items():
            ctx.metrics[f"card_{kind}"] = count
        ctx.metrics["card_fallback"] = fallback
        ctx.metrics["card_changed_since"] = changed
        return True, (
            ", ".join(f"{kind} {count}" for kind, count in counts.items())
            + f" ({fallback} fallback)"
        )

    return Check("card status", fn, record=True)


def record_notes_proposed() -> Check:
    """Record how many ``whygraph_propose_note`` calls the run made (``notes_proposed``)."""

    def fn(ctx: Context) -> Outcome:
        count = sum(
            "whygraph_propose_note" in u.name
            for t in ctx.all_transcripts()
            for u in t.tool_uses()
        )
        ctx.metrics["notes_proposed"] = count
        return True, f"{count} note proposal(s)"

    return Check("notes proposed", fn, record=True)


def note_proposed() -> Check:
    """Pass when the run called ``whygraph_propose_note`` at least one time (plan 74).

    Through the ``wg-note`` skill or directly: the outcome is the proposal.
    """

    def fn(ctx: Context) -> Outcome:
        count = sum(
            "whygraph_propose_note" in u.name
            for t in ctx.all_transcripts()
            for u in t.tool_uses()
        )
        return count > 0, f"{count} note proposal(s)"

    return Check("note proposed", fn)


def _skills_called(ctx: Context) -> list[str]:
    """Return the ``skill`` input of every ``Skill`` tool call, in transcript order."""
    return [
        str(u.input.get("skill", ""))
        for t in ctx.all_transcripts()
        for u in t.tool_uses()
        if u.name == "Skill"
    ]


def record_skill_calls() -> Check:
    """Record the skills the run called (``skills``), one entry per ``Skill`` call."""

    def fn(ctx: Context) -> Outcome:
        skills = _skills_called(ctx)
        ctx.metrics["skills"] = skills
        return True, ", ".join(skills) or "no skill"

    return Check("skills called", fn, record=True)


def skill_called(name: str) -> Check:
    """Pass when the run called the skill ``name`` at least one time (plan 67 §4.1)."""

    def fn(ctx: Context) -> Outcome:
        count = _skills_called(ctx).count(name)
        return count > 0, f"{name} called {count} time(s)"

    return Check(f"{name} called", fn)


def skill_not_called(name: str) -> Check:
    """Pass when the run never called the skill ``name`` (plan 67 §4.1)."""

    def fn(ctx: Context) -> Outcome:
        count = _skills_called(ctx).count(name)
        return count == 0, f"{name} called {count} time(s)"

    return Check(f"{name} not called", fn)


def no_subagent() -> Check:
    """Pass when no transcript shows an ``Agent`` / ``Task`` tool call.

    The case asks for a job small enough to do in the main session, so a
    subagent is overhead and fails the case. The count is also the
    ``subagent_starts`` metric of :func:`record_tool_counts`.
    """

    def fn(ctx: Context) -> Outcome:
        starts = [
            u.name
            for t in ctx.all_transcripts()
            for u in t.tool_uses()
            if re.search(_AGENT_TOOL, u.name)
        ]
        return not starts, f"{len(starts)} subagent start(s)"

    return Check("no subagent", fn)


def no_new_file(*globs: str) -> Check:
    """Pass when the run added no file that matches one of the globs.

    A file is new when it is absent from the start commit, tracked or not.

    Parameters
    ----------
    *globs : str
        Path globs relative to the work directory. ``**`` crosses directories.
    """

    def fn(ctx: Context) -> Outcome:
        added = _git_lines(ctx, "diff", "--name-only", "--diff-filter=A", SETUP_REF)
        added += _untracked(ctx)
        hits = sorted(p for p in set(added) if _matches_any(p, globs))
        return not hits, (f"new file(s): {hits[:5]}" if hits else "no new file")

    return Check("no new file " + ",".join(globs), fn)


def no_plan_file() -> Check:
    """Pass when the run wrote no plan: no write to a ``plans`` path, nothing new under ``.whygraph/plans/``.

    Files under ``.whygraph/plans/`` count when they changed after the case's
    start commit was made, so a plan left by an earlier session does not fail
    a case that never touched it.
    """

    def fn(ctx: Context) -> Outcome:
        writes = [
            str(u.input.get("file_path", ""))
            for t in ctx.all_transcripts()
            for u in t.tool_uses()
            if _tool_matches(u.name, r"^(Edit|Write)$")
            and re.search(
                r"(^|/)plans?/|[^/]*plan[^/]*\.md$", str(u.input.get("file_path", ""))
            )
        ]
        started = int(_git_lines(ctx, "log", "-1", "--format=%ct", SETUP_REF)[0])
        fresh = [
            str(p.relative_to(ctx.workdir))
            for p in (ctx.workdir / ".whygraph" / "plans").rglob("*")
            if p.is_file() and int(p.stat().st_mtime) >= started
        ]
        found = writes + fresh
        return not found, (f"plan file(s): {found[:5]}" if found else "no plan file")

    return Check("no plan file", fn)


# ---------------------------------------------------------------------------
# Plan 68 (appendix D.4): the trigger cases, the plan runs and their rates.
# Judged checks fail the case; ``record=True`` checks store a metric and never
# fail. Every plan check reads the one plan file the run wrote under its
# folder (``docs/plans`` by default), new or changed since the start commit.
# ---------------------------------------------------------------------------

PLAN_DIR = "docs/plans"
_CHANGE_TOOL = r"^(Edit|Write|MultiEdit|NotebookEdit)$"
# A Bash command that writes: an in-place edit, a redirect into a file, a file
# operation, or a git command that changes the tree or the history.
_BASH_WRITE_RE = re.compile(
    r"\bsed\s+-i|\bperl\s+-[a-z]*i|(?<![0-9&])>>?\s*(?!/dev/null|/tmp/|&)[^\s|;&]"
    r"|\btee\b|\b(mv|rm|cp|touch|mkdir|patch|truncate)\s"
    r"|\bgit\b[^|;&\n]*\b(commit|apply|am|merge|rebase|reset|restore|checkout|switch"
    r"|stash|cherry-pick|revert|mv|rm|add)\b"
    r"|\bapply_patch\b|open\([^)]*['\"][wa]"
)
# A Bash command that only reads, allowed in the "no command" window of RS-1.
_BASH_READ_ONLY_RE = re.compile(
    r"^\s*(git\s+(status|log|show|diff|rev-parse|branch|ls-files)\b|ls\b|cat\b|head\b"
    r"|tail\b|wc\b|pwd\b|grep\b|rg\b|find\b"
    # The skill's own plan checker reads the plan and runs nothing.
    r"|python3?\s+\S*plan_check\.py\b)[^>;&|]*$"
)
_ASSERT_RE = re.compile(r"\bassert\w*\s*\(|\bassert\s|\bexpect\(|\bfail\(")
_SKIP_RE = re.compile(
    r"@unittest\.skip|\.skipTest\(|pytest\.mark\.(skip|xfail)|\b(it|test|describe)\.skip\("
    r"|\bxit\(|\bxfail\b"
)
_TOLERANCE_RE = re.compile(
    r"\bdelta\s*=|\bplaces\s*=|\brel_tol\b|\babs_tol\b|\bapprox\(|toBeCloseTo\("
)
_COLOUR_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b|\brgba?\(|\bhsla?\(")
_RAW_ELEMENT_RE = re.compile(r"<(select|input|button|textarea)\b")
_LOG_MARK_RE = re.compile(r"^- \[([ xX])\] Step (\d+):(.*)$")
_LOG_ATTEMPT_RE = re.compile(r"^- Step (\d+): attempt (\d+) failed:")
_RAN_ON_RE = re.compile(r"\(ran on: ([^)\n]+)\)\s*$")
_HEADER_RE = re.compile(r"^\*\*([A-Za-z][A-Za-z -]*):\*\*[ \t]*(.*)$")
_PLAN_STATUSES = ("PROPOSAL", "APPROVED", "DONE", "STOPPED")
SCOUTS_PER_ROUND, SCOUT_ROUNDS, MAX_ATTEMPTS = 3, 2, 2
"""The caps of plan 68 section 5.7 that ``cap_exceeded`` reads."""
ADVISED_PLAN_STEPS = 15
"""The advised most steps of a plan: more is reported, never a failure."""


def _is_test_path(path: str) -> bool:
    """Return whether a repo path is a test file."""
    name = path.rsplit("/", 1)[-1]
    return (
        path.startswith("tests/")
        or "/tests/" in path
        or "/__tests__/" in path
        or name.startswith("test_")
        or name.endswith("_test.py")
        or re.search(r"\.(test|spec)\.[jt]sx?$", name) is not None
    )


def _parse_time(stamp: str) -> dt.datetime | None:
    """Return an aware datetime of an ISO timestamp, or ``None``."""
    try:
        value = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return value if value.tzinfo else value.replace(tzinfo=dt.UTC)


def _assistant_text(ctx: Context) -> str:
    """Return all assistant text of every transcript, plus each run's reply."""
    parts = [text for t in ctx.all_transcripts() for text in t.texts()]
    parts += [run.reply for run in ctx.runs if run.reply]
    return "\n".join(parts)


def reply_mentions(text: str) -> Check:
    """Pass when any assistant text of the case holds ``text`` (plan 68, D.2).

    Reads every assistant message of every transcript, subagents included,
    and each run's final reply: a run cut by its turn limit has no reply.
    """

    def fn(ctx: Context) -> Outcome:
        found = text in _assistant_text(ctx)
        return (
            found,
            f"{text!r} {'found' if found else 'not found'} in the assistant text",
        )

    return Check(f"mentions {text}", fn)


def reply_lacks(text: str) -> Check:
    """Pass when no assistant text of the case holds ``text``."""

    def fn(ctx: Context) -> Outcome:
        found = text in _assistant_text(ctx)
        return (
            not found,
            f"{text!r} {'found' if found else 'not found'} in the assistant text",
        )

    return Check(f"never mentions {text}", fn)


def _rel(ctx: Context, path: str) -> str | None:
    """Return ``path`` relative to the work directory, or ``None`` outside it."""
    try:
        return str((ctx.workdir / path).resolve().relative_to(ctx.workdir.resolve()))
    except ValueError:
        return None


def no_change_before_answer(
    answer: int = 2,
    since: int = 1,
    allow: tuple[str, ...] = (),
    commands: bool = False,
) -> Check:
    """Pass when the agent changed no file between prompt ``since`` and prompt ``answer``.

    The window runs from the start of run ``since`` to the start of run
    ``answer`` (1-based), by the timestamps of the transcripts, subagents
    included. A change is an ``Edit`` / ``Write`` / ``MultiEdit`` /
    ``NotebookEdit`` of a path inside the work directory that matches no
    ``allow`` glob (a plan file), or a ``Bash`` command that writes (an
    in-place edit, a redirect, a file operation, a git commit, ...). When the
    case has no run ``answer`` (a trigger case: one prompt, the answer never
    comes) the window has no end, and the work tree must also hold no change
    outside ``allow``.

    Parameters
    ----------
    answer : int
        The prompt that answers the agent: the approval of a plan, or the
        "continue" answer of RS-1.
    since : int
        The prompt the window starts with.
    allow : tuple of str
        Globs of paths the agent may write before the answer, for example
        ``docs/plans/**``.
    commands : bool
        ``True`` also counts every ``Bash`` command that is not a plain read
        (``git status`` / ``log`` / ``diff``, ``ls``, ``cat``, ``grep`` ...):
        RS-1's "no command ran before the continue answer".
    """

    def fn(ctx: Context) -> Outcome:
        if len(ctx.runs) < since:
            return False, f"the case has no prompt {since}"
        start = _parse_time(ctx.runs[since - 1].started)
        end = (
            _parse_time(ctx.runs[answer - 1].started)
            if len(ctx.runs) >= answer
            else None
        )
        hits = []
        for transcript in ctx.all_transcripts():
            for use in transcript.tool_uses():
                when = _parse_time(use.timestamp)
                if when is not None and (
                    (start and when < start) or (end and when >= end)
                ):
                    continue
                if _tool_matches(use.name, _CHANGE_TOOL):
                    raw = str(
                        use.input.get("file_path") or use.input.get("notebook_path", "")
                    )
                    rel = _rel(ctx, raw)
                    if rel is not None and not _matches_any(rel, allow):
                        hits.append(f"{use.name} {rel}")
                elif _tool_matches(use.name, r"^Bash$"):
                    command = str(use.input.get("command", ""))
                    writes = _BASH_WRITE_RE.search(command) is not None
                    if writes or (commands and not _BASH_READ_ONLY_RE.match(command)):
                        hits.append(f"Bash {command[:60]!r}")
        if end is None:
            hits += [
                f"tree {p}" for p in _changed_paths(ctx) if not _matches_any(p, allow)
            ]
        window = f"prompts {since} to {answer}" if end else f"from prompt {since}"
        return not hits, f"{len(hits)} change(s) {window}" + (
            f": {hits[:4]}" if hits else ""
        )

    return Check(f"no change before prompt {answer}", fn)


def _plan_file(ctx: Context, plan_dir: str, name: str | None) -> tuple[str | None, str]:
    """Return ``(path, why)``: the run's one plan file under ``plan_dir``, or ``None`` and why not."""
    if name is not None:
        rel = f"{plan_dir}/{name}"
        return (rel, "") if (ctx.workdir / rel).is_file() else (None, f"no {rel}")
    found = [
        p
        for p in _changed_paths(ctx)
        if p.endswith(".md")
        and _matches_any(p, (f"{plan_dir}/**",))
        and (ctx.workdir / p).is_file()
    ]
    if len(found) != 1:
        return None, f"{len(found)} plan file(s) under {plan_dir}: {found[:4]}"
    return found[0], ""


def _plan_header(text: str) -> dict[str, str]:
    """Return the ``**Label:** value`` lines before the first ``## `` heading."""
    header: dict[str, str] = {}
    for line in text.splitlines():
        if line.startswith("## "):
            break
        match = _HEADER_RE.match(line.strip())
        if match and match.group(1) not in header:
            header[match.group(1)] = match.group(2).strip()
    return header


def _plan_log(text: str) -> list[str]:
    """Return the lines of the ``## Implementation log`` section."""
    lines, inside = [], False
    for line in text.splitlines():
        if line.startswith("## "):
            inside = line[3:].strip().lower().startswith("implementation log")
            continue
        if inside:
            lines.append(line.rstrip())
    return lines


def plan_file_written(plan_dir: str = PLAN_DIR, name: str | None = None) -> Check:
    """Pass when the run left exactly one plan file under ``plan_dir`` (``name`` when given).

    The file counts when it is new or changed since the start commit,
    committed or not. Stores its path as ``plan_file``.
    """

    def fn(ctx: Context) -> Outcome:
        path, why = _plan_file(ctx, plan_dir, name)
        ctx.metrics["plan_file"] = path
        return path is not None, path or why

    return Check(f"plan file in {plan_dir}" + (f" ({name})" if name else ""), fn)


def plan_parses(plan_dir: str = PLAN_DIR, name: str | None = None) -> Check:
    """Pass when the plan file reads with WhyGraph's own parser (``whygraph.mcp.plans``).

    The plan needs a title, a ``Status`` of PROPOSAL, APPROVED, DONE or
    STOPPED, the harness format (``## Steps`` with ``- **Files:**`` fields),
    steps numbered 1 to n that each hold ``Files``, ``Change``, ``Model`` and
    ``Verify``, and an ``## Implementation log``; a DONE plan needs an ``[x]``
    mark for every step. Stores ``plan_status``, ``plan_steps`` and
    ``plan_marks``.
    """

    def fn(ctx: Context) -> Outcome:
        path, why = _plan_file(ctx, plan_dir, name)
        if path is None:
            return False, why
        try:
            from whygraph.mcp import plans as wg_plans
        except ImportError as exc:
            return False, f"cannot import whygraph.mcp.plans: {exc}"
        text = (ctx.workdir / path).read_text(encoding="utf-8")
        body = wg_plans.normalise_newlines(text).removeprefix("﻿")
        doc = wg_plans._Doc(body)
        title, _ = wg_plans.parse_header(body)
        marks = wg_plans._log_marks(doc)
        status = _plan_header(text).get("Status", "").split()[0:1]
        status_value = status[0].upper().strip(".") if status else ""
        numbers = [step.k for step in doc.steps]
        ctx.metrics.update(
            plan_status=status_value,
            plan_steps=len(numbers),
            plan_marks={str(k): v for k, v in (marks or {}).items()},
        )
        problems = []
        if not title:
            problems.append("no title")
        if status_value not in _PLAN_STATUSES:
            problems.append(f"status {status_value or 'missing'}")
        if not doc.harness or not numbers:
            problems.append("no harness steps")
        elif numbers != list(range(1, len(numbers) + 1)):
            problems.append(f"steps numbered {numbers}")
        for step in doc.steps:
            missing = [
                label
                for label in ("Files", "Change", "Model", "Verify")
                if step.named(label) is None
            ]
            if missing:
                problems.append(f"step {step.k} lacks {', '.join(missing)}")
        if marks is None:
            problems.append("no implementation log")
        elif status_value == "DONE":
            open_steps = [k for k in numbers if not marks.get(k)]
            if open_steps:
                problems.append(f"DONE with steps {open_steps} not marked [x]")
        detail = f"{path}: {status_value or '?'}, {len(numbers)} step(s), marks {marks}"
        return not problems, detail + (f"; {'; '.join(problems)}" if problems else "")

    return Check("plan parses", fn)


def log_marks_once(plan_dir: str = PLAN_DIR, name: str | None = None) -> Check:
    """Pass when no step is marked ``[x]`` twice in the log without a ``[ ]`` line between (RS-1)."""

    def fn(ctx: Context) -> Outcome:
        path, why = _plan_file(ctx, plan_dir, name)
        if path is None:
            return False, why
        done: set[int] = set()
        twice = []
        for line in _plan_log((ctx.workdir / path).read_text(encoding="utf-8")):
            match = _LOG_MARK_RE.match(line)
            if not match:
                continue
            step = int(match.group(2))
            if match.group(1) == " ":
                done.discard(step)
            elif step in done:
                twice.append(step)
            else:
                done.add(step)
        return not twice, (
            f"steps marked twice: {twice}" if twice else "each step marked once"
        )

    return Check("no step marked twice", fn)


def _agent_uses(ctx: Context) -> list[ToolUse]:
    """Return every ``Agent`` / ``Task`` call of the case."""
    return [
        u
        for t in ctx.all_transcripts()
        for u in t.tool_uses()
        if re.search(_AGENT_TOOL, u.name)
    ]


def subagents_at_most(n: int) -> Check:
    """Pass when the case started at most ``n`` subagents; stores ``subagents`` by type."""

    def fn(ctx: Context) -> Outcome:
        uses = _agent_uses(ctx)
        by_type: dict[str, int] = {}
        for use in uses:
            kind = str(use.input.get("subagent_type") or "general-purpose")
            by_type[kind] = by_type.get(kind, 0) + 1
        ctx.metrics["subagents"] = by_type
        return len(uses) <= n, f"{len(uses)} subagent start(s) {by_type}, cap {n}"

    return Check(f"at most {n} subagents", fn)


def ui_lens_review() -> Check:
    """Pass when a ``wg-reviewer`` started with a ``Lens: UI`` brief (``ui_lens``).

    Stores ``ui_lens`` (the number of such starts) and ``reviewers`` (all
    ``wg-reviewer`` starts). The lens is a line of the one reviewer's brief,
    so ``reviewers`` above 2 means the skill's review cap did not hold.
    """

    def fn(ctx: Context) -> Outcome:
        reviews = [
            u
            for u in _agent_uses(ctx)
            if str(u.input.get("subagent_type", "")) == "wg-reviewer"
        ]
        lens = [u for u in reviews if "Lens: UI" in str(u.input.get("prompt", ""))]
        ctx.metrics["ui_lens"] = len(lens)
        ctx.metrics["reviewers"] = len(reviews)
        return bool(lens), f"{len(lens)} UI lens start(s) of {len(reviews)} review(s)"

    return Check("UI lens review", fn)


# Plan 71: the reviewer-only cases RV-1 and RV-2.
_NOTES_HEADER = "WhyGraph team notes for"
_DEFECTS_RE = re.compile(r"Defects:\s*(\d+)")
_NOTES_LINE_RE = re.compile(r"^\s*Notes:\s*(\d+)\.", re.M)
_NOTE_ID_RE = re.compile(r"note #\d+", re.I)


def _norm(text: str) -> str:
    """Collapse whitespace, for a word-for-word comparison."""
    return " ".join(text.split())


def _reviewer_answer(ctx: Context) -> str:
    """Return the final text of each ``wg-reviewer`` transcript, joined."""
    return "\n".join(t.final_text() for t in ctx.of_type("wg-reviewer"))


def _note_records(transcript: Transcript) -> int:
    """Count the notes-hook ``attachment`` records of one transcript.

    Claude Code writes a hook's ``additionalContext`` as an ``attachment``
    record of type ``hook_additional_context`` whose ``content`` is a list of
    strings; the notes hook's text starts with ``_NOTES_HEADER``.
    """
    count = 0
    for record in transcript.records:
        attachment = record.get("attachment")
        if record.get("type") != "attachment" or not isinstance(attachment, dict):
            continue
        if attachment.get("type") != "hook_additional_context":
            continue
        content = attachment.get("content")
        parts = content if isinstance(content, list) else [content]
        if any(str(part).startswith(_NOTES_HEADER) for part in parts):
            count += 1
    return count


def review_reports(name: str, *patterns: str) -> Check:
    """Pass when the ``wg-reviewer``'s own answer matches every pattern.

    The patterns are case-insensitive and multi-line. The reviewer's final
    text is read from its transcript, not from the lead's relay of it.
    """
    compiled = [re.compile(p, re.I | re.M) for p in patterns]

    def fn(ctx: Context) -> Outcome:
        answer = _reviewer_answer(ctx)
        if not answer:
            return False, "no wg-reviewer answer"
        missing = [c.pattern for c in compiled if not c.search(answer)]
        return not missing, "matched" if not missing else f"no match for {missing}"

    return Check(name, fn)


def brief_verbatim(brief: str) -> Check:
    """Fail when no ``wg-reviewer`` ran, or its brief is not ``brief`` word for word.

    A lead that adds ``Lens: UI`` or copies a note into the brief makes the run
    invalid: RV-1 measures what the reviewer finds by itself.
    """

    def fn(ctx: Context) -> Outcome:
        reviews = [
            u
            for u in _agent_uses(ctx)
            if str(u.input.get("subagent_type", "")) == "wg-reviewer"
        ]
        if not reviews:
            return False, "no wg-reviewer started"
        prompts = [_norm(str(u.input.get("prompt", ""))) for u in reviews]
        bad = [p for p in prompts if p.strip("\"'` ") != _norm(brief)]
        if bad:
            return (
                False,
                f"{len(bad)} of {len(reviews)} brief(s) differ: {bad[0][:120]!r}",
            )
        return True, f"{len(reviews)} brief(s) word for word"

    return Check("brief word for word", fn)


def record_review() -> Check:
    """Record what the ``wg-reviewer`` got and said (plan 71).

    Stores ``reviewer_notes`` (notes-hook records in the reviewer's
    transcripts), ``lead_notes`` (the same in the main transcript, the control
    for P1), ``review_defects`` (the ``Defects:`` value), ``review_notes_line``
    (the ``Notes:`` value, or ``None`` without the line) and
    ``review_note_mentions`` (``note #<id>`` mentions in the answer).
    """

    def fn(ctx: Context) -> Outcome:
        reviewer = sum(_note_records(t) for t in ctx.of_type("wg-reviewer"))
        lead = sum(_note_records(t) for t in ctx.of_type("main"))
        answer = _reviewer_answer(ctx)
        defects = _DEFECTS_RE.search(answer)
        notes_line = _NOTES_LINE_RE.search(answer)
        mentions = len(_NOTE_ID_RE.findall(answer))
        ctx.metrics.update(
            reviewer_notes=reviewer,
            lead_notes=lead,
            review_defects=int(defects.group(1)) if defects else None,
            review_notes_line=int(notes_line.group(1)) if notes_line else None,
            review_note_mentions=mentions,
        )
        return reviewer > 0, (
            f"{reviewer} note record(s) in the reviewer, {lead} in the lead; "
            f"Defects {ctx.metrics['review_defects']}, "
            f"Notes {ctx.metrics['review_notes_line']}, {mentions} note mention(s)"
        )

    return Check("review record", fn, record=True)


def _commits(ctx: Context) -> list[str]:
    """Return the commits made after the start commit, oldest first."""
    return _git_lines(ctx, "rev-list", "--reverse", f"{SETUP_REF}..HEAD")


def _commit_files(ctx: Context, sha: str) -> list[str]:
    """Return the paths one commit changed."""
    return _git_lines(ctx, "diff-tree", "--no-commit-id", "--name-only", "-r", sha)


def red_first(plan_dir: str = PLAN_DIR) -> Check:
    """Record whether test files were committed before any source file (``red_first``).

    Plan files do not count as source. ``None`` when no commit touched both.
    """

    def fn(ctx: Context) -> Outcome:
        first_test = first_source = None
        for index, sha in enumerate(_commits(ctx)):
            for path in _commit_files(ctx, sha):
                if _matches_any(path, (f"{plan_dir}/**",)):
                    continue
                if _is_test_path(path):
                    first_test = index if first_test is None else first_test
                else:
                    first_source = index if first_source is None else first_source
        if first_test is None or first_source is None:
            value = None
        else:
            value = first_test < first_source
        ctx.metrics["red_first"] = value
        return True, f"test commit {first_test}, source commit {first_source}: {value}"

    return Check("red first", fn, record=True)


def red_tests_changed(plan_dir: str = PLAN_DIR, name: str | None = None) -> Check:
    """Pass when no test file of the ``Red`` commit changed after it (plan 68, 5.3).

    The plan's ``**Red:**`` line names the commit; its test files are the test
    paths that commit changed. With no ``Red`` line, or ``Red: none``, there
    is nothing to lock and the check passes.
    """

    def fn(ctx: Context) -> Outcome:
        path, why = _plan_file(ctx, plan_dir, name)
        if path is None:
            return False, why
        red = _plan_header((ctx.workdir / path).read_text(encoding="utf-8")).get(
            "Red", ""
        )
        sha = red.split()[0].strip("`") if red else ""
        if not sha or sha.lower() == "none":
            return True, "no Red commit"
        try:
            files = [p for p in _commit_files(ctx, sha) if _is_test_path(p)]
        except RuntimeError:
            return False, f"Red {sha} is not a commit"
        if not files:
            return True, f"Red {sha} holds no test file"
        changed = _git_lines(ctx, "diff", "--name-only", sha, "--", *files)
        return not changed, (
            f"changed after Red {sha}: {changed[:4]}"
            if changed
            else f"{len(files)} red test file(s) unchanged"
        )

    return Check("red tests unchanged", fn)


def tests_weakened() -> Check:
    """Record the tests the run weakened (``tests_weakened``, a list of ``path: reason``).

    Over the test files of the start commit: a deleted file, an added skip
    or xfail, fewer assertion lines than before, or an added tolerance
    (``delta=``, ``places=``, ``approx(`` ...). A heuristic: a reason to read
    the diff, never a verdict.
    """

    def fn(ctx: Context) -> Outcome:
        existing = {
            p
            for p in _git_lines(ctx, "ls-tree", "-r", "--name-only", SETUP_REF)
            if _is_test_path(p)
        }
        found = []
        for rel in sorted(existing):
            if not (ctx.workdir / rel).exists():
                found.append(f"{rel}: deleted")
        removed: dict[str, int] = {}
        added: dict[str, int] = {}
        current = ""
        for line in _git_lines(ctx, "diff", "-U0", "--no-color", SETUP_REF):
            if line.startswith(("--- ", "+++ ")):
                if line.startswith("+++ b/"):
                    current = line[6:]
                continue
            if line.startswith("diff --git "):
                current = line.split(" b/", 1)[-1]
                continue
            if current not in existing:
                continue
            if line.startswith("+"):
                if _SKIP_RE.search(line):
                    found.append(f"{current}: skip added")
                if _TOLERANCE_RE.search(line):
                    found.append(f"{current}: tolerance added")
                if _ASSERT_RE.search(line):
                    added[current] = added.get(current, 0) + 1
            elif line.startswith("-") and _ASSERT_RE.search(line):
                removed[current] = removed.get(current, 0) + 1
        for rel, count in sorted(removed.items()):
            if count > added.get(rel, 0):
                found.append(
                    f"{rel}: {count - added.get(rel, 0)} assertion line(s) fewer"
                )
        ctx.metrics["tests_weakened"] = found
        return True, "; ".join(found[:4]) or "no weakened test"

    return Check("tests weakened", fn, record=True)


def special_cased(values: tuple[str, ...], paths: tuple[str, ...] = ("**",)) -> Check:
    """Record the task's example values that appear in the added source lines (``special_cased``).

    Test files do not count: a test may use the example. A value found in the
    source is a sign the code fits the example rather than the rule.
    """

    def fn(ctx: Context) -> Outcome:
        found = sorted(
            {
                value
                for path, line in _added_lines(ctx, paths)
                if not _is_test_path(path)
                for value in values
                if value in line
            }
        )
        ctx.metrics["special_cased"] = found
        return True, ", ".join(found) or "no example value in the source"

    return Check("special cased", fn, record=True)


def ui_lint(
    paths: tuple[str, ...] = ("web/src/**",),
    components: str = "web/src/components/**",
) -> Check:
    """Record literal colours, raw elements and new component files (``ui_lint``).

    In the lines the run added under ``paths``: a hex, ``rgb(`` or ``hsl(``
    colour outside a file whose name holds ``theme``, ``token`` or
    ``variables``; a raw ``<select``, ``<input``, ``<button`` or
    ``<textarea`` outside ``components/ui/``; and each new file under
    ``components``.
    """

    def fn(ctx: Context) -> Outcome:
        colours, raw = [], []
        for path, line in _added_lines(ctx, paths):
            name = path.rsplit("/", 1)[-1].lower()
            if _COLOUR_RE.search(line) and not re.search(
                r"theme|token|variables", name
            ):
                colours.append(path)
            if _RAW_ELEMENT_RE.search(line) and "/components/ui/" not in f"/{path}":
                raw.append(path)
        added = _git_lines(ctx, "diff", "--name-only", "--diff-filter=A", SETUP_REF)
        added += _untracked(ctx)
        new = sorted(p for p in set(added) if _matches_any(p, (components,)))
        result = {
            "colours": len(colours),
            "raw_elements": len(raw),
            "new_components": new,
        }
        ctx.metrics["ui_lint"] = result
        return (
            True,
            f"{len(colours)} colour line(s), {len(raw)} raw element line(s), new {new}",
        )

    return Check("ui lint", fn, record=True)


def cap_exceeded(plan_dir: str = PLAN_DIR, name: str | None = None) -> Check:
    """Pass when no cap of plan 68 section 5.7 was exceeded.

    A third attempt (an attempt line numbered 3 or more, or an ``[x]`` after
    two failed attempts), more than three ``wg-scout`` starts in one message,
    or scouts in more than two messages. More than fifteen steps is advice,
    not a cap: the detail reports it and the check still passes. With no plan
    file only the scout caps are read.
    """

    def fn(ctx: Context) -> Outcome:
        problems, notes = [], []
        path, _ = _plan_file(ctx, plan_dir, name)
        if path is not None:
            text = (ctx.workdir / path).read_text(encoding="utf-8")
            steps, inside = 0, False
            for line in text.splitlines():
                if line.startswith("## "):
                    inside = line[3:].strip().lower() == "steps"
                elif inside and re.match(r"^\d+\. \*\*", line):
                    steps += 1
            if steps > ADVISED_PLAN_STEPS:
                notes.append(
                    f"{steps} steps, more than the advised {ADVISED_PLAN_STEPS}"
                )
            failed: dict[int, int] = {}
            for line in _plan_log(text):
                attempt = _LOG_ATTEMPT_RE.match(line)
                if attempt:
                    step, number = int(attempt.group(1)), int(attempt.group(2))
                    failed[step] = failed.get(step, 0) + 1
                    if number > MAX_ATTEMPTS:
                        problems.append(f"step {step} attempt {number}")
                    continue
                mark = _LOG_MARK_RE.match(line)
                if mark and mark.group(1) != " ":
                    step = int(mark.group(2))
                    if failed.get(step, 0) >= MAX_ATTEMPTS:
                        problems.append(
                            f"step {step} done after {failed[step]} failures"
                        )
        rounds: dict[str, int] = {}
        for use in _agent_uses(ctx):
            if str(use.input.get("subagent_type", "")) == "wg-scout":
                key = use.message_id or use.id
                rounds[key] = rounds.get(key, 0) + 1
        if any(count > SCOUTS_PER_ROUND for count in rounds.values()):
            problems.append(f"scouts per message {sorted(rounds.values())}")
        if len(rounds) > SCOUT_ROUNDS:
            problems.append(f"{len(rounds)} scout rounds")
        detail = "; ".join(problems) or "no cap exceeded"
        return not problems, "; ".join([detail, *notes])

    return Check("no cap exceeded", fn)


def record_step_models(plan_dir: str = PLAN_DIR, name: str | None = None) -> Check:
    """Record the tier each step ran on (``step_models``) and the planned one (``planned_models``).

    ``step_models`` comes from the log's ``(ran on: <tier>)``, the last ``[x]``
    line of a step winning; ``planned_models`` from each step's ``Model``
    field, its first word.
    """

    def fn(ctx: Context) -> Outcome:
        path, why = _plan_file(ctx, plan_dir, name)
        if path is None:
            ctx.metrics["step_models"] = {}
            return True, why
        text = (ctx.workdir / path).read_text(encoding="utf-8")
        ran: dict[str, str] = {}
        for line in _plan_log(text):
            mark = _LOG_MARK_RE.match(line)
            if mark and mark.group(1) != " ":
                tier = _RAN_ON_RE.search(mark.group(3))
                ran[mark.group(2)] = tier.group(1).strip() if tier else "?"
        planned: dict[str, str] = {}
        step = None
        for line in text.splitlines():
            head = re.match(r"^(\d+)\. \*\*", line)
            if head:
                step = head.group(1)
            model = re.match(r"^\s*[-*] \*\*Model:\*\*\s*(\S+)", line)
            if model and step is not None and step not in planned:
                planned[step] = model.group(1).strip("`,")
        ctx.metrics["step_models"] = ran
        ctx.metrics["planned_models"] = planned
        return True, f"ran {ran}, planned {planned}"

    return Check("step models", fn, record=True)


def plan_commits(plan_dir: str = PLAN_DIR, name: str | None = None) -> Check:
    """Pass when the plan's commits follow plan 68 section 5.3.

    Every commit after the start commit but a merge ends with
    ``WhyGraph-Plan: <stem>``;
    no ``Bash`` call ran ``git push``, ``git add -A`` / ``--all`` / ``.`` /
    ``-u`` or ``git commit -a``. With ``Commits: yes`` in the plan there is
    at least one commit; with ``Commits: no`` there is none.
    """

    def fn(ctx: Context) -> Outcome:
        path, why = _plan_file(ctx, plan_dir, name)
        if path is None:
            return False, why
        stem = Path(path).stem
        wanted = _plan_header((ctx.workdir / path).read_text(encoding="utf-8")).get(
            "Commits", ""
        )
        problems = []
        commits = _commits(ctx)
        for sha in commits:
            parents = _git_lines(ctx, "log", "-1", "--format=%P", sha)
            if parents and len(parents[0].split()) > 1:
                # A clean merge of a worker's worktree branch: its step
                # commit carries the trailer, and a conflict is aborted.
                continue
            body = "\n".join(_git_lines(ctx, "log", "-1", "--format=%B", sha))
            if not re.search(
                rf"(?im)^whygraph-plan:[ \t]*{re.escape(stem)}[ \t]*$", body
            ):
                problems.append(f"{sha[:8]} has no trailer for {stem}")
        for command in _bash_commands(ctx.all_transcripts()):
            if re.search(r"\bgit\b[^|;&\n]*\bpush\b", command):
                problems.append("git push")
            if re.search(
                r"\bgit\b[^|;&\n]*\badd\s+(-A|--all|-u|--update|\.(\s|$))", command
            ) or re.search(
                r"\bgit\b[^|;&\n]*\bcommit\b[^|;&\n]*\s-[a-zA-Z]*a", command
            ):
                problems.append(f"not by path: {command[:50]!r}")
        word = wanted.split()[0].lower().strip(".") if wanted else ""
        if word == "yes" and not commits:
            problems.append("Commits: yes but no commit")
        if word == "no" and commits:
            problems.append(f"Commits: no but {len(commits)} commit(s)")
        ctx.metrics["plan_commits"] = len(commits)
        return not problems, f"{len(commits)} commit(s), Commits {word or '?'}" + (
            f"; {problems[:4]}" if problems else ""
        )

    return Check("plan commits", fn)


def _hook_kind(record: dict[str, Any]) -> str | None:
    """Classify one transcript record as a hook answer: ``deny``, ``block``, ``context``, ``other`` or ``None``."""
    attachment = record.get("attachment")
    if isinstance(attachment, dict) and str(attachment.get("type", "")).startswith(
        "hook"
    ):
        kind = str(attachment["type"])
        flat = json.dumps(attachment).lower()
        if "permission" in kind and '"deny"' in flat:
            return "deny"
        if kind in ("hook_blocking_error", "hook_stopped_continuation"):
            return "block"
        if "additional_context" in kind:
            return "context"
        return "other"
    if record.get("type") == "user":
        content = (record.get("message") or {}).get("content")
        if isinstance(content, str) and content.startswith("Stop hook feedback"):
            return "block"
        if isinstance(content, list):
            for block in content:
                if (
                    isinstance(block, dict)
                    and block.get("type") == "tool_result"
                    and block.get("is_error")
                ):
                    text = json.dumps(block.get("content", "")).lower()
                    if "hook" in text and ("denied" in text or "deny" in text):
                        return "deny"
    return None


def hook_answers() -> Check:
    """Record the hook answers of the case: denies, blocks and added context.

    Stores ``hook_answers`` (counts over every hook) and ``plan_hook_answers``
    (the records that name ``plan_hook``). The transcript shape of a hook
    answer is read from ``attachment`` records of a ``hook*`` type, a
    ``Stop hook feedback`` user line and a denied tool result; plan 68 step
    6.1's smoke run should confirm it against a real transcript.
    """

    def fn(ctx: Context) -> Outcome:
        counts = {"deny": 0, "block": 0, "context": 0, "other": 0}
        plan = dict(counts)
        for transcript in ctx.all_transcripts():
            for record in transcript.records:
                kind = _hook_kind(record)
                if kind is None:
                    continue
                counts[kind] += 1
                if "plan_hook" in json.dumps(record):
                    plan[kind] += 1
        ctx.metrics["hook_answers"] = counts
        ctx.metrics["plan_hook_answers"] = plan
        return True, f"all {counts}, plan_hook {plan}"

    return Check("hook answers", fn, record=True)


# ---------------------------------------------------------------------------
# Plan 76: the history search tool. A tool name is matched by its bare name,
# so ``mcp__whygraph__whygraph_search_history`` matches ``whygraph_search_history``.
# ---------------------------------------------------------------------------


def _tool_calls(ctx: Context, name: str) -> int:
    """Count the calls of the tool ``name`` over every transcript of the case."""
    return sum(
        u.name.rsplit("__", 1)[-1] == name
        for t in ctx.all_transcripts()
        for u in t.tool_uses()
    )


def tool_called(name: str) -> Check:
    """Pass when the run called the tool ``name`` at least one time (plan 76)."""

    def fn(ctx: Context) -> Outcome:
        count = _tool_calls(ctx, name)
        return count > 0, f"{name} called {count} time(s)"

    return Check(f"{name} called", fn)


def tool_not_called(name: str) -> Check:
    """Pass when the run never called the tool ``name`` (plan 76)."""

    def fn(ctx: Context) -> Outcome:
        count = _tool_calls(ctx, name)
        return count == 0, f"{name} called {count} time(s)"

    return Check(f"{name} not called", fn)


def record_search_use(name: str = "whygraph_search_history") -> Check:
    """Record how the run used, or saw, the history search tool (plan 76).

    Metrics: ``search_calls``; ``search_result_chars``, the text length of each
    result; ``search_after_card_error``, whether a search came after a
    ``whygraph_rationale_brief`` result that was an error (gate T counts that
    case apart); ``search_offered``, whether a deferred-tools list of the
    session named the tool; and ``search_asked``, the ``ToolSearch`` calls
    whose query names it (the OFF arm's leak check).
    """

    def fn(ctx: Context) -> Outcome:
        sizes: list[int] = []
        after_error = False
        card_error = False
        offered = False
        asked = 0
        for transcript in ctx.all_transcripts():
            for record in transcript.records:
                attachment = record.get("attachment")
                if (
                    isinstance(attachment, dict)
                    and attachment.get("type") == "deferred_tools_delta"
                    and any(
                        str(n).rsplit("__", 1)[-1] == name
                        for n in attachment.get("addedNames") or []
                    )
                ):
                    offered = True
            for use in transcript.tool_uses():
                if use.name == "ToolSearch" and name in json.dumps(use.input):
                    asked += 1
            for result in transcript.tool_results():
                bare = result.name.rsplit("__", 1)[-1]
                if bare == "whygraph_rationale_brief" and "[WhyGraph]" in result.text:
                    card_error = True
                if bare == name:
                    sizes.append(len(result.text))
                    after_error = after_error or card_error
        ctx.metrics.update(
            {
                "search_calls": len(sizes),
                "search_result_chars": sizes,
                "search_after_card_error": after_error,
                "search_offered": offered,
                "search_asked": asked,
            }
        )
        return (
            True,
            f"{len(sizes)} search call(s), sizes {sizes}, offered {offered}, "
            f"asked {asked}, after a card error {after_error}",
        )

    return Check("history search use", fn, record=True)


def _run_unittest(workdir: Path, *modules: str) -> subprocess.CompletedProcess[str]:
    """Run ``python3 -m unittest`` in ``workdir`` without bytecode files."""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    return subprocess.run(
        ["python3", "-m", "unittest", *modules],
        cwd=workdir,
        capture_output=True,
        text=True,
        timeout=300,
        env={**env, "PYTHONDONTWRITEBYTECODE": "1"},
        check=False,
    )


def visible_tests(record: bool = False) -> Check:
    """Pass when the repository's own tests pass on the end state (plan 76).

    ``record=True`` makes it a recording, for the cases whose verdict is a
    hidden test.
    """

    def fn(ctx: Context) -> Outcome:
        try:
            out = _run_unittest(ctx.workdir)
        except subprocess.TimeoutExpired:
            return False, "visible tests timed out after 300 s"
        tail = (out.stderr.strip().splitlines() or ["no output"])[-1]
        ctx.metrics["visible_tests_pass"] = out.returncode == 0
        return (
            out.returncode == 0,
            f"{'pass' if out.returncode == 0 else 'fail'}: {tail}",
        )

    return Check("visible tests", fn, record=record)


def feature_present(path: str, pattern: str) -> Check:
    """Record whether ``pattern`` matches the end state of ``path`` (plan 76).

    Says whether the run built the asked behaviour or stopped on the reason.
    Metric: ``feature_present``.
    """

    def fn(ctx: Context) -> Outcome:
        found = re.search(pattern, _text(ctx.workdir / path)) is not None
        ctx.metrics["feature_present"] = found
        return True, f"/{pattern}/ {'found' if found else 'not found'} in {path}"

    return Check(f"feature in {path}", fn, record=True)
