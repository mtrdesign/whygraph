---
name: wg-note
description: This skill proposes a WhyGraph note for a team member to confirm in the portal. A note records a decision, a constraint, a known problem or a convention about the code. Use it after the user corrects you on protected behaviour. Use it when the user asks you to remember a rule.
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
5. Choose the `kind`: `decision`, `constraint`, `gotcha` or `convention`.
6. Write the rule in your own words, in one or two sentences: the rule, then the reason.
7. Do not put code, file content or secrets into the note.
8. Give the note one anchor: a `qualified_name`, a `path` or an `area`.
9. For a rule that applies to all of the project, give `project_wide: true` as the anchor.
10. Call `whygraph_propose_note` one time.
11. Tell the user that a team member must confirm the note in the portal. Give the note number.
