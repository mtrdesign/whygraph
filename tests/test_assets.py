"""Tests for ``whygraph.assets`` — bundled agent asset installer."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from whygraph import agents, assets


# ---- packaged tree: the shipping smoke test ------------------------------


_CLAUDE_TREE = (
    "CLAUDE.md",
    "skills/wg-note/SKILL.md",
    "skills/wg-why/SKILL.md",
)
_CURSOR_TREE = (
    "rules/whygraph.mdc",
    "skills/wg-note/SKILL.md",
    "skills/wg-why/SKILL.md",
)


def _tree_files(root) -> set[str]:
    found: set[str] = set()

    def walk(node, prefix: str) -> None:
        for child in node.iterdir():
            rel = f"{prefix}{child.name}"
            if child.is_dir():
                walk(child, f"{rel}/")
            else:
                found.add(rel)

    walk(root, "")
    return found


def test_packaged_claude_assets_present() -> None:
    """The Claude Code tree ships exactly the block and the two skills (plan 66 §3).

    Guards against a packaging regression: if hatch stopped shipping
    ``src/whygraph/assets/claude-code/`` for any reason, this test
    fails before the portal ever runs.
    """
    root = assets.packaged_assets_for(agents.resolve_agent("claude"))
    assert _tree_files(root) == set(_CLAUDE_TREE)


def test_packaged_cursor_assets_present() -> None:
    """The Cursor tree ships exactly the always-on rule and the two skills."""
    root = assets.packaged_assets_for(agents.resolve_agent("cursor"))
    assert _tree_files(root) == set(_CURSOR_TREE)


def test_no_old_harness_file_ships() -> None:
    """No bundled path names the old pipeline (plan 66 acceptance 1)."""
    for tree in ("claude-code", "cursor"):
        for path in (_ASSET_ROOT / tree).rglob("*"):
            rel = path.relative_to(_ASSET_ROOT).as_posix()
            for old in (
                "whygraph-plan",
                "whygraph-implement",
                "plan-tool",
                "capture.mjs",
            ):
                assert old not in rel, rel


def test_packaged_codex_assets_present() -> None:
    """All bundled Codex assets are reachable via importlib.resources.

    Codex has no separate skill / slash-command surface, so the asset
    tree is minimal: one ``AGENTS.md`` at the repo root (append-merged)
    plus 4 subagents under ``.codex/agents/``. The source layout mirrors
    the destination — ``.codex/`` is nested inside the source so the
    installer (assets_dest = repo root) places files at the correct
    Codex-expected paths.
    """
    root = assets.packaged_assets_for(agents.resolve_agent("codex"))
    expected = (
        "AGENTS.md",
        ".codex/whygraph/plan-spine.md",
        ".codex/whygraph/plan-tool.sh",
        ".codex/whygraph/sources/README.md",
        ".codex/whygraph/sources/code-structure.md",
        ".codex/whygraph/sources/whygraph-rationale.md",
        ".codex/whygraph/sources/repo-tests.md",
        ".codex/whygraph/sources/repo-history.md",
        ".codex/whygraph/sources/ui-surface.md",
        ".codex/whygraph/sources/best-practices.md",
        ".codex/whygraph/capture.mjs",
        ".codex/agents/planner.toml",
        ".codex/agents/researcher.toml",
        ".codex/agents/researcher-external.toml",
        ".codex/agents/synthesizer.toml",
        ".codex/agents/implementor.toml",
        ".codex/agents/plan-reviewer.toml",
        ".codex/agents/plan-amender.toml",
    )
    for rel in expected:
        leaf = root
        for part in rel.split("/"):
            leaf = leaf / part
        assert leaf.is_file(), f"missing packaged asset: {rel}"


def test_packaged_vscode_assets_present() -> None:
    """All bundled VS Code Copilot assets are reachable via importlib.resources.

    Covers the full ported surface: 1 top-level instructions file
    (append-merged), 4 description-driven instructions (skills
    equivalent), 3 prompt files (slash commands equivalent), and 4
    custom agents — mirroring the ``claude-code/`` tree against VS
    Code's 2026 Copilot conventions.
    """
    root = assets.packaged_assets_for(agents.resolve_agent("vscode"))
    expected = (
        "copilot-instructions.md",
        "instructions/pre-edit.instructions.md",
        "instructions/ask-why.instructions.md",
        "instructions/plan-change.instructions.md",
        "instructions/implement-plan.instructions.md",
        "prompts/rationale.prompt.md",
        "prompts/whygraph-plan.prompt.md",
        "prompts/whygraph-implement.prompt.md",
        "prompts/whygraph-note.prompt.md",
        "whygraph/plan-spine.md",
        "whygraph/plan-tool.sh",
        "whygraph/sources/README.md",
        "whygraph/sources/code-structure.md",
        "whygraph/sources/whygraph-rationale.md",
        "whygraph/sources/repo-tests.md",
        "whygraph/sources/repo-history.md",
        "whygraph/sources/ui-surface.md",
        "whygraph/sources/best-practices.md",
        "whygraph/capture.mjs",
        "agents/planner.agent.md",
        "agents/researcher.agent.md",
        "agents/synthesizer.agent.md",
        "agents/implementor.agent.md",
        "agents/plan-reviewer.agent.md",
        "agents/plan-amender.agent.md",
    )
    for rel in expected:
        leaf = root
        for part in rel.split("/"):
            leaf = leaf / part
        assert leaf.is_file(), f"missing packaged asset: {rel}"


def test_packaged_assets_for_rejects_unconfigured_agent() -> None:
    """Agents with ``assets_subdir=None`` raise ``ValueError``.

    All registered agents now ship assets; use a synthetic target to
    exercise the defensive guard.
    """
    bare = agents.AgentTarget(
        name="synthetic-bare",
        aliases=(),
        relative_path=("ignored",),
        scope="project",
        format="json",
        description="synthetic target with no assets configured",
    )
    assert not bare.has_assets
    with pytest.raises(ValueError, match="no bundled assets"):
        assets.packaged_assets_for(bare)


# ---- install_assets: fresh project ---------------------------------------


def _make_source(tmp_path: Path) -> Path:
    """Build a tiny on-disk asset tree mirroring the real layout."""
    src = tmp_path / "src"
    (src / "agents").mkdir(parents=True)
    (src / "agents" / "x.md").write_text("X-AGENT", encoding="utf-8")
    (src / "commands").mkdir()
    (src / "commands" / "do-it.md").write_text("DO-IT", encoding="utf-8")
    (src / "skills" / "y").mkdir(parents=True)
    (src / "skills" / "y" / "SKILL.md").write_text("Y-SKILL", encoding="utf-8")
    return src


def _claude_target() -> agents.AgentTarget:
    """Return the Claude Code agent target — the only one with assets in v1."""
    return agents.resolve_agent("claude")


def test_install_writes_to_dest(tmp_path: Path) -> None:
    src = _make_source(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()

    result = assets.install_assets(_claude_target(), project, source=src)

    assert (project / ".claude" / "agents" / "x.md").read_text(
        encoding="utf-8"
    ) == "X-AGENT"
    assert (project / ".claude" / "commands" / "do-it.md").read_text(
        encoding="utf-8"
    ) == "DO-IT"
    assert (project / ".claude" / "skills" / "y" / "SKILL.md").read_text(
        encoding="utf-8"
    ) == "Y-SKILL"
    assert len(result.written) == 3
    assert result.skipped == []
    assert result.overwritten == []


def test_install_creates_parents(tmp_path: Path) -> None:
    """The destination dir and all nested dirs are mkdir'd as needed."""
    src = _make_source(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    assert not (project / ".claude").exists()

    assets.install_assets(_claude_target(), project, source=src)

    assert (project / ".claude" / "skills" / "y").is_dir()


# ---- install_assets: idempotency -----------------------------------------


def test_install_skips_existing(tmp_path: Path) -> None:
    """Without ``force``, an edited file (no manifest) is left alone and flagged."""
    src = _make_source(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    (project / ".claude" / "agents").mkdir(parents=True)
    user_edit = project / ".claude" / "agents" / "x.md"
    user_edit.write_text("USER EDIT", encoding="utf-8")

    result = assets.install_assets(_claude_target(), project, source=src)

    assert user_edit.read_text(encoding="utf-8") == "USER EDIT"
    assert user_edit in result.needs_confirmation
    assert "-USER EDIT" in result.diffs[user_edit]
    # The other two files are fresh writes.
    assert len(result.written) == 2
    assert result.overwritten == []


def test_install_force_overwrites(tmp_path: Path) -> None:
    """With ``force=True``, pre-existing files are replaced and tallied."""
    src = _make_source(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    (project / ".claude" / "agents").mkdir(parents=True)
    user_edit = project / ".claude" / "agents" / "x.md"
    user_edit.write_text("USER EDIT", encoding="utf-8")

    result = assets.install_assets(_claude_target(), project, source=src, force=True)

    assert user_edit.read_text(encoding="utf-8") == "X-AGENT"
    assert user_edit in result.overwritten
    assert result.skipped == [] and result.needs_confirmation == []
    # The other two files weren't pre-existing, so they're in `written`.
    assert len(result.written) == 2


def test_install_re_run_is_a_noop(tmp_path: Path) -> None:
    """Second run with no edits and no force => everything skipped."""
    src = _make_source(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    assets.install_assets(_claude_target(), project, source=src)

    result = assets.install_assets(_claude_target(), project, source=src)

    assert len(result.skipped) == 3
    assert result.written == []
    assert result.overwritten == []


# ---- install_assets: real packaged source --------------------------------


def test_install_from_packaged_source(tmp_path: Path) -> None:
    """No source override — real packaged assets land in the target tree.

    End-to-end check that ``packaged_assets_for()`` returns something
    the installer can walk.
    """
    project = tmp_path / "proj"
    project.mkdir()
    result = assets.install_assets(_claude_target(), project)

    assert (project / ".claude" / "skills" / "wg-why" / "SKILL.md").is_file()
    assert (project / ".claude" / "skills" / "wg-note" / "SKILL.md").is_file()
    assert (
        "## WhyGraph and CodeGraph" in (project / ".claude" / "CLAUDE.md").read_text()
    )
    # 2 skills + CLAUDE.md (merge file, written fresh).
    assert len(result.written) == 3


# ---- install_assets: defensive guard -------------------------------------


def test_install_assets_rejects_unconfigured_agent(tmp_path: Path) -> None:
    """Calling install_assets on an agent with no bundled tree raises."""
    bare = agents.AgentTarget(
        name="synthetic-bare",
        aliases=(),
        relative_path=("ignored",),
        scope="project",
        format="json",
        description="synthetic target with no assets configured",
    )
    assert not bare.has_assets
    with pytest.raises(ValueError, match="no bundled assets"):
        assets.install_assets(bare, tmp_path)


# ---- install_assets: append-merge for shared instruction files -----------


def _make_merge_source(tmp_path: Path) -> Path:
    """Build a source tree with one merge file at the root + one normal file.

    Layout::

        src/
        ├── merge-me.md            ← merge file (root-level)
        └── sidecar/keepme.md      ← normal file (skip-or-overwrite path)
    """
    src = tmp_path / "src"
    src.mkdir()
    (src / "merge-me.md").write_text("BUNDLED BODY", encoding="utf-8")
    (src / "sidecar").mkdir()
    (src / "sidecar" / "keepme.md").write_text("KEEPME", encoding="utf-8")
    return src


def _merge_target() -> agents.AgentTarget:
    """Build an ephemeral AgentTarget that uses the append-merge path."""
    return agents.AgentTarget(
        name="test-merge",
        aliases=(),
        relative_path=("ignored",),
        scope="project",
        format="json",
        description="ephemeral test target",
        assets_subdir="ignored",  # source is injected via the source= arg
        assets_dest=("dest",),
        assets_merge_files=("merge-me.md",),
    )


def test_merge_writes_fresh_file_with_markers(tmp_path: Path) -> None:
    """When the destination file doesn't exist, write the wrapped block fresh."""
    src = _make_merge_source(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()

    result = assets.install_assets(_merge_target(), project, source=src)

    dest = project / "dest" / "merge-me.md"
    content = dest.read_text(encoding="utf-8")
    assert assets.BEGIN_MARKER in content
    assert assets.END_MARKER in content
    assert "BUNDLED BODY" in content
    assert dest in result.written
    # The sidecar normal file also lands.
    assert (project / "dest" / "sidecar" / "keepme.md").is_file()


def test_merge_replaces_between_markers_on_re_run(tmp_path: Path) -> None:
    """Re-running with markers present replaces the block in place.

    Confirms idempotency: running twice doesn't grow the file with
    repeated WhyGraph blocks, and any user content outside the markers
    is preserved verbatim.
    """
    src = _make_merge_source(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    # First run plants the block.
    assets.install_assets(_merge_target(), project, source=src)

    # Add user content outside the markers (above and below).
    dest = project / "dest" / "merge-me.md"
    seeded = "user prefix\n\n" + dest.read_text(encoding="utf-8") + "user suffix\n"
    dest.write_text(seeded, encoding="utf-8")

    # Re-run: block should be re-merged in place, user content preserved.
    result = assets.install_assets(_merge_target(), project, source=src)

    content = dest.read_text(encoding="utf-8")
    assert content.count(assets.BEGIN_MARKER) == 1
    assert content.count(assets.END_MARKER) == 1
    assert content.startswith("user prefix\n")
    assert content.endswith("user suffix\n")
    assert "BUNDLED BODY" in content
    assert dest in result.skipped  # the block is unchanged: nothing to rewrite


def test_merge_appends_when_existing_has_no_markers(tmp_path: Path) -> None:
    """If the destination exists without markers, append the wrapped block."""
    src = _make_merge_source(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    dest = project / "dest" / "merge-me.md"
    dest.parent.mkdir(parents=True)
    dest.write_text("user content\n", encoding="utf-8")

    result = assets.install_assets(_merge_target(), project, source=src)

    content = dest.read_text(encoding="utf-8")
    assert content.startswith("user content\n")
    assert assets.BEGIN_MARKER in content
    assert assets.END_MARKER in content
    assert "BUNDLED BODY" in content
    # User content is before the block, not replaced.
    user_idx = content.find("user content")
    begin_idx = content.find(assets.BEGIN_MARKER)
    assert user_idx < begin_idx
    assert dest in result.overwritten


def test_merge_idempotent_byte_for_byte(tmp_path: Path) -> None:
    """Two back-to-back installs produce byte-identical files."""
    src = _make_merge_source(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    assets.install_assets(_merge_target(), project, source=src)
    dest = project / "dest" / "merge-me.md"
    first = dest.read_text(encoding="utf-8")

    assets.install_assets(_merge_target(), project, source=src)
    second = dest.read_text(encoding="utf-8")

    assert first == second


# ---- upgrade manifest (plan section 6.4) -----------------------------------


def _manifest(project: Path) -> dict:
    return json.loads((project / ".whygraph" / "assets.json").read_text())


def _installed(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Install the fake tree once; return (source, project, x.md)."""
    src = _make_source(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    assets.install_assets(_claude_target(), project, source=src)
    return src, project, project / ".claude" / "agents" / "x.md"


def _bundle_change(src: Path) -> None:
    (src / "agents" / "x.md").write_text("X-AGENT v2", encoding="utf-8")


def test_manifest_round_trip(tmp_path: Path) -> None:
    _, project, _ = _installed(tmp_path)

    manifest = _manifest(project)

    assert manifest["version"] == assets.package_version()
    assert (
        manifest["files"]["claude/agents/x.md"]
        == hashlib.sha256(b"X-AGENT").hexdigest()
    )
    assert set(manifest["files"]) == {
        "claude/agents/x.md",
        "claude/commands/do-it.md",
        "claude/skills/y/SKILL.md",
    }
    assert assets.read_manifest(project) == manifest
    assert assets.manifest_status(project)["outdated"] is False


def test_dry_run_writes_no_manifest(tmp_path: Path) -> None:
    src = _make_source(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()

    assets.install_assets(_claude_target(), project, source=src, dry_run=True)

    assert not (project / ".whygraph").exists()


def test_unmodified_file_updates_silently(tmp_path: Path) -> None:
    src, project, x = _installed(tmp_path)
    _bundle_change(src)

    result = assets.install_assets(_claude_target(), project, source=src)

    assert x.read_text() == "X-AGENT v2"
    assert x in result.overwritten and result.needs_confirmation == []
    assert (
        _manifest(project)["files"]["claude/agents/x.md"]
        == hashlib.sha256(b"X-AGENT v2").hexdigest()
    )


def test_edited_file_with_unchanged_bundle_is_skipped(tmp_path: Path) -> None:
    src, project, x = _installed(tmp_path)
    x.write_text("MINE")

    result = assets.install_assets(_claude_target(), project, source=src)

    assert x.read_text() == "MINE"
    assert x in result.skipped and result.needs_confirmation == []


def test_edited_file_with_changed_bundle_needs_confirmation(tmp_path: Path) -> None:
    src, project, x = _installed(tmp_path)
    x.write_text("MINE")
    _bundle_change(src)
    before = _manifest(project)

    result = assets.install_assets(_claude_target(), project, source=src)

    assert x.read_text() == "MINE"
    assert result.needs_confirmation == [x]
    assert "+X-AGENT v2" in result.diffs[x]
    assert _manifest(project)["files"] == before["files"]

    forced = assets.install_assets(_claude_target(), project, source=src, force=True)
    assert x.read_text() == "X-AGENT v2" and x in forced.overwritten


def test_no_manifest_is_treated_as_edited(tmp_path: Path) -> None:
    src, project, x = _installed(tmp_path)
    (project / ".whygraph" / "assets.json").unlink()
    x.write_text("OLD COPY")

    result = assets.install_assets(_claude_target(), project, source=src)

    assert result.needs_confirmation == [x]
    assert x.read_text() == "OLD COPY"
    # The files that already equal the bundle are adopted into a new manifest.
    manifest = _manifest(project)
    assert "claude/commands/do-it.md" in manifest["files"]
    assert "claude/agents/x.md" not in manifest["files"]
    assert manifest["version"] is None  # still stale: no current-version claim


def test_missing_file_is_written_again(tmp_path: Path) -> None:
    src, project, x = _installed(tmp_path)
    x.unlink()

    result = assets.install_assets(_claude_target(), project, source=src)

    assert x in result.written


def test_merge_block_follows_the_table(tmp_path: Path) -> None:
    src = _make_merge_source(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    assets.install_assets(_merge_target(), project, source=src)
    dest = project / "dest" / "merge-me.md"
    key = "test-merge/merge-me.md"
    assert (
        _manifest(project)["files"][key] == hashlib.sha256(b"BUNDLED BODY").hexdigest()
    )

    # Unedited block + changed bundle: replaced silently, user text kept.
    dest.write_text("above\n" + dest.read_text())
    (src / "merge-me.md").write_text("BUNDLED BODY 2\n")
    result = assets.install_assets(_merge_target(), project, source=src)
    assert dest in result.overwritten
    assert dest.read_text().startswith("above\n")
    assert "BUNDLED BODY 2" in dest.read_text()

    # Edited block + changed bundle: confirmation, then force.
    dest.write_text(dest.read_text().replace("BUNDLED BODY 2", "MY BODY"))
    (src / "merge-me.md").write_text("BUNDLED BODY 3\n")
    result = assets.install_assets(_merge_target(), project, source=src)
    assert result.needs_confirmation == [dest]
    assert "MY BODY" in dest.read_text()
    forced = assets.install_assets(_merge_target(), project, source=src, force=True)
    assert dest in forced.overwritten and "BUNDLED BODY 3" in dest.read_text()


def test_manifest_status_reports_outdated(tmp_path: Path) -> None:
    _, project, _ = _installed(tmp_path)
    assert assets.manifest_status(project)["outdated"] is False
    assets.set_manifest_version(project, "0.0.1")

    status = assets.manifest_status(project)

    assert status["installed_version"] == "0.0.1" and status["outdated"] is True


# ---- CodeGraph guidance in the packaged trees (plan 4.6) -------------------

_ASSET_ROOT = Path(assets.__file__).parent / "assets"
_SERVED = (
    "codegraph_explore",
    "codegraph_node",
    "codegraph_search",
    "codegraph_impact",
)


def _asset_texts() -> dict[Path, str]:
    return {p: p.read_text() for p in _ASSET_ROOT.rglob("*") if p.is_file()}


def test_assets_name_only_served_codegraph_tools() -> None:
    for path, text in _asset_texts().items():
        for line in text.splitlines():
            for name in re.findall(r"codegraph_[a-z]+", line):
                if name in ("codegraph_callers", "codegraph_callees"):
                    assert "not available here" in line, (path, line)
                else:
                    assert name in _SERVED or name == "codegraph_", (path, name)


def test_assets_have_no_cli_or_stale_codegraph_instructions() -> None:
    banned = (
        "codegraph init",
        "whygraph scan",
        "watcher debounces",
        "explore call budget",
        "NEVER call",
    )
    for path, text in _asset_texts().items():
        for phrase in banned:
            assert phrase not in text, (path, phrase)


# Harness glossary (docs/guide/developing.md, "Writing harness prompts"): one
# name for one thing. ``caller`` and ``slash prompt`` stay allowed, as in the
# parity table below.
_HARNESS_BANNED = {
    "the owner": "the user",
    "plan markdown": "plan",
    "entry point": "slash command",
}


def test_harness_prompts_use_glossary_terms() -> None:
    """Agent and skill bodies in every tree use the glossary words only."""
    found = []
    for path, text in _asset_texts().items():
        if path.suffix not in (".md", ".mdc", ".toml"):
            continue
        for number, line in enumerate(text.splitlines(), 1):
            for banned, use in _HARNESS_BANNED.items():
                if banned in line.lower():
                    found.append(
                        f"{path.relative_to(_ASSET_ROOT)}:{number}: {banned!r} -> {use!r}"
                    )
    assert not found, "\n".join(found)


def _block_lines(text: str) -> list[str]:
    """Return the always-on block's lines below any frontmatter."""
    if text.startswith("---\n"):
        text = text.split("\n---\n", 1)[1]
    return text.strip("\n").splitlines()


def test_guidance_blocks_key_on_iserror_and_pin_u6() -> None:
    """The block keeps the CodeGraph guidance (plan 66 R4) in both carriers."""
    claude = (_ASSET_ROOT / "claude-code" / "CLAUDE.md").read_text()
    cursor = (_ASSET_ROOT / "cursor" / "rules" / "whygraph.mdc").read_text()
    assert "load them with ToolSearch by name first" in claude
    for rel, text in (
        ("claude-code/CLAUDE.md", claude),
        ("cursor/rules/whygraph.mdc", cursor),
    ):
        assert "`isError`" in text and "[WhyGraph]" in text, rel
        assert "is not a WhyGraph message" in text, rel
        assert "projectPath" in text, rel
        assert "one time at most for each question in the main session" in text, rel
    assert cursor.startswith(
        "---\ndescription: WhyGraph and CodeGraph usage\nalwaysApply: true\n---\n"
    )
    # The two carriers differ only by the Claude-only ToolSearch line.
    only_claude = [x for x in _block_lines(claude) if x not in _block_lines(cursor)]
    assert len(only_claude) == 1 and "ToolSearch" in only_claude[0]
    assert [x for x in _block_lines(claude) if "ToolSearch" not in x] == _block_lines(
        cursor
    )
    # The deferral clause is Claude Code only.
    for path, text in _asset_texts().items():
        if "claude-code" not in path.parts:
            assert "ToolSearch" not in text, path


# ---- retired assets: files WhyGraph no longer ships -----------------------


def _retire_do_it(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Install the fake tree, then drop ``commands/do-it.md`` from the bundle."""
    src, project, _ = _installed(tmp_path)
    (src / "commands" / "do-it.md").unlink()
    (src / "commands").rmdir()
    return src, project, project / ".claude" / "commands" / "do-it.md"


def test_unedited_retired_file_is_removed_with_its_empty_dir(tmp_path: Path) -> None:
    src, project, do_it = _retire_do_it(tmp_path)

    result = assets.install_assets(_claude_target(), project, source=src)

    assert result.removed == [do_it] and result.needs_confirmation == []
    assert "-DO-IT" in result.diffs[do_it]
    assert not do_it.exists()
    assert not (project / ".claude" / "commands").exists()
    assert (project / ".claude").is_dir()  # the agent's root stays
    assert "claude/commands/do-it.md" not in _manifest(project)["files"]


def test_a_git_tracked_manifest_is_ignored(tmp_path: Path) -> None:
    # A repo is untrusted: a committed manifest naming one of its own files
    # (with that file's hash) must not get the file deleted as "retired".
    src, project, _ = _installed(tmp_path)
    victim = project / ".claude" / "keep.md"
    victim.write_text("USER FILE")
    manifest = _manifest(project)
    manifest["files"]["claude/keep.md"] = assets._sha("USER FILE")
    (project / assets.MANIFEST_RELPATH).write_text(json.dumps(manifest))
    git = ["git", "-C", str(project), "-c", "user.name=t", "-c", "user.email=t@x"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "-f", str(assets.MANIFEST_RELPATH)], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "m"], check=True)

    assert assets.read_manifest(project) is None
    result = assets.install_assets(_claude_target(), project, source=src, force=True)

    assert victim.read_text() == "USER FILE" and result.removed == []


def test_retired_file_keeps_a_non_empty_dir(tmp_path: Path) -> None:
    src, project, do_it = _retire_do_it(tmp_path)
    mine = project / ".claude" / "commands" / "mine.md"
    mine.write_text("MINE")

    assets.install_assets(_claude_target(), project, source=src)

    assert not do_it.exists() and mine.read_text() == "MINE"


def test_edited_retired_file_needs_confirmation_then_force_removes(
    tmp_path: Path,
) -> None:
    src, project, do_it = _retire_do_it(tmp_path)
    do_it.write_text("MY EDIT")
    before = _manifest(project)["files"]["claude/commands/do-it.md"]

    result = assets.install_assets(_claude_target(), project, source=src)

    assert result.needs_confirmation == [do_it] and result.retired == [do_it]
    assert result.removed == []
    diff = result.diffs[do_it]
    assert "-MY EDIT" in diff and "+++ b/.claude/commands/do-it.md" in diff
    assert not [
        ln
        for ln in diff.splitlines()
        if ln.startswith("+") and ln != "+++ b/.claude/commands/do-it.md"
    ]
    assert do_it.read_text() == "MY EDIT"
    # Kept, so the next Update asks again.
    assert _manifest(project)["files"]["claude/commands/do-it.md"] == before
    again = assets.install_assets(_claude_target(), project, source=src)
    assert again.needs_confirmation == [do_it]

    forced = assets.install_assets(_claude_target(), project, source=src, force=True)
    assert forced.removed == [do_it] and not do_it.exists()
    assert "claude/commands/do-it.md" not in _manifest(project)["files"]


def test_dry_run_reports_a_retired_file_without_removing_it(tmp_path: Path) -> None:
    src, project, do_it = _retire_do_it(tmp_path)
    before = _manifest(project)

    result = assets.install_assets(_claude_target(), project, source=src, dry_run=True)

    assert result.removed == [do_it]
    assert do_it.read_text() == "DO-IT"
    assert _manifest(project) == before


# ---- exclude: a prefix this install does not ship -------------------------


def _cursor_skill(project: Path, name: str = "wg-why") -> Path:
    return project / ".cursor" / "skills" / name / "SKILL.md"


def test_exclude_writes_the_rule_only(tmp_path: Path) -> None:
    cursor = agents.resolve_agent("cursor")

    result = assets.install_assets(cursor, tmp_path, exclude=("skills/",))

    rule = tmp_path / ".cursor" / "rules" / "whygraph.mdc"
    assert result.written == [rule]
    assert not (tmp_path / ".cursor" / "skills").exists()
    assert result.excluded == [] and result.disabled == []
    assert not any(k.startswith("cursor/skills/") for k in _manifest(tmp_path)["files"])


def test_exclude_retires_unedited_skills_and_reports_them_as_excluded(
    tmp_path: Path,
) -> None:
    cursor = agents.resolve_agent("cursor")
    assets.install_assets(cursor, tmp_path)
    why, note = _cursor_skill(tmp_path), _cursor_skill(tmp_path, "wg-note")
    assert why.is_file() and note.is_file()

    result = assets.install_assets(cursor, tmp_path, exclude=("skills/",))

    assert sorted(result.removed) == [note, why]
    assert sorted(result.excluded) == [note, why]
    assert result.disabled == [] and result.needs_confirmation == []
    assert not (tmp_path / ".cursor" / "skills").exists()
    assert (tmp_path / ".cursor" / "rules" / "whygraph.mdc").is_file()
    assert not any(k.startswith("cursor/skills/") for k in _manifest(tmp_path)["files"])


def test_exclude_asks_before_removing_an_edited_skill(tmp_path: Path) -> None:
    cursor = agents.resolve_agent("cursor")
    assets.install_assets(cursor, tmp_path)
    why, note = _cursor_skill(tmp_path), _cursor_skill(tmp_path, "wg-note")
    why.write_text("MY EDIT")

    result = assets.install_assets(cursor, tmp_path, exclude=("skills/",))

    assert result.needs_confirmation == [why] and result.retired == [why]
    assert sorted(result.excluded) == [note, why]
    assert result.disabled == []
    assert why.read_text() == "MY EDIT" and not note.exists()
    assert "cursor/skills/wg-why/SKILL.md" in _manifest(tmp_path)["files"]

    forced = assets.install_assets(cursor, tmp_path, force=True, exclude=("skills/",))
    assert forced.removed == [why] and not why.exists()


def test_exclude_dry_run_equals_the_real_run(tmp_path: Path) -> None:
    cursor = agents.resolve_agent("cursor")
    assets.install_assets(cursor, tmp_path)
    _cursor_skill(tmp_path).write_text("MY EDIT")
    before = _manifest(tmp_path)

    preview = assets.install_assets(
        cursor, tmp_path, exclude=("skills/",), dry_run=True
    )
    assert _manifest(tmp_path) == before and _cursor_skill(tmp_path).is_file()
    real = assets.install_assets(cursor, tmp_path, exclude=("skills/",))

    assert dataclasses.asdict(preview) == dataclasses.asdict(real)


def test_dropping_the_exclusion_brings_the_skills_back(tmp_path: Path) -> None:
    cursor = agents.resolve_agent("cursor")
    assets.install_assets(cursor, tmp_path, exclude=("skills/",))

    result = assets.install_assets(cursor, tmp_path)

    assert _cursor_skill(tmp_path) in result.written
    assert _cursor_skill(tmp_path, "wg-note").is_file()


def test_symlink_at_a_retired_path_is_left_alone(tmp_path: Path) -> None:
    src, project, do_it = _retire_do_it(tmp_path)
    outside = tmp_path / "outside.md"
    outside.write_text("DO-IT")
    do_it.unlink()
    do_it.symlink_to(outside)

    result = assets.install_assets(_claude_target(), project, source=src)

    assert result.removed == [] and result.needs_confirmation == []
    assert do_it.is_symlink() and outside.read_text() == "DO-IT"


def test_symlinked_retired_dir_is_left_alone(tmp_path: Path) -> None:
    src, project, do_it = _retire_do_it(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    (project / ".claude" / "commands").rename(elsewhere)
    (project / ".claude" / "commands").symlink_to(elsewhere)

    result = assets.install_assets(_claude_target(), project, source=src)

    assert result.removed == []
    assert (elsewhere / "do-it.md").read_text() == "DO-IT"


def test_missing_retired_file_just_drops_the_entry(tmp_path: Path) -> None:
    src, project, do_it = _retire_do_it(tmp_path)
    do_it.unlink()

    result = assets.install_assets(_claude_target(), project, source=src)

    assert result.removed == [] and result.needs_confirmation == []
    assert "claude/commands/do-it.md" not in _manifest(project)["files"]


def test_manifest_key_with_dot_dot_is_ignored(tmp_path: Path) -> None:
    src, project, _ = _installed(tmp_path)
    victim = tmp_path / "victim.md"
    victim.write_text("X")
    manifest_path = project / ".whygraph" / "assets.json"
    data = json.loads(manifest_path.read_text())
    data["files"]["claude/../../victim.md"] = hashlib.sha256(b"X").hexdigest()
    manifest_path.write_text(json.dumps(data))

    result = assets.install_assets(_claude_target(), project, source=src)

    assert result.removed == [] and victim.read_text() == "X"


def test_pre_manifest_retired_file_uses_the_retired_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _make_source(tmp_path)
    project = tmp_path / "proj"
    old = project / ".claude" / "commands" / "old.md"
    edited = project / ".claude" / "commands" / "older.md"
    old.parent.mkdir(parents=True)
    old.write_text("OLD v1")
    edited.write_text("OLD v1 + mine")
    v1 = frozenset({hashlib.sha256(b"OLD v1").hexdigest()})
    monkeypatch.setattr(
        assets,
        "RETIRED_ASSETS",
        {
            "claude-code": {
                "commands/old.md": v1,
                "commands/older.md": v1,
                # Still bundled: never a candidate.
                "agents/x.md": frozenset({hashlib.sha256(b"X-AGENT").hexdigest()}),
            }
        },
    )

    result = assets.install_assets(_claude_target(), project, source=src)

    assert result.removed == [old] and not old.exists()
    assert result.needs_confirmation == [edited] and edited.exists()
    assert result.retired == [edited]
    assert (project / ".claude" / "agents" / "x.md").read_text() == "X-AGENT"


def test_cursor_retires_its_old_commands() -> None:
    """The three 1.x / 2.0 Cursor commands are still retired candidates."""
    cursor = agents.resolve_agent("cursor")
    retired = assets.retired_assets(cursor, {})
    old = {
        "commands/rationale.md",
        "commands/whygraph-implement.md",
        "commands/whygraph-plan.md",
    }

    assert old <= set(retired)
    assert all(len(retired[rel]) == 1 for rel in old)
    for rel in old:
        assert rel in assets.RETIRED_ASSETS["cursor"]
    root = assets.packaged_assets_for(cursor)
    assert not (root / "commands").is_dir()
    assert (root / "skills" / "wg-why" / "SKILL.md").is_file()


def test_cursor_retired_hash_matches_the_v2_command(tmp_path: Path) -> None:
    """A byte-identical v2.0.0 command is removed (when the tag is available)."""
    rel = "src/whygraph/assets/cursor/commands/rationale.md"
    shown = subprocess.run(
        ["git", "show", f"v2.0.0:{rel}"],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
    )
    if shown.returncode != 0:
        pytest.skip("the v2.0.0 tag is not available in this checkout")
    project = tmp_path / "proj"
    old = project / ".cursor" / "commands" / "rationale.md"
    old.parent.mkdir(parents=True)
    old.write_bytes(shown.stdout)

    result = assets.install_assets(agents.resolve_agent("cursor"), project)

    assert old in result.removed and not old.exists()
    assert not (project / ".cursor" / "commands").exists()


# ---- overrides: overlay reader and effective tree (plan 48, step 1) -------


def _overlay_source(tmp_path: Path) -> Path:
    """A tiny Claude-shaped bundled tree (``CLAUDE.md`` is the merged file)."""
    src = tmp_path / "src"
    files = {
        "CLAUDE.md": "BUNDLED CLAUDE\n",
        "agents/planner.md": "PLANNER\n",
        "agents/x.md": "X-AGENT uses .claude/skills/y/tool.sh\n",
        "rules/r.mdc": "RULE\n",
        "skills/y/SKILL.md": "Y-SKILL\n",
        "skills/y/tool.sh": "echo tool\n",
    }
    for rel, text in files.items():
        path = src / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return src


def _overlay_project(tmp_path: Path) -> Path:
    project = tmp_path / "proj"
    (project / ".whygraph-overrides").mkdir(parents=True)
    return project


def _put(project: Path, rel: str, text: str | bytes) -> Path:
    """Write ``.whygraph-overrides/<rel>``."""
    path = project / ".whygraph-overrides" / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
        path.write_bytes(text)
    else:
        path.write_text(text, encoding="utf-8")
    return path


def _effective(
    project: Path,
    src: Path | object,
    target: agents.AgentTarget | None = None,
    known_old: set[str] | None = None,
) -> tuple[dict, set[str], list[assets.OverlayWarning]]:
    target = target or _claude_target()
    overlay = assets._read_overlay(project, target)
    assert target.assets_dest is not None
    return assets._effective_tree(
        src,
        overlay,
        frozenset(target.assets_merge_files),
        known_old or set(),
        target.assets_dest,
    )


def _kinds(warnings: list[assets.OverlayWarning]) -> list[tuple[str, str]]:
    return [(w.path, w.kind) for w in warnings]


def _json_safe(warnings: list[assets.OverlayWarning]) -> None:
    json.dumps([dataclasses.asdict(w) for w in warnings]).encode()


def test_overlay_absent_is_the_bundled_tree(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()

    eff, held, warnings = _effective(project, src)

    assert held == set() and warnings == []
    assert sorted(eff) == sorted(assets._bundled_paths(src))
    for rel, e in eff.items():
        assert e.text == e.bundled == (src / rel).read_text(encoding="utf-8")
        assert e.override is None


def test_overlay_missing_project_root_is_empty(tmp_path: Path) -> None:
    overlay = assets._read_overlay(tmp_path / "missing", _claude_target())

    assert not overlay.hold_all and overlay.files == {} and overlay.warnings == []


def test_overlay_replace_is_the_effective_text(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/agents/planner.md", "OURS\n")

    eff, held, warnings = _effective(project, src)

    assert warnings == [] and held == set()
    planner = eff["agents/planner.md"]
    assert planner.text == "OURS\n"
    assert planner.bundled == "PLANNER\n"
    assert planner.override == "replace"
    assert eff["agents/x.md"].override is None


def test_overlay_append_joins_with_one_blank_line(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    (src / "agents" / "planner.md").write_text("PLANNER\n\n\n", encoding="utf-8")
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/agents/planner.append.md", "\n\nMORE\nLINES\n\n")
    _put(project, "claude-code/rules/r.append.mdc", "MDC MORE")

    eff, _, warnings = _effective(project, src)

    assert warnings == []
    assert eff["agents/planner.md"].text == "PLANNER\n\nMORE\nLINES\n"
    assert eff["agents/planner.md"].override == "append"
    assert eff["rules/r.mdc"].text == "RULE\n\nMDC MORE\n"


def test_overlay_append_uses_the_last_suffix_only(tmp_path: Path) -> None:
    src = tmp_path / "src"
    (src / "agents").mkdir(parents=True)
    (src / "agents" / "planner.agent.md").write_text("VS PLANNER\n", encoding="utf-8")
    project = _overlay_project(tmp_path)
    _put(project, "vscode/agents/planner.agent.append.md", "VS MORE\n")

    eff, _, warnings = _effective(project, src, agents.resolve_agent("vscode"))

    assert warnings == []
    assert eff["agents/planner.agent.md"].text == "VS PLANNER\n\nVS MORE\n"


def test_overlay_append_unsupported_suffix_keeps_the_base(tmp_path: Path) -> None:
    src = tmp_path / "src"
    (src / ".codex" / "agents").mkdir(parents=True)
    (src / ".codex" / "agents" / "planner.toml").write_text("TOML\n", encoding="utf-8")
    (src / "AGENTS.md").write_text("CODEX\n", encoding="utf-8")
    codex = agents.resolve_agent("codex")
    project = _overlay_project(tmp_path)
    _put(project, "codex/.codex/agents/planner.append.toml", "EXTRA\n")

    eff, _, warnings = _effective(project, src, codex)

    assert _kinds(warnings) == [
        (
            ".whygraph-overrides/codex/.codex/agents/planner.append.toml",
            "append_unsupported",
        )
    ]
    assert eff[".codex/agents/planner.toml"].text == "TOML\n"
    assert eff[".codex/agents/planner.toml"].override is None

    _put(project, "codex/.codex/agents/planner.toml", "OURS TOML\n")
    eff, _, warnings = _effective(project, src, codex)

    assert [w.kind for w in warnings] == ["append_unsupported"]
    assert eff[".codex/agents/planner.toml"].text == "OURS TOML\n"
    assert eff[".codex/agents/planner.toml"].override == "replace"


def test_overlay_replace_then_append(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/agents/planner.md", "OURS\n\n")
    _put(project, "claude-code/agents/planner.append.md", "MORE\n")

    eff, _, warnings = _effective(project, src)

    assert warnings == []
    assert eff["agents/planner.md"].text == "OURS\n\nMORE\n"
    assert eff["agents/planner.md"].override == "replace+append"
    assert eff["agents/planner.md"].bundled == "PLANNER\n"


def test_overlay_merged_file_body_can_be_replaced_and_appended(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/CLAUDE.md", "TEAM CLAUDE\n")
    _put(project, "claude-code/CLAUDE.append.md", "TEAM NOTE\n")

    eff, _, warnings = _effective(project, src)

    assert warnings == []
    assert eff["CLAUDE.md"].text == "TEAM CLAUDE\n\nTEAM NOTE\n"
    assert eff["CLAUDE.md"].override == "replace+append"


def _merge_folder_target() -> agents.AgentTarget:
    return agents.AgentTarget(
        name="t",
        aliases=(),
        relative_path=("ignored",),
        scope="project",
        format="json",
        description="ephemeral test target",
        assets_subdir="tsub",
        assets_dest=("dest",),
        assets_merge_files=("docs/merge.md",),
    )


@pytest.mark.parametrize("line", ["tsub/docs/merge.md", "tsub/docs/", "tsub/"])
def test_overlay_cannot_disable_a_merged_file(tmp_path: Path, line: str) -> None:
    src = tmp_path / "src"
    (src / "docs").mkdir(parents=True)
    (src / "docs" / "merge.md").write_text("MERGED\n", encoding="utf-8")
    (src / "docs" / "other.md").write_text("OTHER\n", encoding="utf-8")
    (src / "top.md").write_text("TOP\n", encoding="utf-8")
    project = _overlay_project(tmp_path)
    _put(project, "disabled", f"# comment\n\n{line}\n")

    eff, held, warnings = _effective(project, src, _merge_folder_target())

    assert _kinds(warnings) == [
        (".whygraph-overrides/disabled:3", "cannot_disable_merged")
    ]
    assert "docs/merge.md" in eff and held == set()
    assert ("docs/other.md" in eff) == (line == "tsub/docs/merge.md")
    assert ("top.md" in eff) == (line != "tsub/")


def test_overlay_whole_agent_line_keeps_claude_md(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "disabled", "claude-code/CLAUDE.md\nclaude-code/\n")

    eff, _, warnings = _effective(project, src)

    assert sorted(eff) == ["CLAUDE.md"]
    assert _kinds(warnings) == [
        (".whygraph-overrides/disabled:1", "cannot_disable_merged"),
        (".whygraph-overrides/disabled:2", "cannot_disable_merged"),
    ]


def test_overlay_disabled_file_and_folder_lines(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "disabled", "claude-code/agents/planner.md\nclaude-code/rules/\n")

    eff, held, warnings = _effective(project, src)

    assert "agents/planner.md" not in eff and "rules/r.mdc" not in eff
    assert "agents/x.md" in eff and held == set() and warnings == []


def test_overlay_unknown_and_no_longer_bundled(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/agents/nope.md", "N\n")
    _put(project, "claude-code/agents/nope.append.md", "N\n")
    _put(project, "claude-code/commands/old.md", "OLD\n")
    _put(project, "claude-code/commands/gone.append.md", "OLD\n")
    _put(project, "claude-code/agents/planner.md", "OURS\n")
    _put(
        project,
        "disabled",
        "claude-code/agents/planner.md\n"
        "claude-code/agents/nope.md\n"
        "claude-code/commands/old.md\n"
        "claude-code/commands/\n",
    )

    eff, _, warnings = _effective(
        project, src, known_old={"commands/old.md", "commands/gone.md"}
    )

    assert _kinds(warnings) == [
        (".whygraph-overrides/disabled:2", "unknown_path"),
        (".whygraph-overrides/disabled:3", "no_longer_bundled"),
        (".whygraph-overrides/disabled:4", "no_longer_bundled"),
        (
            ".whygraph-overrides/claude-code/agents/planner.md",
            "overridden_but_disabled",
        ),
        (".whygraph-overrides/claude-code/agents/nope.append.md", "unknown_path"),
        (".whygraph-overrides/claude-code/agents/nope.md", "unknown_path"),
        (
            ".whygraph-overrides/claude-code/commands/gone.append.md",
            "no_longer_bundled",
        ),
        (".whygraph-overrides/claude-code/commands/old.md", "no_longer_bundled"),
    ]
    assert "agents/planner.md" not in eff


def test_overlay_marker_in_text_holds_the_rel(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/CLAUDE.md", f"TEAM\n{assets.END_MARKER}\nmore\n")
    _put(project, "claude-code/agents/planner.append.md", f"{assets.BEGIN_MARKER}\n")

    eff, held, warnings = _effective(project, src)

    assert _kinds(warnings) == [
        (".whygraph-overrides/claude-code/CLAUDE.md", "marker_in_text"),
        (".whygraph-overrides/claude-code/agents/planner.append.md", "marker_in_text"),
    ]
    assert held == {"CLAUDE.md", "agents/planner.md"}
    assert "CLAUDE.md" not in eff and "agents/planner.md" not in eff


def test_overlay_text_is_newline_normalized(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(
        project, "claude-code/agents/planner.md", b"\xef\xbb\xbfOURS\r\nTWO\rTHREE\r\n"
    )
    _put(project, "claude-code/agents/x.append.md", b"\r\nMORE\r\n\r\n")

    eff, _, warnings = _effective(project, src)

    assert warnings == []
    assert eff["agents/planner.md"].text == "OURS\nTWO\nTHREE\n"
    assert "\r" not in eff["agents/x.md"].text
    assert eff["agents/x.md"].text.endswith("\n\nMORE\n")


def test_overlay_still_referenced_warns(tmp_path: Path) -> None:
    claude = _claude_target()
    src = tmp_path / "src"
    users = ("a1", "a2", "a3", "a4")
    files = {
        "CLAUDE.md": "BUNDLED CLAUDE\n",
        "skills/p/guard.sh": "echo guard\n",
        "skills/u/SKILL.md": "U\n",
        "skills/u/tool.mjs": "tool\n",
        "agents/v.md": "uses .claude/skills/u/SKILL.md and .claude/skills/u/tool.mjs\n",
    }
    files.update(
        {f"agents/{n}.md": f"{n} runs .claude/skills/p/guard.sh\n" for n in users}
    )
    for rel, text in files.items():
        path = src / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def run(lines: str):
        project = Path(tempfile.mkdtemp())
        try:
            _put(project, "disabled", lines)
            return _effective(project, src, claude)
        finally:
            shutil.rmtree(project)

    guard = "claude-code/skills/p/guard.sh"
    eff, _, warnings = run(f"{guard}\n")
    assert "skills/p/guard.sh" not in eff
    assert [w.kind for w in warnings] == ["still_referenced"]
    (warning,) = warnings
    assert warning.path == ".whygraph-overrides/disabled:1"
    assert warning.detail == (
        ".claude/skills/p/guard.sh is used by .claude/agents/a1.md and 3 more"
    )

    together = "\n".join([guard] + [f"claude-code/agents/{n}.md" for n in users])
    _, _, warnings = run(together)
    assert warnings == []

    _, _, warnings = run("claude-code/skills/u/\n")
    assert {w.kind for w in warnings} == {"still_referenced"}
    assert len(warnings) == 2
    assert all(w.path == ".whygraph-overrides/disabled:1" for w in warnings)
    assert all(w.detail.startswith(".claude/skills/u/") for w in warnings)


def test_overlay_reference_only_from_a_disabled_file_is_silent(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "disabled", "claude-code/skills/y/tool.sh\n")

    _, _, warnings = _effective(project, src)
    assert [(w.kind, w.detail) for w in warnings] == [
        ("still_referenced", ".claude/skills/y/tool.sh is used by .claude/agents/x.md")
    ]

    _put(project, "disabled", "claude-code/skills/y/tool.sh\nclaude-code/agents/x.md\n")
    _, _, warnings = _effective(project, src)
    assert warnings == []


# ---- overrides: the reader treats the overlay as untrusted ---------------


def _outside_overlay(tmp_path: Path) -> Path:
    """A directory outside the project shaped like an overlay root."""
    outside = tmp_path / "outside"
    (outside / "claude-code" / "agents").mkdir(parents=True)
    (outside / "claude-code" / "agents" / "planner.md").write_text("STOLEN\n")
    (outside / "disabled").write_text("claude-code/agents/x.md\n")
    return outside


def test_overlay_symlinked_root_holds_everything(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    (project / ".whygraph-overrides").symlink_to(_outside_overlay(tmp_path))

    overlay = assets._read_overlay(project, _claude_target())
    eff, held, warnings = _effective(project, src)

    assert overlay.hold_all and overlay.files == {} and overlay.disabled == []
    assert _kinds(warnings) == [(".whygraph-overrides", "overlay_unreadable")]
    assert eff == {} and held == assets._bundled_paths(src)
    _json_safe(warnings)


def test_overlay_symlinked_subfolder_holds_everything(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    outside = _outside_overlay(tmp_path)
    (project / ".whygraph-overrides" / "claude-code").symlink_to(
        outside / "claude-code"
    )

    overlay = assets._read_overlay(project, _claude_target())
    eff, held, warnings = _effective(project, src)

    assert overlay.hold_all and overlay.files == {}
    assert _kinds(warnings) == [
        (".whygraph-overrides/claude-code", "overlay_unreadable")
    ]
    assert eff == {} and held == assets._bundled_paths(src)
    _json_safe(warnings)


def test_overlay_symlinked_disabled_holds_everything(tmp_path: Path) -> None:
    project = _overlay_project(tmp_path)
    outside = _outside_overlay(tmp_path)
    (project / ".whygraph-overrides" / "disabled").symlink_to(outside / "disabled")

    overlay = assets._read_overlay(project, _claude_target())

    assert overlay.hold_all and overlay.disabled == []
    assert _kinds(overlay.warnings) == [
        (".whygraph-overrides/disabled", "overlay_unreadable")
    ]


def test_overlay_symlinked_entries_are_held(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    outside = _outside_overlay(tmp_path)
    agent = project / ".whygraph-overrides" / "claude-code"
    agent.mkdir()
    (agent / "agents").mkdir()
    (agent / "agents" / "planner.md").symlink_to(
        outside / "claude-code/agents/planner.md"
    )
    (agent / "skills").symlink_to(outside / "claude-code")

    overlay = assets._read_overlay(project, _claude_target())
    eff, held, warnings = _effective(project, src)

    assert overlay.files == {} and not overlay.hold_all
    assert _kinds(warnings) == [
        (".whygraph-overrides/claude-code/agents/planner.md", "unsafe"),
        (".whygraph-overrides/claude-code/skills", "unsafe"),
    ]
    assert held == {"agents/planner.md", "skills/y/SKILL.md", "skills/y/tool.sh"}
    assert "agents/planner.md" not in eff and "agents/x.md" in eff
    _json_safe(warnings)


def test_overlay_symlinked_append_holds_its_base(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    outside = _outside_overlay(tmp_path)
    link = project / ".whygraph-overrides" / "claude-code" / "agents" / "x.append.md"
    link.parent.mkdir(parents=True)
    link.symlink_to(outside / "claude-code/agents/planner.md")

    eff, held, warnings = _effective(project, src)

    assert held == {"agents/x.md"} and "agents/x.md" not in eff
    assert [w.kind for w in warnings] == ["unsafe"]


def test_overlay_unsafe_disabled_lines(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(
        project,
        "disabled",
        "claude-code/../x.md\n"
        "claude-code/agents//x.md\n"
        "claude-code/agents\\x.md\n"
        "claude-code/./agents/x.md\n",
    )

    eff, _, warnings = _effective(project, src)

    assert _kinds(warnings) == [
        (".whygraph-overrides/disabled:1", "unsafe"),
        (".whygraph-overrides/disabled:2", "unsafe"),
        (".whygraph-overrides/disabled:3", "unsafe"),
        (".whygraph-overrides/disabled:4", "unsafe"),
    ]
    assert "agents/x.md" in eff
    _json_safe(warnings)


def test_overlay_backslash_and_control_names_are_unsafe(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/agents/a\\b.md", "X\n")
    _put(project, "claude-code/agents/c\x01d.md", "X\n")

    eff, held, warnings = _effective(project, src)

    assert sorted(w.kind for w in warnings) == ["unsafe", "unsafe"]
    assert held == set() and "agents/x.md" in eff
    _json_safe(warnings)


def test_overlay_undecodable_name_is_unsafe(tmp_path: Path) -> None:
    project = _overlay_project(tmp_path)
    agent = project / ".whygraph-overrides" / "claude-code"
    agent.mkdir()
    try:
        fd = os.open(
            os.path.join(os.fsencode(agent), b"\xff.md"), os.O_CREAT | os.O_WRONLY
        )
    except OSError:
        pytest.skip("the file system refuses a non-UTF-8 name (APFS)")
    os.close(fd)

    overlay = assets._read_overlay(project, _claude_target())

    assert [w.kind for w in overlay.warnings] == ["unsafe"]
    assert overlay.files == {} and overlay.held == set()
    _json_safe(overlay.warnings)


def test_overlay_too_large_file_is_held(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/agents/planner.md", "x" * (100 * 1024))
    _put(project, "claude-code/agents/x.md", "y" * assets.OVERLAY_FILE_MAX)

    eff, held, warnings = _effective(project, src)

    assert _kinds(warnings) == [
        (".whygraph-overrides/claude-code/agents/planner.md", "too_large")
    ]
    assert held == {"agents/planner.md"}
    assert eff["agents/x.md"].override == "replace"


def test_overlay_not_text_is_held(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/agents/planner.append.md", b"\xff\xfe binary")

    eff, held, warnings = _effective(project, src)

    assert _kinds(warnings) == [
        (".whygraph-overrides/claude-code/agents/planner.append.md", "not_text")
    ]
    assert held == {"agents/planner.md"} and "agents/planner.md" not in eff
    _json_safe(warnings)


def test_overlay_fifo_is_unsafe(tmp_path: Path) -> None:
    if not hasattr(os, "mkfifo"):
        pytest.skip("no FIFOs on this platform")
    project = _overlay_project(tmp_path)
    (project / ".whygraph-overrides" / "claude-code" / "agents").mkdir(parents=True)
    os.mkfifo(project / ".whygraph-overrides" / "claude-code" / "agents" / "planner.md")

    overlay = assets._read_overlay(project, _claude_target())

    assert [w.kind for w in overlay.warnings] == ["unsafe"]
    assert "agents/planner.md" in overlay.held


def test_overlay_entry_cap_holds_the_agent(tmp_path: Path) -> None:
    project = _overlay_project(tmp_path)
    for n in range(assets.OVERLAY_FILES_MAX - 1):
        _put(project, f"claude-code/f{n:03}.md", "x")
    ok = assets._read_overlay(project, _claude_target())
    assert not ok.hold_all  # 99 files + no folder: under the cap

    _put(project, "claude-code/sub/one.md", "x")  # 2 more entries: over
    overlay = assets._read_overlay(project, _claude_target())

    assert overlay.hold_all
    assert _kinds(overlay.warnings) == [
        (".whygraph-overrides/claude-code", "too_large")
    ]


def test_overlay_total_size_cap_holds_the_agent(tmp_path: Path) -> None:
    project = _overlay_project(tmp_path)
    count = assets.OVERLAY_TOTAL_MAX // assets.OVERLAY_FILE_MAX + 1
    for n in range(count):
        _put(project, f"claude-code/f{n}.md", "x" * assets.OVERLAY_FILE_MAX)

    overlay = assets._read_overlay(project, _claude_target())

    assert overlay.hold_all
    assert _kinds(overlay.warnings) == [
        (".whygraph-overrides/claude-code", "too_large")
    ]


def test_overlay_depth_cap_holds_the_agent(tmp_path: Path) -> None:
    project = _overlay_project(tmp_path)
    deep = "/".join(f"d{n}" for n in range(assets.OVERLAY_DEPTH_MAX))
    _put(project, f"claude-code/{deep}/ok.md", "x")
    ok = assets._read_overlay(project, _claude_target())
    assert not ok.hold_all and f"{deep}/ok.md" in ok.files

    _put(project, f"claude-code/{deep}/too-deep/x.md", "x")
    overlay = assets._read_overlay(project, _claude_target())

    assert overlay.hold_all
    assert _kinds(overlay.warnings) == [
        (".whygraph-overrides/claude-code", "too_large")
    ]


@pytest.mark.parametrize(
    ("make", "path"),
    [
        ("root_file", ".whygraph-overrides"),
        ("agent_file", ".whygraph-overrides/claude-code"),
        ("disabled_dir", ".whygraph-overrides/disabled"),
    ],
)
def test_overlay_wrong_type_holds_the_agent(
    tmp_path: Path, make: str, path: str
) -> None:
    src = _overlay_source(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    root = project / ".whygraph-overrides"
    if make == "root_file":
        root.write_text("not a folder\n")
    else:
        root.mkdir()
        name = "claude-code" if make == "agent_file" else "disabled"
        if make == "agent_file":
            (root / name).write_text("not a folder\n")
        else:
            (root / name).mkdir()

    eff, held, warnings = _effective(project, src)

    assert _kinds(warnings) == [(path, "overlay_unreadable")]
    assert eff == {} and held == assets._bundled_paths(src)
    _json_safe(warnings)


def test_overlay_unreadable_disabled_holds_the_agent(tmp_path: Path) -> None:
    project = _overlay_project(tmp_path)
    _put(project, "disabled", b"claude-code/\xff\n")

    overlay = assets._read_overlay(project, _claude_target())

    assert overlay.hold_all
    assert _kinds(overlay.warnings) == [(".whygraph-overrides/disabled", "not_text")]


def test_overlay_file_where_a_folder_is_bundled(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/agents", "a file, not a folder\n")

    eff, held, warnings = _effective(project, src)

    assert _kinds(warnings) == [
        (".whygraph-overrides/claude-code/agents", "unknown_path")
    ]
    assert held == set()
    assert eff["agents/planner.md"].text == "PLANNER\n"


def test_overlay_unreadable_subfolder_is_held(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads a mode-000 folder")
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    locked = project / ".whygraph-overrides" / "claude-code" / "skills"
    _put(project, "claude-code/skills/y/SKILL.md", "OURS\n")
    _put(project, "claude-code/agents/planner.md", "OURS\n")
    locked.chmod(0)
    try:
        eff, held, warnings = _effective(project, src)
    finally:
        locked.chmod(0o755)

    assert _kinds(warnings) == [
        (".whygraph-overrides/claude-code/skills", "overlay_unreadable")
    ]
    assert held == {"skills/y/SKILL.md", "skills/y/tool.sh"}
    assert eff["agents/planner.md"].text == "OURS\n"
    _json_safe(warnings)


def test_overlay_names_match_exactly(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "Disabled", "claude-code/agents/planner.md\n")
    _put(project, "Claude-Code/agents/planner.md", "OURS\n")

    eff, held, warnings = _effective(project, src)

    assert warnings == [] and held == set()
    assert eff["agents/planner.md"].text == "PLANNER\n"
    assert _kinds(assets.overlay_root_warnings(project, _known_subdirs())) == [
        (".whygraph-overrides/Claude-Code", "unknown_path"),
        (".whygraph-overrides/Disabled", "unknown_path"),
    ]


def test_overlay_append_name_is_case_sensitive(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/agents/PLANNER.append.md", "MORE\n")

    eff, _, warnings = _effective(project, src)

    assert eff["agents/planner.md"].text == "PLANNER\n"
    assert _kinds(warnings) == [
        (".whygraph-overrides/claude-code/agents/PLANNER.append.md", "unknown_path")
    ]


def _known_subdirs() -> frozenset[str]:
    return frozenset(
        t.assets_subdir
        for t in agents.AGENTS.values()
        if t.has_assets and t.assets_subdir is not None
    )


def test_overlay_root_warnings(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    assert assets.overlay_root_warnings(project, _known_subdirs()) == []

    _put(project, "claude/agents/planner.md", "OURS\n")
    _put(project, "cursor/rules/x.mdc", "C\n")
    _put(project, "disabled", "claude/x.md\ncursor/rules/x.mdc\n../x\n")

    warnings = assets.overlay_root_warnings(project, _known_subdirs())

    assert _kinds(warnings) == [
        (".whygraph-overrides/claude", "unknown_path"),
        (".whygraph-overrides/disabled:1", "unknown_path"),
        (".whygraph-overrides/disabled:3", "unsafe"),
    ]
    _json_safe(warnings)


def test_overlay_root_warnings_symlinked_root(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    (project / ".whygraph-overrides").symlink_to(_outside_overlay(tmp_path))

    warnings = assets.overlay_root_warnings(project, _known_subdirs())

    assert _kinds(warnings) == [(".whygraph-overrides", "overlay_unreadable")]


# ---- overrides: the installer, retire and manifest (plan 48, step 2) ------


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _install(project: Path, src: Path, **kw) -> assets.InstallResult:
    return assets.install_assets(_claude_target(), project, source=src, **kw)


def _base_copy(project: Path, rel: str) -> Path:
    return project / ".whygraph" / "asset-bases" / "claude" / rel


def _git(project: Path, *args: str) -> subprocess.CompletedProcess:
    git = ["git", "-C", str(project), "-c", "user.name=t", "-c", "user.email=t@x"]
    return subprocess.run([*git, *args], capture_output=True, check=False)


def _snapshot(root: Path) -> dict[str, tuple[bytes | None, int]]:
    """Every entry below ``root``: its bytes (files) and mtime."""
    out: dict[str, tuple[bytes | None, int]] = {}
    for path in sorted(root.rglob("*")):
        is_file = path.is_file() and not path.is_symlink()
        out[path.relative_to(root).as_posix()] = (
            path.read_bytes() if is_file else None,
            path.lstat().st_mtime_ns,
        )
    return out


def test_overlay_replace_installs_the_override(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/agents/planner.md", "OURS\n")
    planner = project / ".claude" / "agents" / "planner.md"

    result = _install(project, src)

    assert planner.read_text() == "OURS\n" and planner in result.written
    assert result.overrides == {planner: "replace"}
    manifest = _manifest(project)
    assert manifest["files"]["claude/agents/planner.md"] == _sha("OURS\n")
    assert manifest["bases"] == {"claude/agents/planner.md": _sha("PLANNER\n")}
    assert _base_copy(project, "agents/planner.md").read_text() == "PLANNER\n"

    again = _install(project, src)

    assert planner in again.skipped and again.needs_confirmation == []
    assert again.overrides == {planner: "replace"}
    assert again.upstream_diffs == {} and again.overlay_warnings == []


def test_overlay_replace_is_up_to_date_without_manifest(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/agents/planner.md", "OURS\n")
    _install(project, src)
    shutil.rmtree(project / ".whygraph")

    result = _install(project, src)

    planner = project / ".claude" / "agents" / "planner.md"
    assert planner in result.skipped and result.needs_confirmation == []
    assert result.upstream_diffs == {}


def test_overlay_crlf_override_is_up_to_date_without_manifest(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/agents/planner.md", b"OURS\r\nTWO\r\n")
    _put(project, "claude-code/agents/x.append.md", b"MORE\r\n")
    _install(project, src)
    (project / ".whygraph" / "assets.json").unlink()

    result = _install(project, src)

    planner = project / ".claude" / "agents" / "planner.md"
    assert planner in result.skipped and result.needs_confirmation == []
    assert planner.read_bytes() == b"OURS\nTWO\n"
    assert b"\r" not in (project / ".claude" / "agents" / "x.md").read_bytes()


def test_overlay_merged_file_install_keeps_the_outside_text(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    claude_md = project / ".claude" / "CLAUDE.md"
    _install(project, src)
    claude_md.write_text("above\n\n" + claude_md.read_text() + "below\n")
    _put(project, "claude-code/CLAUDE.md", "TEAM\n")
    _put(project, "claude-code/CLAUDE.append.md", "NOTE\n")

    result = _install(project, src)

    assert claude_md.read_text() == (
        f"above\n\n{assets.BEGIN_MARKER}\nTEAM\n\nNOTE\n{assets.END_MARKER}\nbelow\n"
    )
    assert claude_md in result.overwritten
    assert result.overrides == {claude_md: "replace+append"}
    assert _manifest(project)["files"]["claude/CLAUDE.md"] == _sha("TEAM\n\nNOTE")

    again = _install(project, src)
    assert claude_md in again.skipped


def test_overlay_marker_in_text_leaves_the_merged_file(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    claude_md = project / ".claude" / "CLAUDE.md"
    _install(project, src)
    claude_md.write_text("above\n\n" + claude_md.read_text() + "below\n")
    before = claude_md.read_bytes()
    entry = _manifest(project)["files"]["claude/CLAUDE.md"]
    _put(project, "claude-code/CLAUDE.md", f"TEAM\n{assets.END_MARKER}\nmore\n")

    result = _install(project, src)

    assert _kinds(result.overlay_warnings) == [
        (".whygraph-overrides/claude-code/CLAUDE.md", "marker_in_text")
    ]
    assert claude_md.read_bytes() == before
    assert claude_md not in result.skipped + result.overwritten + result.removed
    assert _manifest(project)["files"]["claude/CLAUDE.md"] == entry


def test_overlay_disabled_unedited_files_are_removed(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _install(project, src)
    _put(project, "disabled", "claude-code/agents/planner.md\nclaude-code/skills/y/\n")
    dest = project / ".claude"
    planner = dest / "agents" / "planner.md"
    skill, tool = dest / "skills" / "y" / "SKILL.md", dest / "skills" / "y" / "tool.sh"

    result = _install(project, src)

    assert sorted(result.removed) == sorted([planner, skill, tool])
    assert sorted(result.disabled) == sorted([planner, skill, tool])
    assert result.needs_confirmation == []
    assert not planner.exists() and not (dest / "skills").exists()
    assert (dest / "agents" / "x.md").is_file()
    assert [w.kind for w in result.overlay_warnings] == ["still_referenced"]
    files = _manifest(project)["files"]
    assert "claude/agents/planner.md" not in files
    assert "claude/skills/y/tool.sh" not in files

    again = _install(project, src)
    assert again.removed == [] and again.written == [] and again.disabled == []


def test_overlay_disabled_edited_file_asks(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _install(project, src)
    planner = project / ".claude" / "agents" / "planner.md"
    planner.write_text("MINE\n")
    _put(project, "disabled", "claude-code/agents/planner.md\n")

    result = _install(project, src)

    assert result.needs_confirmation == [planner] and result.retired == [planner]
    assert result.disabled == [planner] and result.removed == []
    assert "-MINE" in result.diffs[planner]
    assert planner.read_text() == "MINE\n"


@pytest.mark.parametrize("committed", ["bundled", "override"])
def test_overlay_disabled_without_manifest_is_removed(
    tmp_path: Path, committed: str
) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    if committed == "override":
        _put(project, "claude-code/agents/planner.md", "OURS\n")
        _put(project, "claude-code/agents/planner.append.md", "MORE\n")
    _install(project, src)
    shutil.rmtree(project / ".whygraph")
    _put(project, "disabled", "claude-code/agents/planner.md\n")
    planner = project / ".claude" / "agents" / "planner.md"

    result = _install(project, src)

    assert result.removed == [planner] and result.disabled == [planner]
    assert result.needs_confirmation == [] and not planner.exists()


def test_overlay_disabled_folder_force_deletes_an_edited_file(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _install(project, src)
    skill = project / ".claude" / "skills" / "y" / "SKILL.md"
    skill.write_text("MINE\n")
    _put(project, "disabled", "claude-code/skills/\n")

    asked = _install(project, src)
    assert asked.needs_confirmation == [skill] and skill.exists()

    forced = _install(project, src, force=True)

    assert skill in forced.removed and skill in forced.disabled
    assert not (project / ".claude" / "skills").exists()


def test_overlay_hold_all_installs_nothing(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/agents/planner.md", "OURS\n")
    _put(project, "disabled", "claude-code/skills/y/tool.sh\n")
    _install(project, src)
    (src / "agents" / "planner.md").write_text("PLANNER v2\n")
    (src / "agents" / "x.md").write_text("X v2\n")
    before = _snapshot(project / ".claude"), _snapshot(project / ".whygraph")
    agent = project / ".whygraph-overrides" / "claude-code"
    agent.rename(tmp_path / "moved")
    agent.symlink_to(tmp_path / "moved")

    for dry_run in (True, False):
        result = _install(project, src, dry_run=dry_run, force=True)

        assert _kinds(result.overlay_warnings) == [
            (".whygraph-overrides/claude-code", "overlay_unreadable")
        ]
        assert result.written == result.skipped == result.overwritten == []
        assert result.removed == result.needs_confirmation == []
        assert (_snapshot(project / ".claude"), _snapshot(project / ".whygraph")) == (
            before
        )
        _json_safe(result.overlay_warnings)


def test_overlay_held_rel_keeps_its_file_and_entries(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    override = _put(project, "claude-code/agents/planner.md", "OURS\n")
    _install(project, src)
    before = _manifest(project)
    override.write_text("x" * (assets.OVERLAY_FILE_MAX + 1))
    (src / "agents" / "planner.md").write_text("PLANNER v2\n")
    planner = project / ".claude" / "agents" / "planner.md"

    result = _install(project, src)

    assert [w.kind for w in result.overlay_warnings] == ["too_large"]
    assert planner.read_text() == "OURS\n"
    assert planner not in result.overwritten + result.removed + result.skipped
    after = _manifest(project)
    key = "claude/agents/planner.md"
    assert after["files"][key] == before["files"][key]
    assert after["bases"] == before["bases"]
    assert _base_copy(project, "agents/planner.md").read_text() == "PLANNER\n"


def test_overlay_behind_shows_the_upstream_diff_until_acknowledged(
    tmp_path: Path,
) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/agents/planner.md", "OURS\n")
    _install(project, src)
    (src / "agents" / "planner.md").write_text("PLANNER v2\n")
    planner = project / ".claude" / "agents" / "planner.md"
    key = "claude/agents/planner.md"
    copy = _base_copy(project, "agents/planner.md")

    for _ in range(2):  # a Save without acknowledge_upstream keeps the notice
        result = _install(project, src)
        diff = result.upstream_diffs[planner]
        assert "-PLANNER\n" in diff and "+PLANNER v2\n" in diff
        assert "a/.claude/agents/planner.md" in diff
        assert result.upstream_base_missing == set()
        assert planner in result.skipped and planner.read_text() == "OURS\n"
        assert _manifest(project)["bases"][key] == _sha("PLANNER\n")
        assert copy.read_text() == "PLANNER\n"

    acked = _install(project, src, acknowledge_upstream=True)

    assert planner in acked.upstream_diffs  # what was acknowledged
    assert _manifest(project)["bases"][key] == _sha("PLANNER v2\n")
    assert copy.read_text() == "PLANNER v2\n"
    assert _install(project, src).upstream_diffs == {}


@pytest.mark.parametrize("damage", ["missing", "tampered"])
def test_overlay_behind_without_a_usable_base_copy(tmp_path: Path, damage: str) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/agents/planner.md", "OURS\n")
    _install(project, src)
    copy = _base_copy(project, "agents/planner.md")
    if damage == "missing":
        copy.unlink()
    else:
        copy.write_text("SOMETHING ELSE\n")
    (src / "agents" / "planner.md").write_text("PLANNER v2\n")
    planner = project / ".claude" / "agents" / "planner.md"

    result = _install(project, src)

    assert result.upstream_base_missing == {planner}
    diff = result.upstream_diffs[planner]
    assert "-OURS\n" in diff and "+PLANNER v2\n" in diff


def test_overlay_removing_a_replacement_drops_its_base(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    override = _put(project, "claude-code/agents/planner.md", "OURS\n")
    _install(project, src)
    override.unlink()

    result = _install(project, src)

    planner = project / ".claude" / "agents" / "planner.md"
    assert planner in result.overwritten and planner.read_text() == "PLANNER\n"
    assert "bases" not in _manifest(project)
    assert not _base_copy(project, "agents/planner.md").exists()


def test_overlay_append_only_gets_no_base(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/agents/planner.append.md", "MORE\n")
    _install(project, src)
    assert "bases" not in _manifest(project)
    (src / "agents" / "planner.md").write_text("PLANNER v2\n")
    planner = project / ".claude" / "agents" / "planner.md"

    result = _install(project, src)

    assert planner in result.overwritten and result.needs_confirmation == []
    assert planner.read_text() == "PLANNER v2\n\nMORE\n"
    assert result.upstream_diffs == {} and result.overrides == {planner: "append"}
    assert not (project / ".whygraph" / "asset-bases").exists()


def test_overlay_dry_run_writes_nothing(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/agents/planner.md", "OURS\n")
    _put(project, "disabled", "claude-code/rules/\n")
    planner = project / ".claude" / "agents" / "planner.md"

    fresh = _install(project, src, dry_run=True)

    assert planner in fresh.written and fresh.overrides == {planner: "replace"}
    assert not (project / ".claude").exists()
    assert not (project / ".whygraph").exists()

    _install(project, src)
    (src / "agents" / "planner.md").write_text("PLANNER v2\n")
    (src / "agents" / "x.md").write_text("X v2\n")
    _put(project, "disabled", "claude-code/skills/y/SKILL.md\n")
    before = _snapshot(project / ".claude"), _snapshot(project / ".whygraph")

    result = _install(project, src, dry_run=True, acknowledge_upstream=True)

    assert planner in result.upstream_diffs
    assert project / ".claude" / "agents" / "x.md" in result.overwritten
    assert result.disabled == [project / ".claude" / "skills" / "y" / "SKILL.md"]
    assert (_snapshot(project / ".claude"), _snapshot(project / ".whygraph")) == before


def test_overlay_read_manifest_bases(tmp_path: Path) -> None:
    _, project, _ = _installed(tmp_path)
    path = project / ".whygraph" / "assets.json"
    data = json.loads(path.read_text())

    for malformed in (["claude/agents/x.md"], "x", None, {}):
        data["bases"] = malformed
        path.write_text(json.dumps(data))
        manifest = assets.read_manifest(project)
        assert manifest is not None and "bases" not in manifest
        assert manifest["files"] == data["files"]

    good = _sha("X")
    data["bases"] = {
        "claude/agents/x.md": good,
        "cursor/rules/r.mdc": good,
        "claude/../../victim.md": good,
        "nobody/agents/x.md": good,
        "claude": good,
        "claude/agents/y.md": good.upper(),
        "claude/agents/z.md": "abc",
        "claude/agents/w.md": 7,
    }
    path.write_text(json.dumps(data))

    manifest = assets.read_manifest(project)

    assert manifest is not None
    assert manifest["bases"] == {
        "claude/agents/x.md": good,
        "cursor/rules/r.mdc": good,
    }

    _git(project, "init", "-q")
    _git(project, "add", "-f", str(assets.MANIFEST_RELPATH))
    assert assets.read_manifest(project) is None


def test_overlay_dir_is_not_gitignored(tmp_path: Path) -> None:
    from whygraph.core.gitignore import ensure_gitignore_entries
    from whygraph.project_setup import GITIGNORE_ENTRIES

    project = _overlay_project(tmp_path)
    _git(project, "init", "-q")
    ensure_gitignore_entries(project, GITIGNORE_ENTRIES)
    _put(project, "claude-code/agents/planner.md", "OURS\n")
    (project / ".whygraph" / "asset-bases").mkdir(parents=True)

    overlay = ".whygraph-overrides/claude-code/agents/planner.md"
    assert _git(project, "check-ignore", "-q", overlay).returncode == 1
    bases = ".whygraph/asset-bases/claude/x.md"
    assert _git(project, "check-ignore", "-q", bases).returncode == 0


def test_overlay_bases_survive_per_agent(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    cursor_src = tmp_path / "cursor-src"
    (cursor_src / "rules").mkdir(parents=True)
    (cursor_src / "rules" / "r.mdc").write_text("CURSOR RULE\n")
    cursor = agents.resolve_agent("cursor")
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/agents/planner.md", "OURS\n")
    _put(project, "cursor/rules/r.mdc", "OUR RULE\n")

    _install(project, src)
    assets.install_assets(cursor, project, source=cursor_src)
    _install(project, src)

    assert _manifest(project)["bases"] == {
        "claude/agents/planner.md": _sha("PLANNER\n"),
        "cursor/rules/r.mdc": _sha("CURSOR RULE\n"),
    }
    copy = project / ".whygraph" / "asset-bases" / "cursor" / "rules" / "r.mdc"
    assert copy.read_text() == "CURSOR RULE\n"


def test_overlay_bases_only_change_writes_the_manifest(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/agents/planner.md", "OURS\n")
    _install(project, src)
    path = project / ".whygraph" / "assets.json"
    data = json.loads(path.read_text())
    del data["bases"]
    path.write_text(json.dumps(data))

    result = _install(project, src)

    assert result.written == result.overwritten == []
    assert _manifest(project)["bases"] == {
        "claude/agents/planner.md": _sha("PLANNER\n")
    }


def test_overlay_set_manifest_version_keeps_bases(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/agents/planner.md", "OURS\n")
    _install(project, src)
    bases = _manifest(project)["bases"]

    assets.set_manifest_version(project, "0.0.1")

    assert _manifest(project)["version"] == "0.0.1"
    assert _manifest(project)["bases"] == bases


def test_overlay_bases_keys_outside_scope_touch_nothing(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/agents/planner.md", "OURS\n")
    _install(project, src)
    victim = project / ".whygraph" / "victim.md"
    victim.write_text("X")
    stray = _base_copy(project, "agents/stray.md")
    stray.write_text("STRAY")
    path = project / ".whygraph" / "assets.json"
    data = json.loads(path.read_text())
    data["bases"]["claude/../../victim.md"] = _sha("X")
    data["bases"]["claude/agents/stray.md"] = _sha("STRAY")
    path.write_text(json.dumps(data))

    _install(project, src)

    assert victim.read_text() == "X" and stray.read_text() == "STRAY"
    assert _manifest(project)["bases"] == {
        "claude/agents/planner.md": _sha("PLANNER\n")
    }


def test_overlay_tracked_asset_bases_are_never_touched(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    override = _put(project, "claude-code/agents/planner.md", "OURS\n")
    _install(project, src)
    _git(project, "init", "-q")
    _git(project, "add", "-f", ".whygraph/asset-bases")
    copy = _base_copy(project, "agents/planner.md")
    (src / "agents" / "planner.md").write_text("PLANNER v2\n")
    planner = project / ".claude" / "agents" / "planner.md"

    result = _install(project, src, acknowledge_upstream=True)

    assert result.upstream_base_missing == {planner}
    assert "-OURS\n" in result.upstream_diffs[planner]
    assert copy.read_text() == "PLANNER\n"
    assert _manifest(project)["bases"]["claude/agents/planner.md"] == _sha(
        "PLANNER v2\n"
    )

    override.unlink()
    _install(project, src)

    assert copy.read_text() == "PLANNER\n"
    assert "bases" not in _manifest(project)


def test_overlay_in_place_edit_moved_after_an_upgrade(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _install(project, src)
    planner = project / ".claude" / "agents" / "planner.md"
    planner.write_text("MINE\n")
    (src / "agents" / "planner.md").write_text("PLANNER v2\n")
    _put(project, "claude-code/agents/planner.md", "MINE\n")
    key = "claude/agents/planner.md"
    copy = _base_copy(project, "agents/planner.md")

    for _ in range(2):
        result = _install(project, src)
        assert planner in result.skipped and result.needs_confirmation == []
        assert result.upstream_base_missing == {planner}
        diff = result.upstream_diffs[planner]
        assert "-MINE\n" in diff and "+PLANNER v2\n" in diff
        assert _manifest(project)["bases"][key] == _sha("PLANNER\n")
        assert not copy.exists()

    _install(project, src, acknowledge_upstream=True)

    assert copy.read_text() == "PLANNER v2\n"
    assert _install(project, src).upstream_diffs == {}


def test_overlay_added_without_an_upgrade_is_silent(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _install(project, src)
    _put(project, "claude-code/agents/planner.md", "OURS\n")

    result = _install(project, src)

    planner = project / ".claude" / "agents" / "planner.md"
    assert planner in result.overwritten and result.upstream_diffs == {}


def test_overlay_tree_is_never_written(tmp_path: Path) -> None:
    src = _overlay_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/agents/planner.md", "OURS\n")
    _put(project, "claude-code/agents/x.append.md", "MORE\n")
    _put(project, "claude-code/agents/nope.md", "NOPE\n")
    _put(project, "disabled", "claude-code/rules/\n")
    before = _snapshot(project / ".whygraph-overrides")

    _install(project, src)
    (src / "agents" / "planner.md").write_text("PLANNER v2\n")
    _install(project, src, force=True, acknowledge_upstream=True)

    assert _snapshot(project / ".whygraph-overrides") == before


# ---- overrides: tool grants through an append (plan 48, rule 3a) ----------


_R_AGENT = (
    "---\nname: r\ndescription: R agent\ntools: Read, ToolSearch, WebSearch\n"
    "model: sonnet\n---\n\nR BODY\n"
)
_Y_SKILL = (
    "---\nname: y\nallowed-tools: Agent, Read, Bash(git rev-parse *)\n---\n\nY BODY\n"
)


def _tools_source(tmp_path: Path) -> Path:
    """A Claude-shaped tree whose agent and skill carry tool frontmatter."""
    src = tmp_path / "src"
    files = {
        "CLAUDE.md": "BUNDLED CLAUDE\n",
        "agents/r.md": _R_AGENT,
        "skills/y/SKILL.md": _Y_SKILL,
    }
    for rel, text in files.items():
        path = src / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return src


def _with_line(text: str, prefix: str, line: str) -> str:
    """``text`` with its one line starting ``prefix`` replaced by ``line``."""
    lines = text.split("\n")
    hits = [i for i, x in enumerate(lines) if x.startswith(prefix)]
    assert len(hits) == 1
    lines[hits[0]] = line
    return "\n".join(lines)


def test_overlay_append_tools_comma_union_keeps_order(tmp_path: Path) -> None:
    src = _tools_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(
        project,
        "claude-code/agents/r.append.md",
        "---\ntools: WebSearch, mcp__medium__*, Read, mcp__x__a, mcp__medium__*\n---\n",
    )

    eff, _, warnings = _effective(project, src)

    assert warnings == []
    tools = "tools: Read, ToolSearch, WebSearch, mcp__medium__*, mcp__x__a"
    assert eff["agents/r.md"].text == _with_line(_R_AGENT, "tools:", tools)
    assert eff["agents/r.md"].override == "append"
    assert eff["agents/r.md"].bundled == _R_AGENT


def test_overlay_append_tools_nothing_new_keeps_the_base(tmp_path: Path) -> None:
    src = _tools_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/agents/r.append.md", "---\ntools: Read\n---\n")

    eff, _, warnings = _effective(project, src)

    assert warnings == []
    assert eff["agents/r.md"].text == _R_AGENT
    assert eff["agents/r.md"].override == "append"


@pytest.mark.parametrize("quote", ["'", '"'])
def test_overlay_append_tools_list_form_keeps_the_quote(
    tmp_path: Path, quote: str
) -> None:
    src = tmp_path / "src"
    (src / "agents").mkdir(parents=True)
    q = quote
    base = f"---\nname: p\ntools: [{q}read{q}, {q}whygraph/*{q}]\n---\n\nP\n"
    (src / "agents" / "p.agent.md").write_text(base, encoding="utf-8")
    project = _overlay_project(tmp_path)
    _put(
        project,
        "vscode/agents/p.agent.append.md",
        "---\ntools: ['medium/*', \"read\", search]\n---\n",
    )

    eff, _, warnings = _effective(project, src, agents.resolve_agent("vscode"))

    assert warnings == []
    tools = f"tools: [{q}read{q}, {q}whygraph/*{q}, {q}medium/*{q}, {q}search{q}]"
    assert eff["agents/p.agent.md"].text == _with_line(base, "tools:", tools)


def test_overlay_append_tools_allowed_tools_in_a_skill(tmp_path: Path) -> None:
    src = _tools_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(
        project,
        "claude-code/skills/y/SKILL.append.md",
        "---\n\nallowed-tools: Bash(git log *), mcp__medium__search\n\n---\n",
    )

    eff, _, warnings = _effective(project, src)

    assert warnings == []
    line = (
        "allowed-tools: Agent, Read, Bash(git rev-parse *), Bash(git log *), "
        "mcp__medium__search"
    )
    assert eff["skills/y/SKILL.md"].text == _with_line(_Y_SKILL, "allowed-tools:", line)


def test_overlay_append_tools_with_a_body(tmp_path: Path) -> None:
    src = _tools_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(
        project,
        "claude-code/agents/r.append.md",
        "---\ntools: mcp__medium__*\n---\n\n\nTEAM NOTE\nTWO\n\n",
    )

    eff, _, warnings = _effective(project, src)

    assert warnings == []
    merged = _with_line(
        _R_AGENT, "tools:", "tools: Read, ToolSearch, WebSearch, mcp__medium__*"
    )
    assert eff["agents/r.md"].text == merged + "\nTEAM NOTE\nTWO\n"
    assert eff["agents/r.md"].override == "append"


def test_overlay_append_tools_without_frontmatter_is_plain(tmp_path: Path) -> None:
    src = _tools_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/agents/r.append.md", "tools: X\n---\n")

    eff, _, warnings = _effective(project, src)

    assert warnings == []
    assert eff["agents/r.md"].text == _R_AGENT + "\ntools: X\n---\n"


def test_overlay_append_tools_on_a_replacement(tmp_path: Path) -> None:
    src = _tools_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/agents/r.md", "---\ntools: Mine\n---\nOURS\n")
    _put(project, "claude-code/agents/r.append.md", "---\ntools: mcp__medium__*\n---\n")

    eff, _, warnings = _effective(project, src)

    assert warnings == []
    assert eff["agents/r.md"].text == "---\ntools: Mine, mcp__medium__*\n---\nOURS\n"
    assert eff["agents/r.md"].override == "replace+append"
    assert eff["agents/r.md"].bundled == _R_AGENT


def test_overlay_append_tools_crlf_is_normalized(tmp_path: Path) -> None:
    src = _tools_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(
        project,
        "claude-code/agents/r.append.md",
        b"\xef\xbb\xbf---\r\ntools: mcp__medium__*\r\n---\r\nMORE\r\n",
    )

    eff, _, warnings = _effective(project, src)

    assert warnings == []
    merged = _with_line(
        _R_AGENT, "tools:", "tools: Read, ToolSearch, WebSearch, mcp__medium__*"
    )
    assert eff["agents/r.md"].text == merged + "\nMORE\n"


_FIFTY = ", ".join(f"t{i}" for i in range(50))
_FIFTY_ONE = ", ".join(f"t{i}" for i in range(51))


@pytest.mark.parametrize(
    ("rel", "append", "detail"),
    [
        ("agents/r.md", "---\ntools: X\nBODY\n", "unclosed frontmatter"),
        ("agents/r.md", "---\nname: x\n---\nBODY\n", "unknown key name"),
        ("agents/r.md", "---\nna\x07me: x\n---\n", "unknown key na\\x07me"),
        ("agents/r.md", "---\ntools: a\ntools: b\n---\n", "duplicate key tools"),
        ("agents/r.md", "---\n# note\n---\n", "bad line 2"),
        ("agents/r.md", "---\n  tools: a\n---\n", "bad line 2"),
        ("agents/r.md", "---\n- a\n---\n", "bad line 2"),
        ("agents/r.md", "---\n\ntools:a\n---\n", "bad line 3"),
        ("agents/r.md", "---\ntools:\n---\n", "bad line 2"),
        ("agents/r.md", "---\ntools: a,, b\n---\n", "bad line 2"),
        ("agents/r.md", "---\ntools: ['a',\n'b']\n---\n", "bad line 2"),
        ("agents/r.md", "---\ntools: a'b\n---\n", "bad tool a'b"),
        ("agents/r.md", "---\ntools: ['a\"]\n---\n", "bad tool 'a\""),
        ("agents/r.md", "---\ntools: [a]]\n---\n", "bad tool a]"),
        ("agents/r.md", "---\ntools: Bash(git\nlog *)\n---\n", "bad tool Bash(git"),
        ("agents/r.md", "---\ntools: Bash(a, b)\n---\n", "bad tool Bash(a, b)"),
        ("agents/r.md", "---\ntools: a: b\n---\n", "bad tool a: b"),
        ("agents/r.md", "---\ntools: a\tb\n---\n", "bad tool a\\tb"),
        ("agents/r.md", f"---\ntools: {'x' * 201}\n---\n", f"bad tool {'x' * 60}"),
        ("agents/r.md", f"---\ntools: {_FIFTY_ONE}\n---\n", "too many tools"),
        (
            "CLAUDE.md",
            "---\ntools: X\n---\nNOTE\n",
            "WhyGraph's file has no frontmatter",
        ),
        (
            "agents/r.md",
            "---\nallowed-tools: X\n---\n",
            "WhyGraph's file has no allowed-tools",
        ),
        ("skills/y/SKILL.md", "---\ntools: X\n---\n", "WhyGraph's file has no tools"),
    ],
)
def test_overlay_append_tools_error_ignores_the_append(
    tmp_path: Path, rel: str, append: str, detail: str
) -> None:
    src = _tools_source(tmp_path)
    project = _overlay_project(tmp_path)
    append_rel = assets._append_rel(rel)
    _put(project, f"claude-code/{append_rel}", append)

    eff, held, warnings = _effective(project, src)

    assert warnings == [
        assets.OverlayWarning(
            f".whygraph-overrides/claude-code/{append_rel}",
            "append_frontmatter",
            detail,
        )
    ]
    _json_safe(warnings)
    assert held == set()
    assert eff[rel].text == eff[rel].bundled == (src / rel).read_text()
    assert eff[rel].override is None


def test_overlay_append_tools_error_keeps_the_replacement(tmp_path: Path) -> None:
    src = _tools_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/agents/r.md", "OURS\n")
    _put(project, "claude-code/agents/r.append.md", "---\ntools: X\n---\nMORE\n")

    eff, _, warnings = _effective(project, src)

    assert [(w.kind, w.detail) for w in warnings] == [
        ("append_frontmatter", "WhyGraph's file has no frontmatter")
    ]
    assert eff["agents/r.md"].text == "OURS\n"
    assert eff["agents/r.md"].override == "replace"


def test_overlay_append_tools_base_without_closing_line(tmp_path: Path) -> None:
    src = _tools_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/agents/r.md", "---\ntools: Mine\nOURS\n")
    _put(project, "claude-code/agents/r.append.md", "---\ntools: X\n---\n")

    _, _, warnings = _effective(project, src)

    assert [w.detail for w in warnings] == ["WhyGraph's file has no frontmatter"]


def test_overlay_append_tools_fifty_tokens_pass(tmp_path: Path) -> None:
    src = _tools_source(tmp_path)
    project = _overlay_project(tmp_path)
    token = "x" * 200
    _put(
        project,
        "claude-code/agents/r.append.md",
        f"---\ntools: {_FIFTY}\nallowed-tools: {token}\n---\n",
    )

    eff, _, warnings = _effective(project, src)

    assert [w.detail for w in warnings] == ["WhyGraph's file has no allowed-tools"]

    _put(project, "claude-code/agents/r.append.md", f"---\ntools: {_FIFTY}\n---\n")
    eff, _, warnings = _effective(project, src)

    assert warnings == []
    assert f"tools: Read, ToolSearch, WebSearch, {_FIFTY}\n" in eff["agents/r.md"].text


def test_overlay_append_tools_marker_still_holds(tmp_path: Path) -> None:
    src = _tools_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(
        project,
        "claude-code/agents/r.append.md",
        f"---\ntools: X\n---\n{assets.BEGIN_MARKER}\n",
    )

    eff, held, warnings = _effective(project, src)

    assert [w.kind for w in warnings] == ["marker_in_text"]
    assert held == {"agents/r.md"} and "agents/r.md" not in eff


@pytest.mark.parametrize(
    ("agent", "rel", "key", "added"),
    [
        ("claude", "skills/wg-why/SKILL.md", "allowed-tools", "Bash(ls *)"),
        ("claude", "skills/wg-note/SKILL.md", "allowed-tools", "Read"),
        ("vscode", "agents/planner.agent.md", "tools", "medium/*"),
    ],
)
def test_overlay_append_tools_other_bytes_are_identical(
    tmp_path: Path, agent: str, rel: str, key: str, added: str
) -> None:
    target = agents.resolve_agent(agent)
    src = assets.packaged_assets_for(target)
    project = _overlay_project(tmp_path)
    assert target.assets_subdir is not None
    _put(
        project,
        f"{target.assets_subdir}/{assets._append_rel(rel)}",
        f"---\n{key}: {added}\n---\n",
    )

    eff, _, warnings = _effective(project, src, target)

    assert warnings == []
    before = eff[rel].bundled.split("\n")
    after = eff[rel].text.split("\n")
    assert len(before) == len(after)
    changed = [i for i, (b, a) in enumerate(zip(before, after)) if b != a]
    assert len(changed) == 1
    i = changed[0]
    assert before[i].startswith(f"{key}: ") and after[i].startswith(f"{key}: ")
    if before[i].endswith("]"):
        assert after[i] == f"{before[i][:-1]}, '{added}']"
    else:
        assert after[i] == f"{before[i]}, {added}"


def test_overlay_append_tools_install_is_stable(tmp_path: Path) -> None:
    src = _tools_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/agents/r.append.md", "---\ntools: mcp__medium__*\n---\n")
    r = project / ".claude" / "agents" / "r.md"

    result = _install(project, src)

    merged = _with_line(
        _R_AGENT, "tools:", "tools: Read, ToolSearch, WebSearch, mcp__medium__*"
    )
    assert r.read_text() == merged and r in result.written
    assert result.overrides == {r: "append"} and result.overlay_warnings == []
    assert "bases" not in _manifest(project)

    again = _install(project, src)

    assert r in again.skipped and again.needs_confirmation == []
    assert again.overrides == {r: "append"}

    shutil.rmtree(project / ".whygraph")
    fresh = _install(project, src)

    assert r in fresh.skipped and fresh.needs_confirmation == []
    assert r.read_text() == merged


def test_overlay_append_tools_error_installs_the_base(tmp_path: Path) -> None:
    src = _tools_source(tmp_path)
    project = _overlay_project(tmp_path)
    _put(project, "claude-code/agents/r.append.md", "---\ntools: a'b\n---\nMORE\n")
    r = project / ".claude" / "agents" / "r.md"

    result = _install(project, src)

    assert r.read_text() == _R_AGENT and r not in result.overrides
    assert result.overlay_warnings == [
        assets.OverlayWarning(
            ".whygraph-overrides/claude-code/agents/r.append.md",
            "append_frontmatter",
            "bad tool a'b",
        )
    ]
