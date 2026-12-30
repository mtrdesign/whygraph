import { useState } from "react";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import { RouterProvider, createMemoryHistory, createRootRoute, createRouter } from "@tanstack/react-router";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { DetectedAgent, Detected, FileOutcome, InitResult } from "../api";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { AgentPicker } from "../components/portal/AgentPicker";
import { DetectedPanel } from "../components/portal/DetectedPanel";
import { InitPreview, StatusBadge } from "../components/portal/InitPreview";
import { InitializeStep } from "../components/portal/InitializeStep";
import { NotSharedAlert } from "../components/portal/NotSharedAlert";
import { EstimateBody } from "../components/portal/ScanEstimateCard";
import { ScanProgress } from "../components/portal/ScanProgress";
import { WizardConfigure } from "../components/portal/WizardConfigure";
import { WizardSteps } from "../components/portal/WizardSteps";
import { initialScanRunState, reduceScanRun } from "../lib/scanRun";

// The wizard follows a run through `useScanRun`; the tests drive its state by hand.
const runStore = vi.hoisted(() => ({
  state: null as unknown,
  listeners: new Set<(s: unknown) => void>(),
  set(next: unknown) {
    this.state = next;
    this.listeners.forEach((l) => l(next));
  },
}));
vi.mock("../lib/scanRun", async (orig) => {
  const actual = await orig<typeof import("../lib/scanRun")>();
  const { useEffect, useState } = await import("react");
  return {
    ...actual,
    useScanRun: () => {
      const [s, set] = useState(runStore.state ?? actual.initialScanRunState);
      useEffect(() => {
        runStore.listeners.add(set as (s: unknown) => void);
        return () => void runStore.listeners.delete(set as (s: unknown) => void);
      }, []);
      return s;
    },
  };
});

afterEach(() => vi.unstubAllGlobals());

// Components with a <Link> need a router context; a bare root route is enough.
async function renderWithRouter(ui: React.ReactNode) {
  const root = createRootRoute({ component: () => <>{ui}</> });
  const router = createRouter({
    routeTree: root,
    history: createMemoryHistory({ initialEntries: ["/"] }),
  });
  let result!: ReturnType<typeof render>;
  await act(async () => {
    result = render(<RouterProvider router={router} />);
  });
  return result;
}

// ---- multi-select agent picker ---------------------------------------------------

function PickerHarness({ initial = [], detected = [], removed = [] }: {
  initial?: string[];
  detected?: DetectedAgent[];
  removed?: string[];
}) {
  const [value, setValue] = useState<string[]>(initial);
  return (
    <>
      <AgentPicker value={value} onChange={setValue} detected={detected} removed={removed} />
      <output data-testid="value">{[...value].sort().join(",")}</output>
    </>
  );
}

describe("AgentPicker", () => {
  it("offers Claude Code and Cursor only and selects both at once", async () => {
    const user = userEvent.setup();
    render(<PickerHarness />);
    const boxes = screen.getAllByRole("checkbox");
    expect(boxes).toHaveLength(2);
    for (const label of ["Claude Code", "Cursor"]) {
      expect(screen.getByText(label)).toBeInTheDocument();
    }
    expect(screen.queryByText("VS Code / Copilot")).not.toBeInTheDocument();
    expect(screen.queryByText("Codex")).not.toBeInTheDocument();

    await user.click(screen.getByRole("checkbox", { name: /Claude Code/ }));
    await user.click(screen.getByRole("checkbox", { name: /Cursor/ }));
    expect(screen.getByTestId("value")).toHaveTextContent("claude,cursor");

    await user.click(screen.getByRole("checkbox", { name: /Claude Code/ }));
    expect(screen.getByTestId("value")).toHaveTextContent("cursor");
  });

  it("shows the preselected agents as checked and badges detected ones", () => {
    const detected: DetectedAgent[] = [
      { agent: "cursor", file: ".cursor/mcp.json", key: "mcpServers.whygraph", shape: "stdio", stale: false, tracked: false },
    ];
    render(<PickerHarness initial={["cursor"]} detected={detected} />);
    expect(screen.getByRole("checkbox", { name: /Cursor/ })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: /Claude Code/ })).not.toBeChecked();
    expect(screen.getByText("detected")).toBeInTheDocument();
  });

  it("disables an agent whose entry is being removed instead", () => {
    render(<PickerHarness removed={["cursor"]} />);
    expect(screen.getByRole("checkbox", { name: /Cursor/ })).toHaveAttribute("aria-disabled", "true");
    expect(screen.getByText("entry will be removed")).toBeInTheDocument();
  });
});

// ---- per-file preview states -------------------------------------------------------

function result(agent_files: FileOutcome[], asset_files: FileOutcome[] = []): InitResult {
  return {
    dry_run: true,
    gitignore_added: [],
    hooks: null,
    hooks_error: null,
    agent_files,
    asset_files,
    configured_agents: [],
    needs_confirmation: agent_files.filter((f) => f.status === "needs_confirmation").map((f) => f.file),
    refused: agent_files.filter((f) => f.status === "refused").map((f) => f.file),
    marker_written: false,
    initialized: false,
    custom_db_paths: [],
  };
}

const file = (over: Partial<FileOutcome> & Pick<FileOutcome, "file" | "status">): FileOutcome => ({
  agent: null,
  reason: null,
  snippet: null,
  diff: null,
  ...over,
});

