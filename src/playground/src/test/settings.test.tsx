import { configSections } from "../components/portal/ConfigForm";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { RouterProvider, createMemoryHistory } from "@tanstack/react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { searchIndexErrorText, searchIndexLine } from "../components/portal/SearchIndexStatus";
import { PROJECT_ACTIONS } from "../lib/permissions";
import { inheritedModelText, keyTestText, projectKeyStatus, resolvedTaskProvider, tasksWithoutKey } from "../lib/settings";
import { EFFORT_LEVELS } from "../lib/configForm";
import { effortLabel } from "../lib/labels";
import { createAppRouter } from "../router";
import { ThemeProvider } from "../theme";
import { useUi } from "../store";

// S19 - the settings pages (plan sections 4.13, 6.4): the section list and its
// deep links, per-section Save / Discard with the leave guard, key cards (status,
// last used, Test, Replace / Remove with a confirmation), inherited values, the
// read-only notices, connected portals with the revoked list, the project budget
// form, the Search section (plan 75) and an importing project. A handler table
// keyed `METHOD /path` stands in for the backend.

type Json = Record<string, unknown>;
type Handler = (body: Json | null, url: URL) => unknown;

let handlers: Record<string, Handler>;
let log: { method: string; path: string; body: Json | null }[];

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

const noKey = { set: false, hint: null };
const secrets = (llm: Json = {}, github: Json = noKey) => ({
  llm: { anthropic: noKey, openai: noKey, deepseek: noKey, openrouter: noKey, ...llm },
  github_token: github,
});
const IMPORT = { found: false, error: null, secrets_moved: [], dropped: [], custom_db_paths: [], warnings: [] };

/** `GET .../search-index`: keyword mode, everything inherited, nothing indexed. */
function searchIndex(over: Json = {}): Json {
  return {
    mode: "keyword",
    provider: null,
    model: null,
    inherited: { mode: true, provider: true, model: true },
    key: "not_needed",
    embedded: 0,
    failed: 0,
    total: 0,
    running: false,
    last_error: null,
    ...over,
  };
}

/** `GET .../areas/ai/estimate`: a priced OpenRouter model. */
function aiEstimate(over: Json = {}): Json {
  return {
    model: { provider: "openrouter", model: "anthropic/claude-sonnet-5.5" },
    tokens: { input: 14000, output: 3000, input_range: { low: 10000, high: 18000 }, output_range: { low: 2000, high: 4000 } },
    cost: { usd: 0.04, low: 0.03, high: 0.05, currency: "USD", prices_as_of: "2026-12-01" },
    missing_key: null,
    ...over,
  };
}

function project(over: Json = {}): Json {
  return {
    slug: "alpha",
    name: "Alpha",
    source: "local",
    root: "/repos/alpha",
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
    last_scan_status: "ok",
    stale: null,
    agents: ["claude"],
    missing_key: null,
    mcp_url: "http://127.0.0.1:8765/mcp/alpha",
    detected: { existing_db: false, managed_hooks: [], detected_agents: [], custom_db_paths: [] },
    stats: null,
    ...over,
  };
}

const LOCAL_STATE = {
  mode: "local",
  setup_complete: true,
  user: { uid: "u1", display_name: "Ada", role: "owner" },
  port: 8765,
  shared_folders: ["/repos"],
  version: "2.0.0",
};

function prodState(role: string): Json {
  return {
    mode: "production",
    host_kind: "org",
    base_url: "http://whygraph.localhost:8765",
    setup_complete: true,
    bootstrap_required: false,
    user: { uid: "u1", display_name: "Ada", email: "ada@example.com", role: null, is_instance_admin: role === "reader" },
    org: { slug: "acme", name: "Acme", role, default_project_role: "contributor" },
  };
}

function fakeFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const url = new URL(String(input), "http://127.0.0.1:8765");
  const method = init?.method ?? "GET";
  const body = init?.body ? (JSON.parse(String(init.body)) as Json) : null;
  log.push({ method, path: url.pathname + url.search, body });
  const handler = handlers[`${method} ${url.pathname}`];
  if (!handler) return Promise.resolve(json({ error: `unhandled ${method} ${url.pathname}` }, 500));
  const out = handler(body, url);
  if (out instanceof Response) return Promise.resolve(out);
  // A handler may hold its answer back (a loading state under test).
  if (out instanceof Promise) return out as Promise<Response>;
  return Promise.resolve(json(out));
}

const calls = (method: string, path: string) => log.filter((c) => c.method === method && c.path === path);

function mount(path: string) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  const router = createAppRouter({ queryClient, history: createMemoryHistory({ initialEntries: [path] }) });
  render(
    <ThemeProvider>
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    </ThemeProvider>,
  );
  return router;
}

const region = (name: string) => screen.getByRole("region", { name });
// The model rows' Provider / Effort are Base UI Selects: open the trigger, click the option.
const pick = async (user: ReturnType<typeof userEvent.setup>, name: string, option: string) => {
  await user.click(screen.getByRole("combobox", { name }));
  await user.click(await screen.findByRole("option", { name: option }));
};
const optionNames = async (user: ReturnType<typeof userEvent.setup>, name: string) => {
  await user.click(screen.getByRole("combobox", { name }));
  const names = (await screen.findAllByRole("option")).map((o) => o.textContent);
  await user.keyboard("{Escape}");
  return names;
};
const keyCard = (provider: string) => screen.getByTestId(`key-${provider}`);

// A controllable IntersectionObserver: the test says which sections are on screen.
let observers: { cb: IntersectionObserverCallback; els: Element[] }[];
class FakeObserver {
  els: Element[] = [];
  constructor(public cb: IntersectionObserverCallback) {
    observers.push(this);
  }
  observe(el: Element) {
    this.els.push(el);
  }
  disconnect() {
    this.els = [];
  }
  unobserve() {}
  takeRecords() {
    return [];
  }
}
function showOnly(id: string) {
  for (const o of observers) {
    const entries = o.els.map((el) => ({ target: el, isIntersecting: el.id === `settings-${id}` }));
    o.cb(entries as unknown as IntersectionObserverEntry[], o as unknown as IntersectionObserver);
  }
}

let scrolled: string[];

beforeEach(() => {
  log = [];
  observers = [];
  scrolled = [];
  handlers = {
    "GET /api/portal/state": () => LOCAL_STATE,
    "GET /api/projects": () => ({ projects: [project()] }),
    "GET /api/projects/alpha": () => project(),
    "GET /api/projects/alpha/config": () => ({
      config: {},
      secrets: secrets(),
      import: IMPORT,
      read_only: false,
      can_test_keys: false,
    }),
    "GET /api/portal/defaults": () => ({ config: {}, secrets: secrets(), no_provider_key: false, read_only: false }),
    "GET /api/projects/alpha/search-index": () => searchIndex(),
    "GET /api/projects/alpha/areas/ai/estimate": () => aiEstimate(),
    "GET /api/projects/alpha/agent-endpoint": () => ({
      enabled: false,
      files: false,
      url: "https://acme.example.com/mcp/alpha/agent",
      max_tokens: 20,
      tokens: [],
    }),
    "PUT /api/projects/alpha/config": (body) => ({ config: body?.config ?? {}, secrets: secrets(), import: IMPORT }),
    "PATCH /api/projects/alpha": (body) => project({ name: body?.name }),
    "POST /api/projects/alpha/init": (body) => ({
      dry_run: body?.dry_run === true,
      gitignore_added: [],
      hooks: null,
      hooks_error: null,
      agent_files: [],
      asset_files: [],
      configured_agents: (body?.agents as string[]) ?? [],
      needs_confirmation: [],
      refused: [],
      marker_written: false,
      initialized: body?.dry_run !== true,
      custom_db_paths: [],
    }),
    "GET /api/projects/alpha/usage": () => ({
      range: { from: "2026-10-01", to: "2026-11-01" },
      totals: {
        calls: 0,
        input_tokens: 0,
        output_tokens: 0,
        cache_read_tokens: null,
        cache_write_tokens: null,
        reasoning_tokens: null,
        cost_usd: 0,
        unpriced_calls: 0,
      },
      split: { interactive: { calls: 0, cost_usd: 0 }, scans: { calls: 0, cost_usd: 0 } },
      series: [],
      members: [],
    }),
  };
  window.localStorage.clear();
  window.sessionStorage.clear();
  useUi.setState({ paletteOpen: false, navOpen: false });
  vi.stubGlobal(
    "matchMedia",
    vi.fn(() => ({ matches: false, addEventListener() {}, removeEventListener() {} })),
  );
  vi.stubGlobal("fetch", vi.fn(fakeFetch));
  vi.stubGlobal("IntersectionObserver", FakeObserver);
  Element.prototype.scrollIntoView = function (this: Element) {
    scrolled.push(this.id);
  };
});

afterEach(() => {
  vi.unstubAllGlobals();
  delete (Element.prototype as Partial<Element>).scrollIntoView;
});

// ---- the section list ---------------------------------------------------------------------------

describe("SettingsLayout", () => {
  it("lists a local project's sections under the plan's ids, in page order", async () => {
    mount("/p/alpha/settings");
    const nav = await screen.findByRole("navigation", { name: "Settings sections" });
    await screen.findByTestId("config-form");
    expect(within(nav).getAllByRole("button").map((b) => b.textContent)).toEqual([
      "General",
      "Models and keys",
      "Search",
      "Rationale depth",
      "GitHub",
      "Git hooks",
      "Scanning",
      "Plans",
      "Areas",
      "Usage",
      "Agents",
      "Export and import",
      "Danger zone",
    ]);
    for (const id of ["general", "models", "search", "github", "hooks", "scanning", "areas", "budgets", "agents", "transfer", "danger"]) {
      expect(document.getElementById(`settings-${id}`)).not.toBeNull();
    }
  });

  it("scrolls a ?section= deep link into view and marks it active", async () => {
    mount("/p/alpha/settings?section=danger");
    await screen.findByRole("region", { name: "Danger zone" });
    await waitFor(() => expect(scrolled).toContain("settings-danger"));
    const nav = screen.getByRole("navigation", { name: "Settings sections" });
    expect(within(nav).getByRole("button", { name: "Danger zone" })).toHaveAttribute("aria-current", "true");
  });

  it("follows the scroll position, and a click scrolls to the section", async () => {
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    const nav = screen.getByRole("navigation", { name: "Settings sections" });
    act(() => showOnly("github"));
    expect(within(nav).getByRole("button", { name: "GitHub" })).toHaveAttribute("aria-current", "true");
    expect(within(nav).getByRole("button", { name: "General" })).not.toHaveAttribute("aria-current");
    await user.click(within(nav).getByRole("button", { name: "Agents" }));
    expect(scrolled).toContain("settings-agents");
    expect(within(nav).getByRole("button", { name: "Agents" })).toHaveAttribute("aria-current", "true");
  });

  it("gives local global settings General, Models and keys, Search, GitHub token and Budgets", async () => {
    mount("/settings");
    const nav = await screen.findByRole("navigation", { name: "Settings sections" });
    await screen.findByTestId("config-form");
    expect(within(nav).getAllByRole("button").map((b) => b.textContent)).toEqual([
      "General",
      "Models and keys",
      "Search",
      "GitHub token",
      "Budgets",
    ]);
    expect(within(region("Budgets")).getByRole("link", { name: "Open budgets" })).toHaveAttribute(
      "href",
      "/usage?tab=budgets",
    );
    // The global GitHub token is tested per project, never here.
    expect(within(keyCard("github")).getByText(/Tested per project/)).toBeInTheDocument();
    expect(within(keyCard("github")).queryByRole("button", { name: "Test" })).toBeNull();
  });
});

