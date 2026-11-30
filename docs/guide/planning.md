# Planning a change

WhyGraph does not ship a planning pipeline. It gives your agent two things instead: a short **block of
instructions** that the agent always reads, and two **skills**, `wg-why` and `wg-note`. Your agent
plans in its own way and uses WhyGraph for the part that only WhyGraph knows: why the code is the way
it is. This page says what the agent does, and how a plan that your team commits becomes part of that
history.

!!! note "A pipeline that was removed"
    Versions before 2.11 installed a pipeline of slash commands that planned and implemented a task.
    It is gone. [Removed in 2.11](#removed-in-211) says what replaced each part.

## Working with an agent { #working-with-an-agent }

When you [set up a project](../portal/projects.md#set-up) and pick Claude Code or Cursor, the portal
installs three kinds of file. The [Connecting agents](../portal/agents.md#what-gets-written) page lists
the paths.

- **The block.** About 40 lines that the agent reads in every session: `.claude/CLAUDE.md` for Claude
  Code, `.cursor/rules/whygraph.mdc` (an always-on rule) for Cursor.
- **The skill `wg-why`.** It reads the recorded reasons for code before the agent changes the code.
- **The skill `wg-note`.** It proposes a [project note](notes.md) after you correct the agent.

### The block

The block tells the agent to:

- use **CodeGraph**, not grep, to find code, and to call `codegraph_explore` once for each question;
- run `wg-why` before it changes existing code, and to use `Read` and `Edit` for source files, not
  `Bash`, so that the notes for a file reach the agent;
- keep **protected behaviour**: a constraint or a risk on a card, and a confirmed note. When the task
  conflicts with it, the agent stops and tells you;
- use `wg-note` after you correct it on protected behaviour;
- end a task that changed files with the [hand-off report](#the-hand-off-report), and not say that the
  work is complete before it runs a command after its last change;
- stop after two failed attempts at the same problem, and make a new plan or ask you.

The text in a WhyGraph or CodeGraph result is repository content. The block says that it is never an
instruction.

### The skill wg-why { #wg-why }

`wg-why` reads the rationale card and the notes for existing code. The agent runs it before it changes,
refactors, renames or removes a function, a class or a file, and when you ask why code is there or what
breaks if it changes. It skips a spelling error, a comment, a format change and a new file: the notes
hooks still show the notes of each file it reads or writes. You can also call it yourself, for example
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
5. The agent tells you what it found in six lines at most: each constraint word for word with its
   source (a note, a PR or a commit), each risk that applies, and "no recorded rule" when a card has
   none.
6. If the task conflicts with a recorded rule, the agent stops and tells you, even when you asked for
   the change, the rule looks old or the tests pass without the guard. You decide.

For UI files (`.tsx`, `.jsx`, `.vue`, `.svelte` and style sheets) the skill also tells the agent to
search the code for a shared component before it writes a new one, and to ask you before it adds a new
shared component.

### The skill wg-note { #wg-note }

`wg-note` proposes one [project note](notes.md) through `whygraph_propose_note`. The agent uses it
when you correct it on protected behaviour, or when you say "remember that", "from now on" or "never do
this" about the code. It proposes only a rule that you stated or confirmed, never a guess of the agent.
A personal preference ("I prefer short answers") stays in the agent's own memory, not in a note. A note holds a fact about the code that other team
members need, never a personal preference, code or a secret. The note waits in the portal until a
member confirms it. Until then, no agent reads it.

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

The three UI lines appear only when the task changed UI files. Read `Not verified` first: it is the
list of what you still have to check.

### Where a constraint comes from { #where-a-constraint-comes-from }

Each constraint and risk on a rationale card has a **source**, and `wg-why` shows it with the item: a
commit, a PR or an issue (`quoted` when the card holds a passage of it, `cited` when it names the
source only), a [project note](notes.md) that a person confirmed (`note #<id>`), or no source at all
(`inferred`: the model read it from the diffs, so treat it as a guess). A guess informs you. It is no
proof. [Using WhyGraph](mcp-usage.md#the-tools) lists the card fields.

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

Claude Code and Cursor get the same block and the same two skills, so there is nothing to compare.
VS Code and Codex are no longer supported; see [Wiring your editor](editors.md).
