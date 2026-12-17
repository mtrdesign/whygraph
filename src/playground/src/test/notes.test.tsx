import { render, screen, waitFor, within, fireEvent } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { RouterProvider, createMemoryHistory, createRootRoute, createRoute, createRouter } from "@tanstack/react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Note } from "../api";
import { MessageBubble, type AssistantTurn } from "../components/chat/MessageBubble";
import { Markdown } from "../components/chat/Markdown";
import { NotesTab } from "../components/NotesTab";
import { PROJECT_ACTIONS } from "../lib/permissions";
import { proposedNoteId } from "../lib/notes";
import { ProjectProvider } from "../lib/project";
import { parseSearch, stringifySearch, createAppRouter } from "../router";
import { useUi } from "../store";
import { ThemeProvider } from "../theme";

// ---- a fake portal with a notes store -----------------------------------------------

interface Fake {
  notes: Note[];
  /** The permissions every project grants the caller. */
  permissions: string[];
  source: string;
  /** Answer to POST /confirm, when set. */
  confirmError?: { status: number; code: string };
  /** `check_state` the single-note view reports, by note id (list views never carry it). */
  checkStates?: Record<number, "holds" | "broken" | "unknown">;
  /** Answer to GET /instructions (plan 74). */
  instructions?: unknown;
}

let fake: Fake;
let calls: { url: string; method: string; body: unknown }[];

const VIEWER = "u1";

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

function note(over: Partial<Note> & { id: number }): Note {
  return {
    kind: "decision",
    body: `Body of note ${over.id}`,
    status: "proposed",
    anchor: { kind: "symbol", qualified_name: "pkg.mod.fn", path: "src/mod.py", line_start: 3, line_end: 9 },
    anchor_state: "n/a",
    source: "human",
    origin: "ui",
    proposed_by: "u2",
    proposed_by_name: "Grace",
    proposed_at: "2026-10-01T10:00:00Z",
    refs: [],
    ...over,
  };
}

function teamInstructions(over: Record<string, unknown> = {}) {
  return {
    instructions: [],
    used_chars: 0,
    max_chars: 4000,
    source: "local",
    platform_url: null,
    state: "none",
    reason: null,
    files: [],
    ...over,
  };
}

function details(slug: string) {
  return {
    slug,
    name: `Project ${slug}`,
    source: fake.source,
    root: `/repos/${slug}`,
    remote_url: null,
    initialized: true,
    initialized_at: "2026-01-01T00:00:00Z",
    last_scan_at: null,
    created_at: "2026-01-01T00:00:00Z",
    root_status: "ok",
    running_scan: null,
    restricted: false,
    my_role: "admin",
    permissions: fake.permissions,
    stale: null,
    agents: [],
    missing_key: null,
    mcp_url: `http://127.0.0.1:8765/mcp/${slug}`,
    stats: null,
  };
}

function fakeFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const url = new URL(String(input), "http://127.0.0.1:8765");
  const method = init?.method ?? "GET";
  const body = init?.body ? JSON.parse(String(init.body)) : undefined;
  calls.push({ url: url.pathname + url.search, method, body });
  const path = url.pathname;
  if (path === "/api/portal/state") {
    return Promise.resolve(
      json({
        mode: "local",
        setup_complete: true,
        user: { uid: VIEWER, display_name: "Ada", role: "owner" },
        port: 8765,
        shared_folders: [],
        usage: null,
      }),
    );
  }
  if (path === "/api/projects") return Promise.resolve(json({ projects: [details("alpha")] }));
  const m = /^\/api\/projects\/alpha(\/.*)?$/.exec(path);
  if (!m) return Promise.resolve(json({ error: "unhandled" }, 500));
  const rest = m[1];
  if (!rest) return Promise.resolve(json(details("alpha")));
  if (rest === "/chat/sessions") return Promise.resolve(json([]));
  if (rest === "/notes/summary") {
    const proposed = fake.notes.filter((n) => n.status === "proposed");
    return Promise.resolve(
      json({
        proposed: proposed.length,
        proposed_by_agents: proposed.filter((n) => n.source !== "human").length,
        confirmed: fake.notes.filter((n) => n.status === "confirmed").length,
      }),
    );
  }
  if (rest === "/notes/for-target") return Promise.resolve(json(fake.notes));
  if (rest === "/instructions") return Promise.resolve(json(fake.instructions ?? teamInstructions()));
  if (rest === "/notes" && method === "GET") {
    const status = url.searchParams.get("status");
    const attention = url.searchParams.get("attention") === "true";
    const before = Number(url.searchParams.get("before_id") ?? Infinity);
    let rows = fake.notes.filter((n) => n.id < before);
    if (attention) rows = rows.filter((n) => n.status === "confirmed" && ["changed", "missing"].includes(n.anchor_state));
    else if (status) rows = rows.filter((n) => n.status === status);
    const limit = Number(url.searchParams.get("limit") ?? 100);
    return Promise.resolve(json([...rows].sort((a, b) => b.id - a.id).slice(0, limit)));
  }
  const one = /^\/notes\/(\d+)(\/\w+)?$/.exec(rest);
  if (one) {
    const found = fake.notes.find((n) => n.id === Number(one[1]));
    if (!found) return Promise.resolve(json({ error: "gone", code: "note_not_found" }, 404));
    if (method === "GET") return Promise.resolve(json({ ...found, superseded_by_ids: [], check_state: fake.checkStates?.[found.id] }));
    if (one[2] === "/confirm" && fake.confirmError) {
      return Promise.resolve(json({ error: "second", code: fake.confirmError.code }, fake.confirmError.status));
    }
    if (one[2] === "/confirm") found.status = "confirmed";
    if (one[2] === "/retire") found.status = "retired";
    return Promise.resolve(json(found));
  }
  if (rest === "/notes/reject-agent-proposals") return Promise.resolve(json({ rejected: 2 }));
  if (rest === "/notes" && method === "POST") return Promise.resolve(json(note({ id: 99 }), 201));
  return Promise.resolve(json({ error: "unhandled" }, 500));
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
  return { router, queryClient };
}

