"""Project initialization as a library.

:func:`initialize_project` is what the portal's Initialize step does to a
repository once its choices are made - ``.gitignore`` entries, the
auto-rescan git hooks, the agent MCP config entries and the bundled agent
assets. (It was lifted out of the 1.x CLI init command, removed in 2.0.0;
the portal is its only caller.)

It is Click-free and prints nothing: it returns an
:class:`InitializeResult` describing what happened, and the portal's HTTP
layer decides how to present it. DB bootstrap is deliberately **not**
part of it: the portal bootstraps the DB under the project context, and
the config lives in the portal DB.

Every agent gets the HTTP entry for the portal's ``/mcp/<slug>`` endpoint
(:class:`~whygraph.agents.HttpMcp`), written with the file-safety rules of
:func:`whygraph.agents.apply_http_entry`.

Notes
-----
The portal markers (``.whygraph/portal.json`` and ``.whygraph/portal.env``)
are written only when ``marker`` is given, only as the last step, and only
when every earlier step succeeded, so a failed initialize leaves no marker.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import agents as agents_mod
from . import assets as assets_mod
from . import hooks as _hooks
from .agents import (
    AgentAction,
    FileOutcome,
    HttpMcp,
)
from .core.config import ConfigError, check_plans_dir
from .core.gitignore import ensure_gitignore_entries
from .core.safe_paths import UnsafePathError, check_inside
from .hooks import HooksResult

GITIGNORE_ENTRIES = ("whygraph.toml", ".whygraph/", ".codegraph/", ".claude/worktrees/")
"""Entries ``initialize_project`` keeps in the project's ``.gitignore``."""

_BETA_ASSETS: dict[str, tuple[str, ...]] = {
    "wg-describe": ("skills/wg-describe/", "agents/wg-describer.md"),
}
"""Each beta skill's files, as prefixes inside an agent's bundled tree."""

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")

PORTAL_JSON = Path(".whygraph") / "portal.json"
"""Marker naming the portal that manages a repo (relative to the repo root)."""

PORTAL_ENV = Path(".whygraph") / "portal.env"
"""Marker parsed - never sourced - by the git hook helper."""

CLAUDE_SETTINGS = ".claude/settings.json"
"""The Claude Code hooks file; its pending confirmation never withholds the markers."""

CURSOR_HOOKS = agents_mod.CURSOR_HOOKS_REL
"""The Cursor hooks file; the same rule."""

HOOKS_FILES = frozenset({CLAUDE_SETTINGS, CURSOR_HOOKS})
"""The two agent hook files."""

CURSOR_NOTE = "rules/whygraph-with-claude.mdc"
"""Cursor's short note, shipped while Claude Code is also set up."""


@dataclass(frozen=True, slots=True)
class PortalMarker:
    """What the portal markers record for a managed project.

    Attributes
    ----------
    slug : str
        The project slug (``^[a-z0-9][a-z0-9-]{0,62}$``).
    port : int
        The portal port.
    plans_dir : str or None
        The configured plans folder, written as a third ``plans_dir=``
        line of ``portal.env``. ``""`` means indexing is off; ``None``
        means "not known": :func:`write_portal_marker` then keeps a valid
        line already in the file.

    Raises
    ------
    ValueError
        If ``slug``, ``port`` or ``plans_dir`` would not survive the hook
        helper's validation, so an invalid marker can never be written.
    """

    slug: str
    port: int
    plans_dir: str | None = None

    def __post_init__(self) -> None:
        if not _SLUG_RE.match(self.slug):
            raise ValueError(f"invalid project slug: {self.slug!r}")
        if not isinstance(self.port, int) or not 0 < self.port < 65536:
            raise ValueError(f"invalid portal port: {self.port!r}")
        if self.plans_dir is not None and self.plans_dir != "":
            try:
                check_plans_dir(self.plans_dir)
            except ConfigError as exc:
                raise ValueError(f"invalid plans dir: {exc}") from exc


