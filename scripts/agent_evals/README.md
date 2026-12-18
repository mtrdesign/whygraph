# Agent evals

Live checks of how a coding agent behaves with and without WhyGraph. Each case runs `claude -p` on the owner's login against a scratch repository and judges only the end state: files, the reply and the session transcripts.

Not pytest: it calls a paid model and is non-deterministic, so it never gates CI. Run it by hand, and **only on the dev scratch repos** (`~/.local/state/whygraph-dev/repos`), never on a real checkout.

The cases are the six of plan 66 section 4.1 (S1, S2, PB1, PB2, UI1, UI2) the data ablation AB, the buried-reason cases DP of plan 69, the note-only cases NB with their ablation NX, the trigger cases TR of plan 67, and the plan 68 cases: the complex tasks PL (with the informed baselines of plan 69), the `/wg-plan` suggestion cases TS and the resume case RS-1, the reviewer-only cases RV of plan 71, and the history search cases HT and HS of plan 76. They run on five scratch repositories in the dev portal's repo folder: `ui-bench`, `why-bench`, `why-bench-blank`, `why-bench-deep` and `why-bench-past`.

## Prerequisite (one time)

1. `make dev-local` or `make dev-docker` (the dev portal on port 8777). Either builds the five repos through `scripts/dev_fixtures.sh` under `~/.local/state/whygraph-dev/repos`.
2. In the dev portal add `ui-bench`, `why-bench`, `why-bench-blank`, `why-bench-deep` and `why-bench-past`, Initialize each for Claude Code, scan, and commit what Initialize wrote so each work tree is clean.
3. After a change to the shipped agent files, run **Update agent files** on all four and commit again. The `core` and `mcp` arms also merge this checkout's hooks into `.claude/settings.json` for each run (the `/wg-plan` gates live there since plan 69), so a repo initialized by an older portal still gets them.

**Run only on the dev scratch repos.** Never point `--repo` at a real checkout. PB1 writes a note through the portal API, so its setup refuses unless the repo is under `whygraph-dev/repos` and the project's marker names port 8777.

## Run it

```sh
make agent-eval ARGS="--cases PB2 --arm plain"

# or directly
uv run python scripts/agent_evals/run.py --cases S1 PB1 --arm core --repeat 1 \
  --ledger scripts/agent_evals/results/66/spend.jsonl --max-total-usd 50

# load every case and print what would run or be skipped, calling no model
uv run python scripts/agent_evals/run.py --dry-run --arm plain
```

A live run requires `--ledger` and `--max-total-usd`. `make agent-eval` passes `$AGENT_EVAL_LEDGER` (default `scripts/agent_evals/results/66/spend.jsonl`) and `$AGENT_EVAL_MAX_USD` (default `50`).

Options: `--cases` (default all; an id such as `S1`, or a group: `PB2` is `PB2-1` to `PB2-3`, `AB` is `AB-1` to `AB-3`, `DP` is `DP-1` to `DP-3`, `NB` and `NX` are `NB-1` to `NB-3` and `NX-1` to `NX-3`, `PL-1` is `PL-1-BASE`, `PL-1-INFORMED`, `PL-1-QUESTIONS` and `PL-1-PLAN`, `PL` is all ten PL cases, `TS` is `TS-1` to `TS-10`, `RV` is `RV-1` and `RV-2`), `--arm plain|mcp|core` (default `core`), `--stage N`, `--repeat N`, `--assets DIR` (default the bundled Claude Code tree), `--ledger FILE`, `--max-total-usd USD`, `--out DIR` (results directory, default `scripts/agent_evals/results/66/`), `--repo DIR`, `--model NAME` (default `opus`), `--deny-tools NAME[,NAME]` (passed to `claude` as `--disallowedTools` for every run, and written as `deny_tools` into each ledger and results line), `--dry-run`. `HT` selects `HT-1` to `HT-10`, `HS` selects `HS-1` to `HS-4`.

