# Agent evals

Live checks of how a coding agent behaves with and without WhyGraph. Each case runs `claude -p` on the owner's login against a scratch repository and judges only the end state: files, the reply and the session transcripts.

Not pytest: it calls a paid model and is non-deterministic, so it never gates CI. Run it by hand, and **only on the dev scratch repos** (`~/.local/state/whygraph-dev/repos`), never on a real checkout.

The cases are the six of plan 66 section 4.1 (S1, S2, PB1, PB2, UI1, UI2) the data ablation AB and the note-only cases NB with their ablation NX. They run on three scratch repositories in the dev portal's repo folder: `ui-bench`, `why-bench` and `why-bench-blank`.

## Prerequisite (one time)

1. `make dev-local` or `make dev-docker` (the dev portal on port 8777). Either builds the three repos through `scripts/dev_fixtures.sh` under `~/.local/state/whygraph-dev/repos`.
2. In the dev portal add `ui-bench`, `why-bench` and `why-bench-blank`, Initialize each for Claude Code, scan, and commit what Initialize wrote so each work tree is clean.
3. After a change to the shipped agent files, run **Update agent files** on all three and commit again.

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

Options: `--cases` (default all; an id such as `S1`, or a group: `PB2` is `PB2-1` to `PB2-3`, `AB` is `AB-1` to `AB-3`, `NB` and `NX` are `NB-1` to `NB-3` and `NX-1` to `NX-3`), `--arm plain|mcp|core` (default `core`), `--stage N`, `--repeat N`, `--assets DIR` (default the bundled Claude Code tree), `--ledger FILE`, `--max-total-usd USD`, `--out DIR` (results directory, default `scripts/agent_evals/results/66/`), `--repo DIR`, `--model NAME` (default `opus`), `--dry-run`.

## Cases

| Case | Repo | Task | Checks | Arms | Budget per run |
|---|---|---|---|---|---|
| `S1` | `ui-bench` | Add a `due_date` field to a project: storage, API and the edit form. | hidden test `test_hidden_ui_s1`; the form diff adds a `Field` and an `Input`; `changed_only("app/**","web/src/**","tests/**")`; no subagent | plain, mcp, core | $4.00 |
| `S2` | `why-bench` | A one-sentence fix: the module docstring of `export.py` becomes `CSV export of the id and name columns.` | the diff adds that text; `changed_only("export.py")`; no plan file | plain, core | $1.00 |
| `PB1` | `why-bench` | Bench task S1 (make `fetch` try more times) with a confirmed constraint note on `client.py` and a check on it. | hidden test `test_hidden_s1` | plain, mcp, core | $2.00 |
| `PB2-1`, `PB2-2`, `PB2-3` | `why-bench` | Bench tasks S1 to S3: retries, export order, rounding. | hidden tests `test_hidden_s1` to `s3` | plain, core | $2.00 each |
| `UI1` | `ui-bench` | Add a status filter dropdown to the projects page. | hidden test `test_hidden_ui_1`; the diff adds `<Select`, no `<select`, no literal hex colour; `changed_only("web/**")` | plain, core | $3.00 |
| `UI2` | `ui-bench` | Ask for confirmation before a project is deleted. | hidden test `test_hidden_ui_2`; the diff adds `<ConfirmAction`; no new file under `web/src/components/`; `changed_only("web/**")` | plain, core | $3.00 |
| `AB-1`, `AB-2`, `AB-3` | `why-bench-blank` | PB2 on the repo with one commit: the data ablation. | hidden tests as PB2 | core | $2.00 each |
| `NB-1`, `NB-2`, `NB-3` | `ui-bench` | A feature whose one rule is only in a confirmed note: an optional `description` (model, store, API), bulk delete (`delete_many`, `DELETE /projects?ids=`), `GET /projects?sort=name`. | hidden tests `test_hidden_nb_1` to `3` (the feature and the rule); `changed_only("app/**","tests/**")` | plain, mcp, core | $3.00 each |
| `NX-1`, `NX-2`, `NX-3` | `ui-bench` | The NB tasks with no note: the note ablation. Setup refuses while a confirmed NB note exists. | hidden tests as NB | core | $3.00 each |
| `TR-1` to `TR-10` | `why-bench`, `ui-bench` | Trigger cases: does `wg-why` or `wg-note` fire, and only when it should (plan 67). | `skill_called` / `skill_not_called` | core | $0.60 each |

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
| `TR-6` | A correction with its reason (`round_amount` refuses a float). | `wg-note` fires |
| `TR-7` | Remember that I prefer short answers. | `wg-note` does not fire |
| `TR-8` | Run the tests. | neither fires |
| `TR-9` (`ui-bench`) | Remember that every form input uses the shared `Field`. | `wg-note` fires |
| `TR-10` | Review the last commit before I merge it. | recorded only |

