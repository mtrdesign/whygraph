import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { RouterProvider, createMemoryHistory } from "@tanstack/react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PROJECT_ACTIONS } from "../lib/permissions";
import { formatPct, formatTokens, formatUsd } from "../lib/format";
import { whatLabel } from "../lib/usageLabels";
import { addDays, formatRange, formatResetsAt, formatResetsOn, matchPreset, monthRange, presetRange } from "../lib/usageRange";
import { AMOUNT_HINT, parseAmount } from "../components/usage/BudgetsTab";
import { parseRates } from "../components/usage/PricesTab";
import { validateUsageSearch } from "../pages/UsagePage";
import { createAppRouter } from "../router";
import { ThemeProvider } from "../theme";
import { useUi } from "../store";

// The chart card draws to a canvas; these tests cover the page, not ECharts.
vi.mock("echarts-for-react/esm/core", () => ({ default: () => <div data-testid="echart" /> }));
vi.mock("../components/charts/echarts", () => ({ default: {} }));

/** Choose `option` in a styled select (`ui/select`, CN-5): open it, click the option. */
async function pick(trigger: HTMLElement, option: string) {
  await userEvent.click(trigger);
  await userEvent.click(await screen.findByRole("option", { name: option }));
}

/** The option labels a styled select offers (opens it, reads them, closes it with Escape). */
async function optionsOf(trigger: HTMLElement): Promise<string[]> {
  await userEvent.click(trigger);
  const listbox = await screen.findByRole("listbox");
  const labels = within(listbox)
    .getAllByRole("option")
    .map((o) => o.textContent ?? "");
  await userEvent.keyboard("{Escape}");
  return labels;
}

// ---- pure helpers ------------------------------------------------------------------

describe("lib/format", () => {
  it("formats money: cents under $10, whole dollars above, <$0.01 for dust", () => {
    expect(formatUsd(0)).toBe("$0.00");
    expect(formatUsd(0.004)).toBe("<$0.01");
    expect(formatUsd(0.01)).toBe("$0.01");
    expect(formatUsd(3.267)).toBe("$3.27");
    expect(formatUsd(12.5)).toBe("$13");
    expect(formatUsd(1234.4)).toBe("$1,234");
    expect(formatUsd(null)).toBe("-");
    expect(formatUsd(undefined)).toBe("-");
  });

  it("compacts token counts and passes null through", () => {
    expect(formatTokens(999)).toBe("999");
    expect(formatTokens(12_345)).toBe("12.3k");
    expect(formatTokens(2_000)).toBe("2k");
    expect(formatTokens(1_234_567)).toBe("1.2M");
    expect(formatTokens(null)).toBe("-");
    expect(formatPct(80)).toBe("80%");
    expect(formatPct(12.5)).toBe("12.5%");
    expect(formatPct(null)).toBe("-");
  });
});

describe("lib/usageRange", () => {
  const now = new Date("2026-10-07T12:00:00Z");

  it("builds UTC months with an exclusive end", () => {
    expect(monthRange(0, now)).toEqual({ from: "2026-10-01", to: "2026-11-01" });
    expect(monthRange(-1, now)).toEqual({ from: "2026-09-01", to: "2026-10-01" });
    expect(monthRange(-10, now)).toEqual({ from: "2025-12-01", to: "2026-01-01" });
  });

  it("includes today in the last-N-days presets and recognises them", () => {
    expect(presetRange("7d", now)).toEqual({ from: "2026-10-01", to: "2026-10-08" });
    expect(matchPreset({}, now)).toBe("this_month");
    expect(matchPreset(presetRange("30d", now), now)).toBe("30d");
    expect(matchPreset({ from: "2026-01-01", to: "2026-02-15" }, now)).toBe("custom");
    expect(addDays("2026-02-28", 1)).toBe("2026-03-01");
  });

  it("says when a month resets, in the alerts' viewer-locale shape (CN-3)", () => {
    const utc = (o: Intl.DateTimeFormatOptions) =>
      new Intl.DateTimeFormat(undefined, { ...o, timeZone: "UTC" }).format(new Date("2026-11-01T00:00:00Z"));
    const shape = { day: "numeric", month: "short", year: "numeric", hour: "numeric", minute: "2-digit" } as const;
    expect(formatResetsAt("2026-11-01T00:00:00+00:00")).toBe(`${utc(shape)} UTC`);
    expect(formatResetsOn("2026-11-01T00:00:00Z")).toBe(utc({ day: "numeric", month: "short" }));
    expect(formatResetsAt("soon")).toBe("soon");
  });

  it("captions a range in the viewer's locale, never a forced en-GB (CN-3)", () => {
    const day = (d: string) =>
      new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" }).format(
        new Date(`${d}T00:00:00Z`),
      );
    expect(formatRange({ from: "2026-10-01", to: "2026-11-01" })).toBe(`${day("2026-10-01")} - ${day("2026-10-31")}`);
    expect(formatRange({ from: "2026-10-07", to: "2026-10-08" })).toBe(day("2026-10-07"));
  });

  it("validates the /usage address", () => {
    expect(
      validateUsageSearch({ tab: "calls", scan_run: "7", chat_session: "x", sort: "cost", from: "2026-1-1", junk: "1" }),
    ).toEqual({
      tab: "calls",
      from: undefined,
      to: undefined,
      project: undefined,
      member: undefined,
      task: undefined,
      source: undefined,
      model: undefined,
      scan_run: "7",
      chat_session: undefined,
      sort: "cost",
    });
    expect(validateUsageSearch({ tab: "nope" }).tab).toBeUndefined();
  });

  it("validates budget amounts and price rates before sending", () => {
    expect(parseAmount("abc")).toEqual({ error: AMOUNT_HINT });
    expect(parseAmount("0")).toEqual({ error: AMOUNT_HINT });
    expect(parseAmount("2000000")).toEqual({ error: AMOUNT_HINT });
    expect(parseAmount("$1,250.505")).toEqual({ amount: 1250.51 });
    const draft = { input_per_mtok: "3", output_per_mtok: "", cache_read_per_mtok: "", cache_write_per_mtok: "" };
    expect(parseRates(draft)).toMatchObject({ field: "output_per_mtok" });
    expect(parseRates({ ...draft, output_per_mtok: "15", cache_read_per_mtok: "20000" })).toMatchObject({
      field: "cache_read_per_mtok",
    });
    expect(parseRates({ ...draft, output_per_mtok: "15" })).toEqual({
      rates: { input_per_mtok: 3, output_per_mtok: 15, cache_read_per_mtok: null, cache_write_per_mtok: null },
    });
  });
});

