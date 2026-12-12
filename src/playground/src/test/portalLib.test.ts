import { describe, expect, it, vi } from "vitest";
import { PROJECT_ACTIONS } from "../lib/permissions";
import { ApiError, projectApi, type ProjectSummary } from "../api";
import { addProjectError } from "../lib/errors";
import {
  hooksToValue,
  layerToValues,
  secretsPatch,
  splitModel,
  valuesToLayer,
  configFormSchema,
} from "../lib/configForm";
import { initialScanRunState, reduceScanRun } from "../lib/scanRun";
import { projectStatus, timeAgo } from "../lib/projectStatus";
import { AGENTS, agentInfo, isHooksFile, isRetiredAgent, selectionNotes } from "../lib/agents";
import { agentLabel } from "../lib/labels";
import { plural } from "../lib/plural";

describe("plural (BUG-15)", () => {
  it("agrees the noun with the count and groups thousands", () => {
    expect(plural(1, "message")).toBe("1 message");
    expect(plural(0, "message")).toBe("0 messages");
    expect(plural(3, "warning")).toBe("3 warnings");
    expect(plural(1240, "commit")).toBe("1,240 commits");
    expect(plural(2, "entry", "entries")).toBe("2 entries");
  });
});

// ---- add-project error mapping ------------------------------------------------

describe("addProjectError", () => {
  const err = (code: string, extra: Record<string, unknown> = {}) =>
    new ApiError(400, "backend text", code, extra);

  it("maps each access-probe code onto the field that fixes it", () => {
    expect(addProjectError(err("bad_token"), "github")).toMatchObject({ field: "token" });
    expect(addProjectError(err("bad_token"), "github").message).toMatch(/rejected/i);
    expect(addProjectError(err("no_access"), "github")).toMatchObject({ field: "token" });
    // GitHub answers 404 for both "missing" and "private, not visible to you".
    const nf = addProjectError(err("not_found"), "github");
    expect(nf.field).toBe("url");
    expect(nf.message).toMatch(/not visible/i);
  });

  it("carries the not_shared fix command through from the body", () => {
    const e = addProjectError(
      err("not_shared", { command: "whygraph up --add-folder /Users/me/Work", folder_suggestion: "/Users/me/Work" }),
      "local",
    );
    expect(e.field).toBe("path");
    expect(e.command).toBe("whygraph up --add-folder /Users/me/Work");
    expect(e.folderSuggestion).toBe("/Users/me/Work");
  });

  it("falls back to the registry's sentence for unknown codes and non-API errors", () => {
    expect(addProjectError(err("weird"), "local")).toEqual({
      field: "form",
      message: "WhyGraph couldn't use that request. Reload the page and try again.",
    });
    expect(addProjectError(new Error("offline"), "local").message).toMatch(/WhyGraph hit an error/);
  });
});

// ---- config form <-> layer ------------------------------------------------------