/** Renders `ui` as a project's component, inside a router for its links. */
async function renderIn(ui: React.ReactNode, path = "/p/alpha/chat/7") {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  const root = createRootRoute();
  const page = createRoute({
    getParentRoute: () => root,
    path: "/p/$slug/chat/{-$id}",
    component: () => <ProjectProvider slug="alpha">{ui}</ProjectProvider>,
  });
  const router = createRouter({
    routeTree: root.addChildren([page]),
    history: createMemoryHistory({ initialEntries: [path] }),
    parseSearch,
    stringifySearch,
  });
  render(
    <ThemeProvider>
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    </ThemeProvider>,
  );
  await waitFor(() => expect(document.body.textContent).not.toBe(""));
}

beforeEach(() => {
  fake = { notes: [], permissions: PROJECT_ACTIONS, source: "local" };
  calls = [];
  window.localStorage.clear();
  useUi.setState({ paletteOpen: false, navOpen: false });
  vi.stubGlobal("matchMedia", vi.fn(() => ({ matches: false, addEventListener() {}, removeEventListener() {} })));
  vi.stubGlobal("fetch", vi.fn(fakeFetch));
});

afterEach(() => {
  vi.unstubAllGlobals();
});

const posts = (suffix: string) => calls.filter((c) => c.method === "POST" && c.url.endsWith(suffix));

// ---- the Notes page --------------------------------------------------------------

