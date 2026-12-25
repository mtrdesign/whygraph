# Searching the history

Two things search a project's history by topic: the [Chat assistant](chat.md)'s `find_changes` tool,
and coding agents through the MCP tool
[`whygraph_search_history`](../reference/mcp.md#whygraph_search_history). Both use the search modes
on this page. How the keyword ranking works, and what each caller returns, is described under
[Searching the history](chat.md#searching-the-history) in the Chat guide.

The search modes are about **commits**. Chat's `find_discussions` tool searches what was said in pull
requests and issues, and it is keyword search in every mode: discussions are never embedded, and no
provider is called. See [Searching the discussions](chat.md#searching-the-discussions).

## Search modes { #search-modes }

A project searches its history in one of two modes. An admin chooses the mode in **Settings > Search**.

| Mode | How it finds a commit | Needs | Sends |
|---|---|---|---|
| **Keyword (BM25)**, the default | By the words of the question, ranked as [described in the Chat guide](chat.md#searching-the-history) | Nothing: no provider, no key, no cost | Nothing |
| **Semantic (RAG)** | By the words **and** by meaning: the question and every commit become vectors, and the nearest commits join the keyword list | An embedding provider: OpenAI, OpenRouter or Ollama | Commit text and each question, to that provider |

Keyword search is always on. In semantic mode it is one half of every result, and it answers alone
whenever the vectors cannot take part.

**Which one to choose.** Semantic mode helps most when a question is worded differently from the
commit text: "users are logged out after a refresh" against a commit that says "clear the session
token on reload". Keyword mode is exact for identifiers, file names and issue numbers, and semantic
mode keeps that, because the keyword list is part of it. Semantic mode costs one small provider call
for each search, and one for each batch of commits when the index is built. Start with keyword mode,
and switch when the assistant often misses a commit that you can find by reading the log.

### Switch a project to semantic mode { #semantic-setup }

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

### What happens after the switch { #semantic-index }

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
  the first scan, a GitHub activity run (GitHub data only), or a full scan that a budget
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

### What is sent to the provider { #semantic-data }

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

### When the provider fails { #semantic-fallback }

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
and the substring search answered (see [the Chat guide](chat.md#searching-the-history)). In semantic mode the same
problem is reported as `"keyword_fallback": "index_error"`.

An index update that fails leaves the vectors it already wrote. After a failed update, searches start
no new one for 10 minutes; a save of the Search section or **Update index** starts one at once.
