# Unreleased

Cursor-only projects get the notes hooks, and the card tools are annotated read-only.

!!! note "Not released yet"
    This page describes what is on `main` and will become the next release's notes.

## What's new

- **Faster cards.** `whygraph_rationale_brief` and `whygraph_evidence_for` are now annotated
  read-only, so Claude Code runs the three card reads of `wg-why` at once instead of one after
  another.
- **Notes hooks for Cursor.** A project set up for Cursor only now gets WhyGraph's notes hook in
  `.cursor/hooks.json`: after Cursor reads or edits a file, it gets that file's notes, and the first
  such answer in a chat also carries the project-wide notes. With Claude Code also selected nothing
  changes: Cursor already runs the Claude Code hooks. Run **Update agent files** once. See
  [Cursor hooks](../portal/agents.md#cursor-hooks).
- **A card no longer fails on a tradeoff written as an object.** A model that wrote a tradeoff in the
  `{"text": ...}` shape of the constraints made the whole card fail with `provider_error`; the card
  now keeps the text.
