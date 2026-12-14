# Projects from a platform

A **platform** is a [production](../deploy/production.md) WhyGraph, where a team keeps its projects
and their history in one place. A **platform project** is a checkout on your machine **linked** to
one of those projects: your coding agent keeps talking to your local portal's MCP endpoint at
`/mcp/<slug>`, and the local portal answers from your working tree plus the platform's history. The
history is not copied to your laptop, and nothing is scanned with an LLM on it.

Use it when the team already imports the repository on a platform and you want your agent to see
that history, along with your own uncommitted work, without running a full local scan.

!!! note "Local mode only"
    Linking is done from a **local** portal. A production portal serves platform projects to
    connected machines over `/api/v1`; it never links to another one.

## Link a checkout

**Before you start**, clone the repository into one of your [shared folders](shared-folders.md) and
start WhyGraph with that folder shared (`whygraph up --add-folder <folder>`). If you have not cloned
it, the wizard waits for you: it shows a `git clone` command for each shared folder and a **Check
again** button. Sharing a new folder restarts the portal and drops a link in progress, so share it
first.

There are two ways in, and both end at the same wizard:

- From the platform: open the project's home page and use **Connect local WhyGraph**. The card shows
  the port it will open (`8765` unless you changed it); press **Change** to use another, then
  **Open in my local WhyGraph**. The link opens your local portal's `/link` page with the platform,
  organization and project filled in. The platform's page never calls your portal, so it cannot tell
  whether yours is running. The card names the repository to clone, and says under the button what
  it grants: WhyGraph on that port reads the project as you and, if your role allows, asks for
  rationale cards with the organization's AI keys. If this machine already links
  the project, your local WhyGraph says so before it connects. Once linked, the card lists your machine ("Connected on {machine}", with
  when it was last used) and keeps **Connect another machine** for linking another machine (one
  checkout per project on each machine).
- From the local portal: **New project**, then **From a platform**. Enter the platform's address
  and a **machine name**, and press **Connect**. If a project of this portal is already linked to a
  platform, its address is filled in; with several, each is offered as a button. Your
  organization's address (for example `https://acme.whygraph.example.com`) works too: the consent
  then opens on the platform's main address with that organization preselected.

The machine name is what the platform lists for this connection; it defaults to your host's name
(`whygraph up` passes it to the container) and you can edit it, with letters, digits, `.`, `_`,
`-` and spaces, up to 64 characters.

**Connect** sends your browser to the platform's consent page. Sign in there if you are not
already, check the project and the machine name, and press **Allow**. When you started from the
platform's **Connect local WhyGraph** card, signed in as the same person, the platform skips its
Allow page ("Connecting {machine}...") and returns at once; your local **Connect** was the one
confirmation. That skip works once, within 15 minutes, for the port on the card; otherwise (an
expired or used approval, another account, another port) the platform shows its Allow page as
usual, with a note when the approval expired. Going back to the platform's tab after the consent
shows **Connection finished**: close it. The browser returns to your
portal, which exchanges the one-time code for a **connection token** for that one project, held
encrypted in the portal's own database (see [Security](security.md#connected-portals)). Then:

