# Unreleased

Claude Code gets `/wg-plan` and `/wg-plan-deep` for complex changes, `/wg-claude-md` for a short project `CLAUDE.md` and **team instructions** that every member's Claude Code follows, **Suggest notes** drafts a project's first notes from its history, Chat ranks its history search and can also search by meaning, the UI inventory is removed, and the hook helpers close a letter-case gap.

!!! note "Not released yet"
    This page describes what is on `main` and will become the next release's notes.

## Changes

- **Team instructions (Claude Code).** A new note kind, `instruction`: a rule that Claude Code
  follows, like a line in `CLAUDE.md`, in every session of every member of the project. Any contributor
  proposes one (the Notes page has **Propose a team instruction**, and the agent offers one after you
  correct how it works); only a project admin confirms it. The portal writes the confirmed set into
  `.claude/rules/whygraph-instructions.md`, keeps it out of git through `info/exclude`, and never
  changes a file it did not write or one git tracks. The project's Overview shows the set and the
  file's state, and the next session start names what changed. Linked checkouts start to follow the
  platform's instructions **with no step**. Run **Update agent files** once before Claude Code offers or
  proposes one. See [Team instructions](../guide/notes.md#team-instructions).
- **`/wg-claude-md` (Claude Code).** Writes a short project `CLAUDE.md` when there is none, and shortens
  the one you have: it keeps what the code cannot show, moves a rule about some folders into a path
  rule file under `.claude/rules/`, and accounts for every rule of the old file in a ledger that you
  see before anything is written. Only when you type it. See
  [Writing CLAUDE.md](../portal/agents.md#whygraph-claude-md).
- **Chat ranks its history search.** `find_changes`, the tool that finds a commit from a description
  of behaviour, now returns the best matches first and no longer needs every word to be in one
  commit: commits that hold every word come first, then commits that hold some of them, marked
  `match: some`. A word matches its other forms, a path or an area narrows the search before the
  ranking, and the rows that do not fit a result are named so the assistant can fetch them. Before,
  a question in words that no commit held returned nothing. Every project gets this with its next
  portal start; it needs no key and costs nothing. See
  [Searching the history](../guide/chat.md#searching-the-history).
- **Semantic search, by choice.** A new **Search** section in Settings offers two modes for that
  search: **Keyword (BM25)**, the default for every project, and **Semantic (RAG)**, which also finds
  commits worded differently from the question. Semantic mode needs an embedding provider (OpenAI,
  OpenRouter or Ollama) and a model. It builds a vector index of the default branch in the
  background and keeps it current after each scan; until the index exists, and whenever the provider
  fails, the search answers by keyword and says why. Organization owners set the default, project
  admins set it for a project, and a repository's `whygraph.toml` cannot switch it on. Semantic mode
  sends each commit's subject, linked pull request titles, description and message, and the words of
  each search, to the embedding provider; keyword search sends nothing. The calls appear on Usage &
  cost as **Search embeddings** and count against the budgets. Semantic mode helps most on questions
  worded differently from the commit text; keyword mode stays exact for identifiers, file names and
  issue numbers. Nothing changes for a project until an admin switches the mode. See
  [Search modes](../guide/chat.md#search-modes), [`[search]`](../reference/configuration.md#search)
  and [Security model](../portal/security.md#semantic-search).
- **The notes search takes several words.** The search box of the Notes page and Chat's `find_notes`
  find the notes that hold every word, in any order. A phrase in double quotes is still found as
  written.
- **Suggest notes.** A new card on the Notes page proposes up to ten notes from what your team already
  wrote: review comments, pull request descriptions, reverts, fixes and rule documents. Each proposal
  shows the exact words it comes from, with a link, and waits for a person to confirm it. Project admins
  start it; it makes at most two calls to the `[analyze]` model and shows the estimated cost first.
  The next GitHub scan reads every pull request of the project again, once, to store who may be trusted
  as a source, so it takes longer than usual; suggestions use pull request texts after it. We tested the
  feature on review threads only; the guide names the sources that we could not measure. See
  [Suggested notes](../guide/notes.md#suggested-notes).
- **`/wg-plan` for a complex change (Claude Code).** Type `/wg-plan` with a task, and the agent writes
  one plan file (about 15 steps at most, as advice), checks it with a small script, and waits for your approval before it
  changes code. Step 1 is the failing tests; each step has a `Verify` command; with your consent each
  step is one commit. Small agents do the reading (`wg-scout`, Haiku), the tests and the mechanical
  steps (`wg-worker`, Sonnet) and the review (`wg-reviewer`, which reads the diff from a file).
  The agent asks each decision, and for your approval, in Claude Code's question dialog, with its
  default first. Hooks in `.claude/settings.json`, silent while no plan is open, refuse a change
  before you approve (from your answer, never from a line that the agent writes), a change to the
  failing tests of step 1 after their commit, and an early end of a turn; they survive `/resume`. A stopped run goes on when you say so, with a `- Resumed:` line in its log. Every part can be
  turned off; see
  [Planning a complex change](../guide/planning.md#wg-plan). Run **Update agent files** once in each
  project.
- **`/wg-plan-deep` for a change that you want to hand over (Claude Code).** A second, separate skill,
  which only you can start. It asks its questions first, runs the tests one time, and has a fresh
  read-only agent (`wg-auditor`) check the plan before your approval. Then it does the steps without a
  question: it decides small choices and logs them, parks a step that needs you and goes on with the
  rest. The report lists both, and the parked questions come after it. A run costs more than
  `/wg-plan` before the approval, and no eval compares the two. See
  [A deep plan that runs alone](../guide/planning.md#wg-plan-deep). Run **Update agent files** once in
  each project: it adds a fifth plan hook.
- **Defect lines and two paths for a large change in the block (Claude Code).** Before the agent corrects a
  defect it writes the behaviour now, the correct behaviour, what must not change and the failing test,
  and writes that test first. For a change that needs a disputed decision, 6 or more files, a sensitive
  area, a break of a public API or more than one session, it offers a plan (`/wg-plan` or `/wg-plan-deep`) or a few questions about
  the disputed decisions, once, and waits for your answer. With the questions it does the task without
  a plan, at about a third of the cost of a plan run in our evals.
- **UI steps for a new UI file.** `wg-why` now also runs before the agent writes a new UI file, which
  has no card. It tells the agent to obey your convention notes, read one existing page of the same
  kind and match its header, layout, states and controls, reuse shared components and tokens, and
  name the page it followed. See [UI conventions as notes](../guide/notes.md#ui-conventions).
- **A UI lens in `/wg-plan` reviews (Claude Code).** When the diff of a plan run changes a UI file, the
  reviewer adds UI checks: a duplicate component, a raw element, a literal value, a page that differs
  from the one it copies, a missing state. The reviewer starts the first checks itself from the files
  of the diff, so they also run when the brief has no `Lens: UI` line. See
  [The UI lens](../guide/planning.md#wg-plan-ui-lens).
- **A notes lens in `/wg-plan` reviews (Claude Code).** The reviewer reads each changed file, gets its
  team notes and reports a line of the diff that breaks a constraint or a convention note, with the
  note number. Its answer counts the notes it saw (`Notes: <n>.`). See
  [The notes lens](../guide/planning.md#wg-plan-notes-lens) and
  [Notes as review rules](../guide/notes.md#review-rules).
- **The plans folder at session start.** When `[plans].dir` is not `docs/plans`, the session-start hook
  names it, so that `/wg-plan` writes there.
- **`.claude/worktrees/` in `.gitignore`.** Initialize and **Update agent files** add it.
- **Better `wg-why` and `wg-note` skills.** `wg-why` now sends the card calls for all targets in one
  message, so they run in parallel, and in Claude Code it can search for a shared UI component without
  a permission prompt. It no longer runs for a spelling error, a comment, a format change or a new
  file, and it holds to a recorded rule even when you ask for the change. `wg-note` reacts to "remember
  that", "from now on" and "never do this" about the code, proposes only a rule that you stated or
  confirmed, and leaves a personal preference to the agent's own memory. In a trigger test,
  the new texts fired as expected in all 9 judged cases, the old ones in 8. Run **Update agent files**
  once in each project.
- **No more UI inventory.** A scan no longer writes `.whygraph/ui-inventory.md`, and `wg-why` no longer
  reads it: its detection fit only a few project layouts, and no test showed that agents did better with
  it. The next scan deletes the old file, unless git tracks it. For UI files, `wg-why` now tells the
  agent to search the code for a shared component before it writes a new one. Run **Update agent
  files** once in each project. See [The UI inventory](../portal/agents.md#ui-inventory).

## Fixes

- **A tracked `portal.env` in another letter case.** The git hook helper and the agent hook helper
  ignore `.whygraph/portal.env` when git tracks it. On a case-insensitive file system, such as the
  macOS default, a committed `.WhyGraph/portal.env` is the same file, but the check did not see it. The
  check now ignores letter case. **Update agent files** writes the new helpers.
