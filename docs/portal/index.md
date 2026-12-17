# The portal

The portal is WhyGraph's front door. It is **one long-running server** that holds all your projects,
shows each one in the Explorer and the Chat assistant, runs every scan, and serves each project's
evidence and rationale to your coding agents over HTTP MCP at `/mcp/<slug>`.

You start it once with `whygraph up`, open it in a browser, and add repositories from the Projects
page - a folder you share, or a checkout you link to a project on a team's
[platform](platform-projects.md). There is no per-repo setup command: the portal initializes the repository itself, with a
preview of every file it will touch.

```mermaid
flowchart LR
    browser["Browser<br/>(Explorer + Chat)"]
    agents["Claude Code,<br/>Cursor"]
    subgraph portal["whygraph-portal (Docker, 127.0.0.1 only)"]
        api["API + MCP<br/>/api, /mcp/&lt;slug&gt;,<br/>/mcp/&lt;slug&gt;/code"]
        runner["Scan runner"]
        cg["codegraph serve --mcp<br/>(one shared server)"]
    end
    subgraph pg["whygraph-portal-postgres (Docker, no published port)"]
        db[("Portal database<br/>projects, settings,<br/>encrypted keys, scan history")]
    end
    repos[("Your repos<br/>(shared folders)")]
    hist[("Project history<br/>(data directory,<br/>projects/)")]

    browser --> api
    agents -- "HTTP MCP" --> api
    api --> db
    api --> runner
    api -- "stdio MCP" --> cg
    cg -- "reads .codegraph" --> repos
    runner -- "scan child" --> repos
    api -- "reads .codegraph" --> repos
    api -- "reads and writes history" --> hist
    hooks["git hooks"] -- "POST /api/projects/&lt;slug&gt;/scans" --> api
```

## What lives where

| Thing | Where |
|---|---|
| Portal settings, project list, API keys and GitHub tokens (encrypted), scan history | The portal database: Postgres in the `whygraph-portal-postgres` container, its files in `postgres/` under the portal's data directory, `~/.local/share/whygraph` on your host |
| The encryption key for those keys and tokens, and database backups | The data directory, as `secret.key` and `backups/` |
| The [usage ledger](usage.md): one row per LLM call (counts, cost, model, who and which project - never prompt or chat text), budgets, and price overrides | The portal database, kept 400 days |
| [Agent activity](agents.md#agent-activity): how many MCP and connected-machine calls each project got per day, by call name and caller, plus Chat tool calls by name - never an argument or a result | The portal database, kept 400 days |
| A project's evidence, descriptions, rationale cache, notes, plans index, search indexes and chat history | The portal's data directory, in `projects/<org>/<slug>/whygraph.db` (`projects/local/<slug>/` in local mode), beside a small `project.json` that says which repository it belongs to |
| A project's CodeGraph index | The repository itself, in `.codegraph/` |
| A project's [team instructions](agents.md#team-instructions) file | The repository, as `.claude/rules/whygraph-instructions.md` and `.cursor/rules/whygraph-instructions.mdc` (one for each agent set up). The portal generates it and never commits it |
| Which team instructions the session notice already announced | The portal's data directory, in `instructions/<project id>.json` |
| A [platform project](platform-projects.md)'s history, descriptions and rationale | The platform, never your machine. Your portal keeps only the link: the platform's address, the project's name and a **connection token**, encrypted |
| The hosted CodeGraph server | One `codegraph serve --mcp` process inside the portal container, shared by every project: about 130-300 MiB while it runs, stopped after 10 idle minutes and started again by the next call |
| The folders, port and image the portal was started with | `~/.config/whygraph` on your host |

A project's history lives in the data directory, not in the repository, so `git clean -xdf`, a fresh
clone or a moved checkout does not lose it. Removing a project keeps its history in local mode (unless
you tick **Also delete history**) and in production hides the project and deletes nothing (a platform administrator can restore it), and
adding the same repository again re-attaches what was kept; see [Adding projects](projects.md). A
`.whygraph/whygraph.db` that an earlier release left in a repository is not read; see
[Upgrading](upgrading.md). Back up the **whole data directory**, which holds both the portal database
and the project history; see [Backup and restore](backup.md).

## Where to next

<div class="grid cards" markdown>

-   :material-play-circle-outline:{ .lg .middle } __Start the portal__

    ---

    `whygraph up`, the first-run setup, and the other host commands.

    [:octicons-arrow-right-24: Start the portal](start.md)

-   :material-folder-network-outline:{ .lg .middle } __Shared folders__

    ---

    The portal runs in Docker and only sees the folders you share with it.

    [:octicons-arrow-right-24: Shared folders](shared-folders.md)

-   :material-source-repository:{ .lg .middle } __Adding projects__

    ---

    A repository from a shared folder, configure, initialize, first scan.

    [:octicons-arrow-right-24: Adding projects](projects.md)

-   :material-lan-connect:{ .lg .middle } __Projects from a platform__

    ---

    Link a checkout to a team's WhyGraph so your agent reads its history, and your own changes stay local.

    [:octicons-arrow-right-24: Projects from a platform](platform-projects.md)

-   :material-connection:{ .lg .middle } __Connecting agents__

    ---

    The MCP entries, skills, hooks and team instructions each agent gets, and what to know about ports and approval prompts.

    [:octicons-arrow-right-24: Connecting agents](agents.md)

-   :material-robot-outline:{ .lg .middle } __Agent endpoint__

    ---

    Let an agent that is not a coding agent read a production project's history with a URL and a token.

    [:octicons-arrow-right-24: Agent endpoint](agent-endpoint.md)

-   :material-cash-multiple:{ .lg .middle } __Usage & cost__

    ---

    What your LLM calls cost, per project, model and member, and the budgets that cap them.

    [:octicons-arrow-right-24: Usage & cost](usage.md)

-   :material-shield-lock-outline:{ .lg .middle } __Security model__

    ---

    Loopback only, where keys live, and what the portal will not do to your repo.

    [:octicons-arrow-right-24: Security model](security.md)

-   :material-database-arrow-down-outline:{ .lg .middle } __Backup and restore__

    ---

    `whygraph backup`, the automatic dump before an upgrade, and how to restore.

    [:octicons-arrow-right-24: Backup and restore](backup.md)

-   :material-package-down:{ .lg .middle } __Export and import__

    ---

    Move a project's notes and LLM output between portals as one bundle.

    [:octicons-arrow-right-24: Export and import](transfer.md)

-   :material-update:{ .lg .middle } __Upgrading__

    ---

    `whygraph update` for 2.x, what each release changes, and how 1.x projects are added again.

    [:octicons-arrow-right-24: Upgrading](upgrading.md)

</div>
