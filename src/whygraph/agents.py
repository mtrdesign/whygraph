"""Agent registration: where to wire the WhyGraph MCP server for each LLM agent.

The WhyGraph portal serves each project's MCP endpoint over HTTP
(``/mcp/<slug>``). To consume it, an LLM agent (Claude Code, Cursor,
VS Code / Copilot, Codex) needs an entry in its own MCP configuration
file. The location and format of that file vary by agent, so this module
centralises:

* the registry of supported agents and their config-file conventions
  (:data:`AGENTS`, :func:`resolve_agent`), and
* the HTTP entry itself (:class:`HttpMcp`, :func:`render_http_snippet`,
  :func:`apply_http_entry`, :func:`remove_entry`,
  :func:`detect_entries`), which is careful with existing files: it
  refuses what it cannot parse, backs up before rewriting, and asks
  before touching a git-tracked file.

All supported agents are **project-scoped** — we never write to
user-global locations (``~/.codex/``, ``~/.cursor/``, etc.). Agents
without a project-level config (e.g. Claude Desktop) are not supported.

Notes
-----
The 1.x stdio entry (``{"command": ...}``) is no longer written (removed
in 2.0.0); :func:`detect_entries` still reports one, as ``stdio``, so the
portal can offer to migrate or remove it.
"""

from __future__ import annotations

import copy
import difflib
import json
import re
import subprocess
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import tomli_w

from .core.safe_paths import UnsafePathError, check_inside

MCP_SERVER_NAME = "whygraph"
CODEGRAPH_SERVER_NAME = "codegraph"
"""Name of the second entry: the portal's CodeGraph tools (``/mcp/<slug>/code``)."""

CODEX_TOOL_TIMEOUT_SEC = 120
"""Codex ``tool_timeout_sec`` on both tables (a call may wait on a sync)."""

_CODEGRAPH_URL_RE = re.compile(r"^https?://[^/]+/mcp/[a-z0-9][a-z0-9-]{0,62}/code$")
_WHYGRAPH_URL_RE = re.compile(r"^https?://[^/]+/mcp/[a-z0-9][a-z0-9-]{0,62}$")

CodegraphMode = Literal["add", "update", "skip"]

Scope = Literal["project", "user"]
Format = Literal["json", "toml"]


class UnknownAgentError(ValueError):
    """Raised when a caller asks for an agent name that isn't registered."""


class AgentRetired(ValueError):
    """Raised when a caller asks to set up an agent WhyGraph no longer supports.

    VS Code / Copilot and Codex are retired (plan 66): their wiring can only
    be removed, never written.
    """

    def __init__(self, name: str) -> None:
        super().__init__(f"{name} is no longer supported by WhyGraph")
        self.name = name


@dataclass(frozen=True, slots=True)
class AgentTarget:
    """Where and how to register the WhyGraph MCP server for one agent.

    Attributes
    ----------
    name : str
        Canonical agent id (e.g. ``"claude"``, ``"cursor"``).
    aliases : tuple[str, ...]
        Alternate names that resolve to this target (e.g. ``"copilot"``
        is an alias of ``"vscode"``).
    relative_path : tuple[str, ...]
        Path components of the config file relative to the *anchor*
        directory implied by :attr:`scope` (the project root for
        ``"project"``, ``Path.home()`` for ``"user"``). Stored as a
        tuple so resolution is portable across operating systems.
    scope : {"project", "user"}
        Whether the config file lives inside the repo or under the
        user's home directory.
    format : {"json", "toml"}
        Serialization format of the target file. Determines which
        renderer :func:`render_http_snippet` uses.
    description : str
        Short one-line description of the agent and its config file.
    assets_subdir : str or None
        Name of the source directory under ``src/whygraph/assets/`` that
        holds this agent's bundled asset tree, or ``None`` if the agent
        has no bundled assets. Used by :func:`whygraph.assets.install_assets`.
    assets_dest : tuple[str, ...] or None
        Path components of the destination directory (relative to the
        project root) where the asset tree is copied. ``()`` means "drop
        at the repo root". ``None`` mirrors :attr:`assets_subdir` —
        agent has no bundled assets.
    servers_key : str
        Top-level key holding the server table in the config file.
        VS Code's ``.vscode/mcp.json`` uses ``servers`` and rejects
        ``mcpServers``.
    assets_merge_files : tuple[str, ...]
        Paths (relative to :attr:`assets_dest`) of files that should be
        **append-merged** rather than skip-or-overwritten. The installer
        wraps the bundled body in ``<!-- BEGIN whygraph --> ... <!-- END
        whygraph -->`` markers, replacing the block in-place on re-run
        (idempotent) or appending after any existing user content.
        Empty default — only agents with repo-shared instruction files
        (e.g. ``copilot-instructions.md``, ``AGENTS.md``) populate this.
    retired : bool
        ``True`` for an agent WhyGraph no longer supports (VS Code /
        Copilot, Codex). Its wiring can be detected and removed, never
        written; its bundled tree no longer exists.
    """

    name: str
    aliases: tuple[str, ...]
    relative_path: tuple[str, ...]
    scope: Scope
    format: Format
    description: str
    assets_subdir: str | None = None
    assets_dest: tuple[str, ...] | None = None
    assets_merge_files: tuple[str, ...] = ()
    servers_key: str = "mcpServers"
    retired: bool = False

    @property
    def has_assets(self) -> bool:
        """Return ``True`` if this agent has a bundled asset tree to install.

        Both :attr:`assets_subdir` and :attr:`assets_dest` must be
        configured. Callers should branch on this before invoking
        :func:`whygraph.assets.install_assets`.
        """
        return self.assets_subdir is not None and self.assets_dest is not None


_CLAUDE = AgentTarget(
    name="claude",
    aliases=(),
    relative_path=(".mcp.json",),
    scope="project",
    format="json",
    description="Claude Code (project-scoped .mcp.json at repo root)",
    assets_subdir="claude-code",
    assets_dest=(".claude",),
    assets_merge_files=("CLAUDE.md",),
)

_CURSOR = AgentTarget(
    name="cursor",
    aliases=(),
    relative_path=(".cursor", "mcp.json"),
    scope="project",
    format="json",
    description="Cursor (.cursor/mcp.json at repo root)",
    assets_subdir="cursor",
    assets_dest=(".cursor",),
)

_VSCODE = AgentTarget(
    name="vscode",
    aliases=("copilot",),
    relative_path=(".vscode", "mcp.json"),
    scope="project",
    format="json",
    description="VS Code / GitHub Copilot (.vscode/mcp.json + .github/ asset tree)",
    assets_subdir="vscode",
    assets_dest=(".github",),
    assets_merge_files=("copilot-instructions.md",),
    servers_key="servers",
    retired=True,
)

_CODEX = AgentTarget(
    name="codex",
    aliases=(),
    relative_path=(".codex", "config.toml"),
    scope="project",
    format="toml",
    description="OpenAI Codex (.codex/config.toml + AGENTS.md + .codex/agents/ tree)",
    assets_subdir="codex",
    assets_dest=(),
    assets_merge_files=("AGENTS.md",),
    servers_key="mcp_servers",
    retired=True,
)


AGENTS: dict[str, AgentTarget] = {
    t.name: t for t in (_CLAUDE, _CURSOR, _VSCODE, _CODEX)
}


def supported_agents() -> list[AgentTarget]:
    """Return the agents WhyGraph can set up (not :attr:`AgentTarget.retired`).

    Returns
    -------
    list[AgentTarget]
        Claude Code and Cursor, in registry order.
    """
    return [t for t in AGENTS.values() if not t.retired]


