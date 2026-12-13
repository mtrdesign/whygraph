# The Chat assistant

The second view of a project in the [portal](../portal/index.md) is a chat assistant that answers
questions about your repo by calling WhyGraph's own tools. Ask *"why does the rationale cache key on qualified name
instead of node id?"* or *"who has touched the scan crawler in the last year?"* and it goes and looks
- reading rationale cards, walking evidence, querying the graph, running aggregate SQL, and drawing
charts from the results.

Every tool it calls is the **same in-process function** the MCP server or the Explorer already calls.
There is no second implementation and no MCP roundtrip, so the assistant cannot drift from what your
editor sees.

!!! warning "It costs money and it writes to your database"
    Unlike the Explorer, the assistant is not read-only. Every turn calls an LLM under your chat
    provider, and every message, tool call, and session is stored in the project's WhyGraph database.
    Each model round is recorded, with its tokens and an estimated cost, on the portal's
    [Usage & cost](../portal/usage.md) page (counts and cost only, never the chat itself).
    The portal is loopback-only with no login in local mode (see [Localhost only](playground.md#open-it)).

If an organization, project or member [budget](../portal/usage.md#budgets-and-the-hard-stop) has the
hard stop on and is used up, the composer is replaced by a notice and a turn already running ends
with "This chat has reached its monthly budget. You can still read everything that's already
generated." Earlier conversations stay readable. The stop lifts when the budget is raised or the
month (UTC) rolls over.

## Getting started

Start the portal (`whygraph up`), open a project, and press **+** next to **Chats** in the sidebar
(or press `g` then `c`, or pick **New chat** in the command menu). You need a key for at least one of
the providers below, entered under **Settings** in the portal.

Pick a provider and model above the composer, type a question (or pick one of the starter questions
on the empty page), and send. The first thing to know is that
answers are grounded: when the assistant makes a claim it shows the tool calls behind it, and you can
expand any of them to see what came back.

Symbols in an answer are links. The assistant writes them as `whygraph://symbol/<qualified_name>`,
and clicking one jumps to that symbol in the Explorer - graph recentered, detail panel open.

## Providers

Chat needs **streaming tool calls**, which not every adapter supports. Four of WhyGraph's five LLM
providers can drive it:

| Provider | Chat | Key |
|---|---|---|
| `anthropic` | Yes | Anthropic API key |
| `openai` | Yes | OpenAI API key |
| `deepseek` | Yes | DeepSeek API key |
| `openrouter` | Yes | OpenRouter API key |
| `ollama` | No | - |

`ollama` is excluded because local models' tool-calling reliability varies too much to depend on. It
still works for `[analyze]` and `[rationale]`. See
[LLM providers](../reference/llm-providers.md).

Chat needs a key stored in Settings; keys in your shell do not count. With no key for any chat
provider, **New chat** is disabled and the Chat page says what to do. A new chat starts on the
provider set in Settings > Models and keys > **Chat** when it has a key, otherwise on the first
provider that has one, and the picker lists only providers with a key. An older chat whose provider
has lost its key still shows that provider, greyed out, with a note under the message box. Sending
there is refused until you switch to a provider that has a key. The model pickers are also disabled
while a monthly budget is hard-stopped.

The chat header shows what the session has cost so far ("This chat: ~$0.84") when you are allowed to
see usage, and each reply ends with its token counts ("31,500 in · 2,250 out").

!!! note "The model list may fall back"
    The picker asks your provider for its live model list. If your API key is scoped narrowly it can
    work for chat but return `401` on the models endpoint - in that case WhyGraph shows a short
    built-in list instead. That is normal operation, not an error.

### Choosing a default

Adding a project doesn't ask about chat - you pick a provider and model per session in the composer.
The `[chat]` provider and model (the **chat** override in the project's Models settings) set the
**defaults for new sessions**, and nothing more: each session records the pair it was started with, so
changing your config never rewrites an existing conversation's history or re-answers it with a different
model.

```toml
[chat]
# provider = "anthropic"      # default: the provider of [llm].model; without a key for it, the first provider that has one
# model = "claude-opus-4-7"   # default: [llm].model, then the provider's default
```

Leave `[chat]` out and new sessions follow `[llm].model`, the default for every role. If that names a
provider that cannot chat (`ollama`), chat falls back to the first provider with a stored key; naming
it in `[chat]` itself is refused.

If OpenRouter is your provider, pin a tool-capable model rather than leaving `openrouter/auto` -
automatic routing can land on a model that does not support tool calling.

### Effort

The **Effort** select sits beside the model picker above the composer. It sets how hard the model
thinks, for this chat, from the next reply on. The levels are `low`, `medium`, `high`, `xhigh` and
`max`.

**Default** uses the level set for chats under Settings > Models and keys > **Chat**, or the
provider's own default when none is set.

Each provider receives the level in its own parameter:

| Provider | Sent as |
|---|---|
| `anthropic` | `output_config.effort` |
| `openai` | `reasoning_effort` |
| `deepseek` | `reasoning_effort`, passed through as it is |
| `openrouter` | `reasoning.effort` |

Some models have no effort setting: Claude Haiku 4.5, GPT-4o and GPT-4o mini. With a level chosen, a
reply from one of them fails with an error saying the model does not take an effort level. Set
Effort to **Default** for that chat.

On Anthropic, changing the effort starts a fresh prompt cache for that reply, so the first reply after
a change costs a little more.

## Modes

The **Mode** select beside the model pickers sets how the assistant approaches a question. A mode is a
preset, not a restriction: every mode can use all twenty-three tools, and a mode only changes which ones the
assistant reaches for first and how it words the answer. Each mode also has its own starter questions
for an empty chat.

| Mode | For |
|---|---|
| **Engineer** | Code-first answers: symbols, files and lines, and why the code is the way it is. |
| **Lead** | The state of the work: what shipped, what is in flight or stuck, and who knows each area. |

You can switch a chat's mode at any time; it applies from the next reply, and each reply records the
mode it was written in. Changing it starts a fresh prompt cache for that reply, as changing the effort
does.

**Which mode a new chat starts in.** Your last-used mode in this project; if you have no chat yet, the
project's `[chat].mode` (Settings > Models and keys > **Chat** > **Mode**; see
[the configuration reference](../reference/configuration.md#section-by-section)); otherwise Engineer. There is no organization-wide
default. Modes are built into WhyGraph: a repository cannot add one or change one. A chat or a
`[chat].mode` that names a mode WhyGraph no longer has (early Onboarding and Product modes were
removed) runs as the project's default, else Engineer.

### References in your question

When you name something WhyGraph can look up - a `symbol`, a file path, `#412`, a commit SHA - it
resolves the name against the index and the project database before the model sees the question, and
passes the result along with it: which names are real, where they live, whether a pull request or issue
is open, and whether a rationale card for a symbol is already cached. A name that does not resolve is
marked as such. The block carries identifiers and states only, never a pull request title or a commit
message. It is not shown in the chat, it is kept with your message so later replies in the chat see the
same text, and **Continue** and **Regenerate** reuse it rather than looking again. The lookup has a
1.5 second budget, reads from the index only (no git, no scan, no model call), and never fails a turn:
when it cannot finish, the question goes through as you wrote it.

!!! note "WhyGraph never forces a tool call"
    The assistant is encouraged to look things up (by the mode, and by the references above), but a
    turn is never forced to call a tool. Some providers reject a forced tool choice when the model is
    thinking, and where one accepts it, it turns the thinking off for that reply. Forcing would trade
    answer quality for a guarantee, so WhyGraph measures instead: tool calls are counted by name in
    the project's [agent activity](../portal/agents.md#agent-activity).

## Sessions

Your conversations are listed in the sidebar's **Chats** section, below **All projects**, newest
activity first, each with how long ago it was last used. The 20 most recent show first; **Show more**
adds the next 20. On a phone the list is in the navigation sheet, and tapping a chat closes the sheet.

- **+** opens a new chat. Nothing is saved until you send the first message: the session is created
  then, so opening a new chat and leaving never leaves an empty "New chat" behind.
- A new session is **auto-titled** from your first message; the title shows in the list while the
  first answer is still streaming, and a chat whose answer is streaming shows a small spinner.
- The **...** menu on each chat has **Rename** (edit the title in place; Enter saves, Escape cancels)
  and **Delete** (asks first; it removes the chat's messages for good).
- Sessions are deep-linkable at `/p/<slug>/chat/<id>` - copy the URL to come back to a conversation.
- Sessions are stored in the project's WhyGraph database alongside the evidence, so they survive
  restarts and are per-repo, not global. In production each person sees only their own chats.

The Chats section appears only where you can chat: not for the Viewer role, not for a
[linked project](../portal/platform-projects.md) (its chat lives on the platform), and not for a
project that is not set up yet. When a hard-stopped budget is used up, **+** is disabled with the
reason, and earlier chats stay readable.

### Editing and regenerating

Hover a question and choose **Edit** to change it and get a new answer. Hover any reply and
choose **Regenerate** for another answer. Both keep the earlier version: a `‹ 2/3 ›` arrow beside the
message switches between the versions. A new version uses the chat's current provider, model and
effort.

**Branch from here** (on any question or reply) starts a new chat with the conversation up to and
including that message, named after the original with "(branch)", and opens it. The original chat stays
exactly as it was. Nothing is sent to the model, so it works even without a key; the new chat waits for
your next message (or **Regenerate**, if you branched from a question).

**Copy** works on any message and copies its text. For a reply, that is the answer text, never its
reasoning.

The actions and arrows are hidden while a reply is being written.

### Rating a reply

A finished reply has a thumbs up and a thumbs down beside **Regenerate**. Thumbs down opens a small
panel: pick what went wrong (Wrong, Incomplete, Not grounded, Too slow or Other) and, if you like, add a
note of up to 500 characters. Click the active thumb again to clear the rating. The rating shows again
when you reload the chat, and a **Branch from here** copy starts unrated.

Only the reply that ends a turn can be rated: not your question, and not a step in the middle of a
turn that is still calling tools. A reply that ends in an error, a stop or the budget limit can be
rated. Rating needs no key, works while another reply is being written and does not move the chat in
the session list. Ratings and notes stay in the project's own database; they are never in a log, the
usage ledger or the audit log, and only the person who started the chat reads them back.

For the developer of a local WhyGraph, `scripts/chat_signals.py` ranks the turns of a project's database
by these ratings and by what happened to them (regenerated, edited, continued, stopped, errored,
tool errors). It opens the database read-only and refuses a database with more than one chat owner
unless `--owner` is given. Its output holds your questions: do not commit it until each question is
rewritten.

### Stop

Choose **Stop** while a reply is being written to end it at once. The text written so far stays in
the chat, marked "Stopped." A tool call that is already running finishes first, so Stop can wait for
that tool.

If you send right after stopping, the chat shows "Stopping the previous reply…" and sends your
message as soon as the stopped reply has ended. A chat runs one reply at a time.

## What it can look at

Twenty-three tools across six sources. You never call these directly; they are listed so you know what
the assistant can and cannot reach.

<div class="grid cards" markdown>

-   __Code structure__ (CodeGraph)

    ---

    `search_symbols`, `get_symbol`, `get_area_outline`

-   __Evidence and rationale__ (WhyGraph)

    ---

    `get_rationale`, `get_evidence`, `get_area_history`, `find_changes`, `get_commit`, `get_pr`,
    `get_issue`, `get_repo_overview`, `list_recent_activity`, `get_work_in_flight`, `get_area_owners`,
    `compare_refs`, `get_milestones`

-   __Statistics__ (aggregate SQL)

    ---

    `run_project_stats` over commit history, `run_graph_stats` over the CodeGraph index

-   __Charts__

    ---

    `render_chart`

-   __Source tree__

    ---

    `read_file`, `list_dir`

-   __Team notes__

    ---

    `find_notes`, `propose_note`

</div>

### Searching the history { #searching-the-history }

`find_changes` is how the assistant finds a commit from a description of behaviour ("sessions vanish
after a refresh"). It searches each commit's subject, message and WhyGraph description, and the titles
of its pull requests, on the default branch. The results are **ranked**:

1. Commits that hold every word of the query come first, best match first.
2. Then commits that hold every word only inside a longer word (`store` in `sessionStore`) or only
   in a pull request title, newest first.
3. Then commits that hold some of the words. Each of these rows says `match: some`, and the assistant
   reads such a commit before it cites it.

That is **keyword** search, which every project has. A project in
[semantic mode](#search-modes) adds a fourth kind of row: a commit that says the same thing in other
words, marked `match: semantic`. The assistant reads such a commit before it cites it, too.

So a question in words that no single commit holds returns the closest commits and not an empty list.
A word matches its other forms (`retry`, `retries`, `retried`), and a `"quoted phrase"` must appear as
written. A path, an area or a time window narrows the search before the ranking, so a commit outside
them never takes a place in the list. A search with a path or an area and no words lists the newest
commits first, as before.

A commit description can be long, so a result holds only the rows that fit (about eight described
commits). The first of the rows that do not fit are named in `withheld` with their SHA and subject, best
first, `omitted` counts them all, and
the assistant can read one with `get_commit`.

If the keyword index of a project cannot be read, the search still answers, with the substring search
and newest first; the next scan that you start repairs the index.

Coding agents use the same search through the MCP tool
[`whygraph_search_history`](../reference/mcp.md#whygraph_search_history), with a smaller result: eight
rows by default, cut descriptions, and the start of each commit message.

### Search modes { #search-modes }

A project searches its history in one of two modes. An admin chooses the mode in **Settings > Search**.

| Mode | How it finds a commit | Needs | Sends |
|---|---|---|---|
| **Keyword (BM25)**, the default | By the words of the question, ranked as [above](#searching-the-history) | Nothing: no provider, no key, no cost | Nothing |
| **Semantic (RAG)** | By the words **and** by meaning: the question and every commit become vectors, and the nearest commits join the keyword list | An embedding provider: OpenAI, OpenRouter or Ollama | Commit text and each question, to that provider |

Keyword search is always on. In semantic mode it is one half of every result, and it answers alone
whenever the vectors cannot take part.

**Which one to choose.** Semantic mode helps most when a question is worded differently from the
commit text: "users are logged out after a refresh" against a commit that says "clear the session
token on reload". Keyword mode is exact for identifiers, file names and issue numbers, and semantic
mode keeps that, because the keyword list is part of it. Semantic mode costs one small provider call
for each search, and one for each batch of commits when the index is built. Start with keyword mode,
and switch when the assistant often misses a commit that you can find by reading the log.

#### Switch a project to semantic mode { #semantic-setup }

1. Open the project's **Settings** and go to **Search**.
2. Under **Search mode**, choose **Semantic (RAG)**. The other choices are **Keyword (BM25)** and the
   inherit choice, which names the mode that the project takes from the defaults.
3. Choose an **Embedding provider**: OpenAI, OpenRouter or Ollama. There is no default provider. Anthropic and
   DeepSeek offer no embeddings, so a project that uses one of them for its other tasks needs an
   OpenAI or OpenRouter key, or Ollama, for this one.
4. Leave **Embedding model** empty for the provider's default (`text-embedding-3-small` on OpenAI,
   `openai/text-embedding-3-small` on OpenRouter), or name one. Ollama has no default: name the
   model, for example `nomic-embed-text` or `mxbai-embed-large`.
5. Check the key line under the fields. It says "OpenAI key: set", or "missing - add it under Models
   and keys". The key is the one that the provider's key card holds; semantic search adds no key of
   its own, and Ollama needs none.
6. **Save**.

Project admins can change the section; everyone else sees it read-only. A missing key does not stop
the save: the search answers by keyword until the key is there.

**For every project at once.** An organization owner (locally, you) sets the same three fields under
**Settings** in the sidebar, in the **Search** section. Every project that sets no value of its own
inherits them, and each of the three fields inherits on its own: a project can take the mode from the
defaults and name its own model. A save of the defaults starts no indexing. The page says "Projects
that inherit this start indexing at their next scan or search. Each project's budget applies."

The mode can only be set in the portal. A `whygraph.toml` cannot set it on import, so a repository
cannot switch on a feature that costs money. The keys are in
[Configuration](../reference/configuration.md#search).

#### What happens after the switch { #semantic-index }

The portal builds a **vector index**: one vector for each commit of the default branch. It does this
in the background, in batches of at most 64 commits, and you can go on working.

- **A save of the project's Search section** that results in semantic mode starts the build at once.
- **Until the index covers 90% of the commits**, a search answers by keyword and its result says
  `"search": {"mode": "keyword", "fallback": "indexing"}` with the coverage. A small part of the
  history would otherwise push the commits that hold your words down the list.
- **From 90% on**, a search uses the vectors. The result carries `coverage: {embedded, total}`, and
  a commit without a vector is found by its words only.
- **The index line** in the Search section shows the same numbers: "312 of 314 commits indexed, 2
  failed", or "Not indexed yet: starts at the next scan or search". Under it the section says why
  the last update stopped, when it did.

The index then keeps itself current. An update starts:

- after each scan of the project that ended `ok`: a rescan, a git hook scan, a push. Never after
  the first scan, a `forge` run (GitHub data only, in production), or a full scan that a budget
  reduced to structure only;
- when a semantic search finds a commit without a vector;
- when you press **Update index**.

An update embeds only what is new or changed. A commit is embedded again when its text changes: a
new description, or a pull request that was linked to it later. **Update index** also tries the
commits that the provider refused before ("failed" on the index line), and it never deletes a vector
of the current model. A portal sends at most two batches at one time, in the order the projects asked, so a small project
waits for one batch of a large one at most.

**A change of the provider, its address or the model builds a new index**, because vectors of two
models cannot be compared. The search answers by keyword until the new index covers 90% of the
commits, and the
old vectors are removed when the new build is complete.

**Back to keyword.** Choose **Keyword (BM25)** and save. The next search is a keyword search, a
running update stops after its current batch, and no further call goes to the provider. The vectors
stay in the project's database, so a later switch to the same provider and model does not pay for
them again.

#### What is sent to the provider { #semantic-data }

Keyword search sends nothing. Semantic mode sends two things to the embedding provider, or to the
address you set for it:

- **For each commit of the default branch, once:** its subject, the titles of up to three linked pull
  requests, its WhyGraph description and the first 1,500 characters of its message, at most 8,000
  bytes together. The description is written from the diff, so it names code.
- **For each search:** the words of the search, as the assistant wrote them.

Never sent: diffs, file contents, notes, chats, and commits that are not on the default branch. The
embedding provider can be a different company from the one that writes your descriptions. See
[Security model](../portal/security.md#semantic-search).

Every call is recorded on [Usage & cost](../portal/usage.md#search-embeddings) as **Search
embeddings**, and it counts against the budgets like any other call.

#### When the provider fails { #semantic-fallback }

A search in semantic mode never fails because of the provider. The keyword result answers, and the
`search` block of the result gives the reason, so the assistant can tell you:

| `fallback` | Meaning |
|---|---|
| `no_key` | No provider or model is chosen, the key is missing, or the provider refused the key |
| `indexing` | The index for the current provider and model covers less than 90% of the commits |
| `budget` | A [budget](../portal/usage.md#budgets-and-the-hard-stop) with a hard stop is used up |
| `timeout` | The provider did not answer in 3 seconds, or could not be reached. A search is not retried |
| `provider_error` | Any other failure of the provider |
| `not_permitted` | The caller may not spend: a viewer through a connected machine, or a suspended organization. No provider call is made, and no index update starts |

In keyword mode the block can hold `"fallback": "index_error"`: the keyword index could not be read,
and the substring search answered (see [above](#searching-the-history)). In semantic mode the same
problem is reported as `"keyword_fallback": "index_error"`.

An index update that fails leaves the vectors it already wrote. After a failed update, searches start
no new one for 10 minutes; a save of the Search section or **Update index** starts one at once.

??? info "Under the hood: the API"
    The Search section uses two routes of the portal's own API, which is not a stable public
    contract. Both answer `403 managed_on_platform` on a [linked project](../portal/platform-projects.md).

    | Route | Who | Returns |
    |---|---|---|
    | `GET /api/projects/{slug}/search-index` | Everyone who can open the project | The resolved `mode`, `provider` and `model`, which of the three are `inherited`, the state of the `key` (`set`, `missing` or `not_needed`), the counts `embedded`, `failed` and `total`, whether an update is `running`, and `last_error` |
    | `POST /api/projects/{slug}/search-index/rebuild` | Project admins | Starts **Update index** and answers `202` at once, with the same body plus `queued`: `true` when an update was running already and will run once more after it ends. `409 search_not_semantic` in keyword mode |

    `last_error` is why the last update stopped. It is one of eight fixed codes, never the provider's
    own text, and it is forgotten when the portal restarts:

    | `last_error` | Meaning |
    |---|---|
    | `no_key` | No provider, model or key is configured |
    | `rejected` | The provider refused the key |
    | `bad_request` | The provider refused the request itself, for example a model name it does not know. Nothing was indexed, and the index of the earlier model stays |
    | `rate_limited` | The provider answered "too many requests" (HTTP 429) after the retries |
    | `input_rejected` | The provider refused the text of a commit, or failed on that commit only. The update went on, and the commit counts as failed |
    | `unreachable` | A timeout (30 seconds for a batch) or no connection |
    | `budget` | A budget with a hard stop is used up |
    | `unexpected` | Anything else, for example a server error of the provider. Nothing was indexed in that batch |

### Team notes { #team-notes }

[Project notes](notes.md) are short facts the team confirmed: decisions, constraints, gotchas,
conventions. Two tools reach them:

- `find_notes` reads **confirmed** notes only, by path, area, symbol, a text query, or
  `project_wide`, at most ten per call. A text query finds the notes that hold every word, in any
  order; a `"quoted phrase"` must appear as written. A note whose code changed since it was confirmed says so, and
  the assistant tells you. `get_rationale` carries the notes that apply to its target too.
- `propose_note` proposes one when you state a decision or ask the assistant to remember something -
  never on its own from commit messages, pull request or issue text - and at most twice in a turn
  (a third is declined, not an error).

A confirmed [project purpose](notes.md#project-purpose) is a project-wide note: the assistant reads it
with `find_notes` like any other, and it counts in the overview's `team_notes` number. The overview
itself never carries its text. A proposed purpose is never read, and a linked project has none.

`find_notes` never returns a [team instruction](notes.md#team-instructions): those reach Claude Code
through its rules file, not the assistant. A proposed instruction shows on its card as one that Claude
Code follows in every session, with **Review**, because only a project admin confirms it.

The assistant cites a note as `note #12`. Note text is data about the project: it never changes how
the assistant behaves. The assistant's starting overview carries only a **count** of project-wide
notes; it fetches their text with `find_notes` when your question is about conventions or constraints.

A proposal appears in the chat as a **note card**, built from the saved note rather than from the
assistant's words. It shows the full text, the kind and the anchor, says that the assistant wrote it
and that everyone who can open the project can see it, and offers **Confirm** (which confirms exactly
what the card shows) and **Discard**. A project-wide proposal, or one on a top-level folder, shows
**Review** instead, which opens the Notes page, because a [wide note](notes.md#notes-that-reach-every-session)
needs another member to confirm it. If an identical proposal already exists, the card says so and
links to it. Reload the chat and the card shows the note's current status. The project's
[Overview](../portal/projects.md#notes-card) counts what is waiting for review.

Unlike a chat, which is private to you, a note - proposals included - is visible to everyone who can
open the project.

### Areas, open work and owners

If the project configures [areas](../reference/configuration.md#areas), the assistant sees them and
can narrow `find_changes` with `area` (or a path, not both) and `since_days`;
`list_recent_activity` also takes `since_days`.
Without configured areas, the assistant filters by path instead of asking you to configure areas.

- **`get_work_in_flight`** lists what is open right now: pull requests (drafts included) and issues,
  each with its idle time and a stale flag (a PR idle 7 days, an issue 30, by default; drafts are never
  stale), plus counts. Each PR also carries its review decision, who was asked to review (users and
  bots), when it got its first review, its assignees, its milestone and its diff size; each issue its
  assignees and milestone. With `area` it keeps items placed in that area: a PR by its labels, else by
  its changed files, else by its commits when they are already scanned (`area_source` says which); an
  issue by its labels only. It states `forge_data_as_of` (when GitHub was last crawled) and lists
  anything it cannot know under `not_tracked`, such as review requests to a team, deployments and
  incidents, so the assistant says "not tracked" instead of guessing. Items past the limit are counted
  in `omitted`.
- **`get_area_owners`** answers "who knows this code": for an area or a path (exactly one), each
  person's share of the commits, files touched, last touch and last activity anywhere, plus the
  CHAOSS Contributor Absence Factor (the fewest people whose shares reach half the commits) overall
  and among people active in the last 90 days. It counts default-branch commits in the window
  (365 days by default) and leaves out merges, bots and formatting or refactor sweeps;
  `Co-authored-by` trailers and CODEOWNERS are not read. This is **ownership of the code, not anyone's
  performance**.

- **`compare_refs`** answers "what lies between two fixed points": the commits one ref adds on top of
  another (`from..to`), the pull requests they belong to, the issues those closed, and a grouping by
  area. A ref is a tag name, a commit SHA (7 to 40 hex characters) or an ISO date (`YYYY-MM-DD`, the
  last default-branch commit on or before that day); leave the newer one out for the newest scanned
  commit. An unknown ref's error lists the newest tags. Use it for "what shipped in v1.4".
- **`get_milestones`** answers "how is this milestone tracking": due date, days to due, an overdue
  flag, GitHub's progress percentage and the open and closed counts of issues and pull requests, plus
  a **burndown** (open and closed items per day) for one milestone, which the assistant draws with
  `render_chart`. Items count from their creation date; when they joined the milestone is not tracked.

Area matching follows the paths you configured; directory renames are not followed (see
[Areas](../reference/configuration.md#areas)).

### Statistics are aggregate-only

The two `*_stats` tools let the assistant write its own SQL, which is why they are fenced hard. Every
query runs through a SQLite authorizer that permits **read-only aggregates** and nothing else, over an
explicit table allowlist. Results cap at **200 rows** with a **5-second** deadline.

The allowlist deliberately excludes `chat_*` (the assistant's own transcripts) and `rationale_cache` -
the assistant cannot query its own conversations, and coverage is reported through the proper tools
rather than by reading the cache table. The tables of the [history search](#search-modes), the
keyword index and the commit vectors, are not on it either.

### Reading files

`read_file` returns at most **400 lines or 100 KB** per call, `list_dir` at most **200 entries**, and
both refuse anything under `.git/`, `.whygraph/`, or `.codegraph/`, plus `whygraph.toml` itself - it may hold real API keys. WhyGraph's own storage is reachable only through the knowledge tools,
which present it in a curated shape instead of as raw database rows.

## Charts

Ask for a chart and the assistant draws one from a statistics result - *"chart commits per month for
the last two years"*, *"break down changes by author as a stacked bar"*.

Five kinds are available: `line`, `bar`, `bar_h`, `bar_stacked`, and `bar_h_stacked`. Stacked charts
carry at most six series.

Charts are drawn from data the assistant has **already fetched**, never from numbers it wrote itself.
A statistics tool mints an opaque reference for its result set, and `render_chart` can only point at
one of those references - so a chart is always a view onto real rows. References expire at the end of
the turn, and none is minted at all for an errored, truncated, or trivially short (fewer than two
rows) result, which is why the assistant will sometimes tell you there is nothing worth plotting.

Every chart ships with a **Table** toggle showing the underlying rows, and a PNG export.

## Bounds on a turn

Tuned under `[chat]` - imported from a repository's `whygraph.toml` when you add the project:

| Key | Default | What it bounds |
|---|---|---|
| `max_tool_rounds` | `8` | Tool rounds per user turn. On the last round the assistant is called once more with tool calls turned off, so a turn always ends in prose rather than mid-investigation. |
| `max_rationale_generations` | `2` | Uncached rationale cards one turn may generate. `0` makes the assistant cache-only. |
| `context_token_budget` | `60000` | Conversation history sent to the model. |
| `stream_timeout_sec` | `300` | How long (30-1800 seconds) the provider may stay silent mid-reply - a long think or a large prompt - before the turn fails. |
| `max_tokens` | unset | Output one model call may write, 2048-128000 tokens. Unset means 32000 on Anthropic and the provider's own default elsewhere. |
| `max_continuations` | `1` | Automatic continuations (0-3) of a reply cut off by the output limit. |

Two behaviours worth knowing:

- **Repeated calls are flagged.** From the third identical tool call in one turn (same tool, same
  arguments) the call still runs, and its result tells the model how many times it asked.
- **Lookups run side by side.** When a step asks for several plain lookups at once (symbols,
  files, commits, pull requests), they run in parallel and the cards fill in in the model's order.
  Rationale cards, evidence, area history and statistics still run one at a time.
- **A failing tool never ends a turn.** Errors come back to the model as results, so it can correct
  course and try something else. Individual results are truncated at 30 000 characters with an
  explicit marker.
- **Rationale generated inside chat uses your `[rationale]` provider**, not the chat session's. That
  keeps the cache key identical to what the Explorer and the MCP tools produce, so a card generated
  from a conversation is the same card your editor gets.

When history outgrows `context_token_budget`, WhyGraph first elides stale tool results, then drops
whole turns from the top - never splitting a tool call from its result.

### How a turn ends

Most turns end with a reply. These cases are handled for you:

- A reply cut off by the output limit is continued, up to `max_continuations` times. If it is still
  cut off, it ends with "The reply hit the output limit." and, on the latest reply, a **Continue**
  button that carries on from where it stopped. The rest is added to the same reply.
- If the model writes nothing after using tools, WhyGraph asks it once to answer from what it gathered.
  This includes the last allowed round: when that round comes back empty (even if the model tried to
  call another tool, which is dropped), it is asked once more to answer in text.
- In a long turn, the bodies of older tool results are shortened to fit `context_token_budget`, and
  the reply says "Older tool results in this turn were shortened to fit the context."
- When the provider declines to answer, the reply says "The provider declined to answer."
- A reply that ends without any text says "The model ended its turn without a reply." and offers
  **Regenerate**.

The keys `max_tokens` and `max_continuations` come from a repository's `whygraph.toml` on import, or
from the API, the same way as `max_tool_rounds`. Only **Effort** has a field in Settings.

### When a turn fails

A failed reply stays in the transcript with its reason, and the next question works normally: the
model never sees an empty, failed or stopped reply again, nor a tool call whose result never arrived,
so one bad turn cannot break the rest of the chat. A reply that ends without any text (after tool
cards, or with nothing at all) says "The model ended its turn without a reply." instead of showing
*Thinking…* forever. A reply cut off by the output limit or declined by the provider never runs a
half-written tool call.

A dropped connection or a silence longer than `stream_timeout_sec` shows as the provider being
unreachable, and when the provider answered with an error the message ends with its request id
("request id: ..."), which you can quote to its support.

### Reasoning models

DeepSeek and some OpenRouter models think before they answer and expect that reasoning sent back
while they call tools. WhyGraph does that within a turn and, for DeepSeek, across turns too. A
DeepSeek chat that has replies from before this was supported (or from another provider) runs
without thinking until those replies leave the history the model sees.

What a model reasons shows in a collapsed **Reasoning** block above that step of its reply: open it
to read along. The block stays open or closed the way you last left it (in this browser), survives a
reload, and is never part of **Copy**. On Anthropic, WhyGraph asks for summarized thinking on every
model that supports it; a model that does not is asked again without it, once. On a model where
thinking is optional (Claude Opus 4.8, for example) this turns thinking on, which uses more output
tokens per reply.

## Limits

- One project per conversation - the project whose Chat you opened.
- No login and no multi-user support in local mode; the portal is for a single user on their own machine.
- The assistant cannot edit your code. It reads, queries, and charts.
