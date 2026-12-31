# Project notes

A **note** is a short fact about your project that the code does not show: a decision, a constraint, a
gotcha or a convention. "We never call the billing API synchronously from `checkout`." "The importer
must not retry: the vendor bills per call." Rationale cards explain why code exists from its history;
notes hold what the team knows and never wrote down in a commit.

Notes are tied to an **anchor**, written by people (or proposed by agents), and shown to the Chat
assistant and to MCP agents when they look at the code the note is about.

!!! note "Agents propose, people confirm"
    The Chat assistant and MCP agents can suggest a note. An MCP agent **proposes** it; the Chat
    assistant only shows you a private draft, and your click makes the note. A proposal does nothing
    until a member confirms it, and no surface that feeds a model returns one. Only confirmed notes
    reach a model that way.

## What a note holds

| Part | What it is |
|---|---|
| **Body** | Plain text, at most 1,000 characters. Written by a member; every WhyGraph surface treats it as data about the project, never as an instruction to the assistant. |
| **Kind** | `decision`, `constraint`, `gotcha` or `convention`, `instruction` for a [team instruction](#team-instructions), or `purpose`, which only the [project purpose](#project-purpose) card makes. |
| **Anchor** | What it is about - see below. |
| **Refs** | Up to five commits or `#N` pull requests and issues that back the note. Each must exist in the project's history. |

### Anchors

A note has exactly one anchor:

| Anchor | Ties the note to | Notes it is shown with |
|---|---|---|
| **Symbol** | A function, class or method, by its qualified name | That symbol's rationale card and lookups |
| **Line range** | Lines of one file | Anything that overlaps those lines |
| **Path** | A file or a folder | Every symbol under it |
| **Area** | One of the project's configured [areas](../reference/configuration.md#areas) | Every file in the area |
| **Project** | The whole project | Every session: the assistant is told that project-wide notes exist and fetches them |

A symbol that is defined in several files cannot be an anchor by name; anchor the file or the lines
instead. The repository root and WhyGraph's own folders (`.git`, `.whygraph`, `.codegraph`,
`whygraph.toml`, `.env*`) cannot be anchors.

### Whether a note is still about the code

A symbol or line-range anchor remembers a fingerprint of the lines it was confirmed on. On every read
WhyGraph compares it with the code, and each note shows one of these states:

| State | Meaning |
|---|---|
| `current` | The anchored lines are unchanged since the note was confirmed (or marked still true). |
| `changed` | The lines changed. The note is still shown, with a warning that the code moved on. |
| `missing` | The symbol, file, path or area is gone. The note leaves the agent surfaces and stays in the Notes page. |
| `unknown` | The index is behind the code, or the note could not be checked (a symbol in several files, too many files in one call). Rescan to settle it. |

Project notes show `n/a`. Path and area notes show how many default-branch commits touched the anchor
since the note was confirmed (`99+` at most) instead of a fingerprint. Looking at a note never starts a
scan.

## Life of a note

```text
proposed --Confirm--> confirmed --Retire (outdated / wrong)--> retired
    \--Discard (rejected)--> retired        \--Confirm a revision--> retired (superseded)
```