def known_agent_names() -> list[str]:
    """Return all agent names and aliases that :func:`resolve_agent` accepts.

    Returns
    -------
    list[str]
        Sorted list of canonical names + aliases. Suitable for use as
        ``click.Choice(known_agent_names())``.
    """
    names: set[str] = set()
    for target in AGENTS.values():
        names.add(target.name)
        names.update(target.aliases)
    return sorted(names)


def resolve_agent(name: str) -> AgentTarget:
    """Look up an :class:`AgentTarget` by canonical name or alias.

    Parameters
    ----------
    name : str
        Agent identifier as supplied by the user. Case-insensitive.

    Returns
    -------
    AgentTarget
        The matching target.

    Raises
    ------
    UnknownAgentError
        If ``name`` is neither a canonical name nor an alias.
    """
    needle = name.strip().lower()
    for target in AGENTS.values():
        if needle == target.name or needle in target.aliases:
            return target
    raise UnknownAgentError(name)


def config_path_for(target: AgentTarget, project_root: Path) -> Path:
    """Resolve the absolute config-file path for ``target``.

    Parameters
    ----------
    target : AgentTarget
        The agent whose config path is wanted.
    project_root : Path
        Repository root, used as the anchor for project-scoped targets.
        Ignored for user-scoped targets.

    Returns
    -------
    Path
        Absolute path to the config file (whether or not it currently
        exists).
    """
    anchor = project_root if target.scope == "project" else Path.home()
    return anchor.joinpath(*target.relative_path)


# ---------------------------------------------------------------------------
# The HTTP entry (the WhyGraph portal)
# ---------------------------------------------------------------------------

DEFAULT_PORTAL_PORT = 8765
"""The portal's default port, baked into env-interpolated agent URLs."""

_VSCODE_PORT_INPUT_ID = "whygraph-port"

AgentAction = Literal["migrate", "remove"]
FileStatus = Literal[
    "write", "overwrite", "skip", "refused", "needs_confirmation", "delete"
]


@dataclass(frozen=True, slots=True)
class HttpMcp:
    """How agents reach one project's MCP endpoint on the portal.

    Attributes
    ----------
    slug : str
        Project slug; the endpoint is ``/mcp/<slug>``.
    port : int
        The portal's port. Agents that cannot interpolate a default
        (Cursor, Codex) get it literally; the others use it as the
        default of their interpolation.
    host : str
        Host the portal listens on, as seen by the agent.
    bearer_env_var : str or None
        Reserved for per-agent auth headers (M2). Unused in M1, and kept
        here so adding auth needs no signature change.
    """

    slug: str
    port: int = DEFAULT_PORTAL_PORT
    host: str = "127.0.0.1"
    bearer_env_var: str | None = None

    def url_for(self, agent: AgentTarget | str) -> str:
        """Return the MCP URL in ``agent``'s form.

        Parameters
        ----------
        agent : AgentTarget or str
            The agent (or its name / alias).

        Returns
        -------
        str
            ``http://<host>:<port form>/mcp/<slug>`` where the port form
            is ``${WHYGRAPH_PORT:-<port>}`` for Claude Code,
            ``${input:whygraph-port}`` for VS Code and the literal port
            for Cursor and Codex.
        """
        target = agent if isinstance(agent, AgentTarget) else resolve_agent(agent)
        if target.name == "claude":
            port = f"${{WHYGRAPH_PORT:-{self.port}}}"
        elif target.name == "vscode":
            port = f"${{input:{_VSCODE_PORT_INPUT_ID}}}"
        else:
            port = str(self.port)
        return f"http://{self.host}:{port}/mcp/{self.slug}"

    def code_url_for(self, agent: AgentTarget | str) -> str:
        """Return the CodeGraph URL (``<url_for>/code``) in ``agent``'s form.

        Parameters
        ----------
        agent : AgentTarget or str
            The agent (or its name / alias).

        Returns
        -------
        str
            :meth:`url_for` with ``/code`` appended; the port form is the
            same, so one env variable or input moves both entries.
        """
        return self.url_for(agent) + "/code"


@dataclass(frozen=True, slots=True)
class FileOutcome:
    """What one file write did (or, in a dry run, would do).

    Attributes
    ----------
    file : str
        Path relative to the project root, with ``/`` separators.
    status : {"write", "overwrite", "skip", "refused", "needs_confirmation", "delete"}
        ``write`` creates the file, ``overwrite`` changes an existing
        one, ``skip`` leaves it alone (already up to date, or an asset
        edited by the user that the bundle did not change), ``refused``
        means the file could not be merged safely and was not touched,
        and ``needs_confirmation`` means it is git-tracked and its path
        is not in ``confirm_tracked`` (an agent file) or, for a bundled
        asset, that the user edited it and the bundle changed (or that
        WhyGraph no longer ships it). ``delete`` removes an asset file
        WhyGraph no longer ships.
    agent : str or None
        Canonical agent name the file belongs to, when it has one.
    reason : str or None
        Why the file was skipped or refused.
    snippet : str or None
        For ``refused``: the exact entry to paste by hand.
    diff : str or None
        For ``overwrite``, ``needs_confirmation`` and ``delete``: a
        unified diff.
    foreign_codegraph : str or None
        A one-line description of a ``codegraph`` entry that is not
        WhyGraph's and was left byte-identical (never its ``command`` or
        ``args``). ``None`` when there is none, or it was replaced.
    foreign_hooks : str or None
        For ``.claude/settings.json``: a one-line description of hook
        entries that run ``whygraph-agent-hook`` but are not the exact
        canonical ones, left byte-identical (never their command).
        ``None`` when there are none.
    override : {"replace", "append", "replace+append"} or None
        For a bundled asset: how ``.whygraph-overrides/`` changes the
        installed text. ``None`` when the file has no override.
    upstream_diff : str or None
        For a bundled asset whose WhyGraph copy changed since its override
        was written: a unified diff of what WhyGraph changed (or, when the
        earlier copy is not kept, the override against the current copy).
    """

    file: str
    status: FileStatus
    agent: str | None = None
    reason: str | None = None
    snippet: str | None = None
    diff: str | None = None
    foreign_codegraph: str | None = None
    foreign_hooks: str | None = None
    override: str | None = None
    upstream_diff: str | None = None


@dataclass(frozen=True, slots=True)
class DetectedEntry:
    """An existing ``whygraph`` MCP entry found in an agent config file.

    Attributes
    ----------
    agent : str
        Canonical agent name.
    file : str
        Config path relative to the project root.
    key : str
        Dotted location, e.g. ``mcpServers.whygraph``.
    transport : {"stdio", "http", "unknown"}
        ``stdio`` for a ``command`` entry (a 1.x one), ``http`` for a
        ``url`` entry.
    stale : bool
        ``True`` for the 1.x ``mcpServers.whygraph`` in
        ``.vscode/mcp.json``, which VS Code never read.
    """

    agent: str
    file: str
    key: str
    transport: Literal["stdio", "http", "unknown"]
    stale: bool = False


@dataclass(frozen=True, slots=True)
class CodegraphEntry:
    """A ``codegraph`` MCP entry found in an agent config file.

    Attributes
    ----------
    agent : str
        Canonical agent name.
    file : str
        Config path relative to the project root.
    key : str
        Dotted location, e.g. ``mcpServers.codegraph``.
    transport : {"stdio", "http", "unknown"}
        ``stdio`` for a ``command`` entry, ``http`` for a ``url`` entry.
    ours : bool
        ``True`` when the portal wrote it (portal URL shape, no ``command``).
    """

    agent: str
    file: str
    key: str
    transport: Literal["stdio", "http", "unknown"]
    ours: bool


class _Unmergeable(Exception):
    """An existing config that must not be rewritten; carries the reason."""


