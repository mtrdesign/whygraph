# LLM providers

WhyGraph calls an LLM in three places. All three default to `[llm].model`, and each can override it:

| Role | Config | What it does |
|---|---|---|
| Analysis | `[analyze]` | Writes a per-commit description of the diff during a scan. |
| Rationale | `[rationale]` | Writes the five-section rationale card, for MCP, the Explorer, and chat. |
| Chat | `[chat]` | Drives the [chat assistant](../guide/chat.md). |

Five adapters ship. All five can fill the analysis and rationale roles; only four can drive chat,
because chat needs streaming tool calls.

A fourth, optional use is not a role: [semantic search](#embeddings) turns commit text into vectors
with an **embedding** model. Three of the five providers offer one.

In the portal you choose models and enter keys in the UI (Settings for every project, or per project);
the config sections below are the `whygraph.toml` form the portal imports once when you add a project. See
[Configuration](configuration.md#in-the-portal).

| Provider | Config section | Credential | Analysis / rationale | Chat | Search embeddings |
|---|---|---|---|---|---|
| `anthropic` | `[llm.anthropic]` | API key | Yes | Yes | No |
| `openai` | `[llm.openai]` | API key | Yes | Yes | Yes |
| `deepseek` | `[llm.deepseek]` | API key | Yes | Yes | No |
| `openrouter` | `[llm.openrouter]` | API key | Yes | Yes | Yes |
| `ollama` | `[llm.ollama]` | none (local) | Yes | No | Yes |

`ollama` is excluded from chat because local models' tool-calling reliability varies too much to
depend on.

## How a provider is configured

Two kinds of table, and they do different jobs. `[llm].model` and the **role** tables say *which*
provider and model to use; each `[llm.<provider>]` table says *how* to reach that provider.

```toml
[llm]
model = "anthropic/claude-opus-4-7"   # "provider/model" - the default for every role

[analyze]
model = "claude-haiku-4-5"            # override this role's model only

[llm.anthropic]                       # how to reach that provider - no model here
# api_key = "sk-ant-..."              # moved into the encrypted store on import
timeout_sec = 60
```

Leave a role's `model` unset and it uses `[llm].model`, or the provider's built-in default when that
is unset too. Set it to give that one role a cheaper or stronger model than the rest - a common setup
is a fast model for per-commit analysis and a stronger one for rationale. A role can also switch
provider, with `provider = "..."` or a `"provider/model"` value. The full precedence is in
[Configuration](configuration.md#choosing-models).

!!! note "`model` in `[llm.<provider>]` is deprecated"
    1.x set each provider's default model inside its `[llm.<provider>]` table. That still works
    through 2.x, with a deprecation warning, and is removed in 3.0 - move it to `[llm].model` (or a
    role's `model`). The same goes for a role-level `timeout_sec`: timeouts now live only in
    `[llm.<provider>]`.

In the portal, keys are entered under Settings and stored encrypted; they are write-only in the UI and
never written into your repository. Each provider has a key card there: project admins (and owners, on
the defaults) see when the key was last used and can **Test** it. A test asks the provider whether the
stored key works without spending tokens - Anthropic's, OpenAI's and DeepSeek's model listings, and
OpenRouter's key endpoint (its model listing needs no key, so it would prove nothing); a custom base
URL is tested at that URL. `ollama` has no key to test. Tests are limited to 10 per person and 60 per
organization an hour. A key in an imported `whygraph.toml` is moved into the encrypted store
and never read again. **Variables in your shell do not reach the portal.**

See [Configuration](configuration.md) for every key.

## Notes per provider

### `openrouter`

The model defaults to `openrouter/auto`, which routes your request automatically. That is fine for
analysis and rationale, but **not every routed model supports tool calling** - pin a specific
tool-capable model when using OpenRouter for chat. OpenRouter model ids contain a `/` themselves;
`[llm].model` splits only on the first one:

```toml
[llm]
model = "openrouter/anthropic/claude-sonnet-4"   # provider "openrouter", model "anthropic/claude-sonnet-4"
```

### `claude-cli` (removed)

Earlier builds had a `claude-cli` provider that ran the Claude Code CLI on a Claude subscription
token. It is gone: Anthropic's terms do not allow third-party tools to collect or store Claude
subscription credentials, or to route requests through Free, Pro or Max plan credentials (see
[Authentication and credential use](https://code.claude.com/docs/en/legal-and-compliance)). Use the
`anthropic` provider with an API key instead, or another provider such as `openrouter`.

A leftover `claude-cli` setting is dropped when the config loads, with a warning, so that role falls
back to the next layer or the default provider: an `[llm.claude_cli]` or `[llm.claude-cli]` table, an
`[llm].model` of `"claude-cli/..."`, a role's `provider = "claude-cli"` (with that role's `model`),
and a role's `model = "claude-cli/..."`.
Importing a repository whose `whygraph.toml` still has one lists it in the preview's warnings. The
portal no longer stores a Claude subscription token: upgrading deletes any it held and clears
`claude-cli` from its stored settings.

### `ollama`

Local models, no credential. Point it at your daemon:

```toml
[llm]
model = "ollama/llama3"

[llm.ollama]
# host = "http://localhost:11434"
timeout_sec = 120
```

Chat cannot use `ollama`; with `[llm].model` on Ollama, chat falls back to `anthropic`.

**From the portal**, `localhost` is the container, so set the Ollama host to
`http://host.docker.internal:11434` (under Endpoints in Settings) to reach a daemon on your machine. The
same name reaches any OpenAI-compatible gateway on the host: set the OpenAI base URL to
`http://host.docker.internal:<port>/v1`. Changing the OpenAI base URL clears the key stored for the old
one.

Timeouts default higher than the hosted providers because local inference is slower.

## Embeddings for semantic search { #embeddings }

A project in [semantic search mode](../guide/search.md#search-modes) embeds its commits and each
search with the provider and model of [`[search]`](configuration.md#search). Anthropic and DeepSeek
offer no embeddings API, so a project that uses one of them for its other roles needs an OpenAI or
OpenRouter key, or Ollama, for this.

| Provider | Default model | Reached through | Notes |
|---|---|---|---|
| `openai` | `text-embedding-3-small` | `[llm.openai]`: the stored key and, when set, the `base_url` | A custom `base_url` works when the service behind it has an OpenAI-compatible `/embeddings` route |
| `openrouter` | `openai/text-embedding-3-small` | `[llm.openrouter]`: the stored key, at OpenRouter's own address | The provider's own cost is used when the answer carries one; otherwise the bundled price |
| `ollama` | none: name the model | `[llm.ollama]`: the `host`, no key | WhyGraph adds the query and document prefixes that `nomic-embed-text` and `mxbai-embed-large` expect; another model gets the text as it is. The model stays loaded for 10 minutes after a call |

There is no key of its own for embeddings: the provider's key card under **Models and keys** serves
every use of that provider, and the rule that an inherited key never follows a project to its own
endpoint holds here too. From the portal's container, an Ollama daemon on your machine is at
`http://host.docker.internal:11434` (see [`ollama`](#ollama)); on a production portal the host must
be reachable from the portal container.

Embeddings always run in the portal process, never in a scan. A search waits 3 seconds for the
provider, with no retry, and then answers by keyword; an index update waits 30 seconds for a batch.

## What each provider reports

The portal records every successful call in its [usage ledger](../portal/usage.md): the tokens the
provider reported, and a cost. What a provider reports decides how that cost is made.

| Provider | Tokens recorded | Cost |
|---|---|---|
| `anthropic` | Input (cache reads and cache writes included), output, and the cache read and write counts | **Estimated** from the price table |
| `openai` | Input, output, cached input, and reasoning tokens when the model reports them | **Estimated** from the price table |
| `deepseek` | Input, output, cache hits, and reasoning tokens when reported | **Estimated** from the bundled table for `deepseek-flash` and `deepseek-v4-pro`, at DeepSeek's **peak** rates: off-peak is half price, so an off-peak call is estimated at up to twice what it cost. An override can set another rate |
| `openrouter` | Input, output, cache reads and writes, reasoning tokens | **Provider-reported**: the `cost` OpenRouter charged. On a BYOK request OpenRouter's own charge excludes the upstream provider's, so WhyGraph adds the upstream inference cost to it |
| `ollama` | Input and output tokens only | **Unpriced**: a local model has no bill |

An **embedding** call reports input tokens only. It is **estimated** from the price table on
`openai` (`text-embedding-3-small`, `text-embedding-3-large`), **provider-reported** on `openrouter` when its answer carries a cost (otherwise estimated),
and **unpriced** on `ollama` and for any other model. See
[Search embeddings](../portal/usage.md#search-embeddings).

Three rules sit on top of that:

- **A cost the provider reports wins.** Only OpenRouter reports one. Every other priced call is
  `estimated`: its tokens times the price for that model, with cache reads and writes at their own
  rates (a missing cache rate falls back to the input rate).
- **A model with no price is `unpriced`.** Its tokens still count, its cost does not, and it is
  not counted toward [budgets](../portal/usage.md#budgets-and-the-hard-stop). An organization can add a
  price for it on the Usage & cost page's Prices tab.
- **A custom endpoint is never priced from the bundled table.** If a provider's `base_url` or `host`
  is changed (an OpenAI-compatible gateway, an Ollama daemon, a proxy), the other end may be a
  different service with different rates, so only an organization's own price override applies. An
  OpenRouter id such as `anthropic/claude-sonnet-4` is priced by the model behind it when no cost was
  reported.

## When a provider is misconfigured

It depends on the role:

- **Analysis** degrades gracefully. A missing key means commits get no LLM description; the scan
  still records the full git and GitHub history, and descriptions backfill lazily once the key works.
- **Rationale** degrades gracefully. Evidence tools keep working; the rationale card is what you lose.
- **Chat** fails per turn, loudly. There is nothing useful to return without a model, so the turn
  surfaces an error naming the environment variable it needs.
- **Search embeddings** degrade gracefully. A search answers by keyword and its result says why
  (`no_key`, `timeout`, `provider_error`); see
  [When the provider fails](../guide/search.md#semantic-fallback).

## Adding a provider

The adapter registry is an extension point - `LlmClientFactory` has a `register()` method, so a new
adapter can be added without modifying the factory itself. WhyGraph ships the five above; anything else
is your own code, and unknown provider tags surface as an error when the client is constructed, not
when the config is parsed.