// ---- section forms ------------------------------------------------------------------------------

describe("SectionForm", () => {
  it("stages an edit: Save and Discard wake up, Discard puts the value back", async () => {
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    const general = within(await screen.findByRole("region", { name: "General" }));
    const input = general.getByLabelText("Display name");
    expect(general.getByRole("button", { name: "Save" })).toBeDisabled();
    await user.type(input, " team");
    expect(general.getByRole("button", { name: "Save" })).toBeEnabled();
    await user.click(general.getByRole("button", { name: "Discard" }));
    expect(input).toHaveValue("Alpha");
    expect(general.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(calls("PATCH", "/api/projects/alpha")).toHaveLength(0);
  });

  it("saves one section only: another section's edit stays staged", async () => {
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    await user.type(screen.getByLabelText("Default model model"), "x");
    await user.click(within(region("Git hooks")).getByRole("checkbox", { name: /post-merge/ }));
    await user.click(within(region("Git hooks")).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("PUT", "/api/projects/alpha/config")).toHaveLength(1));
    // Only [scan].hooks changed; the unsaved model is not in the layer.
    expect(calls("PUT", "/api/projects/alpha/config")[0].body).toEqual({
      config: { scan: { hooks: ["post-commit", "post-rewrite", "post-checkout"] } },
    });
    expect(await within(region("Git hooks")).findByText("Saved")).toBeInTheDocument();
    expect(screen.getByLabelText("Default model model")).toHaveValue("x");
    expect(within(region("Models and keys")).getByRole("button", { name: "Save" })).toBeEnabled();
  });

  it("Plans: the switch stores an empty dir (off), a folder stores it, and production shows the section", async () => {
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    await user.click(within(region("Plans")).getByRole("switch", { name: "Index committed plans" }));
    await user.click(within(region("Plans")).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("PUT", "/api/projects/alpha/config")).toHaveLength(1));
    expect(calls("PUT", "/api/projects/alpha/config")[0].body).toEqual({ config: { plans: { dir: "" } } });
    expect(configSections("project", { production: true, source: "github" }).map((s) => s.id)).toContain("plans");
  });

  it("Rationale depth: Save writes depth and max_depth alone; the org's refusal is a field error", async () => {
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    const section = region("Rationale depth");
    await user.selectOptions(within(section).getByLabelText("Depth"), "medium");
    await user.selectOptions(within(section).getByLabelText("Ceiling"), "medium");
    await user.click(within(section).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("PUT", "/api/projects/alpha/config")).toHaveLength(1));
    expect(calls("PUT", "/api/projects/alpha/config")[0].body).toEqual({
      config: { rationale: { depth: "medium", max_depth: "medium" } },
    });

    handlers["PUT /api/projects/alpha/config"] = () =>
      json({ error: "above", code: "depth_above_ceiling", ceiling: "low" }, 422);
    await user.selectOptions(within(section).getByLabelText("Ceiling"), "low");
    await user.click(within(section).getByRole("button", { name: "Save" }));
    expect(await within(section).findByRole("alert")).toHaveTextContent("Above your organization's ceiling (Low).");
  });

  it("Force full rationale cards: local shows the checkbox without the production line; Save stores true, unchecking drops it", async () => {
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    const section = region("Rationale depth");
    const box = within(section).getByRole("checkbox", { name: "Force full rationale cards" });
    expect(box).not.toBeChecked();
    expect(within(section).getByText(/Agents always wait for the full card\./)).toBeInTheDocument();
    expect(within(section).queryByText("Also applies to the agents of machines connected to this project.")).toBeNull();
    await user.click(box);
    await user.click(within(section).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("PUT", "/api/projects/alpha/config")).toHaveLength(1));
    expect(calls("PUT", "/api/projects/alpha/config")[0].body).toEqual({
      config: { rationale: { force_full_cards: true } },
    });
  });

  it("Force full rationale cards: a stored true shows checked, and unchecking removes the key", async () => {
    handlers["GET /api/projects/alpha/config"] = () => ({
      config: { rationale: { force_full_cards: true, depth: "low" } },
      secrets: secrets(),
      import: IMPORT,
      read_only: false,
    });
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    const section = region("Rationale depth");
    const box = within(section).getByRole("checkbox", { name: "Force full rationale cards" });
    expect(box).toBeChecked();
    await user.click(box);
    await user.click(within(section).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("PUT", "/api/projects/alpha/config")).toHaveLength(1));
    expect(calls("PUT", "/api/projects/alpha/config")[0].body).toEqual({
      config: { rationale: { depth: "low" } },
    });
  });

  it("Force full rationale cards: production adds the connected-machines line", async () => {
    handlers["GET /api/portal/state"] = () => prodState("owner");
    mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    const section = region("Rationale depth");
    expect(within(section).getByRole("checkbox", { name: "Force full rationale cards" })).toBeInTheDocument();
    expect(within(section).getByText("Also applies to the agents of machines connected to this project.")).toBeInTheDocument();
  });

  it("Force full rationale cards: absent on the Defaults page", async () => {
    mount("/settings");
    await screen.findByTestId("config-form");
    expect(screen.queryByRole("checkbox", { name: "Force full rationale cards" })).toBeNull();
  });

  it("Areas: an untouched table round-trips exactly, another section never rewrites it", async () => {
    const stored = {
      areas: {
        checkout: { description: "Cart and payment", paths: ["src/checkout/", "src/pay.py"], labels: ["Checkout"] },
        docs: { paths: ["docs/"] },
      },
    };
    handlers["GET /api/projects/alpha/config"] = () => ({ config: stored, secrets: secrets(), import: IMPORT, read_only: false });
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    const areas = within(region("Areas"));
    expect(areas.getAllByLabelText("Name").map((i) => (i as HTMLInputElement).value)).toEqual(["checkout", "docs"]);
    expect(areas.getAllByLabelText("Paths")[0]).toHaveValue("src/checkout/\nsrc/pay.py");
    // Saving another section sends the stored areas back untouched.
    await user.click(within(region("Git hooks")).getByRole("checkbox", { name: /post-merge/ }));
    await user.click(within(region("Git hooks")).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("PUT", "/api/projects/alpha/config")).toHaveLength(1));
    expect(calls("PUT", "/api/projects/alpha/config")[0].body).toEqual({
      config: { ...stored, scan: { hooks: ["post-commit", "post-rewrite", "post-checkout"] } },
    });
  });

  it("Areas: Suggest appends rows without saving; Save writes the table; zero rows drops the key", async () => {
    handlers["GET /api/projects/alpha/config"] = () => ({
      config: { areas: { docs: { paths: ["docs/"] } } },
      secrets: secrets(),
      import: IMPORT,
      read_only: false,
    });
    handlers["GET /api/projects/alpha/areas/suggest"] = () => ({
      suggestions: [
        { name: "docs", paths: ["docs/"], labels: [], description: "" },
        { name: "chat", paths: ["src/whygraph/chat/"], labels: [], description: "" },
      ],
    });
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    await user.click(within(region("Areas")).getByRole("button", { name: "Suggest from the tree (free)" }));
    await waitFor(() => expect(within(region("Areas")).getAllByLabelText("Name")).toHaveLength(2));
    expect(calls("PUT", "/api/projects/alpha/config")).toHaveLength(0);
    await user.click(within(region("Areas")).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("PUT", "/api/projects/alpha/config")).toHaveLength(1));
    expect(calls("PUT", "/api/projects/alpha/config")[0].body).toEqual({
      config: { areas: { docs: { paths: ["docs/"] }, chat: { paths: ["src/whygraph/chat/"] } } },
    });
    for (const _ of [0, 1]) await user.click(within(region("Areas")).getAllByRole("button", { name: /Remove area/ })[0]);
    await user.click(within(region("Areas")).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("PUT", "/api/projects/alpha/config")).toHaveLength(2));
    expect(calls("PUT", "/api/projects/alpha/config")[1].body).toEqual({ config: {} });
  });

  it("Areas AI: the picker defaults to the estimate's pick, a stored pick wins", async () => {
    localStorage.clear();
    mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    const areas = within(region("Areas"));
    await waitFor(() => expect(areas.getByLabelText("Suggest areas model")).toHaveValue("anthropic/claude-sonnet-5.5"));
    expect(areas.getByRole("combobox", { name: "Suggest areas provider" })).toHaveTextContent("OpenRouter");
    expect(await areas.findByTestId("areas-ai-estimate")).toHaveTextContent("About $0.04 (≈ 14k tokens in, 3k out)");
    cleanup();
    localStorage.setItem("whygraph:areas-ai:alpha", JSON.stringify({ provider: "openai", model: "gpt-x" }));
    mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    const again = within(region("Areas"));
    expect(again.getByRole("combobox", { name: "Suggest areas provider" })).toHaveTextContent("OpenAI");
    expect(again.getByLabelText("Suggest areas model")).toHaveValue("gpt-x");
    localStorage.clear();
  });

  it("Areas AI: changing the picker never dirties the section or reaches the config", async () => {
    localStorage.clear();
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    const areas = within(region("Areas"));
    await waitFor(() => expect(areas.getByLabelText("Suggest areas model")).toHaveValue("anthropic/claude-sonnet-5.5"));
    await pick(user, "Suggest areas provider", "OpenAI");
    await user.type(areas.getByLabelText("Suggest areas model"), "gpt-x");
    expect(areas.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(calls("PUT", "/api/projects/alpha/config")).toHaveLength(0);
  });

  it("Areas AI: a provider change fills that provider's default model", async () => {
    localStorage.clear();
    handlers["GET /api/projects/alpha/areas/ai/estimate"] = (_body, url) => {
      const provider = url.searchParams.get("provider");
      const model = url.searchParams.get("model");
      if (provider === "openai") return aiEstimate({ model: { provider: "openai", model: model || "gpt-default" } });
      return aiEstimate();
    };
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    const areas = within(region("Areas"));
    await waitFor(() => expect(areas.getByLabelText("Suggest areas model")).toHaveValue("anthropic/claude-sonnet-5.5"));
    await pick(user, "Suggest areas provider", "OpenAI");
    await waitFor(() => expect(areas.getByLabelText("Suggest areas model")).toHaveValue("gpt-default"));
  });

  it("Areas AI: a missing key disables the button and says which key", async () => {
    localStorage.clear();
    handlers["GET /api/projects/alpha/areas/ai/estimate"] = () => aiEstimate({ missing_key: "openrouter" });
    mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    const areas = within(region("Areas"));
    expect(await areas.findByText("Add a key for OpenRouter under Models.")).toBeInTheDocument();
    expect(areas.getByRole("button", { name: "Suggest with AI" })).toBeDisabled();
  });

  it("Areas AI: a hidden cost shows the model without a price", async () => {
    localStorage.clear();
    handlers["GET /api/projects/alpha/areas/ai/estimate"] = () => aiEstimate({ tokens: null, cost: null, cost_hidden: true });
    mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    const line = await within(region("Areas")).findByText(/^Uses OpenRouter \/ anthropic\/claude-sonnet-5\.5/);
    expect(line).not.toHaveTextContent("$");
    expect(line).not.toHaveTextContent("tokens");
  });

  it("Areas AI: a run appends only new names, reports what was added and dropped, remembers the pick", async () => {
    localStorage.clear();
    handlers["GET /api/projects/alpha/config"] = () => ({
      config: { areas: { docs: { paths: ["docs/"] } } },
      secrets: secrets(),
      import: IMPORT,
      read_only: false,
    });
    handlers["POST /api/projects/alpha/areas/ai"] = () => ({
      suggestions: [
        { name: "docs", paths: ["docs/"], labels: [], description: "" },
        { name: "chat", paths: ["src/chat/"], labels: ["Chat"], description: "Chat" },
      ],
      dropped: { areas: 0, paths: 2, labels: 1, descriptions: 0 },
      model: { provider: "openrouter", model: "anthropic/claude-sonnet-5.5" },
      tokens_in: 100,
      tokens_out: 20,
    });
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    const areas = within(region("Areas"));
    await waitFor(() => expect(areas.getByLabelText("Suggest areas model")).toHaveValue("anthropic/claude-sonnet-5.5"));
    await user.click(areas.getByRole("button", { name: "Suggest with AI" }));
    expect(await areas.findByText("Added 1 area. Review it, then save.")).toBeInTheDocument();
    expect(areas.getByText("3 paths or labels were not found in the history and were left out.")).toBeInTheDocument();
    expect(areas.getAllByLabelText("Name")).toHaveLength(2);
    expect(calls("POST", "/api/projects/alpha/areas/ai")[0].body).toEqual({
      provider: "openrouter",
      model: "anthropic/claude-sonnet-5.5",
    });
    expect(JSON.parse(localStorage.getItem("whygraph:areas-ai:alpha") ?? "null")).toEqual({
      provider: "openrouter",
      model: "anthropic/claude-sonnet-5.5",
    });
    expect(calls("PUT", "/api/projects/alpha/config")).toHaveLength(0);
    localStorage.clear();
  });

  it("Areas AI: area_suggest_invalid renders its message", async () => {
    localStorage.clear();
    handlers["POST /api/projects/alpha/areas/ai"] = () =>
      json({ error: "bad", code: "area_suggest_invalid" }, 422);
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    const areas = within(region("Areas"));
    await waitFor(() => expect(areas.getByLabelText("Suggest areas model")).toHaveValue("anthropic/claude-sonnet-5.5"));
    await user.click(areas.getByRole("button", { name: "Suggest with AI" }));
    expect(await areas.findByRole("alert")).toHaveTextContent(/couldn't be used/);
  });

  it("Areas: a row without a path is refused before anything is sent; no section at the global scope", async () => {
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    await user.click(within(region("Areas")).getByRole("button", { name: "Add area" }));
    await user.type(within(region("Areas")).getByLabelText("Name"), "web");
    await user.click(within(region("Areas")).getByRole("button", { name: "Save" }));
    expect(await within(region("Areas")).findByText("Add at least one path")).toBeInTheDocument();
    expect(calls("PUT", "/api/projects/alpha/config")).toHaveLength(0);
    cleanup();
    mount("/settings");
    await screen.findByTestId("config-form");
    expect(screen.queryByRole("region", { name: "Areas" })).toBeNull();
  });

  it("asks before leaving with unsaved changes; Leave goes on", async () => {
    const user = userEvent.setup();
    const router = mount("/p/alpha/settings");
    const general = within(await screen.findByRole("region", { name: "General" }));
    await user.type(general.getByLabelText("Display name"), " team");
    act(() => void router.navigate({ to: "/" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("Leave without saving?");
    expect(dialog).toHaveTextContent("Your changes to General are not saved.");
    await user.click(within(dialog).getByRole("button", { name: "Leave" }));
    await waitFor(() => expect(router.state.location.pathname).toBe("/"));
  });

  it("never asks when nothing is staged, or for a ?section= change", async () => {
    const router = mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    act(() => void router.navigate({ to: "/p/$slug/settings", params: { slug: "alpha" }, search: { section: "models" } }));
    await waitFor(() => expect(router.state.location.search).toEqual({ section: "models" }));
    act(() => void router.navigate({ to: "/" }));
    await waitFor(() => expect(router.state.location.pathname).toBe("/"));
    expect(screen.queryByText("Leave without saving?")).toBeNull();
  });
});

// ---- key cards ----------------------------------------------------------------------------------

describe("KeyCard", () => {
  it("says what is in effect per provider, with last used for configurers (BUG-11)", async () => {
    handlers["GET /api/projects/alpha/config"] = () => ({
      config: { llm: { openai: { base_url: "http://gw.internal/v1" } } },
      secrets: secrets({ openrouter: { set: true, hint: "...zz99" } }),
      import: IMPORT,
      read_only: false,
      can_test_keys: false,
      effective_keys: { anthropic: "org", openai: "none", deepseek: "none", openrouter: "project" },
      inherited: { anthropic: { set: true }, openai: { set: false }, deepseek: { set: false }, openrouter: { set: true } },
      key_last_used: { llm: { anthropic: new Date(Date.now() - 3 * 86400_000).toISOString(), openrouter: null }, github_token: null },
    });
    handlers["GET /api/portal/defaults"] = () => ({
      config: {},
      secrets: secrets({ anthropic: { set: true, hint: "...9f3c" }, openai: { set: true, hint: "...0000" } }),
      no_provider_key: false,
    });
    mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    const status = (p: string) => within(keyCard(p)).getByTestId("key-status");
    expect(status("anthropic")).toHaveTextContent("Using the portal default key ...9f3c");
    expect(status("anthropic")).toHaveTextContent("Last used 3 d ago");
    // The org has an OpenAI key, but this project points OpenAI elsewhere.
    expect(status("openai")).toHaveTextContent("No key: this project uses its own OpenAI endpoint");
    expect(status("deepseek")).toHaveTextContent(/^No key$/);
    expect(status("openrouter")).toHaveTextContent("Set ...zz99");
    expect(status("openrouter")).toHaveTextContent("Not used yet");
    // No Test without can_test_keys.
    expect(screen.queryByRole("button", { name: "Test" })).toBeNull();
  });

  it("Test answers in words, GitHub included (no_repo_access)", async () => {
    handlers["GET /api/projects/alpha/config"] = () => ({
      config: {},
      secrets: secrets({ anthropic: { set: true, hint: "...a1b2" }, openrouter: { set: true, hint: "...b2c3" } }, { set: true, hint: "...cret" }),
      import: IMPORT,
      read_only: false,
      can_test_keys: true,
      effective_keys: { anthropic: "project", openai: "none", deepseek: "none", openrouter: "project" },
      github: { remote: "acme/alpha", token: "project" },
    });
    handlers["POST /api/projects/alpha/keys/anthropic/test"] = () => ({ ok: true, result: "ok", scope_tested: "project", checked_at: "x" });
    handlers["POST /api/projects/alpha/keys/openrouter/test"] = () => ({ ok: false, result: "rejected", scope_tested: "project", checked_at: "x" });
    handlers["POST /api/projects/alpha/github-token/test"] = () => ({
      ok: false,
      result: "no_repo_access",
      scope_tested: "project",
      checked_at: "x",
    });
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    // No Test on a provider with no key in effect.
    expect(within(keyCard("openai")).queryByRole("button", { name: "Test" })).toBeNull();
    await user.click(within(keyCard("anthropic")).getByRole("button", { name: "Test" }));
    expect(await within(keyCard("anthropic")).findByTestId("key-test-result")).toHaveTextContent("Key works");
    await user.click(within(keyCard("openrouter")).getByRole("button", { name: "Test" }));
    expect(await within(keyCard("openrouter")).findByTestId("key-test-result")).toHaveTextContent(
      "The provider rejected this key",
    );
    await user.click(within(keyCard("github")).getByRole("button", { name: "Test" }));
    expect(await within(keyCard("github")).findByTestId("key-test-result")).toHaveTextContent(
      "This token can't read the repository",
    );
  });

  it("Replace and Revert act at once, each after a confirmation, with only that secret", async () => {
    handlers["GET /api/projects/alpha/config"] = () => ({
      config: {},
      secrets: secrets({ openai: { set: true, hint: "...a1b2" } }),
      import: IMPORT,
      read_only: false,
      effective_keys: { anthropic: "none", openai: "project", deepseek: "none", openrouter: "none" },
      inherited: { anthropic: { set: false }, openai: { set: true }, deepseek: { set: false }, openrouter: { set: false } },
    });
    handlers["GET /api/portal/defaults"] = () => ({
      config: {},
      secrets: secrets({ openai: { set: true, hint: "...9f3c" } }),
      no_provider_key: false,
    });
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    const card = within(keyCard("openai"));

    await user.click(card.getByRole("button", { name: "Replace" }));
    await user.type(card.getByLabelText("New OpenAI key"), "sk-new-1234");
    await user.click(card.getByRole("button", { name: "Save key" }));
    let dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("Replace the OpenAI key?");
    expect(calls("PUT", "/api/projects/alpha/config")).toHaveLength(0);
    await user.click(within(dialog).getByRole("button", { name: "Replace" }));
    await waitFor(() => expect(calls("PUT", "/api/projects/alpha/config")).toHaveLength(1));
    expect(calls("PUT", "/api/projects/alpha/config")[0].body).toEqual({ secrets: { llm: { openai: "sk-new-1234" } } });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    await user.click(card.getByRole("button", { name: "Revert to the portal default key" }));
    dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("The portal default key (...9f3c) will be used.");
    await user.click(within(dialog).getByRole("button", { name: "Revert to the portal default key" }));
    await waitFor(() => expect(calls("PUT", "/api/projects/alpha/config")).toHaveLength(2));
    expect(calls("PUT", "/api/projects/alpha/config")[1].body).toEqual({ secrets: { llm: { openai: null } } });
  });

  it("a project admin who is not an owner reverts without seeing the org key's tail", async () => {
    handlers["GET /api/portal/state"] = () => prodState("admin");
    handlers["GET /api/projects/alpha"] = () => project({ source: "github", root: null, github_full_name: "acme/alpha" });
    handlers["GET /api/projects/alpha/config"] = () => ({
      config: {},
      secrets: secrets({ openai: { set: true, hint: "...a1b2" } }),
      import: IMPORT,
      read_only: false,
      can_test_keys: true,
      effective_keys: { anthropic: "none", openai: "project", deepseek: "none", openrouter: "none" },
      inherited: { anthropic: { set: false }, openai: { set: true }, deepseek: { set: false }, openrouter: { set: false } },
    });
    // Org key tails are for org.configure holders only: the server sends hint null.
    handlers["GET /api/portal/defaults"] = () => ({
      config: {},
      secrets: secrets({ openai: { set: true, hint: null } }),
      no_provider_key: false,
      read_only: true,
    });
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    await user.click(within(keyCard("openai")).getByRole("button", { name: "Revert to the organization key" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("The organization's key will be used.");
    expect(dialog).not.toHaveTextContent("...");
  });
});

// ---- the Chat row's Effort select (chat harness v2, step 7b) ----------------------------------------------

describe("Chat effort", () => {
  const effort = () => within(region("Models and keys")).getByRole("combobox", { name: "Effort" });

  it("at the project scope: shows the inherited level, PUTs [chat].effort, and Reset clears the override", async () => {
    handlers["GET /api/portal/defaults"] = () => ({
      config: { chat: { effort: "medium" } },
      secrets: secrets(),
      no_provider_key: false,
    });
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    expect(effort()).toHaveTextContent("Inherited: Medium from portal defaults");
    expect(effort()).toHaveAttribute("title", "Default effort for chats that have no level of their own.");
    expect(within(region("Models and keys")).queryByTestId("overridden-here")).toBeNull();

    await pick(user, "Effort", "Low");
    expect(within(region("Models and keys")).getByTestId("overridden-here")).toBeInTheDocument();
    await user.click(within(region("Models and keys")).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("PUT", "/api/projects/alpha/config")).toHaveLength(1));
    expect(calls("PUT", "/api/projects/alpha/config")[0].body).toEqual({ config: { chat: { effort: "low" } } });

    await user.click(within(region("Models and keys")).getByRole("button", { name: "Reset Chat" }));
    expect(effort()).toHaveTextContent("Inherited: Medium from portal defaults");
    await user.click(within(region("Models and keys")).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("PUT", "/api/projects/alpha/config")).toHaveLength(2));
    // The key is gone, not null: the layer inherits again.
    expect(calls("PUT", "/api/projects/alpha/config")[1].body).toEqual({ config: {} });
  });

  it("at the project scope: a stored level shows as overridden and keeps the chat model keys on Reset", async () => {
    handlers["GET /api/projects/alpha/config"] = () => ({
      config: { chat: { provider: "openai", model: "gpt-5", effort: "high" } },
      secrets: secrets(),
      import: IMPORT,
      read_only: false,
    });
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    expect(effort()).toHaveTextContent("High");
    await user.click(within(region("Models and keys")).getByRole("button", { name: "Reset Chat" }));
    expect(effort()).not.toHaveTextContent("High");
    expect(screen.getByLabelText("Chat model")).toHaveValue("");
  });

  it("at the defaults scope: PUTs {chat: {effort}} and has no inherit text", async () => {
    handlers["PUT /api/portal/defaults"] = (body) => ({
      config: body?.config ?? {},
      secrets: secrets(),
      no_provider_key: false,
    });
    const user = userEvent.setup();
    mount("/settings");
    await screen.findByTestId("config-form");
    expect(effort()).toHaveTextContent("Provider default");
    expect(await optionNames(user, "Effort")).toEqual([
      "Provider default",
      ...EFFORT_LEVELS.map((level) => effortLabel(level)),
    ]);
    await pick(user, "Effort", "Low");
    await user.click(within(region("Models and keys")).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("PUT", "/api/portal/defaults")).toHaveLength(1));
    expect(calls("PUT", "/api/portal/defaults")[0].body).toEqual({ config: { chat: { effort: "low" } } });
  });
});

// ---- inherited values ---------------------------------------------------------------------------

describe("inherited values", () => {
  it("an empty field shows what it inherits from portal defaults; a set one can be reset", async () => {
    handlers["GET /api/portal/defaults"] = () => ({
      config: { llm: { model: "anthropic/claude-sonnet-4-5", openai: { base_url: "http://gw.internal/v1" } } },
      secrets: secrets(),
      no_provider_key: false,
    });
    handlers["GET /api/projects/alpha/config"] = () => ({
      config: { chat: { provider: "openai", model: "gpt-5" } },
      secrets: secrets(),
      import: IMPORT,
      read_only: false,
    });
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    expect(screen.getByLabelText("Default model model")).toHaveAttribute(
      "placeholder",
      "Inherited: claude-sonnet-4-5 (Anthropic) from portal defaults",
    );
    expect(screen.getByLabelText("OpenAI-compatible base URL")).toHaveAttribute(
      "placeholder",
      "Inherited: http://gw.internal/v1 from portal defaults",
    );
    // Provider names, not ids.
    expect(screen.getByRole("combobox", { name: "Chat provider" })).toHaveTextContent("OpenAI");
    const models = within(region("Models and keys"));
    expect(models.getAllByTestId("overridden-here")).toHaveLength(1);
    await user.click(models.getByRole("button", { name: "Reset Chat" }));
    expect(screen.getByLabelText("Chat model")).toHaveValue("");
    expect(models.getByRole("button", { name: "Save" })).toBeEnabled();
  });

  it("names the organization in production, and the default model's provider otherwise", () => {
    const org = { llm: { model: "openai/gpt-5" } };
    expect(inheritedModelText({ task: null, projectLayer: {}, orgLayer: org, mode: "production" })).toBe(
      "Inherited: gpt-5 (OpenAI) from the organization",
    );
    expect(inheritedModelText({ task: "chat", projectLayer: { llm: { model: "anthropic/x" } }, orgLayer: {}, mode: "local" })).toBe(
      "Uses this project's default model",
    );
    expect(inheritedModelText({ task: null, projectLayer: null, orgLayer: null, mode: "local" })).toBe("Provider default");
  });

  it("helper wording: key status, test results, tasks without a key", () => {
    expect(
      projectKeyStatus({ provider: "openai", own: noKey, scope: "none", endpoint: true, mode: "production" }),
    ).toBe("No key: this project uses its own OpenAI endpoint");
    expect(projectKeyStatus({ provider: "openai", own: noKey, scope: "org", endpoint: false, mode: "production" })).toBe(
      "Using the organization key",
    );
    expect(keyTestText("unreachable")).toBe("Couldn't reach the provider");
    expect(keyTestText("rate_limited")).toBe("Rate limited - try again later");
    expect(tasksWithoutKey({ chat: { provider: "openai" } }, { anthropic: { set: true, hint: null } })).toEqual([
      "Chat is set to OpenAI, which has no key; new chats start on Anthropic",
    ]);
    // Nothing set for Chat while another provider has a key: Chat starts on it, no line.
    expect(tasksWithoutKey({}, { openrouter: { set: true, hint: null } })).toEqual([
      "Commit descriptions uses Anthropic, which has no key",
      "Rationale cards uses Anthropic, which has no key",
    ]);
    // No key at all: today's line.
    expect(tasksWithoutKey({ chat: { provider: "openai" } }, {})).toContain("Chat uses OpenAI, which has no key");
  });
});

// ---- org / global page warnings -----------------------------------------------------------------

describe("org and global settings", () => {
  it("warns about a task whose provider has no key, in a tinted alert", async () => {
    handlers["GET /api/portal/defaults"] = () => ({
      config: { chat: { provider: "openai" } },
      secrets: secrets({ anthropic: { set: true, hint: "...a1b2" } }),
      no_provider_key: false,
    });
    mount("/settings");
    const warning = await screen.findByTestId("task-key-warnings");
    expect(warning).toHaveTextContent("Chat is set to OpenAI, which has no key; new chats start on Anthropic.");
    expect(warning.className).toContain("bg-warning-soft");
  });

  it("the no-provider-key notice is a warning alert", async () => {
    handlers["GET /api/portal/defaults"] = () => ({ config: {}, secrets: secrets(), no_provider_key: true });
    mount("/settings");
    expect((await screen.findByTestId("no-provider-key")).className).toContain("bg-warning-soft");
  });

  it("a non-owner reads the org settings in a disabled form, with no key actions", async () => {
    handlers["GET /api/portal/state"] = () => prodState("admin");
    handlers["GET /api/portal/defaults"] = () => ({
      config: {},
      secrets: secrets({ anthropic: { set: true, hint: null } }),
      no_provider_key: false,
      read_only: true,
    });
    mount("/settings");
    expect(await screen.findByTestId("settings-owner-only")).toHaveTextContent(
      "Only owners can change organization settings.",
    );
    await screen.findByTestId("config-form");
    expect(screen.getByLabelText("Default model model")).toBeDisabled();
    expect(within(keyCard("anthropic")).getByTestId("key-status")).toHaveTextContent(/^Set$/);
    expect(within(keyCard("anthropic")).queryByRole("button")).toBeNull();
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
  });

  it("the instance-admin reader gets its own wording", async () => {
    handlers["GET /api/portal/state"] = () => prodState("reader");
    handlers["GET /api/portal/defaults"] = () => ({ config: {}, secrets: secrets(), no_provider_key: false, read_only: true });
    mount("/settings");
    expect(await screen.findByTestId("settings-reader")).toHaveTextContent(
      "You're viewing this organization as a platform administrator. Everything here is read-only.",
    );
    expect(screen.queryByTestId("settings-owner-only")).toBeNull();
  });
});

// ---- model suggestions (autocomplete) ------------------------------------------------------------

describe("model suggestions", () => {
  const LIVE = {
    provider: "anthropic",
    source: "live",
    result: "ok",
    models: [
      { id: "claude-opus-5-5", display_name: "Claude Opus 5.5" },
      { id: "claude-haiku-4-5", display_name: "claude-haiku-4-5" },
    ],
  };
  const modelCalls = () => log.filter((c) => c.path.includes("/models/"));
  // The id is each option's first span; a differing display name follows it.
  const listed = () => screen.queryAllByRole("option").map((o) => o.firstElementChild?.textContent);
  const modelInput = () => screen.getByLabelText("Default model model");

  const owner = () => {
    handlers["GET /api/portal/defaults"] = () => ({
      config: {},
      secrets: secrets({ anthropic: { set: true, hint: "...a1b2" } }),
      no_provider_key: false,
      read_only: false,
      can_test_keys: true,
    });
    handlers["GET /api/portal/defaults/models/anthropic"] = () => LIVE;
  };

  it("an owner who picks a keyed provider gets the listed ids on a click", async () => {
    owner();
    const user = userEvent.setup();
    mount("/settings");
    await screen.findByTestId("config-form");
    await user.click(modelInput());
    expect(screen.queryByRole("listbox")).toBeNull();
    await pick(user, "Default model provider", "Anthropic");
    await user.click(modelInput());
    await waitFor(() => expect(listed()).toEqual(["claude-opus-5-5", "claude-haiku-4-5"]));
    expect(screen.getByRole("option", { name: /claude-opus-5-5/ })).toHaveTextContent("Claude Opus 5.5");
    expect(screen.queryByTestId("model-suggest-fallback")).toBeNull();
  });

  it("typing filters the list; a listed id still shows all of it; any id is accepted", async () => {
    owner();
    const user = userEvent.setup();
    mount("/settings");
    await screen.findByTestId("config-form");
    await pick(user, "Default model provider", "Anthropic");
    await waitFor(() => expect(modelCalls()).toHaveLength(1));
    await user.type(modelInput(), "opus");
    await waitFor(() => expect(listed()).toEqual(["claude-opus-5-5"]));
    await user.clear(modelInput());
    await user.type(modelInput(), "claude-haiku-4-5");
    await waitFor(() => expect(listed()).toEqual(["claude-opus-5-5", "claude-haiku-4-5"]));
    await user.clear(modelInput());
    await user.type(modelInput(), "gpt-9");
    expect(await screen.findByText("No listed model matches. Any model id works.")).toBeInTheDocument();
    expect(modelInput()).toHaveValue("gpt-9");
  });

  it("picking a model fills the field and stages the section", async () => {
    owner();
    const user = userEvent.setup();
    mount("/settings");
    await screen.findByTestId("config-form");
    await pick(user, "Default model provider", "Anthropic");
    await user.click(modelInput());
    await user.click(await screen.findByRole("option", { name: /claude-haiku-4-5/ }));
    expect(modelInput()).toHaveValue("claude-haiku-4-5");
    await waitFor(() => expect(screen.queryByRole("listbox")).toBeNull());
    expect(within(region("Models and keys")).getByRole("button", { name: "Save" })).toBeEnabled();
  });

  it("a fallback answer says why, in words", async () => {
    owner();
    handlers["GET /api/portal/defaults/models/anthropic"] = () => ({ ...LIVE, source: "fallback", result: "rejected" });
    const user = userEvent.setup();
    mount("/settings");
    await screen.findByTestId("config-form");
    await pick(user, "Default model provider", "Anthropic");
    const hint = await screen.findByTestId("model-suggest-fallback");
    expect(hint).toHaveTextContent(
      "Suggestions are a short built-in list (the key cannot list models). Any model id works.",
    );
    await user.click(modelInput());
    await waitFor(() => expect(listed()).toContain("claude-opus-5-5"));
  });

  it("a blank provider opens no list and asks for nothing", async () => {
    owner();
    const user = userEvent.setup();
    mount("/settings");
    await screen.findByTestId("config-form");
    await user.click(modelInput());
    expect(screen.queryByRole("listbox")).toBeNull();
    expect(modelCalls()).toHaveLength(0);
  });

  it("a member view (can_test_keys false) makes no listing request", async () => {
    handlers["GET /api/projects/alpha/config"] = () => ({
      config: { llm: { model: "anthropic/claude-opus-5-5" } },
      secrets: secrets({ anthropic: { set: true, hint: "...a1b2" } }),
      import: IMPORT,
      read_only: false,
      can_test_keys: false,
    });
    mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    expect(screen.getByLabelText("Default model provider")).toHaveTextContent("Anthropic");
    expect(screen.queryByRole("listbox")).toBeNull();
    expect(modelCalls()).toHaveLength(0);
  });

  it("a reader makes no listing request", async () => {
    handlers["GET /api/portal/state"] = () => prodState("reader");
    handlers["GET /api/portal/defaults"] = () => ({
      config: { llm: { model: "anthropic/claude-opus-5-5" } },
      secrets: secrets({ anthropic: { set: true, hint: null } }),
      no_provider_key: false,
      read_only: true,
      can_test_keys: true,
    });
    mount("/settings");
    await screen.findByTestId("config-form");
    expect(screen.getByLabelText("Default model provider")).toHaveTextContent("Anthropic");
    expect(screen.queryByRole("listbox")).toBeNull();
    expect(modelCalls()).toHaveLength(0);
  });

  it("a project admin gets the project's listing, and a key save asks again (AC 4)", async () => {
    handlers["GET /api/projects/alpha/config"] = () => ({
      config: {},
      secrets: secrets({ anthropic: { set: true, hint: "...a1b2" } }),
      import: IMPORT,
      read_only: false,
      can_test_keys: true,
      effective_keys: { anthropic: "project", openai: "none", deepseek: "none", openrouter: "none" },
    });
    handlers["GET /api/projects/alpha/models/anthropic"] = () => LIVE;
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    await pick(user, "Default model provider", "Anthropic");
    await user.click(modelInput());
    await waitFor(() => expect(listed()).toHaveLength(2));
    expect(calls("GET", "/api/projects/alpha/models/anthropic")).toHaveLength(1);
    await user.keyboard("{Escape}");

    await user.click(within(keyCard("anthropic")).getByRole("button", { name: "Replace" }));
    await user.type(within(keyCard("anthropic")).getByLabelText("New Anthropic key"), "sk-ant-new-1234");
    await user.click(within(keyCard("anthropic")).getByRole("button", { name: "Save key" }));
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Replace" }));
    await waitFor(() => expect(calls("PUT", "/api/projects/alpha/config")).toHaveLength(1));
    await waitFor(() => expect(calls("GET", "/api/projects/alpha/models/anthropic").length).toBeGreaterThan(1));
  });
});

// ---- the Search section (plan 75, section 5.8) --------------------------------------------------

describe("Search", () => {
  const search = () => within(region("Search"));
  const modeSelect = () => search().getByRole("combobox", { name: "Search mode" });
  const index = () => within(screen.getByTestId("search-index"));
  // The open Select's own options (the page also holds native selects, whose options are always there).
  const listed = async (user: ReturnType<typeof userEvent.setup>, name: string) => {
    await user.click(screen.getByRole("combobox", { name }));
    const names = within(await screen.findByRole("listbox")).getAllByRole("option").map((o) => o.textContent);
    await user.keyboard("{Escape}");
    return names;
  };
  const SEMANTIC_DEFAULTS = {
    config: { search: { mode: "semantic", provider: "openai", model: "text-embedding-3-large" } },
    secrets: secrets({ openai: { set: true, hint: null } }),
    no_provider_key: false,
    read_only: false,
  };
  const semanticIndex = (over: Json = {}) =>
    searchIndex({
      mode: "semantic",
      provider: "openai",
      model: "text-embedding-3-large",
      key: "set",
      embedded: 312,
      failed: 2,
      total: 314,
      ...over,
    });

  it("project, inherited keyword: no provider fields, the help text, and Update index is off", async () => {
    mount("/p/alpha/settings");
    await screen.findByTestId("search-form");
    expect(modeSelect()).toHaveTextContent("Inherited: Keyword (BM25) from portal defaults");
    expect(search().getByText(/Keyword search is free and needs no key\./)).toHaveTextContent(
      "Semantic search also finds commits worded differently from your question. It sends each commit's subject, " +
        "message and WhyGraph description (written from the diff, so it names code), the titles of its pull requests " +
        "and every search's words to " +
        "the embedding provider. Keyword search sends nothing.",
    );
    expect(search().queryByRole("combobox", { name: "Embedding provider" })).toBeNull();
    expect(search().queryByLabelText("Embedding model")).toBeNull();
    expect(search().queryByTestId("search-key")).toBeNull();
    expect(search().queryByTestId("search-cost")).toBeNull();
    expect(search().queryByTestId("overridden-here")).toBeNull();
    expect(await index().findByTestId("search-index-line")).toHaveTextContent("Keyword search needs no index.");
    expect(index().getByRole("button", { name: "Update index" })).toBeDisabled();
    expect(calls("POST", "/api/projects/alpha/search-index/rebuild")).toHaveLength(0);
  });

  it("project: choosing Semantic shows the fields, needs a provider, and Save sends the [search] table", async () => {
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    await screen.findByTestId("search-form");
    expect(await listed(user, "Search mode")).toEqual([
      "Inherited: Keyword (BM25) from portal defaults",
      "Keyword (BM25)",
      "Semantic (RAG)",
    ]);
    await pick(user, "Search mode", "Semantic (RAG)");
    expect(search().getByTestId("overridden-here")).toHaveTextContent("Overridden here");
    // No provider to inherit: the field says so, and Save waits for one.
    expect(search().getByRole("combobox", { name: "Embedding provider" })).toHaveTextContent("Choose a provider");
    expect(search().getByRole("alert")).toHaveTextContent("Choose a provider for semantic search.");
    expect(search().getByRole("button", { name: "Save" })).toBeDisabled();
    // The select carries the Field's wiring: invalid, and described by its error.
    const providerSelect = search().getByRole("combobox", { name: "Embedding provider" });
    expect(providerSelect).toHaveAttribute("aria-invalid", "true");
    expect(providerSelect).toHaveAccessibleDescription("Choose a provider for semantic search.");
    expect(modeSelect()).toHaveAttribute("aria-invalid", "false");
    expect(modeSelect()).toHaveAccessibleDescription(/^Keyword search is free and needs no key\./);
    expect(await listed(user, "Embedding provider")).toEqual(["Choose a provider", "OpenAI", "OpenRouter", "Ollama"]);

    await pick(user, "Embedding provider", "OpenAI");
    expect(search().queryByRole("alert")).toBeNull();
    expect(providerSelect).toHaveAttribute("aria-invalid", "false");
    expect(providerSelect).toHaveAccessibleDescription(
      "Anthropic and DeepSeek offer no embeddings. Use OpenAI, OpenRouter or Ollama.",
    );
    expect(search().getByLabelText("Embedding model")).toHaveAttribute("placeholder", "text-embedding-3-small");
    // The default analyze provider is Anthropic, which is not the embedding provider.
    expect(search().getByText(/Keyword search is free/)).toHaveTextContent(
      "This is a different provider from the one that writes your descriptions.",
    );
    const key = search().getByTestId("search-key");
    expect(key).toHaveTextContent("OpenAI key: missing - add it under Models and keys");
    expect(within(key).getByRole("link", { name: "Models and keys" })).toHaveAttribute(
      "href",
      "/p/alpha/settings?section=models",
    );
    expect(search().getByTestId("search-cost")).toHaveTextContent(
      'Embedding is billed like every other model call and shows in Usage as "Search embeddings".',
    );
    expect(search().queryByTestId("search-inherit-note")).toBeNull();

    // The save starts a sync on the server; the index state is read again and says so.
    handlers["GET /api/projects/alpha/search-index"] = () =>
      searchIndex({
        mode: "semantic",
        provider: "openai",
        model: "text-embedding-3-small",
        inherited: { mode: false, provider: false, model: true },
        key: "missing",
        total: 314,
        running: true,
      });
    await user.click(search().getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("PUT", "/api/projects/alpha/config")).toHaveLength(1));
    // The provider is set here and none is inherited, so the blank model is stored as OpenAI's default.
    expect(calls("PUT", "/api/projects/alpha/config")[0].body).toEqual({
      config: { search: { mode: "semantic", provider: "openai", model: "text-embedding-3-small" } },
    });
    await waitFor(() =>
      expect(index().getByTestId("search-index-line")).toHaveTextContent("Indexing: 0 of 314 commits indexed so far"),
    );
    expect(index().getByRole("button", { name: "Update index" })).toBeEnabled();
  });

  it("project, inherited semantic: shows the inherited values, a set key and the counts; Reset goes back", async () => {
    handlers["GET /api/portal/defaults"] = () => SEMANTIC_DEFAULTS;
    handlers["GET /api/projects/alpha/search-index"] = () => semanticIndex();
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    await screen.findByTestId("search-form");
    await waitFor(() => expect(modeSelect()).toHaveTextContent("Inherited: Semantic (RAG) from portal defaults"));
    expect(search().getByRole("combobox", { name: "Embedding provider" })).toHaveTextContent(
      "Inherited: OpenAI from portal defaults",
    );
    expect(search().getByLabelText("Embedding model")).toHaveAttribute(
      "placeholder",
      "Inherited: text-embedding-3-large from portal defaults",
    );
    expect(search().getByTestId("search-key")).toHaveTextContent("OpenAI key: set");
    expect(search().queryByTestId("overridden-here")).toBeNull();
    expect(await index().findByTestId("search-index-line")).toHaveTextContent("312 of 314 commits indexed, 2 failed");

    // Each field overrides on its own and resets on its own.
    await pick(user, "Embedding provider", "Ollama");
    expect(search().getByTestId("search-key")).toHaveTextContent("Ollama needs no key.");
    expect(search().getAllByTestId("overridden-here")).toHaveLength(1);
    await user.click(search().getByRole("button", { name: "Reset Embedding provider" }));
    expect(search().queryByTestId("overridden-here")).toBeNull();
    expect(search().getByRole("button", { name: "Save" })).toBeDisabled();

    // A project's own Keyword wins over the inherited Semantic, and hides the fields.
    await pick(user, "Search mode", "Keyword (BM25)");
    expect(search().queryByRole("combobox", { name: "Embedding provider" })).toBeNull();
    await user.click(search().getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("PUT", "/api/projects/alpha/config")).toHaveLength(1));
    expect(calls("PUT", "/api/projects/alpha/config")[0].body).toEqual({ config: { search: { mode: "keyword" } } });
    await user.click(search().getByRole("button", { name: "Reset Search mode" }));
    await user.click(search().getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("PUT", "/api/projects/alpha/config")).toHaveLength(2));
    // The table is gone, not empty: the layer inherits again.
    expect(calls("PUT", "/api/projects/alpha/config")[1].body).toEqual({ config: {} });
  });

  it("a changed provider with a blank model stores that provider's default, never the inherited model", async () => {
    handlers["GET /api/portal/defaults"] = () => ({
      config: { search: { mode: "semantic", provider: "ollama", model: "nomic-embed-text" } },
      secrets: secrets(),
      no_provider_key: false,
      read_only: false,
    });
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    await screen.findByTestId("search-form");
    await waitFor(() => expect(modeSelect()).toHaveTextContent("Inherited: Semantic (RAG) from portal defaults"));
    const model = () => search().getByLabelText("Embedding model");
    expect(model()).toHaveAttribute("placeholder", "Inherited: nomic-embed-text from portal defaults");

    await pick(user, "Embedding provider", "OpenAI");
    // The inherited model is Ollama's: the field shows OpenAI's default and says what a blank saves.
    expect(model()).toHaveAttribute("placeholder", "text-embedding-3-small");
    expect(model()).toHaveAccessibleDescription("Blank saves this provider's default model.");
    expect(search().queryByRole("alert")).toBeNull();
    await user.click(search().getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("PUT", "/api/projects/alpha/config")).toHaveLength(1));
    expect(calls("PUT", "/api/projects/alpha/config")[0].body).toEqual({
      config: { search: { provider: "openai", model: "text-embedding-3-small" } },
    });
    // The stored model comes back into the field.
    await waitFor(() => expect(model()).toHaveValue("text-embedding-3-small"));
  });

  it("a changed provider on Ollama needs its own model; the inherited provider keeps a blank model blank", async () => {
    handlers["GET /api/portal/defaults"] = () => ({
      config: { search: { mode: "semantic", provider: "openai", model: "text-embedding-3-small" } },
      secrets: secrets(),
      no_provider_key: false,
      read_only: false,
    });
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    await screen.findByTestId("search-form");
    await waitFor(() => expect(modeSelect()).toHaveTextContent("Inherited: Semantic (RAG) from portal defaults"));
    const model = () => search().getByLabelText("Embedding model");

    // OpenAI's inherited model does not satisfy Ollama.
    await pick(user, "Embedding provider", "Ollama");
    expect(model()).toHaveAttribute("placeholder", "No default: enter a model");
    expect(search().getByRole("alert")).toHaveTextContent(
      "Ollama has no default model. Enter one, for example nomic-embed-text or mxbai-embed-large.",
    );
    expect(search().getByRole("button", { name: "Save" })).toBeDisabled();
    expect(calls("PUT", "/api/projects/alpha/config")).toHaveLength(0);

    // The same provider as the inherited one: a blank model inherits, and no model key is written.
    await pick(user, "Embedding provider", "OpenAI");
    expect(search().queryByRole("alert")).toBeNull();
    expect(model()).toHaveAttribute("placeholder", "Inherited: text-embedding-3-small from portal defaults");
    expect(model()).toHaveAccessibleDescription("Leave it blank for the provider's default.");
    await user.click(search().getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("PUT", "/api/projects/alpha/config")).toHaveLength(1));
    expect(calls("PUT", "/api/projects/alpha/config")[0].body).toEqual({ config: { search: { provider: "openai" } } });
  });

  it("an invalid model id blocks a semantic save with a message, and never a keyword save", async () => {
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    await screen.findByTestId("search-form");
    await pick(user, "Search mode", "Semantic (RAG)");
    await pick(user, "Embedding provider", "OpenAI");
    await user.type(search().getByLabelText("Embedding model"), "bad model");
    await user.click(search().getByRole("button", { name: "Save" }));
    expect(await search().findByRole("alert")).toHaveTextContent("No spaces in a model id");
    expect(calls("PUT", "/api/projects/alpha/config")).toHaveLength(0);

    // In keyword mode the field is hidden, so it is not checked: the save goes out.
    await pick(user, "Search mode", "Keyword (BM25)");
    expect(search().queryByLabelText("Embedding model")).toBeNull();
    expect(search().queryByRole("alert")).toBeNull();
    await user.click(search().getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("PUT", "/api/projects/alpha/config")).toHaveLength(1));
    expect(calls("PUT", "/api/projects/alpha/config")[0].body).toEqual({
      config: { search: { mode: "keyword", provider: "openai", model: "bad model" } },
    });
  });

  it("project, own semantic on Ollama: the model is required, and a typed one is saved", async () => {
    handlers["GET /api/projects/alpha/config"] = () => ({
      config: { search: { mode: "semantic", provider: "ollama" }, analyze: { max_diff_chars: 5000 } },
      secrets: secrets(),
      import: IMPORT,
      read_only: false,
    });
    handlers["GET /api/projects/alpha/search-index"] = () =>
      searchIndex({
        mode: "semantic",
        provider: "ollama",
        inherited: { mode: false, provider: false, model: true },
        last_error: "no_key",
      });
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    await screen.findByTestId("search-form");
    expect(modeSelect()).toHaveTextContent("Semantic (RAG)");
    expect(search().getAllByTestId("overridden-here")).toHaveLength(2);
    expect(search().getByLabelText("Embedding model")).toHaveAttribute("placeholder", "No default: enter a model");
    expect(search().getByRole("alert")).toHaveTextContent(
      "Ollama has no default model. Enter one, for example nomic-embed-text or mxbai-embed-large.",
    );
    expect(search().getByTestId("search-key")).toHaveTextContent("Ollama needs no key.");
    expect(await index().findByTestId("search-index-line")).toHaveTextContent(
      "Not indexed yet: starts at the next scan or search",
    );
    expect(index().getByTestId("search-index-error")).toHaveTextContent(
      "The last update stopped: the provider, its model or its key is not set.",
    );

    await user.type(search().getByLabelText("Embedding model"), "nomic-embed-text");
    expect(search().queryByRole("alert")).toBeNull();
    await user.click(search().getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("PUT", "/api/projects/alpha/config")).toHaveLength(1));
    // Only [search] changed; the other tables of the layer go back as stored.
    expect(calls("PUT", "/api/projects/alpha/config")[0].body).toEqual({
      config: {
        search: { mode: "semantic", provider: "ollama", model: "nomic-embed-text" },
        analyze: { max_diff_chars: 5000 },
      },
    });
  });

  it("Update index calls the POST, shows the queued answer, and polls while the sync runs", async () => {
    handlers["GET /api/portal/defaults"] = () => SEMANTIC_DEFAULTS;
    handlers["GET /api/projects/alpha/search-index"] = () => semanticIndex({ embedded: 100, failed: 0 });
    handlers["POST /api/projects/alpha/search-index/rebuild"] = () =>
      json({ ...semanticIndex({ embedded: 100, failed: 0, running: true }), queued: true }, 202);
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
      mount("/p/alpha/settings");
      await screen.findByTestId("search-form");
      expect(await index().findByTestId("search-index-line")).toHaveTextContent("100 of 314 commits indexed");
      expect(index().queryByTestId("search-index-queued")).toBeNull();
      const gets = () => calls("GET", "/api/projects/alpha/search-index").length;
      const before = gets();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(7000);
      });
      // Nothing runs: the state is not read again.
      expect(gets()).toBe(before);

      handlers["GET /api/projects/alpha/search-index"] = () =>
        semanticIndex({ embedded: 200, failed: 0, running: true });
      await user.click(index().getByRole("button", { name: "Update index" }));
      await waitFor(() => expect(calls("POST", "/api/projects/alpha/search-index/rebuild")).toHaveLength(1));
      expect(calls("POST", "/api/projects/alpha/search-index/rebuild")[0].body).toBeNull();
      await waitFor(() =>
        expect(index().getByTestId("search-index-line")).toHaveTextContent("Indexing: 100 of 314 commits indexed so far"),
      );
      expect(index().getByTestId("search-index-queued")).toHaveTextContent(
        "An update runs already. It runs once more when it ends.",
      );
      // While it runs, the state is read again every three seconds.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3500);
      });
      await waitFor(() =>
        expect(index().getByTestId("search-index-line")).toHaveTextContent("Indexing: 200 of 314 commits indexed so far"),
      );
      handlers["GET /api/projects/alpha/search-index"] = () =>
        semanticIndex({ embedded: 313, failed: 1, last_error: "input_rejected" });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3500);
      });
      await waitFor(() =>
        expect(index().getByTestId("search-index-line")).toHaveTextContent("313 of 314 commits indexed, 1 failed"),
      );
      expect(index().queryByTestId("search-index-queued")).toBeNull();
      expect(index().getByTestId("search-index-error")).toHaveTextContent(
        "The provider refused the text of some commits. Keyword search still finds them.",
      );
      // The sync ended: no more polling.
      const after = gets();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(7000);
      });
      expect(gets()).toBe(after);

      // A later sync (here seen after another section's save) does not bring the queued note back.
      handlers["GET /api/projects/alpha/search-index"] = () => semanticIndex({ embedded: 313, failed: 0, running: true });
      await user.click(within(region("Git hooks")).getByRole("checkbox", { name: /post-merge/ }));
      await user.click(within(region("Git hooks")).getByRole("button", { name: "Save" }));
      await waitFor(() =>
        expect(index().getByTestId("search-index-line")).toHaveTextContent("Indexing: 313 of 314 commits indexed so far"),
      );
      expect(index().queryByTestId("search-index-queued")).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("a refused Update index is worded by the registry, never as a raw code", async () => {
    handlers["GET /api/portal/defaults"] = () => SEMANTIC_DEFAULTS;
    handlers["GET /api/projects/alpha/search-index"] = () => semanticIndex();
    handlers["POST /api/projects/alpha/search-index/rebuild"] = () =>
      json({ error: "this project searches by keyword", code: "search_not_semantic" }, 409);
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    await screen.findByTestId("search-form");
    const button = await index().findByRole("button", { name: "Update index" });
    // The mode changed elsewhere since the block loaded: the refusal makes it read the state again.
    handlers["GET /api/projects/alpha/search-index"] = () => searchIndex();
    const before = calls("GET", "/api/projects/alpha/search-index").length;
    await user.click(button);
    expect(await index().findByText(/This project searches by keyword, so there is no index to update\./)).toBeInTheDocument();
    expect(index().queryByText(/search_not_semantic/)).toBeNull();
    await waitFor(() => expect(index().getByTestId("search-index-line")).toHaveTextContent("Keyword search needs no index."));
    expect(calls("GET", "/api/projects/alpha/search-index").length).toBe(before + 1);
    expect(index().getByRole("button", { name: "Update index" })).toBeDisabled();
  });

  it("words every last_error code, the index line in each state, and the resolved analyze provider", () => {
    expect(
      ["no_key", "rejected", "bad_request", "rate_limited", "input_rejected", "unreachable", "budget", "unexpected"].map(
        searchIndexErrorText,
      ),
    ).toEqual([
      "The last update stopped: the provider, its model or its key is not set.",
      "The last update stopped: the provider refused the key.",
      "The last update stopped: the provider refused the request. Check the embedding model's name.",
      "The last update stopped: the provider's rate limit was reached. Try again later.",
      "The provider refused the text of some commits. Keyword search still finds them.",
      "The last update stopped: the provider could not be reached.",
      "The last update stopped: the monthly budget is used up.",
      "The last update stopped with an unexpected error.",
    ]);
    // A code this build does not know is never shown raw.
    expect(searchIndexErrorText("brand_new")).toBe("The last update stopped with an unexpected error.");

    const state = (over: Json) => semanticIndex(over) as never;
    expect(searchIndexLine(state({}))).toBe("312 of 314 commits indexed, 2 failed");
    expect(searchIndexLine(state({ failed: 0, embedded: 314 }))).toBe("314 of 314 commits indexed");
    expect(searchIndexLine(state({ embedded: 0, failed: 0 }))).toBe("Not indexed yet: starts at the next scan or search");
    expect(searchIndexLine(state({ running: true, embedded: 0, failed: 0 }))).toBe("Indexing: 0 of 314 commits indexed so far");
    expect(searchIndexLine(state({ mode: "keyword", embedded: 0, failed: 0 }))).toBe("Keyword search needs no index.");
    expect(searchIndexLine(state({ mode: "keyword" }))).toBe(
      "Keyword search needs no index. 312 of 314 commits indexed, 2 failed stay stored for the next switch to Semantic (RAG).",
    );

    expect(resolvedTaskProvider({}, { analyze: { provider: "openai" } }, "analyze")).toBe("openai");
    expect(resolvedTaskProvider({ llm: { model: "deepseek/x" } }, { llm: { model: "openai/y" } }, "analyze")).toBe("deepseek");
    expect(resolvedTaskProvider(null, null, "analyze")).toBe("anthropic");
  });

  it("a viewer reads the section: disabled selects, no Save, and Update index is off", async () => {
    handlers["GET /api/projects/alpha"] = () => project({ my_role: "viewer", permissions: ["project.read"] });
    handlers["GET /api/projects/alpha/config"] = () => ({
      config: { search: { provider: "openrouter" } },
      secrets: secrets(),
      import: IMPORT,
      read_only: true,
      can_test_keys: false,
      effective_keys: { anthropic: "none", openai: "none", deepseek: "none", openrouter: "org" },
    });
    handlers["GET /api/portal/defaults"] = () => ({ ...SEMANTIC_DEFAULTS, read_only: true });
    handlers["GET /api/projects/alpha/search-index"] = () =>
      semanticIndex({ provider: "openrouter", inherited: { mode: true, provider: false, model: true } });
    mount("/p/alpha/settings");
    await screen.findByTestId("search-form");
    await waitFor(() => expect(modeSelect()).toHaveTextContent("Inherited: Semantic (RAG) from portal defaults"));
    expect(modeSelect()).toBeDisabled();
    expect(search().getByRole("combobox", { name: "Embedding provider" })).toBeDisabled();
    expect(search().getByLabelText("Embedding model")).toBeDisabled();
    expect(search().getByTestId("search-key")).toHaveTextContent("OpenRouter key: set");
    expect(search().queryByRole("button", { name: "Save" })).toBeNull();
    expect(search().queryByRole("button", { name: /^Reset/ })).toBeDisabled();
    expect(await index().findByTestId("search-index-line")).toHaveTextContent("312 of 314 commits indexed, 2 failed");
    expect(index().getByRole("button", { name: "Update index" })).toBeDisabled();
  });

  it("the index line loads behind a skeleton, and a failed load can be retried", async () => {
    let release: (value: Response) => void = () => {};
    handlers["GET /api/projects/alpha/search-index"] = () => new Promise<Response>((resolve) => (release = resolve));
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    await screen.findByTestId("search-form");
    expect(index().getByRole("status")).toHaveTextContent("Loading the search index");
    expect(index().queryByRole("button", { name: "Update index" })).toBeNull();
    release(json({ error: "boom" }, 500));
    expect(await index().findByText("Couldn't load the search index")).toBeInTheDocument();
    handlers["GET /api/projects/alpha/search-index"] = () => searchIndex();
    await user.click(index().getByRole("button", { name: "Retry" }));
    expect(await index().findByTestId("search-index-line")).toHaveTextContent("Keyword search needs no index.");
  });

  it("org defaults: Keyword and Semantic only, the inherit note, no index block and no button", async () => {
    handlers["PUT /api/portal/defaults"] = (body) => ({
      config: body?.config ?? {},
      secrets: secrets({ openai: { set: true, hint: "...a1b2" } }),
      no_provider_key: false,
    });
    handlers["GET /api/portal/defaults"] = () => ({
      config: {},
      secrets: secrets({ openai: { set: true, hint: "...a1b2" } }),
      no_provider_key: false,
      read_only: false,
    });
    const user = userEvent.setup();
    mount("/settings");
    await screen.findByTestId("search-form");
    // Keyword mode: the default shows, with nothing else.
    expect(modeSelect()).toHaveTextContent("Keyword (BM25)");
    expect(await listed(user, "Search mode")).toEqual(["Keyword (BM25)", "Semantic (RAG)"]);
    expect(search().queryByRole("combobox", { name: "Embedding provider" })).toBeNull();
    expect(search().queryByTestId("search-inherit-note")).toBeNull();
    expect(screen.queryByTestId("search-index")).toBeNull();
    expect(screen.queryByRole("button", { name: "Update index" })).toBeNull();

    // Semantic mode: the fields, the key of the defaults, and the note for the projects that inherit.
    await pick(user, "Search mode", "Semantic (RAG)");
    await pick(user, "Embedding provider", "OpenAI");
    expect(search().queryByTestId("overridden-here")).toBeNull();
    expect(search().getByTestId("search-key")).toHaveTextContent("OpenAI key: set");
    expect(search().getByTestId("search-inherit-note")).toHaveTextContent(
      "Projects that inherit this start indexing at their next scan or search. Each project's budget applies.",
    );
    await user.type(search().getByLabelText("Embedding model"), "text-embedding-3-large");
    await user.click(search().getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("PUT", "/api/portal/defaults")).toHaveLength(1));
    expect(calls("PUT", "/api/portal/defaults")[0].body).toEqual({
      config: { search: { mode: "semantic", provider: "openai", model: "text-embedding-3-large" } },
    });
    expect(screen.queryByTestId("search-index")).toBeNull();
    expect(log.some((c) => c.path.includes("/search-index"))).toBe(false);

    await pick(user, "Embedding provider", "OpenRouter");
    const key = search().getByTestId("search-key");
    expect(key).toHaveTextContent("OpenRouter key: missing - add it under Models and keys");
    expect(within(key).getByRole("link", { name: "Models and keys" })).toHaveAttribute("href", "/settings?section=models");
  });

  it("production names the organization in the inherit labels", async () => {
    handlers["GET /api/portal/state"] = () => prodState("owner");
    handlers["GET /api/projects/alpha"] = () => project({ source: "github" });
    handlers["GET /api/portal/defaults"] = () => SEMANTIC_DEFAULTS;
    handlers["GET /api/projects/alpha/search-index"] = () => semanticIndex();
    mount("/p/alpha/settings");
    await screen.findByTestId("search-form");
    await waitFor(() => expect(modeSelect()).toHaveTextContent("Inherited: Semantic (RAG) from the organization"));
    expect(search().getByRole("combobox", { name: "Embedding provider" })).toHaveTextContent(
      "Inherited: OpenAI from the organization",
    );
  });
});

