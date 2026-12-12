# Unreleased

Coding agents can search the project's history by topic, and a production portal can serve a project's history and code structure to outside agents through a new, separate agent endpoint.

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
- **Agent endpoint (production).** A project admin turns on an endpoint in the project's Settings
  (off by default) and creates named project tokens (`wga_...`, shown once). An outside agent or
  harness then reads the project's history and code structure through MCP at
  `https://<org>.<base host>/mcp/<slug>/agent`: 19 read-only tools, the ones the Chat assistant
  uses, and 21 with the second switch **Allow file reading**. It is read-only and never spends:
  no AI provider or embedding provider is called, rationale cards are returned only when they
  exist, and search is by keyword. It is not the MCP that Claude Code and Cursor use on a local
  portal, which does not change. Four new Settings routes and five new
  [security events](../deploy/production.md#the-security-event-log) come with it. See
  [Agent endpoint](../portal/agent-endpoint.md).