@dataclass(frozen=True)
class InitializeResult:
    """What :func:`initialize_project` did (or, in a dry run, would do).

    Attributes
    ----------
    dry_run : bool
        Whether nothing was written. A dry run reports agent and asset
        files only; ``gitignore_added``, ``hooks`` and the marker are
        left untouched and empty.
    gitignore_added : tuple[str, ...]
        ``.gitignore`` entries newly written (empty when all present).
    hooks : HooksResult or None
        The hook reconcile outcome, or ``None`` when it was skipped
        (dry run) or failed (see ``hooks_error``).
    hooks_error : str or None
        Why hooks were skipped. Best-effort: never fails the call.
    agent_files : tuple[FileOutcome, ...]
        One outcome per agent config file touched.
    asset_files : tuple[FileOutcome, ...]
        One outcome per bundled asset file (``write`` / ``skip`` /
        ``overwrite`` / ``needs_confirmation``), plus ``delete`` for one
        WhyGraph no longer ships. An edited asset awaiting
        confirmation (the upgrade manifest, :mod:`whygraph.assets`) never
        withholds the markers; only ``agent_files`` do.
    assets : dict[str, InstallResult]
        Raw asset-install result per agent name.
    configured_agents : tuple[str, ...]
        Agents whose config entry is in place (written or already up to
        date) - the set the portal records as the project's agents.
    marker_written : bool
        Whether the portal markers were written.
    overlay_warnings : tuple[dict, ...]
        Non-blocking notes about ``.whygraph-overrides/`` as
        ``{"path", "kind", "detail"}``: the root warnings plus every
        agent's, deduplicated, sorted by ``(path, kind)`` and cut to
        :data:`whygraph.assets.OVERLAY_WARNINGS_MAX` followed by one
        ``truncated`` entry. They never withhold the markers.
    """

    dry_run: bool = False
    gitignore_added: tuple[str, ...] = ()
    hooks: HooksResult | None = None
    hooks_error: str | None = None
    agent_files: tuple[FileOutcome, ...] = ()
    asset_files: tuple[FileOutcome, ...] = ()
    assets: dict[str, assets_mod.InstallResult] = field(default_factory=dict)
    configured_agents: tuple[str, ...] = ()
    marker_written: bool = False
    overlay_warnings: tuple[dict, ...] = ()

    @property
    def needs_confirmation(self) -> tuple[FileOutcome, ...]:
        """Agent files that are git-tracked and awaiting confirmation."""
        return tuple(f for f in self.agent_files if f.status == "needs_confirmation")

    @property
    def refused(self) -> tuple[FileOutcome, ...]:
        """Agent files left untouched because they could not be merged safely."""
        return tuple(f for f in self.agent_files if f.status == "refused")


