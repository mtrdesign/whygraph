"""Smoke tests for the package and its MCP server.

Asserts the package imports and that the MCP server registers exactly the
tools this iteration ships. The tool names are part of the agent-callable
contract — renaming one is a public API break.
"""

from __future__ import annotations

import asyncio


def test_imports() -> None:
    from whygraph import cli  # noqa: F401
    from whygraph.mcp import server  # noqa: F401


def test_cli_registers_install_command() -> None:
    from whygraph.cli import main

    assert "install" in main.commands


def test_mcp_server_name() -> None:
    from whygraph.mcp.server import mcp

    assert mcp.name == "whygraph"


def test_mcp_server_registers_evidence_and_rationale_tools() -> None:
    from whygraph.mcp.server import mcp

    tools = asyncio.run(mcp.list_tools())
    assert {t.name for t in tools} == {
        "whygraph_evidence_for",
        "whygraph_rationale_brief",
        "whygraph_area_history",
        "whygraph_search_history",
        "whygraph_propose_note",
    }


def test_mcp_server_registers_resources() -> None:
    from whygraph.mcp.server import mcp

    resources = asyncio.run(mcp.list_resources())
    templates = asyncio.run(mcp.list_resource_templates())
    assert {r.name for r in resources} == {"whygraph_repo_overview"}
    assert {t.uriTemplate for t in templates} == {
        "whygraph://commit/{sha}",
        "whygraph://pr/{number}",
        "whygraph://issue/{number}",
        "whygraph://note/{id}",
        "whygraph://plan/{stem}",
        "whygraph://plan/{stem}/section/{n}",
    }


def test_mcp_server_registers_prompts() -> None:
    from whygraph.mcp.server import mcp

    prompts = asyncio.run(mcp.list_prompts())
    assert {p.name for p in prompts} == {
        "whygraph_pre_edit_brief",
        "whygraph_why_was_this_written",
        "whygraph_triage_commit",
    }


def test_cli_no_longer_registers_hooks_command() -> None:
    """Case 46 — the group was removed; `[scan].hooks` + `init` replaced it."""
    from whygraph.cli import main

    assert "hooks" not in main.commands
