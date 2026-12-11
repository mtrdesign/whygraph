# The deep plan format

A plan is one Markdown file. WhyGraph reads the plan after the user commits the file.

Keep the section names and the field names of the template. Other tools read these names.

## Rules

- `Status`: PROPOSAL, APPROVED, DONE or STOPPED.
- `Depth`: write `deep`.
- `Audit`: the date, the number of audit rounds and the number of open gaps.
- Start the `Audit` line with the date, or with `lead` when no other agent did the audit.
- Write the `Audit` line after the audit. Write the `Approved` line only after the user approves.
- `Verdict`: BUILD, SIMPLIFY or DROP, with one reason.
- `Commits`: yes or no, from the answer of the user.
- `Base`: the commit before the first step.
- `Red`: the commit of step 1. Write this line after step 1.
- Write `Red: none` when the plan has no test step.
- Use one name for one thing in all of the plan.
- Write each name in "Terms" as a name in backticks, the word "means" and the meaning.
- "Assumptions": each fact about the code that the plan needs, with a file and a line.
- Write an assumption only when a wrong fact breaks a step.
- "Flow": for a change that the user sees, the path of the user in order.
- Write 7 lines at most in "Flow". Name how the user opens the screen and how the user leaves it.
- "States": for a UI step, one table row for each state that the step changes.
- Give each state an acceptance item, or write the state under "Not verified".
- A row holds the state, its cause, the view of the user, the next action and the data that stays.
- Write each acceptance item as one behaviour that a command can prove.
- Write an edge case and a failure as its own acceptance item.
- Step 1 writes one failing test for each acceptance item that a test can prove.
- Write the tests in the test style of the project.
- For a rule about numbers or text formats, test 2 or more inputs.
- "Regression tests": the existing tests that call the changed symbols, each as a command.
- "Baseline": each command that ran before the approval, with its result.
- Write one step for one change of behaviour. Put its imports, refactors and docs into the same step.
- `Files`: the paths that the step changes. Mark a new file with `(new)`, after the path.
- Write no line numbers in `Files` before the step is complete.
- `Change`: the behaviour after the step. Write one action. Write no function signature.
- `Depends on`: the numbers of the steps that this step needs.
- `Covers`: the numbers of the acceptance items that the step delivers, or `none`.
- Give each acceptance item one step or more that covers it.
- `Constraints to preserve`: each rule word for word, with its source.
- `Verify`: one command, or one answer that you can check. Run only the tests of the items under `Covers`.
- `Model`: the tier, the step type in brackets and a short reason.
- `Copy from`: for a UI step, the component or the page that the step copies.
- `Missing`: for a UI step, each component that the project does not have, with the decision.
- Mark a default that you chose alone with `(default)` in "Resolved decisions".
- Write a rejected option as a row of "Resolved decisions", with the reason.
- The log has one `- [x] Step <n>:` line for each completed step.
- `- Decided:` in the log: a choice that you made alone in the run, with the step and the reason.
- `- Parked:` in the log: a step that waits for the user, with the reason, what you checked and the question.
- `(run)` in "Resolved decisions" marks a choice that you made alone in the run.
- `- Resumed:` in the log: the date and the reason when the user continues a stopped run.
- The check counts only the failed attempts, the stops and the parked steps after the last `- Resumed:` line.
- Write no section that the task does not need.
- Do not copy code into the plan. Name the file and the symbol.

## Example

````markdown
# Plan: Status filter on the scans list

**Status:** APPROVED
**Approved:** 2026-12-12
**Depth:** deep
**Audit:** 2026-12-12, 2 rounds, 0 open gaps
**Commits:** yes
**Base:** 8d4799b
**Red:** 3f1c2aa
**Verdict:** BUILD - no existing filter covers the scans list.
**Objective:** A user filters the scans list by status, and a refresh keeps the filter.
**Non-goals:** No change to the scans API. No new shared component.

## Terms
- `filter` means the status select above the scans list.

## Assumptions
- `validateScansSearch` drops an unknown key and returns all of its keys (src/playground/src/lib/routeSearch.ts:105).
- `Filter` is a labelled native select with an "Any" entry (src/playground/src/components/portal/ScanHistory.tsx:39).

## Flow
1. The user opens the Scans tab of a project.
2. The user selects a status. The list shows only the runs with that status.
3. The user reloads the page. The filter stays.
4. The user selects "Any". The list shows all runs. The user leaves with the project tabs.

## States
| State | Cause | The user sees | Next action | Data that stays |
|---|---|---|---|---|
| filtered, empty | No run has the status | `EmptyState` with the status name | Select "Any" | The filter value |
| error | The list request fails | `ErrorState` | Retry | The filter value |

## Acceptance
1. The filter value is a query parameter. - **Check:** `npm --prefix src/playground test -- routeSearch`
2. An unknown value falls back to "Any". - **Check:** `npm --prefix src/playground test -- routeSearch`
3. A filter with no result shows the empty state with the status name. - **Check:** `npm --prefix src/playground test -- ScanHistory`
4. The page type-checks. - **Check:** `npm --prefix src/playground run typecheck`

## Regression tests
- `npm --prefix src/playground test -- NotesPage`

## Baseline
- `npm --prefix src/playground test -- NotesPage`: 14 passed.
- `npm --prefix src/playground run typecheck`: no errors.

## Not verified
- Narrow screen: no browser tool in this session.
- Error state: the change does not touch `ErrorState`.

## Steps

1. **Write the failing tests of acceptance items 1 to 3**
   - **Files:** src/playground/src/lib/routeSearch.test.ts (new), src/playground/src/components/portal/ScanHistory.test.tsx (new)
   - **Change:** One test for each of the items 1 to 3. Each test fails now.
   - **Covers:** 1, 2, 3
   - **Model:** sonnet (test) - a worker that did not plan the code writes the tests.
   - **Verify:** `npm --prefix src/playground test -- routeSearch ScanHistory` fails on the three new tests only.

2. **Add `status` to the scans search validator**
   - **Files:** src/playground/src/lib/routeSearch.ts
   - **Change:** The validator accepts the known status values and drops any other value.
   - **Depends on:** 1
   - **Covers:** 1, 2
   - **Constraints to preserve:** "Every validator must return all of its keys." (cited: a00c9c50)
   - **Model:** lead (implement) - the validator rule is easy to break.
   - **Verify:** `npm --prefix src/playground test -- routeSearch`

3. **Add the status select to the scans list**
   - **Files:** src/playground/src/components/portal/ScanHistory.tsx
   - **Change:** A labelled select with an "Any" entry writes `status` to the URL.
   - **Depends on:** 2
   - **Covers:** 3, 4
   - **Copy from:** the `Filter` component in the same file
   - **Missing:** none
   - **Constraints to preserve:** "Filters live in the URL." (plan: notes-filters, Q2)
   - **Model:** lead (ui) - no machine check for a narrow screen.
   - **Verify:** `npm --prefix src/playground test -- ScanHistory`

## Open questions
None.

## Resolved decisions
| Q | Question | Answer |
|---|---|---|
| Q1 | Keep the filter in component state? | No: a refresh loses it. |
| Q2 | Which label does the select have? | "Status" (default) |
| Q3 | Which key order does the validator use? | The order of the other validators (run) |

## Implementation log
- [x] Step 1: three tests fail as expected (ran on: sonnet)
- Decided: step 2: the validator keeps the key order of the other validators, to match the file
- [x] Step 2: validator added (ran on: lead)
- [ ] Step 3:
````