1. **Propose.** A member adds a note in the UI, an MCP agent proposes one, or a member saves a
   [suggestion from Chat](chat.md#suggested-in-chat).
   Proposing the same text on the same anchor twice returns the existing note instead of a duplicate.
2. **Confirm.** A member reviews the proposal and confirms it, optionally editing the text or kind first
   (a note edited on confirmation says **edited on confirm**; the original text is kept for the audit
   record and is never shown to a model). Confirming checks the anchor against the code again, so a stale
   index refuses with "rescan, then confirm".
3. **Still true.** A confirmed note whose code changed can be marked **Still true**, which records the
   new fingerprint and returns it to `current`. For a **line-range** note whose lines changed, you choose
   the lines again; the old range is not carried over.
4. **Revise.** A confirmed note is never edited. To change it, propose a revision: a new proposal that
   names the note it replaces. Confirming the revision retires the old one as superseded.
5. **Retire.** A proposal is discarded (rejected). A confirmed note is retired as **outdated** (once
   true, no longer) or **wrong**. Retired notes stay in the Notes page under **Retired**.

### Who can do what

| Role | Can |
|---|---|
| Viewer | Read notes, including proposals. |
| Contributor, project admin, and the single local user | Add a note, confirm, mark still true, revise and retire. Only a project admin (or the single local user) confirms, reconfirms or retires a [team instruction](#team-instructions). |
| Project admin, and the single local user | Press **Suggest notes** ([Suggested notes](#suggested-notes)) and **Generate** the [project purpose](#project-purpose); both spend on a model: the purpose on the `[analyze]` model, Suggest notes on the one picked on the card (by default `[analyze]`). |

A note is visible to **everyone who can open the project**, proposals included. That is different from
Chat sessions and Chat's unsaved suggestions, which are private to their owner: do not put a secret in
a note, and do not ask the assistant to remember one.

### Notes that reach every session

A **wide** note - a `project` anchor, or a path or area anchor on a top-level folder of the repository or
something broader (`src`, `src/**`, `*`) - reaches nearly every session. So it needs a second pair of
eyes: the member who proposed it cannot confirm it or mark it still true, and nobody but a project
admin can change its text while confirming. Another contributor, or a project admin (on a local portal,
the single local user), can. A contributor who wants other text proposes a revision. A wide note you
proposed shows "Needs another member or an admin to confirm".

## Team instructions { #team-instructions }

A **team instruction** is a note that Claude Code follows, like a line in `CLAUDE.md`, in every
session of every member of the project. "Write your reports in Simplified Technical English." "Ask
before you add a dependency." All other notes are data about the code; an instruction is the one kind
that an agent obeys. Use it for how the team's agents work, not for a fact about the code.

| Step | Who |
|---|---|
| **Propose** | Any contributor: **Propose a team instruction** on the Notes page, a revision of a project-wide note, or an agent's `wg-note` skill after the user says yes. |
| **Confirm** | Only a project admin (on a local portal, the single local user). An admin may confirm their own proposal. A contributor's **Confirm** answers `403 note_needs_admin`; this is also true for a change of a note into an instruction, a revision that replaces one, a reconfirm and the retirement of a confirmed one. |
| **Reach the agents** | The portal writes the confirmed set into one rules file for each agent set up: `.claude/rules/whygraph-instructions.md` for Claude Code and `.cursor/rules/whygraph-instructions.mdc` for Cursor. Each agent loads its file by itself. See [Connecting agents](../portal/agents.md#team-instructions). |

**What wins.** The user's message in the chat comes first, then the project's `CLAUDE.md` files, then the
team instructions. The file says so to the agent.

**Text rules.** An instruction is one line on the `project` anchor (`project_wide`), at most 500
characters; all confirmed instructions of a project together hold at most 4,000, and there are at
most 100. A confirm past either limit answers `409 note_instructions_full` and changes nothing. The portal stores the text exactly as the
file holds it: every run of spaces and line breaks becomes one space. It refuses a text with a
character that does not print (including the zero-width and direction marks, and the joiner some
emoji are built from, so a composed emoji such as a family or a flag is refused), `@` (Claude Code reads
`@path` as a file import), a code fence, `<!--`, `</`, or a token-like secret.

**Which agents.** Claude Code and Cursor each follow their own file; VS Code and Codex are not
supported. Team instructions are on when either agent is set up. Instructions are never in a rationale card, the Chat assistant's `find_notes`, an MCP
note resource or the hook text: they reach an agent only through the rules file.

**Where you see them.** The Notes page lists them with the kind **Team instruction**; the project's
[Overview](../portal/projects.md#the-overview) shows the confirmed set, the characters used and the state of
each agent's file. The first session after a change gets one line that names the new or removed
instructions by number.

**Known limit with both agents.** The Cursor app and the Cursor command-line agent also run Claude Code's `SessionStart` hook when
both agents are set up, so the one-time notice can go to whichever agent starts first. The rules files stay
current for both, so the instructions still apply; only the notice can be missed by the other agent.

## UI conventions as notes { #ui-conventions }

WhyGraph cannot know your design system: which components are shared, which values are tokens, how
a page is laid out. Your team can say it once, as **convention** notes, and the agent gets them at the
moment it works on a UI file. A note on a folder reaches the agent when it reads, edits or writes any
file in that folder, through the [notes hooks](../portal/agents.md#claude-code-hooks), and the `wg-why`
skill tells the agent to obey each convention note before it writes UI code.

Good UI convention notes are short and name the thing to use:

| Anchor | Kind | Body |
|---|---|---|
| Path `web/src/pages` | convention | A page starts with `Toolbar` for its title and actions, and shows loading, empty and error with `LoadingNotice`, `EmptyNotice` and `ErrorNotice`. Copy `ProjectsPage.tsx`. |
| Path `web/src/components/ui` | convention | These are the only primitives. A dropdown is `Select`, an action is `Button`; never a raw `select` or `button` outside this folder. |
| Path `web/src` | convention | Colours, radius and spacing come from `styles/tokens.css`. No literal colour and no pixel value in a component. |
| Path `web/src/pages` | constraint | A destructive action asks first with `ConfirmAction`, never with the browser's `confirm()`. |

Some tips:

- **Name a page to copy.** "Copy `ProjectsPage.tsx`" does more than a list of rules: the agent reads
  the page and matches it.
- **Anchor to the folder where the work happens.** A note on `src/pages` reaches every page the agent
  opens; a note on the whole project reaches every session and needs a second member to confirm it
  (see [Notes that reach every session](#notes-that-reach-every-session)).
- **Add a check where you can.** A constraint such as "no raw `select`" can carry a
  [check](#a-check-on-a-constraint), `must not appear: "<select" in web/src/pages/**/*.tsx`, so the
  Notes page shows when the code breaks it.
- **Let the agent propose them.** When you correct the agent on a UI choice, it proposes a note with
  `wg-note`. Confirm it, and every later session gets it.

In a [`/wg-plan`](planning.md#wg-plan-ui-lens) or [`/wg-plan-deep`](planning.md#wg-plan-deep) run, the agent also puts your convention notes into the
reviewer's brief with the UI lens, and the reviewer reports each line that breaks one.

## Notes as review rules { #review-rules }

In a `/wg-plan` or `/wg-plan-deep` run, the `wg-reviewer` agent reads each changed file and gets its
notes, then reports each line of the diff that breaks a **constraint** or a **convention** note (the
[notes lens](planning.md#wg-plan-notes-lens)). A note that you write for the agent is then also a rule
for its review. To make that work:

- **Keep the body short and testable.** "A bulk delete takes at most 50 ids; more gives 400" is easy
  to check against a line. "Be careful with deletes" is not.
- **Use the right kind.** Only constraint and convention notes are review rules. A decision or a
  gotcha note explains the code, and the reviewer does not report against it.
- **Anchor to the file or the folder.** A file gets at most five notes, so a narrow anchor keeps the
  important one in. A note on the whole project reaches only the session start, never the reviewer.

## Project purpose { #project-purpose }

A **purpose** is a special note (kind `purpose`, anchored to the whole project) that says in four short
lines what the project is: **What it is**, **Who it is for**, **Main parts** and **Stack**, at most
600 characters in all. It is drafted by an analysis, not written by a person, and it follows the same
rules as any other note: it is a proposal until it is confirmed, and no model reads it before that.

- **How it is made.** A project admin presses **Generate** on the Overview's purpose card, or ticks the
  optional checkbox in the setup wizard (see [Projects](../portal/projects.md#the-first-scan-and-the-purpose)).
  One call to the project's `[analyze]` model reads the README, a few documents, the package manifests
  reduced to names, the top-level file and folder names, the configured area names and a few history
  counts. All of it is read from the git object store at `HEAD`, never from the working tree. The
  answer is checked and rebuilt into the four lines before it is stored. What is sent, and what is
  never read, is in [Security](../portal/security.md#project-purpose).
- **One proposed, one confirmed.** A project has at most one proposed and one confirmed purpose.
  Generating again replaces the proposal; if a purpose is already confirmed, the new one is a revision
  of it, and confirming the revision retires the old one. Retiring a confirmed purpose also discards a
  pending revision. The card shows the sources next to the text, and **Regenerate** stays disabled
  until the inputs have changed since the last run.
- **Who confirms.** The admin who generated a purpose may confirm it alone: the wide-note rule that a
  proposer cannot confirm their own note does not apply here, because the card shows the sources and the
  text together and confirming is an explicit click. A contributor can also confirm an admin's
  **unedited** proposal. Only a project admin can edit the text; an edit by anyone else needs another
  confirmer (`note_needs_second_confirmer`).
- **Agents cannot write one.** `whygraph_propose_note` and the Chat `propose_note` tool refuse the
  `purpose` kind and the `analysis` source.
- **Where it shows up.** Once confirmed, the purpose is a project-wide note: the Chat assistant
  reads it with `find_notes` (see [Chat](chat.md#team-notes)), and on a local portal it also reaches
  MCP agents and the Claude Code session hook. On a production portal it reaches Chat and the
  [agent endpoint](../portal/agent-endpoint.md), whose `find_notes` serves it too. A [linked project](../portal/platform-projects.md#notes) reads the platform's confirmed purpose through the Claude Code session hook.

## Suggested notes { #suggested-notes }

A new project starts with no notes, but its people have often written the rules down already: in a
review, in a pull request description, in the reason for a revert. **Suggest notes** finds those
sentences and proposes them as notes. It returns a rule only when a source **states** it, and shows you
the exact words.

- **How it runs.** A project admin presses **Suggest notes** on the Notes page. The portal collects
  the candidate texts with code, then makes at most two calls to a model: one that extracts the rules,
  and one that drops a rule an agent would already get from an instruction file (`CLAUDE.md`,
  `AGENTS.md`, rule files), a confirmed note or the code itself. The admin picks the provider and model
  on the card. Until they pick one, the card uses the project's `[analyze]` model, and it remembers the
  pick in this browser. The card shows an estimate of the cost first. Nothing runs on its own.
- **What it reads.**

    | Source | Which texts |
    |---|---|
    | Review threads | Comments of a reviewer on a merged pull request |
    | Replies to a review bot | What a person answered; the bot's own text is never a source |
    | Pull request comments | Conversation comments and review summaries of a merged pull request |
    | Pull request descriptions | Only the paragraphs with a word such as `must`, `never` or `because` |
    | Commits | Reverts that give a reason, and fixes with a long message |
    | Documents | `CONTRIBUTING.md`, decision records (ADRs), and guides under `docs/` |

    The words that mark a rule in a description or a document are English, so a project that writes in
    another language gets suggestions from the other sources only. Without GitHub data, only commits and
    documents are read.

- **Whose words count.** In a private repository, every person. In a public one, only its owners,
  members and collaborators. A bot never counts. WhyGraph learns this during a GitHub scan, so pull
  requests scanned by an earlier version take part after the next GitHub scan.
- **Which rules come first.** At most ten for each run, at most two for one folder and at most two
  for the whole project. The order favours parts of the code that change often, because a note there
  helps more future tasks, then rules that came from a correction, and rules that several sources repeat.
- **How to review.** A suggested note is an ordinary proposal with a **Suggested from history** badge,
  the quote and a link to the pull request or commit. Read the quote, then confirm, edit and confirm, or
  discard. No model reads the note before you confirm it, and none ever reads the quote.
- **A second run** reads only what no earlier run of the same model read, so it goes deeper into the
  history. Another model reads the sources again, but a suggestion that was already made, also a
  discarded one, never comes back. When nothing new is left, the card says so and makes no call.
  While ten suggestions wait for review, a new run is refused.

!!! warning "Not all sources are tested"
    We tried the feature on review threads, and reviewers' comments gave useful notes. Pull request
    descriptions, replies to a review bot, pull request comments, fix commits, reverts and documents had
    too few examples in that trial to judge. They go through the same checks; read their quotes with
    more care.

A [linked project](../portal/platform-projects.md#notes) cannot run it; use the platform project. What is
sent to the model, and what never is, is in [Security](../portal/security.md#suggested-notes).

## Where you work with notes

- **The Explorer.** Select a symbol: its **Notes** tab lists the notes that apply, proposals and
  missing ones included, so you can review in place, with an **Add note** form anchored to the symbol.
  See [The Explorer](playground.md#notes).
- **The Notes page.** The project's **Notes** item in the sidebar, with a badge for proposals waiting.
  Four filters: **Waiting for review** (agent proposals are marked with their source and, for a Chat
  proposal, a link to the session if it is yours), **Confirmed**, **Needs attention** (confirmed notes
  whose anchor `changed` or went `missing`) and **Retired**. Each note offers Confirm, Still true,
  Revise and Retire. The [project purpose](#project-purpose) and [Suggest notes](#suggested-notes)
  cards are on top. A link such as `/p/<slug>/notes?id=12` opens one note. The search box finds the
  notes whose text holds every word that you type, in any order; put a phrase in double quotes to find
  it as written.
- **The Overview.** A **Notes** card with the counts: waiting for review (and how many came from
  agents), and confirmed. See [The Overview](../portal/projects.md#notes-card).
- **Chat.** The assistant looks notes up with `find_notes` and cites them as `note #12`. With
  `propose_note` it suggests one as a private draft, and **Save for the team** creates and confirms
  it. See [Team notes in Chat](chat.md#team-notes).
- **Your editor.** An MCP agent sees confirmed notes in the `notes` of a rationale card, can read one at
  `whygraph://note/<id>`, and can propose with `whygraph_propose_note`; the `wg-note` skill
  wraps that. See [Using WhyGraph](mcp-usage.md#notes) and [Connecting agents](../portal/agents.md).

## A check on a constraint { #a-check-on-a-constraint }

A note of kind **Constraint** can carry one **check**: a text search that says whether the constraint
still holds in the code. It is optional, and you set it when you add the note or when you confirm it.

- **Must not appear** (`absent`): the text must be found nowhere in the files the glob names.
- **Must appear** (`present`): the text must be found in at least one of them.

The check has three parts: the kind, the text and a glob, for example `must not appear: "eval(" in
src/**/*.py`. The rules:

| Part | Rule |
|---|---|
| Text | 3 to 200 characters, on one line, with no `"`, backtick or backslash. Matched exactly, with case, as plain text (not a regular expression). |
| Glob | 1 to 200 characters of letters, digits, `.`, `_`, `-`, `/` and `*`. It is relative: no leading `/`, no `..` part, and at most two `**`. |

The portal refuses a check that breaks a rule with `note_check_invalid`. When you confirm a note,
the confirm form shows the proposal's check: keep it, change it, or choose **No check** to remove it
(through the API, leaving `check` out keeps it and `null` removes it). A check counts only on a
**confirmed** note: a proposal's check does nothing until a person confirms it.

### Where a check runs

Only the portal runs a check. A confirmed note with a check shows a tag: `holds`, `broken`, or
`unknown` when the check could not be run. The portal searches git-tracked files only, up to 500 of
them, and fetches the tag for each checked note on screen, so notes without a check cost nothing.

### When a check breaks

A `broken` tag does not stop anything. Open the note on the Notes page: if the code is wrong, fix the
code; if the constraint no longer holds, **Revise** or **Retire** the note. When an agent changes
code on purpose against a note, it should say so in the hand-off report, and you confirm a revision.

A check is a text search and nothing more: it never runs a command. See
[Project notes](../portal/security.md#project-notes).

## Limits on agent proposals

Agents cannot flood the review queue. The first three are a `note_limit` refusal and do not apply to a
note a person adds. A suggestion from Chat counts as an agent proposal when you save it, so that is
when they are checked; a refused save leaves the suggestion open.

| Limit | Value |
|---|---|
| Proposals waiting for review from agents, per project | 200 |
| Agent proposals per member per day (UTC) | 20 |
| Agent proposals per project per day (UTC) | 50 |
| Suggestions per Chat turn, notes and preferences together | 2 (a third is answered "the suggestion budget for this turn is used", which is not an error) |

If an agent floods the queue, **Reject all from this origin** on any of its rows discards every pending
proposal from that member's agent in that one origin (one Chat session, or their MCP client) and
confirms nothing. It leaves other members' proposals and every confirmed note alone.

## What a model gets to see

- Only **confirmed** notes, and `missing` ones are left out. In Chat, the ids of up to three notes
  that fit your question also go with it ([references](chat.md#references-in-your-question)). [Team instructions](#team-instructions) are
  left out of everything below: they reach an agent only through its rules file.
- At most five notes for one target, the most specific anchor first (a symbol or line range, then a
  path, then an area), newest first.
- Project-wide notes: the Chat overview carries only a **count** ("call `find_notes(project_wide=true)`"),
  never a body, and neither does the MCP repository overview. The assistant asks for the bodies.
- A note whose anchor `changed` is shown with that state, and the assistant says so when it cites it.
- Notes never feed the generation of a rationale card, and a cached card is not invalidated by a note.

## Imported notes { #imported-notes }

A project admin can [import a bundle](../portal/transfer.md) from another portal or project of the same
repository. Imported notes arrive with the status they had (confirmed stays confirmed, and the preview
shows every wide confirmed note in full before you apply), and show a small **imported** badge beside
the author. The author line shows the names the bundle carried, never a member of this portal who
happens to share an id. A range note whose lines changed since it was confirmed arrives `changed`:
mark it **Still true** or retire it as usual. A note the project retired is never brought back, and the
organization's own `[areas]` do not travel, so an area note needs that area on the target.

## Removing a project

Notes live in the project's WhyGraph database, so they follow its history; [export the project](../portal/transfer.md) first to keep them elsewhere. Removing a local project
keeps them unless you ask for the history to be deleted. Removing a production project only hides it, so its notes stay
and a platform administrator can restore the project.

!!! info "On a linked project"
    A [linked project](../portal/platform-projects.md#notes) has no WhyGraph database on your machine
    and no Notes page of its own. Your agent's `whygraph_propose_note` (and the `wg-note` skill) sends
    the proposal to the platform, where it waits for review on the platform's Notes page as an agent
    proposal from you, with origin `link`; the page shows the machine it came from to every member.
    The same limits apply (20 proposals per member and 50 per project per day, 200 waiting), and a
    viewer cannot propose. A note about code that is not pushed yet is filed on a wider anchor and
    the result says so. Your agent reads back only notes another member (or a project admin) has
    confirmed: on cards, through `whygraph://note/{id}` and through the Claude Code hooks. Reviewing
    happens on the platform, not in your local portal. There is no offline queue.

On a production portal, notes reach people through Chat and the Explorer: there is no
`/mcp/<slug>` endpoint to propose through. The read-only [agent endpoint](../portal/agent-endpoint.md)
serves confirmed notes through `find_notes`, and never lets a caller propose one. The platform's API serves notes only to [linked checkouts](../portal/platform-projects.md#notes). Confirming, marking still true and retiring a note are
written to the [security event log](../deploy/production.md#the-security-event-log) (the note id and
who acted, never its text). See [Security](../portal/security.md#project-notes) for how notes are
treated as untrusted input.