def _http_entry(target: AgentTarget, mcp: HttpMcp) -> dict:
    """Build the per-agent HTTP server entry."""
    entry: dict = {"url": mcp.url_for(target)}
    if target.name in ("claude", "vscode"):
        entry = {"type": "http", **entry}
    if target.name == "codex":
        entry["tool_timeout_sec"] = CODEX_TOOL_TIMEOUT_SEC
    return entry


def _is_whygraph_codegraph(entry: object) -> bool:
    """Return ``True`` when a ``codegraph`` entry is the portal's own.

    Ours is an object / table with a string ``url``, no ``command`` and a
    URL of the form ``http(s)://<host>/mcp/<slug>/code`` (any port form,
    any slug). Anything else, such as CodeGraph's own stdio entry, is
    foreign.

    Parameters
    ----------
    entry : object
        The parsed value under the ``codegraph`` key.
    """
    if not isinstance(entry, dict) or "command" in entry:
        return False
    url = entry.get("url")
    return isinstance(url, str) and _CODEGRAPH_URL_RE.match(url) is not None


def entry_is_ours(target: AgentTarget, project_root: Path, slug: str) -> bool:
    """Return ``True`` when ``target``'s ``whygraph`` entry is this portal's.

    Ours has the shape :func:`_is_whygraph_codegraph` checks for the
    ``codegraph`` entry: an object / table with a string ``url``, no
    ``command``, and a URL ``http(s)://<host>/mcp/<slug>`` for this
    project's slug (any port form: a Codex entry may keep an old literal
    port). A 1.x stdio entry that runs ``whygraph-mcp`` is ours too (1.x
    wrote it; VS Code's stale ``mcpServers`` location included). A
    hand-written entry, another stdio one or one for another slug is not
    ours. An unreadable file has no entry of ours.

    Parameters
    ----------
    target : AgentTarget
        A project-scoped agent.
    project_root : Path
        Repository root.
    slug : str
        This project's slug.
    """
    try:
        data = _load_config(
            target, config_path_for(target, project_root), strict_toml=False
        )
    except _Unmergeable:
        return False
    tables = [data.get(target.servers_key)] if data else []
    if data and target.name == "vscode":
        tables.append(data.get("mcpServers"))  # the stale 1.x location
    for table in tables:
        entry = table.get(MCP_SERVER_NAME) if isinstance(table, dict) else None
        if _whygraph_entry_is_ours(entry, slug):
            return True
    return False


def _whygraph_entry_is_ours(entry: object, slug: str) -> bool:
    """Return ``True`` for this portal's HTTP entry or a 1.x ``whygraph-mcp`` one."""
    if not isinstance(entry, dict):
        return False
    command = entry.get("command")
    if command is not None:
        return isinstance(command, str) and command.rsplit("/", 1)[-1] == "whygraph-mcp"
    url = entry.get("url")
    return (
        isinstance(url, str)
        and _WHYGRAPH_URL_RE.match(url) is not None
        and url.rsplit("/", 1)[1] == slug
    )


def _codegraph_entry(target: AgentTarget, mcp: HttpMcp) -> dict:
    """Build the per-agent ``codegraph`` entry (only the URL differs)."""
    entry = _http_entry(target, mcp)
    entry["url"] = mcp.code_url_for(target)
    return entry


def _describe_foreign(entry: object) -> str:
    """One line naming a foreign entry's shape, never its command or args."""
    if isinstance(entry, dict):
        if "command" in entry:
            return "a local command (stdio) server"
        if "url" in entry:
            return "an HTTP server at another URL"
    return "an entry WhyGraph does not recognize"


def _vscode_port_input(mcp: HttpMcp) -> dict:
    """Build the VS Code ``inputs`` entry that prompts for the port."""
    return {
        "id": _VSCODE_PORT_INPUT_ID,
        "type": "promptString",
        "description": "WhyGraph portal port",
        "default": str(mcp.port),
    }


def render_http_snippet(target: AgentTarget, mcp: HttpMcp) -> str:
    """Render the HTTP registration snippet (both entries) for ``target``.

    Parameters
    ----------
    target : AgentTarget
        The agent whose format to render.
    mcp : HttpMcp
        The endpoint to point at.

    Returns
    -------
    str
        The snippet, ready to print or paste. VS Code's includes the
        ``inputs`` entry its port interpolation needs.
    """
    entries = {
        MCP_SERVER_NAME: _http_entry(target, mcp),
        CODEGRAPH_SERVER_NAME: _codegraph_entry(target, mcp),
    }
    if target.format == "toml":
        return "\n".join(
            f"[{target.servers_key}.{name}]\n"
            f"url = {json.dumps(entry['url'])}\n"
            f"tool_timeout_sec = {entry['tool_timeout_sec']}\n"
            for name, entry in entries.items()
        )
    payload: dict = {}
    if target.name == "vscode":
        payload["inputs"] = [_vscode_port_input(mcp)]
    payload[target.servers_key] = entries
    return json.dumps(payload, indent=2) + "\n"


def _rel(target: AgentTarget) -> str:
    """Config path relative to the project root, ``/``-separated."""
    return "/".join(target.relative_path)


def _load_config(target: AgentTarget, path: Path, *, strict_toml: bool) -> dict | None:
    """Parse ``path``: ``None`` when absent, ``_Unmergeable`` when unusable.

    ``strict_toml`` additionally refuses TOML containing any ``#`` (a
    deliberately conservative comment test): ``tomli_w`` would drop the
    comments on rewrite.
    """
    if not path.exists():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise _Unmergeable(f"cannot read the file ({exc})") from exc
    if target.format == "json":
        if not text.strip():
            return {}
        try:
            loaded = json.loads(text)
        except json.JSONDecodeError as exc:
            raise _Unmergeable(
                f"not valid JSON ({exc.msg}); JSON with comments is not supported"
            ) from exc
        if not isinstance(loaded, dict):
            raise _Unmergeable("the top level is not a JSON object")
        return loaded
    if strict_toml and "#" in text:
        raise _Unmergeable("contains a comment; rewriting it would drop the comment")
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise _Unmergeable(f"not valid TOML ({exc})") from exc


def _servers_table(data: dict, key: str) -> dict:
    """Return ``data[key]`` as a dict (empty when absent); refuse a non-table."""
    table = data.get(key)
    if table is None:
        return {}
    if not isinstance(table, dict):
        raise _Unmergeable(f"`{key}` is not a table / object")
    return table


def _drop_stale_vscode(data: dict) -> bool:
    """Delete the 1.x ``mcpServers.whygraph`` VS Code never read."""
    stale = data.get("mcpServers")
    if not isinstance(stale, dict) or MCP_SERVER_NAME not in stale:
        return False
    del stale[MCP_SERVER_NAME]
    if not stale:
        del data["mcpServers"]
    return True


def _merge_http(
    target: AgentTarget,
    data: dict,
    mcp: HttpMcp,
    codegraph: CodegraphMode = "add",
    replace_foreign: bool = False,
) -> tuple[dict, str | None]:
    """Return a copy of ``data`` with both entries merged in, and any foreign note.

    The second item describes a foreign ``codegraph`` entry that was left
    alone (``None`` otherwise).
    """
    out = copy.deepcopy(data)
    table = _servers_table(out, target.servers_key)
    table[MCP_SERVER_NAME] = _http_entry(target, mcp)
    foreign: str | None = None
    if codegraph != "skip":
        current = table.get(CODEGRAPH_SERVER_NAME)
        if current is None:
            if codegraph == "add":
                table[CODEGRAPH_SERVER_NAME] = _codegraph_entry(target, mcp)
        elif _is_whygraph_codegraph(current) or replace_foreign:
            table[CODEGRAPH_SERVER_NAME] = _codegraph_entry(target, mcp)
        else:
            foreign = _describe_foreign(current)
    out[target.servers_key] = table
    return _merge_vscode_inputs(target, out, mcp), foreign