describe("InitPreview", () => {
  const noop = () => {};

  it("renders a badge per status: create, update, up to date", () => {
    render(
      <InitPreview
        result={result([
          file({ file: ".mcp.json", status: "write", agent: "claude" }),
          file({ file: ".cursor/mcp.json", status: "overwrite", agent: "cursor", diff: "-old\n+new" }),
          file({ file: ".codex/config.toml", status: "skip", agent: "codex", reason: "already up to date" }),
        ])}
        selectedAgents={["claude", "cursor", "codex"]}
        confirmed={new Set()}
        onConfirmChange={noop}
      />,
    );
    const row = (f: string) => screen.getByTestId(`file-${f}`);
    expect(within(row(".mcp.json")).getByText("Create")).toHaveAttribute("data-status", "write");
    expect(within(row(".cursor/mcp.json")).getByText("Update")).toHaveAttribute("data-status", "overwrite");
    expect(within(row(".cursor/mcp.json")).getByText("Show changes")).toBeInTheDocument();
    expect(within(row(".codex/config.toml")).getByText("Up to date")).toBeInTheDocument();
    // "Up to date" once: the badge says it, the server's "already up to date" is not repeated (SET-8).
    expect(within(row(".codex/config.toml")).queryByText("already up to date")).toBeNull();
  });

  it("renders the Remove badge for a delete status", () => {
    render(<StatusBadge status="delete" />);
    expect(screen.getByText("Remove")).toHaveAttribute("data-status", "delete");
  });

  it("shows a refused file with a copyable snippet and never a confirm box", async () => {
    const user = userEvent.setup();
    const snippet = '{\n  "servers": { "whygraph": { "type": "http" } }\n}';
    render(
      <InitPreview
        result={result([
          file({
            file: ".vscode/mcp.json",
            status: "refused",
            agent: "vscode",
            reason: "contains comments",
            snippet,
          }),
        ])}
        selectedAgents={["vscode"]}
        confirmed={new Set()}
        onConfirmChange={noop}
      />,
    );
    const row = screen.getByTestId("file-.vscode/mcp.json");
    expect(within(row).getByText("Paste manually")).toHaveAttribute("data-status", "refused");
    expect(within(row).getByText(/will not touch this file/)).toBeInTheDocument();
    expect(row.querySelector("pre")).toHaveTextContent('"whygraph"');
    expect(within(row).queryByRole("checkbox")).toBeNull();

    await user.click(within(row).getByRole("button", { name: "Copy snippet" }));
    expect(await navigator.clipboard.readText()).toBe(snippet);
    expect(await within(row).findByRole("button", { name: "Copied" })).toBeInTheDocument();
  });

  it("shows a tracked file with its diff and a confirm checkbox", async () => {
    const onConfirmChange = vi.fn();
    const user = userEvent.setup();
    render(
      <InitPreview
        result={result([
          file({
            file: ".mcp.json",
            status: "needs_confirmation",
            agent: "claude",
            diff: "--- a/.mcp.json\n+++ b/.mcp.json\n@@\n-  \"command\": \"whygraph-mcp\"\n+  \"url\": \"http://127.0.0.1:${WHYGRAPH_PORT:-8765}/mcp/x\"",
          }),
        ])}
        selectedAgents={["claude"]}
        confirmed={new Set()}
        onConfirmChange={onConfirmChange}
      />,
    );
    const row = screen.getByTestId("file-.mcp.json");
    expect(within(row).getByText("Committed file")).toBeInTheDocument();
    expect(within(row).getByTestId("diff")).toHaveTextContent('"command": "whygraph-mcp"');
    const box = within(row).getByRole("checkbox");
    expect(box).not.toBeChecked();
    await user.click(box);
    expect(onConfirmChange).toHaveBeenCalledWith(".mcp.json", true);
  });

  it("reflects a confirmed file and lists the per-agent notes", () => {
    render(
      <InitPreview
        result={result([file({ file: ".mcp.json", status: "needs_confirmation", agent: "claude", diff: "+x" })])}
        selectedAgents={["claude", "cursor"]}
        confirmed={new Set([".mcp.json"])}
        onConfirmChange={noop}
      />,
    );
    expect(within(screen.getByTestId("file-.mcp.json")).getByRole("checkbox")).toBeChecked();
    const notes = screen.getByTestId("init-preview").querySelector("ul:last-child")!;
    expect(notes).toHaveTextContent(/approve the project's MCP servers/);
    expect(notes).not.toHaveTextContent(/shows up twice/);
  });

  it("summarizes bundled asset files", () => {
    render(
      <InitPreview
        result={result(
          [],
          [
            file({ file: ".claude/agents/a.md", status: "write" }),
            file({ file: ".claude/agents/b.md", status: "skip" }),
          ],
        )}
        selectedAgents={["claude"]}
        confirmed={new Set()}
        onConfirmChange={noop}
      />,
    );
    expect(screen.getByText(/1 to create, 1 already there/)).toBeInTheDocument();
  });

  it("confirms a removed agent's committed files with one checkbox", async () => {
    const user = userEvent.setup();
    const onConfirmChange = vi.fn();
    const tracked = { status: "needs_confirmation" as const, agent: "vscode", reason: "tracked by git", diff: "-x\n" };
    render(
      <InitPreview
        result={result(
          [],
          [
            file({ file: ".github/agents/a.agent.md", ...tracked }),
            file({ file: "AGENTS.md", ...tracked, agent: "codex" }),
            file({ file: ".claude/agents/b.md", status: "needs_confirmation", reason: "edited since WhyGraph installed it" }),
          ],
        )}
        selectedAgents={["claude"]}
        confirmed={new Set()}
        onConfirmChange={onConfirmChange}
      />,
    );
    expect(screen.getByText(/1 edited by you, 2 committed to git/)).toBeInTheDocument();
    expect(within(screen.getByTestId("asset-AGENTS.md")).getByText("Committed file")).toBeInTheDocument();
    expect(within(screen.getByTestId("asset-.claude/agents/b.md")).getByText("Edited")).toBeInTheDocument();
    const row = screen.getByTestId("confirm-tracked-assets");
    expect(row).toHaveTextContent("Remove WhyGraph's 2 committed files");
    await user.click(within(row).getByRole("checkbox"));
    expect(onConfirmChange.mock.calls).toEqual([
      [".github/agents/a.agent.md", true],
      ["AGENTS.md", true],
    ]);
  });

  it("lists an edited asset with its diff, left as is", () => {
    render(
      <InitPreview
        result={result(
          [],
          [
            file({
              file: ".claude/agents/a.md",
              status: "needs_confirmation",
              diff: "--- a/x\n+++ b/x\n-MINE\n+THEIRS\n",
            }),
          ],
        )}
        selectedAgents={["claude"]}
        confirmed={new Set()}
        onConfirmChange={noop}
      />,
    );
    expect(screen.getByText(/1 edited by you/)).toBeInTheDocument();
    expect(screen.getByTestId("asset-.claude/agents/a.md")).toHaveTextContent("Edited");
    expect(screen.getByTestId("diff")).toHaveTextContent("+THEIRS");
  });

  it("counts and lists asset files WhyGraph no longer ships as Remove", () => {
    render(
      <InitPreview
        result={result(
          [],
          [
            file({ file: ".cursor/skills/rationale/SKILL.md", status: "write", agent: "cursor" }),
            file({
              file: ".cursor/commands/rationale.md",
              status: "delete",
              agent: "cursor",
              reason: "no longer shipped by WhyGraph",
              diff: "--- a/.cursor/commands/rationale.md\n+++ b/.cursor/commands/rationale.md\n-OLD\n",
            }),
            file({
              file: ".cursor/commands/whygraph-plan.md",
              status: "needs_confirmation",
              agent: "cursor",
              reason: "no longer shipped by WhyGraph, and edited since it was installed",
              diff: "--- a/x\n+++ b/x\n-MINE\n",
            }),
          ],
        )}
        selectedAgents={["cursor"]}
        confirmed={new Set()}
        onConfirmChange={noop}
      />,
    );
    expect(screen.getByText(/1 to create, 1 to remove, 1 edited by you/)).toBeInTheDocument();
    const removed = screen.getByTestId("asset-.cursor/commands/rationale.md");
    expect(within(removed).getByText("Remove")).toHaveAttribute("data-status", "delete");
    expect(removed).toHaveTextContent("no longer shipped by WhyGraph");
    const edited = screen.getByTestId("asset-.cursor/commands/whygraph-plan.md");
    expect(edited).toHaveTextContent("Edited");
    expect(edited).toHaveTextContent("WhyGraph no longer ships it, but you edited it");
  });

  it("shows Overridden, the overridden count and an upstream diff that opens the asset list", () => {
    render(
      <InitPreview
        result={result(
          [],
          [
            file({
              file: ".claude/agents/planner.md",
              status: "skip",
              agent: "claude",
              override: "append",
            }),
            file({
              file: ".claude/skills/x/SKILL.md",
              status: "skip",
              agent: "claude",
              override: "replace",
              reason: "WhyGraph changed this file since your override was written",
              upstream_diff: "--- a/x\n+++ b/x\n+NEWUPSTREAM\n",
            }),
            file({
              file: ".claude/skills/y/SKILL.md",
              status: "skip",
              agent: "claude",
              override: "replace",
              reason: "WhyGraph changed this file since your override was written; the earlier WhyGraph copy is not kept",
              upstream_diff: "--- a/y\n+++ b/y\n+MINE\n",
            }),
          ],
        )}
        selectedAgents={["claude"]}
        confirmed={new Set()}
        onConfirmChange={noop}
      />,
    );
    expect(screen.getByText(/3 already there, 3 overridden/)).toBeInTheDocument();
    const row = screen.getByTestId("asset-.claude/agents/planner.md");
    expect(within(row).getByTestId("overridden")).toHaveTextContent("Overridden");
    expect(within(row).getByText("Up to date")).toBeInTheDocument();
    const behind = screen.getByTestId("asset-.claude/skills/x/SKILL.md");
    expect(within(behind).getByText("Show WhyGraph's change", { exact: false })).toBeInTheDocument();
    expect(behind.closest("details")).toHaveAttribute("open");
    expect(within(behind).getByTestId("diff")).toHaveTextContent("+NEWUPSTREAM");
    expect(
      within(screen.getByTestId("asset-.claude/skills/y/SKILL.md")).getByText(
        /Show your override against WhyGraph's current copy/,
      ),
    ).toBeInTheDocument();
  });

  it("lets 'switched off' win over 'no longer shipped' on an edited row", () => {
    render(
      <InitPreview
        result={result(
          [],
          [
            file({
              file: ".claude/skills/x/a.md",
              status: "needs_confirmation",
              agent: "claude",
              reason: "switched off in .whygraph-overrides/disabled, and edited since it was installed (no longer shipped)",
              diff: "--- a/x\n+++ b/x\n-MINE\n",
            }),
          ],
        )}
        selectedAgents={["claude"]}
        confirmed={new Set()}
        onConfirmChange={noop}
      />,
    );
    const row = screen.getByTestId("asset-.claude/skills/x/a.md");
    expect(row).toHaveTextContent("switched off in .whygraph-overrides/disabled, but you edited it");
    expect(row).not.toHaveTextContent("no longer ships it");
  });

  it("renders overlay warnings with no asset rows, with detail and unknown-kind fallback", () => {
    const r = result([], []);
    r.overlay_warnings = [
      { path: ".whygraph-overrides/claude-code/agents/planer.md", kind: "unknown_path" },
      {
        path: ".whygraph-overrides/disabled",
        kind: "still_referenced",
        detail: ".claude/skills/whygraph-plan/guard.sh is used by .claude/agents/implementor.md",
      },
      { path: ".whygraph-overrides/claude-code/agents/researcher-external.append.md", kind: "append_frontmatter", detail: "unknown key model" },
      { path: ".whygraph-overrides", kind: "truncated", detail: "3 more" },
      { path: ".whygraph-overrides/x", kind: "brand_new_kind" },
    ];
    render(<InitPreview result={r} selectedAgents={[]} confirmed={new Set()} onConfirmChange={noop} />);
    const box = screen.getByTestId("overlay-warnings");
    expect(box).toHaveTextContent("Matches no file this WhyGraph version ships - .whygraph-overrides/claude-code/agents/planer.md");
    expect(box).toHaveTextContent("Switched off, but still used: .claude/skills/whygraph-plan/guard.sh is used by");
    expect(box).toHaveTextContent("Append ignored: unknown key model - .whygraph-overrides/claude-code/agents/researcher-external.append.md");
    expect(box).toHaveTextContent("More warnings were found than shown - .whygraph-overrides (3 more)");
    expect(box).toHaveTextContent("brand_new_kind - .whygraph-overrides/x");
  });

  it("words an edited file of a switched-off beta skill", () => {
    const edited = file({
      file: ".claude/skills/wg-describe/SKILL.md",
      status: "needs_confirmation",
      reason: "beta skill, switched off in Settings",
    });
    render(
      <InitPreview result={{ ...result([]), asset_files: [edited] }} selectedAgents={["claude"]} confirmed={new Set()} onConfirmChange={noop} />,
    );
    expect(screen.getByText(/the beta skill is switched off, but you edited it/)).toBeInTheDocument();
  });

  it("renders no warnings block for a result without overlay_warnings", () => {
    render(<InitPreview result={result([])} selectedAgents={[]} confirmed={new Set()} onConfirmChange={noop} />);
    expect(screen.queryByTestId("overlay-warnings")).toBeNull();
  });
});

// ---- detected panel -------------------------------------------------------------------

// ---- a declined .claude/settings.json (plan 40 step 12) ---------------------------

describe("InitializeStep with a committed .claude/settings.json", () => {
  const json = (body: unknown) =>
    Promise.resolve(new Response(JSON.stringify(body), { headers: { "content-type": "application/json" } }));

  async function renderStep(pending: FileOutcome[]) {
    const initBodies: Record<string, unknown>[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.endsWith("/init")) {
          const body = JSON.parse(String(init?.body)) as Record<string, unknown>;
          initBodies.push(body);
          const done = body.dry_run !== true;
          return json({
            ...result(done ? [] : pending),
            agent_files: pending,
            dry_run: !done,
            initialized: done,
            marker_written: done,
          });
        }
        if (url.endsWith("/portal/state")) return json({ port: 8765 });
        return json({ slug: "demo", source: "local", agent_files: null });
      }),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    await renderWithRouter(
      <QueryClientProvider client={client}>
        <InitializeStep slug="demo" onDone={() => {}} />
      </QueryClientProvider>,
    );
    return initBodies;
  }

  const settings = file({
    file: ".claude/settings.json",
    status: "needs_confirmation",
    agent: "claude-settings",
    reason: "hooks not installed: confirm to add them to the tracked .claude/settings.json",
    diff: "+    \"SessionStart\": [",
  });

  it("does not disable Set up for a pending .claude/settings.json alone, and sends no confirm for it", async () => {
    const user = userEvent.setup();
    const bodies = await renderStep([file({ file: ".mcp.json", status: "write", agent: "claude" }), settings]);

    const row = await screen.findByTestId("file-.claude/settings.json");
    expect(within(row).getByRole("checkbox", { name: /Add the WhyGraph hooks to this committed file/ })).not.toBeChecked();
    const setUp = screen.getByRole("button", { name: "Set up project" });
    expect(setUp).toBeEnabled();
    expect(screen.queryByTestId("confirm-hint")).not.toBeInTheDocument();

    await user.click(setUp);
    await waitFor(() => expect(bodies.find((b) => b.dry_run !== true)?.confirm_tracked).toEqual([]));
  });

  it("offers no beta switch and sends no beta_skills", async () => {
    const bodies = await renderStep([file({ file: ".mcp.json", status: "write", agent: "claude" })]);
    await screen.findByRole("button", { name: "Set up project" });
    await waitFor(() => expect(bodies.length).toBeGreaterThan(0));
    expect(screen.queryByRole("checkbox", { name: /Describe commits with Claude Code/ })).toBeNull();
    expect(bodies.every((b) => !("beta_skills" in b))).toBe(true);
  });

  it("sends the confirmation when the hooks box is ticked", async () => {
    const user = userEvent.setup();
    const bodies = await renderStep([settings]);

    const row = await screen.findByTestId("file-.claude/settings.json");
    await user.click(within(row).getByRole("checkbox"));
    await user.click(screen.getByRole("button", { name: "Set up project" }));
    await waitFor(() =>
      expect(bodies.find((b) => b.dry_run !== true)?.confirm_tracked).toEqual([".claude/settings.json"]),
    );
  });

  it("still disables Set up for a pending .mcp.json", async () => {
    await renderStep([
      file({ file: ".mcp.json", status: "needs_confirmation", agent: "claude", diff: "+x" }),
      settings,
    ]);

    await screen.findByTestId("file-.mcp.json");
    expect(screen.getByRole("button", { name: "Set up project" })).toBeDisabled();
    expect(screen.getByTestId("confirm-hint")).toHaveTextContent("Confirm the committed file above");
  });
});

