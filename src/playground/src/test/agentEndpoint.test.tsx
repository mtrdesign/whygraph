import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { RouterProvider, createMemoryHistory } from "@tanstack/react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PROJECT_ACTIONS } from "../lib/permissions";
import { createAppRouter } from "../router";
import { ThemeProvider } from "../theme";

type Json = Record<string, unknown>;
type Handler = (body: Json | null) => unknown;

const log: { method: string; path: string; body: Json | null }[] = [];
let handlers: Record<string, Handler>;
let tokens: Json[];
let endpoint: { enabled: boolean; files: boolean };

const json = (data: unknown, status = 200) =>
  new Response(JSON.stringify(data), { status, headers: { "content-type": "application/json" } });

function prodState(role: string, suspended = false): Json {
  return {
    mode: "production",
    host_kind: "org",
    base_url: "http://whygraph.localhost:8765",
    setup_complete: true,
    bootstrap_required: false,
    user: { uid: "u1", display_name: "Ada", email: "ada@example.com", role: null, is_instance_admin: false },
    org: { slug: "acme", name: "Acme", role, default_project_role: "contributor", suspended: suspended ? { at: "2026-11-01T00:00:00Z" } : null },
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

function project(permissions: readonly string[] = PROJECT_ACTIONS): Json {
  return {
    slug: "alpha",
    name: "Alpha",
    source: "github",
    root: null,
    remote_url: null,
    initialized: true,
    initialized_at: "2026-01-01T00:00:00+00:00",
    last_scan_at: "2026-01-02T00:00:00+00:00",
    created_at: "2026-01-01T00:00:00+00:00",
    root_status: "ok",
    running_scan: null,
    restricted: false,
    my_role: "admin",
    permissions,
    last_scan_status: "ok",
    stale: null,
    agents: [],
    missing_key: null,
    mcp_url: "http://127.0.0.1:8765/mcp/alpha",
    detected: { existing_db: false, managed_hooks: [], detected_agents: [], custom_db_paths: [] },
    stats: null,
  };
}

const noKey = { set: false, hint: null };
const SECRETS = {
  llm: { anthropic: noKey, openai: noKey, deepseek: noKey, openrouter: noKey },
  github_token: noKey,
};
const IMPORT = { found: false, error: null, secrets_moved: [], dropped: [], custom_db_paths: [], warnings: [] };

const row = (over: Json = {}): Json => ({
  uid: "t1",
  name: "Engage admin chat",
  created_by: "Ana Petrova",
  created_at: "2026-12-01T00:00:00Z",
  last_used_at: null,
  revoked_at: null,
  revoked_reason: null,
  ...over,
});

function fakeFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const url = new URL(String(input), "http://127.0.0.1:8765");
  const method = init?.method ?? "GET";
  const body = init?.body ? (JSON.parse(String(init.body)) as Json) : null;
  log.push({ method, path: url.pathname, body });
  const handler = handlers[`${method} ${url.pathname}`];
  if (!handler) return Promise.resolve(json({ error: `unhandled ${method} ${url.pathname}` }, 500));
  const out = handler(body);
  if (out instanceof Response) return Promise.resolve(out);
  return Promise.resolve(json(out));
}

const calls = (method: string, path: string) => log.filter((c) => c.method === method && c.path === path);
const BASE = "/api/projects/alpha/agent-endpoint";

beforeEach(() => {
  log.length = 0;
  tokens = [];
  endpoint = { enabled: false, files: false };
  handlers = {
    "GET /api/portal/state": () => prodState("owner"),
    "GET /api/projects": () => ({ projects: [project()] }),
    "GET /api/projects/alpha": () => project(),
    "GET /api/projects/alpha/config": () => ({ config: {}, secrets: SECRETS, import: IMPORT, read_only: false, can_test_keys: false }),
    "GET /api/portal/defaults": () => ({ config: {}, secrets: SECRETS, no_provider_key: false, read_only: false }),
    "GET /api/projects/alpha/search-index": () => ({ mode: "keyword", key: "not_needed", embedded: 0, failed: 0, total: 0, running: false, last_error: null, inherited: { mode: true, provider: true, model: true } }),
    "GET /api/projects/alpha/access": () => ({ restricted: false, org_default: "viewer", people: [], invitations: [] }),
    "GET /api/projects/alpha/connections": () => [],
    [`GET ${BASE}`]: () => ({
      ...endpoint,
      url: "https://acme.example.com/mcp/alpha/agent",
      max_tokens: 20,
      tokens,
    }),
    [`PATCH ${BASE}`]: (body) => {
      endpoint = { ...endpoint, ...(body as { enabled?: boolean; files?: boolean }) };
      return endpoint;
    },
  };
  vi.stubGlobal("fetch", vi.fn(fakeFetch));
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function mount(path = "/p/alpha/settings") {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  const router = createAppRouter({ queryClient, history: createMemoryHistory({ initialEntries: [path] }) });
  render(
    <ThemeProvider>
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    </ThemeProvider>,
  );
  return { router };
}

const section = () => screen.findByTestId("project-agent-endpoint");

describe("agent endpoint settings", () => {
  it("is hidden in local mode and for someone without project.configure", async () => {
    handlers["GET /api/portal/state"] = () => LOCAL_STATE;
    mount();
    await screen.findByTestId("config-form");
    expect(screen.queryByTestId("project-agent-endpoint")).toBeNull();
    cleanup();

    handlers["GET /api/portal/state"] = () => prodState("member");
    handlers["GET /api/projects/alpha"] = () => project(PROJECT_ACTIONS.filter((a) => a !== "project.configure"));
    mount();
    await screen.findByTestId("project-access").catch(() => undefined);
    await waitFor(() => expect(calls("GET", "/api/projects/alpha")).not.toHaveLength(0));
    expect(screen.queryByTestId("project-agent-endpoint")).toBeNull();
  });

  it("shows the URL and the empty-list sentence", async () => {
    mount();
    const s = await section();
    await waitFor(() => expect(s).toHaveTextContent("https://acme.example.com/mcp/alpha/agent"));
    expect(s).toHaveTextContent("No tokens yet.");
    expect(within(s).getByRole("link", { name: "How to connect a client" })).toBeInTheDocument();
  });

  it("each switch sends only its field, and file reading is off while the endpoint is off", async () => {
    const user = userEvent.setup();
    mount();
    const s = await section();
    await within(s).findAllByRole("switch");
    const files = within(s).getAllByRole("switch")[1];
    const on = within(s).getAllByRole("switch")[0];
    expect(files).toHaveAttribute("data-disabled");
    await user.click(on);
    await waitFor(() => expect(calls("PATCH", BASE)).toHaveLength(1));
    expect(calls("PATCH", BASE)[0].body).toEqual({ enabled: true });
    await waitFor(() => expect(within(s).getAllByRole("switch")[1]).not.toHaveAttribute("data-disabled"));
    await user.click(within(s).getAllByRole("switch")[1]);
    await waitFor(() => expect(calls("PATCH", BASE)).toHaveLength(2));
    expect(calls("PATCH", BASE)[1].body).toEqual({ files: true });
  });

  it("shows a new token once, and it is gone after closing and a refetch", async () => {
    handlers[`POST ${BASE}/tokens`] = (body) => {
      const created = row({ uid: "t2", name: body?.name as string });
      tokens = [created];
      return json({ ...created, token: "wga_secret123" }, 201);
    };
    const user = userEvent.setup();
    mount();
    const s = await section();
    await user.click(await within(s).findByRole("button", { name: "New token" }));
    const dialog = await screen.findByRole("dialog");
    await user.type(within(dialog).getByLabelText("Name"), "Engage");
    await user.click(within(dialog).getByRole("button", { name: "Create token" }));
    await waitFor(() => expect(dialog).toHaveTextContent("wga_secret123"));
    expect(dialog).toHaveTextContent("Copy it now. It is not shown again.");
    expect(calls("POST", `${BASE}/tokens`)[0].body).toEqual({ name: "Engage" });
    await user.click(within(dialog).getByRole("button", { name: "Done" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() => expect(s).toHaveTextContent("Engage"));
    expect(document.body).not.toHaveTextContent("wga_secret123");
    // Open it again: the form is back, the token is not.
    await user.click(within(s).getByRole("button", { name: "New token" }));
    const again = await screen.findByRole("dialog");
    expect(again).not.toHaveTextContent("wga_secret123");
    expect(within(again).getByLabelText("Name")).toBeInTheDocument();
  });

  it("revoke asks first, and revoked tokens list with their reason", async () => {
    tokens = [row(), row({ uid: "t9", name: "Old one", revoked_at: "2026-12-05T00:00:00Z", revoked_reason: "idle" })];
    handlers[`DELETE ${BASE}/tokens/t1`] = () => new Response(null, { status: 204 });
    const user = userEvent.setup();
    mount();
    const s = await section();
    await waitFor(() => expect(s).toHaveTextContent("Engage admin chat"));
    expect(s).toHaveTextContent("Ana Petrova");
    expect(within(s).getByTestId("revoked-agent-tokens")).toHaveTextContent("Unused for 90 days");
    await user.click(within(s).getByRole("button", { name: "Revoke" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("Revoke this token?");
    expect(calls("DELETE", `${BASE}/tokens/t1`)).toHaveLength(0);
    await user.click(within(dialog).getByRole("button", { name: "Revoke" }));
    await waitFor(() => expect(calls("DELETE", `${BASE}/tokens/t1`)).toHaveLength(1));
  });

  it("disables the controls in a suspended organization", async () => {
    handlers["GET /api/portal/state"] = () => prodState("owner", true);
    tokens = [row()];
    mount();
    const s = await section();
    await waitFor(() => expect(s).toHaveTextContent("Engage admin chat"));
    expect(within(s).getAllByRole("switch")[0]).toHaveAttribute("data-disabled");
    expect(within(s).getByRole("button", { name: "New token" })).toBeDisabled();
    expect(within(s).getByRole("button", { name: "Revoke" })).toBeDisabled();
    await act(async () => {});
  });
});