1. **Pick the checkout** (the wizard's Source step). The wizard lists repositories under your
   [shared folders](shared-folders.md) that match the project. A checkout matches when its
   `origin` names the platform project's repository (host, owner and name, so a mirror or an SSH
   host alias works), **or** the commit the platform last scanned exists in it; other repositories
   are listed below the matches for that second case. A project the platform has not scanned yet
   needs the `origin` match. Anything else is refused with `origin_mismatch`. When exactly one
   checkout matches, it is selected. **Check again** searches the shared folders again, so a clone
   you just made is found at once. A checkout that is already a project on this portal is listed
   but cannot be picked: remove that project first (see [Moving a local project to a
   platform](#moving-a-local-project-to-a-platform)).
2. **Set up.** The same preview as for a local project: `.gitignore` entries, the git hooks, the
   two MCP entries (`whygraph` and `codegraph`) and bundled files for each agent you select, and the two marker files. No database is
   created. The agents the checkout already has are ticked; with none ticked, the step warns that
   nothing on this machine would use the link, and **Finish** asks once more. See
   [Connecting agents](agents.md): a linked project uses the same agent files, with the same slug
   as the platform's project.

**Finish** also starts the first scan, a CodeGraph index of your checkout (it reads no history and
calls no LLM), the last panel follows it and names what was linked (organization/project on the platform), with
**Connect your agent** below. There is no
Configure step: the project's models and keys are the platform's.

The slug is the platform's slug. If a project with that slug already exists on your portal, linking
is refused with `slug_taken`. Only members of the organization can link: a platform administrator's
read-only grant to an organization cannot.

## What runs where

| Question | Answered by |
|---|---|
| Who last changed these lines, and in which commit | Your machine, with `git blame` on your working tree |
| What a pushed commit was for, its pull requests and issues | The platform, from its own database |
| The rationale card of a symbol | The platform, from its shared cache |
| Every commit that touched a path | The platform |
| The committed [plans](../guide/plans.md#sharing-plans) that name this code, their digests and sections | The platform, from the plans it indexed on its default branch |
| Symbols and the CodeGraph index | Your machine, your own index |
| Graph tools (`codegraph_*`, at `/mcp/<slug>/code`) | Your machine, from your own index; nothing is sent to the platform |
| Explorer, Chat, the Plans page, models, keys, descriptions | The platform. The local routes refuse and point there |
| The chat assistant's [history search](../guide/search.md#search-modes), its mode and its index | The platform. Chat runs there, in the mode the platform project is set to |
| Your agent's `whygraph_search_history` | The platform, in the same mode, over its server clone |

A linked project **never opens a local WhyGraph database**: it has no `whygraph.db` anywhere (not in the
checkout and not in the data directory), and the code that would open one refuses. It never has
history to delete either. So it has no search index on your machine, neither the keyword index nor
vectors: your portal never embeds anything for it, and the `[search]` setting and the
`search-index` routes answer `403 managed_on_platform`. Its scans are **CodeGraph only**: no git
crawl, no LLM and no database. A scan request that asks for descriptions is refused.

The only settings a linked project keeps locally are `[scan].hooks`, which git hooks rescan the
checkout, and `[scan].serve_codegraph`, whether the portal serves the CodeGraph tools. Every other setting is the platform's, and the portal answers a change with `403
managed_on_platform` and the platform's address. The Explorer and Chat open on the platform.

## Moving a local project to a platform

To link a checkout that is already a local project, **remove** the local project first, then link
the checkout. Leave **Also delete history** unticked when you remove it: the local history stays in
the portal's data directory (`projects/local/<slug>/`) and is yours to keep or delete by hand. A linked
project never opens that history and never deletes it, so linking and later removing the link leave it
alone. The platform builds its own history from the repository on GitHub. Pick the same folder in
the wizard; the Set up step writes the hooks, markers and agent entries again for the linked project.

## What leaves your machine

Only what the platform already holds, or could. Your portal blames the working tree locally, then
sends the platform:

- the **pushed** commits - those some `origin/*` ref in your checkout contains - with the line ranges
  they own, at the path they had in that commit;
- the target's **path**, only when a pushed revision tracks it (otherwise the path a pushed hunk
  came from);
- the symbol's **qualified name**, only when the line it is declared on blames to a pushed commit;
- for [plans](#plans), only those same SHAs and that path, and the stem of a plan when your agent reads
  one;
- for [project notes](#notes), the note's **body, kind, check text and glob, and area name**, any `#N`
  references, an anchor (a path, a line range or a symbol name) only when it is pushed, and SHAs only
  when the default branch contains them; and the **path of each pushed file** your agent reads, so the
  platform can answer with its notes (at most once per file every five minutes);
- for a [history search](../reference/mcp.md#whygraph_search_history), the agent's **search words**,
  and its path filter only when your `origin/<default branch>` tracks the path or its history names it.

It never sends file contents, commit messages, uncommitted lines, or commits that exist only in your
checkout. Whether a commit is pushed is read from your `origin/*` refs as the last `git fetch` left
them; the portal never fetches for you.

**Note text is the exception.** A note's body, check text, glob and area name are written by you or
by your agent and are sent as written, so they can describe unpushed work. This includes the agent
skills that propose, such as `wg-note`. Text that looks like a token or an
AI provider key is refused before anything is sent, and the platform refuses it too. **The words of a
history search are the second exception**: they are sent as written (at most 500 characters), with
the same refusal on both sides. In semantic mode the platform sends them on to its embedding
provider. If your checkout is a fork, "pushed" may mean pushed to the fork's
`origin`, which the platform may not have.

## What your agent sees

The tools and the resources work as on any project (see the [MCP
reference](../reference/mcp.md#linked-projects)), with two additions: every result carries a
`platform` block, and each commit WhyGraph could not take from the platform is labelled with a
`push_status`:

| `push_status` | Meaning | What to do |
|---|---|---|
| `uncommitted` | The lines are not committed yet | Commit |
| `not_pushed` | The commit is only in your checkout | Push it |
| `pending_scan` | Pushed to the default branch, but the platform has not scanned it yet | Wait; its webhook and hourly check usually take seconds |
| `not_on_default_branch` | Pushed to a branch other than the one the platform scans | Merge it |

Evidence the platform does supply carries no `push_status`. An item labelled this way has the commit
author, date and subject from git, no description, and no pull requests or issues.

Rationale cards are generated **on the platform**, by the organization's own models and keys, and
shared by everyone on the project: an agent that asks for a card nobody has generated yet spends the
organization's [hourly agent limit](../deploy/production.md#agent-limits), and an organization can set
it to zero so agents get only cards that exist.

A history search runs on the platform, in the mode its project is set to. A platform too old to
serve it answers that it does not serve history search yet; nothing is sent, and your portal checks
again after five minutes.

A card read for `edit`, `refactor` or `delete` does not wait for a cold card: when the platform lists the
`rationale_fast` capability in `GET /api/v1/meta`, your portal sends a `fast` flag and the platform
answers after at most 10 seconds, with the card or with the commits and `status: "generating"`, and
finishes the card in the background. It also serves a slightly stale or shallow card at once. That uses
the platform project's **Force full rationale cards** setting. A platform project admin sets it on the
platform; your local Settings do not show it, and its value decides for every linked teammate. An older platform or portal waits for the full card, as before. See
[Fast intents](../reference/mcp.md#fast-intents).

Which depth a card is built at is the platform's choice too: the project's **Depth** and **Ceiling**
show in its Settings read-only, and `intent` and `depth` are passed to the platform when it supports
them (an older platform ignores them). See [Configuration](../reference/configuration.md#rationale-depth).

### Plans { #plans }

The platform indexes your team's [committed plans](../guide/plans.md#sharing-plans) in its own
scan, reading the repository's **default branch** (the folder is the platform's `[plans].dir`), and
serves them to linked checkouts. So an agent on a linked checkout sees a plan only once it has been
merged into the default branch and the platform has synced; a plan on your feature branch, or one
you have not merged, is not there yet. The planning guide has the
[push flow](../guide/plans.md#pushing-plans). Plans are **intent, ranked below commits and PRs**,
and a linked project's `whygraph_area_history` and `whygraph_rationale_brief` carry them as pointers
just as a local project's do (see [Plans in the MCP reference](../reference/mcp.md#plans)).

Three routes carry them, all bearer-only like the rest of `/api/v1`:

| Route | Returns |
|---|---|
| `POST /api/v1/projects/{slug}/plans/for` | The `plans` list for the commit SHAs and path your call already sent, in `symbol` or `file` scope |
| `GET /api/v1/projects/{slug}/plans/{stem}` | A plan's digest, links and contents list |
| `GET /api/v1/projects/{slug}/plans/{stem}/sections/{n}` | One section, at most 8,000 characters |

A platform advertises the `plans` capability in `GET /api/v1/meta`. Against an older platform that
lacks it, your portal makes no plans request: the results leave `plans` out and carry
`"plans": "unsupported"` in their `platform` block, and the link stays `ok`. The platform also tells
your portal its plans folder, which your portal writes to the untracked `.whygraph/portal.env`. The platform shows the
same read-only **Plans** page as a local project, so teammates can browse the plans there; the linked
project has no Plans page of its own.

### Notes

A linked project has no local WhyGraph database, so it keeps no notes of its own; the platform holds
them and its **Notes** page is where they are reviewed. See [project notes](../guide/notes.md).

**Proposing.** `whygraph_propose_note` (and the `wg-note` skill) works on a linked project. Your portal validates the note as for a local
project, refuses text that looks like a token or an AI provider key, and sends it to the platform, where it lands in the
review queue as an agent proposal by you (the user of the connection token), with origin
`link:<connection id>`. The platform's Notes page shows the machine name your portal gave the
connection to every member of the project, as "From <machine>". There is no local queue: when the
platform cannot be reached the call fails with the link error, and nothing is stored to send later.
The reply carries the **review link**, a full platform URL.

**The anchor ladder.** The note is anchored as narrowly as is safe to send:

- a **line range** or **symbol** is kept only when the file is byte-identical to the default
  branch and, for a symbol, the code index is current; otherwise the note falls back to the file's
  **path**, and then to the whole project;
- a **path** is kept only when the default branch tracks it;
- a **SHA** reference is kept only when the default branch contains it; `#N` references are kept;
- a project or area anchor is always sent.

When the anchor is narrowed the result has `anchor_downgraded` (`from`, `to`, `reason`), and refs
that were not sent are listed in `dropped_refs`. The reason is `not_pushed` when your checkout
narrowed it, and `not_on_platform` when the platform's clone had not caught up with a push yet; a
note is never refused for that lag. A narrowed note is wider, so it needs a second confirmer, as any
wide note does. The unpushed path or name never leaves your machine.

**Reading back.** Cards for a linked project carry the platform's notes, including a `no_evidence`
reply, and `whygraph://note/{id}` answers from the platform. Only **link-trusted** notes are
delivered: confirmed by someone other than the proposer, reconfirmed by someone else, or confirmed
by a current project admin or owner. A note a non-admin confirmed themselves stays on the platform
and never reaches a linked agent. Pending and retired notes are `not_found`.

**Hooks.** The Claude Code hooks work on a linked checkout: `SessionStart` injects the project-wide
notes and `PostToolUse` the notes for a pushed file the agent touches (the path only is sent), under
the same size budget and dedupe as a local project. The platform's answers are cached for five
minutes, and an outage serves the last answer rather than slowing the agent. A checkout linked
before 2.11.0 needs **Update agent files** once to get the hooks.

**Older platforms.** A platform advertises the `notes` capability in `GET /api/v1/meta`. Against an
older one, proposing fails with `note_unsupported` without a request, reads leave `notes` out and set
`"notes": "unsupported"` in the `platform` block, and the link stays `ok`.

**Team instructions.** A linked checkout follows the platform's confirmed
[team instructions](../guide/notes.md#team-instructions) with no step of yours: your portal reads them
from `GET /api/v1/projects/{slug}/notes/instructions` and writes them into the
[rules file](agents.md#team-instructions) at session start (cached for five minutes), every 15
minutes and on a **Reconnect**. A platform sends only instructions that a project admin confirmed, and
only a project admin there can confirm one. Your agent can propose one with `wg-note` after you say
yes; it lands on the platform's Notes page like any proposal. Against a platform without the
`note_instructions` capability, proposing an instruction fails with `note_unsupported` and the
Overview shows the file as **stale**. The 15-minute read does not count as use of the connection token,
so it never keeps an idle token alive.

### Offline

When the platform cannot be reached, nothing breaks. `whygraph_evidence_for` still returns your
blame, with every pushed commit labelled `pending_scan` or `not_on_default_branch` from your local
refs. The other tools and resources need the platform's history and report a clear error; a commit
resource falls back to its git message. The `platform` block says why.

## Statuses

Each linked project shows one status, on its card, its home page and in the `platform` block of every
tool result. It is updated by the calls your agent makes, by the 15-minute read of the team instructions, and checked once when the portal starts and
when you open the project list.

| Status | Meaning | What to do | Team instructions file |
|---|---|---|---|
| `ok` | The platform answered | Nothing | Follows the platform |
| `unreachable` | The platform did not answer | Your agent still gets your blame; try again later | Keeps the last set |
| `revoked` | The platform refused the token. The reason is shown: you or an admin revoked it, you were removed from the organization or left it, your account was disabled, or the token went unused (90 days, or one hour if never used) | **Reconnect** or remove | Deleted |
| `revoked`, reason `project_access_removed` | You lost access to this project on the platform (it became Restricted, your role was removed or the organization default dropped) | Ask a project admin on the platform for access, or remove it; reconnecting cannot help | Deleted |
| `removed` | The project, or its organization, was deleted | Remove it from this machine | Deleted |
| `access_lost` | The platform can no longer read the repository, so its history may be out of date | An admin fixes it on the platform; nothing to do locally | Keeps following |
| `update_required` | The platform needs a newer WhyGraph than this portal, or the two speak different API versions (the API is at version 2, because a card's constraints and risks carry their sources) | Update with `whygraph update` | Keeps the last set |

### Project roles

What your agent can do through a linked project follows your **project role** on the platform (see
[project roles](../deploy/production.md#project-roles)). A **viewer** can connect and read existing
evidence and rationale cards, but nothing spends the organization's LLM keys on their behalf, so no new
card is generated. Contributors and admins can generate cards.

### Reconnect

A revoked link is repaired in place. Link the **same checkout** again: the same path, platform,
organization, project and clone URL. The portal replaces the old token with the new one, resets the
status and keeps the project, its slug and its agent files. Any other collision keeps its refusal
(`slug_taken`, `duplicate`).

## Remove from this machine

**Settings**, then **Remove**, does what removing any project does (hooks, markers, optional agent
entries; your repository is never deleted) and first **revokes the connection token on the
platform**. It tells you when that failed, so you can revoke it yourself under **Connected machines**
on the platform. The platform's project is untouched, and removal is refused while a scan is running.

!!! tip "From a local project to a production one"
    Export the local project and [import it](transfer.md) into the production project first, then link
    your checkout to that project here.