def initialize_project(
    root: Path,
    *,
    agents: Sequence[str],
    hooks: bool | Sequence[str],
    mcp: HttpMcp,
    marker: PortalMarker | None,
    force: bool = False,
    confirm_tracked: Iterable[str | Path] = (),
    agent_actions: Mapping[str, AgentAction] | None = None,
    dry_run: bool = False,
    contained: bool = False,
    replace_codegraph: Iterable[str | Path] = (),
    claude_hooks: bool = True,
    cursor_hooks: bool = True,
    acknowledge_upstream: bool = False,
    beta_skills: Sequence[str] = (),
) -> InitializeResult:
    """Wire a repository for WhyGraph: gitignore, hooks, agent configs, assets.

    Steps run in this order, each independent of the others' outcomes
    except the marker: ``.gitignore``, git hooks, one MCP config entry per
    agent, the bundled asset tree per agent, and finally the portal
    markers.

    Parameters
    ----------
    root : Path
        Repository root.
    agents : Sequence[str]
        Agents to configure (names or aliases). Duplicates collapse.
    hooks : bool or Sequence[str]
        The ``[scan].hooks`` value: ``True`` all hooks, ``False`` / empty
        none, or explicit hook names. An unknown name is reported in
        :attr:`InitializeResult.hooks_error`, never raised.
    mcp : HttpMcp
        The portal endpoint to register.
    marker : PortalMarker or None
        When set, the portal markers are written as the last step
        (``None`` writes none).
    force : bool
        Overwrite existing asset files (a 1.x ``.claude/`` refresh).
    confirm_tracked : Iterable[str or Path]
        Relative paths of git-tracked agent config files the caller has
        confirmed may be rewritten. Without it such a file yields
        ``needs_confirmation`` and the markers are withheld until a
        re-call succeeds.
    agent_actions : Mapping[str, {"migrate", "remove"}] or None
        Per-agent choice. ``migrate`` (the default for every agent in
        ``agents``) writes the entry; ``remove`` strips the ``whygraph``
        entry instead, installs no assets and removes the files and the
        block WhyGraph installed for that agent
        (:func:`whygraph.assets.remove_agent_files`; edited and tracked
        files ask). Agents named here but not in ``agents`` are processed
        too, which is how the wizard removes a detected entry for an agent
        the user did not select, and how a retired agent's wiring (VS
        Code, Codex) is removed.
    dry_run : bool
        Compute and return the per-file outcomes without writing,
        backing up or creating anything.
    replace_codegraph : Iterable[str or Path]
        Relative paths of agent config files whose foreign ``codegraph``
        entry (for example CodeGraph's own stdio one) the caller agreed
        to replace with the portal's. Any other foreign entry is left
        byte-identical and reported on the file's outcome.
    claude_hooks : bool
        For Claude Code on ``migrate``: merge the WhyGraph hooks into
        ``.claude/settings.json`` (:func:`whygraph.agents.apply_claude_hooks`)
        and write the agent hook helper. The portal passes ``True`` for
        every source, a linked project included (its hooks answer from the
        platform's notes). A Claude Code ``remove`` strips the hooks and
        deletes the helper whatever this is. A ``needs_confirmation``
        outcome for ``.claude/settings.json`` never withholds the markers:
        the hooks just stay uninstalled.
    cursor_hooks : bool
        For Cursor on ``migrate``: merge the WhyGraph hooks into
        ``.cursor/hooks.json`` (:func:`whygraph.agents.apply_cursor_hooks`)
        and write the agent hook helper, **only while Claude Code keeps no
        hooks** (Claude Code ``migrate`` with ``claude_hooks``, or Claude Code
        not named and its hooks already installed). Cursor runs the Claude Code
        hooks too, so with both the notes would arrive twice; WhyGraph's Cursor
        hooks are then removed instead. A Cursor ``remove`` strips them
        whatever this is. Like ``.claude/settings.json``, an unconfirmed
        ``.cursor/hooks.json`` never withholds the markers.
    acknowledge_upstream : bool
        Passed to :func:`whygraph.assets.install_assets`: record the
        current WhyGraph copy of every overridden file as seen, which
        clears the "WhyGraph changed this file" notice. The portal sends
        it only for **Update agent files**.
    beta_skills : Sequence[str]
        The beta skills switched on (``[agents].beta_skills``). The files of
        any other beta skill are not installed, and an earlier copy is
        retired like a ``disabled`` one (deleted when unedited, asked about
        when edited).
    contained : bool
        Refuse to follow a symlink out of the repository: before any
        step runs (dry run included), every path the call could read or
        write in the work tree - ``.gitignore``, the hook helper, each
        agent config file and ``.whygraph/backups/``, each bundled asset
        destination, each asset file WhyGraph no longer ships (which a
        re-install may delete), the copy of each of those under
        ``.whygraph/asset-bases/<agent>/`` (the bundled text an override
        replaced, :data:`whygraph.assets.ASSET_BASES_RELPATH`) with its temp
        file, the markers and their temp files - goes through
        :func:`whygraph.core.safe_paths.check_inside`. The portal passes
        ``True`` (repo content is untrusted there).

    Returns
    -------
    InitializeResult
        What each step did.

    Raises
    ------
    whygraph.agents.UnknownAgentError
        For an unknown agent name.
    whygraph.agents.AgentRetired
        When a retired agent (VS Code, Codex) would be ``migrate``.
        Nothing has been written.
    whygraph.core.safe_paths.UnsafePathError
        With ``contained``, when any of those paths is a symlink or
        resolves outside ``root``. Nothing has been written.
    OSError
        If a step fails to write. Nothing after the failing step runs,
        so no marker is written.
    """
    root = Path(root)
    actions: dict[str, AgentAction] = {}
    for name in agents:
        actions.setdefault(agents_mod.resolve_agent(name).name, "migrate")
    for name, action in (agent_actions or {}).items():
        actions[agents_mod.resolve_agent(name).name] = action
    for name, action in actions.items():
        if action == "migrate" and agents_mod.AGENTS[name].retired:
            raise agents_mod.AgentRetired(name)
    replace_files = {Path(p).as_posix() for p in replace_codegraph}
    if contained:
        for path in _touched_paths(
            root,
            actions,
            marker,
            claude_hooks=claude_hooks,
            cursor_hooks=cursor_hooks,
        ):
            check_inside(root, path)
    if actions.get("claude") == "remove" and "cursor" not in actions:
        if contained:
            check_inside(
                root,
                agents_mod.config_path_for(agents_mod.AGENTS["cursor"], root),
            )
        if _cursor_set_up(root, mcp):
            # Cursor's note and shadows only make sense beside Claude Code:
            # give it its full block, skills and hooks back (plan 83).
            actions["cursor"] = "migrate"
            if contained:
                for path in _touched_paths(
                    root,
                    {"cursor": "migrate"},
                    marker,
                    claude_hooks=claude_hooks,
                    cursor_hooks=cursor_hooks,
                ):
                    check_inside(root, path)
    # Cursor runs the Claude Code hooks too (plan 66 section 4.6): never both.
    claude_keeps = (actions.get("claude") == "migrate" and claude_hooks) or (
        "claude" not in actions and agents_mod.claude_hooks_installed(root)
    )
    cursor_native = (
        actions.get("cursor") == "migrate" and cursor_hooks and not claude_keeps
    )

    gitignore_added: tuple[str, ...] = ()
    hooks_result: HooksResult | None = None
    hooks_error: str | None = None
    if not dry_run:
        gitignore_added = tuple(ensure_gitignore_entries(root, GITIGNORE_ENTRIES))
        try:
            # The agent hook is independent of [scan].hooks; deleted before
            # sync_hooks, which removes the helper directory only when empty.
            if (actions.get("claude") == "migrate" and claude_hooks) or cursor_native:
                _hooks.sync_agent_hook_helper(root)
            elif not claude_keeps and "remove" in (
                actions.get("claude"),
                actions.get("cursor"),
            ):
                _hooks.remove_agent_hook_helper(root)
            names = _hooks.resolve_hook_names(hooks)
            hooks_result = _hooks.sync_hooks(root, names)
        except _hooks.HooksError as exc:
            hooks_error = str(exc)

    agent_files: list[FileOutcome] = []
    asset_files: list[FileOutcome] = []
    asset_results: dict[str, assets_mod.InstallResult] = {}
    configured: list[str] = []
    warnings: list[assets_mod.OverlayWarning] = []
    manifest_before = None if dry_run else assets_mod.read_manifest(root)
    for name, action in actions.items():
        target = agents_mod.AGENTS[name]
        if action == "remove":
            outcome = agents_mod.remove_entry(
                target, root, confirm_tracked=confirm_tracked, dry_run=dry_run
            )
            agent_files.append(outcome)
            if name == "claude":
                agent_files.append(
                    agents_mod.remove_claude_hooks(
                        root, confirm_tracked=confirm_tracked, dry_run=dry_run
                    )
                )
            if name == "cursor":
                agent_files.append(
                    agents_mod.remove_cursor_hooks(
                        root, confirm_tracked=confirm_tracked, dry_run=dry_run
                    )
                )
            if target.has_assets:
                removed = _remove_assets(
                    root,
                    target,
                    force=force,
                    dry_run=dry_run,
                    confirm_tracked=confirm_tracked,
                    contained=contained,
                )
                if isinstance(removed, FileOutcome):
                    asset_files.append(removed)
                else:
                    asset_results[name] = removed
                    asset_files.extend(_asset_outcomes(root, name, removed))
            continue

        outcome = agents_mod.apply_http_entry(
            target,
            root,
            mcp,
            confirm_tracked=confirm_tracked,
            dry_run=dry_run,
            replace_foreign="/".join(target.relative_path) in replace_files,
        )
        agent_files.append(outcome)
        if outcome.status in ("write", "overwrite", "skip"):
            configured.append(name)
        if target.has_assets:
            exclude = _asset_exclude(name, actions, root, beta_skills)
            beta_only = _beta_only(exclude, beta_skills)
            installed = assets_mod.install_assets(
                target,
                root,
                force=force,
                dry_run=dry_run,
                acknowledge_upstream=acknowledge_upstream,
                exclude=exclude,
                leave=beta_only,
            )
            asset_results[name] = installed
            warnings.extend(installed.overlay_warnings)
            asset_files.extend(_asset_outcomes(root, name, installed, beta_only))
        if name == "claude" and claude_hooks:
            agent_files.append(
                agents_mod.apply_claude_hooks(
                    root, confirm_tracked=confirm_tracked, dry_run=dry_run
                )
            )
        if name == "cursor" and cursor_native:
            agent_files.append(
                agents_mod.apply_cursor_hooks(
                    root, confirm_tracked=confirm_tracked, dry_run=dry_run
                )
            )
        elif name == "cursor" and cursor_hooks:
            # Claude Code's hooks serve Cursor: drop WhyGraph's Cursor ones.
            dropped = agents_mod.remove_cursor_hooks(
                root, confirm_tracked=confirm_tracked, dry_run=dry_run
            )
            if dropped.status != "skip":
                agent_files.append(dropped)

    known = frozenset(
        t.assets_subdir
        for t in agents_mod.AGENTS.values()
        if t.assets_subdir is not None
    )
    selected = [
        n
        for n, a in actions.items()
        if a == "migrate" and agents_mod.AGENTS[n].has_assets
    ]
    if selected:
        warnings.extend(assets_mod.overlay_root_warnings(root, known))

    if (
        manifest_before is not None
        and any(r.needs_confirmation for r in asset_results.values())
        and assets_mod.read_manifest(root) is not None
    ):
        # An edited file is still stale: keep the version the manifest had.
        assets_mod.set_manifest_version(root, manifest_before["version"])

    result = InitializeResult(
        dry_run=dry_run,
        gitignore_added=gitignore_added,
        hooks=hooks_result,
        hooks_error=hooks_error,
        agent_files=tuple(agent_files),
        asset_files=tuple(asset_files),
        assets=asset_results,
        configured_agents=tuple(configured),
        overlay_warnings=_merge_warnings(warnings),
    )

    # A declined hooks file leaves the hooks uninstalled; it never withholds
    # the markers.
    blocking = [f for f in result.needs_confirmation if f.file not in HOOKS_FILES]
    if marker is not None and not dry_run and not blocking:
        _remove_stale_scan_lock(root)
        write_portal_marker(root, marker)
        return replace(result, marker_written=True)
    return result