describe("config form mapping", () => {
  it("splits provider/model on the first slash only", () => {
    expect(splitModel("openrouter/anthropic/claude-x")).toEqual({
      provider: "openrouter",
      model: "anthropic/claude-x",
    });
    expect(splitModel("gpt-4o")).toEqual({ provider: "", model: "gpt-4o" });
    expect(splitModel("nope/gpt")).toEqual({ provider: "", model: "nope/gpt" });
  });

  const stored = {
    llm: { model: "anthropic/claude-sonnet", openai: { timeout_sec: 30 } },
    analyze: { model: "openai/gpt-4o", max_diff_chars: 9000 },
    scan: { forge: "auto", hooks: ["post-commit"], remote: "upstream" },
  };

  it("reads a stored layer, including a 1.x style provider/model task value", () => {
    const v = layerToValues(stored);
    expect(v.defaultModel).toEqual({ provider: "anthropic", model: "claude-sonnet" });
    expect(v.analyze).toEqual({ provider: "openai", model: "gpt-4o" });
    expect(v.forge).toBe(true);
    expect(v.hooks).toEqual({
      "post-commit": true,
      "post-merge": false,
      "post-rewrite": false,
      "post-checkout": false,
    });
  });

  it("saving an untouched form changes nothing (imported hooks list stays a list)", () => {
    const layer = valuesToLayer(stored, layerToValues(stored), { scan: true });
    // The analyze task is rewritten as explicit provider + model (same meaning)...
    expect(layer.analyze).toEqual({ provider: "openai", model: "gpt-4o", max_diff_chars: 9000 });
    // ...and every key the form does not own survives.
    expect(layer.scan).toEqual({ forge: "auto", hooks: ["post-commit"], remote: "upstream" });
    expect((layer.llm as Record<string, unknown>).openai).toEqual({ timeout_sec: 30 });
  });

  it("serve_codegraph: on by default, off only when false, written only when changed", () => {
    expect(layerToValues(stored).serveCodegraph).toBe(true);
    expect(layerToValues({ scan: { serve_codegraph: false } }).serveCodegraph).toBe(false);
    const v = layerToValues(stored);
    v.serveCodegraph = false;
    expect((valuesToLayer(stored, v, { scan: true }).scan as Record<string, unknown>).serve_codegraph).toBe(false);
    // Back on: the key is dropped (the default), and the rest of the table stays.
    const off = { scan: { forge: "auto", serve_codegraph: false } };
    const on = layerToValues(off);
    on.serveCodegraph = true;
    expect(valuesToLayer(off, on, { scan: true }).scan).toEqual({ forge: "auto" });
  });

  it("writes only what changed and prunes emptied tables", () => {
    const v = layerToValues(stored);
    v.defaultModel = { provider: "", model: "" };
    v.openaiBaseUrl = "https://gateway.example/v1";
    v.forge = false;
    v.hooks["post-merge"] = true;
    const layer = valuesToLayer(stored, v, { scan: true });
    const llm = layer.llm as Record<string, Record<string, unknown>>;
    expect(llm.model).toBeUndefined();
    expect(llm.openai).toEqual({ timeout_sec: 30, base_url: "https://gateway.example/v1" });
    expect((layer.scan as Record<string, unknown>).forge).toBe("off");
    expect((layer.scan as Record<string, unknown>).hooks).toEqual(["post-commit", "post-merge"]);
  });

  it("keeps a model id that contains a slash intact by writing provider and model separately", () => {
    const v = layerToValues({});
    v.chat = { provider: "openrouter", model: "anthropic/claude-x", effort: "", mode: "" };
    expect(valuesToLayer({}, v, { scan: false })).toEqual({
      chat: { provider: "openrouter", model: "anthropic/claude-x" },
    });
  });

  it("round-trips [search] under its own flag and prunes an empty table", () => {
    const stored = { search: { mode: "semantic", provider: "openrouter", model: "openai/text-embedding-3-small" } };
    const v = layerToValues(stored);
    expect([v.searchMode, v.searchProvider, v.searchModel]).toEqual(["semantic", "openrouter", "openai/text-embedding-3-small"]);
    expect(valuesToLayer(stored, v, { scan: false, search: true })).toEqual(stored);
    const none = layerToValues({});
    expect([none.searchMode, none.searchProvider, none.searchModel]).toEqual(["", "", ""]);
    // Each key is dropped on its own; the last one takes the table with it.
    expect(valuesToLayer(stored, { ...v, searchProvider: "", searchModel: "  " }, { scan: false, search: true })).toEqual({
      search: { mode: "semantic" },
    });
    expect(valuesToLayer(stored, { ...v, searchMode: "", searchProvider: "", searchModel: "" }, { scan: false, search: true })).toEqual({});
    // Another section's save never writes the table.
    expect(valuesToLayer(stored, { ...v, searchMode: "keyword" }, { scan: false })).toEqual(stored);
    expect(valuesToLayer({}, { ...none, searchMode: "semantic" }, { scan: false })).toEqual({});
  });

  it("reads and writes [chat].effort, dropping the key when it is cleared", () => {
    const stored = { chat: { provider: "openai", effort: "high", max_tool_rounds: 4 } };
    const v = layerToValues(stored);
    expect(v.chat.effort).toBe("high");
    expect(layerToValues({}).chat.effort).toBe("");
    v.chat.effort = "low";
    expect(valuesToLayer(stored, v, { scan: false }).chat).toEqual({
      provider: "openai",
      effort: "low",
      max_tool_rounds: 4,
    });
    v.chat.effort = "";
    expect(valuesToLayer(stored, v, { scan: false }).chat).toEqual({ provider: "openai", max_tool_rounds: 4 });
    expect(valuesToLayer({ chat: { effort: "max" } }, { ...v, chat: { ...v.chat, provider: "" } }, { scan: false })).toEqual({});
  });

  it("serializes hooks: all -> default, none -> false, some -> list", () => {
    const all = { "post-commit": true, "post-merge": true, "post-rewrite": true, "post-checkout": true };
    expect(hooksToValue(all)).toBeUndefined();
    expect(hooksToValue({ ...all, "post-commit": false, "post-merge": false, "post-rewrite": false, "post-checkout": false })).toBe(false);
    expect(hooksToValue({ ...all, "post-checkout": false })).toEqual(["post-commit", "post-merge", "post-rewrite"]);
  });

  it("secrets are write-only: typed sets, staged removal nulls, blank is absent", () => {
    const v = layerToValues({});
    expect(secretsPatch(v, [], { github: true })).toBeUndefined();
    v.keys.openai = " sk-new ";
    v.githubToken = "ghp_x";
    expect(secretsPatch(v, ["anthropic", "github"], { github: true })).toEqual({
      llm: { openai: "sk-new", anthropic: null },
      github_token: "ghp_x",
    });
    expect(secretsPatch(layerToValues({}), ["github"], { github: true })).toEqual({ github_token: null });
    expect(secretsPatch(layerToValues({}), ["github"], { github: false })).toBeUndefined();
  });

  it("validates: provider and model together, chat providers, urls", () => {
    const base = layerToValues({});
    expect(configFormSchema.safeParse(base).success).toBe(true);
    const half = { ...base, defaultModel: { provider: "openai", model: "" } };
    expect(configFormSchema.safeParse(half).success).toBe(false);
    const ollamaChat = { ...base, chat: { provider: "ollama", model: "" } };
    expect(configFormSchema.safeParse(ollamaChat).success).toBe(false);
    expect(configFormSchema.safeParse({ ...base, openaiBaseUrl: "not a url" }).success).toBe(false);
  });
});