describe("Notes page", () => {
  it("lists what waits for review, marks agent proposals and links a chat origin", async () => {
    fake.notes = [
      note({ id: 1 }),
      note({ id: 2, source: "chat", origin: "chat:12", proposed_by: VIEWER, proposed_by_name: "Ada" }),
      note({ id: 3, source: "mcp", origin: "mcp:cursor" }),
      note({ id: 4, status: "confirmed" }),
    ];
    mount("/p/alpha/notes");
    const list = await screen.findByTestId("notes-list");
    expect(within(list).getAllByRole("article")).toHaveLength(3);
    expect(screen.queryByTestId("note-4")).toBeNull();
    expect(within(screen.getByTestId("note-2")).getByText("Chat assistant")).toBeInTheDocument();
    expect(within(screen.getByTestId("note-2")).getByRole("link", { name: /From chat #12/ })).toHaveAttribute(
      "href",
      "/p/alpha/chat/12",
    );
    // Someone else's chat origin is plain text, not a link into their session.
    expect(within(screen.getByTestId("note-3")).getByText("Agent over MCP")).toBeInTheDocument();
    expect(within(screen.getByTestId("note-3")).queryByRole("link")).toBeNull();
    // No confirm-all, anywhere.
    expect(screen.queryByRole("button", { name: /confirm all/i })).toBeNull();
  });

  it("names the linked checkout a proposal came from", async () => {
    fake.notes = [
      note({ id: 1, source: "mcp", origin: "link:7", origin_name: "my-laptop" }),
      note({ id: 2, source: "mcp", origin: "link:8", origin_name: null }),
      note({ id: 3, source: "mcp", origin: "mcp:cursor" }),
    ];
    mount("/p/alpha/notes");
    expect(await within(await screen.findByTestId("note-1")).findByText("From my-laptop")).toBeInTheDocument();
    expect(within(screen.getByTestId("note-2")).getByText("From a linked checkout")).toBeInTheDocument();
    expect(within(screen.getByTestId("note-3")).queryByTestId("note-linked-origin")).toBeNull();
  });

  it("confirms one note", async () => {
    fake.notes = [note({ id: 1 })];
    mount("/p/alpha/notes");
    const card = await screen.findByTestId("note-1");
    await userEvent.click(within(card).getByRole("button", { name: "Confirm" }));
    await userEvent.click(within(card).getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(posts("/notes/1/confirm")).toHaveLength(1));
    // Untouched text: the empty body, so the server records no edit.
    expect(posts("/notes/1/confirm")[0].body).toEqual({});
  });

  it("sends the edited text on confirm", async () => {
    fake.notes = [note({ id: 1 })];
    mount("/p/alpha/notes");
    const card = await screen.findByTestId("note-1");
    await userEvent.click(within(card).getByRole("button", { name: "Confirm" }));
    const text = within(card).getByLabelText("Note text");
    await userEvent.clear(text);
    await userEvent.type(text, "Better words");
    await userEvent.click(within(card).getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(posts("/notes/1/confirm")).toHaveLength(1));
    expect(posts("/notes/1/confirm")[0].body).toMatchObject({ body: "Better words", kind: "decision" });
  });

  it("shows 'edited on confirm' on a confirmed note", async () => {
    fake.notes = [note({ id: 1, status: "confirmed", edited_on_confirm: true, anchor_state: "current" })];
    mount("/p/alpha/notes?filter=confirmed");
    expect(await screen.findByTestId("edited-on-confirm")).toHaveTextContent("edited on confirm");
  });

  it("rejects all from an origin after a dialog that names the count", async () => {
    fake.notes = [
      note({ id: 1, source: "mcp", origin: "mcp:cursor" }),
      note({ id: 2, source: "mcp", origin: "mcp:cursor" }),
      note({ id: 3, source: "mcp", origin: "mcp:other" }),
    ];
    mount("/p/alpha/notes");
    const card = await screen.findByTestId("note-1");
    await userEvent.click(within(card).getByRole("button", { name: "Reject all from this origin" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("2 proposals");
    await userEvent.click(within(dialog).getByRole("button", { name: "Reject 2 proposals" }));
    await waitFor(() => expect(posts("/notes/reject-agent-proposals")).toHaveLength(1));
    expect(posts("/notes/reject-agent-proposals")[0].body).toEqual({ proposed_by: "u2", origin: "mcp:cursor" });
  });

  it("asks for lines before Still true on a changed range note", async () => {
    fake.notes = [
      note({
        id: 5,
        status: "confirmed",
        anchor: { kind: "range", path: "src/a.py", line_start: 10, line_end: 20 },
        anchor_state: "changed",
      }),
    ];
    mount("/p/alpha/notes?filter=attention");
    expect(calls.some((c) => c.url.includes("attention=true"))).toBe(false);
    const card = await screen.findByTestId("note-5");
    expect(calls.some((c) => c.url.includes("attention=true"))).toBe(true);
    await userEvent.click(within(card).getByRole("button", { name: "Still true" }));
    const picker = within(card).getByTestId("line-picker");
    const [from, to] = within(picker).getAllByRole("spinbutton");
    fireEvent.change(from, { target: { value: "12" } });
    fireEvent.change(to, { target: { value: "22" } });
    await userEvent.click(within(card).getByRole("button", { name: "Still true" }));
    await waitFor(() => expect(posts("/notes/5/reconfirm")).toHaveLength(1));
    expect(posts("/notes/5/reconfirm")[0].body).toEqual({ line_start: 12, line_end: 22 });
  });

  it("revises with a new proposal that supersedes the note, and retires with a reason", async () => {
    fake.notes = [note({ id: 6, status: "confirmed", anchor_state: "current" })];
    mount("/p/alpha/notes?filter=confirmed");
    const card = await screen.findByTestId("note-6");
    await userEvent.click(within(card).getByRole("button", { name: "Revise" }));
    const text = within(card).getByLabelText("Note text");
    await userEvent.clear(text);
    await userEvent.type(text, "New wording");
    await userEvent.click(within(card).getByRole("button", { name: "Propose revision" }));
    await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.url.endsWith("/notes"))).toBe(true));
    const revise = calls.find((c) => c.method === "POST" && c.url.endsWith("/notes"));
    expect(revise?.body).toMatchObject({
      body: "New wording",
      supersedes_id: 6,
      anchor: { kind: "symbol", qualified_name: "pkg.mod.fn" },
    });
    await userEvent.click(within(card).getByRole("button", { name: "Retire" }));
    await userEvent.click(within(card).getByRole("button", { name: "Retire" }));
    await waitFor(() => expect(posts("/notes/6/retire")).toHaveLength(1));
    expect(posts("/notes/6/retire")[0].body).toEqual({ reason: "outdated" });
  });

  it("replaces Confirm on a project note the viewer proposed unless they can configure", async () => {
    fake.notes = [note({ id: 7, anchor: { kind: "project" }, proposed_by: VIEWER, proposed_by_name: "Ada" })];
    fake.permissions = ["project.read", "project.chat"];
    mount("/p/alpha/notes");
    const card = await screen.findByTestId("note-7");
    expect(within(card).getByTestId("needs-second")).toHaveTextContent("Needs another member or an admin to confirm");
    expect(within(card).queryByRole("button", { name: "Confirm" })).toBeNull();
  });

  it("offers a project note's text for editing only with project.configure", async () => {
    fake.notes = [note({ id: 8, anchor: { kind: "project" } })];
    fake.permissions = ["project.read", "project.chat"];
    mount("/p/alpha/notes");
    const card = await screen.findByTestId("note-8");
    await userEvent.click(within(card).getByRole("button", { name: "Confirm" }));
    expect(within(card).queryByLabelText("Note text")).toBeNull();
  });

  it("fetches the check state of a confirmed note from a list and shows its badge", async () => {
    const check = { kind: "absent" as const, text: "eval(", glob: "src/**" };
    fake.checkStates = { 1: "holds" };
    fake.notes = [
      note({ id: 1, kind: "constraint", status: "confirmed", check }),
      note({ id: 2, kind: "decision", status: "confirmed" }),
    ];
    await renderIn(<NotesTab qualifiedName="pkg.mod.fn" />);
    const one = await screen.findByTestId("note-1");
    expect(await within(one).findByTestId("check-state")).toHaveTextContent("Check holds");
    expect(within(screen.getByTestId("note-2")).queryByTestId("check-state")).toBeNull();
    const singles = calls.filter((c) => c.method === "GET" && /\/notes\/\d+$/.test(c.url));
    expect(singles.map((c) => c.url)).toEqual(["/api/projects/alpha/notes/1"]);
  });

  it("does not fetch a check state for a proposed note", async () => {
    const check = { kind: "present" as const, text: "retry", glob: "src/**" };
    fake.notes = [note({ id: 1, kind: "constraint", check })];
    await renderIn(<NotesTab qualifiedName="pkg.mod.fn" />);
    await screen.findByTestId("note-1");
    expect(calls.some((c) => c.method === "GET" && /\/notes\/\d+$/.test(c.url))).toBe(false);
  });

  describe("check on confirm", () => {
    const check = { kind: "absent" as const, text: "eval(", glob: "src/**" };
    async function openEditor() {
      fake.notes = [note({ id: 1, kind: "constraint", check })];
      mount("/p/alpha/notes");
      const card = await screen.findByTestId("note-1");
      await userEvent.click(within(card).getByRole("button", { name: "Confirm" }));
      return card;
    }

    it("prefills the check row and sends nothing about it when untouched", async () => {
      const card = await openEditor();
      expect(within(card).getByLabelText("Check")).toHaveValue("absent");
      expect(within(card).getByLabelText("Check text")).toHaveValue("eval(");
      expect(within(card).getByLabelText("Check glob")).toHaveValue("src/**");
      await userEvent.click(within(card).getByRole("button", { name: "Confirm" }));
      await waitFor(() => expect(posts("/notes/1/confirm")).toHaveLength(1));
      expect(posts("/notes/1/confirm")[0].body).toEqual({});
    });

    it("sends a changed check", async () => {
      const card = await openEditor();
      const text = within(card).getByLabelText("Check text");
      await userEvent.clear(text);
      await userEvent.type(text, "exec(");
      await userEvent.click(within(card).getByRole("button", { name: "Confirm" }));
      await waitFor(() => expect(posts("/notes/1/confirm")).toHaveLength(1));
      expect(posts("/notes/1/confirm")[0].body).toEqual({ check: { kind: "absent", text: "exec(", glob: "src/**" } });
    });

    it("sends null for No check", async () => {
      const card = await openEditor();
      await userEvent.selectOptions(within(card).getByLabelText("Check"), "");
      await userEvent.click(within(card).getByRole("button", { name: "Confirm" }));
      await waitFor(() => expect(posts("/notes/1/confirm")).toHaveLength(1));
      expect(posts("/notes/1/confirm")[0].body).toEqual({ check: null });
    });

    it("sends null when the kind leaves constraint, and blocks a bad check", async () => {
      const card = await openEditor();
      const text = within(card).getByLabelText("Check text");
      await userEvent.clear(text);
      await userEvent.type(text, "x");
      expect(within(card).getByRole("button", { name: "Confirm" })).toBeDisabled();
      await userEvent.selectOptions(within(card).getByLabelText("Kind"), "decision");
      expect(within(card).queryByTestId("check-row")).toBeNull();
      await userEvent.click(within(card).getByRole("button", { name: "Confirm" }));
      await waitFor(() => expect(posts("/notes/1/confirm")).toHaveLength(1));
      expect(posts("/notes/1/confirm")[0].body).toEqual({ body: "Body of note 1", kind: "decision", check: null });
    });
  });

  describe("suggested notes", () => {
    const evidence = (over: Record<string, unknown> = {}) => ({
      quote: "Please keep <b>handlers</b> thin, # not a heading",
      ref: "#42",
      path: "src/app/handlers.py",
      run_id: 3,
      url: "https://github.com/acme/repo/pull/42",
      ...over,
    });
    const suggested = (id: number, over: Partial<Note> = {}) =>
      note({ id, source: "analysis", origin: "suggest:3", ...over });

    it("shows the badge, the quote as plain text and the reference as a link", async () => {
      fake.notes = [suggested(1, { evidence: evidence() })];
      mount("/p/alpha/notes");
      const card = await screen.findByTestId("note-1");
      expect(within(card).getByTestId("suggested-badge")).toHaveTextContent("Suggested from history");
      const quote = within(card).getByTestId("note-evidence-quote");
      expect(quote).toHaveTextContent("Please keep <b>handlers</b> thin, # not a heading");
      expect(quote.querySelector("b")).toBeNull();
      const link = within(card).getByRole("link", { name: "#42" });
      expect(link).toHaveAttribute("href", "https://github.com/acme/repo/pull/42");
      expect(link).toHaveAttribute("target", "_blank");
      expect(link).toHaveAttribute("rel", "noreferrer");
      expect(within(card).getByText("src/app/handlers.py")).toBeInTheDocument();
    });

    it("gives no link for a url that is not http(s), or for none", async () => {
      fake.notes = [
        suggested(1, { evidence: evidence({ url: "javascript:alert(1)" }) }),
        suggested(2, { evidence: evidence({ url: null, ref: null, path: "CONTRIBUTING.md" }) }),
      ];
      mount("/p/alpha/notes");
      const one = await screen.findByTestId("note-1");
      expect(within(one).queryByRole("link")).toBeNull();
      expect(within(one).getByTestId("note-evidence-ref")).toHaveTextContent("#42");
      const two = screen.getByTestId("note-2");
      expect(within(two).queryByRole("link")).toBeNull();
      expect(within(two).getByText("CONTRIBUTING.md")).toBeInTheDocument();
    });

    it("says 'Imported, no quote' for a suggested note without evidence", async () => {
      fake.notes = [suggested(1, { evidence: null }), suggested(2)];
      mount("/p/alpha/notes");
      const one = await screen.findByTestId("note-1");
      expect(within(one).getByTestId("note-evidence-none")).toHaveTextContent("Imported, no quote");
      expect(within(screen.getByTestId("note-2")).getByTestId("note-evidence-none")).toBeInTheDocument();
    });

    it("marks neither a purpose note nor an ordinary agent note", async () => {
      fake.notes = [
        note({ id: 1, kind: "purpose", source: "analysis", origin: "ui" }),
        note({ id: 2, source: "mcp", origin: "mcp:x" }),
      ];
      mount("/p/alpha/notes");
      await screen.findByTestId("note-2");
      expect(screen.queryByTestId("suggested-badge")).toBeNull();
      expect(screen.queryByTestId("note-evidence-none")).toBeNull();
    });
  });

  it("is read-only for a viewer", async () => {
    fake.notes = [note({ id: 1 }), note({ id: 2, source: "mcp", origin: "mcp:x" })];
    fake.permissions = ["project.read"];
    mount("/p/alpha/notes");
    await screen.findByTestId("note-1");
    expect(screen.queryByRole("button", { name: "Confirm" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Reject" })).toBeNull();
    expect(screen.queryByRole("button", { name: /Reject all/ })).toBeNull();
  });

  it("opens a deep-linked note and pages with before_id", async () => {
    fake.notes = Array.from({ length: 51 }, (_, i) => note({ id: i + 1 }));
    mount("/p/alpha/notes?id=3");
    const linked = await screen.findByTestId("linked-note");
    expect(await within(linked).findByTestId("note-3")).toBeInTheDocument();
    await userEvent.click(await screen.findByRole("button", { name: "Load more" }));
    // The first page is ids 51..2; the next page starts before the smallest id seen.
    await waitFor(() => expect(calls.some((c) => c.url.includes("before_id=2"))).toBe(true));
  });
});

// ---- the Explorer tab ----------------------------------------------------------------

describe("Notes tab", () => {
  it("reads the notes of the symbol and lets a contributor add one", async () => {
    fake.notes = [note({ id: 1 }), note({ id: 2, status: "confirmed", anchor_state: "missing" })];
    await renderIn(<NotesTab qualifiedName="pkg.mod.fn" />);
    expect(await screen.findByTestId("note-1")).toBeInTheDocument();
    expect(within(screen.getByTestId("note-2")).getByTestId("anchor-state")).toHaveTextContent("Anchor missing");
    expect(calls.some((c) => c.url === "/api/projects/alpha/notes/for-target?qualified_name=pkg.mod.fn")).toBe(true);
    await userEvent.click(screen.getByRole("button", { name: "Add note" }));
    await userEvent.type(screen.getByLabelText("Note text"), "Never retry here");
    await userEvent.click(screen.getByRole("button", { name: "Propose note" }));
    await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.url.endsWith("/notes"))).toBe(true));
    expect(calls.find((c) => c.method === "POST" && c.url.endsWith("/notes"))?.body).toMatchObject({
      body: "Never retry here",
      anchor: { kind: "symbol", qualified_name: "pkg.mod.fn" },
    });
  });

  it("offers a check row for a constraint and sends it in the proposal", async () => {
    await renderIn(<NotesTab qualifiedName="pkg.mod.fn" />);
    await userEvent.click(await screen.findByRole("button", { name: "Add note" }));
    expect(screen.queryByTestId("check-row")).toBeNull();
    await userEvent.selectOptions(screen.getByLabelText("Kind"), "constraint");
    expect(screen.getByTestId("check-row")).toBeInTheDocument();
    await userEvent.type(screen.getByLabelText("Note text"), "Never call eval");
    await userEvent.selectOptions(screen.getByLabelText("Check"), "absent");
    await userEvent.type(screen.getByLabelText("Check text"), 'ev"al');
    await userEvent.type(screen.getByLabelText("Check glob"), "src/**/*.py");
    expect(screen.getByTestId("check-hint")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Propose note" })).toBeDisabled();
    await userEvent.clear(screen.getByLabelText("Check text"));
    await userEvent.type(screen.getByLabelText("Check text"), "eval(");
    expect(screen.queryByTestId("check-hint")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Propose note" }));
    await waitFor(() => expect(posts("/notes")).toHaveLength(1));
    expect(posts("/notes")[0].body).toMatchObject({
      kind: "constraint",
      check: { kind: "absent", text: "eval(", glob: "src/**/*.py" },
    });
  });

  it("sends no check for a constraint without one", async () => {
    await renderIn(<NotesTab qualifiedName="pkg.mod.fn" />);
    await userEvent.click(await screen.findByRole("button", { name: "Add note" }));
    await userEvent.selectOptions(screen.getByLabelText("Kind"), "constraint");
    await userEvent.type(screen.getByLabelText("Note text"), "Keep it small");
    await userEvent.click(screen.getByRole("button", { name: "Propose note" }));
    await waitFor(() => expect(posts("/notes")).toHaveLength(1));
    expect(posts("/notes")[0].body).not.toHaveProperty("check");
  });

  it("shows the check in one line, with a state tag only when the server sent one", async () => {
    const check = { kind: "absent" as const, text: "eval(", glob: "src/**" };
    fake.notes = [
      note({ id: 1, kind: "constraint", status: "confirmed", check, check_state: "broken" }),
      note({ id: 2, kind: "constraint", status: "confirmed", check }),
    ];
    await renderIn(<NotesTab qualifiedName="pkg.mod.fn" />);
    const one = await screen.findByTestId("note-1");
    expect(within(one).getByTestId("note-check")).toHaveTextContent('must not appear: "eval(" in src/**');
    expect(within(one).getByTestId("check-state")).toHaveTextContent("Check broken");
    const two = screen.getByTestId("note-2");
    expect(within(two).getByTestId("note-check")).toBeInTheDocument();
    expect(within(two).queryByTestId("check-state")).toBeNull();
  });

  it("is read-only for a viewer", async () => {
    fake.notes = [note({ id: 1 })];
    fake.permissions = ["project.read"];
    await renderIn(<NotesTab qualifiedName="pkg.mod.fn" />);
    await screen.findByTestId("note-1");
    expect(screen.queryByRole("button", { name: "Add note" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Confirm" })).toBeNull();
  });
});

// ---- the Chat proposal card --------------------------------------------------------------

function proposeTurn(result: string): AssistantTurn {
  return {
    kind: "assistant",
    segments: [""],
    activityGroups: [[{ id: "t1", name: "propose_note", arguments: {}, result, running: false }]],
  };
}

describe("Chat proposal card", () => {
  it("reads the note id from the first 100 characters of the result", () => {
    expect(proposedNoteId('{"note_id": 42, "status": "proposed"}')).toBe(42);
    expect(proposedNoteId('{"status":"not_proposed","note":"budget used"}')).toBeNull();
    expect(proposedNoteId('{"error":"x"}')).toBeNull();
    expect(proposedNoteId(`${" ".repeat(100)}{"note_id": 4}`)).toBeNull();
  });

  it("is built from GET /notes/{id}, not the streamed text, and confirms with an empty body", async () => {
    const long = "x".repeat(900);
    fake.notes = [note({ id: 42, body: long, source: "chat", origin: "chat:7", proposed_by: VIEWER, proposed_by_name: "Ada" })];
    await renderIn(<MessageBubble turn={proposeTurn('{"note_id": 42, "status": "proposed", "note": {"body": "cut off')} />);
    const card = await screen.findByTestId("note-card");
    expect(within(card).getByTestId("note-card-body")).toHaveTextContent(long);
    expect(card).toHaveTextContent("The assistant wrote this. Confirm only what you said or know is true.");
    expect(card).toHaveTextContent("Everyone who can open this project can see it.");
    expect(calls.some((c) => c.url === "/api/projects/alpha/notes/42")).toBe(true);
    await userEvent.click(within(card).getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(posts("/notes/42/confirm")).toHaveLength(1));
    expect(posts("/notes/42/confirm")[0].body).toEqual({});
    // The refetch shows the new status; Confirm is no longer available.
    await waitFor(() => expect(within(screen.getByTestId("note-card")).getByRole("button", { name: "Confirm" })).toBeDisabled());
    expect(within(screen.getByTestId("note-card")).getByText("Confirmed")).toBeInTheDocument();
  });

  it("shows the current status for a reloaded session", async () => {
    fake.notes = [note({ id: 42, status: "retired", source: "chat", origin: "chat:7", proposed_by: VIEWER })];
    await renderIn(<MessageBubble turn={proposeTurn('{"note_id":42,"status":"proposed"}')} />);
    const card = await screen.findByTestId("note-card");
    expect(within(card).getByText("Retired")).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "Confirm" })).toBeDisabled();
    expect(within(card).getByRole("button", { name: "Discard" })).toBeDisabled();
  });

  it("discards by retiring as rejected", async () => {
    fake.notes = [note({ id: 42, source: "chat", origin: "chat:7", proposed_by: VIEWER })];
    await renderIn(<MessageBubble turn={proposeTurn('{"note_id":42}')} />);
    await userEvent.click(await screen.findByRole("button", { name: "Discard" }));
    await waitFor(() => expect(posts("/notes/42/retire")).toHaveLength(1));
    expect(posts("/notes/42/retire")[0].body).toEqual({ reason: "rejected" });
  });

  it("offers Review instead of Confirm for a project-wide note", async () => {
    fake.notes = [note({ id: 42, anchor: { kind: "project" }, source: "chat", origin: "chat:7", proposed_by: VIEWER })];
    await renderIn(<MessageBubble turn={proposeTurn('{"note_id":42}')} />);
    const card = await screen.findByTestId("note-card");
    expect(within(card).queryByRole("button", { name: "Confirm" })).toBeNull();
    expect(within(card).getByTestId("note-card-scope")).toHaveTextContent("shown at the start of every agent session");
    expect(within(card).getByRole("link", { name: "Review" })).toHaveAttribute("href", "/p/alpha/notes?id=42");
  });

  it("says another member already proposed a deduped note, with no Confirm", async () => {
    fake.notes = [note({ id: 42, source: "chat", origin: "chat:3", proposed_by: "u2", proposed_by_name: "Grace" })];
    await renderIn(<MessageBubble turn={proposeTurn('{"note_id":42,"duplicate":true}')} />);
    const card = await screen.findByTestId("note-card");
    expect(within(card).getByTestId("note-card-foreign")).toHaveTextContent("Already proposed by Grace");
    expect(card).not.toHaveTextContent("The assistant wrote this");
    expect(within(card).queryByRole("button", { name: "Confirm" })).toBeNull();
    expect(within(card).getByRole("link", { name: "Review" })).toBeInTheDocument();
  });

  it("shows no card without a note id, nor any action to a viewer", async () => {
    await renderIn(<MessageBubble turn={proposeTurn('{"status":"not_proposed","note":"budget used"}')} />);
    expect(screen.queryByTestId("note-card")).toBeNull();
  });

  it("hides every action from a viewer", async () => {
    fake.notes = [note({ id: 42, source: "chat", origin: "chat:7", proposed_by: VIEWER })];
    fake.permissions = ["project.read"];
    await renderIn(<MessageBubble turn={proposeTurn('{"note_id":42}')} />);
    const card = await screen.findByTestId("note-card");
    expect(within(card).queryByRole("button")).toBeNull();
    expect(within(card).queryByRole("link", { name: "Review" })).toBeNull();
  });

  it("falls back to Review when the server says a note needs a second confirmer", async () => {
    fake.notes = [note({ id: 42, anchor: { kind: "path", path: "src" }, source: "chat", origin: "chat:7", proposed_by: VIEWER })];
    fake.confirmError = { status: 403, code: "note_needs_second_confirmer" };
    await renderIn(<MessageBubble turn={proposeTurn('{"note_id":42}')} />);
    await userEvent.click(await screen.findByRole("button", { name: "Confirm" }));
    expect(await screen.findByRole("link", { name: "Review" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Confirm" })).toBeNull();
  });
});

// ---- nav, Overview, Markdown ----------------------------------------------------------------

describe("project nav and Overview", () => {
  it("shows a Notes item with the waiting count", async () => {
    fake.notes = [note({ id: 1 }), note({ id: 2 }), note({ id: 3, status: "confirmed" })];
    mount("/p/alpha");
    const nav = await screen.findByRole("navigation", { name: "Main" });
    const link = await within(nav).findByRole("link", { name: /Notes/ });
    expect(link).toHaveAttribute("href", "/p/alpha/notes");
    await waitFor(() => expect(within(link).getByTestId("nav-badge")).toHaveTextContent("2"));
  });

  it("shows no Notes item, no card and no summary call for a linked project", async () => {
    fake.source = "platform";
    mount("/p/alpha");
    const nav = await screen.findByRole("navigation", { name: "Main" });
    await within(nav).findByRole("link", { name: "Overview" });
    expect(within(nav).queryByRole("link", { name: /Notes/ })).toBeNull();
    expect(screen.queryByTestId("notes-card")).toBeNull();
    expect(calls.some((c) => c.url.includes("/notes"))).toBe(false);
  });

  it("shows the Overview card with the counts, linking to the page", async () => {
    fake.notes = [note({ id: 1 }), note({ id: 2, source: "mcp", origin: "mcp:x" }), note({ id: 3, status: "confirmed" })];
    mount("/p/alpha");
    const card = await screen.findByTestId("notes-card");
    expect(within(card).getByTestId("notes-counts")).toHaveTextContent("2 notes waiting for review (1 from agents), 1 confirmed.");
    expect(within(card).getByRole("link")).toHaveAttribute("href", "/p/alpha/notes");
  });
});

describe("Markdown images", () => {
  it("never loads a model-supplied image; it shows the alt text and a plain link", () => {
    const { container } = render(<Markdown>{"![the diagram](https://evil.example/p.png?d=secret) and ![x](data:image/png;base64,AAAA)"}</Markdown>);
    expect(container.querySelector("img")).toBeNull();
    expect(screen.getByRole("link", { name: "the diagram" })).toHaveAttribute("href", "https://evil.example/p.png?d=secret");
    expect(container.textContent).toContain("x");
  });
});

describe("Team instructions (plan 74)", () => {
  const CONTRIBUTOR = ["project.read", "project.chat"];

  it("lets only an admin confirm a proposed instruction", async () => {
    fake.notes = [note({ id: 20, kind: "instruction", anchor: { kind: "project" } })];
    fake.permissions = CONTRIBUTOR;
    mount("/p/alpha/notes");
    const card = await screen.findByTestId("note-20");
    expect(within(card).getByTestId("needs-admin")).toHaveTextContent("A project admin confirms instructions");
    expect(within(card).queryByRole("button", { name: "Confirm" })).toBeNull();
    expect(within(card).getByRole("button", { name: "Reject" })).toBeInTheDocument();
  });

  it("hides Still true always, and Retire from a contributor", async () => {
    fake.notes = [note({ id: 21, kind: "instruction", status: "confirmed", anchor: { kind: "project" } })];
    fake.permissions = CONTRIBUTOR;
    mount("/p/alpha/notes?filter=confirmed");
    const card = await screen.findByTestId("note-21");
    expect(within(card).queryByRole("button", { name: "Still true" })).toBeNull();
    expect(within(card).queryByRole("button", { name: "Retire" })).toBeNull();
    expect(within(card).getByRole("button", { name: "Revise" })).toBeInTheDocument();
  });

  it("gives an admin Confirm and Retire, and the kind only on a project note", async () => {
    fake.notes = [
      note({ id: 22, kind: "instruction", status: "confirmed", anchor: { kind: "project" } }),
      note({ id: 23, kind: "convention", anchor: { kind: "project" } }),
      note({ id: 24 }),
    ];
    mount("/p/alpha/notes?filter=confirmed");
    const card = await screen.findByTestId("note-22");
    expect(within(card).queryByRole("button", { name: "Still true" })).toBeNull();
    expect(within(card).getByRole("button", { name: "Retire" })).toBeInTheDocument();
    await userEvent.click(screen.getByTestId("filter-review"));
    const wide = await screen.findByTestId("note-23");
    await userEvent.click(within(wide).getByRole("button", { name: "Confirm" }));
    const kinds = within(within(wide).getByLabelText("Kind")).getAllByRole("option").map((o) => o.textContent);
    expect(kinds).toContain("Team instruction");
    const narrow = screen.getByTestId("note-24");
    await userEvent.click(within(narrow).getByRole("button", { name: "Confirm" }));
    const narrowKinds = within(within(narrow).getByLabelText("Kind")).getAllByRole("option").map((o) => o.textContent);
    expect(narrowKinds).not.toContain("Team instruction");
  });

  it("proposes a team instruction from the Notes page", async () => {
    fake.instructions = teamInstructions({ used_chars: 1240 });
    mount("/p/alpha/notes");
    await userEvent.click(await screen.findByRole("button", { name: "Propose a team instruction" }));
    const form = screen.getByTestId("propose-instruction");
    expect(within(form).queryByLabelText("Kind")).toBeNull();
    const text = within(form).getByLabelText("Note text");
    expect(text).toHaveAttribute("maxLength", "500");
    expect(form).toHaveTextContent("Claude Code follows this on every teammate's machine after an admin confirms it.");
    await waitFor(() => expect(within(form).getByTestId("instructions-used")).toHaveTextContent("1,240 of 4,000 characters used"));
    await userEvent.type(text, "Write each report as a short list.");
    await userEvent.click(within(form).getByRole("button", { name: "Propose note" }));
    await waitFor(() => expect(posts("/notes")).toHaveLength(1));
    expect(posts("/notes")[0].body).toEqual({
      body: "Write each report as a short list.",
      kind: "instruction",
      anchor: { kind: "project" },
    });
  });

  it("shows the Overview card with the list and the characters used", async () => {
    fake.instructions = teamInstructions({
      instructions: [{ id: 12, body: "Write your reports in STE.", confirmed_at: "2026-12-01T00:00:00Z" }],
      used_chars: 26,
      state: "pending",
      files: [
        { agent: "claude", path: ".claude/rules/whygraph-instructions.md", state: "pending", reason: null },
        { agent: "cursor", path: ".cursor/rules/whygraph-instructions.mdc", state: "ok", reason: null },
      ],
    });
    mount("/p/alpha");
    const card = await screen.findByTestId("instructions-card");
    await waitFor(() => expect(within(card).getByTestId("instructions-list")).toHaveTextContent("Write your reports in STE. (#12)"));
    expect(within(card).getByTestId("instructions-used")).toHaveTextContent("26 of 4,000 characters used");
    expect(within(card).getByTestId("instructions-file-claude")).toHaveTextContent(
      "Claude Code: .claude/rules/whygraph-instructions.md - gets the change at the next session start",
    );
    expect(within(card).getByTestId("instructions-file-cursor")).toHaveTextContent(
      "Cursor: .cursor/rules/whygraph-instructions.mdc - up to date",
    );
    expect(within(card).queryByTestId("instructions-warning")).toBeNull();
  });

  it("says when Cursor's pending file is read and shows a blocked file's reason", async () => {
    fake.instructions = teamInstructions({
      state: "blocked",
      reason: "git tracks .cursor/rules/whygraph-instructions.mdc",
      files: [
        { agent: "claude", path: ".claude/rules/whygraph-instructions.md", state: "pending", reason: null },
        { agent: "cursor", path: ".cursor/rules/whygraph-instructions.mdc", state: "blocked", reason: "git tracks it" },
      ],
    });
    mount("/p/alpha");
    const card = await screen.findByTestId("instructions-card");
    await waitFor(() => expect(within(card).getByTestId("instructions-file-cursor")).toHaveTextContent("cannot be updated (git tracks it)"));
    expect(within(card).getByTestId("instructions-file-claude")).toHaveTextContent("next session start");
  });

  it("says Cursor gets a pending change at its first file read or write", async () => {
    fake.instructions = teamInstructions({
      state: "pending",
      files: [{ agent: "cursor", path: ".cursor/rules/whygraph-instructions.mdc", state: "pending", reason: null }],
    });
    mount("/p/alpha");
    const card = await screen.findByTestId("instructions-card");
    await waitFor(() =>
      expect(within(card).getByTestId("instructions-file-cursor")).toHaveTextContent("first file read or write of the next chat"),
    );
  });

  it("warns on a blocked file and names the next step when empty", async () => {
    fake.instructions = teamInstructions({ state: "blocked", reason: "git tracks .claude/rules/whygraph-instructions.md" });
    mount("/p/alpha");
    const card = await screen.findByTestId("instructions-card");
    await waitFor(() =>
      expect(within(card).getByTestId("instructions-warning")).toHaveTextContent(
        "WhyGraph cannot update the instructions file: git tracks .claude/rules/whygraph-instructions.md",
      ),
    );
    expect(within(card).getByTestId("instructions-empty")).toHaveTextContent("No team instructions yet. Propose one on the Notes page.");
  });

  it("says when Claude Code is not set up, and points a linked project to the platform", async () => {
    fake.source = "platform";
    fake.instructions = teamInstructions({
      source: "platform",
      platform_url: "https://acme.wg.example.com",
      state: "off",
      reason: "No coding agent is set up for this project",
    });
    mount("/p/alpha");
    const card = await screen.findByTestId("instructions-card");
    await waitFor(() => expect(within(card).getByTestId("instructions-off")).toBeInTheDocument());
    expect(within(card).getByTestId("instructions-empty")).toHaveTextContent("Propose one from Claude Code or Cursor, or on the platform");
    expect(within(card).getByRole("link", { name: "open the platform" })).toHaveAttribute("href", "https://acme.wg.example.com");
  });
});