// ---- read-only project settings, production copy, importing -------------------------------------

describe("project settings by audience and mode", () => {
  it("a viewer sees every field disabled, the notice, and no key action", async () => {
    handlers["GET /api/projects/alpha"] = () =>
      project({ my_role: "viewer", permissions: ["project.read"] });
    handlers["GET /api/projects/alpha/config"] = () => ({
      config: {},
      secrets: secrets({ anthropic: { set: true, hint: null } }),
      import: IMPORT,
      read_only: true,
      can_test_keys: false,
      effective_keys: { anthropic: "project", openai: "none", deepseek: "none", openrouter: "none" },
    });
    mount("/p/alpha/settings");
    expect(await screen.findByTestId("settings-read-only")).toHaveTextContent(
      "You can view these settings but not change them. Project admins can.",
    );
    await screen.findByTestId("config-form");
    expect(screen.getByLabelText("Display name")).toBeDisabled();
    expect(screen.getByLabelText("Default model model")).toBeDisabled();
    expect(screen.getByRole("combobox", { name: "Default model provider" })).toBeDisabled();
    // SET-4: every control, including the ones `<fieldset disabled>` does not
    // reach (Base UI's Switch and Checkbox are spans).
    for (const select of Array.from(document.querySelectorAll("select"))) {
      expect(select).toBeDisabled();
    }
    const forge = screen.getByRole("switch", { name: "Fetch pull requests and issues from GitHub" });
    expect(forge).toHaveAttribute("data-disabled");
    for (const box of screen.getAllByRole("checkbox")) expect(box).toHaveAttribute("data-disabled");
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
    expect(within(keyCard("anthropic")).queryByRole("button")).toBeNull();
    expect(within(keyCard("anthropic")).getByTestId("key-status")).toHaveTextContent(/^Set$/);
  });

  it("production: endpoint help without host.docker.internal, no hooks, no token card", async () => {
    handlers["GET /api/portal/state"] = () => prodState("owner");
    handlers["GET /api/projects/alpha"] = () => project({ source: "github", root: null, github_full_name: "acme/alpha" });
    mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    expect(document.body).not.toHaveTextContent("host.docker.internal");
    expect(screen.queryByRole("region", { name: "Git hooks" })).toBeNull();
    expect(screen.queryByTestId("key-github")).toBeNull();
  });

  it("local: the endpoint help names host.docker.internal", async () => {
    mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    expect(region("Models and keys")).toHaveTextContent("host.docker.internal");
  });

  it("an importing project says so, never folder missing or not set up", async () => {
    handlers["GET /api/portal/state"] = () => prodState("owner");
    handlers["GET /api/projects/alpha"] = () =>
      project({
        source: "github",
        root: null,
        importing: true,
        initialized: false,
        root_status: "missing",
        github_full_name: "acme/alpha",
        running_scan: { id: 3, status: "running", trigger: "initial" },
      });
    mount("/p/alpha/settings");
    expect(await screen.findByTestId("importing-notice")).toHaveTextContent("Importing acme/alpha");
    expect(screen.queryByTestId("project-unavailable")).toBeNull();
    expect(screen.queryByTestId("not-initialized")).toBeNull();
  });
});

