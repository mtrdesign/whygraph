# Unreleased

Cursor gets the same agent rules as Claude Code, and the team instructions reach Cursor too.

!!! note "Upgrading"
    There are no database changes and no manual steps. Run **Settings > Update agent files** once in
    each project that uses Cursor to get the new files.

## What is new

- **Cursor block.** In a project with Cursor and no Claude Code, `.cursor/rules/whygraph.mdc` now has
  the defect lines (now, correct, stays, test), the offer of a team instruction, and the questions
  path of the "two paths" rule. Cursor has no `/wg-plan`, so it offers only the questions, asked in
  the chat. The plan report lines stay with Claude Code.
- **Team instructions for Cursor.** The portal writes one rules file for each agent set up in the
  project: `.claude/rules/whygraph-instructions.md` and `.cursor/rules/whygraph-instructions.mdc`.
  Both stay out of git. Removing an agent deletes its file. See
  [Team instructions](../portal/agents.md#team-instructions).
- **Overview card.** The Team instructions card shows one line for each agent's file.

## With Claude Code and Cursor together

- **A short note instead of the block.** Cursor loads `.claude/CLAUDE.md`, so it gets the short rule
  `.cursor/rules/whygraph-with-claude.mdc` and not a second copy of the block. The note says that the
  plan skills and the `wg-*` agents are for Claude Code.
- **Shadows of the agents.** Cursor starts Claude Code's `wg-*` agents by itself, and they fail there
  on models that a Grok Build plan does not include. Four read-only files, `.cursor/agents/wg-*.md`,
  stop that. They are Cursor-only; Claude Code does not read them.

## Known limit

In a project with both agents, Cursor also runs Claude Code's `SessionStart` hook, so the one-time
notice of changed team instructions can go to the agent that starts first. The rules files stay
current for both. See [Team instructions](../guide/notes.md#team-instructions).
