# Scanning your repo

A scan builds the evidence database and refreshes the CodeGraph index. It's idempotent - each run
picks up new commits and backfills what's missing.

**In the portal you don't run it by hand.** The [portal](../portal/index.md) runs every scan itself, as
a scan child process in the project's folder: the first scan during
[project setup](../portal/projects.md#configure), then **Rescan**, the git hooks, a periodic
catch-up and, with a GitHub token, an [hourly refresh of the GitHub data](#github-data) (in
[production mode](../deploy/production.md#keeping-projects-current), GitHub's webhooks and an hourly
check instead). Progress and the log of each run are on the project's
**Scans** page. How runs are triggered, queued and coalesced is in the
[CLI reference](../reference/cli.md#scans-in-the-portal).

## Watching a scan and the history

A project's **Scans** page lists every run, newest first, and a run opens on its own page. A run is
titled by what it was and when - *Full rescan - 9 Oct 2026, 14:02*, *Quick rescan*, *First scan*,
*Import*, *Describe*, *Describe core*, *Describe core (commits only)*, *Commit hook*, *GitHub push*, *Sync from GitHub*, *Scheduled check* or *GitHub activity* - never
by a run number (the number is only in the address). Quick versus full is visible on every row.

**The run page** shows who asked for it and when it was queued, started and finished, then the
phases. Every phase is named from the start ("Phase 2 of 5"), so you can see what is still to come;
a phase that never ran because an earlier one failed reads *Skipped*, and a run you stopped shows a
grey stop mark on the phase it was in, not a red failure. Per-task progress bars (commits described
so far) stay on this page. The outcome says what happened - *Imported and scanned*, *Fetched new
commits and scanned*, *No new commits* (never shown for a first run) or *Finished in 3m 10s* - and a
failed run explains itself in plain words with **Retry**, **Open settings** (for a missing key or
token) and **Open the log**; the raw error is under **Show details**. A cancelled run says
*Cancelled by you*, *Cancelled by* a colleague, or *Stopped: monthly budget reached*.

**Cost.** A project admin (anyone who can see the project's usage) also gets the cost of each run: the
LLM calls and what they cost on the run page, with *estimated $X before the run* when a full run was
queued with an estimate, and a **Cost** column in the history showing the actual cost with the
estimate beneath it. On an organization portal the **View these calls** link opens the calls behind
that cost on the [Usage & cost](../portal/usage.md) page. Without access to usage the cost column and lines are
simply absent.

**The history** loads fifty runs at a time (**Load more** fetches the next page) and filters by
**Status**, **Trigger**, **Requested by** (*Me*, *System*, or - for organization admins - a member) and
**Type** (*Full*, *Quick*, or *Sync* for a GitHub fetch that found nothing to scan). The filters are in
the address, so a filtered view can be bookmarked or shared; **Clear filters** resets them.

!!! note "The run log in production"
    On a production portal the first line of a run's log is `$ scan <flags>` (for example
    `$ scan --skip-analyze --no-remote`, or just `$ scan` for a full scan) - the flags only, never the
    real command line - and paths inside the server's copy of the
    repository appear as `.` and `<data>`, so a log never reveals where the portal keeps its files.

## What a scan does

A scan runs up to six ordered phases. The run's page numbers them against the phases that will
actually run this time, so a Quick rescan counts 3 to 5 phases ("Phase 1 of 4", and so on) rather than showing gaps.

1. **Structural crawl** - the git crawler and, when a remote provider is enabled, the GitHub crawler,
   running concurrently. Records commits and the files each one touched, links PRs and issues to
   commits, and flags [branch membership](#how-whygraph-sees-branches). The history walk deliberately
   is **not** first-parent, so work merged from feature branches is not skipped.
   After a repository's first crawl, the GitHub crawler asks only for the pull requests and issues
   created or updated since the previous crawl (with a 10-minute overlap) and updates the changed
   ones in place.

    It also records the commits of each pull request, and the numbers that pull requests, issues and
    commit messages [name](chat.md#reading-one-item).

    The crawl stores a pull request's description, its conversation comments, the last 30 review
    summaries and its review threads, and an issue's description and comments, plus GitHub's totals.
    A conversation of up to 100 comments is stored whole. A longer one keeps the first 20 and those of
    the newest 80; what lies between is not stored. For an open pull request the crawl also stores
    whether it has a merge conflict and, when the token may read it, the state of the checks on its
    last commit. It stores the newest 100 published
    [GitHub releases](#releases) too. Review threads come from a separate **thread pass**
    that reads up to 100 threads of each pull request, 10 comments of each. A pull request's threads
    are stored only when all of them are read. The pass stops when the GitHub rate limit is down to a
    reserve of 1,000 points, then resumes on the next scan, so a large repository can take several
    scans to finish. Bot comments and minimized (hidden) comments are not stored, except a
    bot's or hidden opening comment of a thread a human answered. The first GitHub scan after
    upgrading to a release that stores new fields reads every pull request and issue once more.
    Git-hook
    scans do not run the GitHub crawl, so none of this refreshes from a hook; the portal
    [refreshes it about once an hour](#github-data) instead.

    !!! note "Freshness lags"
        GitHub does not move a pull request's update time when a review thread is resolved or
        unresolved, when a review-thread comment is edited or hidden, when a check finishes or when a
        new merge conflict appears. For **open** pull requests the [sweep](#open-pr-sweep) picks those
        changes up, at most once an hour. For closed and merged ones they appear only after the pull
        request next changes for another reason. Edits to review summaries, new and deleted review
        comments, and issue comment changes do move the update time.
2. **PR-origin recovery** *(optional)* - squash-merge recovery. When a PR was squash-merged, one
   targeted `git fetch` of the PR's original head brings its feature-branch commits into the evidence
   without polluting area history. Needs the network and a GitHub token, so it is skipped without a token and in a git hook scan.
   A pull request whose branch ref is gone from GitHub is set aside and not retried until it changes
   on GitHub; the others are still recovered.
   The fetch uses the project's GitHub token. On a local project the token is offered to GitHub over
   `https` only, after any credential helper of your own, and an `ssh` remote uses your own SSH setup.
   When the fetch fails, the scan still succeeds and the scan page shows a warning with git's reason;
   the next scan tries again.
3. **Author identity** - resolves commit addresses into one row per human. Local-only, no network and
   no token, so it runs on every scan including the offline git-hook path.
4. **Plans** - indexes the [committed plans](plans.md#sharing-plans) under `[plans].dir` (default
   `docs/plans`): it reads each plan's Markdown from `HEAD`'s git objects, never the working tree,
   and stores its title, objective, a short decision digest and an outline of its sections, with no
   model call. It then links plans to code from `WhyGraph-Plan:` lines in commit messages and PR
   descriptions and from the repository paths a plan names. A plan is re-read only when its file
   changed, and the links are cheap queries over data the earlier phases stored, so it runs on every
   scan, git-hook scans included. A repository without the folder pays one `git ls-tree`; set
   `[plans].dir = ""` to turn it off. The phase's summary line reads like `12 plans (3 changed, 1
   removed); links 4 commit, 1 pr, 37 path`, with a count for any plan skipped (a bad name, a
   duplicate stem, an unreadable file or the 500-plan cap). Forge-only and CodeGraph-only scans skip it.
5. **Core commits** *(optional)* - finds the commits behind the most-referenced files, so
   **Describe core** knows what to describe. It reads the CodeGraph index to choose its files, so on
   a first scan with no index it waits for the CodeGraph refresh. It runs on the first scan and on
   Quick rescans until one pass completes, is capped at 15 minutes after the code index is ready,
   and resumes where it stopped. Git-hook scans skip it.
6. **LLM descriptions** *(optional)* - writes a short description of each commit's diff with the
   configured provider, and the pending per-file changes of large commits in core files. The slow,
   token-heavy long pole, so it runs strictly last and alone. **Describe core** describes only core;
   **Describe all** and a Full rescan describe everything. Untick **Also describe large commits file
   by file** under Describe core for the cheapest run: core's commits only, with the per-file changes
   of large commits left until a question reaches them. On a repository with many large feature
   merges those file changes can be most of the cost.

**CodeGraph is not a phase.** The index refresh - `codegraph init -i` on the first run, `codegraph
sync -q` after - is a background task started before phase 1 and joined after the last one, so it
overlaps the whole crawl. An index built by a CodeGraph with a different *extraction version* (after
a CodeGraph upgrade, or a `.codegraph/` left by WhyGraph 1.x) is rebuilt in full with `codegraph
index` instead, since `sync` would keep it as it is. A failure warns rather than aborting, since only the rationale and evidence
*tools* need CodeGraph. The warning also shows on the project's Overview, and until a refresh
succeeds the `codegraph_*` tools answer that the index could not be refreshed. Every CodeGraph process
ignores global and system git configuration, so a global `core.excludesFile` does not hide files from
the index.

**A full build on a shared folder.** On Docker Desktop, a folder shared from macOS or Windows is slow
to read from inside the container, so a full build (the first index) runs from the files of `HEAD` in
the container's own temporary space, then the finished index is copied into the repository's
`.codegraph/` and a quick sync picks up your uncommitted changes. Elsewhere the build runs in place. A
full build gets up to 50 minutes before CodeGraph's watchdog stops it. The scan page shows the
CodeGraph stages as they happen - **Listing files**, **Reading code**, **Linking references**,
**Saving the index**, **Checking your changes** - with a percentage. **Core commits** shows
"Waiting for the code index" until the index is ready.

**An index that did not finish.** If a build is stopped part way (you cancel it, the watchdog stops
it, or the process crashes), the index is "did not finish": it is removed, the next scan rebuilds it,
and **Core commits** skips until the index is ready. A **partial** index is different: CodeGraph could
not read some files, but the rest is complete, so WhyGraph keeps it and uses it. **Rescan** retries
the files that were missing.

Blame is *not* recorded at scan time. It's computed on demand when an evidence lookup needs it, which
is why a scan doesn't have to re-blame the repo every run.

### After the first scan: the project purpose { #project-purpose }

The first scan stays structure-only: git history, the CodeGraph index and, when a GitHub token is set,
the pull requests and issues; no model call. It never writes a [project purpose](notes.md#project-purpose). The optional purpose card on the
Overview (or the checkbox in the setup wizard) runs one separate model call right after the first scan
has finished `ok`; it is a separate action, so a scan never spends on it.

### After a scan: the search index { #search-index }

A scan keeps the keyword index of the [history search](chat.md#searching-the-history) current as it
writes commits. The first scan, a scan that you start and a describe run also check the index at
their end and rebuild it if it is damaged. That costs nothing.

The GitHub part of a scan keeps a second keyword index, of what was said in pull requests and issues,
for the [discussion search](chat.md#searching-the-discussions). It is written with each pull request
and issue. Every scan that can fetch from GitHub checks at its end that the index exists and covers
every pull request and issue, and rebuilds it from the stored text when it does not; a scan that you
start also runs the full integrity check. The first scan after an upgrade to a release with this
index builds it from the pull requests and issues the project already has, without a call to GitHub.

A project in [semantic search mode](search.md#search-modes) also embeds its new and changed commits
after every scan that ended `ok`, a Quick rescan and a git hook scan included. This is not a scan
phase: it runs in the portal after the run is recorded, and the run's page does not wait for it. It
is the one provider call that a scan without descriptions can lead to. It is recorded as **System**
under [Search embeddings](../portal/usage.md#search-embeddings) and stops at the project's budget.
The first scan never starts it, so the first scan still calls no model.

### The results summary

A scan closes with a summary: one row per phase with a status, a one-line summary, and its timing. A
phase that warned - a failed CodeGraph refresh, a [bulk branch demotion](#how-whygraph-sees-branches) -
is marked on its row, so a problem isn't something you have to catch scrolling past.

A run's full log is on its page under **Scans**: that's where to look when a phase reports something
you want to dig into.

## Quick and full rescans

In the portal, **Rescan** offers two kinds of run (a project admin gets a menu with **Quick rescan** and **Full rescan**; anyone else gets one plain **Rescan**, a Quick rescan):

| Run | What it does |
|---|---|
| **Quick rescan** | Git history, the committed [plans](plans.md#sharing-plans), the CodeGraph index and, when a GitHub token is set, the pull requests and issues. No LLM call, so it costs nothing in tokens. The git hooks ask for a quick scan that never fetches from GitHub, and without a token the scan skips pull requests and issues and says so on the scan page. While core commits are still being found, the first passes can be slower (they run the "Core commits" phase), then it is fast again; the hooks ask for the quick scan without that phase. |
| **Full rescan** | Everything a Quick rescan does, plus the LLM description of each commit. The GitHub crawl (after the first one, only what changed since) and squash-merge recovery need a GitHub token, as above. |

!!! tip "Lazy backfill"
    Skipping descriptions doesn't lose them. The MCP tools backfill a commit's description on demand
    when they need it, and a later Full rescan fills in the rest. Start fast, enrich later. To spend
    Claude plan limits instead of the API key, see
    [Describe commits with Claude Code](#describe-with-claude-code).

## Describe commits with Claude Code (beta) { #describe-with-claude-code }

Instead of the API key, the commit descriptions can be written by your own Claude Code session. You
type `/wg-describe`, and parallel agents write them into your local portal. It uses **your own Claude
plan limits**, so the portal records no usage for it. It is a beta and off by default.

**Switch it on.** Open the project's **Settings > Agents**, keep Claude Code ticked, tick
`Describe commits with Claude Code (beta)` (*Adds /wg-describe. It uses your own Claude plan limits.*),
then check the preview and **Save**. This installs `.claude/skills/wg-describe/` and
`.claude/agents/wg-describer.md`. It works for local projects only: not for a
[linked project](../portal/platform-projects.md), not on a production portal and not in Cursor.
Untick it and save again to delete the files, also ones that git tracks (the preview lists them); a
file that you edited stays until **Overwrite my edits too**. If a teammate committed the files, they
stay in your checkout while your own switch is off, and `/wg-describe` stops there with a message.

**Before you run it:**

- The portal is running, and `python3` is on your `PATH`.
- Claude Code is version 2.1.295 or later.
- Claude Code **trusts the project folder itself** (trust of a parent folder does not count), you
  started it in the top folder of the repository (not a linked git worktree), and you are not in plan
  mode.
- No scan of the project is queued or running.

**Run it.** Type `/wg-describe`; only you can start it. It first shows, for each scope, how many
commits and file changes there are, the agents, the waves and an estimate of the tokens. A large run
uses a lot of your limits, so read the numbers, and take the newest items only to keep a run small.
Then it asks:

| Question | Choices |
|---|---|
| Scope | `missing` (everything without a description), `core` (only core ones without one; without a completed core pass it says to run **Describe core** first), `all` (also describes again what a model already described), `model` (only the texts of one model label) |
| How many now | All, or only the newest N |
| Model | `sonnet` (recommended) or `opus` |
| Agents at the same time | 3, 5 or 8 |

The agents work in waves. After the first wave nothing is saved yet: the skill prints the paths of up
to three results, you open them, and it saves only after your yes. After that each wave is saved as it
ends. A result that fails a check is tried once more, then listed as not described. An item that no
agent writes is tried again, later alone, and given up after three or four misses. A stopped run (a
usage limit, `/clear`, a closed session) continues where it was when you type `/wg-describe` again, or
you discard it; what was saved stays. As in any description run, a commit over the large-commit limit
is not sent whole.

**What the agents can reach.** Each agent has the Read and Write tools only, and may open only the
files of its own batch. A hook enforces that, and it is tested before any diff is handed out: when the
test agent is not refused, the run stops. The diff is the only evidence the skill gives an agent.
Claude Code can still add your organization's managed `CLAUDE.md`, a `.claude/rules` file whose path
pattern covers `.whygraph/`, and your own hooks.

**What is stored.** Each text is labelled `claude-code:sonnet` or `claude-code:opus`. Before an `all`
or `model` run the portal backs up the project database (the newest three of these backups are kept);
when it cannot, the skill asks before it goes on. Make an [export](../portal/transfer.md#export) first
as well: it is the easy way to
[undo a replacing run](../portal/transfer.md#undo-a-replacing-run). Rationale cards that exist stay as they are
after a new description. With [semantic search](search.md#search-modes) on, the next index update
embeds the changed texts again, with the API key.

**Quality.** In a trial on 50 items of the WhyGraph repository, checked against the diffs, Sonnet had a
small mistake in 3 texts. Opus was not tried. The texts were not compared with the descriptions that
the API path writes.

**Move them.** To take the descriptions to production or another portal, export with
[Descriptions only](../portal/transfer.md#descriptions-only). On a second machine, **import first, then
describe**, so that you describe only what the bundle does not hold.

## Keep it fresh

You don't have to re-scan by hand. When the portal initializes a local project it installs git hooks
that ask it to refresh WhyGraph and CodeGraph in the background as you work - there's no daemon beyond
the portal itself and no command to run.

Four hooks are wired, covering every git event that can change the tree or add commits:

| Hook | Fires on |
|---|---|
| `post-commit` | `git commit`, `git commit --amend` |
| `post-merge` | `git pull`, `git merge` |
| `post-rewrite` | `git rebase`, including `git pull --rebase` |
| `post-checkout` | `git switch` / `git checkout` to another branch |

Each hook **never scans locally**. It POSTs a request to the running portal
(`/api/projects/<slug>/scans`, with `curl`) and returns at once, so commits stay instant. The portal
runs an incremental scan - git history and a CodeGraph `sync` only, no LLM and no remote calls - so it
is offline and token-free. Rapid commits coalesce into one follow-up scan, and the latest `HEAD` wins.

The hooks run a shared helper that lives in the git directory, at `.git/whygraph/whygraph-scan` (in a
linked worktree, the main repository's git directory), never in the working tree - a checkout or pull
cannot replace it. Repositories set up by an earlier build had it at `.whygraph/hooks/whygraph-scan`;
the next set-up or hooks change moves it. The helper finds the portal through
`.whygraph/portal.env`, a small file of `key=value` lines it **parses and never sources** (it reads only `slug` and `port`; the third line, `plans_dir`, names the [plans folder](plans.md#sharing-plans) and is not read by the hooks), and ignores
if git tracks it (in any letter case) or it is a symbolic link. It never writes through a symbolic link either. An existing hook of your own is appended to behind a
sentinel guard, never overwritten. `post-checkout` skips the two cases that can't have changed
anything - a file checkout (`git checkout -- somefile`) and `git switch -c` at the current commit.

**When the portal is down**, the request fails quietly and one line goes to
**`.whygraph/logs/hooks.log`** - the place to look when a background rescan seems not to be happening.
Nothing is lost: when the portal next starts, it **catches up**, queuing a scan for every local project
whose checkout moved past its last scanned commit, and repeats that check every 15 minutes.

### GitHub data { #github-data }

A hook scan never calls GitHub, so the hooks alone would leave a project's pull requests and issues as
old as its last **Rescan**. A local portal therefore refreshes them itself. With each 15-minute check,
and once when it starts, it looks at every local project and queues a **GitHub activity** run for one
whose pull requests and issues were last fetched more than **60 minutes** ago. So while the portal
runs, the GitHub data of a project is at most about an hour old.

A GitHub activity run fetches only what changed on GitHub since the last fetch (pull requests,
issues, their comments and review threads, milestones, releases) and the tags, and runs the
[sweep of open pull requests](#open-pr-sweep) when it is due. It never reads the commits or the
code index and never calls a model, so it is not "the last scan" of the project: the Overview's
*Scanned N ago* and health state do not follow it.

A project gets these runs only when all of this holds:

- it has a GitHub token (its own or the default one) and **Fetch pull requests and issues from
  GitHub** is on (`[scan].forge` is not `off`);
- the remote that `[scan].remote` names is on `github.com`;
- it has had its first scan, and no other run of it is queued or running.

A project is tried at most once an hour, also when the run failed (no network, a revoked token), so a
laptop that is offline does not fill the Scan history. The interval is fixed; to stop the runs, turn
the GitHub fetch off for the project. Each run spends a little of the token's hourly GitHub rate limit,
which all projects that use the same token share.

GitHub activity runs older than **14 days** are removed from the Scan history with their logs, once a
day. Each project keeps its newest one and its newest successful one. Runs of every other kind stay.

In [production mode](../deploy/production.md#keeping-projects-current) GitHub's webhooks start the
same kind of run, and nothing is removed.

!!! warning "Hooks need `curl` on the PATH of whatever runs git"
    The helper exits quietly when it can't find `curl`, so nothing breaks - but nothing rescans
    until the portal's next catch-up. That bites GUI clients (Sourcetree, Tower, JetBrains, VS Code),
    which often launch with a minimal environment. They do not need `whygraph` on the PATH - only `curl`.

#### The sweep of open pull requests { #open-pr-sweep }

A crawl normally reads only what GitHub dates as changed. A resolved review thread, a finished check
and a new merge conflict change no date. So at the end of a GitHub crawl, when the last sweep is at
least an hour old, WhyGraph reads the stored open pull requests again that the crawl did not read.
One sweep reads at most **300**, the longest unread first, so a project with more takes several
sweeps. The run's summary counts them (`sweep: N open PRs`). A sweep that fails does not fail the
run; the next crawl tries again.

How fresh an open pull request is:

- **Local portal:** the hourly refresh starts the sweep, so a change is normally visible within about
  an hour. A **Rescan** inside that hour moves the next refresh, so a change can then take up to about
  2 hours 15 minutes.
- **Production:** there is no timer for GitHub data. The sweep runs with the first GitHub run that
  starts an hour or more after the last sweep, for example from a webhook. A quiet repository waits
  until then.

A repository with more than 300 open pull requests takes longer.

GitHub works out the merge state only after somebody asks for it, and again after a push to the base
branch. So at the end of the run WhyGraph waits 5 seconds and asks again for the open pull requests
whose state was still unknown, at most twice. The run's summary counts them
(`merge state: N PRs read again`). A state that is unknown even then is filled in by a later crawl or
sweep. A known value stays while the pull request's last commit is the same.

#### GitHub releases { #releases }

Each crawl reads the newest 100 published releases with their notes. Drafts are left out. A release
that is deleted on GitHub stays in the project. A release read that fails does not fail the scan: the
run's summary says `releases: failed`. A new release arrives with the next GitHub run. Chat uses
releases when you ask about [recent activity or two refs](chat.md#areas-open-work-and-owners).

### Choosing which hooks to install

`[scan].hooks` governs the set. In the portal it is the four **Git hooks** checkboxes in a project's
configuration, and saving a change reconciles `.git/hooks` to match. A production portal's copies of
GitHub repositories get no hooks (GitHub's push webhooks do the same job).

```toml
[scan]
hooks = true                              # all four (the default)
# hooks = false                           # none
# hooks = ["post-commit", "post-merge"]   # only these two
```

The reconcile works in **both directions**. Shrinking the list *removes* the hooks you dropped -
you don't have to undo them by hand - and growing it adds them back. Setting `false` strips all
four and deletes the shared helper, leaving any foreign hook content of your own intact. Removing the
project from the portal strips them too.

!!! note "Hooks stay fast on purpose"
    The hooks deliberately skip the remote and LLM phases so they never slow a commit. Pull requests
    and issues [refresh on their own](#github-data) about once an hour when a GitHub token is set.
    For fresh descriptions, or for GitHub data right now, use **Rescan** in the portal.

## How WhyGraph sees branches

WhyGraph records every commit it walks, but it distinguishes **shipped history** from work in
progress. Each commit row carries `on_default_branch`: `1` when the commit is reachable from the
default branch, `0` when it isn't.

The default branch is resolved from `origin/HEAD`, falling back to `origin/main` then
`origin/master`, and is judged as the union of that remote-tracking ref *and* your local branch of
the same name - so commits you've made on `main` but haven't pushed still count as shipped. For a
repo on `develop` or `trunk` where `origin/HEAD` isn't set, name it explicitly:

```toml
[scan]
default_branch = "develop"
```

A local scan walks the checked-out branch **and** the default branch, so every default-branch commit is
stored whatever is checked out. Describing (Describe all and Describe core) covers the same commits, so
an older or feature branch still gets the shipped history. The code index, core files, plans, and the
rationale and evidence tools still follow your checkout, because they read files on disk. When the
checkout is behind the default branch, the Overview shows an info notice that says so. It counts commits
as of your last `git fetch`, because local scans never fetch.

If the default branch cannot be resolved, branch flagging is off and every commit is treated as on the
default branch, and the walk covers the checked-out branch only.

**What this means in practice:** unmerged work on a feature branch is excluded by design from
velocity numbers, area history, and the [chat assistant's](chat.md#statistics-are-aggregate-only)
statistics. It is still recorded, still searchable, and still evidence - it just isn't counted as
shipped.

Alongside the flag, each commit records **`first_seen_ref`**: the branch it was first seen on, or
`refs/pull/<N>/head` when it arrived through squash-merge recovery. `NULL` means it was already on
the default branch. It's written once and never rewritten, so a later demotion doesn't erase where a
commit came from. Rename tracking uses it to scope path history to the default branch *or* your
current branch - which keeps an in-flight rename visible without letting an abandoned branch pollute
history forever.

Membership is recomputed on **every** scan, so the database self-heals:

- Merge a branch and the next scan promotes its commits to the default branch.
- Squash-merge it and the originals stay off-branch, correctly - a squash creates a *new* commit.
- Force-push a commit away and the next scan demotes it, with a warning naming the count. The row is
  kept: a commit that no longer exists on any branch is still valid evidence for why the code looks
  the way it does.

Shallow clones (`git clone --depth=1`) skip the recompute entirely - a truncated view of history
would otherwise demote nearly everything.
