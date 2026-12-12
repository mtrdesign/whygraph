---
name: wg-note
description: This skill proposes a WhyGraph note for a team member to confirm in the portal. A note records a decision, a constraint, a known problem or a convention about the code. It can also record an instruction for all the agents of the team. Use it after the user corrects you on protected behaviour. Use it when the user says "remember that", "from now on" or "never do this" about the code or about the work of all the agents. Do not use it for a personal preference of the user.
argument-hint: "[what to remember]"
allowed-tools: mcp__whygraph__whygraph_propose_note
---

# wg-note

Propose one note. A team member must confirm the note in the portal before other sessions get it.

## Steps

1. Propose a note only for a fact about the code, or a rule for all the team's agents.
2. Do not propose a note for a personal preference.
3. Propose only a rule that the user stated or confirmed.
4. Do not propose a note from your own guess about the code.
5. Keep a personal preference of the user in your own memory, not in a note.
6. Choose the `kind`: `decision`, `constraint`, `gotcha`, `convention` or `instruction`.
7. Use `instruction` only for a rule about how all the agents of the team work.
8. Before you propose an `instruction`, make sure that the user wants it for the full team.
9. For an `instruction`, give `project_wide: true`. Write 500 characters at most, with no `@`.
10. Write the rule in your own words, in one or two sentences: the rule, then the reason.
11. Do not put code, file content or secrets into the note.
12. Give the note one anchor: a `qualified_name`, a `path` or an `area`.
13. For a rule that applies to all of the project, give `project_wide: true` as the anchor.
14. Call `whygraph_propose_note` one time.
15. Tell the user that a team member must confirm the note in the portal. Give the note number.
16. For an `instruction`, tell the user that a project admin must confirm it. Only Claude Code follows it.

## Example

A proposal can look like this:

```text
User: "Do not reuse an invoice number. The auditors check the sequence."
kind: constraint
path: app/invoices.py
body: Do not reuse an invoice number. The auditors check that the sequence has no gap.
```