def _merge_warnings(warnings: Iterable[assets_mod.OverlayWarning]) -> tuple[dict, ...]:
    """Deduplicate, sort and cap overlay warnings for the result.

    Deduplicated by ``(path, kind, detail)`` (a shared ``disabled`` file is
    read once per agent), sorted by ``(path, kind)``, and cut to
    ``OVERLAY_WARNINGS_MAX`` followed by one ``truncated`` entry.
    """
    unique = {(w.path, w.kind, w.detail) for w in warnings}
    ordered = sorted(unique, key=lambda t: (t[0], t[1], t[2]))
    cap = assets_mod.OVERLAY_WARNINGS_MAX
    out = [{"path": p, "kind": k, "detail": d} for p, k, d in ordered[:cap]]
    if len(ordered) > cap:
        out.append(
            {
                "path": ".whygraph-overrides",
                "kind": "truncated",
                "detail": f"{len(ordered) - cap} more",
            }
        )
    return tuple(out)


def _touched_paths(
    root: Path,
    actions: Mapping[str, AgentAction],
    marker: PortalMarker | None,
    *,
    claude_hooks: bool = True,
    cursor_hooks: bool = True,
) -> Iterator[Path]:
    """Every work-tree path :func:`initialize_project` may read, write or delete.

    A generator: the manifest path is yielded (and so checked by the
    caller) before the manifest is read for the retired asset paths. The
    asset-bases copies are a superset of what the installer may write or
    delete there (one per bundled or retired path, plus its ``.tmp``), so
    no overlay has to be read here.
    """
    yield root / assets_mod.MANIFEST_RELPATH
    yield root / assets_mod.MANIFEST_RELPATH.with_name("assets.json.tmp")
    paths = [root / ".gitignore", root / _hooks.LEGACY_HELPER_RELPATH]
    paths.append(root / ".whygraph" / "backups")  # agent-file backups
    manifest = assets_mod.read_manifest(root)
    old_files = manifest["files"] if manifest else {}
    for name, action in actions.items():
        target = agents_mod.AGENTS[name]
        if target.scope == "project":
            paths.append(agents_mod.config_path_for(target, root))
        if name == "claude" and (action == "remove" or claude_hooks):
            paths.append(root / CLAUDE_SETTINGS)
        if name == "cursor" and (action == "remove" or cursor_hooks):
            paths.append(root / CURSOR_HOOKS)
        if action == "migrate" and target.has_assets:
            assert target.assets_dest is not None
            dest = root.joinpath(*target.assets_dest)
            paths.append(dest)
            installed = _asset_destinations(
                assets_mod.packaged_assets_for(target), dest
            )
            for rel in assets_mod.retired_assets(target, old_files):
                installed.append(dest.joinpath(*rel.split("/")))
            paths.extend(installed)
            # The overlay's base copies mirror the same rels under the agent name.
            bases = root / assets_mod.ASSET_BASES_RELPATH
            mirror = bases / target.name
            paths += [bases, mirror]
            for path in installed:
                base = mirror / path.relative_to(dest)
                paths += [base, base.with_name(base.name + ".tmp")]
    if marker is not None:
        for rel in (PORTAL_ENV, PORTAL_JSON):
            paths += [root / rel, root / rel.with_name(rel.name + ".tmp")]
    yield from paths