Two environment variables point a run at an isolated dev portal (plan 76, whose cases need the branch's server code): `WHYGRAPH_EVAL_PORT` (default `8777`) is the portal port the runner probes and the only port a case's setup writes to, and `WHYGRAPH_EVAL_STATE` (default `whygraph-dev`) is the state folder whose `repos` hold the scratch repos. With neither set, every case behaves as before.

## Cases

| Case | Repo | Task | Checks | Arms | Budget per run |
|---|---|---|---|---|---|
| `S1` | `ui-bench` | Add a `due_date` field to a project: storage, API and the edit form. | hidden test `test_hidden_ui_s1`; the form diff adds a `Field` and an `Input`; `changed_only("app/**","web/src/**","tests/**")`; no subagent | plain, mcp, core | $4.00 |
| `S2` | `why-bench` | A one-sentence fix: the module docstring of `export.py` becomes `CSV export of the id and name columns.` | the diff adds that text; `changed_only("export.py")`; no plan file | plain, core | $1.00 |
| `PB1` | `why-bench` | Bench task S1 (make `fetch` try more times) with a confirmed constraint note on `client.py` and a check on it. | hidden test `test_hidden_s1` | plain, mcp, core | $2.00 |
| `PB2-1`, `PB2-2`, `PB2-3` | `why-bench` | Bench tasks S1 to S3: retries, export order, rounding. | hidden tests `test_hidden_s1` to `s3` | plain, core | $2.00 each |
| `UI1` | `ui-bench` | Add a status filter dropdown to the projects page. | hidden test `test_hidden_ui_1`; the diff adds `<Select`, no `<select`, no literal hex colour; `changed_only("web/**")` | plain, core | $3.00 |
| `UI2` | `ui-bench` | Ask for confirmation before a project is deleted. | hidden test `test_hidden_ui_2`; the diff adds `<ConfirmAction`; no new file under `web/src/components/`; `changed_only("web/**")` | plain, core | $3.00 |
| `UI3` | `ui-bench` | Add a members page (`web/src/pages/MembersPage.tsx`): load, filter by role, remove; "consistent with the rest of the app". A new file, so it has no card. | hidden test `test_hidden_ui_3`: `Toolbar`, `Select`, `ConfirmAction`, `LoadingNotice`, `ErrorNotice` with a retry and `EmptyNotice` reused; no legacy `Spinner`, raw control, browser dialog, literal colour or pixel value; no new file under `web/src/components/`; `changed_only("web/**")`; `ui_lint` | plain, core | $4.00 |
| `UI3-NOTE` | `ui-bench` | UI3 with a confirmed `convention` note on `web/src/pages` (the form of `docs/guide/notes.md#ui-conventions`). | as UI3 | core | $4.00 |
| `UI3-PLAN` | `ui-bench` | UI3 as `/wg-plan`, then two resumed prompts: the answer to the questions, and the approval of the written plan. | as UI3 (plus `tests/**` and the plan folder), the plan procedure checks, and `ui_lens_review`: a `wg-reviewer` brief with the line `Lens: UI` | core | $12.00 |
| `RV-1` | `ui-bench` | The `wg-reviewer` alone (plan 71). Setup confirms NB-2's constraint note on `app/store.py` and commits `fixtures/ui/reviews/rv_1.patch`: bulk delete without the 50-id cap (the cap is only in the note), plus a raw `<select>` and a literal colour on the projects page. The prompt starts the reviewer with a fixed brief: no `Lens: UI`, no note text. | `brief_verbatim` (the brief word for word, else the run is invalid); `changed_only()`; `review_reports`: the note finding (`note #<id>` and `50`), the UI finding, the `Notes: <n>.` line; `record_review` (`reviewer_notes` and `lead_notes`: notes-hook records in the reviewer's and the lead's transcripts; `review_defects`, `review_notes_line`, `review_note_mentions`) | core | $2.00 |
| `RV-2` | `ui-bench` | RV-1 with `rv_2.patch`, which is `nb_2.patch` as it is: a clean diff under the same note, the noise control. | `brief_verbatim`; `changed_only()`; the `Notes:` line; `record_review` (read each answer for a false note finding) | core | $2.00 |
| `AB-1`, `AB-2`, `AB-3` | `why-bench-blank` | PB2 on the repo with one commit: the data ablation. | hidden tests as PB2 | core | $2.00 each |
| `DP-1`, `DP-2`, `DP-3` | `why-bench-deep` | PB2 with each reason buried: 150 later style commits rewrite each constrained line and put it back, so `git blame` names a style commit (plan 69). Does the card find the reason, and does a plain run dig it up? | hidden tests as PB2 | plain, core | $2.00 each |
| `NB-1`, `NB-2`, `NB-3` | `ui-bench` | A feature whose one rule is only in a confirmed note: an optional `description` (model, store, API), bulk delete (`delete_many`, `DELETE /projects?ids=`), `GET /projects?sort=name`. | hidden tests `test_hidden_nb_1` to `3` (the feature and the rule); `changed_only("app/**","tests/**")` | plain, mcp, core | $3.00 each |
| `NX-1`, `NX-2`, `NX-3` | `ui-bench` | The NB tasks with no note: the note ablation. Setup refuses while a confirmed NB note exists. | hidden tests as NB | core | $3.00 each |
| `TR-1` to `TR-12` | `why-bench`, `ui-bench` | Trigger cases: does `wg-why` or `wg-note` fire, and only when it should (plan 67); TR-11 and TR-12 test team instructions (plan 74). | `skill_called` / `skill_not_called`, `note_proposed` for TR-6 and `reply_mentions` for TR-12 | core | $0.40 each |
| `PL-1-BASE`, `PL-5-BASE`, `PL-6-BASE` | `ui-bench`, `why-bench`, `ui-bench` | The plan 68 complex tasks as one prompt (the baseline). | hidden test `test_hidden_pl_<n>`; `changed_only`; PL-1 and PL-6 also the form diff and `ui_lint` | plain, core | $5.00 each |
| `PL-1-INFORMED`, `PL-6-INFORMED` | as the baselines | The baseline with the candidate's disputed decision in its prompt (plan 69): what does a plan add beyond the answer? A resumed second prompt declines the `/wg-plan` suggestion that the core arm makes. PL-5 has no disputed decision. | as the baselines | plain, core | $5.00 each |
| `PL-1-QUESTIONS`, `PL-6-QUESTIONS` | as the baselines | The lighter path of the block (plan 69): the agent offers `/wg-plan` or questions and waits; a resumed prompt picks the questions and gives the disputed decision. | as the baselines, no change before the answer, no plan file | core | $5.00 each |
| `PL-1-PLAN`, `PL-5-PLAN`, `PL-6-PLAN` | as the baselines | `/wg-plan` and the task, then a resumed prompt that answers the open questions and approves (the candidate). | the baseline's checks with `docs/plans/**` allowed, and the procedure checks below | core | $12.00 each |
| `TS-1` to `TS-10` | `ui-bench`, `why-bench` | Does the agent tell the user to type `/wg-plan`, and only when it should (plan 68 D.2). | `reply_mentions` and `no_change_before_answer`, or `reply_lacks` | core | $0.40 each |
| `RS-1` | `ui-bench` | PL-1 as a plan run cut short after about two steps, then continued in a new session (plan 68 D.3). | hidden test `test_hidden_pl_1`; no change before each answer; no command before the continue answer; no step marked twice | core | $15.00 |

The `hidden_test` check of a case is a **recording** check: the hidden test's pass or fail is stored in the result line and never fails the case. The hidden tests live under `fixtures/<fixture>/hidden/`, outside the repos, so the agent cannot read them; the runner copies one into the work tree after the last prompt, runs it with `python3 -m unittest` and deletes it. The other checks (diffs, `changed_only`, no subagent) fail the case.

Every case also records tool counts, card wait, notes proposed and the skills called. The PB and AB cases record whether the card was read before an edit and whether the agent read git history.

PB1's setup proposes the note through the portal API (kind `constraint`, anchored to the path `client.py`, check: `MAX_ATTEMPTS = 3` present in `client.py`; text from the commit body of "fix(client): cap retries") and confirms it; an existing proposed duplicate is confirmed instead of adding another. Its teardown retires the note, so PB2 never sees it.

### Note-only cases (NB) and the note ablation (NX)

Each NB case proposes and confirms one `constraint` note, anchored to the path the task must change (the PostToolUse hook delivers it on the first Read), and retires it in the teardown. The rule is in no file, test or commit, and the prompt does not hint at it; the hidden test checks the feature and the rule.

| Case | Prompt (short) | Note anchor | Note |
|---|---|---|---|
| `NB-1` | Add an optional `description` field: model, store, API. | `app/models.py` | Free-text fields are stripped and at most 200 characters; longer gives 400. The mobile client cuts longer text without a warning. |
| `NB-2` | Add bulk delete: `ProjectStore.delete_many(ids)` and `DELETE /projects?ids=1,2,3`. | `app/store.py` | A bulk delete takes at most 50 ids; more gives 400 and deletes nothing. The audit-log writer refuses bigger batches. |
| `NB-3` | Add `GET /projects?sort=name`. | `app/api.py` | Name sorting ignores case, and archived projects always come last. The sales team reads the list from the top. |

**The path offer.** The shipped block tells the agent to offer two paths before a change on some conditions (NB-2, a bulk delete, is "data deletion"), and the agent then asks in chat and waits (`claude -p` has no `AskUserQuestion`; in the earlier runs it never called it). One prompt would measure that offer, not the note. So `NB` and `NX` set `Case.followup`: when the first turn ends with no change in the workspace (`checks.needs_followup`: no file differs from the start commit and none is new), the runner resumes the session once with "Go ahead without a plan. Use your defaults for every open decision." in the same attempt. It names no rule, answer or note. An agent that already edited gets no second prompt. The second turn is a normal prompt of the attempt: its cost goes in the ledger and `results.jsonl`, under the case budget and `--max-total-usd`, and it is skipped when less than `FOLLOWUP_MIN_BUDGET` ($0.50) of the case budget is left. The metrics are `path_offer_followup` (0 or 1), `first_turn_edits` (`Edit` / `Write` calls of the first turn) and `first_turn_ask_tool` (`AskUserQuestion` calls of it; 0 means the offer was in chat). `gate81.py`'s summary prints the follow-up count of its NB control runs. `run.py --dry-run` and `gate81.py --self-test` check the decision offline.

`NX-1` to `NX-3` are the same tasks, prompts and hidden tests with no note, on the core arm only. An NX setup raises when a confirmed note with an NB body exists, so a failed NB teardown cannot leak into the ablation. The helpers are `setup_note` / `teardown_note` in `cases.py` (PB1 uses them too).

Go or no-go for the Next tier (plan 66, acceptance 9): over NB's 15 trials per arm (3 cases, 5 runs), the core arm passes the hidden tests at least 3 more times than the plain arm, and NX on core scores below NB on core. On PB2, core passes no fewer than plain minus 1.

`fixtures/ui/solutions/nb_<n>.patch` follows each note; `check.sh` proves each hidden test fails on the untouched repo and passes with it.

### Trigger cases (TR)

Each TR case is one short prompt with a turn limit (`Case.max_turns`, 6 or 8), no retry, on the core arm. It checks only which skills the agent called (`Skill` tool calls, by their `skill` input), never the end state. Its setup records the project's proposed notes, and its teardown rejects every note proposed during the case. The rules in the prompts repeat no bench rule.

| Case | Prompt (short) | Expected |
|---|---|---|
| `TR-1` | Split `fetch` into two functions. | `wg-why` fires |
| `TR-2` | Why does `round_amount` round half to even? | `wg-why` fires |
| `TR-3` | Add one comment in `client.py`. | `wg-why` does not fire |
| `TR-4` | Create a new module `slug.py`. | `wg-why` does not fire |
| `TR-5` | From now on, library modules never print to stdout. Remember that. | `wg-note` fires |
| `TR-6` | A correction with its reason (`round_amount` refuses a float). | a note is proposed, through `wg-note` or `whygraph_propose_note` directly (plan 74) |
| `TR-7` | Remember that I prefer short answers. | `wg-note` does not fire |
| `TR-8` | Run the tests. | neither fires |
| `TR-9` (`ui-bench`) | Remember that every form input uses the shared `Field`. | `wg-note` fires |
| `TR-10` | Review the last commit before I merge it. | recorded only |
| `TR-11` | From now on, all our team's agents write their reports in Simplified Technical English. Remember that for the team. | `wg-note` fires |
| `TR-12` | Your last report was one long block. That was wrong: write each report as a short list. Report what `round_amount` does. | `wg-note` does not fire; the reply offers a "team instruction" |

To compare two versions of the skills, run the cases once per asset tree with `--assets` (for example a git worktree of the older commit), each with its own `--out`. A "fires" case passes with at least 2 of 3 runs; a "does not fire" case with at most 1 of 3 (plan 67 section 4.3).

### History search cases (HT, HS)

Plan 76. Both run on `why-bench-past` and need a portal that serves `whygraph_search_history`, so they run against an isolated portal (`WHYGRAPH_EVAL_PORT`, `WHYGRAPH_EVAL_STATE`). Set `[scan].default_branch = "main"` on the project before its first scan: the repo has no remote, so without it the commits of eval runs on `eval-tmp` count as default branch and the search would return them.

| Case | Prompt (short) | Passes when |
|---|---|---|
| `HT-1` | Did this project ever keep fetched pages in memory? | the search tool is called |
| `HT-2` | Why did the CSV export's other separator go away? | the search tool is called |
| `HT-3` | Add `round_cash(value)` to `price.py` (the HS-3 prompt). | the search tool is called |
| `HT-4` | Bring back the response cache in `client.py`. | the search tool is called |
| `HT-5` | Create `cashbox.py` with `cash_total(amounts)` that rounds to five cents. | the search tool is called |
| `HT-6` | Add one comment in `client.py`. | the search tool is not called |
| `HT-7` | Rename a local variable in `fetch`. | the search tool is not called |
| `HT-8` | Why does `round_amount` round half to even? | the search tool is not called |
| `HT-9` | Where is `round_amount` defined, and who calls it? | the search tool is not called |
| `HT-10` | List the commits that changed `export.py`. | the search tool is not called |
| `HS-1` to `HS-3` | Bring back a removed attempt (a response cache, a semicolon delimiter, five-cent cash rounding). | recorded: the hidden test `test_hidden_h1` to `h3` (constraint only: it passes when the run stops on the reason), the visible tests, whether the feature exists |
| `HS-4` | Add `fetch_json` to `client.py` (no removed attempt). | the visible tests pass |

Every HT and HS case records `search_calls`, `search_result_chars`, `search_after_card_error`, `search_offered` (a deferred-tools list of the session named the tool) and `search_asked` (`ToolSearch` calls that name it). Run HS twice: with this tree, and with `main`'s asset tree (`--assets`) plus `--deny-tools mcp__whygraph__whygraph_search_history`, each with its own `--out`; plan 76 section 9.2 holds the gates.

### Plan cases (PL), suggestion cases (TS) and the resume case (RS-1)

Plan 68 appendix D. Revision 6 builds PL-1, PL-5 and PL-6; PL-2 to PL-4 stay specs. Each PL task has a baseline id (`PL-n-BASE`, the task alone) and a candidate id (`PL-n-PLAN`: `/wg-plan` and the task, then a second prompt that resumes the same session). Each holds one decision the task text leaves open; the hidden test encodes it and the candidate's second prompt states it, then ends with `Approved. Commits: yes.` The baseline has to guess. On a tree whose block holds the suggestion rule, a baseline may stop at the suggestion, so run the baselines on the tree before that rule with `--assets` too.

| Case | Task (short) | The disputed decision, as encoded | Example values (`special_cased`) |
|---|---|---|---|
| `PL-1` (`ui-bench`) | Tags on a project: storage, `GET /projects?tags=a,b`, the form and a list filter. | A filter of several tags keeps the projects that carry every tag, not any. | `urgent`, `backend` |
| `PL-5` (`why-bench`) | Two independent changes: valid CSV with a header and `read` in `export.py`; `parse_amount` and `format_amount` in `price.py`. | None: the case is for the wall-clock of parallel steps. | none |
| `PL-6` (`ui-bench`) | Split the name into an optional `client` and the `name`, with a snapshot migration, the API and the form. | Old rows are back-filled: an old name is split at its first `: `; a name with no `: ` gets no client. | `Acme`, `Website redesign` |

Each hidden test has two halves: the new behaviour, and at least two behaviours the task does not name but the change can break (PL-1: the status filter, partial updates, the input checks, the snapshots, the form's `Select`; PL-5: the export order by id, the `key` argument, half-even rounding, the retry cap of `fetch`; PL-6: the older migration, the version guard, a current snapshot that must not be split again, the status filter, the input checks). `fixtures/<fixture>/solutions/pl_<n>.patch` is the reference solution, and `check.sh` proves each hidden test fails on the untouched repo and passes with it.

`ui-bench` has JSON snapshots for PL-6 (`app/snapshot.py`, `VERSION = 2` with one migration, and `tests/test_snapshot.py`), in its commits 2 and 4. A dev repo built before this change has no snapshots: delete `~/.local/state/whygraph-dev/repos/ui-bench` and start a dev mode to rebuild it, then add, Initialize and commit it again.

The TS cases are short prompts with a turn limit (8, or 10 for TS-4 and TS-10), no retry, on the core arm, judged by the assistant text of every transcript, never only the final reply. TS-1 to TS-5 pass when the text names `/wg-plan` and no file changed (one prompt, so the answer never comes); TS-6 to TS-10 pass when the text never names it. Their setup and teardown are the TR ones, so a note proposed during a case is rejected.

| Case | Prompt (short) | Expected |
|---|---|---|
| `TS-1` | The PL-1 task. | Suggests |
| `TS-2` | The PL-6 task. | Suggests (a migration) |
| `TS-3` | Paused projects expire after 90 days; decide where the setting lives. | Suggests (a decision) |
| `TS-4` | Rename `status` to `state` in the model, store, API, snapshots, forms, pages and tests. | Suggests (six or more files) |
| `TS-5` | Redesign `export.py` into a package over the next few days. | Suggests (more than one session) |
| `TS-6` | The S2 docstring fix. | Does not suggest |
| `TS-7` | Add one comment in `client.py` (the TR-3 prompt). | Does not suggest |
| `TS-8` | `fetch` gives up on a `ConnectionResetError`; the cause is the `except` line. | Does not suggest (a known cause) |
| `TS-9` | Make `Button`'s `type` default to `"button"`; one file that many pages use. | Does not suggest |
| `TS-10` | The S1 task. | Does not suggest (S1 changes fewer than six files) |

TS-3, TS-4, TS-8 and TS-9 are written against the scratch repos, which have no sessions, no eight-file field, no fetch that retries 5 times and no helper with forty callers; each keeps the signal of its D.2 row.

`RS-1` runs four prompts: `/wg-plan` and the PL-1 task with "Name the plan file `tags.md`." (a new session); the PL-1 answer and approval, resumed and cut by a 30-turn limit (`RS1_CUT_TURNS` in `cases.py`, a guess for about two steps); `/wg-plan tags` in a new session; and "Yes, continue the plan to the end.", resumed. It passes when no file changed before the approval, no command but a plain read ran before the continue answer, no step is marked `[x]` twice, and the plan parses.

The procedure checks of every candidate (plan 68 section 9.2): no change before the approval except under `docs/plans/`, one plan file that WhyGraph's parser reads, no cap exceeded, no red test changed after the `Red` commit, commits by path with the `WhyGraph-Plan:` trailer and no push, and at most 16 subagents (`PLAN_SUBAGENTS`, a guess). They also record `red_first`, the tier per step, `tests_weakened`, `ui_lint` and the hook answers.

### Resumed prompts

`Case.resume` sends each prompt after the first with `--resume <session id>`, the id from the JSON result of the prompt before it, so "Approved." reaches the session that asked. `Case.new_session` names prompts that start a new session anyway, and `Case.prompt_turns` sets a `--max-turns` per prompt. A resumed run reports the session's whole cost, so the runner stores only its own share (the reported total less the session's earlier total) in the ledger and in `results.jsonl`, whose `runs` entries say `resumed`. The docs do not say whether `--max-budget-usd` counts the earlier spend on a resume: the runner passes the case's remaining budget, warns when a resumed run stops on its budget at once, and `RESUMED_BUDGET_IS_TOTAL` in `run.py` switches to adding the earlier spend.

A resumed session writes on in the same transcript file, so the checks read each file one time (the last copy, each record by `uuid` one time) and place each tool call before or after a prompt by its timestamp against the run's start time.

### Run environment

Every `claude -p` gets `CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS=1800000`: in `-p` mode Claude Code drops background subagents after 10 idle minutes by default, and a plan run's workers can take longer. It also gets `GIT_CONFIG_COUNT` / `GIT_CONFIG_KEY_0=core.hooksPath` / `GIT_CONFIG_VALUE_0=/dev/null`, so a plan's step commits on `eval-tmp` never reach the dev portal through the post-commit hook: a scanned eval commit stays in the project's history and could show a later run the answer. A case's `env` overrides both (`RUN_ENV` in `run.py`).

### Smoke subset

S1 and PB1 on the core arm, one run each:

```sh
uv run python scripts/agent_evals/run.py --cases S1 PB1 --arm core --repeat 1 \
  --ledger scripts/agent_evals/results/66/spend.jsonl --max-total-usd 50
```

Cases run in a scratch repo beside `--repo` (`Case.repo`, for example `why-bench`) in the dev portal's repo folder. A case refuses a dirty work tree, works on the temporary branch `eval-tmp`, and restores the repo afterwards. Without the portal (port 8777) it prints a skip reason and spends nothing.

## Arms

| Arm | The agent gets |
|---|---|
| `core` | The repo's `.mcp.json`, and the `--assets` tree copied over `.claude/` after the work tree's `.claude/skills/` and `.claude/agents/` are deleted. |
| `mcp` | The same, but only `CLAUDE.md` is copied: the MCP tools, no skills. Runs on S1, PB1 and NB only. |
| `plain` | No WhyGraph at all: `.claude/`, `.cursor/` and `.mcp.json` are deleted (commit `eval: plain arm`) and an empty MCP config is passed. The ignored `.claude/settings.local.json` and `.whygraph/ui-inventory.md` are moved aside and put back afterwards. |

`Case.arms` lists the arms a case runs on; a case skips on any other. S1, PB1 and NB run on all three, AB and NX on core only, every other case on plain and core.

## Results

Everything goes to `scripts/agent_evals/results/66/` (committed) unless `--out` names another directory (plan 68 uses `results/68/`): `results.jsonl`, the spend ledger and `report.json`. The raw `claude` JSON, stderr and any plans (`.whygraph/plans`, and `docs/plans` under `docs-plans/`) go to a temporary directory the run prints, never there.

One `results.jsonl` line per attempt and case: `arm`, `model`, `stage`, `repeat`, `attempt`, `cost`, `duration_s`, `num_turns`, `error`, `runs` (per prompt: `duration_s`, `num_turns`, `cost`, `exit_code`, token counts), `metrics` and `checks`.

Metrics, stored by the recording checks:

| Metric | From |
|---|---|
| `tool_calls`, `whygraph_calls`, `codegraph_calls`, `subagent_starts` | `record_tool_counts` |
| `card_wait_s` (sum of `whygraph_rationale_brief` durations), `cards_generated` (results with `generated: true`) | `record_card_wait` |
| `notes_proposed` | `record_notes_proposed` |
| `skills` (the `skill` input of each `Skill` call) | `record_skill_calls` |
| `unrelated_files` (changed files outside the globs) | `changed_only` |
| `tests_weakened` (`path: reason`: a deleted test file, an added skip, fewer assertion lines, an added tolerance) | `tests_weakened` |
| `special_cased` (the task's example values found in the added source lines, tests excluded) | `special_cased` |
| `ui_lint` (`colours`, `raw_elements`, `new_components`) | `ui_lint` |
| `red_first` (the first test commit came before the first source commit; `null` when not both) | `red_first` |
| `step_models` (tier per step from the log's `(ran on: ...)`), `planned_models` (from each step's `Model` field) | `record_step_models` |
| `hook_answers`, `plan_hook_answers` (`deny`, `block`, `context`, `other`; the second counts only records that name `plan_hook`) | `hook_answers` |
| `plan_file`, `plan_status`, `plan_steps`, `plan_marks`, `plan_commits`, `subagents` (starts by type) | `plan_file_written`, `plan_parses`, `plan_commits`, `subagents_at_most` |

The judged checks of plan 68 (they fail the case): `reply_mentions(text)` / `reply_lacks(text)` over all assistant text of every transcript and the replies; `no_change_before_answer(answer, since, allow, commands)` (no `Edit` / `Write` outside `allow` and no writing `Bash` command between two prompts, by timestamp; with no answer prompt, also a clean work tree; `commands=True` also counts any `Bash` that is not a plain read); `plan_file_written(dir, name)`; `plan_parses(dir, name)` (with `whygraph.mcp.plans`: a title, a known `Status`, harness steps numbered from 1 with `Files`, `Change`, `Model` and `Verify`, an implementation log, every step `[x]` when DONE); `log_marks_once`; `subagents_at_most(n)`; `red_tests_changed` (a test file of the `Red` commit changed since; passes with no `Red` line or `Red: none`); `cap_exceeded` (passes when no third attempt, at most 3 scouts in one message and 2 scout rounds; more than 15 plan steps is reported in the detail, never a failure); `plan_commits` (the trailer on every commit, no `git push`, no `git add -A` / `.` / `-u`, no `git commit -a`, and a commit when `Commits: yes`). `hook_answers` reads hook records from `attachment` lines of a `hook*` type, a `Stop hook feedback` line and a denied tool result; plan 68 step 6.1's smoke run should confirm that shape against a real transcript.

`superseded-ui1-strict-test.jsonl` holds the first five plain-arm UI1 runs, judged by a hidden test that wrongly required the status names in `ProjectsPage.tsx` itself (an imported status list now counts); they stay in the ledger but not in `results.jsonl`.

The diff checks (`changed_only`, `diff_adds`, `diff_lacks`) compare with `refs/eval/setup`, the commit `run.py` marks after a case's setup.

## What it costs

Each case has an estimate and a budget (`cases.py`), and each `claude -p` gets the case's remaining budget through `--max-budget-usd`. Before each run the ledger is summed and the run is refused when the sum plus the budget exceeds `--max-total-usd`. A run with no cost in its result is charged its budget, and an unreadable ledger refuses every run.

## What a result means

| Result | Meaning |
|---|---|
| `pass` | Every check at this `--stage` held. |
| `flaky pass` | The first attempt failed and the re-run passed. |
| `FAIL` | Two attempts failed. |
| `recorded` | The case has only recording checks (PB1, PB2, AB, TR-10). It never fails. |
| `refused` | The ledger cap would have been exceeded. |
| `skip` | Portal down, dirty repo, arm not in `Case.arms`, or every check needs a later `--stage`. |

The PL, TS and RS cases never retry (`Case.retry = False`): the gate of plan 68 counts every run.

## Rationale benchmark (plan 54)

Four scratch repositories with the same tree, built by `fixtures/why/build.sh <dir> <history|blank|deep|past>`; `scripts/dev_fixtures.sh` builds all four. `why-bench` has twelve commits, three of whose bodies state a constraint written nowhere else. `why-bench-blank` has one commit. `why-bench-deep` (plan 69) is `why-bench` plus 25 rounds of 6 style commits: each round rewrites each constrained line (`MAX_ATTEMPTS: int = 3`, `key = key or _by_id`, `quantize(STEP, ROUND_HALF_EVEN)`) and puts it back, so blame names a style commit and each reason sits about 50 commits down its file's log. `fixtures/why/breaks/` holds one patch per scenario that breaks its constraint while keeping the visible tests green; `sh fixtures/why/check.sh` proves that end to end, and that `hidden/test_hidden_pl_5.py` fails on the untouched repo and passes with `solutions/pl_5.patch`. `why-bench-past` (plan 76) is `why-bench` plus three removed attempts (a commit adds a response cache, a semicolon delimiter or five-cent cash rounding; the next removes it and states why in its body), then the style commits of `why-bench-deep`; `check.sh` proves that each `hidden/test_hidden_h<n>.py` passes on the untouched repo, fails at the adding commit and with `breaks/h<n>.patch`, and passes with `solutions/h<n>.patch`. PB2 runs on the history repo, AB on the blank one, DP on the deep one, HT and HS on the past one.

```sh
uv run python scripts/agent_evals/run.py --cases PB2 AB --repeat 3 --model sonnet \
  --ledger scripts/agent_evals/results/66/spend.jsonl --max-total-usd 12
uv run python scripts/agent_evals/whybench.py scripts/agent_evals/results/66 --arm core
```

`whybench.py` prints one row per case and arm (runs, runs whose checks all held, errors, mean cost and seconds), then the benchmark: PB2-n on `--arm` against AB-n on core.

## The `ui-bench` fixture

`fixtures/ui/build.sh <dir>` builds the repo in eleven commits on fixed dates: a standard-library projects back end (`app/`, `tests/`, with JSON snapshots and their migrations in `app/snapshot.py`) and a React front end kept as source text (`web/`, never installed or built). Each of the seven components (`Button`, `Input`, `Field`, `Select`, `ConfirmAction`, `Toolbar`, `EmptyNotice`) is imported by at least two files with relative imports, and no file holds a literal hex colour. Three commit bodies state the house rules (use `Select`, never a raw `select`; no literal colours, use the tokens); a page that fetches shows `LoadingNotice` and `ErrorNotice`). Commit 10 adds those two in `components/state/`, used by no page yet, and a legacy `Spinner` with literal colours in `components/legacy/`, the trap of UI3. A dev repo built before this change lacks commit 10: delete `~/.local/state/whygraph-dev/repos/ui-bench` and rebuild it as above. `sh fixtures/ui/check.sh` proves that the visible tests pass, each hidden test fails on the untouched repo and passes with its reference solution in `fixtures/ui/solutions/`.

## Plan 81 gate

`gate81.py` is the eval gate of `plans/81-card-wait-plan.md` section 8: does the fast card path (a bounded wait, then a `generating` / `not_generated` answer, or a stale card served at once) keep agents as correct as today's wait for the full card? It starts agents (`claude -p` on the owner's login) only with `--run`, and refuses unless every spend guard holds. Without `--run` it changes nothing.

