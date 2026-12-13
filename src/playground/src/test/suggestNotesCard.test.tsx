import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { RouterProvider, createMemoryHistory, createRootRoute, createRouter } from "@tanstack/react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { SuggestRun, SuggestState } from "../api";
import { SuggestNotesCard } from "../components/notes/SuggestNotesCard";

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

let state: SuggestState;
let postAnswer: (() => SuggestState) | null;
let getFails: boolean;
let calls: { path: string; method: string; search?: string }[];
let posted: unknown[];
let estimateFor: (provider: string, model: string) => SuggestState["estimate"];

const base = (): SuggestState => ({
  running: false,
  pending: 0,
  can_suggest: true,
  has_github_data: true,
  stale_prs: 0,
  estimate: {
    model: { provider: "anthropic", model: "claude-sonnet-4-5" },
    tokens: null,
    cost: { usd: 0.4, low: 0.2, high: 0.6, currency: "USD", prices_as_of: "2026-10-01" },
    missing_key: null,
  },
  last_run: null,
});

const run = (over: Partial<SuggestRun> = {}): SuggestRun => ({
  id: 4,
  status: "ok",
  proposed: 7,
  finished_at: "2026-10-31T10:12:03Z",
  provider: "anthropic",
  model: "claude-sonnet-4-5",
  tokens_in: 100,
  tokens_out: 20,
  sources: { pr: 5, reply: 3, doc: ["CONTRIBUTING.md"] },
  instructions_cut: false,
  error_code: null,
  cost_usd: 0.11,
  ...over,
});

beforeEach(() => {
  state = base();
  postAnswer = null;
  getFails = false;
  calls = [];
  posted = [];
  estimateFor = () => state.estimate;
  localStorage.clear();
  vi.stubGlobal(
    "fetch",
    vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://127.0.0.1:8765");
      const method = init?.method ?? "GET";
      calls.push({ path: url.pathname, method, search: url.search });
      if (url.pathname === "/api/projects/alpha/note-suggestions/estimate") {
        return Promise.resolve(json(estimateFor(url.searchParams.get("provider") ?? "", url.searchParams.get("model") ?? "")));
      }
      if (url.pathname === "/api/projects/alpha/note-suggestions") {
        if (method === "POST") posted.push(init?.body ? JSON.parse(String(init.body)) : null);
        if (method === "POST") return Promise.resolve(json(postAnswer ? postAnswer() : state));
        return Promise.resolve(getFails ? json({ error: "boom" }, 500) : json(state));
      }
      return Promise.resolve(json({ error: "unhandled" }, 404));
    }),
  );
});
afterEach(() => vi.unstubAllGlobals());

const count = (method: string, path: string) => calls.filter((c) => c.method === method && c.path === path).length;
const NOTES = "/api/projects/alpha/notes";

async function mount() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const root = createRootRoute({
    component: () => (
      <QueryClientProvider client={client}>
        <SuggestNotesCard slug="alpha" />
      </QueryClientProvider>
    ),
  });
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ["/"] }) });
  await act(async () => {
    render(<RouterProvider router={router} />);
  });
  return { client, card: await screen.findByTestId("suggest-card") };
}

