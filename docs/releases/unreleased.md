# Unreleased

Coding agents can search the project's history by topic.

!!! note "Not released yet"
    This page describes what is on `main` and will become the next release's notes.

## Changes

- **History search for coding agents.** A new MCP tool, `whygraph_search_history`, finds the commits
  that touched a behaviour, ranked by relevance, in the project's [search
  mode](../guide/chat.md#search-modes). `wg-why` calls it when a task adds a behaviour or brings one
  back, and tells you the reason and SHA of a commit that removed it before the agent changes code.
  `/wg-plan-deep` collects it among its facts. Run **Update agent files** once in each project. On a
  [linked project](../portal/platform-projects.md#what-leaves-your-machine) the platform runs the
  search: the search words are sent as written, and a path only when your pushed history holds it.
  A platform needs this release to serve it. See
  [`whygraph_search_history`](../reference/mcp.md#whygraph_search_history).
- **Viewers do not spend on search.** In semantic mode, a caller who may not spend gets the keyword
  results with the fallback `not_permitted`, and the search starts no index update.
