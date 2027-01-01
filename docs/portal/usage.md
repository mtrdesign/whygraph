# Usage & cost

Every LLM call the portal makes is written to a **usage ledger**, so you can see what WhyGraph spends
on your provider keys - per project, model, task and (on a production portal) per person - and cap it
with **budgets**. Open it from **Usage & cost** in the sidebar.

!!! note "Estimates, not invoices"
    Keys are yours, and WhyGraph never reads your provider's billing. Every money figure is an
    **estimate** of the bill, labelled as such, unless the provider itself reported the cost (only
    OpenRouter does). Your provider's invoice is the source of truth.

## What is recorded

One row per **successful provider round trip**:

- each commit description, and each synthesis call for a large commit, during a scan or the lazy
  backfill;
- each rationale card generated (in the Explorer, by chat, or for an agent);
- each **round** of a chat turn, not one row per turn, since a turn with tool calls makes several;
- each [project purpose](../guide/notes.md#project-purpose) generated: one row, task `analyze`, subject
  `project-purpose`, source `explorer`. It is one call with no retries, so a failure is never billed
  twice. A call the provider fails writes no row; an answer that is rejected after it came back still
  does, because it was billed. It counts against budgets like any other call, and a
  hard stop refuses it with `budget_exceeded` before anything is sent;
- each [Suggest notes](../guide/notes.md#suggested-notes) run: one or two rows, task `analyze`, subject
  `note-suggestions`, source `explorer`, under the same rules. The budget is checked again before the
  second call;
- each [Suggest with AI](../reference/configuration.md#areas) run in Settings > Areas: one row, task
  `analyze`, subject `area-suggestions`, source `explorer`. It is one call with no retries, and the
  budget hard stop refuses it before anything is sent;
- each [search embedding](#search-embeddings) call of a project in semantic search mode: one row for
  each batch of commits that is indexed, and one for each search. Task `embed`.

A row holds the organization, project, task (`analyze`, `rationale`, `chat` or `embed`), who triggered it, the
provider, the model asked for and the model that answered, which key paid (the project's or the
organization's; older rows may say the portal's environment), the tokens (input, output, cache reads
and writes, reasoning), the cost and where it came from, and a short **subject**: a commit hash, a file path or a
qualified name. **Never prompt text, never completion text, never chat content.**

What is **not** recorded:

- **A call that failed or was interrupted.** A provider error, a stream that dropped, or a closed
  browser tab writes nothing, so the ledger slightly under-counts. A call that finished but reported no
  usage is recorded with no tokens and no cost.
- **A [linked project](platform-projects.md)'s calls** on your local portal. They run on the platform,
  which records them against the connection's owner. Your local portal records nothing for them.
- **Agent endpoint calls.** The production [agent endpoint](agent-endpoint.md) has no usage sink: its tools never call a model, so a call records no row.
- **Anything the provider bills you for outside WhyGraph**, and your own provider's discounts.

Figures are for a **calendar month in UTC**; the page says when the month resets, in your browser's
date format ("Nov 1, 2026, 12:00 AM UTC" in US English). History is kept for [400 days](#retention-and-deletion).

## Provider-reported, estimated, unpriced

Each row's cost is worked out **once, when it is written**, and stored with the price version that
made it. A later price change never rewrites old months.

| Cost source | When | Counts toward money figures and budgets |
|---|---|---|
| **Provider-reported** | OpenRouter returned a `cost`. On a BYOK request the upstream provider's cost is added to it. | Yes |
| **Estimated** | The tokens reported times the price for that model, with cache reads and writes at their own rates | Yes |
| **Unpriced** | No price applies: the tokens are kept, the cost is not | No: tokens only |

A model with no price is **unpriced**. That includes Ollama and any model that is not in the
table. DeepSeek models are priced at DeepSeek's **peak** rates, so an off-peak call is estimated at
up to twice what it cost; an override can set a different rate. <a id="custom-endpoint-pricing"></a>**A provider whose
`base_url` or `host` you changed** (an OpenAI-compatible gateway, an Ollama daemon, a proxy) **is never
priced from the bundled table**, because the other end may be a different service with other rates;
only your own [price override](#prices-and-overrides) applies. The Usage & cost page and the Budgets tab say how many calls were unpriced, and unpriced
calls never count toward a budget. See
[What each provider reports](../reference/llm-providers.md#what-each-provider-reports).

## The page

The page opens on the current month. A range picker offers **This month**, **Last month**, the last 7,
30 or 90 days and the last 12 months, or any dates you choose (a range is at most 400 days). A tab for
each view:

| Tab | Shows |
|---|---|
| **Overview** | Spend this month, calls and tokens, a daily cost chart, the split into interactive and scans, and the top projects and models |
| **Projects** | Spend, calls and tokens for each project |
| **Members** | Each person's spend, tokens, calls, the split, and their top project. Production only |
| **Models** | The same, per provider and model |
| **Machines** | Calls made through [connected machines](../deploy/production.md#connected-portals), per machine. Production only |
| **Calls** | Every call, 50 to a page, newest first or costliest first, filterable by project, member, task, source, model, scan run or chat session |
| **Budgets** | Budgets, this month's crossings and the unpriced warning. See [Budgets](#budgets-and-the-hard-stop) |
| **Prices** | The price table and your overrides. See [Prices](#prices-and-overrides) |

Click a row in a breakdown to open the Calls tab filtered to it. A call row shows its time, project,
who (production only), what it was (**Chat**, **Describe**, **Rationale card** or **Search embeddings**), model, tokens and
cost, and links to the **Scan** or **Chat** it belongs to. Another member's chat reads "Chat (another
member)" and does not link. Every Calls filter applies as soon as you change it (the Model box waits
until you stop typing), and a filter that came from a link shows as a chip: "This scan: Full rescan -
9 Oct 2026, 14:02" or "This chat: <the chat's title>". Click the chip to clear it. **Clear filters**
resets every filter, the chips and the sort at once; the range stays.

On a phone the tab strip becomes a menu, and each table stacks into one card per row. A month with
nothing in it draws no chart and says "No LLM usage this month yet".

!!! note "Triggered is not benefited"
    Every figure is split into **interactive** (chat, generating a rationale card, agents, the lazy
    backfill) and **scans started** (a full rescan, Describe core or Describe all). A call is attributed to whoever
    **triggered** it, not whoever benefits from the result: one admin starting a Describe all pays for
    descriptions the whole team reads. The Members tab is accounting, not a ranking.

### Export

Every table has a **CSV** button. On Calls it exports one row per call; with a breakdown open, it
exports that breakdown. The file respects the range and filters, and is named like
`whygraph-usage-<org>-<group>.csv`. An export stops at **50,000 rows**: the response carries the
header `X-WhyGraph-Truncated: 1`, the file ends with the line `# truncated at 50000 rows`, and the page
tells you to narrow the range or add a filter. A cell that starts with `=`, `+`, `-` or `@` is
prefixed with `'` so a spreadsheet does not run it.

## Who triggered a call

| Trigger | Attributed to |
|---|---|
| Chat, Explorer **Generate**, the lazy backfill | The person using it |
| A full rescan, **Describe core** or **Describe all** | The person who started it. When requests merge, the first person who asked for analysis; when a queued core run is widened (to all by a Describe all or a Full rescan, or to include large commits' file changes by a Describe core with them), the person who widened it |
| A connected machine's agent | The connection's owner, with the connection and machine name |
| A webhook, reconcile, hook or catch-up scan | **System** |
| A [search index](#search-embeddings) update after a save of the project's Search section, or **Update index** | The person who saved or pressed it |
| A search index update that a scan end or a search started | **System** |
| The embedding of a search's words | The person whose chat searched; for a coding agent's [history search](../reference/mcp.md#whygraph_search_history), the local user (source MCP), or on a platform the connection token's user (source agent) |

**System is nearly empty by design.** Webhook, reconcile, hook and catch-up scans are structure-only
(git history and the CodeGraph index, no LLM), so they cost nothing. System appears as a member row
(filter `member=system`) only if something unattended ever calls a model. The one such caller is the
search index of a project in semantic mode: it embeds the new commits after a scan, with nobody at
the keyboard.

In local mode there is one user, and the calls are simply "you": the Calls tab has no Who column,
and the top budget is called the **Portal budget** (the **Organization budget** in production).

!!! info "Production: members and My usage"
    On a [production](../deploy/production.md) portal **owners and org admins see everyone**, and the
    organization's **Members** tab lists each person, with a drill-down page per person: cost over
    time, and by project, task and machine, with their most expensive calls. The **Members** page
    shows a "this month" figure per person, and a project's Access section shows what each person
    spent on it. Platform administrators reading an organization through a grant see the same, read-only.
    The platform's own dashboard adds the instance-wide view: spend per day by provider and the top
    organizations by spend (see [Platform administration](../deploy/administration.md#dashboard)).

    **A member sees only their own usage**, on **My usage**: the **Usage & cost** item in the sidebar,
    and a summary of each organization on the **Account** page. The server forces the view to the
    caller; there is no filter to widen. Someone who later loses access to a project still sees their
    own past rows for it, by name, without a link. A removed member's rows stay, labelled with the
    name they had.

    **Machines** has one row per connected machine. Calls that did not come through one (chat, the
    Explorer, scans) are grouped as **Portal**. A connection that has since been deleted shows its
    machine name, or **Unknown machine** when even that is gone.

## Search embeddings { #search-embeddings }

A project in [semantic search mode](../guide/search.md#search-modes) calls an embedding provider. Every
such call is a row with the task `embed`, shown as **Search embeddings** in the task filter, on the
Calls tab and on the project's Overview.

| Call | When | Source | Attributed to | Subject |
|---|---|---|---|---|
| Index update | One row for each batch of at most 64 commits | `scan` (counted under **scans started**) | The member who saved the Search section or pressed **Update index**; **System** when a scan end or a search started it | `search-index` |
| Search | One row for each semantic search, from the chat assistant or an agent's history search | `chat` (counted under **interactive**), `mcp` (the local `whygraph_search_history` tool) or `agent` (a search through a linked machine's connection) | The person whose chat or connection searched | `search-query`, never the words of the search |

An embedding row has input tokens only: there is no output, cache or reasoning figure. The bundled
table prices OpenAI's `text-embedding-3-small` and `text-embedding-3-large`, and
`openai/text-embedding-3-small` on OpenRouter; when OpenRouter's answer carries its own cost, that
cost is used. Ollama and every
other model are **unpriced** unless you add a [price override](#prices-and-overrides), and the
[custom-endpoint rule](#custom-endpoint-pricing) applies as for every other call.

**Budgets apply.** An embedding call counts against the organization's and the project's budget, and
against the member's when a member is charged. A System row counts against the organization's and
the project's only. When a [hard stop](#the-hard-stop) is reached, an index update ends before its
next batch, and a search answers by keyword and says so; neither fails a chat turn that is already
running. The vectors already written stay.

A save of the organization's defaults starts no call. Each project that inherits semantic mode
builds its index at its own next scan or search, under its own budget.

## Budgets and the hard stop

A **budget** is a monthly amount in US dollars, set by an owner or admin on the Budgets tab. It can
cover:

- the **organization** (in local mode, the whole portal);
- one **project** (also from its Settings, under **Usage**);
- one **member**, or every member by default, with personal overrides. Production only.

A project, member default or member budget cannot exceed the organization's (`422 budget_above_org`),
and the organization's cannot be set below an existing one underneath it (`409
budget_below_children`, which lists them). An amount is above 0 and at most 1,000,000. A call counts
against every budget that covers it; unpriced calls count against none.

An **admin cannot set or remove their own member budget or an owner's**, since that would cap the
person doing the capping. Owners can set anyone's.

A budget alone only **alerts**. Turn on its **hard stop** to enforce it.

### The hard stop

When a hard-stopped budget is used up, **LLM spend stops for everyone it covers** until the month
resets or someone raises it:

- an **organization** budget covers the whole organization, owners included;
- a **project** budget covers everyone on that project;
- a **member** budget covers that person in every project.

Those people behave like a Viewer for LLM spend: no chat, no new rationale card, no Describe core, Describe all or
other full scan. **Everything else keeps working**: the Explorer, evidence and every already-written
description or card, MCP reads, quick scans (git and CodeGraph, no LLM), and **Cancel**, which is never
blocked.

Work already in flight stops at its next step:

- a **chat** turn stops before its next round, and its last message says "This chat has reached its
  monthly budget. You can still read everything that's already generated.";
- the lazy **backfill** stops before the next commit;
- a **running full scan** is cancelled as soon as a call crosses the cap. The run shows "Stopped:
  monthly budget reached", and the descriptions already committed are kept;
- a **queued** full scan that is blocked when it comes to run is downgraded to a structure-only scan
  rather than cancelled, so a merged webhook still gets its update. The run shows "LLM phase skipped:
  monthly budget reached".

A call already sent to the provider finishes, so spend can overshoot by the calls in flight (at most
`[analyze].max_workers` for a scan or for one rationale card, plus the card itself, and one
anywhere else).

Everything the stop refuses answers **`403 budget_exceeded`** with a `scope` of `org`, `project` or
`member`. The notice on the project's pages, in Chat and beside **Generate rationale** says whose
budget it is. On the project's pages and in Chat it also says when the month resets and what to do:
**Review budgets** for owners and admins, "Ask an owner or admin to raise it" for everyone else, and
**Raise it in Budgets** in local mode. On the Budgets tab a spent budget carries a **Stopped** pill
when its hard stop is on, and a **Budget reached** pill when it only alerts. If a person is both a Viewer and over a budget, the Viewer notice wins, since the role
is permanent.

### Alerts

Each budget is checked against **50, 75 and 100%** as spend is added:

- **Banners.** Every banner sits in one stack above the page (the welcome note, the instance-admin
  note, then the budget banner) and links to **Review budgets** (owners and admins) or **My usage**
  (members). Owners and admins see one on Usage & cost and the Projects page, naming the organization
  (in local mode, "This portal") and any project at or over 50%. A member sees their own budget at each threshold on every page.
  The percentage is your actual spend, not the threshold it crossed.

    | Level | Tone | Dismiss for the month |
    |---|---|---|
    | 50% | info | Yes |
    | 75% | warning | Yes |
    | 100%, **no hard stop** | warning: "Spending continues: this budget has no hard stop" | Yes |
    | 100% with the **hard stop** | warning, with a **Stopped** pill, the amount and the reset day ("Resets Nov 1") | **No** |

    A dismissed level stays gone for the month in this browser, and a higher level shows again. A
    budget that becomes hard-stopped shows its banner even if its 100% was dismissed while it was
    soft. On a stopped project's pages the notice is the one banner (Chat shows the same words in
    place of its composer instead), says what still works, and tells a member to ask an owner or
    admin to raise the budget.
- **Once a month.** Each threshold fires **once per budget per month**. Raising a budget does not
  re-arm a threshold already crossed, though the banners always show the live percentage. A budget
  deleted and set again is new, and can fire again. Lowering a budget below the spend counts as a
  crossing.
- **The Budgets tab** lists this month's crossings, because admins cannot read the audit log.
- **Audit events** on a production portal: `budget_threshold_crossed`, `budget_hard_stop_engaged` (at
  100% with the hard stop), `budget_set`, `budget_removed`, `price_override_set` and
  `price_override_removed`. See [the security event log](../deploy/production.md#the-security-event-log).
- If the month had unpriced calls, the tab warns that they are not counted toward budgets.

Nothing is sent outside the portal: no email, no Slack, no webhook.

## Prices and overrides

WhyGraph ships a price table with each release (the Prices tab shows its date) for the Anthropic,
OpenAI, DeepSeek and OpenRouter models it knows (DeepSeek at its peak rates; OpenRouter at the prices it lists), per million tokens: input, output,
cache reads and cache writes. An embedding model has an input price only. An owner or admin can **override** the price of any provider and model
for their organization (to match a negotiated rate, to price DeepSeek at its off-peak rate or a
custom-endpoint model, or to correct a model the table lacks), and **revert** it to the bundled
value. Overrides apply to calls made **from then on**: past rows keep the price they were written
with. The first-scan estimate on a project uses the same table and your overrides, and says "your
organization's prices" when an override applied.

## What a card costs at each depth { #depth-estimate }

In a project's **Settings**, the info button beside **Depth** opens a panel that compares the
levels and shows an estimate of the price of one card at each, for the project's rationale model.
It is computed from the prompt a card would send for a sample of the project's most-referenced code,
with **no model call**, so it costs nothing and is cached per project and `HEAD`. It also says what a
commit without a description yet costs to describe, once. Without a pinned rationale model it uses
the one recent cards were served by, and says "Price unknown" when there is none.

A card at either level is one model call, recorded as one usage row against the project's
[budget](#budgets-and-the-hard-stop).

## Agent calls that count as failed

The call counters of [Agent activity](agents.md#agent-activity) are separate from this ledger: they
count calls, never money. Three rules about the note tools:

- A `whygraph_propose_note` call refused with `note_limit` (a cap on agent proposals), `note_invalid`
  or `note_unsupported` counts as a **failed** call on purpose, so an agent that keeps hitting the cap shows
  as an error rate in the Overview. A reading of a note that does not exist (`whygraph://note/{id}`
  answering `not_found`) is counted as a failed call too, like the other resources.
- A `whygraph_rationale_brief` call that finds no evidence for new code but returns the notes written
  about it counts as **successful**.
- The Chat assistant's per-turn limit of two suggestions is **not** a failure: the third
  `propose_note` or `suggest_preference` of a turn is declined with a plain answer and counts as a
  successful tool call. A `note_invalid` refusal in Chat is a failed call like any other. Chat never
  gets `note_limit` as a tool result: the caps are checked when the user clicks **Save for the team**,
  which is not a tool call.

Neither tool records a usage row: proposing and reading notes never call a model.

How many cold cards an agent gets per hour under the default limits is described under
[Agent limits](../deploy/production.md#agent-limits).

## Retention and deletion

Calls are kept for **400 days** and then deleted, like the audit log. Budget crossings are kept for
13 months. **Deleting an organization permanently removes its usage history, budgets and price
overrides at once**, regardless of retention (an owner's delete only hides the organization, and a
platform administrator can restore it with its usage). Removing a project or a member does not: their
rows stay, labelled with the name they had, until retention deletes them.

## Under the hood: the API

The page uses the portal's own API, which is not a stable public contract. For reference, all routes
need a signed-in session (in local mode, the portal's own page).

| Route | Returns |
|---|---|
| `GET /api/usage`, `GET /api/usage/calls`, `GET /api/usage.csv` | The organization's totals, daily series and breakdowns (`group` is `project`, `member`, `task`, `model`, `source`, `machine` or `day`), the call list and the export. Needs `org.usage` |
| `GET /api/usage/me`, `/api/usage/me/calls`, `/api/usage/me.csv` | The same, forced to the caller. Production |
| `GET /api/projects/{slug}/usage` | One project's totals and, in production, each member's share. Project admins |
| `GET /api/account/usage` | The caller's month in each organization. Production |
| `GET /api/budgets` and `PUT` / `DELETE` on `/api/budgets/org`, `/api/budgets/member-default`, `/api/budgets/members/{uid}`, `/api/projects/{slug}/budget` | Budgets, alerts, spend. Writes need an owner or admin |
| `GET`, `PUT`, `DELETE /api/prices` | The price table and overrides |

Filters are `from`, `to` (`YYYY-MM-DD`, `to` exclusive), `project`, `member` (a member id, or `system`),
`task` (`analyze`, `rationale`, `chat` or `embed`), `source`, `model`, `scan_run`, `chat_session`, `sort` (`time` or `cost`) and `before` (the
cursor `next` returned). A bad value is a `422` (`bad_date`, `bad_range`, `range_too_long`,
`bad_filter`, `bad_group`, `bad_sort`, `bad_cursor`). A report that takes too long answers **`503
usage_timeout`**: narrow the range and retry. Money is a JSON number in US dollars; token counts are
`null` when no row in the set reported them.
