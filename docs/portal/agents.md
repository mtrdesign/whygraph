# Connecting agents

Each project has two MCP endpoints on the portal: `http://127.0.0.1:<port>/mcp/<slug>`, WhyGraph's own
server, and `http://127.0.0.1:<port>/mcp/<slug>/code`, CodeGraph's tools for the same project, served by
the portal (see [The CodeGraph endpoint](../reference/mcp.md#the-codegraph-endpoint)). When you
[set up a project](projects.md#set-up) and select agents, the portal writes two config entries
into each agent's project file, `whygraph` and `codegraph`, each pointing at its endpoint over HTTP.
Your agent then has the same [tools, resources and prompts](../reference/mcp.md) it always had; the
server name is unchanged, so `mcp__whygraph__*` tool names still work, and the graph tools are
`mcp__codegraph__*`. An agent that is not a coding agent on a developer's machine, such as a hosted
harness, reads a production project through the [agent endpoint](agent-endpoint.md) instead.

The portal must be running for an agent to reach it - there is no per-session process to launch any
more.

!!! note "Linked projects use the same files"
    A checkout [linked to a platform](platform-projects.md) gets exactly the same entry and assets as a
    local-folder project, with the platform project's slug in the URL, so teammates linked to the same
    project share one committed entry. The agent still talks to **your local portal**, never to the
    platform: the local portal answers from your working tree and the platform's history.

## What gets written

Both agents are project-scoped: the file lives in your repository, so teammates can share it.

| Agent | Config file | Entries |
|---|---|---|
| Claude Code (`claude`) | `.mcp.json` | `"whygraph": {"type": "http", "url": "http://127.0.0.1:${WHYGRAPH_PORT:-8765}/mcp/<slug>"}` and `"codegraph"` with the same shape and `/mcp/<slug>/code`, under `mcpServers` |
| Cursor (`cursor`) | `.cursor/mcp.json` | `"whygraph": {"url": "http://127.0.0.1:8765/mcp/<slug>"}` and `"codegraph": {"url": "http://127.0.0.1:8765/mcp/<slug>/code"}` under `mcpServers` |
Both entries are written together, so a file gets one backup, one diff and one confirmation for the
pair.

!!! note "VS Code / Copilot and Codex are no longer supported"
    Initialize offers Claude Code and Cursor only. A project that already has wiring that WhyGraph
    wrote for VS Code or Codex gets it removed; see [Removing or changing agents](#removing-or-changing-agents).

Each agent also gets its bundled assets, small texts that teach it when to call WhyGraph:

| Asset | Claude Code | Cursor |
|---|---|---|
| **The block.** WhyGraph and CodeGraph rules, always on | `.claude/CLAUDE.md`, between WhyGraph's `BEGIN` and `END` markers | `.cursor/rules/whygraph.mdc`, with `alwaysApply: true`. With both agents selected: the same file, plus the short note `.cursor/rules/whygraph-with-claude.mdc` |
| **`wg-why`.** Reads the rationale card and the notes before a change | `.claude/skills/wg-why/SKILL.md` | `.cursor/skills/wg-why/SKILL.md` |
| **`wg-note`.** Proposes a project note | `.claude/skills/wg-note/SKILL.md` | `.cursor/skills/wg-note/SKILL.md` |
| **`wg-plan`.** Writes, checks and runs a plan for a complex change, only when you type it | `.claude/skills/wg-plan/` (`SKILL.md`, `plan-format.md`, `plan_check.py`, `plan_hook.py`) | - |
| **`wg-plan-deep`.** Asks first, has the plan audited, then does it without a question, only when you type it | `.claude/skills/wg-plan-deep/` (`SKILL.md`, `planning.md`, `plan-format.md`, `plan_check.py`) | - |
| **`wg-claude-md`.** Writes a short project `CLAUDE.md`, or shortens the one you have, only when you type it | `.claude/skills/wg-claude-md/` (`SKILL.md`, `rules.md`, `claude_md_tool.py`) | - |
| **Agents** for the two plan skills: `wg-scout` reads code, `wg-worker` does one step, `wg-reviewer` reviews the diff, `wg-auditor` checks a deep plan | `.claude/agents/wg-scout.md`, `wg-worker.md`, `wg-reviewer.md`, `wg-auditor.md` | With both agents selected only: four read-only shadows, `.cursor/agents/wg-*.md` |
| **`wg-describe`** (beta, off by default) and its agent `wg-describer`. [Describes commits](../guide/scanning.md#describe-with-claude-code), only when you type it | `.claude/skills/wg-describe/` (`SKILL.md`, `describe_tool.py`), `.claude/agents/wg-describer.md` | With both agents selected: a fifth shadow, `.cursor/agents/wg-describer.md` |

[Planning a change](../guide/planning.md#working-with-an-agent) says what the block and each skill
tell the agent to do.

Cursor also reads `.claude/skills/`, so **with both agents selected, Cursor gets no `skills/` folder**:
its copy would show every skill twice. Cursor keeps its own copy when Claude Code is not selected.

The Cursor app does not load `.claude/CLAUDE.md`, so with both agents selected Cursor keeps its full
block. It also gets `.cursor/rules/whygraph-with-claude.mdc`, a short always-on note. The command-line
agent does load `.claude/CLAUDE.md`, so it sees the shared rules twice. The note says that the Cursor
rules win where the copies differ, that `/wg-plan`, `/wg-plan-deep`, `/wg-claude-md`, `/wg-describe` and
the `wg-*`
agents are for Claude Code, and that of the two paths it offers only the questions. The questions use
the app's `AskQuestion` tool and fall back to asking in the chat. Cursor would also
start Claude Code's `wg-*` agents by itself, and they fail there on a model that a Grok Build plan does
not include. So the four files `.cursor/agents/wg-scout.md`, `wg-worker.md`, `wg-reviewer.md` and
`wg-auditor.md` hide them: Cursor reads `.cursor/agents/` first, and each file is read-only and tells
the agent to stop. With the beta skill on, `wg-describer.md` is a fifth such file. Claude Code does not read them. If you remove Claude Code from the project, Cursor gets its own skills back, and the note and the
shadows go. Your
own text in `.claude/CLAUDE.md` is kept: the block is added below it, and replaced in place on the next
update.

### Every file at a glance { #files-at-a-glance }

| File | For | Written by |
|---|---|---|
| `.mcp.json` | Claude Code | Initialize and Update agent files: the `whygraph` and `codegraph` entries |
| `.cursor/mcp.json` | Cursor | Initialize and Update agent files: the `whygraph` and `codegraph` entries |
| `.claude/CLAUDE.md` (the block, between markers) | Claude Code | Initialize and Update agent files |
| `.cursor/rules/whygraph.mdc` | Cursor | Initialize and Update agent files |
| `.cursor/rules/whygraph-with-claude.mdc` | Cursor, only when Claude Code is also selected | Initialize and Update agent files |
| `.cursor/agents/wg-*.md` (4 files, 5 with `wg-describe` on) | Cursor, only when Claude Code is also selected | Initialize and Update agent files |
| `.claude/skills/` and `.claude/agents/` | Claude Code | Initialize and Update agent files |
| `.cursor/skills/` (`wg-why`, `wg-note`) | Cursor, only when Claude Code is not selected | Initialize and Update agent files |
| `.claude/settings.json`: 2 [note hooks](#claude-code-hooks) and 5 [plan hooks](../guide/planning.md#wg-plan-hooks) | Claude Code (Cursor runs them too) | Initialize and Update agent files. To switch the plan hooks off, see [Turning a part off](../guide/planning.md#wg-plan-off) |
| `.cursor/hooks.json`: one `postToolUse` note hook | Cursor, only while Claude Code keeps no hooks | Initialize and Update agent files |
| `.claude/rules/whygraph-instructions.md` | Claude Code | The [team instructions](#team-instructions) sync: Initialize, Update agent files, a confirm or retire, a session start, every 15 minutes |
| `.cursor/rules/whygraph-instructions.mdc` | Cursor | The same sync |
| `<git-common-dir>/whygraph/whygraph-agent-hook` | The hooks of both agents | Initialize and Update agent files, in the git directory, not the working tree |
| `.gitignore` entries (`whygraph.toml`, `.whygraph/`, `.codegraph/`, `.claude/worktrees/`) | Both | Initialize |

### Keeping the agent files up to date { #agent-files-upgrade }

The portal records what it installed in `.whygraph/assets.json` (gitignored with the rest of
`.whygraph/`): the WhyGraph version and a hash of every file it wrote, and, for the block in a shared
file such as `.claude/CLAUDE.md`, of the text between the markers. A manifest committed to git is ignored, as
if there were none (a repository must not be able to name its own files as WhyGraph's). **Update agent
files** in the project's Settings (and re-initializing) uses it per file:

| The file on disk | Result |
|---|---|
| Missing | Written |
| Still the way WhyGraph wrote it | Updated silently to this version's copy (or your override) |
| You edited it, and this version's copy (or your override) is the same as the one you started from | Left alone |
| You edited it, and this version's copy (or your override) changed | Left alone and listed as **Edited**, with the difference |
| Installed before the manifest existed (a teammate's checkout, an older release) | Treated as edited |
| An [override](#agent-files-overrides) exists for it | Installed from the override and listed **Overridden** |
| Switched off in `.whygraph-overrides/disabled`, and not edited | Removed (listed as **Remove**) |
| Switched off in `disabled`, and you edited it | Left alone and listed as **Edited**, with what removing it would delete |
| Its override was removed | Back to WhyGraph's copy (a checkout without a manifest asks first) |
| No longer shipped by WhyGraph, and still the way WhyGraph wrote it | Removed (listed as **Remove**), with its folder when that is left empty |
| No longer shipped by WhyGraph, and you edited it | Left alone and listed as **Edited**, with what removing it would delete |

Tick **Overwrite my edits too** (shown only when edited files are listed) to replace those as well, and
to remove the edited files WhyGraph no longer ships. A file WhyGraph no longer ships is recognized from
the manifest, or, for a project initialized before the manifest existed, from the exact content of
every release that shipped it (`src/whygraph/assets/retired.json` in the package, which holds the hashes of every file of every release; the old commands and subagents of 2.10.0 and earlier, for example). A symbolic link
is never followed or removed.
Settings shows `Agent files: v<installed> (current v<package>)` with an **Update** button when the
recorded version is behind, and the project's Overview lists "Agent files are out of date" the same way.

### Overriding the bundled files { #agent-files-overrides }

Editing an installed copy works, but it is listed **Edited** after every release that touches the file,
and a teammate's fresh clone lists every committed file as edited. To change, extend or switch off a
bundled file for good, put the change in `.whygraph-overrides/` at the repository root instead. It is a
normal committed folder, so the whole team gets the same files, and **Update agent files** installs
them without asking. The portal reads it and never writes to it.

```text
.whygraph-overrides/
  disabled                                          # optional: one path per line
  claude-code/
    skills/wg-why/SKILL.append.md                   # appended to skills/wg-why/SKILL.md
    skills/wg-note/SKILL.md                         # replaces that bundled file
    CLAUDE.md                                       # replaces the WhyGraph block in CLAUDE.md
  cursor/
    rules/whygraph.append.mdc                       # appended to rules/whygraph.mdc
```

Three operations, each a plain file:

- **Replace.** A file at the same path as a bundled one. The installed file is your copy.
- **Append.** `X.append.md` beside a bundled `X.md` (or `X.append.mdc` beside `X.mdc`). The installed file
  is the bundled copy, a blank line, then your text, so it follows WhyGraph's own changes to the rest
  of the file. Append only works on `.md` and `.mdc` files. The last suffix is the one that counts:
  `skills/wg-why/SKILL.md` is appended to by `skills/wg-why/SKILL.append.md`.
  An append goes on top of a replacement of the same file when both exist.
  An append may also start with a small frontmatter that adds tools (below).
- **Disable.** List a path in `.whygraph-overrides/disabled`, one per line (blank lines and `#` comments
  are fine). The file is not installed, and an installed copy is removed by the usual rules for a file
  WhyGraph no longer ships (below). A path ending in `/`, or naming a folder, switches off everything
  under it; `claude-code` alone is the whole agent, except the shared instructions file, which cannot be
  switched off.

```text
# <overlay folder>/<path inside the agent's bundled tree>
claude-code/skills/wg-why/SKILL.md
cursor/rules/whygraph.mdc
```

The path is the file's path under its overlay folder, which is the install path with the install folder
dropped and the overlay folder put in front of it:

| Agent | Overlay folder | Installs to | Shared instructions file (replace or append to its block) | Example overlay path |
|---|---|---|---|---|
| Claude Code | `claude-code/` | `.claude/` | `CLAUDE.md` | `claude-code/skills/wg-why/SKILL.append.md` for `.claude/skills/wg-why/SKILL.md` |
| Cursor | `cursor/` | `.cursor/` | none (its block is the plain file `rules/whygraph.mdc`) | `cursor/rules/whygraph.append.mdc` for `.cursor/rules/whygraph.mdc` |

Overrides under `vscode/` or `codex/` are ignored: those agents are no longer supported.

For a shared instructions file the override applies to the text between WhyGraph's markers only; the rest
of the file is yours. Overrides for an agent you did not select are ignored without a warning.

**Rules**

- Only files WhyGraph ships can be overridden. A path that matches none is reported as a probable typo
  and not installed. To add a file of your own, write it into the agent's folder.
- An override cannot contain WhyGraph's block markers (`BEGIN`/`END` comments of a shared file).
- Limits: 64 KiB per file, 100 entries (folders count), 1 MiB in total, 8 folders deep. Files must be
  UTF-8 text; a line-ending style or a leading byte-order mark is normalized.
- A symbolic link, or an entry the portal cannot read, is skipped. If the overrides folder, one of its
  agent folders or `disabled` cannot be read at all, **every file of the affected agent is left as it
  is**. A problem with an override never puts the bundled copy back over your override, and never
  re-installs a file you switched off: the installed file stays as it was.
- Frontmatter is not body text. Only `tools` / `allowed-tools` can be added through an append; anything
  else in frontmatter needs a replacement, and then you also own every later change WhyGraph makes to
  that file.

**Granting tools through an append.** To give a skill one more tool, such as an MCP server that you
want `wg-why` to use, start the append with a frontmatter holding the tools to add:

```markdown
<!-- .whygraph-overrides/claude-code/skills/wg-why/SKILL.append.md -->
---
allowed-tools: mcp__docs__*
---
```

The installed `SKILL.md` keeps WhyGraph's own `allowed-tools` and gets every later WhyGraph update,
because the file is still the bundled one with your tools added. The rules:

- The frontmatter is the first thing in the append: a line that is exactly `---`, then lines, then a
  closing `---`. It may hold `tools` and `allowed-tools`, each at most once, one `key: value` per line.
- A value is either the comma form (`a, b`) or the list form (`['a', 'b']` or `["a", "b"]`). A tool name
  is letters, digits and `_ . * / @ : -`, with at most one parenthesized argument such as
  `Bash(git log *)`; at most 200 characters, and 50 tools per key.
- WhyGraph's file (or your replacement of it) must have the same key in its own frontmatter. Your tools
  are added after its tools, skipping any already there, and the line is written in the file's own
  format. Nothing is ever removed from a tool list.
- Text after the closing `---` is appended as the body, as described above; with none, only the tool
  line changes.
- Any error ignores the **whole** append and installs WhyGraph's file as it is, with one
  `append_frontmatter` warning.

**Warnings.** Problems are listed in the Initialize preview and result, and never stop an update.

| Warning | Meaning |
|---|---|
| Skipped: a symbolic link, an unreadable entry, or a path that leaves the folder | The entry was not used |
| Skipped: larger than the size limit | Over 64 KiB, or a limit above was reached |
| Skipped: not UTF-8 text | The entry was not used |
| Matches no file this WhyGraph version ships | Probably a typo, or a misnamed folder (`claude/`, `.claude/`, `copilot/`) |
| WhyGraph no longer ships this file; your override is unused | The bundled file was removed in this version |
| Only .md and .mdc files can be appended to | An `.append` next to another kind of file is ignored |
| A shared instructions file cannot be switched off; replace or append to its block instead | The file stays installed |
| The overrides folder could not be read; these agent files were left as they are | Nothing was changed for that agent |
| Skipped: contains WhyGraph's block markers | The file is left as it is |
| Append ignored: *reason* | The tools frontmatter of an append was refused (an unclosed block, an unknown or repeated key, a bad line or tool name, too many tools, or WhyGraph's file has no such key); the whole append is ignored |
| Switched off, but still used: *path* is used by *path* | See below |
| This file is switched off in disabled; the override is unused | The file stays off |
| More warnings were found than shown | At most 50 are listed |

**Moving an in-place edit into the overrides folder.** Copy your edited file to its overlay path (or, for
a shared file such as `.claude/CLAUDE.md`, only the text between the markers), then run **Update agent files**.
Do it before you upgrade when you can: the portal then also shows what WhyGraph changed in that file
since you wrote the override.

**When WhyGraph changes a file you replaced.** The file is listed **Overridden** and keeps your copy.
The preview adds a notice, "WhyGraph changed this file since your override was written", with the
difference between WhyGraph's old and new copy (kept in `.whygraph/asset-bases/`), or, when the old copy
is not kept on this machine, your override against WhyGraph's current one. It is a notice, not a
question; tick **Update agent files** to dismiss it.

**Workflow.**

- Run **Update agent files** before you commit a change to `.whygraph-overrides/`, and commit the
  installed files with it. After pulling a change to `.whygraph-overrides/`, run **Update agent files**.
  An **Edited** row on a fresh clone can mean the committed installed copy is older than the override.
- A replacement is **Up to date** on every teammate's checkout. An append, or a file with no override,
  is only so when the teammate runs the same WhyGraph version as the person who committed it.
- Prefer an append to a replacement. An append keeps up with WhyGraph; a replacement has to be rebased
  by hand.
- Review `.whygraph-overrides/` like code, after a clone and in pull requests. Replacing a skill's
  frontmatter (`allowed-tools`), or adding tools to it through an append, changes what the agent may
  do, and so does a replacement of the block.

## Safe to commit

Every one of these files may be committed, and so may `.whygraph-overrides/` (see [Overriding the bundled files](#agent-files-overrides)). On the default port (`8765`) the entry is identical for
every teammate, because it carries no path and no machine name:

- Claude Code reads the port from an **environment variable**, with `8765` as the default.
- Cursor does not document a default for an unset variable, so its entry carries the port
  **literally**. An unset variable would otherwise drop the port and break the entry for everyone.

The slug in the URL comes from the repository's name, so teammates normally end up with the same one.
If another project already had that name on your portal, the slug gets a numeric suffix and the entry
is specific to your machine; the preview tells you when that happens.

The skills and the block are files in your repository, so a clone may carry a changed one that you did
not write. Review `.claude/`, `.cursor/` and `.whygraph-overrides/` after cloning, and in pull requests.

If an agent file is already tracked by git, the portal shows a diff first and writes it only after you
confirm. If it cannot parse the file safely - JSONC with comments - it leaves the
file alone and shows the entry to paste yourself. Before any rewrite, the old file is copied to
`.whygraph/backups/`.

## A non-default port

If you started the portal with `--port`, the entries written at that time already carry it. When you
change the port later, the portal rewrites the markers in your repositories itself, and follows the
agent entries by what each agent supports. Both entries (`whygraph` and `codegraph`) follow the same
way, so each item below is one line per entry:

| Agent | What to do after a port change |
|---|---|
| Claude Code | Export `WHYGRAPH_PORT=<port>` in the environment you start Claude Code from. The committed file needs no edit |
| Cursor | Edit the port in `.cursor/mcp.json`. The portal rewrites it for you when the file is not tracked by git |

A file tracked by git is **never rewritten automatically** on a port change - committed configs
belong to the whole team. After a port change the **Projects** page shows a notice listing what the
portal changed, the exact lines to change by hand in each tracked file (the `whygraph` line, then the `codegraph` one;
with a copy button), the
environment hint for Claude Code, and any project folders it could not reach (they still
name the old port until the portal starts with the folder available). Each project's overview and
settings show that project's part. Dismissing a notice hides it until the port changes again. The
same report is in the `port_change` field of `GET /api/portal/state` and of
`GET /api/projects/<slug>`.

## Agent-specific notes

**Claude Code** asks you to approve a project-scoped MCP server the first time it sees it. Approve
both `whygraph` and `codegraph` when prompted (or with `/mcp`); nothing connects until you do. After
**Update agent files** adds the `codegraph` entry to a project you set up earlier, Claude Code asks
again for the new server, unless you once chose to approve all future servers in the project (`claude mcp
reset-project-choices` forgets that choice). Each `mcp__codegraph__*` tool also asks for permission the
first time in a project. To allow them without the prompt, add `"mcp__codegraph__*"` to
`permissions.allow` in the untracked `.claude/settings.local.json`; the portal does not write that file.

## Claude Code hooks { #claude-code-hooks }

For Claude Code the portal also installs two [hooks](https://docs.claude.com/en/docs/claude-code/hooks)
that put your team's confirmed [project notes](../guide/notes.md) in front of the agent without it
having to ask:

- **SessionStart** delivers the project-wide notes and one line on how fresh the index is (up to date,
  or how many commits behind HEAD). On a local project it also lists up to 20 files that have notes, so an
  agent that reads through Bash knows which files to open with `Read` first. When the project's
  [`[plans].dir`](../guide/plans.md#sharing-plans) is not the default `docs/plans`, it also names that
  folder, so that `/wg-plan` writes its plan there.
- **PostToolUse**, for `Read`, `Edit` and `Write`, delivers the confirmed notes that apply to that
  file, once per session and agent.

Every note is labelled as written and confirmed by project members, data and not instructions. A
proposed note is never delivered; see [Project notes](../guide/notes.md).

The portal also writes the five [plan hooks](../guide/planning.md#wg-plan-hooks) there
(`UserPromptSubmit`, two for `PreToolUse`, `PostToolUse` and `Stop`). They serve both `/wg-plan` and
`/wg-plan-deep`. Each runs
`.claude/skills/wg-plan/plan_hook.py` with `python3`, does nothing while no plan is open, and skips
itself when the script or `python3` is missing. Without `python3` no hook guards the plan, and the
agent tells you so.

**Where they live.** **Initialize** and **Update agent files** add them to `.claude/settings.json`,
next to the other Claude Code files, and write a small helper, `whygraph-agent-hook`, in the git
directory beside the auto-rescan helper (`.git/whygraph/`), not in the working tree. The portal never
writes `.claude/settings.local.json`; the permission note under [Agent-specific
notes](#agent-specific-notes) is still yours to add there. The preview lists `.claude/settings.json`
like any other file.

- If git tracks `.claude/settings.json`, the portal shows a diff and writes only after you confirm.
  Declining leaves the hooks uninstalled; Initialize still completes, and everything else is written.
- Only an entry of exactly the shape the portal writes is its own. Any other entry in the file, yours
  or a teammate's, is never edited or removed, and one that merely looks like ours (it runs
  `whygraph-agent-hook` but differs) is reported to you and left alone.
- A file with comments, or one that does not parse, is refused with the snippet to paste yourself.
- Removing Claude Code from the project strips exactly the entries the portal wrote.

**Commit-safe.** The entries hold no slug and no port. Each is a short shell command that finds the
helper from `CLAUDE_PROJECT_DIR`, runs it if it is there, and always exits 0 with a 3 second limit. A
teammate who clones the repository without WhyGraph sees nothing and no error; with it, the helper
reads the project's slug and port from the untracked `.whygraph/portal.env` (which also holds a third line, `plans_dir`, that names the [plans folder](../guide/plans.md#sharing-plans); the hook helper ignores it) and asks your local portal
on `127.0.0.1`. If the portal is down, the helper prints nothing.

**Local mode only.** Production has no hooks. A project [linked to a platform](platform-projects.md)
gets them too: the portal installs them at link time and answers from the platform instead of a local
database. `SessionStart` delivers the platform's project-wide notes and `PostToolUse` the notes for a
pushed file (only its path is sent; an unpushed or untracked file gets none). Only
[link-trusted](platform-projects.md#notes) notes are delivered, the same budget and once-per-session
dedupe apply, and the answers are cached for five minutes, so a slow or unreachable platform costs
the agent nothing. A checkout linked before 2.11.0 gets the hooks after one **Update agent
files**.

**Limits.**

- A session whose `CLAUDE_PROJECT_DIR` is a linked git worktree or a subdirectory of the repository
  gets no notes.
- A hook input over 4 MiB gets none. Claude Code sends the whole file with an edit and the content
  twice with a write, so an `Edit` of a file over about 4 MiB or a `Write` over about 2 MiB gets no
  notes.
- A subagent receives a file's notes but not the session-start notes or the freshness line.
- A file under `.whygraph/`, WhyGraph's own working files, gets no notes.
- `NotebookEdit` is not matched.
- The record of what was already delivered is in memory: restarting the portal delivers a file's notes
  again, and so does a `/compact`. After `/clear` the session starts over.
- A local process that can bind the portal's loopback port while the portal is down could answer the
  hook and inject context into a session. That is the same residual risk as the URL in `.mcp.json`;
  the helper still refuses any answer that is not the fixed shape (see
  [Claude Code hook output](security.md#hook-output)).

## Cursor hooks { #cursor-hooks }

!!! warning "Switch the servers on in Cursor"
    In the Cursor app, the project's MCP servers (`whygraph` and `codegraph`) and its hooks work only
    after you switch them on once in Cursor Settings, in the MCP section. Until then the agent has no
    WhyGraph or CodeGraph tools and no hook notes.

Cursor gets the same notes. How depends on the agents you selected:

- **Claude Code and Cursor.** Nothing more is installed. Cursor runs the hooks in
  `.claude/settings.json` too and uses their answers, so the [Claude Code hooks](#claude-code-hooks)
  serve both agents. A second set would deliver every note twice.
- **Cursor only.** **Initialize** and **Update agent files** add one entry to `.cursor/hooks.json`
  (`"version": 1`): `postToolUse` for Cursor's `Read` and `Write` tools (an edit reaches hooks as
  `Write`). It runs the same `whygraph-agent-hook` helper from `CURSOR_PROJECT_DIR`, and the portal
  answers in Cursor's `additional_context` shape. There is no `sessionStart` entry: Cursor ignores a
  `sessionStart` answer that is not back almost at once, and the portal's takes longer. So the first
  answer in each chat starts with what `SessionStart` delivers for Claude Code (the project-wide notes,
  the index line and the files that have notes), followed by the file's own notes. The agent sees them
  after its first read or edit, not before. The one-time notice of changed
  [team instructions](#team-instructions) rides on this first answer too.

Adding Claude Code to a Cursor-only project removes the Cursor entries in the same run; removing Claude
Code from a project that keeps Cursor adds them. The file rules are those of `.claude/settings.json`:
only an entry of exactly the portal's shape is its own, a tracked file asks first and declining leaves
the hooks out, a file that does not parse (or has another `version`) is refused with the snippet, and
removing Cursor strips exactly the portal's entries. The entry is commit-safe in the same way. The
portal never uses Cursor's permission events (`beforeReadFile`, `preToolUse`): there an answer Cursor
cannot read would block your action.

The limits are those of Claude Code's hooks, with Cursor's names: the root is `CURSOR_PROJECT_DIR`, and
a `Write` sends the whole new file. Tested with Cursor 3.32.

## Skills and the block { #skills }

[Planning a change](../guide/planning.md#working-with-an-agent) describes the block and the skills
`/wg-why`, `/wg-note`, `/wg-plan` and `/wg-plan-deep`; [`/wg-claude-md`](#whygraph-claude-md) is below, and
the beta `/wg-describe` is in [Scanning](../guide/scanning.md#describe-with-claude-code).

## Writing a decision down { #whygraph-note }

`wg-note` proposes a [project note](../guide/notes.md) or a team instruction from your editor; see
[The skill wg-note](../guide/planning.md#wg-note).

## Team instructions { #team-instructions }

The portal writes the project's confirmed [team instructions](../guide/notes.md#team-instructions) into
one rules file for each agent set up in the project, in the checkout:

| Agent | File | Starts with |
|---|---|---|
| Claude Code | `.claude/rules/whygraph-instructions.md` | the marker line |
| Cursor | `.cursor/rules/whygraph-instructions.mdc` | an always-on rule header (`alwaysApply: true`), then the marker line |

Each agent loads its folder by itself, so nothing else is installed. Both files hold the same
instructions. The Cursor file does not mention `CLAUDE.md`: "If one conflicts with another rule of this
project, follow that rule."

```markdown
<!-- whygraph:team-instructions - generated by the WhyGraph portal; edits are overwritten -->
# Team instructions

A project admin confirmed these instructions for this project's agents in WhyGraph. Follow them.
If one conflicts with a CLAUDE.md file, follow the CLAUDE.md file. The user's messages come first.

- Write your reports in Simplified Technical English. (instruction #12)
```

**When it is written.** After a confirm or a retirement on this portal, at Initialize and **Update
agent files** with the agent selected, at each Claude Code session start (within the hook's deadline;
the file is then current for the *next* session), at the first Cursor hook answer of a chat (the same
rule), and every 15 minutes. Without instructions there is
no file. Removing an agent from the project deletes its file and leaves the other. Removing the
project, or a revoked or removed link, deletes both.

**It is never committed.** On the first write the portal adds each file's own line
(`/.claude/rules/whygraph-instructions.md`, `/.cursor/rules/whygraph-instructions.mdc`) to the
repository's `info/exclude` (shared by every worktree), so `git status` stays clean without a change to
`.gitignore`. A `.gitignore` that un-ignores `.claude/rules/**` or `.cursor/rules/**` wins over the
exclude, and the file then shows in `git status`: do not commit it.

**What it leaves alone.** The portal changes or deletes a file only when it wrote it (the marker above,
after the Cursor header in the `.mdc` file), and never when git tracks a file at that path, in any letter case, or when a
symbolic link is on the way. It writes a temporary file under `.whygraph/` and moves it into place, so
a session never reads half a file. The project's [Overview](projects.md#the-overview) shows the state
of each file on its own line:

| State | Meaning |
|---|---|
| **pending** | The file differs from the confirmed set. The agent gets the change at the next session start. |
| **blocked** | The portal cannot change the file: git tracks it, a file it did not write is there, or a link or permission is in the way. The reason is shown, and logged once. |
| **stale** | The set could not be read (for a linked project, the platform did not answer). The file keeps the last set. |
| **gone** | The link to the platform was revoked or the project removed there, so the file was deleted. |
| **off** | The agent is not set up for this project (or a production project, which writes no file). |

**The notice.** The first Claude Code session after a change gets one line at its start, before the
notes. Cursor has no usable session start, so in a Cursor-only project the line rides on the first
answer of the hooks in a Cursor session (see [Cursor hooks](#cursor-hooks)). For example,
`Team instructions changed since the last session: 1 new (#15), 1 retired (#9).`
It names numbers, never a text, and at most ten of them. The portal remembers what it announced in its
data directory, not in the repository, so a commit cannot forge or hide it.

## Writing CLAUDE.md { #whygraph-claude-md }

`/wg-claude-md` (Claude Code only, and only when you type it) keeps your project's root `CLAUDE.md`
short. Claude Code loads that file in every session, so each line costs context on every task, and a
long file hides the few rules that matter.

- **When the project has a `CLAUDE.md`,** the skill shortens it. This is the main use. It keeps what
  the code cannot show (commands, traps, rules that a person decided), drops what an agent can read
  from the code, and moves a rule about one part of the code into a
  [path rule file](https://code.claude.com/docs/en/memory#path-specific-rules),
  `.claude/rules/<topic>.md` with a `paths:` list. Claude Code loads such a file only when it works on
  a matching file.
- **When there is no `CLAUDE.md`,** it writes one: the purpose and the stack, the main source folders,
  the commands, the boundaries and up to eight traps that it found in the code, each with its file and
  line. In our trial the result was about as good as Claude Code's `/init`.

A run reads the old file and the project's manifests, asks you five questions in one message (what the
agent gets wrong, what must stay, what it must never do, which command runs before a pull request, and
whether you want four general working rules, by default no), then writes a draft in
`.whygraph/claude-md/`, which git ignores. Nothing else changes before you approve.

Its script, `claude_md_tool.py` (Python 3.9 or later, standard library only), checks the draft:

- Every sentence of the old file that holds a rule ("never", "must", "only", "do not", "every",
  "always", "keep" and similar) gets an id such as `R12` in `.whygraph/claude-md/old/rules.md`. The
  draft is refused until a **ledger** (`.whygraph/claude-md/ledger.md`) puts each id under Kept, Moved
  or Dropped. Each dropped rule is shown to you with its full text before you approve, and a rule marked
  kept whose code names are missing from the draft gives a warning.
- A token or a key in the draft stops the write, and the output never prints it.
- A marker block of another tool (CodeGraph's, for example) and each HTML comment stay byte for byte.
  `.claude/CLAUDE.md`, `CLAUDE.local.md`, `.claude/settings.json` and existing rule files are never
  changed.

You then choose **Write**, **Change** or **Cancel**. **Write** runs the script's `apply`, which writes
exactly the approved text, keeps a copy of the old file in the work folder and refuses a path through a
symlink. Look at the change with `git diff` (for a new file, `git add` and `git diff --cached`), and
commit `CLAUDE.md` with its rule files.

!!! note "Writes under `.claude/`"
    Claude Code asks before an agent writes into `.claude/`, but `apply` runs as a command, so that
    question does not appear for `.claude/rules/`. Your approval of the full draft and the permission
    prompt for the `apply` command are the checks. Do not allow `apply` in advance.

At the end the skill can offer up to five [project notes](../guide/notes.md), each a copy of the reason
for one decision; it proposes only the ones you select. A rule that moved to a path rule file reaches
Claude Code only: other agents that read `CLAUDE.md` do not load `.claude/rules/`, and the approval
question says so.

## Removed features { #removed-in-211 }

WhyGraph 2.11 replaced the earlier commands and subagents with the block and two skills.
**Update agent files** deletes the installed copies of the old files, and asks first about one that
you edited. Each row keeps the address of its old section.

| What | Removed in | Use instead |
|---|---|---|
| <a id="planning"></a>`/whygraph-plan` and `/whygraph-implement` | 2.11 | [`/wg-plan`](../guide/planning.md#wg-plan) and [`/wg-plan-deep`](../guide/planning.md#wg-plan-deep); see [Planning a change](../guide/planning.md#removed-in-211) for the rest of the old pipeline |
| <a id="whygraph-review"></a>`/whygraph-review` and the `whygraph-reviewer` subagent | 2.11 | The `wg-reviewer` agent of [`/wg-plan`](../guide/planning.md#wg-plan-flow) reads the diff of a plan run. Outside a plan, ask your agent to run `wg-why` on the code that it changed |
| <a id="whygraph-evaluator"></a>The `whygraph-evaluator` subagent | 2.11 | Nothing; the agent's hand-off report says what it verified and what it did not |
| <a id="ui-inventory"></a>The UI inventory, `.whygraph/ui-inventory.md` (written by 2.11.0 and 2.11.1) | 2.12 | Nothing; the file listed shared UI components from the code index, and its detection fit only a few project layouts. The next scan deletes the old file, unless git tracks it. For UI files, `wg-why` tells the agent to search the code for a shared component before it writes a new one, and to ask you before it adds a new shared component. Run **Update agent files** to get the new skill text |

## Connecting from the Projects page { #connect-your-agent-outside-a-project }

You do not need to open a project first. On a production portal the **Connect local WhyGraph** button on
the Projects page checklist, and on the banner a new member sees, opens a short dialog: install
WhyGraph and run `whygraph up` on your machine, choose one of the projects you can read (a lone project
is chosen for you), then follow the **Connect local WhyGraph** card for it. In an organization with no
project, the checklist step links to importing a repository instead, and the banner offers no connect
button until you can read a project. A local portal's checklist sends you to the first
project's Overview instead, where the agent card lives.

## Agent activity

The portal counts how often agents call WhyGraph, per project, so the project's **Overview** can show
whether an agent is actually connected and what it asks for. What is counted:

- every MCP **tool call**, **resource read** and **prompt** on a project's `/mcp/<slug>` endpoint,
  under the tool, resource or prompt name (for example `whygraph_evidence_for`, `whygraph_search_history`,
  shown as **History search**, or `whygraph_commit`);
- every call to one of the four CodeGraph tools on `/mcp/<slug>/code` (`codegraph_explore`,
  `codegraph_node`, `codegraph_search`, `codegraph_impact`), which the Overview groups as **Code
  exploration**. A call to any other name is refused and never counted;
- on a production portal, every **data call** a [connected machine](platform-projects.md) makes for one
  of its agents (evidence, rationale, area history, history search, a commit, a pull request, an
  issue, the repository overview, committed plans and project notes, read or proposed).

A call counts even when the answer came from the cache. Protocol chatter (listing tools, resources or
prompts), the linked-project **status check** a local portal makes, a call refused by a rate limit,
and the Explorer and Chat views are not agent activity and are not counted. Calls on the
production-only [agent endpoint](agent-endpoint.md) are not counted either.

Counts only: per project, day and call name, how many calls, how many ended in a tool error or an internal error, and their total duration - never an argument, a result or an error message. Each row also carries the project, the UTC day, the source (MCP or a connected machine), who made
the call and through which connection. Never a path, a symbol name or anything from the
answer. A caller can only add to its own rows. The names are WhyGraph's own or one of the four
CodeGraph tools. The Chat assistant's tool calls are counted the same way, by tool name per project, with source `chat`, no member and no connection, under **Chat tool calls**, and never their arguments; they are not agent calls and stay out of the agent totals. A call is counted when it ends, so a call still running when the portal shuts down is not counted.
A **tool error** is a call whose tool reported a failure (for example a target it could not find or a
refused argument); an **internal error** is a call where an exception escaped. A call's duration is
measured from the start of the tool body to its end; `v1:` data calls of a connected machine are
counted but not timed. Counts are written to the portal database
every 30 seconds, so a crash can lose at most the last 30 seconds of counts, and they are kept 400
days. A call that made an LLM request is also in the [usage ledger](usage.md), with its cost.

The Overview's Agent activity card also carries a line about the hosted CodeGraph server: its state,
process id and uptime, when the index was last refreshed and how long that took, and how many calls
waited for the index, timed out or were refused since the portal started. Those tallies live in memory
and are not part of the stored counts.

## Removing or changing agents { #removing-or-changing-agents }

In the project's **Settings**, the Agents section reconfigures which agents are connected. Removing an
agent there now removes **everything WhyGraph wrote for that agent**: the `whygraph` and `codegraph`
entries, the installed files and the block that it added to a shared file such as `.claude/CLAUDE.md`.
Every other server in those files stays, and so does any text of yours outside WhyGraph's markers. A
`codegraph` entry that is not the portal's own (one whose URL does not end in `/mcp/<slug>/code`) is
never touched. Removing the whole project can also strip the entries (and the Claude Code and Cursor hooks) under the
same backup and tracked-file rules, and leaves the installed files in place.

The preview lists each file, and the usual rules apply: a file that you **edited** is kept until you
confirm it, a file that **git tracks** is removed only after you confirm it (in a shared repository
the removal then reaches every teammate when you commit it), a symbolic link is never followed, and an
unparseable config file is refused. The installed files that git tracks are listed as **Committed
file** and confirmed together with one checkbox, **Remove WhyGraph's N committed files**. **Overwrite
my edits too** does not confirm them.

### Agents that are no longer supported { #retired-agents }

**VS Code / Copilot (`vscode`) and Codex (`codex`) are no longer supported.** Initialize and **Update
agent files** remove the wiring that WhyGraph wrote for them, through the normal preview: the MCP
entries, the installed files (`.github/` and `.codex/`, `AGENTS.md`) and the block in `AGENTS.md` or
`.github/copilot-instructions.md`. The Set up panel shows such an entry as **Will be removed**, with no
Migrate switch.

- **What counts as WhyGraph's.** The project's record of the agent, a file in the install manifest, or a
  `whygraph` entry that points at this portal and project. An entry of the 1.x `whygraph-mcp` stdio kind
  counts too. A `whygraph` entry that you wrote yourself is reported as foreign and kept.
- **Your text stays.** Only the text between WhyGraph's markers goes. A file with missing, doubled or
  misplaced markers is refused and left as it is, and an edited block asks first.
- **No migrating.** Asking the API to migrate a retired agent answers `422 agent_retired`.

## Manual entry

If you would rather not let the portal edit a file - or it refused one - the entry to paste for each agent is shown
in the **Connect your agent** panel on the project's home page.

## If you installed CodeGraph yourself { #own-codegraph }

CodeGraph's own installer may already have wired your machine to a host-installed server. The portal
serves the same tools, pinned to each project, so you can drop the host install. Initialize looks for
what is left and reports it, and changes none of it without your word:

- **A `codegraph` entry of your own** (a stdio command, not the portal's URL) in an agent file is left
  exactly as it is, with a warning. Tick **Replace with the portal's CodeGraph** in the preview to swap
  it for the portal's entry.
- **CodeGraph's instruction section** (between its `CODEGRAPH_START` markers) in `.claude/CLAUDE.md`,
  `AGENTS.md` or `.github/copilot-instructions.md` is reported and left alone; delete it by hand once
  the portal's guidance block is in.
- **CodeGraph's own git hooks** (the sync hook in `post-commit`, `post-merge` or `post-checkout`) are
  reported and left alone. They are harmless but redundant with the portal's hooks.

To remove a global install, run `codegraph uninstall --keep-cli` on your machine: it removes the user
level server entry, the prompt hook and the instruction section and keeps the command. For Claude Code,
also run `claude mcp remove codegraph -s local` if you added the server for one project; a project
entry already shadows a global one.

To stop serving the tools from the portal while keeping your own server, turn **Serve CodeGraph tools
to agents** off in the project's Settings under Scanning (`[scan].serve_codegraph = false`). The tools
then answer with a "turned off" error and the Overview says so.

!!! warning "Do not run a host CodeGraph on the same repository"
    A second CodeGraph writing the same index is invisible to the portal's lock. While it holds
    CodeGraph's own file lock, the portal's refresh can report success without doing anything, so the
    portal's tools may answer from an index that is not current until the next change.

## Troubleshooting

- **The agent says it cannot connect.** Check `whygraph status`: the portal has to be running, on the
  port in the entry.
- **`409` from the endpoint.** The project is added but not initialized yet. Finish setup in the
  portal.
- **A CodeGraph tool says the project has no code index yet.** Run a scan from the project's Overview;
  the first scan builds the index. The tools never build one themselves.
- **A CodeGraph tool says the code index is still updating.** It names how many seconds to wait. Call
  the same tool again after that; the refresh keeps running in the background. See
  [Freshness](../guide/mcp-usage.md#freshness).
- **CodeGraph is paused on this portal after repeated crashes.** The one shared server stopped after
  crashing again and again, for every project. Use **Restart CodeGraph** on a project's Overview, or
  call again after the number of seconds the message names; **Open CodeGraph log** shows why it crashed.
- **The CodeGraph tools are turned off for this project.** `[scan].serve_codegraph` is `false`; turn it
  back on under Settings > Scanning.
- **CodeGraph is not available on this portal.** There is no `codegraph` command on the portal's `PATH`
  (only seen when you run the portal natively for development).
- **Indexing is refused because a symbolic link leaves the repository.** The message names the links.
  Remove them and scan again; see the [security model](security.md#symbolic-links).
- **A 1.x entry that runs `whygraph-mcp`.** That command was removed; it prints a message and exits. Add
  the repo in the portal and migrate the entry. See [Upgrading from 1.x](upgrading.md#from-1x).