describe("SuggestNotesCard", () => {
  it("none: says what it does, offers the button with the cost", async () => {
    const { card } = await mount();
    expect(card).toHaveAttribute("data-state", "none");
    expect(card).toHaveTextContent("Nothing reaches an agent until a person confirms it");
    expect(screen.getByRole("button", { name: "Suggest notes" })).toBeEnabled();
    expect(screen.getByTestId("suggest-cost")).toHaveTextContent("about $0.40 on Anthropic, claude-sonnet-4-5");
  });

  it("hides the cost when cost_hidden", async () => {
    state.estimate = { ...state.estimate, cost: null, cost_hidden: true };
    await mount();
    expect(screen.queryByTestId("suggest-cost")).toBeNull();
  });

  it("shows a skeleton while loading", () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <SuggestNotesCard slug="alpha" />
      </QueryClientProvider>,
    );
    expect(screen.queryByTestId("suggest-card")).toBeNull();
  });

  it("error: shows the error state with Retry", async () => {
    getFails = true;
    await mount();
    expect(await screen.findByRole("button", { name: /retry/i })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Suggest notes" })).toBeNull();
  });

  it("no key: names the provider and disables the button", async () => {
    state.estimate = { ...state.estimate, missing_key: "anthropic" };
    await mount();
    expect(screen.getByTestId("suggest-no-key")).toHaveTextContent("The anthropic key is not set");
    expect(screen.getByRole("button", { name: "Suggest notes" })).toBeDisabled();
  });

  it("running: no button, from the server's flag", async () => {
    state.running = true;
    const { card } = await mount();
    expect(card).toHaveAttribute("data-state", "running");
    expect(screen.getByTestId("suggest-running")).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("10 or more waiting: disabled with the reason", async () => {
    state.pending = 10;
    await mount();
    expect(screen.getByRole("button", { name: "Suggest notes" })).toBeDisabled();
    expect(screen.getByText(/10 suggestions wait for review/)).toBeInTheDocument();
  });

  it("9 waiting: still enabled", async () => {
    state.pending = 9;
    await mount();
    expect(screen.getByRole("button", { name: "Suggest notes" })).toBeEnabled();
  });

  it("last run line: count, sources, model and cost", async () => {
    state.last_run = run();
    const { card } = await mount();
    expect(card).toHaveAttribute("data-state", "done");
    const line = screen.getByTestId("suggest-last-run");
    expect(line).toHaveTextContent("7 notes proposed from 9 sources");
    expect(line).toHaveTextContent("claude-sonnet-4-5");
    expect(line).toHaveTextContent("$0.11");
  });

  it("last run line: no cost for a member without project.usage", async () => {
    state.last_run = run({ cost_usd: null });
    await mount();
    expect(screen.getByTestId("suggest-last-run")).not.toHaveTextContent("Cost");
  });

  it("failed: shows a registry message, never the raw code", async () => {
    state.last_run = run({ status: "failed", error_code: "suggest_no_input", proposed: 0 });
    const { card } = await mount();
    expect(card).toHaveAttribute("data-state", "failed");
    const text = screen.getByTestId("suggest-failed").textContent ?? "";
    expect(text.length).toBeGreaterThan(0);
    expect(text).not.toContain("suggest_no_input");
  });

  it("instructions_cut, no GitHub data and stale pull requests", async () => {
    state.last_run = run({ instructions_cut: true });
    state.has_github_data = false;
    state.stale_prs = 12;
    await mount();
    expect(screen.getByTestId("suggest-cut")).toHaveTextContent("Some instruction files were too long to check in full");
    expect(screen.getByTestId("suggest-no-github")).toHaveTextContent(
      "No GitHub data: suggestions come from commits and documents",
    );
    expect(screen.getByTestId("suggest-stale")).toHaveTextContent("12 pull requests");
    expect(screen.getByTestId("suggest-stale")).toHaveTextContent("the next GitHub scan refreshes older pull requests");
  });

  it("shows neither GitHub note nor stale line when there is nothing to say", async () => {
    await mount();
    expect(screen.queryByTestId("suggest-no-github")).toBeNull();
    expect(screen.queryByTestId("suggest-stale")).toBeNull();
    expect(screen.queryByTestId("suggest-cut")).toBeNull();
  });

  it("read-only: no button for a member who cannot suggest", async () => {
    state.can_suggest = false;
    await mount();
    expect(screen.queryByRole("button", { name: "Suggest notes" })).toBeNull();
    expect(screen.getByTestId("suggest-readonly")).toBeInTheDocument();
  });

  it("unchanged: a POST that started nothing says so", async () => {
    postAnswer = () => ({ ...state, unchanged: true });
    await mount();
    await userEvent.setup().click(screen.getByRole("button", { name: "Suggest notes" }));
    expect(await screen.findByTestId("suggest-unchanged")).toHaveTextContent("Nothing new since the last run");
  });

  it("refreshes the notes after a POST settles", async () => {
    const { client } = await mount();
    const spy = vi.spyOn(client, "invalidateQueries");
    await userEvent.setup().click(screen.getByRole("button", { name: "Suggest notes" }));
    await waitFor(() => expect(count("POST", "/api/projects/alpha/note-suggestions")).toBe(1));
    await waitFor(() =>
      expect(spy.mock.calls.some((c) => JSON.stringify(c[0]?.queryKey) === JSON.stringify(["alpha", "notes"]))).toBe(true),
    );
  });

  it("refreshes the notes once when polling sees running end, and does not loop", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      state.running = true;
      const { client } = await mount();
      const spy = vi.spyOn(client, "invalidateQueries");
      state = { ...state, running: false, last_run: run() };
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3500);
      });
      await waitFor(() => expect(screen.getByTestId("suggest-last-run")).toBeInTheDocument());
      const notesCalls = () =>
        spy.mock.calls.filter((c) => JSON.stringify(c[0]?.queryKey) === JSON.stringify(["alpha", "notes"])).length;
      expect(notesCalls()).toBe(1);
      const gets = count("GET", "/api/projects/alpha/note-suggestions");
      await act(async () => {
        await vi.advanceTimersByTimeAsync(10000);
      });
      expect(notesCalls()).toBe(1);
      // One refetch from the invalidation, no polling after the run ended.
      expect(count("GET", "/api/projects/alpha/note-suggestions") - gets).toBeLessThanOrEqual(1);
      expect(count("GET", NOTES)).toBe(0);
    } finally {
      vi.useRealTimers();
    }
  });

  describe("model picker", () => {
    it("shows for a member who can suggest, with the analyze pair filled at first paint", async () => {
      await mount();
      expect(screen.getByRole("combobox", { name: "Suggest notes provider" })).toHaveValue("anthropic");
      expect(screen.getByRole("combobox", { name: "Suggest notes model" })).toHaveValue("claude-sonnet-4-5");
      expect(screen.getByRole("button", { name: "Suggest notes" })).toBeEnabled();
    });

    it("does not show for a read-only member", async () => {
      state.can_suggest = false;
      await mount();
      expect(screen.queryByRole("combobox", { name: "Suggest notes provider" })).toBeNull();
      expect(screen.queryByRole("combobox", { name: "Suggest notes model" })).toBeNull();
    });

    it("a changed model refetches the estimate (debounced) and the cost line follows", async () => {
      estimateFor = (_p, m) =>
        m === "gpt-x"
          ? { ...state.estimate, model: { provider: "anthropic", model: "gpt-x" }, cost: { ...state.estimate.cost!, usd: 1.5 } }
          : state.estimate;
      await mount();
      const input = screen.getByRole("combobox", { name: "Suggest notes model" });
      await userEvent.setup().clear(input);
      await userEvent.setup().type(input, "gpt-x");
      await waitFor(() => expect(screen.getByTestId("suggest-cost")).toHaveTextContent("$1.50"), { timeout: 3000 });
      expect(calls.some((c) => c.path.endsWith("/estimate") && c.search?.includes("model=gpt-x"))).toBe(true);
    });

    it("the POST sends the pick and success stores it", async () => {
      await mount();
      await userEvent.setup().click(screen.getByRole("button", { name: "Suggest notes" }));
      await waitFor(() => expect(posted).toEqual([{ provider: "anthropic", model: "claude-sonnet-4-5" }]));
      await waitFor(() =>
        expect(JSON.parse(localStorage.getItem("whygraph:notes-ai:alpha") ?? "null")).toEqual({
          provider: "anthropic",
          model: "claude-sonnet-4-5",
        }),
      );
    });

    it("a stored pick loads", async () => {
      localStorage.setItem("whygraph:notes-ai:alpha", JSON.stringify({ provider: "openai", model: "gpt-x" }));
      await mount();
      expect(screen.getByRole("combobox", { name: "Suggest notes provider" })).toHaveValue("openai");
      expect(screen.getByRole("combobox", { name: "Suggest notes model" })).toHaveValue("gpt-x");
    });

    it("an estimate with missing_key disables the button", async () => {
      estimateFor = () => ({ ...state.estimate, missing_key: "openai" });
      localStorage.setItem("whygraph:notes-ai:alpha", JSON.stringify({ provider: "openai", model: "gpt-x" }));
      await mount();
      await waitFor(() => expect(screen.getByRole("button", { name: "Suggest notes" })).toBeDisabled());
    });

    it("an empty model disables the button with a reason", async () => {
      await mount();
      await userEvent.setup().clear(screen.getByRole("combobox", { name: "Suggest notes model" }));
      expect(screen.getByRole("button", { name: "Suggest notes" })).toBeDisabled();
      expect(screen.getByText(/Enter a model id/)).toBeInTheDocument();
    });

    it("the model-switch line shows only when the choice differs from the last run", async () => {
      state.last_run = run();
      await mount();
      expect(screen.queryByTestId("suggest-model-switch")).toBeNull();
      const input = screen.getByRole("combobox", { name: "Suggest notes model" });
      await userEvent.setup().clear(input);
      await userEvent.setup().type(input, "other-model");
      expect(screen.getByTestId("suggest-model-switch")).toHaveTextContent("Another model reads all sources again");
    });
  });
});