// ---- connected portals and the budget form ------------------------------------------------------

describe("connected portals and the project budget", () => {
  it("lists revoked connections with the reason, and Revoke asks first (SET-10)", async () => {
    handlers["GET /api/portal/state"] = () => prodState("owner");
    handlers["GET /api/projects/alpha"] = () => project({ source: "github", root: null });
    handlers["GET /api/projects/alpha/access"] = () => ({ restricted: false, org_default: "viewer", people: [], invitations: [] });
    handlers["GET /api/projects/alpha/connections"] = () => [
      { uid: "c1", user_login: "grace", user_name: "Grace", client_name: "grace-mbp", created_at: "2026-10-01T00:00:00Z", last_used_at: null, revoked_at: null, revoked_reason: null },
      { uid: "c2", user_login: "sam", user_name: "Sam", client_name: "sam-air", created_at: "2026-09-01T00:00:00Z", last_used_at: null, revoked_at: "2026-10-05T00:00:00Z", revoked_reason: "admin_revoked" },
    ];
    handlers["DELETE /api/projects/alpha/connections/c1"] = () => new Response(null, { status: 204 });
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    const section = await screen.findByTestId("project-connections");
    await waitFor(() => expect(section).toHaveTextContent("grace-mbp"));
    expect(within(section).getByRole("heading", { name: "Connected machines" })).toBeInTheDocument();
    expect(section).toHaveTextContent("Members' machines linked to this project.");
    // The section nav names it too.
    expect(screen.getAllByText("Connected machines").length).toBeGreaterThan(1);
    expect(calls("GET", "/api/projects/alpha/connections?include=revoked")).not.toHaveLength(0);
    const revoked = within(section).getByTestId("revoked-connections");
    expect(revoked).toHaveTextContent("Revoked (last 30 days)");
    expect(revoked).toHaveTextContent("sam-air");
    expect(revoked).toHaveTextContent("Revoked by an admin");
    await user.click(within(section).getByRole("button", { name: "Revoke" }));
    const dialog = await screen.findByRole("dialog");
    expect(calls("DELETE", "/api/projects/alpha/connections/c1")).toHaveLength(0);
    await user.click(within(dialog).getByRole("button", { name: "Revoke" }));
    await waitFor(() => expect(calls("DELETE", "/api/projects/alpha/connections/c1")).toHaveLength(1));
  });

  it("the project budget is a section form: Save sends it, Saved says so", async () => {
    handlers["PUT /api/projects/alpha/budget"] = (body) => ({ ...body, spent_usd: 0, pct: 0 });
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    const budget = within(await screen.findByTestId("project-budget"));
    expect(budget.getByRole("button", { name: "Save" })).toBeDisabled();
    await user.type(budget.getByLabelText("Monthly budget (USD)"), "25");
    await user.click(budget.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("PUT", "/api/projects/alpha/budget")).toHaveLength(1));
    expect(calls("PUT", "/api/projects/alpha/budget")[0].body).toEqual({ monthly_usd: 25, hard_stop: false });
  });

  it("access rows wrap instead of squeezing the name (PH-8)", async () => {
    handlers["GET /api/portal/state"] = () => prodState("owner");
    handlers["GET /api/projects/alpha"] = () => project({ source: "github", root: null });
    handlers["GET /api/projects/alpha/access"] = () => ({
      restricted: false,
      org_default: "viewer",
      people: [{ uid: "u2", login: "meg", name: "Meg", avatar: null, org_role: "member", project_role: "contributor", source: "grant" }],
      invitations: [],
    });
    mount("/p/alpha/settings");
    const row = await screen.findByTestId("access-u2");
    expect(row.className).toContain("row-wrap");
    expect(within(row).getByRole("option", { name: "Contributor" })).toBeInTheDocument();
  });
});

