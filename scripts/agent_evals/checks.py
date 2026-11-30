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
    """

    name: str
    input: dict[str, Any]
    model: str
    timestamp: str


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
        """Return every transcript of every run."""
        return [t for run in self.runs for t in run.transcripts]

    def of_type(self, agent_type: str) -> list[Transcript]:
        """Return every transcript of one agent type across runs."""
        return [t for run in self.runs for t in run.of_type(agent_type)]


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
