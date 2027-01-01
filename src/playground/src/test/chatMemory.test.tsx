import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { RouterProvider, createMemoryHistory, createRootRoute, createRoute, createRouter } from "@tanstack/react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ChatDraft, ChatPreference, Note } from "../api";
import { MessageBubble, type AssistantTurn } from "../components/chat/MessageBubble";
import { MessageThread } from "../components/chat/MessageThread";
import { PreferencesDialog } from "../components/chat/PreferencesDialog";
import { proposedDraftId } from "../lib/notes";
import { PROJECT_ACTIONS } from "../lib/permissions";
import { ProjectProvider } from "../lib/project";
import { parseSearch, stringifySearch } from "../router";
import { ThemeProvider } from "../theme";

const VIEWER = "u1";
const UID = "0f1e2d3c-0000-4000-8000-000000000001";
const BASE = "/api/projects/alpha";

interface Call {
  url: string;
  method: string;
  body: unknown;
}

let calls: Call[];
let permissions: string[];
/** `null`: the draft answers 404. */
let draft: ChatDraft | null;
/** What saving the draft answers with, merged over it. */
let saved: Partial<ChatDraft>;
let note: Note;
let confirmError: { status: number; code: string } | null;
let preferences: ChatPreference[];
let limit: number;
let messages: Record<string, unknown>[];
let rateError: boolean;
let sendRefused: boolean;

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

function msg(id: number, role: string, content: string, over: Record<string, unknown> = {}) {
  return {
    id,
    role,
    content,
    tool_calls: [],
    tool_call_id: null,
    input_tokens: null,
    output_tokens: null,
    provider: "openai",
    model: "gpt",
    error: null,
    created_at: "2026-10-01T00:00:00Z",
    ...over,
  };
}

function noteDraft(over: Partial<ChatDraft> = {}): ChatDraft {
  return {
    draft_uid: UID,
    kind: "note",
    status: "open",
    created_at: "2026-10-01T00:00:00Z",
    note: {
      body: "Retries stop at 2.",
      kind: "constraint",
      anchor: { kind: "path", path: "src/net.py" },
      refs: ["#12"],
      basis: "supported",
      replaces: null,
    },
    ...over,
  };
}

const prefDraft = (): ChatDraft => ({
  draft_uid: UID,
  kind: "preference",
  status: "open",
  created_at: "2026-10-01T00:00:00Z",
  body: "Answer in Bulgarian.",
});

const pref = (id: number, body: string, enabled = true): ChatPreference => ({
  id,
  body,
  enabled,
  created_at: "2026-10-01T00:00:00Z",
  updated_at: "2026-10-01T00:00:00Z",
});

function fakeFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const url = new URL(String(input), "http://127.0.0.1:8765").pathname;
  const method = init?.method ?? "GET";
  const body = init?.body ? JSON.parse(String(init.body)) : undefined;
  calls.push({ url, method, body });
  const reply = (r: Response) => Promise.resolve(r);
  if (url === "/api/portal/state")
    return reply(
      json({
        mode: "local",
        setup_complete: true,
        user: { uid: VIEWER, display_name: "Ada", role: "owner" },
        port: 8765,
        shared_folders: [],
        usage: null,
      }),
    );
  if (url === BASE) return reply(json({ slug: "alpha", permissions, llm_block: null }));
  const rest = url.slice(BASE.length);
  if (rest === "/chat/providers")
    return reply(json([{ provider: "openai", configured: true, default_model: "gpt", default: true }]));
  if (rest === "/chat/modes")
    return reply(
      json({ default: "engineer", modes: [{ id: "engineer", label: "Engineer", description: "", starters: [] }] }),
    );
  if (rest === "/chat/sessions") return reply(json([]));
  if (rest === "/chat/sessions/7")
    return reply(json({ id: 7, title: "t", provider: "openai", model: "gpt", created_at: "", updated_at: "", messages }));
  if (rest.endsWith("/feedback")) {
    if (rateError) return reply(json({ error: "no" }, 500));
    if (method === "DELETE") return reply(new Response(null, { status: 204 }));
    messages = messages.map((m) =>
      m.role === "assistant" && rest.includes(`/messages/${m.id}/`)
        ? { ...m, rating: body.rating, rating_reason: body.reason, rating_comment: body.comment }
        : m,
    );
    return reply(json({}));
  }
  if (rest === "/chat/sessions/7/messages")
    return reply(
      sendRefused
        ? json({ detail: "budget", code: "budget_exceeded", scope: "project" }, 403)
        : new Response('data: {"type":"done","message_id":9}\n\n', {
            headers: { "content-type": "text/event-stream" },
          }),
    );
  if (rest.startsWith("/chat/drafts/")) {
    if (!draft) return reply(json({ error: "gone", code: "not_found" }, 404));
    if (rest.endsWith("/save")) {
      draft = { ...draft, status: "saved", note: undefined, body: undefined, ...saved };
    }
    if (rest.endsWith("/dismiss")) draft = { ...draft, status: "dismissed", note: undefined, body: undefined };
    return reply(json(draft));
  }
  if (rest === `/notes/${note.id}`) return reply(json(note));
  if (rest === `/notes/${note.id}/confirm`) {
    if (confirmError) return reply(json({ error: "x", code: confirmError.code }, confirmError.status));
    note = { ...note, status: "confirmed" };
    return reply(json(note));
  }
  if (rest === "/chat/preferences") {
    if (method === "POST") {
      const row = pref(preferences.length + 1, body.body);
      preferences = [...preferences, row];
      return reply(json(row));
    }
    return reply(json({ preferences, limit }));
  }
  const one = /^\/chat\/preferences\/(\d+)$/.exec(rest);
  if (one) {
    const id = Number(one[1]);
    if (method === "DELETE") {
      preferences = preferences.filter((p) => p.id !== id);
      return reply(new Response(null, { status: 204 }));
    }
    preferences = preferences.map((p) => (p.id === id ? { ...p, ...body } : p));
    return reply(json(preferences.find((p) => p.id === id)));
  }
  return reply(json({ error: "unhandled" }, 500));
}

