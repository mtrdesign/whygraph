# Sharing plans

A plan can be any markdown file that you or your agent write: a design note, a step list, the outcome
of a planning session. To share it, **put it in the repository's plans folder**, `docs/plans` by
default (the [`[plans].dir`](../reference/configuration.md#plans) key), and commit it with your change
like any other file. Sharing never writes or commits a plan for you: you commit it, or
[`/wg-plan`](planning.md#wg-plan) commits it with its steps when you agree to commits.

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
- **Old drafts.** Plans in `.whygraph/plans/` are not read. Copy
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