describe("DetectedPanel", () => {
  const detected: Detected = {
    existing_db: true,
    managed_hooks: ["post-commit", "post-merge"],
    detected_agents: [
      { agent: "claude", file: ".mcp.json", key: "mcpServers.whygraph", shape: "stdio", stale: false, tracked: true },
      { agent: "cursor", file: ".cursor/mcp.json", key: "mcpServers.whygraph", shape: "stdio", stale: false, tracked: false },
      { agent: "vscode", file: ".vscode/mcp.json", key: "mcpServers.whygraph", shape: "stdio", stale: true, tracked: false },
    ],
    custom_db_paths: [
      {
        key: "codegraph_db",
        path: "/data/old/codegraph.db",
        exists: true,
        message: "CodeGraph data at /data/old/codegraph.db will not be used; the portal reads .codegraph/codegraph.db.",
      },
      { key: "codegraph_db", path: "/gone/codegraph2.db", exists: false, message: "gone" },
    ],
  };

  it("lists the existing db, the hooks, each agent entry and the custom path warning", () => {
    render(<DetectedPanel detected={detected} removed={[]} onActionChange={() => {}} />);
    const panel = screen.getByTestId("detected-panel");
    expect(panel).toHaveTextContent("Existing history");
    expect(panel).toHaveTextContent("History found in the portal (re-attached)");
    expect(panel).not.toHaveTextContent("reused and migrated");
    expect(panel).toHaveTextContent("earlier WhyGraph");
    expect(panel).toHaveTextContent("post-commit, post-merge");
    expect(panel).toHaveTextContent("Claude Code entry");
    expect(panel).toHaveTextContent("committed to git");
    // A retired agent's entry has no Migrate choice: it is removed, with the reason.
    expect(panel).toHaveTextContent("VS Code / Copilot entry");
    expect(screen.getByTestId("retired-vscode")).toHaveTextContent("Will be removed");
    expect(panel).toHaveTextContent("VS Code and Codex are no longer supported");
    expect(screen.queryByRole("group", { name: "VS Code / Copilot entry" })).not.toBeInTheDocument();
    // Only a custom DB that still exists is warned about, with its path.
    const warnings = screen.getAllByTestId("custom-db-warning");
    expect(warnings).toHaveLength(1);
    expect(warnings[0]).toHaveTextContent("/data/old/codegraph.db");
    expect(warnings[0]).toHaveTextContent(/will not be used/);
  });

  it("a re-attached history alone does not claim an earlier WhyGraph", () => {
    render(
      <DetectedPanel
        detected={{ existing_db: true, managed_hooks: [], detected_agents: [], custom_db_paths: [] }}
        removed={[]}
        onActionChange={() => {}}
      />,
    );
    const panel = screen.getByTestId("detected-panel");
    expect(panel).toHaveTextContent("History found in the portal (re-attached)");
    expect(panel).not.toHaveTextContent("earlier WhyGraph");
  });

  it("offers migrate / remove per entry and reports the choice", async () => {
    const onActionChange = vi.fn();
    const user = userEvent.setup();
    render(<DetectedPanel detected={detected} removed={["cursor"]} onActionChange={onActionChange} />);
    const claude = screen.getByRole("group", { name: "Claude Code entry" });
    const cursor = screen.getByRole("group", { name: "Cursor entry" });
    expect(within(claude).getByRole("button", { name: "Migrate to HTTP" })).toHaveAttribute("aria-pressed", "true");
    expect(within(cursor).getByRole("button", { name: "Remove entry" })).toHaveAttribute("aria-pressed", "true");

    await user.click(within(claude).getByRole("button", { name: "Remove entry" }));
    expect(onActionChange).toHaveBeenCalledWith("claude", "remove");
    await user.click(within(cursor).getByRole("button", { name: "Migrate to HTTP" }));
    expect(onActionChange).toHaveBeenCalledWith("cursor", "migrate");
  });

  it("warns about the user's own CodeGraph and feeds the replace checkbox (entries only)", async () => {
    const onReplaceCodegraph = vi.fn();
    const user = userEvent.setup();
    render(
      <DetectedPanel
        detected={{
          existing_db: false,
          managed_hooks: [],
          detected_agents: [],
          custom_db_paths: [],
          codegraph_entries: [{ agent: "claude", file: ".mcp.json", key: "mcpServers.codegraph", shape: "stdio", tracked: true }],
          codegraph_sections: ["AGENTS.md"],
          codegraph_hooks: ["/repo/.git/hooks/post-commit"],
        }}
        removed={[]}
        onActionChange={() => {}}
        replaceCodegraph={[]}
        onReplaceCodegraph={onReplaceCodegraph}
      />,
    );
    const panel = screen.getByTestId("detected-panel");
    expect(panel).toHaveTextContent("Your own CodeGraph server - the portal serves CodeGraph for this project.");
    expect(screen.getByTestId("foreign-codegraph")).toHaveTextContent(".mcp.json");
    expect(screen.getByTestId("foreign-codegraph-section")).toHaveTextContent("AGENTS.md");
    expect(screen.getByTestId("foreign-codegraph-hook")).toHaveTextContent("post-commit");
    // Only the entry offers a replace; sections and hooks have no toggle.
    const boxes = screen.getAllByRole("checkbox", { name: "Replace with the portal's CodeGraph" });
    expect(boxes).toHaveLength(1);
    await user.click(boxes[0]);
    expect(onReplaceCodegraph).toHaveBeenCalledWith(".mcp.json", true);
  });

  it("renders nothing for a repo with no earlier state", () => {
    const { container } = render(
      <DetectedPanel
        detected={{ existing_db: false, managed_hooks: [], detected_agents: [], custom_db_paths: [] }}
        removed={[]}
        onActionChange={() => {}}
      />,
    );
    expect(container).toBeEmptyDOMElement();
  });
});

