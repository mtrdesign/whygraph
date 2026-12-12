"""Every ``whygraph_<tool>(...)`` argument named in the bundled assets must exist.

FastMCP's argument model ignores unknown keys, so an asset that tells an
agent to pass a parameter the tool lacks "succeeds" silently (the
``force_refresh`` defect). This reads each call-looking mention and checks
its keyword names against the tool's ``inputSchema``.
"""

from __future__ import annotations

import asyncio
import re
from importlib.resources import files

from whygraph.mcp.server import mcp

_CALL = re.compile(
    r"(whygraph_(?:evidence_for|rationale_brief|area_history|search_history|propose_note))\(([^)]*)\)"
)
_KEY = re.compile(r"(?<![\w.])([a-z_][a-z0-9_]*)\s*=")


def _asset_texts() -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    stack = [files("whygraph") / "assets"]
    while stack:
        node = stack.pop()
        for child in node.iterdir():
            if child.is_dir():
                stack.append(child)
            else:
                try:
                    out.append((str(child), child.read_text(encoding="utf-8")))
                except UnicodeDecodeError:
                    pass
    return out


def test_asset_tool_arguments_exist_in_the_tool_schemas() -> None:
    schemas = {
        t.name: set(t.inputSchema.get("properties", {}))
        for t in asyncio.run(mcp.list_tools())
    }
    bad: list[str] = []
    for name, text in _asset_texts():
        for match in _CALL.finditer(text):
            for key in _KEY.findall(match.group(2)):
                if key not in schemas[match.group(1)]:
                    bad.append(f"{name}: {match.group(1)}({key}=...)")
    assert not bad, bad


# The Core skills name a tool's arguments as code spans, not as a call (plan 66).
# wg-why names only ``intent``: the target arguments are in the tool's own
# schema, so the skill no longer repeats them (plan 67).
_SKILL_ARGS = {
    "wg-why": ("whygraph_rationale_brief", ("intent",)),
    "wg-note": (
        "whygraph_propose_note",
        ("kind", "qualified_name", "path", "area", "project_wide"),
    ),
}


def test_skill_arguments_exist_in_the_tool_schemas() -> None:
    schemas = {
        t.name: set(t.inputSchema.get("properties", {}))
        for t in asyncio.run(mcp.list_tools())
    }
    for tree in ("claude-code", "cursor"):
        for skill, (tool, names) in _SKILL_ARGS.items():
            text = (
                files("whygraph") / "assets" / tree / "skills" / skill / "SKILL.md"
            ).read_text(encoding="utf-8")
            assert f"`{tool}`" in text, (tree, skill)
            for name in names:
                assert f"`{name}" in text, (tree, skill, name)
                assert name in schemas[tool], (tool, name)


# Plan 73: Claude Code only, so not in the two-tree loop above.
_CLAUDE_ONLY_SKILL_ARGS = {
    "wg-claude-md": ("whygraph_propose_note", ()),
}


def test_claude_only_skill_tools_exist() -> None:
    schemas = {
        t.name: set(t.inputSchema.get("properties", {}))
        for t in asyncio.run(mcp.list_tools())
    }
    for skill, (tool, names) in _CLAUDE_ONLY_SKILL_ARGS.items():
        text = (
            files("whygraph") / "assets" / "claude-code" / "skills" / skill / "SKILL.md"
        ).read_text(encoding="utf-8")
        assert f"`{tool}`" in text, skill
        assert tool in schemas, tool
        for name in names:
            assert f"`{name}" in text, (skill, name)
            assert name in schemas[tool], (tool, name)


def test_force_refresh_is_in_the_rationale_schema() -> None:
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    props = tools["whygraph_rationale_brief"].inputSchema["properties"]
    assert "force_refresh" in props
