# Plan: Status filter on the scans list

**Status:** APPROVED
**Approved:** 2026-12-11
**Commits:** yes
**Waves:** yes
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
   - **Model:** lead (test) - the tests fix the intent before the code.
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
- [x] Step 1: three tests fail as expected (ran on: lead)
- Step 2: attempt 1 failed: the validator dropped a key
- [x] Step 2: validator added (ran on: lead)
- [ ] Step 3:
