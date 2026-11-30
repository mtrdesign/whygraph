# Unreleased

The UI inventory is removed, to keep the agent harness simple, and the hook helpers close a letter-case gap.

!!! note "Not released yet"
    This page describes what is on `main` and will become the next release's notes.

## Changes

- **Better `wg-why` and `wg-note` skills.** `wg-why` now sends the card calls for all targets in one
  message, so they run in parallel, and in Claude Code it can search for a shared UI component without
  a permission prompt. It no longer runs for a spelling error, a comment, a format change or a new
  file, and it holds to a recorded rule even when you ask for the change. `wg-note` reacts to "remember
  that", "from now on" and "never do this" about the code, proposes only a rule that you stated or
  confirmed, and leaves a personal preference to the agent's own memory. In a trigger test,
  the new texts fired as expected in all 9 judged cases, the old ones in 8. Run **Update agent files**
  once in each project.
- **No more UI inventory.** A scan no longer writes `.whygraph/ui-inventory.md`, and `wg-why` no longer
  reads it: its detection fit only a few project layouts, and no test showed that agents did better with
  it. The next scan deletes the old file, unless git tracks it. For UI files, `wg-why` now tells the
  agent to search the code for a shared component before it writes a new one. Run **Update agent
  files** once in each project. See [The UI inventory](../portal/agents.md#ui-inventory).

## Fixes

- **A tracked `portal.env` in another letter case.** The git hook helper and the agent hook helper
  ignore `.whygraph/portal.env` when git tracks it. On a case-insensitive file system, such as the
  macOS default, a committed `.WhyGraph/portal.env` is the same file, but the check did not see it. The
  check now ignores letter case. **Update agent files** writes the new helpers.