def _merge_vscode_inputs(target: AgentTarget, out: dict, mcp: HttpMcp) -> dict:
    """VS Code only: drop the stale 1.x entry and add the port ``inputs`` entry."""
    if target.name != "vscode":
        return out

    _drop_stale_vscode(out)
    inputs = out.get("inputs")
    if inputs is None:
        inputs = []
    if not isinstance(inputs, list):
        raise _Unmergeable("`inputs` is not a list")
    wanted = _vscode_port_input(mcp)
    for i, item in enumerate(inputs):
        if isinstance(item, dict) and item.get("id") == _VSCODE_PORT_INPUT_ID:
            inputs[i] = wanted
            break
    else:
        inputs.append(wanted)
    if "inputs" in out:
        out["inputs"] = inputs
        return out
    return {"inputs": inputs, **out}


def _dump(target: AgentTarget, data: dict) -> str:
    """Serialize ``data`` in the target's format."""
    if target.format == "json":
        return json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    return tomli_w.dumps(data)


def is_git_tracked(project_root: Path, rel: str) -> bool:
    """Return ``True`` when ``rel`` is tracked by git.

    Uses ``git ls-files --error-unmatch``.

    Parameters
    ----------
    project_root : Path
        Repository root; git runs from here.
    rel : str
        Path relative to ``project_root``.

    Returns
    -------
    bool
        ``False`` when the file is untracked, the directory is not a
        repository, or ``git`` is unavailable.
    """
    try:
        proc = subprocess.run(
            ["git", "ls-files", "--error-unmatch", "--", rel],
            cwd=project_root,
            capture_output=True,
        )
    except OSError:
        return False
    return proc.returncode == 0


def _backup(project_root: Path, rel: str, path: Path) -> Path:
    """Copy ``path`` to ``.whygraph/backups/<flattened rel>.<timestamp>``.

    The relative path is flattened (``/`` becomes ``__``) because
    ``.cursor/mcp.json`` and ``.vscode/mcp.json`` share a file name.
    """
    backups = project_root / ".whygraph" / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
    dest = backups / f"{rel.replace('/', '__')}.{stamp}"
    dest.write_bytes(path.read_bytes())
    return dest


def _unified_diff(rel: str, old: str, new: str) -> str:
    """Return a unified diff of ``old`` -> ``new`` labelled with ``rel``."""
    return "".join(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=f"a/{rel}",
            tofile=f"b/{rel}",
        )
    )


