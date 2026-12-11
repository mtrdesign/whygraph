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
