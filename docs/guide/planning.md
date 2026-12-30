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
    It is gone. [Removed features](#removed-in-211) says what replaced each part. `/wg-plan` is not the
    old pipeline: it runs only when you type it, and it writes one plan for the task, of about 15 steps at most.

## Working with an agent { #working-with-an-agent }

When you [set up a project](../portal/projects.md#set-up) and pick Claude Code or Cursor, the portal
installs three kinds of file. The [Connecting agents](../portal/agents.md#what-gets-written) page lists
the paths.

- **The block.** About 90 lines that the agent reads in every session (about 70 for Cursor, which has
  the defect lines and the questions path (not the offer of two paths) but no plan or plan report lines): `.claude/CLAUDE.md` for
  Claude Code, `.cursor/rules/whygraph.mdc` (an always-on rule) for Cursor. With both agents set up,
  the Cursor app does not load `.claude/CLAUDE.md`, so Cursor keeps its full block and also gets the
  short note `.cursor/rules/whygraph-with-claude.mdc`.
- **The skill `wg-why`.** It reads the recorded reasons for code before the agent changes the code.
- **The skill `wg-note`.** It proposes a [project note](notes.md) after you correct the agent.
- **Claude Code only: the skills `wg-plan` and `wg-plan-deep`** and four small agents, `wg-scout`,
  `wg-worker`, `wg-reviewer` and, for the deep plan, `wg-auditor`. See
  [Planning a complex change](#wg-plan) and [A deep plan that runs alone](#wg-plan-deep).
- **Claude Code only: the skill `wg-claude-md`,** which writes or shortens the project's own
  `CLAUDE.md` when you type `/wg-claude-md`. See
  [Writing CLAUDE.md](../portal/agents.md#whygraph-claude-md).
- **Claude Code only, beta, off by default: the skill `wg-describe`** and its agent `wg-describer`,
  which write commit descriptions when you type `/wg-describe`. See
  [Describe commits with Claude Code](scanning.md#describe-with-claude-code).

### The block

The block tells the agent to:

- use **CodeGraph**, not grep, to find code, to call `codegraph_explore` one time at most for each question in the main session, and
  not to run the `codegraph` command itself. Only when the session start says that the index is
  behind `HEAD` does it check new code with grep;
- run `wg-why` before it changes existing code, and to use `Read` and `Edit` for source files, not
  `Bash`, so that the notes for a file reach the agent;
- keep **protected behaviour**: a constraint or a risk on a card, and a confirmed note. When the task
  conflicts with it, the agent stops and tells you;
- use `wg-note` after you correct it on protected behaviour;
- after you correct how it works, offer one time to propose a
  [team instruction](notes.md#team-instructions), and propose it only after your yes;
- before it corrects a defect, write four lines in the chat: the behaviour now, the correct
  behaviour, the behaviour that must not change, and the test that fails now; then write that test
  first when the project has tests;
- offer you two paths before the first change when the change needs a design decision that a
  person can dispute, touches 6 or more files, touches permissions, payments, data deletion or a
  migration that the task names, removes or renames a part of a public API, or needs more than one
  session: in Claude Code, a plan, which you start by typing `/wg-plan` or `/wg-plan-deep`, or a few
  questions about the disputed decisions (Cursor offers only the questions, which it asks with `AskQuestion`, or in the chat without it), after which it does the task without a plan and lists your answers in a
  `Decisions:` line of its report. It recommends the plan for the sensitive areas, a public API and
  work over several sessions (for the last one, the deep plan), and the questions for the rest. It asks in the question dialog when it
  can, asks about 3 decisions at most, waits for your answer, and offers the paths once for each task.
  It does not offer them for a defect with a known cause, or during a `/wg-plan` or `/wg-plan-deep`
  run. If you decline both paths, it uses its own defaults and names each one under `Follow-ups`;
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
3. A card that is not cached is generated. With `intent: "edit"` the call waits at most **10 seconds**:
   when the card is not ready, the answer is `generating` with the commits that touched the code, and
   the card is finished in the background (generating can take one or two minutes on code that has no
   cached description). With `intent: "explain"` or `"plan"` the call waits for the full card. Each
   generation costs an LLM call that counts against the project's [budget](../portal/usage.md). The skill
   does not call the tool again for the same target; it uses the commits and the notes, and, when a card has
   `changed_since`, also reads those commits. `/wg-plan-deep` reads its cards with `intent: "plan"`, so it waits for the full card.
4. A call that fails (a role, a budget, no evidence, a platform refusal) becomes "no card" for that
   target, and the skill goes on. When the `whygraph` tools are missing or do not answer, the agent
   says "WhyGraph did not answer", tells you, and goes on without cards. A card with no constraint and no risk gets one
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
this" about the code. You can also call it yourself, for example `/wg-note <what to remember>`.
It proposes only a rule that you stated or confirmed, never a guess of the agent.
A personal preference ("I prefer short answers") stays in the agent's own memory, not in a note. A note holds a fact about the code that other team
members need, never a personal preference, code or a secret. The note waits on the project's Notes page until
a member confirms it. Until then, no agent reads it.

The skill chooses the kind (`decision`, `constraint`, `gotcha`, `convention` or `instruction`) and one
anchor (a symbol, a file or lines, an area, or the whole project), calls `whygraph_propose_note` one
time, and tells you the note number. On a checkout [linked to a platform](../portal/platform-projects.md#notes) the note goes to the platform, the
review link is a platform URL, and a note about code that is not pushed yet is filed on a wider anchor.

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

Other lines appear when they apply:

- `Decisions:` lists your answers after the two-path questions, and, after a
  [deep plan](#wg-plan-deep), each `- Decided:` line of the log.
- `Parked:` lists each parked step of a deep plan with its question.
- `Review: not run` means the `wg-reviewer` agent did not start, so no one read the diff.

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

1. **The agent writes a plan file** in `docs/plans/` (or your [`[plans].dir`](plans.md#sharing-plans)). It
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
   than 15 steps adds the option "Move steps to Follow-ups", which names the steps it would move. With
   "Change the plan" the agent makes your change, checks the plan again and asks again. A decision that
   you leave without an answer stays under "Open questions" with the agent's default. It changes
   no code before your answer. In a headless run (`claude -p`) it asks the same questions in text. You can change the plan file first: a `Model` line or a step.
4. **The agent does the steps** in order. Step 1 is the failing tests of the acceptance items, written
   before any code; after each step it runs that step's `Verify` command, and with commits allowed it
   commits the step's files with a `WhyGraph-Plan:` trailer. It never pushes.
5. **A reviewer reads the diff.** The agent writes the diff from `Base` to
   `.whygraph/plan-runs/<plan name>.diff`, and one `wg-reviewer` agent reads it with the acceptance items
   and the constraints, but not the agent's reasons. A defect it reports must name the file and line,
   the trigger, the result and the smallest correction. The agent corrects those, and commits the corrections when `Commits` is yes. The reviewer runs a
   second time only after a correction, and the agent asks you about what is still open after that.
   The same reviewer checks the diff against the team notes of each changed file (the
   [notes lens](#wg-plan-notes-lens)) and, when the diff changes a UI file, applies the
   [UI lens](#wg-plan-ui-lens).
6. **The agent finishes**: it runs the acceptance checks and the regression tests, checks that the
   step-1 tests did not change, sets `Status` to DONE (or STOPPED) and ends with the hand-off report
   and the plan lines.

To continue a plan in a new session, or after `/clear` or `/resume`, type `/wg-plan <plan file name>`.
The agent reads the log, shows you the `Verify` and `Check` commands, and asks you before it runs any
command. After your answer it runs the `Verify` command of each completed step again and goes on. A run that stopped, at a limit or at your request, goes on when you say so: the agent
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
  [team instruction](notes.md#team-instructions) is not a note of a file: the agent loads it as a rule);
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
| Attempts at a step | 2, then `plan_check.py` prints `STOP` and the agent stops and asks you |
| `wg-scout` agents | 3 in one round, 2 rounds |
| Lines of a deep plan above its log | About 250, as advice |
| Review rounds | 2; the second only after a correction |

### The plan file { #wg-plan-file }

The plan is a Markdown file in the format that the [Plans page](plans.md#the-plans-page) already reads. The
full rules ship beside the skill in `.claude/skills/wg-plan/plan-format.md`, and `plan_check.py`
checks them.

| Part | Fields | Notes |
|---|---|---|
| Header | `Status` (PROPOSAL, APPROVED, DONE or STOPPED), `Verdict` (BUILD, SIMPLIFY or DROP), `Objective`, `Non-goals` | Required |
| Header, after approval | `Approved`, `Commits` (yes or no), `Base` (the commit the work started from) | Required once the plan is APPROVED or DONE |
| Header, other | `Red` (the commit of the failing tests, or `none`); `Depth: deep`; `Audit` (a date or `lead`) | `Depth` and `Audit` belong to a [deep plan](#wg-plan-deep); it must have `Audit` once approved |
| Sections | Acceptance (each item with a `Check` command), Steps, Open questions, Implementation log | Required |
| Sections, other | Terms (each name in backticks, "means", the meaning), Regression tests, Not verified, Resolved decisions (a rejected option is a row, with the reason) | Optional |
| Sections of a deep plan | Assumptions, Baseline | Required for `Depth: deep` |
| Each step | `Files`, `Change`, `Model`, `Verify` | Required |
| Each step, other | `Depends on`, `Constraints to preserve`; for a UI step `Copy from`, `Missing`, `States`; for a deep plan `Covers` (the acceptance items that the step proves) | `Covers` is required in a deep plan, and each item must be covered |
| The mark `(new)` | After a path in `Files` | Marks a file that does not exist yet. While the plan is a PROPOSAL, the checker warns about a path that is not in the project and has no mark |

A plan has 15 steps as advice. A deep plan has 250 lines above its log as advice. The checker warns
above either number; it never refuses the plan.

### Who does each step { #wg-plan-models }

Each step has a `Model` line: the tier, the step type and a short reason.

| Step | `Model` line | Done by |
|---|---|---|
| Reading code only | `haiku (explore)` | a `wg-scout` agent (Haiku, read-only) |
| Step 1, the failing tests | `sonnet (test)` | a `wg-worker` agent (Sonnet) that sees the acceptance items, not the agent's plan for the code |
| A mechanical change, or one file against a fixed rule | `sonnet (<type>)` | a `wg-worker` agent |
| A decision, logic, UI, or a step that needs the one before | `lead (<type>)` | the agent in your session |

`wg-reviewer` and `wg-auditor` have no `model` line in their files, so they run on your session's
model. `wg-scout` is Haiku and `wg-worker` is Sonnet.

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
skips itself when the script or `python3` is missing. Without `python3` no hook guards the plan, and
the agent tells you so in the approval question:

- **Approval gate.** A change to any file but the plan is refused until you approve the plan (the
  result files of [`/wg-describe`](scanning.md#describe-with-claude-code) under `.whygraph/describe/`
  are let through), and the
  agent is told to ask you. An `Approved` line that the agent writes is not enough: the hook records
  your answer itself. There are two routes: the "Approve" option of the approval question, which
  names the plan file, or, without the question dialog (`claude -p`), a message that you type. So the
  agent cannot approve a plan in the turn that wrote it. In a plan without `Depth`, a message
  approves when one of its sentences starts with a yes ("Approve", "yes", "OK", "go ahead") and is not
  a question. When the message also has a refusal ("No. Yes to commits."), only "approve" counts.
  Text that Claude Code marks as pasted and closed code fences do not count. Until the plan is marked APPROVED, the latest
  message decides: a later message without a yes takes the approval back, and so does any other
  answer to the approval question, such as "Change the plan" or "Move steps to Follow-ups". Two limits stay. "Yes, but change step 3" approves;
  the agent is told to change the plan and ask again. A yes in another language does not approve, so
  the agent asks again.
- **Test lock.** After the `Red` commit, a change to a file of step 1 (the failing tests) is refused,
  for worker agents too. If a test is wrong, the agent asks you in a question with the header "Red
  tests"; your answer "Change the tests" unlocks them until the next `Red` commit.
- **Stop gate.** When an approved plan still has open steps and the agent has changed a file in this
  session, the end of a turn is refused once, at most 3 times in a run. It waits while a worker agent
  runs (an older Claude Code does not name its background agents; then it waits while the `Model` line
  of the next step names an agent). It does not block after a step failed two times: the agent asks
  you. A continued plan is not refused while the agent waits for your answer. The agent
  continues, asks you one question, or writes why it stops.
- **Question gate.** For a [deep plan](#wg-plan-deep) only: a question to you is refused while the steps
  run. The agent decides a small choice or parks the step.
- **UI check.** In an approved run, a literal colour added to a UI file, or a new file in a
  `components/` folder, gets a short reminder.

The hooks remember the session's plan in `.whygraph/plan-runs/<session id>.json`: the plan that the
session writes, changes or checks with `plan_check.py`. Reading another open plan does not change it.
Your approval goes to `.whygraph/plan-runs/<plan name>.approval`, so a plan that you continue in a new
session needs no second approval. The hooks run no command, and never fail a session. A typed
yes counts as your turn, and the agent still reads what it says, so the gate stops an approval without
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
   proof? It names what it could not check, such as a CodeGraph call that failed twice. The agent corrects a wrong fact itself. It asks you about a gap that changes the result. For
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
| | A test of step 1 that is wrong (it parks the step that needs the test, not step 1) | Skip a failing test, or remove an assertion |
| | A behaviour for the user that the plan does not describe | |
| | A project instruction or a skill that tells the agent to stop or to ask | |
| | A hook or a permission that refuses an action the step needs | |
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
| The defect lines and the two paths | Delete the lines from the block in `.claude/CLAUDE.md` |
| The failing tests first | Delete step 1 from the proposal and write `Red: none` |
| An agent | Delete its file in `.claude/agents/`, or set a step's `Model` line to `lead` |
| The hooks | `WHYGRAPH_PLAN_HOOKS=off` in the shell that starts `claude`, or a list of the ones to keep (see the table below) |

`WHYGRAPH_PLAN_HOOKS` is read by `plan_hook.py`. Unset or empty, every gate is on. A comma list keeps
only the gates it names:

| Value | Gate it keeps |
|---|---|
| `edit` | The [approval gate](#wg-plan-hooks) |
| `red` | The test lock after the `Red` commit |
| `stop` | The stop gate |
| `ask` | The question gate of a deep plan |
| `ui` | The UI reminder |

The typed approval runs with every value except `off`. The approval gate and the test lock share the edit hook, so it stays installed when either `edit` or `red` is in the list.

**Update agent files** asks before it puts a deleted file back.

## Sharing plans with your team { #sharing-plans }

Commit a plan file to the repository's plans folder and WhyGraph indexes it from `HEAD`, so agents see it beside the history and people read it on the Plans page.
[Sharing plans](plans.md) covers committing a plan, how it is linked to code, where it appears and the Plans page.

<a id="publishing"></a><a id="plan-links"></a><a id="pushing-plans"></a><a id="the-plans-page"></a>

## Removed features { #removed-in-211 }

WhyGraph 2.11 replaced the planning and implementing pipeline with the block, two skills and, for Claude Code, [`/wg-plan`](#wg-plan) and [`/wg-plan-deep`](#wg-plan-deep). **Update agent files** removes the installed copies of the old files and asks first about one that you edited. Plans that the old tool wrote into `.whygraph/plans/` stay where they are and nothing reads that folder; move a plan you still want into [`[plans].dir`](plans.md#sharing-plans) and commit it. Each row keeps the address of its old section.

| What | Removed in | Use instead |
|---|---|---|
| <a id="the-pipeline"></a>The commands `/whygraph-plan`, `/whygraph-implement`, `/whygraph-review`, `/whygraph-claude-md`, `/whygraph-note`, `/rationale` and `/whygraph-ui-check`, the planner, researcher, implementor and evaluator agents, and the plan tool | 2.11 | [`/wg-plan`](#wg-plan) for a plan, [`wg-why`](#wg-why) for the recorded reasons, [`/wg-claude-md`](../portal/agents.md#whygraph-claude-md) for `CLAUDE.md`, and the [hand-off report](#the-hand-off-report) for what was and was not checked |
| <a id="plan-review"></a>The plan reviewer | 2.11 | The read-only `wg-auditor` agent of [`/wg-plan-deep`](#wg-plan-deep-planning) audits a deep plan before you approve it, and one `wg-reviewer` reads the diff of a `/wg-plan` run ([What happens](#wg-plan-flow)) |
| <a id="the-plan-check"></a>The plan check | 2.11 | `/wg-plan` runs `plan_check.py`, which checks the plan's form ([What happens](#wg-plan-flow)) |
| <a id="the-dry-run"></a>The dry run of a plan | 2.11 | Nothing; the hand-off report names the command that the agent ran and its result |
| <a id="verify-evidence"></a>The verify-evidence record | 2.11 | Nothing; the `Verified` line of the hand-off report holds the command and its result, and each `/wg-plan` step has a `Verify` command ([What happens](#wg-plan-flow)) |
| <a id="the-red-run-of-a-test-first-step"></a>The red run of a Test first step | 2.11 | `/wg-plan` step 1 writes the failing tests before any code ([What happens](#wg-plan-flow)) |
| <a id="running-unattended"></a>The unattended run | 2.11 | [`/wg-plan-deep`](#wg-plan-deep) plans with you first and then does the steps without a question |
| <a id="consent"></a>The consent rules of the planner's research sources | 2.11 | Nothing; the sources are gone, and so are the consent rules |
| <a id="sources-that-reach-an-outside-service"></a>Research sources that reach an outside service | 2.11 | Nothing; no WhyGraph file tells an agent to search an outside service, and the tools an agent calls are the ones in the [MCP reference](../reference/mcp.md) |
| <a id="best-practices-from-the-web"></a>Best practices from the web | 2.11 | Nothing; WhyGraph does not start a web search for an agent |
| <a id="evaluation"></a>The evaluator agent | 2.11 | The hand-off report holds the agent's own account of what it verified, and the `wg-reviewer` agent reads the diff of a `/wg-plan` run |
| <a id="the-polish-run"></a>The polish run | 2.11 | Nothing |
| <a id="ui-evidence"></a>UI evidence (screen capture) | 2.11 | Nothing captures screens. For UI files, `wg-why` asks the agent to reuse a shared component it finds in the code, the hand-off report has three UI lines, and the [UI lens](#wg-plan-ui-lens) of `/wg-plan` checks the diff |
| <a id="capturing-behind-a-login"></a>Screen capture behind a login | 2.11 | Nothing; screen capture is gone, and so is its login support |
| <a id="end-to-end-tests"></a>End-to-end tests for a plan | 2.11 | Nothing; WhyGraph does not run or write end-to-end tests for a plan, but the `Verify` command of a `/wg-plan` step can run yours |
| <a id="differences-between-editors"></a>Differences between editors, and VS Code and Codex | 2.11 | Claude Code and Cursor get the same two skills, the block's defect lines and the offer of team instructions. Claude Code also gets `/wg-plan`, `/wg-plan-deep`, their four agents and hooks, the plan lines of the block, and [`/wg-claude-md`](../portal/agents.md#whygraph-claude-md). Cursor offers only the questions path, with `AskQuestion`, or in the chat without it. In a project with both agents, Cursor keeps its full block, gets a short note (`.cursor/rules/whygraph-with-claude.mdc`) and four read-only shadows of the `wg-*` agents (`.cursor/agents/`) that stop it from starting them; the plan skills and the hooks work in Claude Code only. VS Code and Codex are not supported; see [Wiring your editor](editors.md) |