def _remove_assets(
    root: Path,
    target: agents_mod.AgentTarget,
    *,
    force: bool,
    dry_run: bool,
    confirm_tracked: Iterable[str | Path],
    contained: bool,
) -> assets_mod.InstallResult | FileOutcome:
    """Remove ``target``'s installed files, or refuse that agent alone.

    With ``contained``, every path :func:`whygraph.assets.removal_paths`
    names goes through :func:`check_inside` first; an unsafe one refuses
    this agent's files (one ``refused`` outcome) and never the whole call.
    """
    if contained:
        try:
            for path in assets_mod.removal_paths(target, root):
                check_inside(root, path)
        except UnsafePathError as exc:
            assert target.assets_dest is not None
            dest = "/".join(target.assets_dest) or "."
            return FileOutcome(dest, "refused", target.name, reason=str(exc))
    return assets_mod.remove_agent_files(
        target,
        root,
        force=force,
        dry_run=dry_run,
        confirm_tracked=confirm_tracked,
    )


def _cursor_set_up(root: Path, mcp: agents_mod.HttpMcp) -> bool:
    """Whether ``.cursor/mcp.json`` holds this portal's ``whygraph`` entry."""
    return agents_mod.entry_is_ours(agents_mod.AGENTS["cursor"], root, mcp.slug)


