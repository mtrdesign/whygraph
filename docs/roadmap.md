# Roadmap

WhyGraph works today for the core loop - scan a repo, serve evidence and rationale over MCP - through
a local portal that holds all your projects, with an Explorer and a chat assistant over the same data. Here's what shipped
recently, and what's planned but not yet built. Treat the planned items as direction, not a promise
of dates.

## Recently shipped

Each release has its own page in the [release notes](releases/2.19.0.md). The 2.0 portal is the base;
these are the releases since.

| Release | What it added |
|---|---|
| [2.19](releases/2.19.0.md) | Chat remembers your [corrections](guide/chat.md#correcting-an-answer) as team notes and your [preferences](guide/chat.md#preferences) for yourself, each with one click, and reads long files to the end. |
| [2.18](releases/2.18.0.md) | A beta, off by default: your own Claude Code session [writes the commit descriptions](guide/scanning.md#describe-with-claude-code). An export can hold [descriptions only](portal/transfer.md#descriptions-only). |
| [2.17](releases/2.17.0.md) | Chat [searches the discussions](guide/chat.md#searching-the-discussions) of pull requests and issues, and [GitHub data](guide/scanning.md#github-data) refreshes about once an hour in local mode, with merge conflicts, CI state, releases and mentions. |
| [2.16](releases/2.16.0.md) | Cursor gets the same agent rules as Claude Code, and [team instructions](guide/notes.md#team-instructions) reach Cursor too. |
| [2.15](releases/2.15.0.md) | An agent that reads a rationale card before a change no longer waits for the whole generation, and **Suggest notes** lets you choose the model. |
| [2.14](releases/2.14.0.md) | **Suggest with AI** in Settings > Areas proposes whole areas with descriptions and labels, and Chat works in a project with no areas. |
| [2.13](releases/2.13.0.md) | Agents [search the history](guide/search.md) by topic, and a production portal serves a project to outside agents through the opt-in [agent endpoint](portal/agent-endpoint.md). |
| [2.12](releases/2.12.0.md) | `/wg-plan`, `/wg-plan-deep` and `/wg-claude-md` for Claude Code, [team instructions](guide/notes.md#team-instructions), **Suggest notes**, and a ranked history search in Chat that can also search by meaning. |
| [2.11](releases/2.11.0.md) | The agent harness rebuilt around one always-on block and two skills, for Claude Code and Cursor; linked checkouts propose and read project notes. |
| [2.10](releases/2.10.0.md) | Review discussion reaches agents, and rationale cards come in `low` and `medium` [depths](reference/configuration.md#rationale-depth). |
| [2.9](releases/2.9.0.md) | Committed [plans](guide/plans.md) are indexed, linked to the code they built, and shown on a read-only Plans page. |
| [2.8](releases/2.8.0.md) | `/wg-claude-md` writes or revises a project `CLAUDE.md` from the repository and its history. |
| [2.7](releases/2.7.0.md) | [Platform administration](deploy/administration.md) at `/admin`: users, organizations, projects, a dashboard and the platform configuration. |
| [2.6](releases/2.6.0.md) | Every constraint on a rationale card names its source, and a constraint [note](guide/notes.md) can carry a check. |
| [2.5](releases/2.5.0.md) | Describe core can skip the file-by-file descriptions of large commits. |
| [2.4](releases/2.4.0.md) | Rationale cards describe missing commits in parallel and finish in the background; **Describe core** describes only the commits behind the files the rest of the code depends on. |
| [2.3](releases/2.3.0.md) | [Project notes](guide/notes.md), project transfer between portals as one bundle, and `whygraph update`. |
| [2.2](releases/2.2.0.md) | A larger Chat (edit and regenerate, branching, reasoning, effort, continue, Stop), rescans that ask GitHub only for what changed, and a shorter way to link a local portal. |
| [2.1](releases/2.1.0.md) | The portal runs CodeGraph's own MCP server for you, and a project's history lives in the portal's data directory. |
| [2.0](releases/2.0.0.md) | [The portal](portal/index.md) with an [Explorer](guide/playground.md) and a [Chat assistant](guide/chat.md), [projects from a platform](portal/platform-projects.md), and [production mode](deploy/production.md). |

## More source-control providers

GitHub is the only supported remote today. These are on the way:

| Provider | Status |
|---|---|
| GitHub | Supported |
| Azure DevOps | Upcoming |
| GitLab | Upcoming |
| Forgejo | Upcoming |
| Others | Under consideration |

Until then, run against a GitHub remote or stay git-only with `[scan].forge = "off"`. See
[Providers](reference/providers.md).

## Deferred capabilities

Larger, net-new pieces that aren't built yet:

- **Cross-repo queries** - the portal holds many projects, but each is still analyzed on its own;
  questions that span repos are not built.
- **OAuth for connector clients, and cloud coding agents** - a production portal's opt-in
  [agent endpoint](portal/agent-endpoint.md) takes project tokens only, and there is no
  `/mcp/<slug>` endpoint there. These are what would unlock the full [service model](deploy/service.md)
  beyond one machine.
- **Per-branch CodeGraph index** - the code index is still single-branch, so switching branches and
  re-syncing rewrites it. WhyGraph's *own* database no longer needs this: it keeps one database and
  [computes branch membership](guide/scanning.md#how-whygraph-sees-branches) per commit, recomputed
  and self-healing on every scan.

!!! info "Want to weigh in?"
    These are shaped by what people actually need. Open an issue on
    [GitHub](https://github.com/mtrdesign/whygraph) if one of these matters to you.