// ---- scan run ---------------------------------------------------------------------

describe("scan run reducer", () => {
  it("folds start / phase / task / end events", () => {
    let s = initialScanRunState;
    s = reduceScanRun(s, { type: "event", event: { type: "start", phase_total: 4 } });
    s = reduceScanRun(s, { type: "event", event: { type: "phase", phase: 2, title: "Git history" } });
    s = reduceScanRun(s, {
      type: "event",
      event: { type: "task", name: "git", completed: 3, total: 10, description: "walking" },
    });
    s = reduceScanRun(s, {
      type: "event",
      event: { type: "task", name: "git", completed: 10, total: 10, description: "done" },
    });
    expect(s.phaseTotal).toBe(4);
    expect(s.phaseTitle).toBe("Git history");
    expect(s.tasks).toEqual([{ name: "git", completed: 10, total: 10, description: "done" }]);
    s = reduceScanRun(s, {
      type: "event",
      event: { type: "end", run_id: 1, status: "ok", summary: null },
    });
    expect(s.finished).toBe("ok");
    expect(s.maxPercent).toBe(100);
  });
});

describe("streamScanEvents", () => {
  function sse(chunks: string[]) {
    const enc = new TextEncoder();
    return new Response(
      new ReadableStream({
        start(c) {
          for (const ch of chunks) c.enqueue(enc.encode(ch));
          c.close();
        },
      }),
      { status: 200, headers: { "content-type": "text/event-stream" } },
    );
  }

  it("parses frames split across chunks, skips heartbeats, tracks ids, sends the client header", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      sse([
        'id: 10\ndata: {"type":"start","phase_',
        'total":2}\n\n: heartbeat\n\nid: 25\ndata: {"type":"phase","phase":1,"title":"A"}\n\n',
        'id: 40\nevent: end\ndata: {"type":"end","run_id":7,"status":"ok","summary":null}\n\n',
      ]),
    );
    vi.stubGlobal("fetch", fetchMock);
    const seen: string[] = [];
    const last = await projectApi("alpha").streamScanEvents(7, (e) => seen.push(e.type), {
      lastEventId: "5",
    });
    vi.unstubAllGlobals();

    expect(seen).toEqual(["start", "phase", "end"]);
    expect(last).toBe("40");
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("/api/projects/alpha/scans/7/events");
    expect(init.headers["X-WhyGraph-Client"]).toBe("1");
    expect(init.headers["Last-Event-ID"]).toBe("5");
  });

  it("rejects a non-2xx status with the backend error", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(JSON.stringify({ error: "run 9 not found" }), {
          status: 404,
          headers: { "content-type": "application/json" },
        }),
      ),
    );
    await expect(projectApi("alpha").streamScanEvents(9, () => {})).rejects.toMatchObject({
      status: 404,
      message: "run 9 not found",
    });
    vi.unstubAllGlobals();
  });
});

