# Wiring your editor

WhyGraph reaches your editor over **HTTP MCP**. Each project has two endpoints on the
[portal](../portal/index.md): `http://127.0.0.1:<port>/mcp/<slug>`, WhyGraph's own tools, and
`http://127.0.0.1:<port>/mcp/<slug>/code`, CodeGraph's graph tools served by the portal. You don't
write that config yourself: when you [set up a project](../portal/projects.md#set-up), you pick the
agents and the portal writes each one's entry, after showing you a preview.

## Supported agents

Two agents are supported. **Both are project-scoped** - the config file is written or merged inside
the repo, so you can commit it and every teammate's editor picks it up.

| Agent | Editor | Config file | Assets land in |
|---|---|---|---|
| `claude` | Claude Code | `.mcp.json` (repo root) | `.claude/` |
| `cursor` | Cursor (its vendor now also calls it Grok Build) | `.cursor/mcp.json` | `.cursor/` |

You can select both agents for one project, and change the set later in the project's **Settings**.

!!! note "VS Code / Copilot and Codex"
    VS Code and Codex are not supported; see [Agents that are no longer supported](../portal/agents.md#retired-agents).

## What to know

The details live on [Connecting agents](../portal/agents.md):

- the exact entry each agent gets, and why it is **safe to commit** on the default port;
- what to do after a **non-default port** (export `WHYGRAPH_PORT` for Claude Code, edit the literal port
  for Cursor);
- Claude Code's **approval prompt** for project-scoped servers;
- migrating a 1.x entry that still runs `whygraph-mcp`, which no longer exists.

## Bundled assets

Each agent also gets a small set of files that teach it how to use WhyGraph's tools;
[What gets written](../portal/agents.md#what-gets-written) lists every file.

Both agents get the notes hooks. Claude Code gets them in `.claude/settings.json`; a project with
Cursor and no Claude Code gets them in `.cursor/hooks.json`, because Cursor runs the Claude Code hooks
too and a second set would deliver every note twice. See [Cursor hooks](../portal/agents.md#cursor-hooks).

With both agents, Cursor keeps its full block (the Cursor app does not load `.claude/CLAUDE.md`) and
also gets a short note, and four read-only files that stop it from starting Claude Code's `wg-*`
agents. See [What gets written](../portal/agents.md#what-gets-written).

!!! warning "Cursor: switch the project's servers on once"
    In the Cursor app, the project's MCP servers (`whygraph` and `codegraph`) and its hooks work only
    after you switch them on once in Cursor Settings, in the MCP section. Until then the agent has no
    WhyGraph or CodeGraph tools and gets no notes from the hooks.

**Update agent files** in the project's Settings asks first about a file that you edited. The option
**Overwrite my edits too** replaces those files as well; see
[Keeping the agent files up to date](../portal/agents.md#agent-files-upgrade).

## Verify

Check the portal is running (`whygraph status`), then ask your agent to list its MCP servers - `whygraph`
and `codegraph` should both be there. Next, see how an agent [actually calls the tools](mcp-usage.md).
