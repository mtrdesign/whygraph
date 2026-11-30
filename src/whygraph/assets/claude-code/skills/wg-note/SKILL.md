---
name: wg-note
description: This skill proposes a WhyGraph note for a team member to confirm in the portal. A note records a decision, a constraint, a known problem or a convention about the code. Use it after the user corrects you on protected behaviour. Use it when the user says "remember that", "from now on" or "never do this" about the code. Do not use it for a personal preference of the user.
argument-hint: "[what to remember]"
allowed-tools: mcp__whygraph__whygraph_propose_note
---

# wg-note

Propose one note. A team member must confirm the note in the portal before other sessions get it.

## Steps

1. Propose a note only for a fact about the code that other team members also need.
2. Do not propose a note for a personal preference.
3. Propose only a rule that the user stated or confirmed.
4. Do not propose a note from your own guess about the code.
5. Keep a personal preference of the user in your own memory, not in a note.
6. Choose the `kind`: `decision`, `constraint`, `gotcha` or `convention`.
7. Write the rule in your own words, in one or two sentences: the rule, then the reason.
8. Do not put code, file content or secrets into the note.
9. Give the note one anchor: a `qualified_name`, a `path` or an `area`.
10. For a rule that applies to all of the project, give `project_wide: true` as the anchor.
11. Call `whygraph_propose_note` one time.
12. Tell the user that a team member must confirm the note in the portal. Give the note number.

## Example

A proposal can look like this:

```text
User: "Do not reuse an invoice number. The auditors check the sequence."
kind: constraint
path: app/invoices.py
body: Do not reuse an invoice number. The auditors check that the sequence has no gap.
```