def _claude_installed(root: Path) -> bool:
    """Whether the manifest records Claude Code's always-on block.

    That key goes only when the block is really stripped, so a tracked skill
    kept without confirmation does not count.
    """
    manifest = assets_mod.read_manifest(root)
    return bool(manifest) and "claude/CLAUDE.md" in manifest["files"]


def _beta_off(beta_skills: Sequence[str]) -> tuple[str, ...]:
    """Bundled prefixes of the beta skills that are switched off."""
    return tuple(
        prefix
        for name, prefixes in _BETA_ASSETS.items()
        if name not in beta_skills
        for prefix in prefixes
    )


def _asset_exclude(
    agent: str,
    actions: Mapping[str, str],
    root: Path,
    beta_skills: Sequence[str] = (),
) -> tuple[str, ...]:
    """Bundled prefixes ``agent`` does not ship in this call.

    Cursor reads ``.claude/skills/`` and ``.claude/agents/`` too, and its
    command-line agent reads ``.claude/CLAUDE.md`` (the app does not). While Claude Code stays set up (migrated in this
    call, or named by no action and recorded in the asset manifest) one rule
    applies: Cursor skips its own ``skills/`` only. It ships the full block
    (the Cursor app does not load ``.claude/CLAUDE.md``), the short
    ``rules/whygraph-with-claude.mdc`` note and its ``agents/`` shadows, which
    win a name conflict because Claude Code's agents fail in Cursor (plan 83
    D5, D6). Otherwise it ships the full block and its skills, and neither the
    note nor the shadows.

    For every agent, the files of a beta skill not in ``beta_skills`` are
    excluded too.
    """
    off = _beta_off(beta_skills)
    if agent != "cursor":
        return off
    claude = actions.get("claude")
    claude_stays = claude == "migrate" or (
        "claude" not in actions and _claude_installed(root)
    )
    if claude_stays:
        return ("skills/", *off)
    return (CURSOR_NOTE, "agents/", *off)


def _beta_only(exclude: Sequence[str], beta_skills: Sequence[str]) -> tuple[str, ...]:
    """The prefixes that ``exclude`` holds only because a beta skill is off.

    The switch belongs to one portal, but a teammate who has it on can commit
    the files: such a file is not in this checkout's manifest and stays
    (``leave`` of :func:`~whygraph.assets.install_assets`).
    """
    off = _beta_off(beta_skills)
    others = tuple(p for p in exclude if p not in off)
    return tuple(p for p in off if not p.startswith(others))