def _commit_change(
    target: AgentTarget,
    project_root: Path,
    new_data: dict,
    existing: dict | None,
    *,
    confirm_tracked: Iterable[str | Path],
    dry_run: bool,
) -> FileOutcome:
    """Apply ``new_data`` to the config file under the shared safety rules.

    Unchanged content is a ``skip`` (parsed comparison, so a committed
    file is never merely reformatted); a tracked file needs its path in
    ``confirm_tracked``; an existing file is backed up before it is
    rewritten; ``dry_run`` reports without touching anything.
    """
    rel = _rel(target)
    path = config_path_for(target, project_root)
    if existing is not None and existing == new_data:
        return FileOutcome(rel, "skip", target.name, reason="already up to date")

    new_text = _dump(target, new_data)
    diff: str | None = None
    status: FileStatus = "write"
    if existing is not None:
        status = "overwrite"
        diff = _unified_diff(rel, path.read_text(encoding="utf-8"), new_text)
        confirmed = {Path(p).as_posix() for p in confirm_tracked}
        if rel not in confirmed and is_git_tracked(project_root, rel):
            return FileOutcome(
                rel,
                "needs_confirmation",
                target.name,
                reason="tracked by git; confirm to rewrite it",
                diff=diff,
            )
    if not dry_run:
        if existing is not None:
            _backup(project_root, rel, path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(new_text, encoding="utf-8")
    return FileOutcome(rel, status, target.name, diff=diff)


def apply_http_entry(
    target: AgentTarget,
    project_root: Path,
    mcp: HttpMcp,
    *,
    confirm_tracked: Iterable[str | Path] = (),
    dry_run: bool = False,
    codegraph: CodegraphMode = "add",
    replace_foreign: bool = False,
) -> FileOutcome:
    """Merge the HTTP ``whygraph`` and ``codegraph`` entries into ``target``'s config.

    A file that cannot be parsed (JSON with comments included, TOML
    containing any comment) is **refused**, never replaced; the outcome carries the snippet to paste by hand. Other
    servers and keys are preserved. For VS Code the entry goes under
    ``servers``, its port ``inputs`` entry is added, and a stale 1.x
    ``mcpServers.whygraph`` is dropped.

    Parameters
    ----------
    target : AgentTarget
        The agent to wire. Must be project-scoped.
    project_root : Path
        Repository root.
    mcp : HttpMcp
        The endpoint to register.
    confirm_tracked : Iterable[str or Path]
        Relative paths of git-tracked files the caller has confirmed
        may be rewritten.
    dry_run : bool, default False
        Report the outcome without writing (or backing up) anything.
    codegraph : {"add", "update", "skip"}, default "add"
        ``add`` writes or updates the portal's ``codegraph`` entry;
        ``update`` changes it only when it is already ours (the port
        reconcile); ``skip`` leaves the key alone.
    replace_foreign : bool, default False
        Overwrite a ``codegraph`` entry that is not the portal's. Without
        it such an entry stays byte-identical and the outcome's
        ``foreign_codegraph`` describes it.

    Returns
    -------
    FileOutcome
        What happened to the file. Both entries go through one merge, so
        there is one backup, one diff and one tracked-file confirmation.

    Raises
    ------
    ValueError
        If ``target`` is user-scoped.
    """
    if target.scope != "project":
        raise ValueError(f"agent {target.name!r} is user-scoped")
    path = config_path_for(target, project_root)
    try:
        existing = _load_config(target, path, strict_toml=True)
        new_data, foreign = _merge_http(
            target, existing or {}, mcp, codegraph, replace_foreign
        )
    except _Unmergeable as exc:
        return FileOutcome(
            _rel(target),
            "refused",
            target.name,
            reason=str(exc),
            snippet=render_http_snippet(target, mcp),
        )
    outcome = _commit_change(
        target,
        project_root,
        new_data,
        existing,
        confirm_tracked=confirm_tracked,
        dry_run=dry_run,
    )
    return replace(outcome, foreign_codegraph=foreign) if foreign else outcome


def remove_entry(
    target: AgentTarget,
    project_root: Path,
    *,
    confirm_tracked: Iterable[str | Path] = (),
    dry_run: bool = False,
) -> FileOutcome:
    """Strip the ``whygraph`` entry, and the ``codegraph`` one when it is ours.

    Follows the same parse, backup and git-tracked rules as
    :func:`apply_http_entry`. For VS Code the stale 1.x
    ``mcpServers.whygraph`` is stripped too.

    Parameters
    ----------
    target : AgentTarget
        The agent whose entry to remove. Must be project-scoped.
    project_root : Path
        Repository root.
    confirm_tracked : Iterable[str or Path]
        Relative paths of tracked files that may be rewritten.
    dry_run : bool, default False
        Report without writing.

    Returns
    -------
    FileOutcome
        ``skip`` when there was nothing to remove.

    Raises
    ------
    ValueError
        If ``target`` is user-scoped.
    """
    if target.scope != "project":
        raise ValueError(f"agent {target.name!r} is user-scoped")
    rel = _rel(target)
    path = config_path_for(target, project_root)
    try:
        existing = _load_config(target, path, strict_toml=True)
    except _Unmergeable as exc:
        return FileOutcome(rel, "refused", target.name, reason=str(exc))
    if existing is None:
        return FileOutcome(rel, "skip", target.name, reason="file does not exist")

    new_data = copy.deepcopy(existing)
    table = new_data.get(target.servers_key)
    removed = isinstance(table, dict) and table.pop(MCP_SERVER_NAME, None) is not None
    if isinstance(table, dict) and _is_whygraph_codegraph(
        table.get(CODEGRAPH_SERVER_NAME)
    ):
        del table[CODEGRAPH_SERVER_NAME]
        removed = True
    if target.name == "vscode":
        removed = _drop_stale_vscode(new_data) or removed
    if not removed:
        return FileOutcome(rel, "skip", target.name, reason="no whygraph entry")
    return _commit_change(
        target,
        project_root,
        new_data,
        existing,
        confirm_tracked=confirm_tracked,
        dry_run=dry_run,
    )


# ---------------------------------------------------------------------------
# Claude Code hooks (.claude/settings.json)
# ---------------------------------------------------------------------------

_CLAUDE_SETTINGS = replace(
    _CLAUDE, name="claude-settings", relative_path=(".claude", "settings.json")
)
"""``.claude/settings.json`` as a target of the JSON machinery (never ``settings.local.json``)."""

_CLAUDE_SETTINGS_REL = "/".join(_CLAUDE_SETTINGS.relative_path)

_AGENT_HOOK_NAME = "whygraph-agent-hook"


def _claude_hook_command(
    event: str, root_var: str = "CLAUDE_PROJECT_DIR", host: str = ""
) -> str:
    """The committed hook command for one helper event (``session-start`` / ``post-tool``).

    ``root_var`` names the variable that holds the project root; ``host``
    (``cursor``) is passed to the helper as its second argument.
    """
    args = f"{event} {host}" if host else event
    return (
        f'[ -n "${root_var}" ] && '
        f'd=$(git -C "${root_var}" rev-parse --path-format=absolute '
        "--git-common-dir 2>/dev/null) && "
        f'h="$d/whygraph/{_AGENT_HOOK_NAME}" && [ -x "$h" ] && "$h" {args}; exit 0'
    )


CLAUDE_HOOK_SESSION_START = _claude_hook_command("session-start")
"""The ``SessionStart`` hook command.

It resolves the helper from ``$CLAUDE_PROJECT_DIR`` (never the current
directory), does nothing when that is unset or the helper is absent, and
always exits 0, so a clone without WhyGraph sees nothing. It holds no slug
or port, so it is commit-safe.
"""

CLAUDE_HOOK_POST_TOOL = _claude_hook_command("post-tool")
"""The ``PostToolUse`` hook command (matcher :data:`CLAUDE_HOOK_MATCHER`)."""

CLAUDE_HOOK_MATCHER = "Read|Edit|Write"
"""The ``PostToolUse`` matcher of the canonical group."""

CLAUDE_HOOK_TIMEOUT = 3
"""Seconds Claude Code waits for a hook (the helper's ``curl`` gives up after 2)."""

# (event, canonical matcher or None for "no matcher key", command)
_CLAUDE_NOTE_HOOK_SPECS: tuple[tuple[str, str | None, str], ...] = (
    ("SessionStart", None, CLAUDE_HOOK_SESSION_START),
    ("PostToolUse", CLAUDE_HOOK_MATCHER, CLAUDE_HOOK_POST_TOOL),
)


def _plan_hook_command(mode: str) -> str:
    """The committed command of one ``wg-plan`` hook mode (``plan_hook.py <mode>``).

    It runs the script that the asset install put into the project. It does
    nothing when ``$CLAUDE_PROJECT_DIR`` is unset, the script is absent or
    ``python3`` is missing, and it always exits 0. ``-I`` keeps the
    environment and the current directory out of ``sys.path``.
    """
    return (
        '[ -n "$CLAUDE_PROJECT_DIR" ] && '
        f'f="$CLAUDE_PROJECT_DIR/{CLAUDE_PLAN_HOOK_SCRIPT}" && [ -f "$f" ] && '
        "command -v python3 >/dev/null 2>&1 && "
        f'python3 -I "$f" {mode}; exit 0'
    )


CLAUDE_PLAN_HOOK_SCRIPT = ".claude/skills/wg-plan/plan_hook.py"
"""The ``wg-plan`` hook script, relative to the project root (plan 69).

Claude Code removes a skill's own hooks on ``/resume`` and ``/clear``, so the
``wg-plan`` gates live in ``.claude/settings.json``. Each mode is silent while
the session has no open plan.
"""

CLAUDE_PLAN_EDIT_MATCHER = "Edit|Write|NotebookEdit|MultiEdit"
"""The ``PreToolUse`` matcher of the approval gate and the Red-test lock."""

CLAUDE_PLAN_SEEN_MATCHER = "Edit|Write|MultiEdit|Bash|AskUserQuestion"
"""The ``PostToolUse`` matcher that records the plan, the answers and the UI check."""

CLAUDE_PLAN_ASK_MATCHER = "AskUserQuestion"
"""The ``PreToolUse`` matcher of the question gate of a deep plan (plan 70)."""

_CLAUDE_PLAN_HOOK_SPECS: tuple[tuple[str, str | None, str], ...] = (
    ("UserPromptSubmit", None, _plan_hook_command("prompt")),
    ("PreToolUse", CLAUDE_PLAN_EDIT_MATCHER, _plan_hook_command("edit")),
    ("PreToolUse", CLAUDE_PLAN_ASK_MATCHER, _plan_hook_command("ask")),
    ("PostToolUse", CLAUDE_PLAN_SEEN_MATCHER, _plan_hook_command("seen")),
    ("Stop", None, _plan_hook_command("stop")),
)

_CLAUDE_HOOK_SPECS = _CLAUDE_NOTE_HOOK_SPECS + _CLAUDE_PLAN_HOOK_SPECS
"""Every hook that WhyGraph merges into ``.claude/settings.json``."""


def _claude_hook(command: str) -> dict:
    """The canonical hook object; ours is exactly this, compared by equality."""
    return {"type": "command", "timeout": CLAUDE_HOOK_TIMEOUT, "command": command}


def _claude_hook_group(matcher: str | None, command: str) -> dict:
    """The canonical group holding one canonical hook object."""
    group: dict = {} if matcher is None else {"matcher": matcher}
    group["hooks"] = [_claude_hook(command)]
    return group


def render_claude_hooks_snippet() -> str:
    """Render the ``hooks`` block to paste into ``.claude/settings.json`` by hand.

    Returns
    -------
    str
        A JSON object holding the canonical groups: the two note hooks and
        the five plan hooks.
    """
    hooks: dict[str, list[dict]] = {}
    for event, matcher, command in _CLAUDE_HOOK_SPECS:
        hooks.setdefault(event, []).append(_claude_hook_group(matcher, command))
    return json.dumps({"hooks": hooks}, indent=2) + "\n"


def _canonical_group(group: object, matcher: str | None) -> bool:
    """Whether ``group`` is a group with the canonical matcher (no key for ``None``)."""
    if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
        return False
    if matcher is None:
        return "matcher" not in group
    return group.get("matcher") == matcher


def _hooks_table(data: dict) -> dict:
    """Return ``data["hooks"]`` (empty when absent); refuse a non-object or non-list event."""
    table = data.get("hooks")
    if table is None:
        return {}
    if not isinstance(table, dict):
        raise _Unmergeable("`hooks` is not an object")
    for event, _matcher, _command in _CLAUDE_HOOK_SPECS:
        if event in table and not isinstance(table[event], list):
            raise _Unmergeable(f"`hooks.{event}` is not a list")
    return table


def _has_ours(table: dict, event: str, matcher: str | None, command: str) -> bool:
    """Whether the exact canonical hook sits in a canonical group of ``event``."""
    ours = _claude_hook(command)
    return any(
        _canonical_group(group, matcher) and ours in group["hooks"]
        for group in table.get(event, ())
    )


def _foreign_agent_hooks(table: dict) -> str | None:
    """Describe hook entries that run the helper but are not ours (never their command)."""
    canonical = {
        event: (matcher, command) for event, matcher, command in _CLAUDE_HOOK_SPECS
    }
    events: list[str] = []
    for event, groups in table.items():
        if not isinstance(groups, list):
            continue
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                continue
            for hook in group["hooks"]:
                command = hook.get("command") if isinstance(hook, dict) else None
                if not isinstance(command, str) or _AGENT_HOOK_NAME not in command:
                    continue
                spec = canonical.get(event)
                if (
                    spec is not None
                    and _canonical_group(group, spec[0])
                    and hook == _claude_hook(spec[1])
                ):
                    continue
                if event not in events:
                    events.append(event)
    if not events:
        return None
    return (
        f"{', '.join(str(e) for e in events)} hook entries that run "
        f"{_AGENT_HOOK_NAME} but are not WhyGraph's; left as they are"
    )


def _check_settings_path(project_root: Path) -> Path:
    """``check_inside`` the settings file; raises before anything is read."""
    return check_inside(project_root, _CLAUDE_SETTINGS_REL)


def apply_claude_hooks(
    project_root: Path,
    *,
    confirm_tracked: Iterable[str | Path] = (),
    dry_run: bool = False,
) -> FileOutcome:
    """Merge WhyGraph's Claude Code hooks into ``.claude/settings.json``.

    Adds a ``SessionStart`` group and a ``PostToolUse`` group (matcher
    :data:`CLAUDE_HOOK_MATCHER`) for the notes, and the five plan
    groups (``UserPromptSubmit``, two for ``PreToolUse``, ``PostToolUse`` and
    ``Stop``, running :data:`CLAUDE_PLAN_HOOK_SCRIPT`), each holding exactly
    ``{"type": "command", "timeout": 3, "command": <constant>}``, unless
    the exact canonical hook is already there. Entries are ours only by
    that exact shape: any other entry that runs ``whygraph-agent-hook`` is
    foreign, never edited, reported on ``foreign_hooks``, and the
    canonical entry is added beside it. Every other key and hook is
    preserved. The parse, backup, idempotence (``skip``) and git-tracked
    confirmation rules are those of :func:`apply_http_entry`; JSON with
    comments is refused with the snippet to paste. Never touches
    ``.claude/settings.local.json``.

    Parameters
    ----------
    project_root : Path
        Repository root.
    confirm_tracked : Iterable[str or Path]
        Relative paths of git-tracked files the caller has confirmed may
        be rewritten.
    dry_run : bool, default False
        Report the outcome without writing (or backing up) anything.

    Returns
    -------
    FileOutcome
        The outcome for ``.claude/settings.json`` (agent
        ``"claude-settings"``). A ``needs_confirmation`` outcome says the
        hooks are not installed until the tracked file is confirmed.

    Raises
    ------
    whygraph.core.safe_paths.UnsafePathError
        When ``.claude`` or ``.claude/settings.json`` is a symbolic link
        or resolves outside ``project_root`` (dry run included). Nothing
        has been read or written.
    """
    path = _check_settings_path(project_root)
    try:
        existing = _load_config(_CLAUDE_SETTINGS, path, strict_toml=True)
        data = copy.deepcopy(existing or {})
        table = _hooks_table(data)
        foreign = _foreign_agent_hooks(table)
        for event, matcher, command in _CLAUDE_HOOK_SPECS:
            if not _has_ours(table, event, matcher, command):
                table.setdefault(event, []).append(_claude_hook_group(matcher, command))
        data["hooks"] = table
    except _Unmergeable as exc:
        return FileOutcome(
            _CLAUDE_SETTINGS_REL,
            "refused",
            _CLAUDE_SETTINGS.name,
            reason=str(exc),
            snippet=render_claude_hooks_snippet(),
        )
    outcome = _commit_change(
        _CLAUDE_SETTINGS,
        project_root,
        data,
        existing,
        confirm_tracked=confirm_tracked,
        dry_run=dry_run,
    )
    if outcome.status == "needs_confirmation":
        outcome = replace(
            outcome,
            reason="hooks not installed: confirm to add them to the tracked "
            ".claude/settings.json",
        )
    return replace(outcome, foreign_hooks=foreign) if foreign else outcome


def remove_claude_hooks(
    project_root: Path,
    *,
    confirm_tracked: Iterable[str | Path] = (),
    dry_run: bool = False,
) -> FileOutcome:
    """Strip WhyGraph's exact Claude Code hooks from ``.claude/settings.json``.

    Removes only the exact canonical hook objects from groups with the
    canonical matcher; a group, event list or ``hooks`` object that this
    empties goes too. Foreign entries (including look-alikes that run
    ``whygraph-agent-hook``) and every unrelated key stay. Same parse,
    backup and git-tracked rules as :func:`apply_claude_hooks`.

    Parameters
    ----------
    project_root : Path
        Repository root.
    confirm_tracked : Iterable[str or Path]
        Relative paths of tracked files that may be rewritten.
    dry_run : bool, default False
        Report without writing.

    Returns
    -------
    FileOutcome
        ``skip`` when there was nothing to remove.

    Raises
    ------
    whygraph.core.safe_paths.UnsafePathError
        When ``.claude`` or ``.claude/settings.json`` is a symbolic link
        or resolves outside ``project_root`` (dry run included).
    """
    path = _check_settings_path(project_root)
    rel, name = _CLAUDE_SETTINGS_REL, _CLAUDE_SETTINGS.name
    try:
        existing = _load_config(_CLAUDE_SETTINGS, path, strict_toml=True)
        if existing is None:
            return FileOutcome(rel, "skip", name, reason="file does not exist")
        data = copy.deepcopy(existing)
        table = _hooks_table(data)
    except _Unmergeable as exc:
        return FileOutcome(rel, "refused", name, reason=str(exc))
    foreign = _foreign_agent_hooks(table)
    removed = False
    for event, matcher, command in _CLAUDE_HOOK_SPECS:
        groups = table.get(event)
        if not groups:
            continue
        ours = _claude_hook(command)
        kept: list = []
        for group in groups:
            if _canonical_group(group, matcher) and ours in group["hooks"]:
                group["hooks"] = [h for h in group["hooks"] if h != ours]
                removed = True
                if not group["hooks"] and set(group) <= {"matcher", "hooks"}:
                    continue
            kept.append(group)
        if kept:
            table[event] = kept
        else:
            del table[event]
    if not removed:
        outcome = FileOutcome(rel, "skip", name, reason="no whygraph hooks")
    else:
        if not table:
            data.pop("hooks", None)
        outcome = _commit_change(
            _CLAUDE_SETTINGS,
            project_root,
            data,
            existing,
            confirm_tracked=confirm_tracked,
            dry_run=dry_run,
        )
    return replace(outcome, foreign_hooks=foreign) if foreign else outcome


def claude_hooks_installed(project_root: Path) -> bool:
    """Whether both of WhyGraph's exact note hooks are in ``.claude/settings.json``.

    Cursor runs these hooks too (plan 66 step 0), so while they are there
    a project needs no Cursor hooks. An unsafe, missing or unparseable
    file counts as "not installed".

    Parameters
    ----------
    project_root : Path
        Repository root.

    Returns
    -------
    bool
        ``True`` only when both canonical hooks are present.
    """
    try:
        path = _check_settings_path(project_root)
        table = _hooks_table(
            _load_config(_CLAUDE_SETTINGS, path, strict_toml=True) or {}
        )
    except (UnsafePathError, _Unmergeable):
        return False
    return all(
        _has_ours(table, event, matcher, command)
        for event, matcher, command in _CLAUDE_NOTE_HOOK_SPECS
    )


# ---------------------------------------------------------------------------
# Cursor hooks (.cursor/hooks.json)
# ---------------------------------------------------------------------------

_CURSOR_HOOKS = replace(
    _CURSOR, name="cursor-hooks", relative_path=(".cursor", "hooks.json")
)
"""``.cursor/hooks.json`` as a target of the JSON machinery."""

CURSOR_HOOKS_REL = "/".join(_CURSOR_HOOKS.relative_path)
"""Where Cursor reads a project's hooks."""

CURSOR_HOOK_POST_TOOL = _claude_hook_command(
    "post-tool", "CURSOR_PROJECT_DIR", "cursor"
)
"""The ``postToolUse`` hook command (matcher :data:`CURSOR_HOOK_MATCHER`): the
Claude one, rooted at ``$CURSOR_PROJECT_DIR``."""

CURSOR_HOOK_MATCHER = "Read|Write"
"""Cursor's tool types for a read and an edit (its edit reaches hooks as ``Write``)."""

# (event, matcher or None, command). One event only. No permission event: there
# an answer Cursor cannot parse blocks the user's action. No sessionStart:
# Cursor drops an answer that is not back almost at once (plan 66 section 4.6),
# so the portal puts the session-start notes in the first postToolUse answer.
_CURSOR_HOOK_SPECS: tuple[tuple[str, str | None, str], ...] = (
    ("postToolUse", CURSOR_HOOK_MATCHER, CURSOR_HOOK_POST_TOOL),
)


def _cursor_hook(matcher: str | None, command: str) -> dict:
    """The canonical Cursor hook object; ours is exactly this, compared by equality."""
    hook: dict = {"command": command}
    if matcher is not None:
        hook["matcher"] = matcher
    hook["timeout"] = CLAUDE_HOOK_TIMEOUT
    return hook


def render_cursor_hooks_snippet() -> str:
    """Render the ``.cursor/hooks.json`` content to paste by hand.

    Returns
    -------
    str
        A JSON object with ``version`` 1 and the canonical hook.
    """
    hooks = {
        event: [_cursor_hook(matcher, command)]
        for event, matcher, command in _CURSOR_HOOK_SPECS
    }
    return json.dumps({"version": 1, "hooks": hooks}, indent=2) + "\n"


def _cursor_hooks_table(data: dict) -> dict:
    """Return ``data["hooks"]``; refuse another version, a non-object or a non-list event."""
    version = data.get("version", 1)
    if version != 1 or isinstance(version, bool):
        raise _Unmergeable(f"`version` is {version!r}; only version 1 is supported")
    table = data.get("hooks")
    if table is None:
        return {}
    if not isinstance(table, dict):
        raise _Unmergeable("`hooks` is not an object")
    for event, _matcher, _command in _CURSOR_HOOK_SPECS:
        if event in table and not isinstance(table[event], list):
            raise _Unmergeable(f"`hooks.{event}` is not a list")
    return table


def _foreign_cursor_hooks(table: dict) -> str | None:
    """Describe Cursor hooks that run the helper but are not ours (never their command)."""
    canonical = {
        event: _cursor_hook(matcher, command)
        for event, matcher, command in _CURSOR_HOOK_SPECS
    }
    events: list[str] = []
    for event, hooks in table.items():
        if not isinstance(hooks, list):
            continue
        for hook in hooks:
            command = hook.get("command") if isinstance(hook, dict) else None
            if not isinstance(command, str) or _AGENT_HOOK_NAME not in command:
                continue
            if hook != canonical.get(event) and event not in events:
                events.append(event)
    if not events:
        return None
    return (
        f"{', '.join(str(e) for e in events)} hook entries that run "
        f"{_AGENT_HOOK_NAME} but are not WhyGraph's; left as they are"
    )


def apply_cursor_hooks(
    project_root: Path,
    *,
    confirm_tracked: Iterable[str | Path] = (),
    dry_run: bool = False,
) -> FileOutcome:
    """Merge WhyGraph's Cursor hooks into ``.cursor/hooks.json``.

    Adds ``{"command", "matcher": "Read|Write", "timeout": 3}`` under
    ``postToolUse``, unless the exact canonical object is already there, and
    ``"version": 1`` when the file has none. Ownership, foreign entries and
    the parse, backup, idempotence and git-tracked rules are those of
    :func:`apply_claude_hooks`. A project whose Claude Code hooks are
    installed does not need these: Cursor runs those too.

    Parameters
    ----------
    project_root : Path
        Repository root.
    confirm_tracked : Iterable[str or Path]
        Relative paths of git-tracked files the caller has confirmed may
        be rewritten.
    dry_run : bool, default False
        Report the outcome without writing (or backing up) anything.

    Returns
    -------
    FileOutcome
        The outcome for ``.cursor/hooks.json`` (agent ``"cursor-hooks"``).

    Raises
    ------
    whygraph.core.safe_paths.UnsafePathError
        When ``.cursor`` or ``.cursor/hooks.json`` is a symbolic link or
        resolves outside ``project_root``. Nothing has been read or written.
    """
    path = check_inside(project_root, CURSOR_HOOKS_REL)
    try:
        existing = _load_config(_CURSOR_HOOKS, path, strict_toml=True)
        data = copy.deepcopy(existing or {})
        table = _cursor_hooks_table(data)
        foreign = _foreign_cursor_hooks(table)
        for event, matcher, command in _CURSOR_HOOK_SPECS:
            ours = _cursor_hook(matcher, command)
            if ours not in table.get(event, ()):
                table.setdefault(event, []).append(ours)
        data.setdefault("version", 1)
        data["hooks"] = table
    except _Unmergeable as exc:
        return FileOutcome(
            CURSOR_HOOKS_REL,
            "refused",
            _CURSOR_HOOKS.name,
            reason=str(exc),
            snippet=render_cursor_hooks_snippet(),
        )
    outcome = _commit_change(
        _CURSOR_HOOKS,
        project_root,
        data,
        existing,
        confirm_tracked=confirm_tracked,
        dry_run=dry_run,
    )
    if outcome.status == "needs_confirmation":
        outcome = replace(
            outcome,
            reason="hooks not installed: confirm to add them to the tracked "
            ".cursor/hooks.json",
        )
    return replace(outcome, foreign_hooks=foreign) if foreign else outcome


def remove_cursor_hooks(
    project_root: Path,
    *,
    confirm_tracked: Iterable[str | Path] = (),
    dry_run: bool = False,
) -> FileOutcome:
    """Strip WhyGraph's exact Cursor hooks from ``.cursor/hooks.json``.

    An event list this empties goes, and so does ``hooks``; a file left
    holding only ``"version": 1`` keeps it. Foreign entries and other keys
    stay. Same parse, backup and git-tracked rules as
    :func:`apply_cursor_hooks`.

    Parameters
    ----------
    project_root : Path
        Repository root.
    confirm_tracked : Iterable[str or Path]
        Relative paths of tracked files that may be rewritten.
    dry_run : bool, default False
        Report without writing.

    Returns
    -------
    FileOutcome
        ``skip`` when there was nothing to remove.

    Raises
    ------
    whygraph.core.safe_paths.UnsafePathError
        When ``.cursor`` or ``.cursor/hooks.json`` is a symbolic link or
        resolves outside ``project_root``.
    """
    path = check_inside(project_root, CURSOR_HOOKS_REL)
    rel, name = CURSOR_HOOKS_REL, _CURSOR_HOOKS.name
    try:
        existing = _load_config(_CURSOR_HOOKS, path, strict_toml=True)
        if existing is None:
            return FileOutcome(rel, "skip", name, reason="file does not exist")
        data = copy.deepcopy(existing)
        table = _cursor_hooks_table(data)
    except _Unmergeable as exc:
        return FileOutcome(rel, "refused", name, reason=str(exc))
    foreign = _foreign_cursor_hooks(table)
    removed = False
    for event, matcher, command in _CURSOR_HOOK_SPECS:
        hooks = table.get(event)
        if not hooks:
            continue
        ours = _cursor_hook(matcher, command)
        kept = [h for h in hooks if h != ours]
        if len(kept) != len(hooks):
            removed = True
            if kept:
                table[event] = kept
            else:
                del table[event]
    if not removed:
        outcome = FileOutcome(rel, "skip", name, reason="no whygraph hooks")
    else:
        if not table:
            data.pop("hooks", None)
        outcome = _commit_change(
            _CURSOR_HOOKS,
            project_root,
            data,
            existing,
            confirm_tracked=confirm_tracked,
            dry_run=dry_run,
        )
    return replace(outcome, foreign_hooks=foreign) if foreign else outcome


def detect_entries(project_root: Path) -> list[DetectedEntry]:
    """Find every existing ``whygraph`` entry across the four agent files.

    Reads ``mcpServers.whygraph`` (Claude Code, Cursor),
    ``servers.whygraph`` and the stale 1.x ``mcpServers.whygraph``
    (VS Code) and ``[mcp_servers.whygraph]`` (Codex). Read-only; a file
    that cannot be parsed reports nothing.

    Parameters
    ----------
    project_root : Path
        Repository root.

    Returns
    -------
    list[DetectedEntry]
        One item per entry found, in agent registry order.
    """
    found: list[DetectedEntry] = []
    for target in AGENTS.values():
        try:
            data = _load_config(
                target, config_path_for(target, project_root), strict_toml=False
            )
        except _Unmergeable:
            continue
        if not data:
            continue
        locations = [(target.servers_key, False)]
        if target.name == "vscode":
            locations.append(("mcpServers", True))
        for key, stale in locations:
            table = data.get(key)
            entry = table.get(MCP_SERVER_NAME) if isinstance(table, dict) else None
            if entry is None:
                continue
            transport: Literal["stdio", "http", "unknown"] = "unknown"
            if isinstance(entry, dict):
                if "command" in entry:
                    transport = "stdio"
                elif "url" in entry:
                    transport = "http"
            found.append(
                DetectedEntry(
                    agent=target.name,
                    file=_rel(target),
                    key=f"{key}.{MCP_SERVER_NAME}",
                    transport=transport,
                    stale=stale,
                )
            )
    return found


def detect_codegraph_entries(project_root: Path) -> list[CodegraphEntry]:
    """Find every ``codegraph`` entry across the four agent files.

    Read-only; a file that cannot be parsed reports nothing. Unlike
    :func:`detect_entries` this reports CodeGraph's own entry too (marked
    ``ours=False``) and is not used for the migrate / remove toggles.

    Parameters
    ----------
    project_root : Path
        Repository root.

    Returns
    -------
    list[CodegraphEntry]
        One item per entry found, in agent registry order.
    """
    found: list[CodegraphEntry] = []
    for target in AGENTS.values():
        try:
            data = _load_config(
                target, config_path_for(target, project_root), strict_toml=False
            )
        except _Unmergeable:
            continue
        table = data.get(target.servers_key) if data else None
        entry = table.get(CODEGRAPH_SERVER_NAME) if isinstance(table, dict) else None
        if entry is None:
            continue
        transport: Literal["stdio", "http", "unknown"] = "unknown"
        if isinstance(entry, dict):
            if "command" in entry:
                transport = "stdio"
            elif "url" in entry:
                transport = "http"
        found.append(
            CodegraphEntry(
                agent=target.name,
                file=_rel(target),
                key=f"{target.servers_key}.{CODEGRAPH_SERVER_NAME}",
                transport=transport,
                ours=_is_whygraph_codegraph(entry),
            )
        )
    return found


_CODEGRAPH_SECTION_FILES = (
    ".claude/CLAUDE.md",
    "AGENTS.md",
    ".github/copilot-instructions.md",
)
_CODEGRAPH_HOOK_NAMES = ("post-commit", "post-merge", "post-checkout")
_CODEGRAPH_HOOK_MARKER = "# >>> codegraph sync hook >>>"
_MARKER_READ_LIMIT = 1_000_000


def _contains_marker(path: Path, marker: str) -> bool:
    """Whether a regular, non-symlink ``path`` holds ``marker`` (bounded read)."""
    try:
        if path.is_symlink() or not path.is_file():
            return False
        with path.open("rb") as fh:
            text = fh.read(_MARKER_READ_LIMIT).decode("utf-8", errors="replace")
    except OSError:
        return False
    return marker in text


def detect_codegraph_sections(project_root: Path) -> list[str]:
    """Return project files holding a ``<!-- CODEGRAPH_START -->`` section.

    Read-only, over the three project-level merge files; a path that
    leaves the repository through a symlink is not read.

    Parameters
    ----------
    project_root : Path
        Repository root.

    Returns
    -------
    list[str]
        Paths relative to ``project_root``, ``/``-separated.
    """
    found: list[str] = []
    for rel in _CODEGRAPH_SECTION_FILES:
        path = project_root / rel
        try:
            check_inside(project_root, path)
        except UnsafePathError:
            continue
        if _contains_marker(path, "<!-- CODEGRAPH_START -->"):
            found.append(rel)
    return found


def detect_codegraph_hooks(project_root: Path) -> list[str]:
    """Return CodeGraph's own git hooks that are installed (R18).

    Looks for ``# >>> codegraph sync hook >>>`` in
    ``$(git rev-parse --git-common-dir)/hooks/{post-commit,post-merge,
    post-checkout}``. Strictly read-only: WhyGraph never edits
    ``.git/hooks`` beyond its own managed block.

    Parameters
    ----------
    project_root : Path
        Repository root.

    Returns
    -------
    list[str]
        Absolute hook paths; empty when git is unavailable.
    """
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=project_root,
            capture_output=True,
            text=True,
        )
    except OSError:
        return []
    out = proc.stdout.strip()
    if proc.returncode != 0 or not out:
        return []
    hooks_dir = (project_root / out) / "hooks"
    return [
        str(hooks_dir / name)
        for name in _CODEGRAPH_HOOK_NAMES
        if _contains_marker(hooks_dir / name, _CODEGRAPH_HOOK_MARKER)
    ]