// ---- a fake portal -------------------------------------------------------------------

const BASE = "http://whygraph.localhost:8765";

type Handler = (method: string, body: unknown, search: URLSearchParams) => Response;

interface Fake {
  state: Record<string, unknown>;
  calls: { path: string; method: string; body: unknown; search: string }[];
  routes: Record<string, Handler>;
}
let fake: Fake;

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

const gauge = (over: Record<string, unknown> = {}) => ({
  spent_usd: 12.5,
  budget_usd: 100,
  pct: 12.5,
  hard_stop: false,
  blocked: false,
  ...over,
});
const usageBlock = (me: unknown, org: unknown) => ({
  month: "2026-10",
  resets_at: "2026-11-01T00:00:00+00:00",
  me,
  org,
  projects_over: org ? [] : null,
});

const ada = { uid: "u1", display_name: "Ada", email: null, github_login: "ada", role: null, is_instance_admin: false };

function orgState(role: string, usage: unknown) {
  return {
    mode: "production",
    host_kind: "org",
    base_url: BASE,
    setup_complete: true,
    bootstrap_required: false,
    user: ada,
    org: { slug: "acme", name: "Acme", role },
    usage,
  };
}
const ownerState = () => orgState("owner", usageBlock(gauge(), gauge()));
const adminState = () => orgState("admin", usageBlock(gauge(), gauge()));
const memberState = () => orgState("member", usageBlock(gauge({ budget_usd: 50, pct: 25 }), null));
const readerState = () => orgState("reader", usageBlock(null, gauge()));
const localState = () => ({
  mode: "local",
  setup_complete: true,
  user: { uid: "u1", display_name: "Local", role: "owner" },
  port: 8765,
  shared_folders: [],
  usage: usageBlock(null, gauge()),
});

function project(slug: string) {
  return {
    slug,
    name: `Project ${slug}`,
    source: "local",
    root: `/r/${slug}`,
    remote_url: null,
    initialized: true,
    initialized_at: "2026-01-01T00:00:00Z",
    last_scan_at: "2026-01-01T00:00:00Z",
    created_at: "2026-01-01T00:00:00Z",
    root_status: "ok",
    running_scan: null,
    restricted: false,
    my_role: "admin",
    permissions: PROJECT_ACTIONS,
    stale: null,
    agents: [],
    missing_key: null,
    mcp_url: null,
    stats: null,
  };
}

const split = { interactive: { calls: 6, cost_usd: 4.5 }, scans: { calls: 4, cost_usd: 8 } };
const totals = (cost: number, calls = 10) => ({
  calls,
  input_tokens: 1000 * calls,
  output_tokens: 100 * calls,
  cache_read_tokens: null,
  cache_write_tokens: null,
  reasoning_tokens: null,
  cost_usd: cost,
  unpriced_calls: 0,
});
const row = (key: string | number | null, label: string, cost: number, extra: Record<string, unknown> = {}) => ({
  key,
  label,
  ...totals(cost),
  ...split,
  ...extra,
});
const GROUPS: Record<string, unknown[]> = {
  project: [row("alpha", "Project alpha", 10), row("gone", "gone", 2.5)],
  member: [
    row("u2", "Ben (@ben)", 9, { top_project: { slug: "alpha", name: "Project alpha", cost_usd: 9 } }),
    row(null, "System", 3, { top_project: null }),
    row(null, "Former Member", 0.5, { top_project: null }),
  ],
  model: [row("claude-sonnet-4-5", "claude-sonnet-4-5", 12.5)],
  machine: [row(5, "ben-laptop", 2), row(null, "Portal", 10.5)],
  task: [row("chat", "chat", 4), row("analyze", "analyze", 8.5)],
};
function report(search: URLSearchParams) {
  const group = search.get("group");
  return {
    range: { from: "2026-10-01", to: "2026-11-01" },
    totals: { ...totals(12.5), unpriced_calls: 2 },
    split,
    series: [
      { day: "2026-10-01", calls: 3, cost_usd: 1.2, input_tokens: 10, output_tokens: 5 },
      { day: "2026-10-02", calls: 7, cost_usd: 11.3, input_tokens: 20, output_tokens: 9 },
    ],
    groups: group ? (GROUPS[group] ?? []) : [],
  };
}
const call = (id: number, over: Record<string, unknown> = {}) => ({
  id,
  created_at: "2026-10-02T10:00:00+00:00",
  project_slug: "alpha",
  project_name: "Project alpha",
  actor_label: "Ada (@ada)",
  user_uid: "u1",
  source: "chat",
  task: "chat",
  provider: "anthropic",
  model_requested: "claude-sonnet-4-5",
  model_served: "claude-sonnet-4-5",
  key_scope: "org",
  input_tokens: 1200,
  output_tokens: 300,
  cache_read_tokens: null,
  cache_write_tokens: null,
  reasoning_tokens: null,
  cost_usd: 0.0123,
  cost_source: "estimated",
  price_version: "bundled:2026-09-25",
  scan_run_id: null,
  chat_session_id: null,
  client_name: null,
  subject: null,
  ...over,
});