// ---- project status -----------------------------------------------------------------

function project(over: Partial<ProjectSummary> = {}): ProjectSummary {
  return {
    slug: "a",
    name: "A",
    source: "local",
    root: "/r/a",
    remote_url: null,
    initialized: true,
    initialized_at: "2026-01-01T00:00:00+00:00",
    last_scan_at: "2026-01-02T00:00:00+00:00",
    created_at: "2026-01-01T00:00:00+00:00",
    root_status: "ok",
    running_scan: null,
    restricted: false,
    my_role: "admin",
    permissions: PROJECT_ACTIONS,
    stale: null,
    source_supported: true,
    access_lost: false,
    access_lost_reason: null,
    github_full_name: null,
    installation_account: null,
    ...over,
  };
}

describe("projectStatus", () => {
  it("covers every badge, by precedence, in the section 0.3 #38 words", () => {
    expect(projectStatus(project())).toMatchObject({ key: "ready", label: "Ready" });
    expect(projectStatus(project({ initialized: false }))).toMatchObject({ key: "needs_setup", label: "Needs setup" });
    expect(projectStatus(project({ last_scan_at: null })).key).toBe("unscanned");
    expect(projectStatus(project({ running_scan: { id: 1, status: "running", trigger: "manual" } })).label).toBe("Scanning");
    expect(projectStatus(project({ running_scan: { id: 1, status: "queued", trigger: "manual" } })).label).toBe("Scanning");
    // Behind carries the count in its tooltip.
    expect(projectStatus(project({ stale: { commits_behind: 3 } }))).toMatchObject({
      label: "Behind",
      tooltip: "3 commits behind",
    });
    expect(projectStatus(project({ stale: { commits_behind: 1 } })).tooltip).toBe("1 commit behind");
    expect(projectStatus(project({ stale: { commits_behind: null } })).label).toBe("Behind");
    expect(projectStatus(project({ root_status: "missing", stale: { commits_behind: 3 } }))).toMatchObject({
      key: "folder_missing",
      label: "Folder missing",
    });
    expect(projectStatus(project({ root_status: "not_git" })).label).toBe("Folder missing");
  });

  it("formats relative times", () => {
    const now = Date.parse("2026-09-30T12:00:00Z");
    expect(timeAgo("2026-09-30T11:48:00Z", now)).toBe("12 min ago");
    expect(timeAgo("2026-09-30T11:59:40Z", now)).toBe("just now");
    expect(timeAgo(null, now)).toBeNull();
  });
});

describe("agent notes", () => {
  it("names each note's agent once, and retired agents add none", () => {
    // A note names its agent once ("Claude Code asks...", not "Claude Code: Claude Code asks...").
    expect(selectionNotes(["claude"])).toHaveLength(1);
    expect(selectionNotes(["claude"])[0]).toMatch(/^Claude Code asks/);
    expect(selectionNotes(["cursor"])).toEqual([]);
    expect(selectionNotes(["vscode", "codex"])).toEqual([]);
  });
});

describe("hooks files", () => {
  it("never blocks setup for either agent's hooks file", () => {
    expect(isHooksFile(".claude/settings.json")).toBe(true);
    expect(isHooksFile(".cursor/hooks.json")).toBe(true);
    expect(isHooksFile(".cursor/mcp.json")).toBe(false);
    expect(isHooksFile(".mcp.json")).toBe(false);
  });
});

describe("retired agents", () => {
  it("keeps the labels and files of VS Code and Codex for display only", () => {
    expect(AGENTS.map((a) => a.id)).toEqual(["claude", "cursor"]);
    expect(agentInfo("vscode")?.label).toBe("VS Code / Copilot");
    expect(agentInfo("codex")?.file).toBe(".codex/config.toml");
    expect(isRetiredAgent("codex")).toBe(true);
    expect(isRetiredAgent("cursor")).toBe(false);
    expect(agentLabel("vscode")).toBe("VS Code / Copilot");
  });
});