describe("Chat mode", () => {
  const modeSelect = () => within(region("Models and keys")).getByRole("combobox", { name: "Mode" });

  it("at the project scope: PUTs [chat].mode, and an unknown stored id shows and saves", async () => {
    handlers["GET /api/projects/alpha/config"] = () => ({
      config: { chat: { mode: "future" } },
      secrets: secrets(),
      import: IMPORT,
      read_only: false,
    });
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    await screen.findByTestId("config-form");
    expect(modeSelect()).toHaveTextContent("future (unknown)");
    // An unknown stored id does not block saving a change elsewhere in the form.
    await pick(user, "Effort", "Low");
    await user.click(within(region("Models and keys")).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("PUT", "/api/projects/alpha/config")).toHaveLength(1));
    expect(calls("PUT", "/api/projects/alpha/config")[0].body).toEqual({ config: { chat: { effort: "low", mode: "future" } } });
    await pick(user, "Mode", "Lead");
    await user.click(within(region("Models and keys")).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("PUT", "/api/projects/alpha/config")).toHaveLength(2));
    expect(calls("PUT", "/api/projects/alpha/config")[1].body).toEqual({ config: { chat: { effort: "low", mode: "lead" } } });
  });

  it("at the defaults scope there is no Mode select", async () => {
    mount("/settings");
    await screen.findByTestId("config-form");
    expect(within(region("Models and keys")).queryByRole("combobox", { name: "Mode" })).toBeNull();
  });
});