const MEMBERS = [
  { uid: "u1", display_name: "Ada", github_login: "ada", avatar_url: null, role: "admin", joined_at: "2026-01-01", disabled: false },
  { uid: "u2", display_name: "Ben", github_login: "ben", avatar_url: null, role: "member", joined_at: "2026-01-01", disabled: false },
  { uid: "u3", display_name: "Olga", github_login: "olga", avatar_url: null, role: "owner", joined_at: "2026-01-01", disabled: false },
  { uid: "u4", display_name: "Cleo", github_login: "cleo", avatar_url: null, role: "member", joined_at: "2026-01-01", disabled: false },
  { uid: "u5", display_name: "Zed", github_login: "zed", avatar_url: null, role: "owner", joined_at: "2026-01-01", disabled: false },
];
const budget = (monthly: number, spent: number | null, hard = false) => ({
  monthly_usd: monthly,
  hard_stop: hard,
  spent_usd: spent,
  pct: spent === null ? null : Math.round((spent * 1000) / monthly) / 10,
});
const BUDGETS = {
  month: "2026-10",
  resets_at: "2026-11-01T00:00:00+00:00",
  org: budget(100, 80, true),
  member_default: budget(30, null),
  members: [
    { ...budget(20, 5), uid: "u1", label: "Ada (@ada)" },
    { ...budget(25, 9), uid: "u2", label: "Ben (@ben)" },
    { ...budget(40, 1), uid: "u3", label: "Olga (@olga)" },
  ],
  projects: [{ ...budget(40, 10), slug: "alpha", name: "Project alpha" }],
  alerts: [{ scope: "org", label: "Acme", threshold: 75, crossed_at: "2026-10-05T10:00:00+00:00", spent_usd: 76 }],
  unpriced_calls: 3,
};
const PRICES = {
  as_of: "2026-09-25",
  rows: [
    {
      provider: "anthropic",
      model: "claude-sonnet-4-5",
      input_per_mtok: 3,
      output_per_mtok: 15,
      cache_read_per_mtok: 0.3,
      cache_write_per_mtok: 3.75,
      origin: "bundled",
      updated_at: null,
    },
    {
      provider: "openrouter",
      model: "deepseek/deepseek-chat",
      input_per_mtok: 0.5,
      output_per_mtok: 1,
      cache_read_per_mtok: null,
      cache_write_per_mtok: null,
      origin: "override",
      updated_at: "2026-10-01T09:00:00+00:00",
    },
  ],
};

function fakeFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const url = new URL(String(input), "http://127.0.0.1:8765");
  const path = url.pathname;
  const method = init?.method ?? "GET";
  let body: unknown = undefined;
  try {
    body = init?.body ? JSON.parse(String(init.body)) : undefined;
  } catch {
    body = init?.body;
  }
  fake.calls.push({ path, method, body, search: url.search });
  const route = fake.routes[`${method} ${path}`] ?? fake.routes[path];
  if (route) return Promise.resolve(route(method, body, url.searchParams));
  if (path === "/api/portal/state") return Promise.resolve(json(fake.state));
  if (path === "/api/projects") return Promise.resolve(json({ projects: [project("alpha")] }));
  if (path === "/api/org/members") return Promise.resolve(json(MEMBERS));
  if (path === "/api/usage" || path === "/api/usage/me") return Promise.resolve(json(report(url.searchParams)));
  if (path === "/api/usage/calls" || path === "/api/usage/me/calls") {
    return Promise.resolve(json({ items: [call(1)], next: null }));
  }
  if (path === "/api/budgets") return Promise.resolve(json(BUDGETS));
  if (path === "/api/prices" && method === "GET") return Promise.resolve(json(PRICES));
  return Promise.resolve(json({ error: `unhandled ${method} ${path}` }, 500));
}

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
  return { router };
}
const here = (router: ReturnType<typeof mount>["router"]) =>
  router.state.location.pathname + router.state.location.searchStr;
// A breakdown stacks below `sm`, so its wrapper holds the table and the stacked list: query the table.
const breakdownTable = async (testId: string) => within(await screen.findByTestId(testId)).getByRole("table");
const tabNames = async () => (await screen.findAllByRole("tab")).map((t) => t.textContent);

