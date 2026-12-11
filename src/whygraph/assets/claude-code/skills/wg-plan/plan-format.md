# The plan format

A plan is one Markdown file. WhyGraph reads the plan after the user commits the file.

Keep the section names and the field names of the template. Other tools read these names.

## Rules

- `Status`: PROPOSAL, APPROVED, DONE or STOPPED.
- `Approved`: the date of the approval. Write this line only after the user approves.
- `Verdict`: BUILD, SIMPLIFY or DROP, with one reason.
- `Commits`: yes or no, from the answer of the user.
- `Base`: the commit before the first step.
- `Red`: the commit of step 1. Write this line after step 1.
- Write `Red: none` when the plan has no test step.
- Use one name for one thing in all of the plan.
- Write each name in "Terms" as a name in backticks, the word "means" and the meaning.
- Write each acceptance item as one behaviour that a command can prove.
- Write an edge case as its own acceptance item.
- Step 1 writes one failing test for each acceptance item that a test can prove.
- A plan with no such item has no test step.
- Write the tests in the test style of the project.
- For a rule about numbers or text formats, test 2 or more inputs.
- "Regression tests": the existing tests that call the changed symbols, each as a command.
- Write one step for one change of behaviour. Put its imports, refactors and docs into the same step.
- `Files`: the paths that the step changes. Write no line numbers before the step is complete.
- Write `(read only)` in `Files` for a step that changes no file.
- `Change`: the behaviour after the step. Write one action. Write no function signature.
- `Depends on`: the numbers of the steps that this step needs.
- `Constraints to preserve`: each rule word for word, with its source.
- `Verify`: one command, or one answer that you can check.
- `Model`: the tier, the step type in brackets and a short reason.
- `Copy from`: for a UI step, the component or the page that the step copies.
- `Missing`: for a UI step, each component that the step needs and the project does not have.
- `States`: for a UI step, the states that the step shows.
- Give each state an acceptance item, or write the state under "Not verified".
- Write a rejected option as a row of "Resolved decisions", with the reason.
- The log has one `- [x] Step <n>:` line for each completed step.
- `- Resumed:` in the log: the date and the reason when the user continues a stopped run.
- The check counts only the failed attempts and stops after the last `- Resumed:` line.

## Example

````markdown
# Plan: Status filter on the scans list

**Status:** APPROVED
**Approved:** 2026-12-11
**Commits:** yes
**Base:** 8d4799b
**Red:** 3f1c2aa
**Verdict:** BUILD - no existing filter covers the scans list.
**Objective:** A user filters the scans list by status, and a refresh keeps the filter.
**Non-goals:** No change to the scans API. No new shared component.

## Terms
- `filter` means the status select above the scans list.

## Acceptance
1. The filter value is a query parameter. - **Check:** `npm --prefix src/playground test -- routeSearch`
2. An unknown value falls back to "Any". - **Check:** the same test file
3. The select shows the empty, loading and error states. - **Check:** `npm --prefix src/playground test -- ScanHistory`
4. The page type-checks. - **Check:** `npm --prefix src/playground run typecheck`

## Regression tests
- `npm --prefix src/playground test -- NotesPage`

## Not verified
- Phone width: no browser tool in this session.

## Steps

1. **Write the failing tests of acceptance items 1 to 3**
   - **Files:** src/playground/src/lib/routeSearch.test.ts, src/playground/src/components/portal/ScanHistory.test.tsx
   - **Change:** One test for each of the items 1 to 3. Each test fails now.
   - **Model:** sonnet (test) - a worker that did not plan the code writes the tests.
   - **Verify:** `npm --prefix src/playground test -- routeSearch ScanHistory` fails on the three new tests only.

2. **Add `status` to the scans search validator**
   - **Files:** src/playground/src/lib/routeSearch.ts:105
   - **Change:** The validator accepts the known status values and drops any other value.
   - **Depends on:** 1
   - **Constraints to preserve:** "Every validator must return all of its keys." (cited: a00c9c50)
   - **Model:** lead (implement) - the validator rule is easy to break.
   - **Verify:** `npm --prefix src/playground test -- routeSearch`

3. **Add the status select to the scans list**
   - **Files:** src/playground/src/components/portal/ScanHistory.tsx
   - **Change:** A labelled select with an "Any" entry writes `status` to the URL.
   - **Depends on:** 2
   - **Copy from:** the `Filter` component in the same file
   - **Missing:** none
   - **States:** default, filtered, empty, loading, error, phone width
   - **Model:** lead (ui) - no machine check for the phone width.
   - **Verify:** `npm --prefix src/playground test -- ScanHistory`

4. **Name the filter in the scans guide**
   - **Files:** docs/portal/scans.md
   - **Change:** The guide says that the status filter is kept in the URL.
   - **Depends on:** 3
   - **Model:** sonnet (mechanical) - one paragraph against a fixed fact.
   - **Verify:** `make docs-build`

## Open questions
None.

## Resolved decisions
| Q | Question | Answer |
|---|---|---|
| Q1 | Keep the filter in component state? | No: a refresh loses it. |

## Implementation log
- [x] Step 1: three tests fail as expected (ran on: sonnet)
- Step 2: attempt 1 failed: the validator dropped a key
- [x] Step 2: validator added (ran on: lead)
- [ ] Step 3:
````
