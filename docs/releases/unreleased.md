# Unreleased

Linked checkouts can now propose project notes to their platform and read the team's notes back.

!!! note "Not released yet"
    This page describes what is on `main` and will become the next release's notes.

## What's new

- **Propose notes from a linked checkout.** `whygraph_propose_note`, `/whygraph-note`,
  `/whygraph-claude-md` and the `/whygraph-implement` flows now work on a checkout [linked to a
  platform](../portal/platform-projects.md#notes). The proposal lands in the platform's review queue
  as an agent proposal from you, and the result carries a review link (a platform URL). The platform's
  Notes page shows the machine it came from to every member of the project. Anchors are narrowed to
  what is pushed (`anchor_downgraded`, `dropped_refs`); there is no offline queue.
- **Link-trusted notes reach linked agents.** Rationale cards, `whygraph://note/{id}` and the Claude
  Code hooks on a linked checkout carry the platform's notes that another member (or a project
  admin) confirmed. A note a non-admin confirmed themselves stays on the platform.
- **Hooks on linked checkouts.** The Claude Code hooks now install on linked projects too. For a
  checkout linked before this release, run **Update agent files** once from the portal to get them.
- **What leaves your machine.** Note text (body, check text and glob, area) is sent as written and can
  describe unpushed work; text that looks like a token or an AI provider key is refused, locally and
  on the platform. The connect consent screen now says
  that your local WhyGraph can propose notes. See [Security](../portal/security.md#project-notes).
- **Faster first index on Docker Desktop.** A full code-index build on a shared folder runs from the
  files of `HEAD` in the container's own temporary space, then the finished index is copied into the
  repository. A full build gets up to 50 minutes. See [Scanning](../guide/scanning.md).
- **Scan progress shows the code index.** The scan page names the CodeGraph stages (Listing files,
  Reading code, Linking references, Saving the index, Checking your changes) with a percentage, and
  Core commits shows "Waiting for the code index" until the index is ready.
- **An unfinished index is removed.** A build that is cancelled, stopped by the watchdog or crashes
  leaves no half-built index: the next scan rebuilds it, and Core commits skips until then. A partial
  index (some files could not be read) is kept and used; Rescan retries. Removing a project keeps a
  complete or partial index in the repository, unless you tick **Also delete history**, which removes
  the index too.
- **Local scans without a GitHub token.** A local project whose remote is on github.com now scans
  without a token: pull requests and issues are skipped, the scan succeeds, and the Overview shows an
  info item that links to the GitHub token setting. A token that GitHub rejects still fails the scan.
  Hook scans never fetch from GitHub.
- **VirtioFS tip.** The Projects page suggests VirtioFS when Docker Desktop shares files through gRPC
  FUSE, which makes scans faster. Dismiss it once per browser.
- **Squash-merge recovery on local projects.** A local project with a private GitHub repository now
  recovers the original commits of squash-merged pull requests, using the project's GitHub token. Before,
  the fetch failed without a word, so a local project showed fewer commits than the same repository on a
  platform. A failed recovery now shows a warning with git's reason on the scan page, on local portals
  and platforms alike. Run a **Full rescan** to recover the commits, then import from the platform again
  to bring their descriptions.

## Upgrading

Update the **platform first**. A platform that has not been updated answers a linked checkout's note
proposal with `note_unsupported` and delivers no notes; the link stays `ok`. Nothing else needs
doing.