__all__ = [
    "AGENTS",
    "AgentAction",
    "AgentRetired",
    "AgentTarget",
    "CLAUDE_HOOK_MATCHER",
    "CLAUDE_HOOK_POST_TOOL",
    "CLAUDE_HOOK_SESSION_START",
    "CLAUDE_HOOK_TIMEOUT",
    "CLAUDE_PLAN_EDIT_MATCHER",
    "CLAUDE_PLAN_HOOK_SCRIPT",
    "CLAUDE_PLAN_SEEN_MATCHER",
    "CODEGRAPH_SERVER_NAME",
    "CODEX_TOOL_TIMEOUT_SEC",
    "CodegraphEntry",
    "CodegraphMode",
    "DEFAULT_PORTAL_PORT",
    "DetectedEntry",
    "FileOutcome",
    "FileStatus",
    "HttpMcp",
    "MCP_SERVER_NAME",
    "UnknownAgentError",
    "apply_claude_hooks",
    "apply_http_entry",
    "config_path_for",
    "detect_codegraph_entries",
    "detect_codegraph_hooks",
    "detect_codegraph_sections",
    "detect_entries",
    "entry_is_ours",
    "is_git_tracked",
    "known_agent_names",
    "remove_claude_hooks",
    "remove_entry",
    "render_claude_hooks_snippet",
    "render_http_snippet",
    "resolve_agent",
    "supported_agents",
]