// ---- the beta switch ----------------------------------------------------------------------------

describe("Agents: the describe beta switch", () => {
  const NAME = /Describe commits with Claude Code \(beta\)/;
  const inits = () => calls("POST", "/api/projects/alpha/init");
  const agents = () => region("Agents");
  const withConfig = (config: Json) => {
    handlers["GET /api/projects/alpha/config"] = () => ({ config, secrets: secrets(), import: IMPORT, read_only: false });
  };

  it("shows for a local project with Claude Code, from the project layer, and goes into preview and apply", async () => {
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    const box = await screen.findByRole("checkbox", { name: NAME });
    expect(box).not.toBeChecked();
    expect(box.closest("label")).toHaveTextContent("Adds /wg-describe. It uses your own Claude plan limits.");
    await waitFor(() => expect(inits().at(-1)?.body).toMatchObject({ dry_run: true, beta_skills: [] }));
    expect(within(agents()).getByRole("button", { name: "Save" })).toBeDisabled();

    await user.click(box);
    await waitFor(() => expect(inits().at(-1)?.body).toMatchObject({ dry_run: true, beta_skills: ["wg-describe"] }));
    const before = calls("GET", "/api/projects/alpha/config").length;
    withConfig({ agents: { beta_skills: ["wg-describe"] } });
    await user.click(within(agents()).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(inits().some((c) => c.body?.dry_run !== true)).toBe(true));
    expect(inits().find((c) => c.body?.dry_run !== true)?.body).toMatchObject({ beta_skills: ["wg-describe"] });
    await waitFor(() => expect(calls("GET", "/api/projects/alpha/config").length).toBeGreaterThan(before));
  });

  it("can be switched off, and Discard puts the saved value back", async () => {
    withConfig({ agents: { beta_skills: ["wg-describe"] } });
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    const box = await screen.findByRole("checkbox", { name: NAME });
    await user.click(box);
    expect(box).not.toBeChecked();
    await user.click(within(agents()).getByRole("button", { name: "Discard" }));
    expect(box).toBeChecked();

    await user.click(box);
    await waitFor(() => expect(inits().at(-1)?.body).toMatchObject({ dry_run: true, beta_skills: [] }));
    await waitFor(() => expect(within(agents()).getByRole("button", { name: "Save" })).toBeEnabled());
    await user.click(within(agents()).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(inits().some((c) => c.body?.dry_run !== true)).toBe(true));
    expect(inits().find((c) => c.body?.dry_run !== true)?.body).toMatchObject({ beta_skills: [] });
  });

  it("is hidden without Claude Code, and nothing is sent", async () => {
    handlers["GET /api/projects/alpha"] = () => project({ agents: ["cursor"] });
    mount("/p/alpha/settings");
    await waitFor(() => expect(inits().length).toBeGreaterThan(0));
    await screen.findByTestId("config-form");
    expect(screen.queryByRole("checkbox", { name: NAME })).toBeNull();
    expect(inits().every((c) => !("beta_skills" in (c.body ?? {})))).toBe(true);
  });

  it("is hidden for a linked project, and nothing is sent", async () => {
    handlers["GET /api/projects/alpha"] = () => project({ source: "platform", link: null });
    mount("/p/alpha/settings");
    await waitFor(() => expect(inits().length).toBeGreaterThan(0));
    expect(screen.queryByRole("checkbox", { name: NAME })).toBeNull();
    expect(inits().every((c) => !("beta_skills" in (c.body ?? {})))).toBe(true);
  });

  it("stays as it was when another section is saved", async () => {
    withConfig({ agents: { beta_skills: ["wg-describe"] } });
    handlers["PUT /api/projects/alpha/config"] = (body) => ({
      config: { ...(body?.config as Json), agents: { beta_skills: ["wg-describe"] } },
      secrets: secrets(),
      import: IMPORT,
    });
    const user = userEvent.setup();
    mount("/p/alpha/settings");
    const box = await screen.findByRole("checkbox", { name: NAME });
    expect(box).toBeChecked();
    const plans = region("Plans");
    await user.type(within(plans).getByRole("textbox"), "x");
    await user.click(within(plans).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("PUT", "/api/projects/alpha/config")).toHaveLength(1));
    await within(plans).findByTestId("section-saved");
    expect(screen.getByRole("checkbox", { name: NAME })).toBeChecked();
    expect(within(agents()).getByRole("button", { name: "Save" })).toBeDisabled();
  });
});