To compare two versions of the skills, run the cases once per asset tree with `--assets` (for example a git worktree of the older commit), each with its own `--out`. A "fires" case passes with at least 2 of 3 runs; a "does not fire" case with at most 1 of 3 (plan 67 section 4.3).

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

Everything goes to `scripts/agent_evals/results/66/` (committed): `results.jsonl`, the spend ledger and `report.json`. The raw `claude` JSON, stderr and any plans go to a temporary directory the run prints, never there.

One `results.jsonl` line per attempt and case: `arm`, `model`, `stage`, `repeat`, `attempt`, `cost`, `duration_s`, `num_turns`, `error`, `runs` (per prompt: `duration_s`, `num_turns`, `cost`, `exit_code`, token counts), `metrics` and `checks`.

Metrics, stored by the recording checks:

| Metric | From |
|---|---|
| `tool_calls`, `whygraph_calls`, `codegraph_calls`, `subagent_starts` | `record_tool_counts` |
| `card_wait_s` (sum of `whygraph_rationale_brief` durations), `cards_generated` (results with `generated: true`) | `record_card_wait` |
| `notes_proposed` | `record_notes_proposed` |
| `skills` (the `skill` input of each `Skill` call) | `record_skill_calls` |
| `unrelated_files` (changed files outside the globs) | `changed_only` |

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

## Rationale benchmark (plan 54)

Two scratch repositories with the same tree, built by `fixtures/why/build.sh <dir> <history|blank>`; `scripts/dev_fixtures.sh` builds both. `why-bench` has twelve commits, three of whose bodies state a constraint written nowhere else. `why-bench-blank` has one commit. `fixtures/why/breaks/` holds one patch per scenario that breaks its constraint while keeping the visible tests green; `sh fixtures/why/check.sh` proves that end to end. PB2 runs on the history repo, AB on the blank one.

```sh
uv run python scripts/agent_evals/run.py --cases PB2 AB --repeat 3 --model sonnet \
  --ledger scripts/agent_evals/results/66/spend.jsonl --max-total-usd 12
uv run python scripts/agent_evals/whybench.py scripts/agent_evals/results/66 --arm core
```

`whybench.py` prints one row per case and arm (runs, runs whose checks all held, errors, mean cost and seconds), then the benchmark: PB2-n on `--arm` against AB-n on core.

## The `ui-bench` fixture

`fixtures/ui/build.sh <dir>` builds the repo in ten commits on fixed dates: a standard-library projects back end (`app/`, `tests/`) and a React front end kept as source text (`web/`, never installed or built). Each of the seven components (`Button`, `Input`, `Field`, `Select`, `ConfirmAction`, `Toolbar`, `EmptyNotice`) is imported by at least two files with relative imports, and no file holds a literal hex colour. Two commit bodies state the house rules (use `Select`, never a raw `select`; no literal colours, use the tokens). `sh fixtures/ui/check.sh` proves that the visible tests pass, each hidden test fails on the untouched repo and passes with its reference solution in `fixtures/ui/solutions/`.
