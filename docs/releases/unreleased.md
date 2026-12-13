# Unreleased

Settings > Areas suggests whole areas, with descriptions and labels, and Chat no longer stops when a project has no areas.

!!! note "Not released yet"
    This page describes what is on `main` and will become the next release's notes.

## Changes

- **Suggest with AI.** Settings > Areas has a provider and model picker with the estimated cost, and a
  **Suggest with AI** button. One model call groups the project's busiest directories into product
  areas, each with a one-line description, paths and labels. Every path and label is checked against
  the recorded history, and anything else is left out. The rows are added to the form; nothing is saved
  until you save. The picker defaults to the `[analyze]` model and remembers your choice in this browser.
  Each run is one [usage](../portal/usage.md) row (task `analyze`, subject `area-suggestions`) and one
  new [security event](../deploy/production.md#the-security-event-log), `areas_suggested`. See
  [Areas](../reference/configuration.md#areas).
- **Labels from pull requests.** **Suggest from the tree** (free) now also fills each area's labels: a
  label goes to the area where at least 60 % of its pull requests (at least 3) change files. Generic
  labels and labels with a `status`, `type`, `priority`, `kind`, `size` or `triage` prefix are never
  suggested.
- **Chat without areas.** When a project has no areas, the assistant filters by path instead of asking
  you to configure areas.
