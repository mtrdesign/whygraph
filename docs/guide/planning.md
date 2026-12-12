# Planning a change

WhyGraph gives your agent a short **block of instructions** that the agent always reads, and two
**skills**, `wg-why` and `wg-note`. For most tasks that is all: your agent plans in its own way and uses
WhyGraph for the part that only WhyGraph knows, why the code is the way it is. For a complex change,
Claude Code also gets two plan skills. With [`/wg-plan`](#wg-plan) the agent writes a plan file, you
approve it, and the agent does the steps and asks you when it needs an answer. With
[`/wg-plan-deep`](#wg-plan-deep) it plans longer, asks first, and then does the steps without a question. This page says what the agent does, and how a plan that your team commits
becomes part of the project's history.
[How the harness is designed](harness-design.md) explains why it has this shape, and lists the
sources.

!!! note "A pipeline that was removed"
    Versions before 2.11 installed a pipeline of slash commands that planned and implemented a task.
    It is gone. [Removed in 2.11](#removed-in-211) says what replaced each part. `/wg-plan` is not the
    old pipeline: it runs only when you type it, and it writes one plan for the task, of about 15 steps at most.

## Working with an agent { #working-with-an-agent }

When you [set up a project](../portal/projects.md#set-up) and pick Claude Code or Cursor, the portal
installs three kinds of file. The [Connecting agents](../portal/agents.md#what-gets-written) page lists
the paths.

- **The block.** About 40 lines that the agent reads in every session: `.claude/CLAUDE.md` for Claude
  Code, `.cursor/rules/whygraph.mdc` (an always-on rule) for Cursor.
- **The skill `wg-why`.** It reads the recorded reasons for code before the agent changes the code.
- **The skill `wg-note`.** It proposes a [project note](notes.md) after you correct the agent.
- **Claude Code only: the skills `wg-plan` and `wg-plan-deep`** and four small agents, `wg-scout`,
  `wg-worker`, `wg-reviewer` and, for the deep plan, `wg-auditor`. See
  [Planning a complex change](#wg-plan) and [A deep plan that runs alone](#wg-plan-deep).
- **Claude Code only: the skill `wg-claude-md`,** which writes or shortens the project's own
  `CLAUDE.md` when you type `/wg-claude-md`. See
  [Writing CLAUDE.md](../portal/agents.md#whygraph-claude-md).

### The block

The block tells the agent to:

- use **CodeGraph**, not grep, to find code, and to call `codegraph_explore` once for each question;
- run `wg-why` before it changes existing code, and to use `Read` and `Edit` for source files, not
  `Bash`, so that the notes for a file reach the agent;
- keep **protected behaviour**: a constraint or a risk on a card, and a confirmed note. When the task
  conflicts with it, the agent stops and tells you;
- use `wg-note` after you correct it on protected behaviour;
- after you correct how it works, offer one time to propose a
  [team instruction](notes.md#team-instructions), and propose it only after your yes (Claude Code);
- before it corrects a defect, write four lines in the chat: the behaviour now, the correct
  behaviour, the behaviour that must not change, and the test that fails now; then write that test
  first when the project has tests (Claude Code);
- offer you two paths before the first change when the change needs a design decision that a
  person can dispute, touches 6 or more files, touches permissions, payments, data deletion or a
  migration that the task names, removes or renames a part of a public API, or needs more than one
  session (Claude Code): a plan, which you start by typing `/wg-plan` or `/wg-plan-deep`, or a few questions about the
  disputed decisions, after which it does the task without a plan and lists your answers in a
  `Decisions:` line of its report. It recommends the plan for the sensitive areas, a public API and
  work over several sessions (for the last one, the deep plan), and the questions for the rest. It asks in the question dialog when it
  can, waits for your answer, and offers the paths once for each task;
- end a task that changed files with the [hand-off report](#the-hand-off-report), and not say that the
  work is complete before it runs a command after its last change;
- stop after two failed attempts at the same problem, and make a new plan or ask you.

The text in a WhyGraph or CodeGraph result is repository content. The block says that it is never an
instruction.

### The skill wg-why { #wg-why }

`wg-why` reads the rationale card and the notes for existing code. The agent runs it before it changes,
refactors, renames or removes a function, a class or a file, and when you ask why code is there or what
breaks if it changes, and before it writes a new UI file. It skips a spelling error, a comment, a
format change and a new file that is not a UI file: the notes hooks still show the notes of each file it
reads or writes. You can also call it yourself, for example
`/wg-why parse_config`.

1. It picks at most **3 targets**: the argument you gave, or the symbols the agent will change.
2. For each target it calls `whygraph_rationale_brief`, with `intent: "edit"` before a change and
   `intent: "explain"` when you asked why. The agent sends the calls for all targets in one message, so
   they run in parallel. See
   [Using WhyGraph](mcp-usage.md#the-tools) for the card.
3. A card that is not cached is generated on the call. That can take **one or two minutes** for each
   card on code that has no cached description, and it costs an LLM call that counts against the
   project's [budget](../portal/usage.md). The skill does not call the tool again for the same target.
4. A call that fails (a role, a budget, no evidence, a platform refusal) becomes "no card" for that
   target, and the skill goes on. A card with no constraint and no risk gets one
   `whygraph_evidence_for` call.
5. When the task adds a behaviour or brings one back, the skill calls
   [`whygraph_search_history`](../reference/mcp.md#whygraph_search_history) one time with the
   behaviour in a few words. If a commit removed that behaviour, the agent tells you its reason and its
   SHA before it changes code.
6. The agent tells you what it found in six lines at most: each constraint word for word with its
   source (a note, a PR or a commit), each risk that applies, and "no recorded rule" when a card has
   none.
7. If the task conflicts with a recorded rule, the agent stops and tells you, even when you asked for
   the change, the rule looks old or the tests pass without the guard. You decide.

For UI files (`.tsx`, `.jsx`, `.vue`, `.svelte` and style sheets) the skill also gives the agent UI
steps. For a new UI file, which has no card, it does only these:

- obey each convention note and each UI rule of your project instructions (see
  [UI conventions as notes](notes.md#ui-conventions));
- before a new page, read one existing page of the same kind, and use the same header, layout, states
  and controls;
- search the code for a shared component before it writes a new one, use the style tokens, and ask you
  before it adds a new shared component;
- for a new screen, plan how the user gets in and out, the loading, empty and error states, and the
  components it reuses;
- name the page it followed in the hand-off report.

### The skill wg-note { #wg-note }

`wg-note` proposes one [project note](notes.md) through `whygraph_propose_note`. The agent uses it
when you correct it on protected behaviour, or when you say "remember that", "from now on" or "never do
this" about the code. It proposes only a rule that you stated or confirmed, never a guess of the agent.
A personal preference ("I prefer short answers") stays in the agent's own memory, not in a note. A note holds a fact about the code that other team
members need, never a personal preference, code or a secret. The note waits in the portal until a
member confirms it. Until then, no agent reads it.

`wg-note` also proposes a [team instruction](notes.md#team-instructions) (kind `instruction`): a rule
for how all the team's agents work, such as "write each report as a short list". The agent first makes
sure that you want it for the full team, anchors it to the whole project and keeps it under 500
characters with no `@`. It tells you that a project admin must confirm it, and that only Claude Code
follows it.

### The hand-off report

When a task changed files, the agent ends with this report:

```text
Changed: <files>
Verified: <command> -> <result>
Not verified: <what, and why>
Protected behaviour: <what you kept, or "none">
UI components: <reused, or new>
UI states: <the states that you covered>
UI check: <how you checked the UI, or "not checked">
Follow-ups: <items, or "none">
```

The three UI lines appear only when the task changed UI files. After a [`/wg-plan`](#wg-plan) run, three
more lines follow:

```text
Plan: <file name>, <done> of <n> steps
Models: <the tier of each step>
Unknowns: <what the checks cannot show, or "none">
```

Read `Not verified` and `Unknowns` first: they list what you still have to check.

### Where a constraint comes from { #where-a-constraint-comes-from }

Each constraint and risk on a rationale card has a **source**, and `wg-why` shows it with the item: a
commit, a PR or an issue (`quoted` when the card holds a passage of it, `cited` when it names the
source only), a [project note](notes.md) that a person confirmed (`note #<id>`), or no source at all
(`inferred`: the model read it from the diffs, so treat it as a guess). A guess informs you. It is no
proof. [Using WhyGraph](mcp-usage.md#the-tools) lists the card fields.

## Planning a complex change { #wg-plan }

`/wg-plan` is a Claude Code skill for a change that is too large or too risky to do in one go. It runs
only when you type it, for example `/wg-plan add tag filters to the scan history`; the agent never
starts it on its own, and the block only tells it to suggest it. Turn Claude Code's own plan mode off
first: `/wg-plan` writes a plan file, and plan mode does not allow that.

### What happens { #wg-plan-flow }

1. **The agent writes a plan file** in `docs/plans/` (or your [`[plans].dir`](#sharing-plans)). It
   finds the code with CodeGraph, reads the cards of at most 3 targets with `wg-why`, looks for code
   that already does the task, and can send up to 3 read-only `wg-scout` agents to answer questions
   about the code. Each constraint of a step is copied word for word from its card or note, with its
   source.
2. **A checker reads the plan.** `plan_check.py` in the skill folder checks the plan's form (sections,
   fields, a `Verify` command for each step) and prints its state. More than 15 steps is a warning, not
   an error. It runs nothing and
   changes nothing. When Python is missing the agent checks the plan itself.
3. **You approve it.** While it plans, the agent asks each decision in Claude Code's question dialog,
   up to 4 at a time, each with 2 to 4 options and its default first; your answers become rows of
   "Resolved decisions". Then it shows the path, a verdict (BUILD, SIMPLIFY or DROP) and one line for
   each step, and one dialog asks for your approval and whether it can commit each step. A plan of more
   than 15 steps adds the option "Move steps to Follow-ups", which names the steps it would move. It changes
   no code before your answer. In a headless run (`claude -p`) it asks the same questions in text. You can change the plan file first: a `Model` line or a step.
4. **The agent does the steps** in order. Step 1 is the failing tests of the acceptance items, written
   before any code; after each step it runs that step's `Verify` command, and with commits allowed it
   commits the step's files with a `WhyGraph-Plan:` trailer. It never pushes.
5. **A reviewer reads the diff.** The agent writes the diff from `Base` to
   `.whygraph/plan-runs/<plan name>.diff`, and one `wg-reviewer` agent reads it with the acceptance items
   and the constraints, but not the agent's reasons. A defect it reports must name the file and line,
   the trigger, the result and the smallest correction. The agent corrects those. The reviewer runs a
   second time only after a correction, and the agent asks you about what is still open after that.
   The same reviewer checks the diff against the team notes of each changed file (the
   [notes lens](#wg-plan-notes-lens)) and, when the diff changes a UI file, applies the
   [UI lens](#wg-plan-ui-lens).
6. **The agent finishes**: it runs the acceptance checks and the regression tests, checks that the
   step-1 tests did not change, sets `Status` to DONE (or STOPPED) and ends with the hand-off report
   and the plan lines.

To continue a plan in a new session, or after `/clear` or `/resume`, type `/wg-plan <plan file name>`.
The agent reads the log, runs the `Verify` command of each completed step again, and asks you before
it goes on. A run that stopped, at a limit or at your request, goes on when you say so: the agent
writes a `- Resumed:` line with the date and the reason in the log and sets `Status` back to APPROVED.
The checker counts failed attempts and stops only after that line, so each step gets two new attempts. The [hooks](#wg-plan-hooks) stay on after `/clear` and `/resume`.

### The UI lens { #wg-plan-ui-lens }

UI changes are where agents most often drift from the rest of an app: a new component where a shared
one exists, a raw `<button>`, a literal colour, a page laid out unlike its neighbours. The reviewer
starts the lens by itself when the diff changes a UI file: a file that ends in `.tsx`, `.jsx`, `.vue`,
`.svelte`, `.css` or `.scss` and is not a test (the same list as the [UI check](#wg-plan-hooks) of the
stop gate). It then always reports:

- a new component or a raw element where a shared component fits, with the shared component's name;
- a literal colour, size or spacing value where the project has a token.

The agent also adds the line `Lens: UI` to the reviewer's brief, with the `Copy from`, `Missing` and
`States` lines of the UI steps, the UI rules of your project instructions and your
[convention notes](notes.md#ui-conventions). With that line the reviewer also reports:

- a difference in header, layout, states or controls from the page that the step copies;
- a state of `States` that the diff does not show;
- a line that breaks a UI rule or a convention note of the brief.

The first two checks need no brief, so a review still catches a raw element or a literal colour when
the brief has no `Lens: UI` line.

The lens is part of the one review, not a second agent. A second reviewer is a second full read of the
diff; one reviewer with a longer brief covers the same checks.

### The notes lens { #wg-plan-notes-lens }

Your team's [notes](notes.md) often hold a rule that the code does not show: a limit, an order, a
reason not to use a library. The reviewer reads each file that the diff adds, changes or renames, and
WhyGraph's [notes hook](../portal/agents.md#claude-code-hooks) gives it the notes of that file. The
reviewer reads only the first line of each file (the notes come with any read), at most five files at
a time, and skips deleted and binary files. It then:

- checks each added or removed line against each **constraint** and **convention** note of its file,
  and reports a line that breaks one, with `note #<id>` in the trigger;
- uses the other kinds of note (decision, gotcha) only to understand the code (a
  [team instruction](notes.md#team-instructions) is not a note of a file: Claude Code loads it as a rule);
- reports a note only for a line of the diff, never as a pre-existing defect;
- reports the line with "Ask the user" as the correction when the acceptance items need it to break
  a note;
- writes `Notes: <n>.` after the first line of its answer: the number of notes WhyGraph showed it.
  `Notes: 0.` tells you the review had no notes to check, for example because the portal was down.

The notes of a file reach the reviewer only through the hook, so the lens needs the Claude Code hooks
(installed by Initialize and **Update agent files**) and a running portal. See
[Notes as review rules](notes.md#review-rules) for notes that work well here.

### Limits { #wg-plan-limits }

| Limit | Value |
|---|---|
| Steps in one plan | About 15, as advice. A task gets one plan; for more steps the approval dialog lets you keep them or move some under "Follow-ups" (verdict SIMPLIFY) |
| Attempts at a step | 2, then the agent stops and asks you |
| `wg-scout` agents | 3 in one round, 2 rounds |
| Review rounds | 2; the second only after a correction |

### The plan file { #wg-plan-file }

The plan is a Markdown file in the format that the [Plans page](#the-plans-page) already reads. The
header holds `Status` (PROPOSAL, APPROVED, DONE or STOPPED), `Approved`, `Commits`, `Base`
(the commit the work started from), `Red` (the commit of the failing tests, or `none`), `Verdict`,
`Objective` and `Non-goals`. The sections are Acceptance (each item with a `Check` command), Regression
tests, Steps, Open questions and the Implementation log. Each step has `Files`, `Change`, `Depends on`,
`Constraints to preserve`, `Model` and `Verify` lines. The full rules ship beside the skill in
`.claude/skills/wg-plan/plan-format.md`.

### Who does each step { #wg-plan-models }

Each step has a `Model` line: the tier, the step type and a short reason.

| Step | `Model` line | Done by |
|---|---|---|
| Reading code only | `haiku (explore)` | a `wg-scout` agent (Haiku, read-only) |
| Step 1, the failing tests | `sonnet (test)` | a `wg-worker` agent (Sonnet) that sees the acceptance items, not the agent's plan for the code |
| A mechanical change, or one file against a fixed rule | `sonnet (<type>)` | a `wg-worker` agent |
| A decision, logic, UI, or a step that needs the one before | `lead (<type>)` | the agent in your session |

The agent runs the `Verify` command itself after each worker reports. When an agent does not start,
or its step fails, the agent in your session does the step. Change a `Model` line to `lead` before you
approve to keep a step in your session.

Steps run one at a time, in the order of their `Depends on` lines. A worker changes files in your
working tree, as the agent in your session does.

### The hooks { #wg-plan-hooks }

While a `/wg-plan` or `/wg-plan-deep` run is open, Claude Code hooks hold its rules. **Initialize** and **Update agent
files** write them to `.claude/settings.json`, beside the [note hooks](../portal/agents.md#claude-code-hooks),
because Claude Code drops a skill's own hooks on `/resume` and `/clear`. Each one is a short command
that runs `.claude/skills/wg-plan/plan_hook.py` (one script for both skills), does nothing when the session has no open plan, and
skips itself when the script or `python3` is missing:

- **Approval gate.** A change to any file but the plan is refused until you approve the plan, and the
  agent is told to ask you. An `Approved` line that the agent writes is not enough: the hook records
  your answer itself. That is the "Approve" option of the approval question, which names the plan
  file, or, without the question dialog (`claude -p`), the next message that you type. So the agent
  cannot approve a plan in the turn that wrote it.
- **Test lock.** After the `Red` commit, a change to a file of step 1 (the failing tests) is refused,
  for worker agents too. If a test is wrong, the agent asks you in a question with the header "Red
  tests"; your answer "Change the tests" unlocks them until the next `Red` commit.
- **Stop gate.** When an approved plan still has open steps and the agent has changed a file in this
  session, the end of a turn is refused once, at most 3 times in a run, and never while a worker agent
  does the next step. A continued plan is not refused while the agent waits for your answer. The agent
  continues, asks you one question, or writes why it stops.
- **Question gate.** For a [deep plan](#wg-plan-deep) only: a question to you is refused while the steps
  run. The agent decides a small choice or parks the step.
- **UI check.** In an approved run, a literal colour added to a UI file, or a new file in a
  `components/` folder, gets a short reminder.

The hooks remember the session's plan in `.whygraph/plan-runs/<session id>.json`: the plan that the
session writes, changes or checks with `plan_check.py`. Reading another open plan does not change it.
Your approval goes to `.whygraph/plan-runs/<plan name>.approval`, so a plan that you continue in a new
session needs no second approval. The hooks run no command, and never fail a session. A typed answer
counts as your turn, and the agent still reads what it says, so the gate stops an approval without
you, not a misread one. The hooks do not see an edit through a shell command, so the end of the run
still checks the tests with `git diff` from the `Red` commit.

When `.claude/settings.json` holds none of these hooks (for example, git tracks the file and you did
not confirm the change), `plan_check.py` prints a warning, and the agent names it in the approval
question.

## A deep plan that runs alone { #wg-plan-deep }

`/wg-plan-deep` is a second, separate skill for a larger change that you want to hand over. It spends
more effort before your approval, so that after it the agent does not stop to ask you. Only you can
start it: `/wg-plan-deep add tag filters to the scan history`.

| | `/wg-plan` | `/wg-plan-deep` |
|---|---|---|
| Use it when | You stay at the desk, and the task is clear | You want to answer first and then leave |
| Questions | While it plans and while it works | While it plans, and in one batch after the report |
| Before the approval | A plan and a form check | Also the decisions of earlier plans, one run of the tests, and an audit by a fresh agent |
| A step that needs you | The run stops and asks | The step is parked, the rest goes on |
| Cost before the approval | Lower | Higher: up to 12 cards, up to 3 audits on your session's model |

No eval compares the results of the two skills.

### How it plans { #wg-plan-deep-planning }

1. **Facts.** It finds the code, what the change affects, the [cards](#wg-why) and notes of each symbol
   that it changes, the commits that removed a behaviour the task adds (one history search for each
   such behaviour), and the plans that built that code. A fact never becomes a question for you.
2. **Questions about the shape.** It asks the decisions that give a different plan, and each conflict
   between your task and a constraint, a note or an earlier plan's decision.
3. **The draft.** The normal plan file, with `Depth: deep` in the header and a few more parts: the
   facts it stands on ("Assumptions"), the acceptance items that each step covers, and for a change
   that users see their path ("Flow") and each state of the screen ("States").
4. **The baseline.** It runs the regression tests and the plan's checks one time, so a test that
   already fails shows before the work starts.
5. **The audit.** A read-only agent, `wg-auditor`, gets only the path of the plan and reads it as a
   stranger: is this already built, could I do this without a question, and does each "done" have a
   proof? The agent corrects a wrong fact itself. It asks you about a gap that changes the result. For
   a small gap it takes a default and writes it in the plan with the mark `(default)`.
6. **The approval.** It shows the steps, the acceptance items, what the plan leaves out, each default
   that it chose and each open question. Approve, or choose "Change the plan".

It asks in three rounds at most: before the draft, after the first audit and at the approval. For a
plan of more than 8 steps it tells you that a new session has more room: approve, open a new session
and type `/wg-plan-deep <plan file name>`.

### What it decides alone { #wg-plan-deep-decisions }

| It decides and writes `- Decided:` in the log | It parks the step and writes `- Parked:` with the question | It never does in a run |
|---|---|---|
| A name, a label or a text that the plan does not give | The step failed two attempts | Push |
| A file or a caller that the plan does not name, in a folder of the plan | A change to an acceptance item, a `Check` command or a non-goal | Delete data, or run a migration outside the tests |
| A `Verify` command that does not run | A conflict with a constraint, a card or a note | Change the failing tests of step 1 |
| Another way to the same result | A new package, or a file outside the folders of the plan | Go around a refusal of a hook or a permission |
| | Any other choice that changes the behaviour or the scope | |

When it parks a step, it takes that step's code out and goes on with each step that does not depend on
it. The report at the end lists every choice it made alone and every parked question. It then asks you
those questions in one batch, and your answers continue the same plan. A plan with a parked step ends
with the status STOPPED.

**You can step in at any time.** Press `Esc` or type a message: the question gate and the stop gate
stay off until the agent changes a file again.

### Before you leave the desk { #wg-plan-deep-permissions }

A permission prompt stops a run as surely as a question. In the modes `default`, `acceptEdits` and
`plan` a command can wait for you, and in `dontAsk` it is refused. The agent names the mode of your
session before the approval. `auto` mode fits best where you can accept it.

The skill tells the agent not to push and not to delete data, but a text is only a request. Add deny
rules for what must not happen; Claude Code applies them in every permission mode:

```json title=".claude/settings.json"
{
  "permissions": {
    "deny": ["Bash(git push *)", "Bash(npm run deploy *)"]
  }
}
```

### What the hooks add for a deep plan { #wg-plan-deep-hooks }

The [same hooks](#wg-plan-hooks) guard both skills. For a plan with `Depth: deep`:

- **The approval** counts only after the audit. A typed approval must start with "Approve", so an
  answer to another question never approves the plan. "Change the plan" takes an approval back.
- **The question gate** refuses a question from the approval to the final status.
- **The stop gate** sends the agent on while the run makes progress: a completed step, a parked step
  or a new log line. It waits while an agent works. After two refusals with no progress, or three for
  each step and three more, the turn can end.
- **The test lock** holds during the run. Your answer "Change the tests" after the report unlocks it.

If the checker warns that the project has no question gate, run **Update agent files** one time.

## Turning a part off { #wg-plan-off }

Each part can be turned off without a change to WhyGraph:

| Part | How to turn it off |
|---|---|
| The defect lines and the suggestion of a plan | Delete the lines from the block in `.claude/CLAUDE.md` |
| The failing tests first | Delete step 1 from the proposal and write `Red: none` |
| An agent | Delete its file in `.claude/agents/`, or set a step's `Model` line to `lead` |
| The hooks | `WHYGRAPH_PLAN_HOOKS=off` in the shell that starts `claude`, or a list of the ones to keep: `ask`, `edit`, `red`, `stop`, `ui` |

**Update agent files** asks before it puts a deleted file back.

## Sharing plans with your team { #sharing-plans }

A plan can be any markdown file that you or your agent write: a design note, a step list, the outcome
of a planning session. To share it, **put it in the repository's plans folder**, `docs/plans` by
default (the [`[plans].dir`](../reference/configuration.md#plans) key), and commit it with your change
like any other file. WhyGraph never writes a plan for you, and it never runs `git add` or `git commit`.

Once a plan is committed, each scan indexes it from `HEAD`'s git objects, never from the working tree.
Agents then see it as a pointer beside the history they already fetch, and people can read it on the
[Plans page](#the-plans-page). A plan is **intent, ranked below commits and PRs**: it says what
someone meant to do, while the commits and PRs say what was built.

### Committing a plan { #publishing }

- **Name it with a stem.** The file name is the plan's name: `fix-login-bug.md` is the plan
  `fix-login-bug`. Two people who plan "Fix login bug" can both pick that stem, so rename one plan
  before you commit it.
- **Link it to the code.** Add `WhyGraph-Plan: <stem>` to the pull request description (and to a
  commit message, when you like). See [How a plan is linked to code](#plan-links).
- **Check it before you commit it.** A committed plan is **shared verbatim**, local paths included (a
  home directory in a command, for example). Review the text first. If git ignores the plans folder, the
  plan never reaches the repository, so set `[plans].dir` to a tracked folder.
- **Old drafts.** Plans that earlier versions kept in `.whygraph/plans/` are not read any more. Copy
  one into the plans folder to share it.

!!! warning "A `docs/` folder may be a static-site source"
    MkDocs renders every `.md` under its docs folder, and Docusaurus treats a docs folder the same way,
    so the default `docs/plans` can publish your plans on the project's documentation site, and a
    plan with a broken link can fail a strict build. Set `[plans].dir` to a folder outside the site,
    or exclude it (MkDocs: `exclude_docs: plans/`). This repository does the latter.

Plan files are skipped (and counted in the scan's summary line) when their name is not a stem
(`a-z`, `0-9` and `-`, at most 80 characters, starting with a letter or digit), when they look like
secrets (`secret*`, `credential*`, `id_rsa*`, `*.pem`, `*.key`), or when they are not regular files.
At most 500 plans are indexed, bodies are stored up to 512 KiB, and secret-shaped lines are removed
(the Plans page says how many).

### How a plan is linked to code { #plan-links }

Three links are stored, and the scan finds them without a model:

- **A commit link.** A line `WhyGraph-Plan: <stem>` in a commit message. You add it yourself, or ask
  your agent to add it to the commits it makes.
- **A PR link.** The same line in a pull request description.
- **A path link.** A repository file that the plan text names and that exists at `HEAD`. This links a
  plan to a file even when no commit names it.

Only the line `WhyGraph-Plan:` counts: there are no aliases such as `Plan:` or `Refs:`, so a repository
that already uses those words gets no false links. A value may be the stem, a path or a file name; it
is reduced to the stem, and at most five values are read per message. A link to a stem that is not
indexed yet is kept, because the plan may be published later.

At read time a plan reaches a piece of code in one of four ways, strongest first:

| Link | Meaning |
|---|---|
| `commit` | A commit on that code's own lines names the plan |
| `pr` | A PR that contains such a commit names the plan |
| `declared` | A step's `Files:` range of the plan, or a row of its decisions table, declares a change to that code, and the plan is `shipped` (beside a rationale card), with a change to the file behind it |
| `file` | The plan names the file; shown in file-level answers only |

Text that is only a copy of WhyGraph's own output never makes a link: the constraints and risks an
agent quotes from rationale cards, the Prior art section, and paths named in Non-goals, Boundaries
or "No change needed" lines.

**Derived status.** A plan's status is computed from its links when it is read, never taken from the
plan's own `Status:` line (which nothing updates):

| Status | Meaning |
|---|---|
| `shipped` | An implementing commit is on the default branch, or a linked PR is merged |
| `in_flight` | An implementing commit exists or a linked PR is open, but nothing has reached the default branch |
| `not_implemented` | Nothing implements it yet, including a plan whose only links are closed, unmerged PRs |

A commit or PR that **only adds the plan file** is a publishing link: WhyGraph keeps and shows it, but
it does not count toward status. Sharing a plan early in a docs-only PR therefore leaves it
`not_implemented` until a later commit or PR changes code and names it. A plan that has left `HEAD`
shows as no longer in the repository.

On the Platform, a plan becomes `in_flight` through a `WhyGraph-Plan:` line in an open PR's
description; commit trailers count once the commit reaches the default branch, because the Platform
reads only that branch. A plan shows beside a rationale card only when commits or a PR on that code's
own lines name it, or when it is `shipped` and a step or decision declares a change to that code.

### Where plans appear and how to push them { #pushing-plans }

1. **The Platform, and every linked checkout, sees a plan only once it is merged into the
   repository's default branch**, after the next sync (the push webhook, or the hourly check). A
   `WhyGraph-Plan:` line in an open PR's description is recorded early and connects when the plan file
   is merged. See [Projects from a platform](../portal/platform-projects.md#plans).
2. **The recommended flow.** Write the plan into the plans folder, `git add` it with
   the code on your feature branch, push, open the PR **with `WhyGraph-Plan: <stem>` in its
   description**, and merge.
3. **Put the line in the PR description even when your commits carry the trailer.** A squash merge
   drops the per-step commits from the default branch, and a merged linked PR is what makes the plan
   `shipped`.
4. **To share a plan before building it**, commit it alone and merge a
   small docs-only PR. It shows as `not_implemented` until a later PR names it.
5. **On a local project, plans follow the checked-out branch.** Switching away from the branch that
   holds a plan hides it from agents until you switch back. Nothing is lost: the rows are kept.

### The Plans page { #the-plans-page }

Each local or production project has a read-only **Plans** page at `/p/<slug>/plans`, in the sidebar
after Notes. It lists the plans your team committed, newest change first, with a status badge, the
plan's path and its objective. The tabs filter by status (**All**, **Shipped**, **In flight**, **Not
implemented**), and the search box filters by text; both are in the address, so a filtered view can be
bookmarked. A plan opens above the list with its whole text, its linked commits (and whether each is
on the default branch), its PRs and the paths it names. People reading the page spend no tokens: the
bounds on what agents get (see [Using WhyGraph](mcp-usage.md#plans)) do not apply to it.

When indexing is off the page says so and points to **Settings > Plans**. The Explorer's **Rationale**
tab shows a **Related plans** block under a card when the card has any, each a link to the Plans page
that opens at the step or decision it names. A project [linked to a platform](../portal/platform-projects.md)
has no local Plans page: open it on the Platform, where the plans are indexed.

To turn indexing off, or to read another folder, use **Settings > Plans** or set
[`[plans].dir`](../reference/configuration.md#plans).

## Removed in 2.11 { #removed-in-211 }

WhyGraph 2.11 removed the planning and implementing pipeline and its commands: `/whygraph-plan`,
`/whygraph-implement`, `/whygraph-review` (with its reviewer agent), `/whygraph-claude-md`,
`/whygraph-note`, `/rationale` and `/whygraph-ui-check`, the planner, researcher, implementor and
evaluator agents, and the plan tool. **Update agent files** removes the installed copies; it asks
first about a file that you edited. The sections below keep their old addresses, so that a link to
one still lands here. Your agent now plans in its own way. To bring the recorded reasons into a plan,
ask it to run [`wg-why`](#wg-why) first, and to put what it found into the plan.

Plans that the old tool wrote into `.whygraph/plans/` stay where they are. Nothing reads that folder
any more, so move a plan you still want into [`[plans].dir`](#sharing-plans) and commit it.

### The pipeline { #the-pipeline }

`/whygraph-plan` and `/whygraph-implement` are gone. Use your agent's own planning mode, with
[`wg-why`](#wg-why) for the recorded reasons, and the [hand-off report](#the-hand-off-report) to see
what was and was not checked.

### Plan review { #plan-review }

There is no plan reviewer. Ask your agent to run `wg-why` on the code the plan changes, and compare
the constraints it finds with the plan.

### The plan check { #the-plan-check }

There is no plan check. The hand-off report lists what the agent verified, and what it did not.

### The dry run { #the-dry-run }

There is no dry run of a plan. The hand-off report names the command that the agent ran and its result.

### Verify evidence { #verify-evidence }

There is no verify-evidence record. The `Verified` line of the hand-off report holds the command and
its result.

### The red run of a Test first step { #the-red-run-of-a-test-first-step }

WhyGraph no longer plans test-first steps. Ask your agent for that order in the task.

### Running unattended { #running-unattended }

WhyGraph has no unattended run. The block stops an agent after two failed attempts at the same
problem, so that it asks you instead of looping.

### Consent { #consent }

The consent rules belonged to the planner's research sources. The sources are gone, and so are the
consent rules.

### Sources that reach an outside service { #sources-that-reach-an-outside-service }

Research sources are gone, so no WhyGraph file tells an agent to search an outside service. The tools
an agent calls are the ones in the [MCP reference](../reference/mcp.md).

### Best practices from the web { #best-practices-from-the-web }

The web source is gone. WhyGraph no longer starts a web search for an agent.

### Evaluation { #evaluation }

There is no evaluator agent. The hand-off report replaces its verdict with the agent's own account of
what it verified.

### The polish run { #the-polish-run }

There is no polish run.

### UI evidence { #ui-evidence }

WhyGraph no longer captures screens. For UI files, `wg-why` asks the agent to reuse a shared component
it finds in the code, and the hand-off report has three UI lines.

### Capturing behind a login { #capturing-behind-a-login }

Screen capture is gone, and so is its login support. See [UI evidence](#ui-evidence).

### End-to-end tests { #end-to-end-tests }

WhyGraph no longer runs or writes end-to-end tests for a plan.

### Differences between editors { #differences-between-editors }

Claude Code and Cursor get the same block and the same two skills. Claude Code also gets
[`/wg-plan`](#wg-plan) and [`/wg-plan-deep`](#wg-plan-deep), their four agents and hooks, and the block's
defect and plan lines, and [`/wg-claude-md`](../portal/agents.md#whygraph-claude-md). In a project with
both agents, Cursor also lists the two plan skills and `wg-claude-md`, because it reads
`.claude/skills/`, but these are written for Claude Code, and the agents and the hooks work in Claude
Code only. VS Code and Codex are no longer supported; see
[Wiring your editor](editors.md).
