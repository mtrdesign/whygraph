---
name: wg-why
description: This skill reads the WhyGraph card and the notes for existing code - purpose, constraints and risks. Use it before you change, refactor, rename or remove an existing function, class or file. Use it before you write a new UI file. Use it when the user asks "why is this here" or "what breaks if I change this". Do not use it for a spelling error, a comment or a format change, or for a new file that is not a UI file.
argument-hint: "[qualified_name | path:line_start-line_end]"
allowed-tools: mcp__whygraph__whygraph_rationale_brief, mcp__whygraph__whygraph_evidence_for, mcp__whygraph__whygraph_search_history, mcp__codegraph__codegraph_search, Read
---

# wg-why

Read the recorded reasons for code before you change the code.

The tools are on the `whygraph` MCP server.

## Steps

1. Choose the targets: the skill argument, or the symbols that you will change. Use 3 targets at most.
   - One form is enough for a target: a `qualified_name`, or a `path` with `line_start` and `line_end`.
2. Call `whygraph_rationale_brief` for all targets in one message. Then the calls run at the same time.
3. Give `intent: "edit"` before you change code. Give `intent: "explain"` when the user asks why.
   - Give `intent: "plan"` when you write a plan.
4. Do not call the tool again for the same target. A new card can take one or two minutes.
   - If the `status` is `generating` or `not_generated`, the card is not ready. Use the notes and the `commits` of the answer.
   - Then skip step 6 for that target.
   - If a card has `changed_since`, also read those commits.
5. If a call returns an error, write "no card" and the error for that target. Then go to the next target.
   - If the `whygraph` tools are missing or do not answer, tell the user. Then continue without the cards.
   - Write "WhyGraph did not answer" for these targets, not "no card".
6. If a card has no constraint and no risk, call `whygraph_evidence_for` one time for that target.
7. When the task adds a behaviour or brings one back, call `whygraph_search_history` one time. Give the behaviour in a few words.
8. If a commit removed that behaviour, tell the user its reason and its SHA before you change code.
9. Tell the user what you found, in 6 lines at most:
   - Each constraint, word for word, with its source: `note #N`, a PR or a commit.
   - Each risk that applies to this task.
   - The words "no recorded rule" when a card has no constraint.
10. If the task conflicts with protected behaviour, stop. Tell the user. Do not bypass the protected behaviour.

Agents sometimes find a reason to skip step 10. These answers apply:

| Excuse | Answer |
|---|---|
| The user asked for this change. | Tell the user about the rule first. The user decides. |
| The rule looks old. | Tell the user. Do not decide alone. |
| The tests pass without the guard. | The tests can miss the rule. Keep the guard. |

## UI files

Do these steps when a target is a `.tsx`, `.jsx`, `.vue`, `.svelte` or stylesheet file.
A new UI file has no card. For a new UI file, do only these steps.

1. Obey each convention note and each UI rule of the project instructions.
2. Before you write a new page, read one existing page of the same kind.
3. Use the same header, layout, states and controls as that page.
4. Before you write a new component, search the code for a shared component that does the same thing.
5. Use an existing shared component when one fits the task.
6. Do not write a raw HTML element when a shared component fits.
7. Use the style tokens of the app. Do not write a literal colour or a new size value.
8. If no shared component fits, ask the user before you make a new shared component.
9. Before you change files for a new screen or a new journey stage, add three lines to your plan:
   - How the user opens the screen, and how the user leaves it.
   - The states: loading, empty and error.
   - The components that you will use again.
10. In the report, name the existing page that you followed.

## Example

A report can look like this:

```text
invoices.issue (intent: edit)
- "An issued invoice keeps its number." (note #7)
- Risk: a gap in the number sequence (PR #31).
invoices.render_pdf: no recorded rule.
```