async function renderIn(ui: React.ReactNode) {
  // The app's own retry default: a query that must not retry has to say so.
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: 1, retryDelay: 0 } } });
  const root = createRootRoute();
  const page = createRoute({
    getParentRoute: () => root,
    path: "/p/$slug/chat/{-$id}",
    component: () => <ProjectProvider slug="alpha">{ui}</ProjectProvider>,
  });
  const router = createRouter({
    routeTree: root.addChildren([page]),
    history: createMemoryHistory({ initialEntries: ["/p/alpha/chat/7"] }),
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

function toolTurn(name: string, result: string): AssistantTurn {
  return {
    kind: "assistant",
    segments: [""],
    activityGroups: [[{ id: "t1", name, arguments: {}, result, running: false }]],
  };
}

const draftResult = (kind: string) => `{"draft_uid": "${UID}", "kind": "${kind}", "status": "open", "note": {"body": "cut`;

const noteCard = () => renderIn(<MessageBubble turn={toolTurn("propose_note", draftResult("note"))} />);
const prefCard = () => renderIn(<MessageBubble turn={toolTurn("suggest_preference", draftResult("preference"))} />);

const posts = (suffix: string) => calls.filter((c) => c.method === "POST" && c.url.endsWith(suffix));

beforeEach(() => {
  calls = [];
  permissions = PROJECT_ACTIONS;
  draft = noteDraft();
  saved = { outcome: "created", note_id: 42, note_status: "proposed" };
  note = {
    id: 42,
    kind: "constraint",
    body: "Retries stop at 2.",
    status: "proposed",
    anchor: { kind: "path", path: "src/net.py" },
    anchor_state: "current",
    source: "chat",
    // Another chat: a branched chat keeps the source chat's draft.
    origin: "chat:3",
    proposed_by: VIEWER,
    proposed_at: "2026-10-01T00:00:00Z",
  };
  confirmError = null;
  preferences = [];
  limit = 20;
  messages = [msg(1, "user", "how many retries?"), msg(2, "assistant", "Three.")];
  rateError = false;
  sendRefused = false;
  window.localStorage.clear();
  vi.stubGlobal("matchMedia", vi.fn(() => ({ matches: false, addEventListener() {}, removeEventListener() {} })));
  vi.stubGlobal("fetch", vi.fn(fakeFetch));
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("draft card: note", () => {
  it("reads the draft uid from the first 100 characters of the result", () => {
    expect(proposedDraftId(draftResult("note"))).toBe(UID);
    expect(proposedDraftId('{"note_id": 4}')).toBeNull();
    expect(proposedDraftId(`${" ".repeat(100)}{"draft_uid": "${UID}"}`)).toBeNull();
    expect(proposedDraftId(undefined)).toBeNull();
  });

  it("shows the whole open draft as private", async () => {
    draft = noteDraft();
    draft.note!.basis = "not_checked";
    draft.note!.replaces = { ...note, id: 5, body: "Retries stop at 5." };
    await noteCard();
    const card = await screen.findByTestId("draft-card");
    for (const text of [
      "Retries stop at 2.",
      "Constraint",
      "src/net.py",
      "#12",
      "Only you can see this.",
      "Not checked against the code",
      "Replaces note #5",
      "Retries stop at 5.",
    ])
      expect(card).toHaveTextContent(text);
    for (const name of ["Save for the team", "Edit", "Not now"])
      expect(within(card).getByRole("button", { name })).toBeEnabled();
  });

  it("saves, then confirms, and shows the note as the viewer's own", async () => {
    await noteCard();
    await userEvent.click(await screen.findByRole("button", { name: "Save for the team" }));
    const card = await screen.findByTestId("note-card");
    await waitFor(() => expect(within(card).getByText("Confirmed")).toBeInTheDocument());
    expect(card).toHaveTextContent("The assistant wrote this.");
    expect(calls.filter((c) => c.method === "POST").map((c) => [c.url.slice(BASE.length), c.body])).toEqual([
      [`/chat/drafts/${UID}/save`, {}],
      ["/notes/42/confirm", {}],
    ]);
  });

  it("sends edited text with the save", async () => {
    await noteCard();
    await userEvent.click(await screen.findByRole("button", { name: "Edit" }));
    const box = screen.getByLabelText("Note text");
    await userEvent.clear(box);
    expect(screen.getByRole("button", { name: "Save for the team" })).toBeDisabled();
    await userEvent.type(box, "Retries stop at 4.");
    await userEvent.click(screen.getByRole("button", { name: "Save for the team" }));
    await waitFor(() => expect(posts("/save")[0]?.body).toEqual({ body: "Retries stop at 4." }));
  });

  it("shows Review and the reason when another person has to confirm", async () => {
    permissions = ["project.read", "project.chat"];
    confirmError = { status: 403, code: "note_needs_second_confirmer" };
    await noteCard();
    await userEvent.click(await screen.findByRole("button", { name: "Save for the team" }));
    const card = await screen.findByTestId("note-card");
    expect(within(card).getByTestId("note-card-second")).toHaveTextContent("another member or a project admin");
    expect(within(card).getByRole("link", { name: "Review" })).toBeInTheDocument();
    expect(within(card).queryByRole("button", { name: "Confirm" })).toBeNull();
  });

  it("refetches and shows the current status on note_state", async () => {
    confirmError = { status: 409, code: "note_state" };
    await noteCard();
    await screen.findByTestId("draft-card");
    note = { ...note, status: "retired" };
    await userEvent.click(screen.getByRole("button", { name: "Save for the team" }));
    const card = await screen.findByTestId("note-card");
    expect(await within(card).findByText("Retired")).toBeInTheDocument();
    expect(within(card).queryByRole("alert")).toBeNull();
  });

  it.each([
    ["admin", PROJECT_ACTIONS, true],
    ["member", ["project.read", "project.chat"], false],
  ])("offers Confirm on a waiting project-wide note to a project %s only if allowed", async (_who, actions, may) => {
    permissions = actions as string[];
    note = { ...note, anchor: { kind: "project" } };
    draft = { ...noteDraft(), status: "saved", note: undefined, outcome: "own_pending", note_id: 42, note_status: "proposed" };
    await noteCard();
    const card = await screen.findByTestId("note-card");
    await waitFor(() => expect(within(card).queryByRole("button", { name: "Confirm" }) !== null).toBe(may));
    expect(within(card).queryByRole("link", { name: "Review" }) !== null).toBe(!may);
  });

  it.each([
    ["confirmed", "confirmed", VIEWER, "Already saved as note #42."],
    ["own_other", "proposed", VIEWER, "The assistant wrote this."],
    ["other_pending", "proposed", "u2", "Already proposed by another member."],
  ] as const)("does not confirm a %s outcome", async (outcome, status, by, text) => {
    note = { ...note, status, proposed_by: by };
    saved = { outcome, note_id: 42, note_status: status };
    await noteCard();
    await userEvent.click(await screen.findByRole("button", { name: "Save for the team" }));
    const card = await screen.findByTestId("note-card");
    expect(card).toHaveTextContent(text);
    expect(posts("/confirm")).toHaveLength(0);
    expect(within(card).queryByRole("button", { name: "Confirm" })?.hasAttribute("disabled") ?? true).toBe(true);
    expect(within(card).queryByRole("link", { name: "Review" }) !== null).toBe(outcome !== "confirmed");
  });

  it("says when the saved note is gone", async () => {
    draft = { ...noteDraft(), status: "saved", note: undefined, outcome: "created", note_id: 42, note_status: null };
    await noteCard();
    expect(await screen.findByText("The note this was saved as no longer exists.")).toBeInTheDocument();
  });

  it("is one muted line once dismissed", async () => {
    await noteCard();
    await userEvent.click(await screen.findByRole("button", { name: "Not now" }));
    expect(await screen.findByTestId("draft-card-dismissed")).toHaveTextContent("Suggestion dismissed.");
    expect(posts("/dismiss")).toHaveLength(1);
  });

  it("says a suggestion of a deleted chat is gone, without Retry or a second request", async () => {
    draft = null;
    await noteCard();
    expect(await screen.findByTestId("draft-card-gone")).toHaveTextContent("This suggestion is no longer available.");
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(calls.filter((c) => c.url.includes("/drafts/"))).toHaveLength(1);
  });

  it("hides the actions from someone who cannot chat", async () => {
    permissions = ["project.read"];
    await noteCard();
    const card = await screen.findByTestId("draft-card");
    await waitFor(() => expect(within(card).queryByRole("button")).toBeNull());
  });
});

describe("draft card: preference", () => {
  beforeEach(() => {
    draft = prefDraft();
    saved = { outcome: "created", preference_id: 1 };
  });

  it("is remembered, edited first when wanted", async () => {
    await prefCard();
    const card = await screen.findByTestId("draft-card");
    expect(card).toHaveTextContent("Only you can see this.");
    await userEvent.click(within(card).getByRole("button", { name: "Edit" }));
    await userEvent.type(screen.getByLabelText("Preference text"), " Briefly.");
    await userEvent.click(screen.getByRole("button", { name: "Remember for me" }));
    expect(await screen.findByTestId("draft-card-remembered")).toHaveTextContent("Remembered for you.");
    expect(posts("/save")[0].body).toEqual({ body: "Answer in Bulgarian. Briefly." });
    expect(posts("/confirm")).toHaveLength(0);
  });

  it("can be dismissed", async () => {
    await prefCard();
    await userEvent.click(await screen.findByRole("button", { name: "Not now" }));
    expect(await screen.findByTestId("draft-card-dismissed")).toBeInTheDocument();
  });

  it("can be gone", async () => {
    draft = null;
    await prefCard();
    expect(await screen.findByTestId("draft-card-gone")).toBeInTheDocument();
  });
});

describe("Preferences dialog", () => {
  const open = async () => {
    await renderIn(<PreferencesDialog />);
    await userEvent.click(await screen.findByRole("button", { name: "Preferences" }));
    return screen.findByRole("dialog");
  };

  it("says how to add the first one, and adds it", async () => {
    const dialog = await open();
    expect(await within(dialog).findByText("No preferences yet")).toBeInTheDocument();
    expect(dialog).toHaveTextContent("private to you, apply in this project only, and are sent to the AI provider");
    const box = within(dialog).getByLabelText("New preference");
    expect(box).toHaveAttribute("maxlength", "200");
    await userEvent.type(box, "Keep it short.{Enter}");
    expect(await within(dialog).findByText("Keep it short.")).toBeInTheDocument();
    expect(within(dialog).getByTestId("preference-count")).toHaveTextContent("1 of 20");
  });

  it("switches, edits and deletes after asking", async () => {
    preferences = [pref(1, "Keep it short.")];
    const dialog = await open();
    await userEvent.click(await within(dialog).findByRole("switch"));
    await waitFor(() => expect(preferences[0].enabled).toBe(false));
    await userEvent.click(within(dialog).getByRole("button", { name: "Edit preference: Keep it short." }));
    const box = within(dialog).getByLabelText("Edit preference");
    await userEvent.clear(box);
    await userEvent.type(box, "Be brief.{Enter}");
    expect(await within(dialog).findByText("Be brief.")).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole("button", { name: "Delete preference: Be brief." }));
    expect(preferences).toHaveLength(1);
    await userEvent.click(await screen.findByRole("button", { name: "Delete" }));
    await waitFor(() => expect(preferences).toHaveLength(0));
  });

  it("stops adding at the limit", async () => {
    limit = 2;
    preferences = [pref(1, "a"), pref(2, "b")];
    const dialog = await open();
    expect(await within(dialog).findByTestId("preference-count")).toHaveTextContent("2 of 2. Delete one to add another.");
    expect(within(dialog).getByLabelText("New preference")).toBeDisabled();
    expect(within(dialog).getByRole("button", { name: "Add" })).toBeDisabled();
  });
});

describe("thumbs down to correction", () => {
  const correct = async (text: string) => {
    await userEvent.click(await screen.findByRole("button", { name: "Bad answer" }));
    await userEvent.click(screen.getByRole("button", { name: "Wrong" }));
    await userEvent.type(screen.getByLabelText("What is correct?"), text);
    await userEvent.click(screen.getByRole("button", { name: "Send as correction" }));
  };

  it("rates, refetches the transcript, then sends", async () => {
    await renderIn(<MessageThread sessionId={7} />);
    await screen.findByText("Three.");
    calls = [];
    await correct("It is 2.");
    await waitFor(() => expect(posts("/sessions/7/messages")).toHaveLength(1));
    expect(posts("/sessions/7/messages")[0].body).toEqual({ content: "Correction to your last answer: It is 2." });
    const order = calls
      .map((c) => `${c.method} ${c.url.slice(BASE.length)}`)
      .filter((c) => c.includes("/chat/sessions/7"));
    expect(order.slice(0, 3)).toEqual([
      "PUT /chat/sessions/7/messages/2/feedback",
      "GET /chat/sessions/7",
      "POST /chat/sessions/7/messages",
    ]);
    expect(calls.find((c) => c.method === "PUT")?.body).toEqual({ rating: -1, reason: "wrong", comment: "It is 2." });
  });

  it("keeps the panel and sends nothing when the rating fails", async () => {
    rateError = true;
    await renderIn(<MessageThread sessionId={7} />);
    await correct("It is 2.");
    expect(await screen.findByText("Couldn't save the rating.")).toBeInTheDocument();
    expect(screen.getByLabelText("What is correct?")).toHaveValue("It is 2.");
    expect(posts("/sessions/7/messages")).toHaveLength(0);
  });

  it("keeps the text in the rating after a refused send", async () => {
    sendRefused = true;
    await renderIn(<MessageThread sessionId={7} />);
    await correct("It is 2.");
    expect(await screen.findByTestId("chat-budget-notice")).toBeInTheDocument();
    await userEvent.click(await screen.findByRole("button", { name: "Bad answer" }));
    // Nothing can be sent now, so the panel is the plain rating one, with the text kept.
    expect(screen.getByLabelText("What went wrong (optional)")).toHaveValue("It is 2.");
    expect(screen.queryByRole("button", { name: "Send as correction" })).toBeNull();
  });

  it("offers no correction on an older reply", async () => {
    messages = [...messages, msg(3, "user", "and timeouts?"), msg(4, "assistant", "Ten seconds.")];
    await renderIn(<MessageThread sessionId={7} />);
    await screen.findByText("Ten seconds.");
    const [older] = screen.getAllByRole("button", { name: "Bad answer" });
    await userEvent.click(older);
    await userEvent.click(screen.getByRole("button", { name: "Wrong" }));
    expect(screen.getByLabelText("What went wrong (optional)")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Send as correction" })).toBeNull();
  });
});
