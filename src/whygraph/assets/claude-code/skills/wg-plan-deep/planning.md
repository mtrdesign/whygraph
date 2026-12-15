# How to write a deep plan

Do the six parts in their order. Read [plan-format.md](plan-format.md) before part 3.

A deep plan is clear. It is not long. Each line of the plan removes one question of the reader.

## Limits of the planning

- Write one plan for one task. Plan 15 steps at most when you can.
- A plan can have more steps. Do not join two changes in one step only to make fewer steps.
- Keep the plan shorter than 250 lines above the log.
- Read 12 cards at most. Read 3 earlier plans at most.
- Start 3 `wg-scout` agents at most in one round. Do 2 rounds at most.
- Start the `wg-auditor` agent 3 times at most.
- Ask in 3 rounds at most: before the draft, after the first audit and in the approval.
- A round can have more than one call of the question tool.

## 1. Find the facts

Code and history answer a question about facts. Do not ask the user such a question.

1. Tell the user about uncommitted changes in the repository.
2. Find the main symbols of the task with `codegraph_search`.
3. Call `codegraph_impact` for each symbol that the task changes.
4. Call `whygraph_rationale_brief` with `intent: "plan"` for each of these symbols. Send the calls in one message.
5. If a call returns an error, write "no card" and the error for that symbol.
   - If the `whygraph` tools are missing or do not answer, tell the user. Then continue without the cards.
   - Write "WhyGraph did not answer" under "Assumptions", not "no card".
6. If a card has no constraint and no risk, call `whygraph_evidence_for` one time for that symbol.
7. Call `whygraph_search_history` one time for each behaviour that the task adds.
8. Collect each constraint, each risk and each note of the cards, with its source and its `basis`.
9. Collect each plan that the cards name under `plans`.
10. Read these plans in the plans folder. Collect their "Resolved decisions" and their `Non-goals`.
11. Search for existing code that already does a part of the task.
12. Start one `wg-scout` agent for each open question about the code. Start them in one message.
13. For a UI change, read one existing page of the same kind.
14. For a UI change, find each shared component that the change can use.

## 2. Ask about the shape

Ask now only the decisions that change the scope or the list of steps.

1. Write each decision that the facts do not answer.
2. If the task breaks a constraint, a note or a decision of an earlier plan, ask about it.
3. Follow "Ask the user" of the skill.

## 3. Write the draft

1. Write the plan file in `docs/plans/`, or in the plans folder that the session start names.
2. Write the plan file with the Write tool. Change it with the Edit tool, not with Bash.
3. Name the file with lower-case letters, digits and hyphens. End the name with `.md`.
4. Write `Depth: deep` in the header.
5. Write each fact that the plan needs under "Assumptions", with a file and a line.
6. Write each failure that applies as its own acceptance item.
7. The failures are bad input, a dependency that fails, a part that fails and two changes at the same time.
8. For a change to stored data or an API, write each field with its type and its empty value.
9. Make step 1 the failing tests of the acceptance items.
10. Write `Red: none` only when the project has no tests, or no acceptance item can have a test.
11. Give each step one `Verify` command, or one answer that you can check.
12. In `Verify`, run only the tests of the items under `Covers`.
13. Give each step a `Covers` line with the numbers of its acceptance items.
14. Copy a constraint or a risk with the basis `quoted` or `cited` word for word, with its source.
15. Mark a constraint or a risk with the basis `inferred` as `(inferred)`.
16. Copy each note word for word, with the source `note #N`.
17. Copy each decision of an earlier plan that applies as a constraint. Give the plan name as its source.
18. Find the existing tests of the changed symbols with CodeGraph. List them under "Regression tests".
19. Find each path and each symbol of the plan in the code. Correct each claim that is not true.
20. Write the `Verdict` line: BUILD, SIMPLIFY or DROP, with one reason.

For a change that the user sees, also do these things:

1. Write the "Flow" section.
2. Write one row of "States" for each state that a step changes.
3. Consider these states: loading, empty, partial, error, no permission, long text and a narrow screen.
4. Write the exact text of each new label and message.
5. For an action that deletes data, write how the user confirms it or gets the data back.
6. Give each new control a label and a way to use it with the keyboard.
7. Decide each component under `Missing` in the plan: an existing component, or a new one with its props.

## 4. Run the baseline

1. Run each command under "Regression tests" one time.
2. Run each `Verify` and `Check` command that can run before the first step.
3. Write each command with its result under "Baseline".
4. If a command does not run, correct the command in the plan.
5. If a test fails before the change, ask in the next round if the plan includes it.

## 5. Audit the plan

1. Check the plan with the command of the skill. Correct each error.
2. Start one `wg-auditor` agent. Put only the path of the plan into the brief.
3. For a UI change, add each UI rule of the project instructions and each convention note to the brief.
4. Do not give your reasons to the agent.
   - If the report has `Not checked:`, call `codegraph_impact` for each symbol of that list.
   - Add each caller that the change breaks to the plan.
5. For a gap of the kind `fact`, read the code. Then correct each place that the agent names.
6. For a `blocker` or `major` gap of the kind `decision`, ask the user.
7. For a `minor` gap of the kind `decision`, use your default. Do not ask the user.
8. Write that default as a row of "Resolved decisions" with the mark `(default)`.
9. If a `blocker` or `major` gap changed the plan, start the agent again. Give it the earlier gaps.
10. Put each decision of a later audit into the approval round.
11. Do not use your default for a `blocker`. Ask the user, or move its step to "Follow-ups".
12. Write the `Audit` line: the date, the number of rounds and the number of open gaps.
13. Write each other gap that stays open under "Open questions", with your default.
14. If the `wg-auditor` agent does not start, do the three passes yourself. Start the `Audit` line with `lead`.

## 6. Get the approval

1. Check the plan one more time with the command of the skill.
2. Show the path of the plan, the verdict and one line for each step.
3. Show the acceptance items and each part of the task that the plan leaves out.
4. Show each `(default)` decision and each open question, with its result for the user of the product.
5. If no other agent did the audit, tell the user.
6. Tell the user that the run asks no question and parks each step that needs a decision.
7. A hook can name the permission mode. Then tell the user that a permission prompt also stops the run.
8. For a plan of more than 8 steps, tell the user that a new session has more room.
9. In a new session, the user types `/wg-plan-deep` with the plan file after the approval.
10. Ask for the approval and for one commit for each step. Follow "Ask the user" of the skill.
11. In the approval question, name the plan file and the number of steps.
12. Give the approval question the options "Approve" and "Change the plan".
13. If the user selects "Change the plan", change it. Check it again and ask again.
14. If the plan has more than 15 steps, add the option "Move steps to Follow-ups".
15. If the user selects it, move those steps to "Follow-ups". Write the verdict SIMPLIFY and ask again.
16. If you asked in text, ask for a reply that starts with "Approve". Then stop and wait.
17. After the approval, change `Status` to APPROVED. Write the `Approved` line with the date.
18. Write the answer about commits in the `Commits` line: yes or no.
19. Write the current commit in the `Base` line.
20. Go to "Do the steps" of the skill.

Do not change code before the user approves the plan. These answers apply:

| Excuse | Answer |
|---|---|
| The plan is small. | Wait for the approval. A small plan is quick to approve. |
| The user is in a hurry. | Ask one time. Do not change code before the answer. |
| The first step is safe. | The approval is for the plan, not for a step. Wait. |
