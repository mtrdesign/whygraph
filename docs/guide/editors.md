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
| `cursor` | Cursor | `.cursor/mcp.json` | `.cursor/` |

You can select both agents for one project, and change the set later in the project's **Settings**.

!!! note "VS Code / Copilot and Codex"
    Versions before 2.11 also wired VS Code (GitHub Copilot) and OpenAI Codex. That support is
    withdrawn, and it returns in a later release. A project that still has the wiring WhyGraph wrote
    for them gets it **removed** the next time you set it up or run **Update agent files**: the MCP
    entries, the installed files and the block in `AGENTS.md` or `.github/copilot-instructions.md`. A
    file that you edited, or that git tracks, asks first, and text of yours outside WhyGraph's markers
    stays. An entry that you wrote by hand is kept. To keep the old wiring, stay on 2.10.0. See
    [Upgrading](../portal/upgrading.md).

## What to know

The details live on [Connecting agents](../portal/agents.md):

- the exact entry each agent gets, and why it is **safe to commit** on the default port;
- what to do after a **non-default port** (export `WHYGRAPH_PORT` for Claude Code, edit the literal port
  for Cursor);
- Claude Code's **approval prompt** for project-scoped servers;
- migrating a 1.x entry that still runs `whygraph-mcp`, which no longer exists.

## Bundled assets

Each agent gets a small set of files that teach it how to use WhyGraph's tools. Re-initializing leaves
your existing files alone; **Update agent files** in the project's Settings updates the ones you did
not edit.

| | Claude Code | Cursor |
|---|---|---|
| Always-on block | `.claude/CLAUDE.md` | `.cursor/rules/whygraph.mdc` (`alwaysApply: true`) |
| Skills `wg-why` and `wg-note` | `.claude/skills/` | `.cursor/skills/`, **only when Claude Code is not selected** |

Cursor also reads `.claude/skills/`, so with both agents selected the skills are installed once, for
Claude Code, and Cursor uses them from there. The block carries the CodeGraph usage guidance (prefer
the portal's `codegraph_*` tools over grep) and the WhyGraph rules, and the skills are described in
[Planning a change](planning.md#working-with-an-agent). Your own content in `CLAUDE.md` is preserved;
the block is added below it.

Claude Code also gets two [hooks](../portal/agents.md#claude-code-hooks) that put the team's
confirmed notes in front of the agent.

## Verify

Check the portal is running (`whygraph status`), then ask your agent to list its MCP servers - `whygraph`
and `codegraph` should both be there. Next, see how an agent [actually calls the tools](mcp-usage.md).
