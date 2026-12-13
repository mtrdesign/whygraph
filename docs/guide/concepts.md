# Concepts

WhyGraph rests on two core ideas: **evidence** (the raw history behind code) and **rationale** (an
LLM-synthesized explanation built from that evidence). Two more build on them: [project
notes](#project-notes) that your team writes, and [search modes](#search-modes) that find history by
topic.

## Evidence

Evidence is the factual record: the commits that touched a chunk of code, the blame behind each line,
the pull requests that merged it, the issues those PRs closed, the **person** who wrote each commit,
and whether that commit is [shipped history or work in
progress](scanning.md#how-whygraph-sees-branches). WhyGraph collects it during a [scan](scanning.md)
and links it together, so one lookup returns the whole chain.

You reach evidence three ways, because there are three questions to ask:

- **`whygraph_evidence_for`** - "which commits authored *these specific lines*?" Line-blame-driven and
  anchored to HEAD. Best when you have a precise range or a symbol.
- **`whygraph_area_history`** - "which commits ever touched *this file*, or anything that became this
  file?" It walks the rename chain, so it reaches code that's since been deleted, moved, or fully
  rewritten - commits that blame physically can't surface.
- **`whygraph_search_history`** - "was this tried before?" It takes a topic in behaviour words, when
  you have no symbol or file yet, and also finds commits that removed a behaviour. See
  [Search](search.md).

They reinforce each other. Evidence keeps line-level precision; area history reaches further back;
the search starts from a topic.

## People

"Who wrote this?" only has a useful answer if one human is one row. In practice a single person
commits under several addresses - work laptop, personal machine, GitHub's web UI - and under more than
one display name, so a plain `GROUP BY author_email` reports the same person three times while looking
authoritative.

WhyGraph resolves identities during every scan, and the resolution is **evidence-driven, never
heuristic**. In order of authority:

1. **git's mailmap** - a human explicitly asserting "these contacts are me". The only signal that's a
   statement of intent rather than an inference, so it wins, and it also decides the display name.
2. **GitHub's own author triples** - login, name, and email asserted together by GitHub.
3. **The GitHub noreply address** - `12345+login@users.noreply.github.com` deterministically yields
   `login`. Pure string work, so it still resolves identities on a Quick rescan.
4. **Byte-equal emails** - the same address is the same person by construction.

What it refuses to do matters as much. It never merges on display name, never fuzzy-matches
addresses, and never treats a shared or bot address as evidence, because **a false merge is worse than
a false split**. Silently collapsing two people attributes one person's work to another with no
symptom; leaving one person as two rows is merely untidy.

Contribution counts follow the same branch rule as everything else: only commits on the default branch
are counted, so a squash-merged PR and its recovered originals aren't double-counted.

## Rationale cards

A rationale card is WhyGraph's answer to "why does this exist?" It takes the evidence bundle, hands it
to the configured LLM, and gets back a structured card with five narrative fields:

- **purpose** - what this code is for.
- **why** - why it was written this way.
- **constraints** - what it must preserve.
- **tradeoffs** - what was given up, and for what.
- **risks** - what could break if you change it.

The card comes back with provenance too - `model`, `provider`, `cached_at` - and an `evidence_count`
summarizing how many commits, PRs, and issues fed it.

!!! note "Five narrative fields, no score"
    The explanation is those five fields. The card also carries metadata about itself, such as its
    depth and `coverage`, but no score or rating. The rationale is the evidence-grounded explanation,
    full stop.

### How a card is built

A card's prompt is laid out in rings. The first ring is the commits that wrote the target's own lines
(every commit that `blame` names, and the commit that created the lines), shown in full with their
descriptions and, for each, its own pull request once. The next ring is the rest of the file's history,
in short form: one line per commit, newest first, up to `[rationale].context_max_chars`. A squash or
merge commit's body is never rendered, and a pull request that only contains a commit is one line.
This keeps a card small and cheap; the card's `coverage` field says what did not fit.

### Depth levels { #depth-levels }

A card is built at one of two depths. **Low** answers "who wrote these lines, and why?": the
commits that own them and the one that created them, their pull requests in full, and the author's
review replies. **Medium** adds what has been happening around them: more pull requests and the
file's recent history in short form. Every level reads the description of
each commit it includes and makes one model call. The project's
default is `auto`, which picks a level per request; see
[Depth and intent](../reference/mcp.md#depth-and-intent) and
[Configuration](../reference/configuration.md#rationale-depth).

The draft prompt also includes the target's current source, up to 8,000 characters (a longer target
gets none, and the card says so in `coverage.source`), so the model can check a claim against the
code; it is told not to describe it. **That source goes to the project's rationale provider**, as
commit diffs already do for descriptions. Caller and callee lists are labelled as matched by name,
and draft commits recovered from a squash PR are labelled as never having reached the default branch.

### Caching

Cards are **persistently cached**, keyed by content - the target, the evidence bundle, the provider,
and the model. Generate a card once and the next identical lookup is a sub-second database read. Change
the lines' own history (so the evidence shifts) and the next call regenerates. One or two newer
commits elsewhere in the file do not: the card is still served, marked `context_stale`, and three or
more regenerate it. A card follows its symbol when the lines move. You pay the LLM cost only
when something actually changed.

## The CodeGraph split

WhyGraph owns why code exists and when it changed, CodeGraph owns what is connected to what, and the
portal serves CodeGraph's tools as a second MCP server named `codegraph`; see
[Composition with CodeGraph](../reference/mcp.md#composition-with-codegraph).

## Project notes

A **note** is a short statement that your team writes down because the code does not show it: a
decision, a constraint, a gotcha or a convention. Notes anchor to a symbol, a line range, a path, an
area or the whole project, and a person confirms each one before any model reads it. Confirmed notes
ride along with the rationale card and reach agents through the Claude Code and Cursor hooks. A **team
instruction** is the one note an agent obeys rather than reads as data. See [Project notes](notes.md)
and [Team instructions](notes.md#team-instructions).

## Search modes

A history search ranks commits in one of two modes. **Keyword** mode is the default and works on
words, with no model and no cost. **Semantic** mode also embeds the query and matches by meaning, and
it never fails a search: when it cannot run, the keyword list answers. See [Search](search.md).