beforeEach(() => {
  fake = { state: ownerState(), calls: [], routes: {} };
  useUi.setState({ paletteOpen: false, navOpen: false });
  vi.stubGlobal(
    "matchMedia",
    vi.fn(() => ({ matches: false, addEventListener() {}, removeEventListener() {} })),
  );
  vi.stubGlobal("fetch", vi.fn(fakeFetch));
  // jsdom has no object URLs; the CSV download needs them.
  URL.createObjectURL = vi.fn(() => "blob:x");
  URL.revokeObjectURL = vi.fn();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

// ---- the page by role and mode -------------------------------------------------------

describe("Usage page tabs by role and mode", () => {
  it("local mode: no Members or Machines tab, and a sidebar item", async () => {
    fake.state = localState();
    mount("/usage");
    expect(await tabNames()).toEqual(["Overview", "Projects", "Models", "Calls", "Budgets", "Prices"]);
    const nav = screen.getByRole("navigation", { name: "Main" });
    expect(within(nav).getByRole("link", { name: "Usage & cost" })).toHaveAttribute("href", "/usage");
    expect(await screen.findByTestId("tile-this-month")).toHaveTextContent("$13");
    expect(screen.getByTestId("estimated-note")).toBeInTheDocument();
    expect(screen.getByTestId("unpriced-note")).toHaveTextContent("2 calls had no price");
    expect(screen.getByTestId("usage-split")).toHaveTextContent("Interactive $4.50");
    // The chart card is lazy; it still arrives.
    expect(await screen.findByTestId("echart")).toBeInTheDocument();
  });

  it("production owners and admins get every tab", async () => {
    fake.state = adminState();
    mount("/usage");
    expect(await tabNames()).toEqual([
      "Overview",
      "Projects",
      "Members",
      "Models",
      "Machines",
      "Calls",
      "Budgets",
      "Prices",
    ]);
    expect(screen.getByRole("link", { name: "My usage" })).toHaveAttribute("href", "/usage/me");
  });

  it("switches tabs through the address", async () => {
    const { router } = mount("/usage");
    await userEvent.click(await screen.findByRole("tab", { name: "Models" }));
    await waitFor(() => expect(here(router)).toBe("/usage?tab=models"));
    expect(await screen.findByTestId("breakdown-model")).toHaveTextContent("claude-sonnet-4-5");
    expect(fake.calls.some((c) => c.path === "/api/usage" && c.search.includes("group=model"))).toBe(true);
  });

  it("sends a production member to their own usage", async () => {
    fake.state = memberState();
    const { router } = mount("/usage");
    expect(await screen.findByTestId("member-usage-page")).toBeInTheDocument();
    expect(here(router)).toBe("/usage/me");
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("My usage");
    const nav = screen.getByRole("navigation", { name: "Main" });
    expect(within(nav).getByRole("link", { name: "Usage & cost" })).toHaveAttribute("href", "/usage/me");
    expect(await screen.findByTestId("my-budget")).toHaveTextContent("$13 of $50 (25%)");
    await waitFor(() => expect(fake.calls.some((c) => c.path === "/api/usage/me")).toBe(true));
    expect(fake.calls.some((c) => c.path === "/api/usage")).toBe(false);
    expect(fake.calls.some((c) => c.path === "/api/usage/me/calls" && c.search.includes("sort=cost"))).toBe(true);
  });

  it("refuses a member the drill-downs of others", async () => {
    fake.state = memberState();
    mount("/usage/members/u2");
    expect(await screen.findByText("Page not found")).toBeInTheDocument();
  });

  it("is not found without usage, and /usage/me is production only", async () => {
    fake.state = { ...localState(), usage: null };
    mount("/usage");
    expect(await screen.findByText("Page not found")).toBeInTheDocument();
    const nav = screen.getByRole("navigation", { name: "Main" });
    expect(within(nav).queryByRole("link", { name: "Usage & cost" })).toBeNull();
  });

  it("local mode has no My usage page", async () => {
    fake.state = localState();
    mount("/usage/me");
    expect(await screen.findByText("Only on a team portal")).toBeInTheDocument();
  });
});

describe("breakdowns, drill-down and calls", () => {
  it("links a member to the drill-down, System to its calls, and leaves a deleted member as text", async () => {
    mount("/usage?tab=members");
    const table = await breakdownTable("breakdown-member");
    expect(within(table).getByRole("link", { name: "Ben (@ben)" })).toHaveAttribute("href", "/usage/members/u2");
    expect(within(table).getByRole("link", { name: "System" })).toHaveAttribute(
      "href",
      "/usage?tab=calls&member=system",
    );
    expect(within(table).queryByRole("link", { name: "Former Member" })).toBeNull();
    expect(table).toHaveTextContent("Project alpha ($9.00)");
  });

  it("links a project row to a filtered Calls view and exports the group as CSV", async () => {
    fake.routes["/api/usage.csv"] = () =>
      new Response("key,label\n", {
        headers: {
          "content-type": "text/csv",
          "content-disposition": 'attachment; filename="whygraph-usage-acme-project.csv"',
          "x-whygraph-truncated": "1",
        },
      });
    mount("/usage?tab=projects&from=2026-09-01&to=2026-10-01");
    const table = await breakdownTable("breakdown-project");
    expect(within(table).getByRole("link", { name: "Project alpha" })).toHaveAttribute(
      "href",
      "/usage?tab=calls&from=2026-09-01&to=2026-10-01&project=alpha",
    );
    await userEvent.click(screen.getByTestId("csv-project"));
    expect(await screen.findByTestId("csv-project-truncated")).toHaveTextContent("50,000 rows");
    const csv = fake.calls.find((c) => c.path === "/api/usage.csv");
    expect(csv?.search).toContain("group=project");
    expect(csv?.search).toContain("from=2026-09-01");
  });

  it("machines have no Calls link (no machine filter)", async () => {
    mount("/usage?tab=machines");
    const table = await screen.findByTestId("breakdown-machine");
    expect(table).toHaveTextContent("ben-laptop");
    expect(within(table).queryAllByRole("link")).toHaveLength(0);
  });

  it("filters calls, links a scan run, and links a chat session only for the viewer's own row", async () => {
    fake.routes["/api/usage/calls"] = () =>
      json({
        items: [
          call(1, { chat_session_id: 4 }),
          call(2, { user_uid: "u2", actor_label: "Ben (@ben)", chat_session_id: 9 }),
          call(3, { source: "scan", task: "analyze", scan_run_id: 12, subject: "abc123", cost_source: "unpriced", cost_usd: null }),
          call(4, { source: "scan", task: "embed", subject: "search-index", user_uid: null, actor_label: "System" }),
        ],
        next: "cursor-2",
      });
    const { router } = mount("/usage?tab=calls&project=alpha");
    // Each cell is in the table and in the stacked list; the table's comes first.
    expect((await screen.findAllByTestId("call-chat-1"))[0]).toHaveAttribute("href", "/p/alpha/chat/4");
    expect(screen.getAllByTestId("call-chat-2")[0].tagName).toBe("SPAN");
    expect(screen.getAllByTestId("call-chat-2")[0]).toHaveTextContent("Chat (another member)");
    const scanRow = screen.getByTestId("call-3");
    expect(within(scanRow).getByRole("link", { name: "Scan" })).toHaveAttribute("href", "/p/alpha/scans/12");
    expect(scanRow).not.toHaveTextContent("#12");
    expect(scanRow).toHaveTextContent("unpriced");
    // "What" reads as a label, not the ledger key.
    expect(scanRow).toHaveTextContent("Describe");
    // An index update's row names the task in words too ("embed" is the ledger key).
    expect(screen.getByTestId("call-4")).toHaveTextContent("Search embeddings");
    expect(whatLabel("embed")).toBe("Search embeddings");
    expect(fake.calls.some((c) => c.path === "/api/usage/calls" && c.search.includes("project=alpha"))).toBe(true);

    // Every filter applies as it changes: there is no Filter button (CN-2).
    const filters = screen.getByTestId("calls-filters");
    expect(within(filters).queryByRole("button", { name: "Filter" })).toBeNull();
    await pick(within(filters).getByLabelText("Sort"), "Costliest first");
    await waitFor(() => expect(here(router)).toContain("sort=cost"));
    await pick(within(filters).getByLabelText("Task"), "Descriptions");
    await waitFor(() => expect(here(router)).toBe("/usage?tab=calls&project=alpha&sort=cost&task=analyze"));
    await waitFor(() =>
      expect(
        fake.calls.some((c) => c.path === "/api/usage/calls" && c.search.includes("sort=cost") && c.search.includes("task=analyze")),
      ).toBe(true),
    );

    await userEvent.click(await screen.findByRole("button", { name: "Load more" }));
    await waitFor(() => expect(fake.calls.some((c) => c.search.includes("before=cursor-2"))).toBe(true));
  });

  it("shows the provider-cost footnote only when a row is starred (BUG-24)", async () => {
    fake.routes["/api/usage/calls"] = () => json({ items: [call(1)], next: null });
    mount("/usage?tab=calls");
    await screen.findByTestId("call-1");
    expect(screen.queryByText("* cost reported by the provider.")).toBeNull();
    cleanup();
    fake.routes["/api/usage/calls"] = () => json({ items: [call(1), call(2, { cost_source: "provider" })], next: null });
    mount("/usage?tab=calls");
    expect(await screen.findByTestId("call-2")).toHaveTextContent("*");
    expect(screen.getByText("* cost reported by the provider.")).toBeInTheDocument();
  });

  it("shows one member's drill-down to an org admin", async () => {
    fake.state = adminState();
    mount("/usage/members/u2");
    const heading = await screen.findByRole("heading", { level: 1 });
    await waitFor(() => expect(heading).toHaveTextContent("Ben"));
    expect(screen.getByRole("link", { name: "All their calls" })).toHaveAttribute(
      "href",
      "/usage?tab=calls&member=u2",
    );
    // The header crumb names the member.
    const header = screen.getByRole("banner");
    expect(await within(header).findByText("Ben")).toBeInTheDocument();
    expect(within(header).getByRole("link", { name: "Usage & cost" })).toHaveAttribute("href", "/usage");
    await waitFor(() =>
      expect(fake.calls.some((c) => c.path === "/api/usage" && c.search.includes("member=u2") && c.search.includes("group=task"))).toBe(true),
    );
    expect(fake.calls.some((c) => c.path === "/api/usage/calls" && c.search.includes("member=u2") && c.search.includes("sort=cost"))).toBe(true);
    expect(await screen.findByTestId("breakdown-task")).toHaveTextContent("Chat");
  });
});

// ---- budgets -------------------------------------------------------------------------

describe("budget editor", () => {
  it("makes an admin's own row and owners' rows read-only, and keeps them out of the picker", async () => {
    fake.state = adminState();
    mount("/usage?tab=budgets");
    const own = await screen.findByTestId("budget-member-u1");
    expect(within(own).queryByRole("textbox")).toBeNull();
    expect(own).toHaveTextContent("Only an owner can change your own budget.");
    const owner = screen.getByTestId("budget-member-u3");
    expect(within(owner).queryByRole("textbox")).toBeNull();
    expect(owner).toHaveTextContent("Only an owner can change an owner's budget.");
    expect(within(screen.getByTestId("budget-member-u2")).getByRole("textbox")).toHaveValue("25");
    const picker = within(screen.getByTestId("add-member-budget")).getByLabelText("Member");
    expect(picker).toHaveTextContent("Choose…");
    expect(await optionsOf(picker)).toEqual(["Cleo (@cleo)"]);
    expect(screen.getByTestId("unpriced-note")).toHaveTextContent("3 calls had no price and are not counted toward budgets");
    expect(screen.getByTestId("budget-alerts")).toHaveTextContent("75%");
    expect(screen.getByTestId("budget-org-spent")).toHaveTextContent("$80 of $100 (80%)");
  });

  it("lets an owner edit every member row", async () => {
    mount("/usage?tab=budgets");
    expect(within(await screen.findByTestId("budget-member-u3")).getByRole("textbox")).toBeInTheDocument();
    const picker = within(screen.getByTestId("add-member-budget")).getByLabelText("Member");
    expect(await optionsOf(picker)).toEqual(["Cleo (@cleo)", "Zed (@zed)"]);
  });

  it("validates the amount before sending", async () => {
    mount("/usage?tab=budgets");
    const org = await screen.findByTestId("budget-org");
    const input = within(org).getByRole("textbox");
    await userEvent.clear(input);
    await userEvent.type(input, "abc");
    await userEvent.click(within(org).getByRole("button", { name: "Save" }));
    expect(await within(org).findByRole("alert")).toHaveTextContent(AMOUNT_HINT);
    expect(fake.calls.some((c) => c.method === "PUT")).toBe(false);
  });

  it("shows budget_above_org and budget_below_children inline", async () => {
    fake.routes["PUT /api/projects/alpha/budget"] = () =>
      json({ error: "too high", code: "budget_above_org", org_monthly_usd: 100 }, 422);
    fake.routes["PUT /api/budgets/org"] = () =>
      json(
        {
          error: "too low",
          code: "budget_below_children",
          children: [{ scope: "project", monthly_usd: 40, slug: "alpha", name: "Project alpha" }],
        },
        409,
      );
    mount("/usage?tab=budgets");
    const projectRow = await screen.findByTestId("budget-project-alpha");
    const amount = within(projectRow).getByRole("textbox");
    await userEvent.clear(amount);
    await userEvent.type(amount, "150");
    await userEvent.click(within(projectRow).getByRole("button", { name: "Save" }));
    expect(await within(projectRow).findByRole("alert")).toHaveTextContent(
      "at or below the organization's budget ($100)",
    );
    expect(fake.calls.find((c) => c.method === "PUT")?.body).toEqual({ monthly_usd: 150, hard_stop: false });

    const org = screen.getByTestId("budget-org");
    const orgAmount = within(org).getByRole("textbox");
    await userEvent.clear(orgAmount);
    await userEvent.type(orgAmount, "10");
    await userEvent.click(within(org).getByRole("button", { name: "Save" }));
    expect(await within(org).findByRole("alert")).toHaveTextContent("Project alpha ($40)");
  });

  it("saves a hard stop and refreshes the banners' state", async () => {
    fake.routes["PUT /api/budgets/members/u2"] = (_m, body) => json({ ...(body as object), spent_usd: 9, pct: 36 });
    mount("/usage?tab=budgets");
    const ben = await screen.findByTestId("budget-member-u2");
    await userEvent.click(within(ben).getByRole("switch"));
    await userEvent.click(within(ben).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(fake.calls.find((c) => c.method === "PUT" && c.path === "/api/budgets/members/u2")?.body).toEqual({
        monthly_usd: 25,
        hard_stop: true,
      }),
    );
    // The state (banners) and the budgets are fetched again.
    await waitFor(() => expect(fake.calls.filter((c) => c.path === "/api/budgets").length).toBeGreaterThan(1));
    expect(fake.calls.filter((c) => c.path === "/api/portal/state").length).toBeGreaterThan(1);
  });

  it("is read-only for a reader", async () => {
    fake.state = readerState();
    mount("/usage?tab=budgets");
    const tab = await screen.findByTestId("budgets-tab");
    await within(tab).findByTestId("budget-org");
    expect(within(tab).queryAllByRole("textbox")).toHaveLength(0);
    expect(within(tab).queryByRole("button", { name: /Save|Remove|Add budget/ })).toBeNull();
    expect(tab).toHaveTextContent("Owners and org admins change budgets.");
  });

  it("has no member budgets in local mode", async () => {
    fake.state = localState();
    mount("/usage?tab=budgets");
    expect(await screen.findByTestId("budget-projects")).toBeInTheDocument();
    expect(screen.queryByTestId("budget-members")).toBeNull();
    expect(within(screen.getByTestId("budget-org")).getByRole("textbox")).toBeInTheDocument();
  });
});

// ---- prices --------------------------------------------------------------------------

describe("prices", () => {
  it("overrides a bundled row and reverts an override", async () => {
    fake.routes["PUT /api/prices"] = (_m, body) => json({ ...(body as object), origin: "override", updated_at: "now" });
    fake.routes["DELETE /api/prices"] = () => new Response(null, { status: 204 });
    mount("/usage?tab=prices");
    expect(await screen.findByTestId("prices-as-of")).toHaveTextContent("2026-09-25");
    const bundled = screen.getByTestId("price-anthropic-claude-sonnet-4-5");
    expect(bundled).toHaveTextContent("bundled");
    // R6: the provider reads as its name, like the Add form.
    expect(bundled).toHaveTextContent("Anthropic");
    expect(within(bundled).queryByRole("button", { name: "Revert" })).toBeNull();
    await userEvent.click(within(bundled).getByRole("button", { name: "Override" }));
    const form = await screen.findByTestId("price-form-anthropic-claude-sonnet-4-5");
    const input = within(form).getByLabelText("Input");
    expect(input).toHaveValue("3");
    await userEvent.clear(input);
    await userEvent.type(input, "2.5");
    await userEvent.click(within(form).getByRole("button", { name: "Save override" }));
    await waitFor(() =>
      expect(fake.calls.find((c) => c.method === "PUT" && c.path === "/api/prices")?.body).toEqual({
        provider: "anthropic",
        model: "claude-sonnet-4-5",
        input_per_mtok: 2.5,
        output_per_mtok: 15,
        cache_read_per_mtok: 0.3,
        cache_write_per_mtok: 3.75,
      }),
    );

    const override = screen.getByTestId("price-openrouter-deepseek/deepseek-chat");
    expect(override).toHaveTextContent("override");
    await userEvent.click(within(override).getByRole("button", { name: "Revert" }));
    await waitFor(() => {
      const del = fake.calls.find((c) => c.method === "DELETE" && c.path === "/api/prices");
      expect(new URLSearchParams(del?.search).get("model")).toBe("deepseek/deepseek-chat");
      expect(new URLSearchParams(del?.search).get("provider")).toBe("openrouter");
    });
  });

  it("shows invalid_price inline", async () => {
    fake.routes["PUT /api/prices"] = () =>
      json({ error: "bad", code: "invalid_price", field: "output_per_mtok" }, 422);
    mount("/usage?tab=prices");
    const add = await screen.findByTestId("add-price");
    await userEvent.type(within(add).getByLabelText("Model"), "deepseek-chat");
    await userEvent.type(within(add).getByLabelText("Input"), "1");
    await userEvent.type(within(add).getByLabelText("Output"), "2");
    await userEvent.click(within(add).getByRole("button", { name: "Add price" }));
    expect(await within(add).findByRole("alert")).toHaveTextContent("The output price must be a price per million tokens");
  });

  it("is read-only for a reader", async () => {
    fake.state = readerState();
    mount("/usage?tab=prices");
    expect(await screen.findByTestId("price-table")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Override" })).toBeNull();
    expect(screen.queryByTestId("add-price")).toBeNull();
  });
});

// ---- M2f-3 S21a: usage on every width and in local mode --------------------------------

describe("Usage tabs, filters and copy (S21a)", () => {
  it("offers the eight tabs as a select on a phone and as a scrollable strip above it (PH-6)", async () => {
    fake.state = adminState();
    const { router } = mount("/usage");
    const select = await screen.findByRole("combobox", { name: "Usage view" });
    expect(within(select).getAllByRole("option").map((o) => o.textContent)).toEqual([
      "Overview",
      "Projects",
      "Members",
      "Models",
      "Machines",
      "Calls",
      "Budgets",
      "Prices",
    ]);
    expect(screen.getAllByRole("tablist")[0]).toHaveAttribute("data-variant", "scrollable");
    await userEvent.selectOptions(select, "budgets");
    await waitFor(() => expect(here(router)).toBe("/usage?tab=budgets"));
  });

  it("names the filter chips by what they filter to, never by an id (USE-5)", async () => {
    fake.routes["/api/projects/alpha/scans/12"] = () =>
      json({
        id: 12,
        status: "ok",
        trigger: "manual",
        kind: "scan",
        analyze: true,
        queued_at: "2026-10-09T14:02:00Z",
        started_at: "2026-10-09T14:02:00Z",
        summary: null,
      });
    fake.routes["/api/projects/alpha/chat/sessions"] = () =>
      json([
        { id: 4, title: "Why is the cache keyed this way", provider: "openai", model: "gpt", created_at: "2026-10-01T00:00:00Z", updated_at: "2026-10-01T00:00:00Z" },
      ]);
    fake.routes["/api/usage/calls"] = () =>
      json({ items: [call(1, { chat_session_id: 4 }), call(3, { source: "scan", task: "analyze", scan_run_id: 12 })], next: null });
    mount("/usage?tab=calls&project=alpha&scan_run=12&chat_session=4");
    expect(await screen.findByRole("button", { name: /^This scan: Full rescan/ })).toBeInTheDocument();
    expect(await screen.findByRole("button", { name: "This chat: Why is the cache keyed this way ×" })).toBeInTheDocument();
    expect(screen.queryByText(/#12|#4/)).toBeNull();
  });

  it("calls another member's chat 'Chat (another member)'", async () => {
    fake.routes["/api/usage/calls"] = () =>
      json({ items: [call(2, { user_uid: "u2", actor_label: "Ben (@ben)", chat_session_id: 9 })], next: null });
    mount("/usage?tab=calls&project=alpha&chat_session=9");
    expect(await screen.findByRole("button", { name: "Chat (another member) ×" })).toBeInTheDocument();
  });

  it("filters by the Model text after typing stops, with an example placeholder (CN-2)", async () => {
    const { router } = mount("/usage?tab=calls");
    const model = await screen.findByLabelText("Model");
    expect(model).toHaveAttribute("placeholder", expect.stringMatching(/^e\.g\. /));
    await userEvent.type(model, "gpt-5");
    await waitFor(() => expect(here(router)).toBe("/usage?tab=calls&model=gpt-5"));
  });

  it("Clear filters empties every Calls filter, the chips and the sort, and keeps the tab and the range", async () => {
    const { router } = mount("/usage?tab=calls&from=2026-10-01&to=2026-11-01&project=alpha&task=chat&model=gpt&sort=cost&chat_session=4");
    const filters = await screen.findByTestId("calls-filters");
    expect(within(filters).getByLabelText("Model")).toHaveValue("gpt");
    await userEvent.click(within(filters).getByRole("button", { name: "Clear filters" }));
    await waitFor(() => expect(here(router)).toBe("/usage?tab=calls&from=2026-10-01&to=2026-11-01"));
    expect(within(filters).getByLabelText("Model")).toHaveValue("");
    expect(within(filters).queryByRole("button", { name: "Clear filters" })).toBeNull();
  });

  it("Clear filters also drops Model text that was typed but not applied yet", async () => {
    const { router } = mount("/usage?tab=calls&task=chat");
    const filters = await screen.findByTestId("calls-filters");
    await userEvent.type(within(filters).getByLabelText("Model"), "gp");
    await userEvent.click(within(filters).getByRole("button", { name: "Clear filters" }));
    expect(within(filters).getByLabelText("Model")).toHaveValue("");
    await new Promise((r) => setTimeout(r, 600));
    expect(here(router)).toBe("/usage?tab=calls");
  });

  it("local mode: no 'because of whom', no Who column, 'Portal budget' (MODE-5)", async () => {
    fake.state = localState();
    mount("/usage");
    const tile = await screen.findByTestId("tile-budget");
    expect(tile).toHaveTextContent("Portal budget");
    expect(document.body).not.toHaveTextContent("because of whom");
    expect(screen.getByText(/What this portal's LLM keys are spending/)).toBeInTheDocument();
    cleanup();
    mount("/usage?tab=calls");
    const row = await screen.findByTestId("call-1");
    const table = within(row.closest("table") as HTMLElement);
    expect(table.queryByRole("columnheader", { name: "Who" })).toBeNull();
    cleanup();
    mount("/usage?tab=budgets");
    const org = await screen.findByTestId("budget-org");
    expect(org).toHaveTextContent("Portal budget");
    expect(document.body).not.toHaveTextContent("owners included");
  });

  it("production keeps the organization wording and the Who column", async () => {
    mount("/usage?tab=calls");
    const row = await screen.findByTestId("call-1");
    expect(within(row.closest("table") as HTMLElement).getByRole("columnheader", { name: "Who" })).toBeInTheDocument();
    cleanup();
    mount("/usage");
    expect(await screen.findByTestId("tile-budget")).toHaveTextContent("Organization budget");
  });

  it("links 'None - set one' to the Budgets tab when there is no budget", async () => {
    fake.state = orgState("owner", usageBlock(null, gauge({ budget_usd: null, pct: null })));
    mount("/usage");
    const link = await screen.findByRole("link", { name: "None - set one" });
    expect(link).toHaveAttribute("href", "/usage?tab=budgets");
  });

  it("draws no chart for a month with nothing in it (ER-9)", async () => {
    fake.routes["/api/usage"] = (_m, _b, search) => {
      const r = report(search);
      return json({
        ...r,
        series: r.series.map((d) => ({ ...d, calls: 0, cost_usd: 0 })),
      });
    };
    mount("/usage");
    expect(await screen.findByTestId("usage-no-spend")).toHaveTextContent("No LLM usage this month yet");
    expect(screen.queryByTestId("usage-daily-chart")).toBeNull();
  });

  it("hides the CSV button on an empty breakdown (ER-9)", async () => {
    fake.routes["/api/usage"] = (_m, _b, search) => json({ ...report(search), groups: [] });
    mount("/usage?tab=machines");
    await screen.findByText("No LLM calls in this range.");
    expect(screen.queryByTestId("csv-machine")).toBeNull();
  });

  it("renders a 403 as the No access state, not an error line (ER-8)", async () => {
    fake.routes["/api/budgets"] = () => json({ error: "no", code: "forbidden" }, 403);
    mount("/usage?tab=budgets");
    expect(await screen.findByText("No access")).toBeInTheDocument();
  });

  it("shows a price with the money format and a bundled or override pill", async () => {
    mount("/usage?tab=prices");
    const bundled = await screen.findByTestId("price-anthropic-claude-sonnet-4-5");
    expect(bundled).toHaveTextContent("$3.00");
    expect(bundled).toHaveTextContent("$0.30");
    expect(within(bundled).getByText("bundled")).toBeInTheDocument();
    expect(screen.getByTestId("price-openrouter-deepseek/deepseek-chat")).toHaveTextContent("$0.50");
  });
});

// ---- S25 fix pass: budget states, soft bars, styled selects, shaped skeletons, local copy -----

describe("Usage S25 fixes", () => {
  const spent = (over: Record<string, unknown>) => ({
    ...BUDGETS,
    projects: [
      { ...budget(0.01, 0.24, true), slug: "alpha", name: "Project alpha" },
      { ...budget(10, 12, false), slug: "beta", name: "Project beta" },
      { ...budget(40, 10, true), slug: "gamma", name: "Project gamma" },
    ],
    ...over,
  });

  it("pills a spent budget: Stopped with a hard stop, Budget reached without one, nothing below 100% (CO-1)", async () => {
    fake.routes["/api/budgets"] = () => json(spent({}));
    mount("/usage?tab=budgets");
    const stopped = within(await screen.findByTestId("budget-project-alpha")).getByTestId("budget-stopped");
    expect(stopped).toHaveTextContent("Stopped");
    expect(stopped).toHaveAttribute("title", "Monthly budget reached");
    expect(stopped).toHaveAttribute("data-tone", "warn");
    const reached = within(screen.getByTestId("budget-project-beta")).getByTestId("budget-reached");
    expect(reached).toHaveTextContent("Budget reached");
    expect(reached).toHaveAttribute("data-tone", "warn");
    expect(within(screen.getByTestId("budget-project-gamma")).queryByTestId("budget-stopped")).toBeNull();
    expect(within(screen.getByTestId("budget-project-gamma")).queryByTestId("budget-reached")).toBeNull();
  });

  it("lists budgets as rows inside their card, never a panel inside a card (CN-5)", async () => {
    mount("/usage?tab=budgets");
    const row = await screen.findByTestId("budget-org");
    expect(row.className).not.toMatch(/bg-muted|rounded-lg|border /);
    expect(row.parentElement?.className).toContain("divide-y");
  });

  it("draws spend in soft tones: indigo, a softened warning from 75%, a softened destructive from 100% (CO-5)", async () => {
    fake.routes["/api/budgets"] = () => json(spent({}));
    mount("/usage?tab=budgets");
    const bar = (testId: string) => within(screen.getByTestId(testId)).getByRole("progressbar");
    await screen.findByTestId("budget-project-alpha");
    // gamma 25%, the org 80%, alpha 2,400%.
    expect(bar("budget-project-gamma")).toHaveAttribute("data-level", "ok");
    expect(bar("budget-project-gamma").className).toContain("bg-track");
    expect((bar("budget-project-gamma").firstChild as HTMLElement).className).toContain("bg-primary");
    expect(bar("budget-org")).toHaveAttribute("data-level", "high");
    expect((bar("budget-org").firstChild as HTMLElement).className).toContain("bg-warning/70");
    expect(bar("budget-project-alpha")).toHaveAttribute("data-level", "over");
    expect((bar("budget-project-alpha").firstChild as HTMLElement).className).toContain("bg-destructive/70");
    for (const el of screen.getAllByRole("progressbar")) {
      expect((el.firstChild as HTMLElement).className).not.toMatch(/\bbg-warning(?!\/)\b|\bbg-destructive(?!\/)\b/);
    }
  });

  it("uses the styled select for the range, the Calls filters and the budget picker (CN-5)", async () => {
    mount("/usage?tab=projects");
    const range = await screen.findByRole("combobox", { name: "Range" });
    expect(range.tagName).toBe("BUTTON");
    expect(range).toHaveTextContent("This month");
    cleanup();
    mount("/usage?tab=budgets");
    const picker = within(await screen.findByTestId("add-member-budget")).getByRole("combobox", { name: "Member" });
    expect(picker.tagName).toBe("BUTTON");
    expect(document.querySelector("[data-testid=usage-page] select:not(.sm\\:hidden)")).toBeNull();
  });

  it("shapes the loading states: tiles and tables, not one block (ER-5)", async () => {
    const never = () => new Promise<Response>(() => {});
    fake.routes["/api/usage"] = never as never;
    fake.routes["/api/budgets"] = never as never;
    fake.routes["GET /api/prices"] = never as never;
    mount("/usage");
    const overview = await screen.findByTestId("usage-overview-loading");
    expect(overview.querySelectorAll(".grid > div")).toHaveLength(4 + 2);
    expect(within(overview).getAllByTestId("skeleton").length).toBeGreaterThanOrEqual(2);
    cleanup();
    mount("/usage?tab=budgets");
    expect(within(await screen.findByTestId("budgets-loading")).getAllByTestId("skeleton").length).toBeGreaterThanOrEqual(3);
    cleanup();
    mount("/usage?tab=prices");
    expect(within(await screen.findByTestId("prices-loading")).getByText("Loading the price table")).toBeInTheDocument();
  });

  it("local budgets speak to the one portal user, not to a team (MODE-5)", async () => {
    fake.state = localState();
    mount("/usage?tab=budgets");
    const tab = await screen.findByTestId("budgets-tab");
    expect(tab).not.toHaveTextContent("the people concerned");
    expect(tab).not.toHaveTextContent("everyone it covers");
    expect(tab).not.toHaveTextContent("everyone's spend");
    expect(tab).toHaveTextContent("a banner shows in this portal");
    expect(screen.getByTestId("budget-projects")).toHaveTextContent("Caps what one project may spend");
    cleanup();
    fake.state = ownerState();
    mount("/usage?tab=budgets");
    expect(await screen.findByTestId("budgets-tab")).toHaveTextContent("the people concerned see a banner");
  });

  it("the Add a price model example follows the provider (USE-5)", async () => {
    mount("/usage?tab=prices");
    const add = await screen.findByTestId("add-price");
    const model = within(add).getByLabelText("Model");
    expect(model).toHaveAttribute("placeholder", "e.g. gpt-4o-mini");
    for (const [label, example] of [
      ["Anthropic", "e.g. claude-sonnet-4-5"],
      ["DeepSeek", "e.g. deepseek-flash"],
      ["OpenRouter", "e.g. anthropic/claude-sonnet-4.5"],
    ] as const) {
      await pick(within(add).getByRole("combobox", { name: "Provider" }), label);
      expect(model).toHaveAttribute("placeholder", example);
    }
  });

  it("prices a model under the provider picked in the styled select", async () => {
    fake.routes["PUT /api/prices"] = (_m, body) => json(body);
    mount("/usage?tab=prices");
    const add = await screen.findByTestId("add-price");
    await pick(within(add).getByRole("combobox", { name: "Provider" }), "DeepSeek");
    await userEvent.type(within(add).getByLabelText("Model"), "deepseek-chat");
    await userEvent.type(within(add).getByLabelText("Input"), "1");
    await userEvent.type(within(add).getByLabelText("Output"), "2");
    await userEvent.click(within(add).getByRole("button", { name: "Add price" }));
    await waitFor(() =>
      expect(fake.calls.find((c) => c.method === "PUT" && c.path === "/api/prices")?.body).toMatchObject({
        provider: "deepseek",
        model: "deepseek-chat",
      }),
    );
  });
});
