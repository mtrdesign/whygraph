// The two agents the portal can wire (`agents.py`), with what the Set up step
// tells the user about each one (M2f-3 plan section 4.9: plain words, the real port).
// VS Code / Copilot and Codex are retired (plan 66): `RETIRED_AGENTS` keeps their
// labels and files so a project that still has their wiring shows them by name.

export interface AgentInfo {
  id: "claude" | "cursor";
  label: string;
  /** The MCP config file the portal writes, relative to the repo root. */
  file: string;
  /** Everything Initialize adds for the agent, in plain words (IMP-10). */
  adds: string;
  /** How the entry finds the portal, for the portal's real `port` (BUG-16). */
  portNote: (port: number | string) => string;
  /** A caveat worth seeing before initializing, if any. */
  note?: string;
}

/** What a teammate whose portal runs on another port does with a literal port. */
const OTHER_PORT = "A teammate whose portal runs on another port changes it in their copy.";

export const AGENTS: AgentInfo[] = [
  {
    id: "claude",
    label: "Claude Code",
    file: ".mcp.json",
    adds: "Adds .mcp.json (whygraph and codegraph entries) and .claude/ for Claude Code.",
    portNote: (port) => `Connects on port ${port}. Safe to commit: each teammate's portal port is used.`,
    note: "Claude Code asks you to approve the project's MCP servers (whygraph and codegraph) the first time it opens the repo.",
  },
  {
    id: "cursor",
    label: "Cursor",
    file: ".cursor/mcp.json",
    adds: "Adds .cursor/mcp.json (whygraph and codegraph entries) and .cursor/ for Cursor.",
    portNote: (port) => `Connects on port ${port}. ${OTHER_PORT}`,
  },
];

/** An agent WhyGraph no longer supports: its wiring is only ever removed. */
export interface RetiredAgentInfo {
  id: "vscode" | "codex";
  label: string;
  /** The MCP config file WhyGraph wrote, relative to the repo root. */
  file: string;
}

export const RETIRED_AGENTS: RetiredAgentInfo[] = [
  { id: "vscode", label: "VS Code / Copilot", file: ".vscode/mcp.json" },
  { id: "codex", label: "Codex", file: ".codex/config.toml" },
];

/**
 * The reason `remove_agent_files` gives a file it leaves until the person confirms
 * it, because git tracks it (`assets.py` `_TRACKED`). Such a file is confirmed
 * through `confirm_tracked`, never through "Overwrite my edits too".
 */
export const TRACKED_REASON = "tracked by git";

/** Asset files left until the person confirms them because git tracks them. */
export const trackedAssets = (files: readonly { status: string; reason?: string | null; file: string }[]): string[] =>
  files.filter((f) => f.status === "needs_confirmation" && f.reason === TRACKED_REASON).map((f) => f.file);

/** Why a retired agent's wiring is removed (the Set up step's reason). */
export const RETIRED_REASON = "VS Code and Codex are no longer supported";

export const isRetiredAgent = (id: string): boolean => RETIRED_AGENTS.some((a) => a.id === id);

/** Label and file of any agent id, supported or retired. */
export const agentInfo = (id: string): AgentInfo | RetiredAgentInfo | undefined =>
  AGENTS.find((a) => a.id === id) ?? RETIRED_AGENTS.find((a) => a.id === id);

/** Claude Code's hooks file (Cursor runs these hooks too). */
export const CLAUDE_SETTINGS_FILE = ".claude/settings.json";

/** Cursor's hooks file, written only when Claude Code keeps no hooks. */
export const CURSOR_HOOKS_FILE = ".cursor/hooks.json";

/**
 * Whether `file` is an agent hooks file. A pending confirmation for one never
 * blocks Set up or Save: unconfirmed, the hooks just stay uninstalled (the
 * backend still writes the markers), so it is left out of every "confirm the
 * committed file" gate.
 */
export const isHooksFile = (file: string): boolean =>
  file === CLAUDE_SETTINGS_FILE || file === CURSOR_HOOKS_FILE;

/** Notes that depend on the combination of selected agents. */
export function selectionNotes(selected: readonly string[]): string[] {
  const notes: string[] = [];
  for (const a of AGENTS) {
    // Each note already names its agent.
    if (selected.includes(a.id) && a.note) notes.push(a.note);
  }
  return notes;
}

/**
 * The entry to paste into an agent's MCP config to connect to a project, derived
 * from the project's MCP URL. It mirrors `agents.render_http_snippet` (the same
 * per-agent port forms as the files Initialize writes): Claude Code interpolates
 * the port, Cursor gets it literally.
 */
export function mcpSnippet(agent: AgentInfo["id"], mcpUrl: string): string {
  let host = "127.0.0.1";
  let port = "8765";
  let path = "/mcp";
  try {
    const url = new URL(mcpUrl);
    host = url.hostname;
    port = url.port || (url.protocol === "https:" ? "443" : "80");
    path = url.pathname;
  } catch {
    // Fall through with the defaults; the snippet is still well-formed.
  }
  const at = (p: string, suffix = "") => `http://${host}:${p}${path}${suffix}`;
  const json = (value: unknown) => JSON.stringify(value, null, 2) + "\n";
  // Both servers share the port form; CodeGraph's lives at `<mcp_url>/code`.
  const servers = (entry: (suffix: string) => object) => ({ whygraph: entry(""), codegraph: entry("/code") });
  switch (agent) {
    case "claude":
      return json({
        mcpServers: servers((x) => ({ type: "http", url: at(`\${WHYGRAPH_PORT:-${port}}`, x) })),
      });
    case "cursor":
      return json({ mcpServers: servers((x) => ({ url: at(port, x) })) });
  }
}