def _excluded_reason(root: Path, path: Path, beta_only: tuple[str, ...]) -> str:
    """Why an excluded asset is removed or kept for confirmation."""
    rel = path.relative_to(root).as_posix()
    # ``rel`` starts with the agent's folder: drop it to match the prefixes.
    if rel.partition("/")[2].startswith(beta_only):
        return "beta skill, switched off in Settings"
    if rel.endswith(CURSOR_NOTE):
        return "only used while Claude Code is set up"
    if rel.startswith(".cursor/agents/"):
        return "only needed while Claude Code is set up"
    return "Claude Code's copy of the skills serves Cursor too"


def _asset_destinations(src, dest: Path) -> list[Path]:
    """Mirror a bundled asset tree onto ``dest`` without touching ``dest``."""
    out: list[Path] = []
    for entry in src.iterdir():
        if entry.is_dir():
            out.append(dest / entry.name)
            out.extend(_asset_destinations(entry, dest / entry.name))
        elif entry.is_file():
            out.append(dest / entry.name)
    return out


def _asset_outcomes(
    root: Path,
    agent: str,
    result: assets_mod.InstallResult,
    beta_only: tuple[str, ...] = (),
) -> list[FileOutcome]:
    """Translate an :class:`~whygraph.assets_mod.InstallResult` to outcomes."""
    out: list[FileOutcome] = []
    for paths, status in (
        (result.written, "write"),
        (result.overwritten, "overwrite"),
        (result.skipped, "skip"),
        (result.needs_confirmation, "needs_confirmation"),
        (result.removed, "delete"),
        (result.refused, "refused"),
    ):
        for p in paths:
            rel = Path(p).relative_to(root).as_posix()
            if p in result.reasons:
                reason: str | None = result.reasons[p]
            elif status in ("delete", "needs_confirmation") and p in result.excluded:
                reason = _excluded_reason(root, p, beta_only)
                if status == "needs_confirmation":
                    reason += ", and this one was edited since it was installed"
            elif status == "delete" and p in result.disabled:
                reason = "switched off in .whygraph-overrides/disabled"
            elif status == "needs_confirmation" and p in result.disabled:
                reason = (
                    "switched off in .whygraph-overrides/disabled, "
                    "and edited since it was installed"
                )
            elif status == "delete":
                reason = "no longer shipped by WhyGraph"
            elif status == "needs_confirmation" and p in result.retired:
                reason = (
                    "no longer shipped by WhyGraph, and edited since it was installed"
                )
            elif status == "needs_confirmation":
                reason = "edited since WhyGraph installed it"
            elif status in ("skip", "overwrite") and p in result.upstream_diffs:
                reason = "WhyGraph changed this file since your override was written"
                if p in result.upstream_base_missing:
                    reason += (
                        "; the earlier WhyGraph copy is not kept here, so the "
                        "difference shown is your override against WhyGraph's "
                        "current copy"
                    )
            else:
                reason = None
            out.append(
                FileOutcome(
                    rel,
                    status,  # type: ignore[arg-type]
                    agent,
                    reason=reason,
                    diff=result.diffs.get(p)
                    if status in ("overwrite", "needs_confirmation", "delete")
                    else None,
                    override=result.overrides.get(p),
                    upstream_diff=result.upstream_diffs.get(p),
                )
            )
    return sorted(out, key=lambda o: o.file)


def _remove_stale_scan_lock(root: Path) -> None:
    """Delete a leftover 1.x ``.whygraph/scan.lock/`` (nothing reads it in 2.0).

    Done when the markers are written: from then on the hook helper asks
    the portal to scan and never takes the lock.
    """
    lock = root / ".whygraph" / "scan.lock"
    if lock.is_dir():
        shutil.rmtree(lock, ignore_errors=True)


def _existing_plans_dir(root: Path) -> str | None:
    """Return the valid ``plans_dir=`` value of ``portal.env``, or ``None``.

    ``None`` when the file is missing, a symlink, tracked by git, has no
    such line, or holds a value ``check_plans_dir`` refuses. ``""`` is a
    valid value (indexing off).
    """
    path = root / PORTAL_ENV
    try:
        if not os.path.lexists(path):
            return None
        check_inside(root, path)
        if agents_mod.is_git_tracked(root, PORTAL_ENV.as_posix()):
            return None
        text = path.read_text(encoding="utf-8")
    except (UnsafePathError, OSError, UnicodeDecodeError):
        return None
    value: str | None = None
    for line in text.splitlines():
        if line.startswith("plans_dir="):
            value = line[len("plans_dir=") :]
    if value is None or value == "":
        return value
    try:
        return check_plans_dir(value)
    except ConfigError:
        return None