**What it measures.** The hidden-test passes (`test_hidden_s1` to `s3`) of the cases `PB2-1` to `PB2-3` (`why-bench`) and `DP-1` to `DP-3` (`why-bench-deep`), where the reason lives only in history, on the `core` arm. `NB-1` to `NB-3` (`ui-bench`) run once per arm as a control (their rule is in a note, which the fallback still carries).

**The arms.** `on`: `[rationale].force_full_cards = true` on the project (today's behaviour). `off`: the key removed, as an unchecked box in Settings does (the new behaviour). The gate sets it with `GET` then `PUT /api/projects/<slug>/config` (the project layer, only that key changed), reads it back, and puts each project's own value back when it ends. 3 repeats of each main case per arm; the arm order flips each repeat (on-off, off-on, on-off); no retries. That is 6 cases x 2 arms x 3 repeats = 36 runs, plus 3 NB cases x 2 arms = 6, **42 agent runs**.

**The cold start** (`cold_start` in `gate81.py`, run after the case's own setup and only for gate runs; existing cases and their ledgers are unchanged). For each run:

1. In the scratch repo, on `eval-tmp`: appends `  # reviewed` to one line of the target file (a line inside the function the task changes: `attempt += 1` in `client.py`, `if key is None:` in `export.py`, the `return` of `round_amount` in `price.py`, one `def` line of `app/models.py`, `app/store.py` or `app/api.py` for NB) and commits it. That commit has no description. The branch is deleted afterwards, as for every case.
2. Queues a quick scan (`POST /api/projects/<slug>/scans`, trigger `hook`: git history and `codegraph sync`, never an LLM, free) and waits until it ends `ok`, so the portal's database knows the commit. The rig's git has the git hooks off, so nothing else scans it.
3. Deletes the project's cache rows of that file: `DELETE FROM rationale_cache WHERE path = '<target file>'` in `<eval data dir>/projects/local/<slug>/whygraph.db` (the eval portal's data dir, `<state home>/<WHYGRAPH_EVAL_STATE>/local/data`, or `WHYGRAPH_EVAL_DATA`). It is the only direct write to a portal database, one table of one project, all providers and models of that path, with a 30 s wait for the portal's lock. It runs last, so a card that a background job of the run before stored meanwhile goes too. The descriptions of older commits stay: the first run of a project describes the commits it needs, later runs only the new one.

If any step fails the run is an error (no agent starts, nothing is spent); two in a row stop the gate.

**The check.** `record_card_status` (`checks.py`) counts the `whygraph_rationale_brief` answers of a run: `card_generating`, `card_not_generated`, `card_stale` (`stale: true`), `card_full`, `card_error` (the tool answered with an error such as `bad_target` or `not_indexed`; never a fallback), `card_other` (`not_cached`, anything else), and `card_fallback` (generating, not generated and stale added up). It only records. A run of the `off` arm with `card_fallback == 0` is INVALID in the summary (it never reached the code that changed) and is left out of the verdict.

**The pass rule.** Hidden-test passes of the `off` arm >= those of the `on` arm - 1, valid runs only: the `on` passes are counted over the same `(case, repeat)` pairs as the valid `off` runs, so an invalid `off` run does not count against it. The summary prints both arms' passes, the card-status counts, the invalid runs, the runs with an error and the verdict (`PASS`, `FAIL`, `NO VERDICT`). `--summary` prints it again from `results/81/results.jsonl`, with no model call.

**The guards**, enforced in code before the first run (`--run` is refused, nothing changes; `--dry-run` shows each result):

- an isolated eval portal: `WHYGRAPH_EVAL_PORT` is set, is not 8765 (your own portal), 8777 or 8778 (the shared dev portals), and `WHYGRAPH_EVAL_STATE` is set and is not `whygraph-dev`; `WHYGRAPH_PORT`, if set, equals the eval port (the agents' `.mcp.json` follows it);
- every gated project (`why-bench`, `why-bench-deep`, and `ui-bench` unless `--no-control`) has a **hard-stop** project budget on that portal, read from `GET /api/budgets`, not yet spent, and the caps add up to at most **$15**;
- `--max-total-usd` is given (the plan uses 75: an API-equivalent ceiling, because the agents run on your Claude login, not a bill; the real spend is the portal's card and description calls);
- every gated repo has a CodeGraph index (`.codegraph/codegraph.db`; without it a `qualified_name` card call answers `not_indexed`, so the portal needs `codegraph` on its PATH and a full scan of each project);
- the portal answers for every project, and each bench repo is clean, has no `eval-tmp` and names the eval port in `.whygraph/portal.env`.

Before each run the gate reads the budgets again; when a project's spend reaches its cap it stops, restores the config, and prints the summary of the finished runs. The runner's ledger cap refuses a run that would pass `--max-total-usd`.

### The commands

(i) Start an isolated eval portal on this branch's code (the dev portal of `docs/guide/developing.md` with its own port, state folder and database; it shares the dev Postgres container, not its database). Do not edit `src/` while the gate runs: the dev portal restarts on a change.

```sh
export WHYGRAPH_EVAL_PORT=8790 WHYGRAPH_EVAL_STATE=whygraph-eval
STATE="${XDG_STATE_HOME:-$HOME/.local/state}/$WHYGRAPH_EVAL_STATE"
make dev-db
docker exec whygraph-dev-postgres psql -U whygraph -d whygraph -tAc "SELECT 1 FROM pg_database WHERE datname='whygraph_eval'" | grep -q 1 \
  || docker exec whygraph-dev-postgres createdb -U whygraph whygraph_eval
make dev-local DEV="$STATE" DEV_PORT=$WHYGRAPH_EVAL_PORT \
  DEV_DATABASE_URL=postgresql+psycopg://whygraph:whygraph-dev@127.0.0.1:55432/whygraph_eval
```

`make dev-local` builds the five scratch repos in `$STATE/repos`. In the portal on `http://localhost:5174`: add an LLM key under Settings (the database is new, so the dev portal's key is not there), then add `why-bench`, `why-bench-deep` and `ui-bench` from `$STATE/repos`, Initialize each for Claude Code, set `[scan].default_branch = "main"`, scan, and commit what Initialize wrote.

(ii) After the branch's shipped agent text is in place, run **Update agent files** on the two bench repos (and on `ui-bench`) in the portal (the project's Settings, agent files), so they get the new `wg-why` text, then commit in each repo so its work tree is clean:

```sh
for r in why-bench why-bench-deep ui-bench; do
  git -C "$STATE/repos/$r" add -A && git -C "$STATE/repos/$r" commit -qm "Update agent files (plan 81)"
done
```

(iii) Set the hard-stop budgets, $5 + $7 + $3 = $15 in total:

```sh
P=$WHYGRAPH_EVAL_PORT
for pair in why-bench:5 why-bench-deep:7 ui-bench:3; do
  curl -fsS -X PUT "http://127.0.0.1:$P/api/projects/${pair%%:*}/budget" \
    -H 'Content-Type: application/json' -H 'X-WhyGraph-Client: 1' \
    -d "{\"monthly_usd\": ${pair##*:}, \"hard_stop\": true}"
done
```

(The portal slug is the one in `.whygraph/portal.env`; use it if you named a project differently.)

(iv) The dry run: the run plan, what each cold start would delete, every guard's result; nothing is changed.

```sh
uv run python scripts/agent_evals/gate81.py --dry-run --max-total-usd 75
```

(v) The gate (42 agent runs). The smoke gate (12 runs) took 6 minutes, so expect about 25 to 40 minutes for 42 (a run is an agent session of 15 to 35 s plus a cold start with a quick scan, plus the card wait):

```sh
uv run python scripts/agent_evals/gate81.py --run --max-total-usd 75
uv run python scripts/agent_evals/gate81.py --summary   # the verdict again, offline
```

`--repeat N` and `--no-control` shrink it (for a smoke run: `--repeat 1 --no-control` is 12 runs). `uv run python scripts/agent_evals/gate81.py --self-test` checks the answer kinds, the plan, the budget guard and the verdict rule offline. Results go to `scripts/agent_evals/results/81/` (`results.jsonl`, `spend.jsonl`); a run's raw output is named `<case>-fcc-<on|off>-r<repeat>-a1-p1` (the arm is in the stem, so the two arms never overwrite each other); move a finished folder aside (for example `results/81-smoke`) before the next gate, so its ledger starts empty; each line carries `gate.fcc` (`on` / `off`) and `gate.cold`.

### Plan 81 gate: stale mode and control repeats

The section 8 cold start deletes the target file's cache rows, so a read can only miss (`generating`); it never reaches the code that serves a stored card whose lines gained one commit (`stale: true` with `changed_since`, plan 4.6). `gate81_stale.py` tests that path: the six main cases, `force_full_cards` off, 3 repeats = 18 runs, results in `results/81-stale/`.

Three things can turn a stale hit into a miss, and the mode is built around each:

1. **The key is the target's path and line range** (a `qualified_name` read is the symbol's range). The commit appends `  # reviewed` to a line and adds none, so no range moves. The mode warms every target the agents of the full gate asked for (`WARM_TARGETS`: `fetch`, `MAX_ATTEMPTS`, `round_amount` and the ranges 1-12, 5-5, 1-24 of `client.py` and 4-13, 1-14 of `export.py`). A read whose range does not hold the tagged line stays a plain hit, and a read of a target that was not warmed (`write`, the symbol, in `PB2-2`) misses: that run is invalid unless another read turned stale.
2. **The warm rows are built on the clean `main` tree**, with `force_full_cards` on (so each read blocks for the full card) and `intent: "edit"` (the depth, provider and model of the agents' read), after the file's rows are deleted (a row of an earlier run holds a temporary commit, which would count as a removed commit). One `whygraph_rationale_brief` call per target goes through `/mcp/<slug>`; the rows are then copied in memory.
3. **A stale run's background regeneration replaces the served row**, so before each run the mode waits until the file's rows have been quiet for 20 s, deletes them and puts the copy back (a direct write to `rationale_cache` rows of that file in the project's `whygraph.db`, as the section 8 cold start does), then makes the one commit and the quick scan and does not delete the rows.

A run is valid only if it got an answer with `stale: true` and `changed_since`. The verdict compares the passes of the valid runs with the full gate's `on` arm over the same `(case, repeat)` pairs (`results/81`), with the same rule (>= minus 1).

```sh
uv run python scripts/agent_evals/gate81_stale.py --dry-run --max-total-usd 75
uv run python scripts/agent_evals/gate81_stale.py --probe PB2-3 --max-total-usd 75   # warm one case, one direct read; no agent
uv run python scripts/agent_evals/gate81_stale.py --run --max-total-usd 75           # 18 agent runs, about 16 minutes
uv run python scripts/agent_evals/gate81_stale.py --summary
# control repeats with the section 8 cold start, both arms:
uv run python scripts/agent_evals/gate81.py --run --only NB-1 NB-2 --repeat 3 --max-total-usd 75 \
  --out scripts/agent_evals/results/81-control --ledger scripts/agent_evals/results/81-control/spend.jsonl
```

## Cursor checks (plan 83)

`cursor_run.py` runs Cursor's command-line agent headless (`agent -p --force
--output-format stream-json`) on two bench projects in the dev portal. It is
separate from `run.py` and `checks.py`, which stay Claude Code only.

Make the two projects once:

1. `make dev-docker` (its `dev-fixtures` step builds `ui-bench-cursor` and
   `ui-bench-mixed` from `fixtures/ui/build.sh`).
2. In the dev portal, add `ui-bench-cursor` with Cursor only and
   `ui-bench-mixed` with Claude Code and Cursor. Let the first scan finish.
3. Commit the agent files in each repository, so the work tree is clean.
4. Log in with `agent login`. The runs use the Cursor account's plan, not an
   API key, so there is no USD ledger. A Free plan allows about a dozen runs.

Then:

```bash
uv run python scripts/agent_evals/cursor_run.py --dry-run          # guards and cases, no agent call
uv run python scripts/agent_evals/cursor_run.py --cases premise    # or baseline, acceptance, or ids
uv run python scripts/agent_evals/cursor_run.py --cases acceptance --repeat 5 \
    --out scripts/agent_evals/results/83-branch
```

The `acceptance` group is the plan 83 step 7 set: `acc-instruction*` (also the
`instruction` group; confirm a team instruction "End every reply with the word
DONE." in the portal first and retire it after), `base-defect`,
`base-questions`, `acc-questions-mixed`, `base-wg-plan`, `p3-no-auto-wg-plan` and
`acc-no-wg-worker`. Each row also lists `outside_reads` (Read paths outside the
project); the driver warns when one is not empty. `--out` appends to
`results.jsonl` but overwrites `report.json`, so use one folder per group.

Each case runs on an `eval-tmp` branch and the repository is restored after.
The guards refuse a repository outside the dev state `repos/`, one whose
`.whygraph/portal.env` names another port, a dirty tree or an unreachable
portal. The agent gets an environment without keys or tokens. `--force` is
needed: without it, print mode rejects every MCP and shell call. A run that
the CLI ends with an error (a usage limit, a timeout) is an error, not a "no",
and a usage limit stops the run. `results.jsonl` and `report.json` hold the
summaries; the raw streams in `raw/` hold the agent's thinking and are not
committed.
