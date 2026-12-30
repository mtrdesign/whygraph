# Adding projects

A **project** is one repository the portal knows about. Add one from the **Projects** page with
**New project**. A project has one of three **sources**:

| Source | Where it lives | Where it is added |
|---|---|---|
| **Local folder** | A repository in a [shared folder](shared-folders.md) on your machine, scanned by this portal | Local mode, **New project**, from a folder |
| **A platform** | A checkout on your machine **linked** to a project on a [production](../deploy/production.md) WhyGraph; its history stays there | Local mode, **New project**, **From a platform** - see [Projects from a platform](platform-projects.md) |
| **GitHub** | A repository the portal cloned itself, through a GitHub App | [Production mode](../deploy/production.md#projects) only |

The rest of this page describes the local-folder wizard, in three steps: **Source** (pick the
repository), **Set up** (connect your agents; this starts the first scan) and **Configure** (what
commit descriptions need, while the first scan runs). On a phone the stepper reads "Step 2 of 3 -
Set up".

!!! note "Production mode imports from GitHub"
    In [production mode](../deploy/production.md#projects) projects are imported from GitHub through
    the GitHub App instead, and the wizard is **Source** and **Configure**: the import clones and scans
    the repository in the background, and there is nothing to set up on the server's copy.

!!! note "A linked project is different after the first step"
    A platform project's wizard is **Source** and **Set up**: it has no Configure step and no local
    database. Its models, keys and history are the platform's, its Explorer and Chat open there, and
    its first scan builds the CodeGraph index only. The only settings it keeps are which git hooks rescan
    the checkout and whether the portal serves the CodeGraph tools. Setting it up writes the same agent files as any project.

## Pick a repository

Choose a repository from the list of those under your [shared folders](shared-folders.md) (the
search matches the name or any part of the path; the list shows the first 500 matches, so refine the
search to find one past them), or type a path. The portal checks that the path exists, is under a
shared folder and is a git repository; a folder outside the shared ones shows the
`whygraph up --add-folder` command that shares it. Local mode does not clone: to work on a GitHub
repository, clone it into a shared folder yourself and add that.

Adding a local repository **writes nothing into it**. It only registers the project, reads an
existing `whygraph.toml` to offer its settings, and reports what 1.x left behind (see
[Upgrading from 1.x](upgrading.md#from-1x)).

This step does not ask for a GitHub token. If the origin is on GitHub, the Configure step has a
**GitHub token** row where you can paste one so the remote crawl (pull requests and issues) can work;
it is checked against GitHub before anything is stored.

The project's name defaults to the repository name and becomes its **slug** (lowercase letters,
digits and hyphens), which appears in URLs and in the MCP endpoint. The slug cannot change later; the
display name can.

## Set up

The second step previews, then does, what makes the project ready (the portal calls this
*initializing* the project). **Nothing is written until you confirm**, and the preview lists every
file:

- `.gitignore` gains `whygraph.toml`, `.whygraph/`, `.codegraph/` and `.claude/worktrees/`.
- The [auto-rescan git hooks](../guide/scanning.md#keep-it-fresh) are installed (local projects).
- For each agent you select, two HTTP MCP entries (`whygraph` and `codegraph`) are written to that
  agent's config file, and the
  agent's bundled assets (an always-on block and two skills, plus `/wg-plan`, `/wg-plan-deep`,
  `/wg-claude-md` and four agents for Claude Code) are copied in: `.mcp.json` and `.claude/`
  for Claude Code, and `.cursor/mcp.json` and `.cursor/` for Cursor. VS Code and Codex are no longer
  offered; wiring that WhyGraph wrote for them is removed. The beta skill `/wg-describe` is installed
  only when you [switch it on](../guide/scanning.md#describe-with-claude-code). Each card names the port the
  entry uses - the portal's own. See [Connecting agents](agents.md).
- The project database is created in the portal's data directory (`projects/<org>/<slug>/whygraph.db`), never in the repository. A `.whygraph/whygraph.db` left by 1.x or 2.0.0 is ignored.
- Two small marker files, `.whygraph/portal.json` and `.whygraph/portal.env`, record that the
  portal manages this project. They are gitignored. `portal.env` holds the project's slug and port
  and a `plans_dir=` line that follows `[plans].dir` (empty when plan indexing is off; see
  [Sharing plans](../guide/plans.md#sharing-plans)).

A file that is tracked by git is shown as a diff and needs an explicit confirmation before it is
touched. A file the portal cannot parse safely (JSONC with comments, TOML with comments) is **refused**
and the exact entry to paste is shown instead.

**Set up project** also queues the **first scan**, so it starts even if you close the tab, and the
wizard moves on to Configure. If the scan queue refuses it, the done panel says why and offers
**Start the first scan**. Setting the project up again later (from its settings, under Agents) queues
nothing.

## Configure

The last step is one screen you can read while the first scan runs:

- **The first scan's progress**: one bar, a status line ("Reading git history - 1,240 of 5,300
  commits"), the scan's steps with their counts, and **Show details** to the scan's own page. The
  first scan reads git history and refreshes the CodeGraph index; it **never calls an LLM**, so it
  costs nothing and finishes quickly. The step follows that scan after a reload, too.
- **What descriptions need**: the model that describes commits, and whether its provider key is in
  place. No key is fine - descriptions can wait; add one here now or later in settings.
- **GitHub pull requests and issues**: when the repository is on GitHub and no token is in effect,
  a token field. Saving it also asks for a quick rescan, which runs right after the first scan, so
  pull requests and issues arrive without a full rescan.
- **More settings** opens the project's settings (chat model, hooks, limits).
- **The estimate**, once the first scan has read the history, in two lines: **Core: N commits in F
  files (about $X)** and **All: M commits (about $Y)**, each followed by "+ K file changes" when
  large commits have pending per-file changes, with the model, the tokens and an estimated cost.
  Core is "as of" the date of its last complete pass, and says "may have new commits" when HEAD has
  moved since (Describe core stays available, and refreshes core first). When core has pending file
  changes, a checkbox under the core line, **Also describe large commits file by file** (ticked, with
  what they add to the cost), decides whether Describe core writes them now; unticked is the
  cheapest run, and they are described when a question reaches them. The cost is priced for every provider
  that has a price (Anthropic and OpenAI out of the box, any other model once your organization adds
  a price), at the bundled prices or your organization's own; a model with no price shows tokens
  only. The cost is a point estimate with a range of plus or minus 50 %; a merge commit counts with
  its changes against its first parent, which is what gets described. The estimate is measured for
  `claude-sonnet-5-5`, `claude-haiku-4-5` and `claude-opus-4-7`; another model is estimated as
  `claude-sonnet-5-5`, so a model that writes less costs less than shown. Someone without access to
  the project's spend sees the number of commits without a price.
  An empty history says "No commits yet".

  **What core means.** Core is the commits behind the most-referenced files in the code index (the
  files that make up 95 % of cross-file references), including the per-file changes of large commits
  (more than 30 files) in those files. With no usable code index it covers every text file, and the
  card says "No usable code index, so core covers every text file". Core leaves tests, fixtures,
  docs and config to the lazy path. The trade-off: a commit outside core is described when a question
  reaches it, and is not searchable by description until then. How much core saves depends on the
  repository, so the two lines show both costs and you choose.

### Moving from another portal { #moving-from-another-portal }

Once the first scan is `ok`, a card **Moving from another portal? Import a bundle first** sits above the
describe and purpose options. It opens the same preview as Settings; see
[Export and import a project](transfer.md). Import before describing, so what the bundle already
describes is not paid for again.

### The first scan and the purpose { #the-first-scan-and-the-purpose }

While the first scan runs, a project admin sees an optional checkbox, **Draft a project purpose when
the scan finishes**. It is **off by default**, shows the estimated cost of the one model call, and is
disabled with a reason when the `[analyze]` provider has no key. When the first scan finishes `ok` with
the box ticked, the portal generates the [purpose](../guide/notes.md#project-purpose) once and the
wizard shows it in a card to confirm. The tick is **not remembered**: if you close the wizard, or the
first scan does not finish `ok`, nothing is generated. The Overview's purpose card does the same on
demand. Local and production projects only; a [linked project](platform-projects.md) has no purpose.

**Open project** leaves the wizard at any time - the scan carries on. **Describe core (N, about $X)**
and **Describe all (M, about $Y)** start the run that writes the descriptions (core or every
commit; Describe core's price follows the file-changes checkbox), once the first scan has finished and you may spend
on this project; otherwise it says why it is disabled. Spend is tracked on [Usage & cost](usage.md);
descriptions you skip backfill on demand. See [Scanning](../guide/scanning.md). A local project can also
describe with [your own Claude Code session](../guide/scanning.md#describe-with-claude-code) (beta).

## Settings

A project's **Settings** set how it uses LLMs and GitHub (the wizard's Configure step links there as
**More settings**). A list of sections sits beside the page (a strip you can scroll sideways on a
phone) and follows your scroll position. A section you pick there goes into the address, so a
refresh returns to it, and a link such as `/p/<project>/settings?section=models` opens the page at that
section. The section ids are `general`, `models`, `search`, `depth`, `github`, `hooks`, `scanning`, `plans`, `areas`,
`budgets`, `agents`, `access`, `connections`, `agent-endpoint`, `transfer` and `danger`.

| Section | What you set |
|---|---|
| **General** | The display name (the URL name never changes) and where the project comes from |
| **Models and keys** | One key card per provider; a default model with optional overrides for per-commit descriptions, rationale cards and chat; a base URL for OpenAI-compatible gateways and the Ollama host. Changing an endpoint clears the key stored for it - a key must not follow you to a different server. Each model field suggests the provider's model ids, listed with the stored key; any id can still be typed. |
| **Search** | How the Chat assistant searches the history: **Keyword (BM25)**, the default, or **Semantic (RAG)** with an embedding provider and model. It shows the state of that provider's key and how much of the history is indexed, with **Update index**. Not shown for linked projects (the platform owns the setting). See [Search modes](../guide/search.md#search-modes) |
| **Rationale depth** | The default **Depth** (`Auto`, `Low` or `Medium`) of rationale cards and the **Ceiling**, the deepest level the project may use, and **Force full rationale cards**. See [Rationale depth](../guide/playground.md#rationale-depth) |
| **GitHub** | Whether to crawl pull requests and issues at all, and (locally) the GitHub token card |
| **Git hooks** | Which of `post-commit`, `post-merge`, `post-rewrite` and `post-checkout` refresh the project (local folders and linked projects) |
| **Scanning** | One switch, **Serve CodeGraph tools to agents** (`[scan].serve_codegraph`, on by default; local folders and linked projects). Off, the project's `/mcp/<slug>/code` endpoint answers every call with a "turned off" error and the Overview says so. It stops nothing that is running: the CodeGraph server is shared by every project |
| **Plans** | Whether to index the [plans your team commits](../guide/plans.md#sharing-plans) and which folder to read them from (`[plans].dir`, default `docs/plans`). Switch **Index committed plans** off to stop indexing; leave **Plans folder** empty to use the default. Shown for local and production projects, not for linked ones (the platform owns the setting) |
| **Areas** | Named parts of the codebase (path and label lists) the Chat assistant can filter by, with **Suggest from the tree** (free) and **Suggest with AI** (one model call) to propose some from recent commits; per project only (not in the portal defaults) and not shown for linked projects. See [Areas](../reference/configuration.md#areas) |
| **Usage** | This month's spend on the project and, for owners and admins, its monthly budget |
| **Agents** | Local mode only. The coding agents connected to the project, and **Update agent files** (unedited files update silently, edited ones wait for your say, and **Overwrite my edits too** replaces those as well; a line shows the installed version of the agent files against the current one; see [Keeping the agent files up to date](agents.md#agent-files-upgrade)). With Claude Code ticked, also the beta switch [Describe commits with Claude Code](../guide/scanning.md#describe-with-claude-code) (not for linked projects) |
| **Access** and **Connected machines** | Production only: who may open the project, and the members' machines linked to it |
| **Agent endpoint** | Production only, for project admins: the switch, the tokens and the **Allow file reading** option of the [agent endpoint](agent-endpoint.md) |
| **Export and import** | Move the project's notes, LLM output and, if you ask, Chat conversations as one bundle; see [Export and import](transfer.md). Not shown for linked projects or to viewers |
| **Danger zone** | Remove the project |

The **Chat** row under **Models and keys** also has an **Effort** field: the default effort for chats
that have no level of their own (see [Effort](../guide/chat.md#effort)). Set it in the defaults or for
the project; **Reset** goes back to the inherited value. A project's Chat row also has a **Mode** field:
the [mode](../guide/chat.md#modes) a new chat starts in when you have no earlier chat in the project.
It exists per project only, not in the defaults.

**Each section saves on its own.** Edits wait for that section's **Save** (or **Discard**), which
stay disabled until you change something; a saved section says *Saved* in place. Leaving the page
with unsaved changes asks first. Some things act at once, each after its own confirmation: replacing
or removing a key, granting or removing someone's access, revoking a connection and removing the
project.

**Inherited values.** Every project inherits the defaults from **Settings** in the portal sidebar
(the organization's settings in production). An empty field shows what it inherits, for example
*Inherited: claude-sonnet-4-5 (Anthropic) from portal defaults*; a field the project sets says
*Overridden here*, with **Reset** to go back to the inherited value. Set your keys once in the
defaults and most projects need no configuration of their own.

**Key cards.** Keys are **write-only**: a card says *Set ...a1b2* and never shows the key (only
people who may change the key see its last four characters). A card also says when the key is
inherited (*Using the portal default key*), when there is none, and when the project has no key
because it points that provider at its own endpoint - an inherited key never follows a project to a
different server. For project admins it shows when the key was last used and offers:

- **Test** - asks the provider whether the stored key works, without spending tokens, and says what
  it answered (*Key works*, *The provider rejected this key*, *Couldn't reach the provider*). A
  GitHub token is tested against the project's own repository.
- **Replace** - paste a new key; it is saved at once, after a confirmation.
- **Remove**, or **Revert to the portal default key** (*Revert to the organization key* in
  production) when an inherited key would take over. The confirmation says which key is used next.

The defaults page warns when a task's provider has no key there (*Chat uses OpenAI, which has no
key*), and lists the projects whose own key was cleared because an endpoint changed.

**Read-only.** People who may look but not change settings see them in a disabled form, with a note
saying so and who can change them; key tails and key actions are not shown to them. A project
[linked to a platform](platform-projects.md) shows only General (its name, read-only), Rationale depth, Agents, Git hooks and Scanning (which holds the **Serve CodeGraph tools to agents** switch): the platform owns the rest, and the page names the platform where its settings change.

!!! warning "Credentials from your shell environment no longer reach WhyGraph"
    `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GH_TOKEN` and the rest, exported in your shell, are **not**
    passed to the portal or to its scans. Enter them under Settings (or on a project's Configure step).
    They are stored encrypted in the portal database, not in your repository.

### Ollama and gateways on your machine

The portal runs in a container, so `localhost` inside it is the container, not your host. To reach an
Ollama daemon or an OpenAI-compatible gateway running on your machine, use **`host.docker.internal`**:

| Setting | Value |
|---|---|
| Ollama host | `http://host.docker.internal:11434` |
| OpenAI-compatible base URL | `http://host.docker.internal:<port>/v1` |

The portal container is started with that name mapped to your host, on Linux as well as macOS and
Windows.

### A `whygraph.toml` in the repository

If the repository has a `whygraph.toml`, the portal offers its **settings** as the project's starting
configuration - models, the tuning keys, `[plans].dir`, `[scan].forge`, `remote`, `default_branch` and `hooks`. API
keys and the GitHub token in it are moved into the portal's encrypted store. Things the portal will not take from a repository file are
reported and dropped: endpoints (`base_url`, `host`), database paths, the log file and similar, and
any setting for the removed [`claude-cli` provider](../reference/llm-providers.md#claude-cli-removed).
The project's settings list the lines you can now delete from the file. After the import the file
is no longer read for this project.

## The Projects list

The **Projects** page lists every project you can see, as cards. Each card shows:

- the project's name and where it lives: the folder (relative to its shared folder) locally, the
  GitHub repository in production, the platform and project for a linked one;
- a **status** pill (the same one the project's Overview shows, see [Health](#health)): **Ready**,
  **Scanning**, **Importing**, **Needs setup**, **Behind**, **Scan failed**, **Import failed**,
  **Folder missing**, **No access**, **Link revoked**, **Stopped** (the monthly budget is reached),
  **Suspended** (the organization is suspended), **Not scanned yet** (set up, first scan not run) or
  **Not supported**, and when it was last scanned (hidden while a scan runs, an import runs, or the
  folder is missing);
- the counts as of the last scan, for example "1,240 commits · 38% described · 52 symbols explained";
- this month's spend with a thin bar against the project's budget, for people who can see the
  project's usage;
- a grey **Viewer** or **Contributor** badge when that is your role, **Restricted** for a restricted
  project, and the source (**Local**, **GitHub**, **Platform**) only when the organization mixes
  sources.

From two projects up, a search box filters by name or repository, and **Sort** orders the cards by
Name, Last scanned, Status (problems first) or Cost (when costs are shown). Both stay in the address,
so a link keeps them, and **Clear filters** empties the search and goes back to Name. The page shows 60 cards, then **Show more**. **New project** (locally) or
**Import** (in production) stays in the header whenever you may add one.

The card's **...** menu holds **Quick rescan**, **Full rescan** (project admins) and **Settings**.
Each rescan says what it does - a quick rescan reads git history and the code index with no LLM cost,
a full rescan also describes new commits, with the estimated cost when the menu opens - and a rescan
that cannot run says why instead (for example "Monthly budget reached", "No Anthropic key" or "Finish
setting up this project first").

With no projects yet, owners and admins (and the local user) see how to add the first one; a member
sees that nobody has shared a project with them yet, and a platform administrator reading an
organization sees that it has none.

## The Overview

A project's **Overview** is its home page. The header names the status, your role when you are not a
project admin ("Your role: Contributor"), and where the project lives - the GitHub repository (a link)
in production, the folder locally. Its buttons follow the project's state: **Open Explorer** and the
rescan menu when it is healthy, **Reconnect** only for a linked project whose link was revoked, and a
disabled control always says why it is disabled.

### Cards { #overview-cards }

Below the header the Overview shows these cards, each only when it applies:

- **Linked project** (linked projects): where the history lives, your role on the platform project and the link notice.
- **Commits waiting for a description**: how many commits have no description, with the estimated cost and the buttons to describe them.
- **Project purpose**: the optional note that says what the project is for, drafted from its README and manifests (see [Project purpose](../guide/notes.md#project-purpose)).
- **Notes**, **Team instructions**, **Agent activity** and **Usage this month**: described below.
- **Recent scans**: the latest runs, each linking to its log on the Scans page. A **GitHub activity**
  run (a fetch of pull requests and issues only, see
  [GitHub data](../guide/scanning.md#github-data)) is listed there too. In local mode such a run older
  than 14 days is removed with its log; the newest one and the newest successful one stay.

### Health

The health panel lists what needs attention, most important first, each with what fixes it:

| Item | What you can do |
|---|---|
| A linked project's link was revoked or removed, or the platform is unreachable | **Reconnect**, **Remove from this machine** or **Manage on platform**, as the link's state allows |
| GitHub no longer lets WhyGraph read the repository (production): **The WhyGraph app can no longer read this repository**, **GitHub refused git access to this repository**, **The repository was deleted on GitHub** or **The default branch tracks .whygraph/ or .codegraph/** | **Reinstall the GitHub App** or **Check repository access** (owners and admins); **Remove the project** when the repository is deleted |
| **This source is no longer supported in local mode**: what was scanned stays readable, but it cannot be scanned again | **Remove the project** |
| **Importing** the repository, or **Import failed** | **Follow the import**; **Retry import** and **Open log** |
| **The project folder is not available**, or **This folder is no longer a git repository** | Share the folder again (the command is shown), or remove the project |
| **A symbolic link is in the way** (the project database is behind a link) | See the [security model](security.md#symbolic-links) |
| **A symbolic link leaves the repository** (the code index is not refreshed while it is there; the links are named) | Remove the links, then scan |
| **CodeGraph is paused on this portal (every project)**: the shared server stopped after repeated crashes | **Restart CodeGraph** (whoever may start a scan; it restarts the server for every project) and **Open CodeGraph log** |
| **The code index could not be refreshed** (a failed refresh, the last scan's CodeGraph step failed, or a build did not finish and the next scan rebuilds it; the detail shows the last lines of CodeGraph's output, ending with its error) | **Rescan** and **Open CodeGraph log** |
| **No GitHub token** on a local project whose remote is on github.com (an info item): scans skip pull requests and issues, and the scan still succeeds | **Add a GitHub token**, which opens the project's GitHub token setting |
| **CodeGraph tool(s) withheld**: the portal's CodeGraph differs from the version WhyGraph was built against | Nothing to click; see [the schema pin](../reference/mcp.md#the-codegraph-endpoint) |
| **Hosted CodeGraph tools are off** | Turn **Serve CodeGraph tools to agents** back on under Settings > Scanning |
| **CodeGraph binary not found on this portal** (a natively run development portal) | Information only |
| **Setup not finished** | **Finish setup** resumes the wizard |
| **Monthly budget reached**: the hard stop is on | **See usage and budgets** |
| **No `<provider>` key**: a model the project uses runs on a provider with no key | **Add a key** (project admins) |
| **The last scan failed**, or **The last scan was interrupted** | **Retry** and **Open log** |
| The checkout is ahead of what WhyGraph last scanned, so the Explorer, Chat and the `whygraph_*` tools miss the newest commits; the CodeGraph tools stay current | **Rescan** |
| On `<branch>`, N commits behind `<default>` (an info item): the checkout is another branch or a detached HEAD and is behind the default branch. The history already includes the default branch; the code index and plans follow the checkout. The count is as of your last `git fetch` | Information only. Switching branches triggers a rescan, after which the item updates |
| **N commits have no description yet** | **Describe core** and **Describe** (project admins); they also fill in as you browse |
| **Agent files are out of date**: the installed version against the current one (an info item) | **Update** (project admins) |
| **Not scanned yet**: the first scan reads the git history and builds the code index and calls no LLM | **Scan now** |
| **A scan is running** | **Follow the scan** |

"The last scan" is the last run that scanned the commits and the code. A **GitHub activity** run is not
one: it does not move "last scanned", the counts or the coverage chart, a failed one does not show
**Scan failed**, and a successful one does not clear a scan that failed. Its own result is on the Scans
page.

The CodeGraph rows are local-mode only, sit between "last scan failed" and "behind", and never change
the status pill. A suspended organization shows the **Suspended** pill and no item, because the banner says it. With nothing to report it says **Healthy**. An import ranks above "folder missing", because an
imported repository has no folder until its clone lands.

### Tiles, coverage and usage

Five tiles count **Commits**, **Commits described** (with an LLM description; the share and "N of M", plus "core X %" once a core pass has completed),
**Pull requests**, **Issues** and **Symbols explained** (symbols with a rationale card, as the
Explorer's coverage map shows them). Each has a one-line definition; a zero says why, for example "No
GitHub data: add a GitHub token" for a local project whose remote is on GitHub.

**Coverage over time** draws the share of described commits after each scan, with markers for imports
(production), first scans (local), full scans, descriptions, failed runs and budget stops. A
project shows "History starts with the next scan" until it has two scans to compare.

When commits are waiting for a description, the Overview shows how many, with the estimated cost and
**Describe core** and **Describe all** for project admins; everyone else sees the count without a price. People who can see
the project's usage also get **Usage this month**: the spend against the budget, split by task, with a
link to the project's usage and budgets.

### Notes card { #notes-card }

The **Notes** card counts the project's [notes](../guide/notes.md): how many are waiting for review
(and how many of those came from agents) and how many are confirmed, with a link to the Notes page
("Review notes" when something is waiting). It shows counts only. A linked project has no card.

### Team instructions card { #team-instructions-card }

The **Team instructions** card lists the project's confirmed
[team instructions](../guide/notes.md#team-instructions), oldest first with their numbers, and the
characters they use of the 4,000 allowed. Above the list it shows the state of each agent's
[rules file](agents.md#team-instructions), one line for each: a warning with the reason when the file
is **blocked**, **stale** or **gone**, a quiet line when the agent gets a change at its next session
start (Cursor: at the first file read or write of its next chat). It shows one line for each agent that is set up,
and "No coding agent is set up for this project" when none is. Empty, it names the next step: the Notes
page locally, Claude Code, Cursor or the platform for a linked project. A linked project has this card too.

### Agent activity

**Agent activity** counts the calls agents made to this project over the last 30 days: MCP calls
locally, calls from connected machines in production. It says how many used the LLM (and what they cost,
for people who see usage), which kinds of call they were ("Evidence lookups", "Rationale cards",
"Area history", "Code exploration", ...), when the last one was and, in production, who made them and through which
machine. With no call in 30 days the section shows the setup card instead (**Connect local WhyGraph** on a platform, **Connect your agent** locally); see
[Agent activity](agents.md#agent-activity).

Each kind of call shows its calls, its tool-error rate and its mean time per call. A `v1:` kind
(a connected machine's data call) shows a dash for both, because those calls are not timed. The mean
covers timed calls only, so days from before the upgrade do not pull it down. A red "internal errors in
30 days" line appears when any call ended in an unexpected exception; a tool-reported error stays
neutral.

A **Chat tool calls** list shows how often the Chat assistant used each tool, with the same cells:
counted by tool name, per project, with no member. It is not part of the agent totals.

## After setup

| Where | What you do |
|---|---|
| **Explorer** | Browse the graph, evidence and rationale ([The Explorer](../guide/playground.md)) |
| **Chat** | Ask questions ([The Chat assistant](../guide/chat.md)) |
| **Notes** | Review and confirm what members and agents proposed ([Project notes](../guide/notes.md)); the item shows a badge while proposals wait. A linked project has no Notes item |
| **Scans** | See each run's progress and log; start a rescan, or **Cancel** a queued or running run |
| **Settings** | Change configuration, reconfigure agents, or remove the project |

In production, the rescan button is a menu: **Quick rescan** reads git history and refreshes CodeGraph
with no LLM, and **Full rescan** also describes commits. A contributor gets Quick only, and a viewer
neither; see [project roles](../deploy/production.md#project-roles). A project marked **Restricted** by
its admins carries a Restricted badge on its card and its home page, and is visible only to people with
access.

**Cancel** asks first. A queued run just leaves the queue; a running one stops within about ten
seconds and is recorded as *Cancelled by you*. Commits it had already described are kept, so the next
scan picks up where it stopped.

Removing a project (Settings, **Danger zone**) offers to strip what the portal wrote: the git hooks,
the markers, the `whygraph` and `codegraph` entries in agent config files it created, the Claude Code and
Cursor hook entries and the [team instructions](agents.md#team-instructions) file. It never deletes your
repository.

What happens to the project's history depends on the mode:

- **Local mode keeps it.** The history stays in the data directory unless you tick **Also delete
  history** (you then type the project's name to confirm). Ticking it also removes the repository's
  code index (`.codegraph/`); a file someone else put in that folder, or an index git tracks, is left.
  Without it, a complete or partial index stays, so adding the project again needs only a quick sync.
- **Production only hides the project.** An owner or admin removes it by typing its name; the server
  copy and the history stay, and a platform administrator can restore it or delete it permanently (see
  [Deleting, restoring and erasing](../deploy/administration.md#deleting-restoring-and-erasing)).
- **A [linked project](platform-projects.md)** has no local history, so there is nothing to keep and
  removing it never deletes any.

Adding the same repository again **re-attaches** the history that was kept (in production the removed
project is refused until an administrator restores it, so there is nothing to re-attach). The match is made by the
repository's identity, written beside the history in `project.json`: in local mode the `origin` remote
(or the folder's path when there is no `origin`, so a repository without one that you moved starts
empty), in production the GitHub repository id. An unrelated repository that happens to have the same
name never gets another repository's history; it is added as `<name>-2`. In production, a re-import
brings the history back but **not** the project's access restrictions (Restricted, project roles), so
set them again.