def write_portal_marker(root: Path, marker: PortalMarker) -> None:
    """Write ``portal.env`` then ``portal.json``, each atomically.

    ``portal.env`` holds ``slug=``, ``port=`` and, when known, a third
    ``plans_dir=`` line. With ``marker.plans_dir`` ``None`` a valid
    ``plans_dir=`` line already in the file is kept, so a writer that does
    not know the value never drops it. ``portal.json`` is unchanged.

    Parameters
    ----------
    root : Path
        Repository root. The caller has checked the marker paths.
    marker : PortalMarker
        The validated slug, port and plans folder.
    """
    plans_dir = marker.plans_dir
    if plans_dir is None:
        plans_dir = _existing_plans_dir(root)
    text = f"slug={marker.slug}\nport={marker.port}\n"
    if plans_dir is not None:
        text += f"plans_dir={plans_dir}\n"
    _atomic_write(root / PORTAL_ENV, text)
    _atomic_write(
        root / PORTAL_JSON,
        json.dumps({"slug": marker.slug, "port": marker.port}) + "\n",
    )


def sync_plans_marker(root: Path, plans_dir: str | None) -> str | None:
    """Bring the ``plans_dir=`` line of ``portal.env`` to ``plans_dir``.

    Click-free and root-based; the caller resolves the root. Writes
    nothing when the line already matches; otherwise rewrites the markers
    with the existing slug and port. Never raises.

    Parameters
    ----------
    root : Path
        Repository root.
    plans_dir : str or None
        The folder to record (``""`` for indexing off). ``None`` is a
        no-op ("not known").

    Returns
    -------
    str or None
        ``None`` on success or when nothing was to be done; otherwise a
        short error message (unsafe path, no marker, invalid value, I/O).
    """
    if plans_dir is None:
        return None
    try:
        value = check_plans_dir(plans_dir) if plans_dir != "" else ""
        for rel in (PORTAL_ENV, PORTAL_JSON):
            check_inside(root, root / rel)
            check_inside(root, (root / rel).with_name(rel.name + ".tmp"))
        if agents_mod.is_git_tracked(root, PORTAL_ENV.as_posix()):
            return (
                f"{PORTAL_ENV.as_posix()} is tracked by git; plans folder not recorded"
            )
        marker, warning = read_portal_marker(root)
        if marker is None:
            return warning or "no portal marker; plans folder not recorded"
        if _existing_plans_dir(root) == value:
            return None
        write_portal_marker(
            root, PortalMarker(slug=marker.slug, port=marker.port, plans_dir=value)
        )
    except (ConfigError, UnsafePathError, OSError, ValueError) as exc:
        return str(exc)
    return None


def read_portal_marker(root: Path) -> tuple[PortalMarker | None, str | None]:
    """Read ``.whygraph/portal.json`` the way the hook helper trusts it.

    Only the validated ``slug`` and ``port`` are returned (never free
    text), so a message built from them cannot carry anything else from
    the file. A marker that is a symlink, tracked by git (someone
    committed it) or malformed is ignored, with a warning.

    Parameters
    ----------
    root : Path
        Repository root.

    Returns
    -------
    tuple of (PortalMarker or None, str or None)
        The marker when the file exists and is valid, and a warning when
        a file exists but is ignored. ``(None, None)`` when there is no
        marker at all.
    """
    path = root / PORTAL_JSON
    if not os.path.lexists(path):
        return None, None
    rel = PORTAL_JSON.as_posix()
    try:
        check_inside(root, path)
    except UnsafePathError:
        return None, f"ignoring {rel}: it is a symbolic link"
    if agents_mod.is_git_tracked(root, rel):
        return (
            None,
            f"ignoring {rel}: it is tracked by git (it must never be committed)",
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        slug, port = data["slug"], data["port"]
        if not isinstance(slug, str) or isinstance(port, bool):
            raise TypeError
        return PortalMarker(slug=slug, port=port), None
    except (OSError, UnicodeDecodeError, ValueError, TypeError, KeyError):
        return None, f"ignoring {rel}: it is not a valid portal marker"


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


__all__ = [
    "GITIGNORE_ENTRIES",
    "HttpMcp",
    "InitializeResult",
    "PORTAL_ENV",
    "PORTAL_JSON",
    "PortalMarker",
    "initialize_project",
    "read_portal_marker",
    "sync_plans_marker",
    "write_portal_marker",
]