// ---- not-shared alert -------------------------------------------------------------------

describe("NotSharedAlert", () => {
  it("shows the exact backend command, copies it, and re-checks on demand", async () => {
    const onCheckAgain = vi.fn();
    const user = userEvent.setup();
    const command = "whygraph up --add-folder '/Users/me/My Work'";
    render(<NotSharedAlert command={command} onCheckAgain={onCheckAgain} />);

    expect(screen.getByRole("alert")).toHaveTextContent("This folder isn't shared with the portal");
    expect(screen.getByText(command)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Copy" }));
    expect(await navigator.clipboard.readText()).toBe(command);
    await user.click(screen.getByRole("button", { name: "Check again" }));
    expect(onCheckAgain).toHaveBeenCalledTimes(1);
  });
});

// ---- cost card --------------------------------------------------------------------------

describe("EstimateBody: Describe core and Describe all", () => {
  const base = {
    commits: 1204,
    upper_bound: true,
    large_commits: 0,
    model: { provider: "anthropic", model: "claude-haiku-4-5" },
    tokens: null,
    cost: { usd: 4.6, low: 2.3, high: 6.9, currency: "USD", prices_as_of: "2026-09-01" },
    missing_key: null,
    file_slices: 40,
    core: {
      commits: 300,
      file_slices: 25,
      files: 61,
      selection: "codegraph" as const,
      stale: false,
      as_of: "2026-11-11T12:00:00+00:00",
      cost: { usd: 1.1, low: 0.5, high: 1.7, currency: "USD", prices_as_of: "2026-09-01" },
    },
  };
  type Est = Parameters<typeof EstimateBody>[0]["estimate"];
  const view = (estimate: Est, onDescribe = vi.fn()) =>
    renderWithRouter(
      <EstimateBody slug="a" estimate={estimate} canDescribe canConfigure onDescribe={onDescribe} onLater={() => {}} />,
    );
  const coreButton = () => screen.getByRole("button", { name: "Describe core" });

  it("shows both lines, both buttons and the helper text, and sends the scope", async () => {
    const onDescribe = vi.fn();
    const user = userEvent.setup();
    await view(base, onDescribe);
    expect(screen.getByTestId("estimate-core")).toHaveTextContent(
      "Core: 300 commits in 61 files + 25 file changes (about $1.10) · as of",
    );
    expect(screen.getByTestId("estimate-core")).not.toHaveTextContent("may have new commits");
    expect(screen.getByTestId("estimate-all")).toHaveTextContent("All: 1,204 commits + 40 file changes (about $4.60)");
    expect(screen.getByTestId("core-help")).toHaveTextContent(
      "Core covers the commits behind the files the rest of your code depends on. It refreshes first",
    );
    await user.click(coreButton());
    await user.click(screen.getByRole("button", { name: "Describe all" }));
    expect(onDescribe.mock.calls).toEqual([["core"], ["all"]]);
    expect(screen.getByRole("button", { name: "Later" })).toBeEnabled();
  });

  it("omits '+ K file changes' at zero, flags a stale core, and names the all-text fallback", async () => {
    await view({ ...base, file_slices: 0, core: { ...base.core, file_slices: 0, stale: true, selection: "all_text" } });
    expect(screen.getByTestId("estimate-core")).toHaveTextContent("may have new commits");
    expect(screen.getByTestId("estimate-core")).not.toHaveTextContent("file change");
    expect(screen.getByTestId("estimate-all")).not.toHaveTextContent("file change");
    expect(screen.getByTestId("scan-estimate")).toHaveTextContent("No usable code index, so core covers every text file.");
  });

  it("disables core with the reason: still being found, not scanned yet, all described", async () => {
    let r = await view({ ...base, core: null, core_progress: { done: 400, total: 700 } });
    expect(coreButton()).toBeDisabled();
    expect(coreButton()).toHaveAccessibleDescription(
      "Core commits are still being found (400 of 700); run a Quick rescan to continue",
    );
    expect(screen.getByRole("button", { name: "Describe all" })).toBeEnabled();
    r.unmount();
    r = await view({ ...base, core: null });
    expect(coreButton()).toHaveAccessibleDescription("Core commits are found by a scan; run a Quick rescan");
    r.unmount();
    const zero = { ...base.core, commits: 0, file_slices: 0 };
    r = await view({ ...base, core: zero });
    expect(coreButton()).toBeDisabled();
    expect(coreButton()).toHaveAccessibleDescription("Core commits are all described");
    r.unmount();
    // A stale core stays enabled even with nothing waiting (I24).
    await view({ ...base, core: { ...zero, stale: true } });
    expect(coreButton()).toBeEnabled();
  });

  it("offers Describe core without the file slices, at its own price", async () => {
    const onDescribe = vi.fn();
    const user = userEvent.setup();
    const commitsOnly = {
      commits: 300,
      file_slices: 0,
      cost: { usd: 0.4, low: 0.2, high: 0.6, currency: "USD", prices_as_of: "2026-09-01" },
    };
    await view({ ...base, core: { ...base.core, commits_only: commitsOnly } }, onDescribe);
    const box = screen.getByRole("checkbox", { name: /Also describe large commits file by file/ });
    expect(box).toBeChecked();
    expect(screen.getByTestId("estimate-core-slices")).toHaveTextContent("(25 file changes, about $0.70 more)");
    await user.click(coreButton());
    await user.click(box);
    expect(screen.getByTestId("estimate-core")).toHaveTextContent("Core: 300 commits in 61 files (about $0.40) · as of");
    await user.click(coreButton());
    expect(onDescribe.mock.calls).toEqual([["core"], ["core_commits"]]);
  });

  it("unticked with only file slices waiting, Describe core says why it is disabled", async () => {
    const user = userEvent.setup();
    const commitsOnly = { commits: 0, file_slices: 0 };
    await view({ ...base, core: { ...base.core, commits: 0, commits_only: commitsOnly } });
    expect(coreButton()).toBeEnabled();
    await user.click(screen.getByRole("checkbox", { name: /Also describe large commits file by file/ }));
    expect(coreButton()).toBeDisabled();
    expect(coreButton()).toHaveAccessibleDescription(
      "Core commits are all described; tick the box to describe the large commits' file changes",
    );
  });

  it("hides the file-slices choice with no slices waiting or no commits-only figure", async () => {
    const commitsOnly = { commits: 300, file_slices: 0 };
    const r = await view({ ...base, core: { ...base.core, file_slices: 0, commits_only: commitsOnly } });
    expect(screen.queryByTestId("estimate-core-slices")).toBeNull();
    r.unmount();
    await view(base);
    expect(screen.queryByTestId("estimate-core-slices")).toBeNull();
  });

  it("missing_key disables both; cost_hidden shows counts without prices", async () => {
    const r = await view({ ...base, missing_key: "anthropic" });
    expect(coreButton()).toBeDisabled();
    expect(screen.getByRole("button", { name: "Describe all" })).toBeDisabled();
    r.unmount();
    await view({ ...base, cost: null, cost_hidden: true, core: { ...base.core, cost: null } });
    expect(screen.getByTestId("estimate-core")).toHaveTextContent("Core: 300 commits in 61 files + 25 file changes · as of");
    expect(screen.getByTestId("scan-estimate")).not.toHaveTextContent("$");
  });
});

describe("EstimateBody", () => {
  const estimate = {
    commits: 1204,
    upper_bound: true,
    large_commits: 3,
    model: { provider: "anthropic", model: "claude-haiku-4-5" },
    tokens: {
      input: 2_400_000,
      output: 310_000,
      input_range: { low: 1_200_000, high: 3_600_000 },
      output_range: { low: 150_000, high: 450_000 },
    },
    cost: { usd: 4.6, low: 2.3, high: 6.9, currency: "USD", prices_as_of: "2026-09-01" },
    missing_key: null,
  };

  it("shows commits (upper bound), model, tokens and cost, with both choices", async () => {
    const onDescribe = vi.fn();
    const onLater = vi.fn();
    const user = userEvent.setup();
    render(
      <EstimateBody slug="a" estimate={estimate} canDescribe canConfigure onDescribe={onDescribe} onLater={onLater} />,
    );
    const card = screen.getByTestId("scan-estimate");
    expect(card).toHaveTextContent("1,204 commits to describe");
    expect(card).toHaveTextContent("(upper bound)");
    expect(card).toHaveTextContent("Model: Anthropic, claude-haiku-4-5");
    expect(screen.getByTestId("estimate-tokens")).toHaveTextContent("2.4M input and 310k output tokens");
    expect(card).toHaveTextContent("About $4.60 (between $2.30 and $6.90)");
    await user.click(screen.getByRole("button", { name: "Describe all" }));
    await user.click(screen.getByRole("button", { name: "Later" }));
    expect(onDescribe).toHaveBeenCalledWith("all");
    expect(onLater).toHaveBeenCalled();
  });

  it("words a cost under a cent readably: never '~<$0.01' (IMP-6)", () => {
    render(
      <EstimateBody
        slug="a"
        estimate={{ ...estimate, commits: 1, cost: { usd: 0.004, low: 0.002, high: 0.006, currency: "USD", prices_as_of: "2026-09-01" } }}
        canDescribe
        canConfigure
        onDescribe={() => {}}
        onLater={() => {}}
      />,
    );
    const line = screen.getByTestId("estimate-cost");
    expect(line).toHaveTextContent("Less than $0.01");
    expect(line).not.toHaveTextContent("<$");
    expect(line).not.toHaveTextContent("~");
  });

  it("shows tokens only for an unpriced model", () => {
    render(
      <EstimateBody slug="a" estimate={{ ...estimate, cost: null }} canDescribe canConfigure onDescribe={() => {}} onLater={() => {}} />,
    );
    expect(screen.getByTestId("scan-estimate")).toHaveTextContent("tokens only");
  });

  it("disables both describe buttons while the provider has no key and links to the model settings", async () => {
    await renderWithRouter(
      <EstimateBody
        slug="a"
        estimate={{ ...estimate, missing_key: "anthropic" }}
        canDescribe
        canConfigure
        onDescribe={() => {}}
        onLater={() => {}}
      />,
    );
    expect(screen.getByRole("button", { name: "Describe all" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Describe core" })).toBeDisabled();
    // Information, not an error (IMP-3).
    expect(screen.getByTestId("missing-key")).toHaveTextContent("No Anthropic key yet");
    expect(screen.getByRole("link", { name: "Add a key in Settings" })).toHaveAttribute(
      "href",
      "/p/a/settings?section=models",
    );
  });

  it("shows the count without a price or tokens when the cost is hidden (R6)", () => {
    render(
      <EstimateBody
        slug="a"
        estimate={{ ...estimate, tokens: null, cost: null, cost_hidden: true }}
        canDescribe={false}
        canConfigure={false}
        onDescribe={() => {}}
        onLater={() => {}}
      />,
    );
    const card = screen.getByTestId("scan-estimate");
    expect(card).toHaveTextContent("1,204 commits are waiting for descriptions. Ask a project admin to describe them.");
    expect(card).not.toHaveTextContent(/tokens hidden|no price on file|\$/i);
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("says one commit is waiting, and offers Describe all to someone who may", () => {
    render(
      <EstimateBody
        slug="a"
        estimate={{ ...estimate, commits: 1, tokens: null, cost: null, cost_hidden: true }}
        canDescribe
        canConfigure={false}
        onDescribe={() => {}}
        onLater={() => {}}
      />,
    );
    expect(screen.getByTestId("scan-estimate")).toHaveTextContent("1 commit is waiting for descriptions.");
    expect(screen.getByTestId("scan-estimate")).not.toHaveTextContent("Ask a project admin");
    expect(screen.getByRole("button", { name: "Describe all" })).toBeEnabled();
  });

  it("pluralizes the very large commits line", () => {
    const { rerender } = render(
      <EstimateBody slug="a" estimate={{ ...estimate, large_commits: 1 }} canDescribe canConfigure onDescribe={() => {}} onLater={() => {}} />,
    );
    expect(screen.getByTestId("scan-estimate")).toHaveTextContent("1 very large commit is described file by file");
    rerender(
      <EstimateBody slug="a" estimate={{ ...estimate, large_commits: 3 }} canDescribe canConfigure onDescribe={() => {}} onLater={() => {}} />,
    );
    expect(screen.getByTestId("scan-estimate")).toHaveTextContent("3 very large commits are described file by file");
  });

  it("tells an empty history from a fully described one (BUG-14)", () => {
    const { rerender } = render(
      <EstimateBody slug="a" estimate={{ ...estimate, commits: 0 }} totalCommits={0} canDescribe canConfigure onDescribe={() => {}} onLater={() => {}} />,
    );
    expect(screen.getByTestId("scan-estimate")).toHaveTextContent("No commits yet. Push some history, then rescan.");
    rerender(
      <EstimateBody slug="a" estimate={{ ...estimate, commits: 0 }} totalCommits={40} canDescribe canConfigure onDescribe={() => {}} onLater={() => {}} />,
    );
    expect(screen.getByTestId("scan-estimate")).toHaveTextContent("every reachable commit already has a description");
  });

  it("leaves the choices to the caller with actions off (the wizard footer)", () => {
    render(
      <EstimateBody slug="a" estimate={estimate} actions={false} canDescribe canConfigure onDescribe={() => {}} onLater={() => {}} />,
    );
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.getByTestId("estimate-cost")).toHaveTextContent("between $2.30 and $6.90");
  });
});

// ---- the stepper ---------------------------------------------------------------------------

describe("WizardSteps", () => {
  const labels = () =>
    within(screen.getByRole("list", { name: "Steps" }))
      .getAllByRole("listitem")
      .map((li) => li.textContent)
      .filter(Boolean);

  it("orders the steps per mode", () => {
    const { rerender } = render(<WizardSteps current="source" mode="local" />);
    expect(labels()).toEqual(["1Source", "2Set up", "3Configure"]);
    rerender(<WizardSteps current="source" mode="production" />);
    expect(labels()).toEqual(["1Source", "2Configure"]);
    rerender(<WizardSteps current="source" mode="linked" />);
    expect(labels()).toEqual(["1Source", "2Set up"]);
  });

  it("collapses to one line below sm", () => {
    render(<WizardSteps current="setup" mode="local" />);
    expect(screen.getByTestId("wizard-step-compact")).toHaveTextContent("Step 2 of 3 - Set up");
    const list = screen.getByRole("list", { name: "Steps" }).className.split(" ");
    expect(list).toEqual(expect.arrayContaining(["hidden", "sm:flex"]));
    expect(screen.getByTestId("wizard-step-compact").className).toMatch(/sm:hidden/);
  });

  it("marks the current step, and ticks it once complete", () => {
    const { rerender } = render(<WizardSteps current="configure" mode="local" />);
    const configure = () =>
      within(screen.getByRole("list", { name: "Steps" })).getByText("Configure").closest("li")!;
    expect(configure()).toHaveAttribute("aria-current", "step");
    expect(configure()).toHaveAttribute("data-state", "current");
    rerender(<WizardSteps current="configure" mode="local" complete />);
    expect(configure()).toHaveAttribute("data-state", "done");
  });

  it("links an earlier step back to its page", async () => {
    await renderWithRouter(<WizardSteps current="configure" mode="local" slug="a" />);
    expect(screen.getByRole("link", { name: /Set up/ })).toHaveAttribute("href", "/p/a/init?step=setup");
    expect(screen.queryByRole("link", { name: /Source/ })).toBeNull();
  });
});

// ---- the one progress bar -----------------------------------------------------------------------

describe("ScanProgress", () => {
  const ev = (event: object) => ({ type: "event", event }) as Parameters<typeof reduceScanRun>[1];
  const fold = (events: object[]) => events.map(ev).reduce(reduceScanRun, initialScanRunState);

  it("shows one bar, the status line, a checklist with human labels and Show details", async () => {
    const state = fold([
      { type: "start", phase_total: 2, phases: ["Structural crawl", "LLM descriptions"] },
      { type: "phase", phase: 1, title: "Structural crawl" },
      { type: "task", name: "git", completed: 1240, total: 5300 },
      { type: "task", name: "codegraph", completed: 0, total: null },
    ]);
    await renderWithRouter(<ScanProgress slug="a" runId={7} state={state} />);
    expect(screen.getAllByRole("progressbar")).toHaveLength(1);
    expect(screen.getByTestId("scan-status")).toHaveTextContent("Reading git history - 1,240 of 5,300 commits");
    const steps = within(screen.getByTestId("scan-steps"));
    expect(steps.getByText("Git history and GitHub")).toBeInTheDocument();
    expect(steps.getByText("Commit descriptions")).toBeInTheDocument();
    expect(steps.getByText("Code index")).toBeInTheDocument();
    expect(steps.getByText("1,240 of 5,300")).toBeInTheDocument();
    // No raw crawler names.
    expect(screen.queryByText("git")).toBeNull();
    expect(screen.queryByText("codegraph")).toBeNull();
    expect(screen.getByRole("link", { name: "Show details" })).toHaveAttribute("href", "/p/a/scans/7");
  });

  it("is indeterminate until a total is known", async () => {
    const state = fold([{ type: "start", phase_total: 2 }, { type: "phase", phase: 1, title: "Structural crawl" }]);
    await renderWithRouter(<ScanProgress slug="a" runId={7} state={state} />);
    expect(screen.getByRole("progressbar")).not.toHaveAttribute("aria-valuenow");
    expect(screen.getByTestId("scan-status")).toHaveTextContent("Reading git history");
  });

  it("names the repository a production import clones", async () => {
    const state = fold([{ type: "sync", status: "cloning", full_name: "acme/api" }]);
    await renderWithRouter(<ScanProgress slug="a" runId={7} state={state} />);
    expect(screen.getByTestId("scan-status")).toHaveTextContent("Cloning acme/api");
    expect(within(screen.getByTestId("scan-steps")).getByText("Clone the repository")).toBeInTheDocument();
  });
});


// ---- the purpose option in the wizard (plan 41, AC 9) -------------------------------

describe("WizardConfigure purpose option", () => {
  const json = (body: unknown, status = 200) =>
    new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
  let posts: number;
  let missingKey: string | null;
  let permissions: string[];

  const purposeBody = () => ({
    confirmed: null,
    proposed: null,
    running: false,
    last_run: null,
    stale: null,
    can_generate: true,
    estimate: {
      model: { provider: "anthropic", model: "claude-haiku-4-5" },
      tokens: null,
      cost: { usd: 0.01, low: 0.005, high: 0.02, currency: "USD", prices_as_of: "2026-10-01" },
      cost_hidden: false,
      missing_key: missingKey,
    },
  });

  function project() {
    return {
      slug: "alpha",
      name: "Alpha",
      source: "local",
      root: "/repos/alpha",
      remote_url: null,
      initialized: true,
      last_scan_at: null,
      root_status: "ok",
      running_scan: null,
      permissions,
      my_role: "admin",
      agents: [],
      stats: null,
    };
  }

  function stubFetch() {
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(String(input), "http://127.0.0.1:8765");
        const path = url.pathname;
        const method = init?.method ?? "GET";
        if (path === "/api/portal/state")
          return Promise.resolve(json({ mode: "local", setup_complete: true, user: { uid: "u1", role: "owner" } }));
        if (path === "/api/projects/alpha/purpose") {
          if (method === "POST") posts += 1;
          return Promise.resolve(json(purposeBody()));
        }
        if (path === "/api/projects/alpha/scans/5")
          return Promise.resolve(json({ id: 5, trigger: "manual", analyze: false, status: "running" }));
        if (path === "/api/projects/alpha") return Promise.resolve(json(project()));
        return Promise.resolve(json({ error: "unhandled" }, 404));
      }),
    );
  }

  async function mountWizard() {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    await renderWithRouter(
      <QueryClientProvider client={client}>
        <WizardConfigure
          slug="alpha"
          project={project() as unknown as Parameters<typeof WizardConfigure>[0]["project"]}
          runId={5}
          onRun={() => {}}
        />
      </QueryClientProvider>,
    );
  }

  const running = { ...initialScanRunState };
  const ended = (finished: "ok" | "failed") => ({ ...initialScanRunState, finished });

  beforeEach(() => {
    posts = 0;
    missingKey = null;
    permissions = ["project.read", "project.scan", "project.scan_full", "project.configure"];
    runStore.listeners.clear();
    runStore.state = running;
    stubFetch();
  });

  it("is unticked by default, shows the cost, and posts once after the run is ok", async () => {
    const user = userEvent.setup();
    await mountWizard();
    const box = await screen.findByRole("checkbox", { name: /Describe the project's purpose/ });
    expect(box).not.toBeChecked();
    expect(await screen.findByText(/about \$0\.01 on Anthropic, claude-haiku-4-5/)).toBeInTheDocument();
    await user.click(box);
    expect(box).toBeChecked();
    expect(posts).toBe(0);
    await act(async () => runStore.set(ended("ok")));
    await waitFor(() => expect(posts).toBe(1));
    expect(await screen.findByTestId("purpose-card")).toBeInTheDocument();
    expect(screen.queryByTestId("purpose-option")).toBeNull();
    await act(async () => runStore.set({ ...ended("ok") }));
    expect(posts).toBe(1);
  });

  it("posts nothing when the box stays unticked", async () => {
    await mountWizard();
    await screen.findByRole("checkbox", { name: /Describe the project's purpose/ });
    await act(async () => runStore.set(ended("ok")));
    await screen.findByTestId("purpose-card");
    expect(posts).toBe(0);
  });

  it("posts nothing when the run does not end ok", async () => {
    const user = userEvent.setup();
    await mountWizard();
    await user.click(await screen.findByRole("checkbox", { name: /Describe the project's purpose/ }));
    await act(async () => runStore.set(ended("failed")));
    await waitFor(() => expect(screen.getByTestId("scan-failed")).toBeInTheDocument());
    expect(posts).toBe(0);
  });

  it("posts nothing when it unmounts before the run is ok", async () => {
    const user = userEvent.setup();
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const root = createRootRoute({
      component: () => (
        <QueryClientProvider client={client}>
          <WizardConfigure
            slug="alpha"
            project={project() as unknown as Parameters<typeof WizardConfigure>[0]["project"]}
            runId={5}
            onRun={() => {}}
          />
        </QueryClientProvider>
      ),
    });
    const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ["/"] }) });
    let view!: ReturnType<typeof render>;
    await act(async () => {
      view = render(<RouterProvider router={router} />);
    });
    await user.click(await screen.findByRole("checkbox", { name: /Describe the project's purpose/ }));
    view.unmount();
    await act(async () => runStore.set(ended("ok")));
    expect(posts).toBe(0);
  });

  it("disables the box with a reason when the key is missing, and hides it without project.scan_full", async () => {
    missingKey = "anthropic";
    await mountWizard();
    const box = await screen.findByRole("checkbox", { name: /Describe the project's purpose/ });
    await waitFor(() => expect(box).toBeDisabled());
    expect(screen.getByTestId("purpose-option-reason")).toBeInTheDocument();
  });

  it("is not offered to a caller without project.scan_full", async () => {
    permissions = ["project.read", "project.scan"];
    await mountWizard();
    await screen.findByTestId("wizard-estimate");
    expect(screen.queryByTestId("purpose-option")).toBeNull();
  });

  it("shows the checkout-branch notice above the import card when the scan was behind the default branch", async () => {
    const behind = { current: "feature", default: "main", ahead: 1, behind: 3 };
    const base = project();
    const withBranch = (branch: typeof behind | null) => ({
      ...base,
      last_scan_at: "2026-10-01T00:00:00+00:00",
      last_scan_stats: { commits: 5, described_pct: 0, rationale_cards: 0, as_of: "2026-10-01T00:00:00+00:00", branch },
    });
    const mount = async (p: unknown) => {
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      await renderWithRouter(
        <QueryClientProvider client={client}>
          <WizardConfigure slug="alpha" project={p as Parameters<typeof WizardConfigure>[0]["project"]} runId={null} onRun={() => {}} />
        </QueryClientProvider>,
      );
    };
    await mount(withBranch(behind));
    const alert = await screen.findByTestId("checkout-branch");
    expect(alert).toHaveTextContent("On feature, 3 commits behind main");
    expect(alert).toHaveTextContent("History includes all of main");
  });

  it("shows no checkout-branch notice on the default branch", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const p = {
      ...project(),
      last_scan_at: "2026-10-01T00:00:00+00:00",
      last_scan_stats: {
        commits: 5,
        described_pct: 0,
        rationale_cards: 0,
        as_of: "2026-10-01T00:00:00+00:00",
        branch: { current: "main", default: "main", ahead: 0, behind: 0 },
      },
    };
    await renderWithRouter(
      <QueryClientProvider client={client}>
        <WizardConfigure slug="alpha" project={p as unknown as Parameters<typeof WizardConfigure>[0]["project"]} runId={null} onRun={() => {}} />
      </QueryClientProvider>,
    );
    await screen.findByTestId("wizard-estimate");
    expect(screen.queryByTestId("checkout-branch")).toBeNull();
  });
});
