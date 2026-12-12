# Unreleased

A production portal can serve a project's history and code structure to outside agents through a new, separate agent endpoint.

!!! note "Not released yet"
    This page describes what is on `main` and will become the next release's notes.

## Changes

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
