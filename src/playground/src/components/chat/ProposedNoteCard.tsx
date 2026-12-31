import { useState } from "react";
import { Link } from "@tanstack/react-router";
import { useIsMutating, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError, type ChatDraft, type ChatDraftOutcome } from "../../api";
import { errorMessage } from "../../lib/apiErrors";
import { useActiveSessionId } from "../../lib/nav";
import {
  KIND_LABEL,
  NOTE_BODY_MAX,
  PREFERENCE_MAX,
  STATUS_LABEL,
  anchorText,
  isProjectWide,
  proposedDraftId,
  proposedNoteId,
  useInvalidateNotes,
  useViewerUid,
} from "../../lib/notes";
import { useProjectCan } from "../../lib/permissions";
import { useProjectApi, useProjectKey, useProjectQuery, useSlug } from "../../lib/project";
import { Badge } from "../ui/badge";
import { Button } from "../ui/button";
import { Textarea } from "../ui/textarea";
import { ErrorState } from "../state/ErrorState";

const BOX = "my-1.5 flex flex-col gap-2 rounded-md border border-border bg-background p-3 text-sm";
const LINE = "my-1.5 rounded-md border border-border p-3 text-xs text-muted-foreground";

/**
 * The card under a `propose_note` or `suggest_preference` tool call. A result that starts with a
 * `draft_uid` is a private suggestion (`GET /chat/drafts/{uid}`); one that starts with a `note_id`
 * (old chats, and a note that already existed) is that note. Neither is built from the streamed
 * result (the stream cuts results at 2,000 characters) or the assistant's text, and both refetch
 * after every action, so a reloaded session shows the current state.
 */
export function ProposedNoteCard({ result }: { result: string | undefined }) {
  const draftUid = proposedDraftId(result);
  if (draftUid !== null) return <DraftCard uid={draftUid} />;
  const noteId = proposedNoteId(result);
  // A spent budget or an error carries no id: nothing to show.
  if (noteId === null) return null;
  return <Card noteId={noteId} />;
}

const isGone = (e: unknown) => e instanceof ApiError && e.status === 404 && e.code === "not_found";

/** A private suggestion: open, saved or dismissed. */
function DraftCard({ uid }: { uid: string }) {
  const api = useProjectApi();
  const key = useProjectKey();
  const client = useQueryClient();
  const canChat = useProjectCan("project.chat");
  const invalidateNotes = useInvalidateNotes();
  const [editing, setEditing] = useState<string | null>(null);
  const draftKey = key("chat", "draft", uid);
  const mutationKey = key("chat", "draft-action", uid);

  const query = useProjectQuery(["chat", "draft", uid], (a) => a.chatDraft(uid), { retry: false });
  // Save and confirm are one mutation: the card remounts when the reply ends, and a second
  // step left to the old instance would be lost. The remounted card sees it is running.
  const running = useIsMutating({ mutationKey }) > 0;
  const act = useMutation({
    mutationKey,
    mutationFn: async (what: { dismiss: true } | { dismiss: false; body?: string }) => {
      if (what.dismiss) {
        client.setQueryData<ChatDraft>(draftKey, await api.dismissChatDraft(uid));
        return;
      }
      let saved = await api.saveChatDraft(uid, what.body);
      const { note_id: noteId, outcome } = saved;
      if (
        saved.kind === "note" &&
        noteId != null &&
        (outcome === "created" || outcome === "own_pending") &&
        saved.note_status === "proposed"
      ) {
        try {
          await api.confirmNote(noteId, {});
          saved = { ...saved, note_status: "confirmed" };
        } catch (e) {
          // The note is saved either way. The note card says why it still waits.
          client.setQueryData(key("chat", "confirm-problem", noteId), e);
        }
      }
      client.setQueryData<ChatDraft>(draftKey, saved);
    },
    onSettled: () => {
      void client.invalidateQueries({ queryKey: draftKey });
      void client.invalidateQueries({ queryKey: key("chat", "preferences") });
      void invalidateNotes();
    },
  });

  if (isGone(query.error) || isGone(act.error))
    return (
      <div className={LINE} data-testid="draft-card-gone">
        This suggestion is no longer available.
      </div>
    );
  if (query.isLoading)
    return (
      <div className={LINE} data-testid="note-card-loading">
        Loading the suggestion…
      </div>
    );
  if (!query.data)
    return (
      <div className="my-1.5">
        <ErrorState size="inline" error={query.error} onRetry={() => void query.refetch()} />
      </div>
    );

  const draft = query.data;
  if (draft.status === "dismissed")
    return (
      <div className={LINE} data-testid="draft-card-dismissed">
        Suggestion dismissed. Nothing was saved.
      </div>
    );
  if (draft.status === "saved") {
    if (draft.kind === "preference")
      return (
        <div className={LINE} data-testid="draft-card-remembered">
          Remembered for you. Change it under Preferences.
        </div>
      );
    if (draft.note_id == null || !draft.note_status)
      return <div className={LINE}>The note this was saved as no longer exists.</div>;
    return <Card noteId={draft.note_id} saved={draft.outcome} />;
  }

  const note = draft.note;
  const text = note?.body ?? draft.body ?? "";
  const pending = act.isPending || running;
  const save = () => {
    const edited = editing?.trim();
    act.mutate({ dismiss: false, body: edited === undefined || edited === text ? undefined : edited });
  };

  return (
    <div className={BOX} data-testid="draft-card">
      <div className="flex flex-wrap items-center gap-1.5">
        <Badge variant="brand">{note ? "Suggested note" : "Suggested preference"}</Badge>
        {note && <Badge variant="secondary">{KIND_LABEL[note.kind]}</Badge>}
      </div>
      {editing === null ? (
        <p className="whitespace-pre-wrap break-words" data-testid="draft-card-body">
          {text}
        </p>
      ) : (
        <Textarea
          aria-label={note ? "Note text" : "Preference text"}
          autoFocus
          maxLength={note ? NOTE_BODY_MAX : PREFERENCE_MAX}
          value={editing}
          onChange={(e) => setEditing(e.target.value)}
        />
      )}
      {note && (
        <>
          <div className="break-all font-mono text-xs text-muted-foreground">{anchorText(note.anchor)}</div>
          {note.refs.length > 0 && (
            <div className="break-all font-mono text-xs text-muted-foreground">{note.refs.join(", ")}</div>
          )}
          {note.basis === "not_checked" && <p className="text-xs text-warning">Not checked against the code</p>}
          {note.replaces && (
            <div className="rounded-sm border border-border px-2 py-1 text-xs text-muted-foreground">
              <p className="font-medium">Replaces note #{note.replaces.id}</p>
              <p className="whitespace-pre-wrap break-words">{note.replaces.body}</p>
            </div>
          )}
        </>
      )}
      <p className="text-xs text-muted-foreground">Only you can see this.</p>
      {canChat && (
        <div className="flex flex-wrap items-center gap-2">
          <Button size="sm" disabled={pending || (editing !== null && !editing.trim())} onClick={save}>
            {note ? "Save for the team" : "Remember for me"}
          </Button>
          <Button size="sm" variant="outline" disabled={pending} onClick={() => setEditing(editing === null ? text : null)}>
            {editing === null ? "Edit" : "Cancel edit"}
          </Button>
          <Button size="sm" variant="ghost" disabled={pending} onClick={() => act.mutate({ dismiss: true })}>
            Not now
          </Button>
        </div>
      )}
      {act.isError && <ErrorState size="inline" error={act.error} />}
    </div>
  );
}

/**
 * A note that exists. `saved` is set when the card was reached through the viewer's own draft: then
 * the note is theirs when they proposed it, whatever chat its origin names (a branched chat keeps
 * the source chat's draft).
 */
function Card({ noteId, saved }: { noteId: number; saved?: ChatDraftOutcome }) {
  const api = useProjectApi();
  const slug = useSlug();
  const session = useActiveSessionId();
  const viewer = useViewerUid();
  const canChat = useProjectCan("project.chat");
  const invalidate = useInvalidateNotes();
  const mayConfigure = useProjectCan("project.configure");
  const [refused, setRefused] = useState(false);
  const key = useProjectKey();
  // What the confirm that followed a draft's save answered; filled by `DraftCard`, never fetched.
  const problem = useQuery<unknown>({
    queryKey: key("chat", "confirm-problem", noteId),
    queryFn: () => null,
    enabled: false,
  }).data;
  const problemCode = problem instanceof ApiError ? problem.code : undefined;
  const needsSecond = refused || (saved !== undefined && problemCode === "note_needs_second_confirmer");

  const query = useProjectQuery(["notes", "one", noteId], (a) => a.note(noteId), { retry: false });
  const act = useMutation({
    mutationFn: (what: "confirm" | "discard") =>
      what === "confirm" ? api.confirmNote(noteId, {}) : api.retireNote(noteId, "rejected"),
    onSuccess: () => void invalidate(),
    onError: (e) => {
      if (e instanceof ApiError && e.code === "note_needs_second_confirmer") setRefused(true);
      void invalidate();
    },
  });

  if (query.isLoading)
    return (
      <div className="my-1.5 rounded-md border border-border p-3 text-xs text-muted-foreground" data-testid="note-card-loading">
        Loading the proposed note…
      </div>
    );
  if (query.isError || !query.data)
    return (
      <div className="my-1.5">
        <ErrorState size="inline" error={query.error} onRetry={() => void query.refetch()} />
      </div>
    );

  const note = query.data;
  const fromHere = saved !== undefined || (session !== null && note.origin === `chat:${session}`);
  const own = !!viewer && note.proposed_by === viewer && fromHere;
  const proposed = note.status === "proposed";
  const wide = isProjectWide(note) || needsSecond;
  // A wide note needs another person, or (on a card reached through a draft) a project admin.
  // `own_other` is a note the viewer did not read on the draft card, so it goes to Review.
  const noConfirm = saved === "own_other" || (wide && !(saved !== undefined && mayConfigure && !needsSecond));
  const review = (
    <Link
      to="/p/$slug/notes"
      params={{ slug }}
      search={{ id: note.id }}
      className="text-primary-text underline-offset-4 hover:underline"
    >
      Review
    </Link>
  );

  return (
    <div className="my-1.5 flex flex-col gap-2 rounded-md border border-border bg-background p-3 text-sm" data-testid="note-card">
      <div className="flex flex-wrap items-center gap-1.5">
        <Badge variant={note.status === "confirmed" ? "success" : proposed ? "brand" : "outline"}>
          {STATUS_LABEL[note.status]}
        </Badge>
        <Badge variant="secondary">{KIND_LABEL[note.kind]}</Badge>
        <span className="text-xs text-muted-foreground">Note #{note.id}</span>
      </div>
      {saved === "confirmed" && <p className="text-xs text-muted-foreground">Already saved as note #{note.id}.</p>}
      {/* Text only, and the whole body. */}
      <p className="whitespace-pre-wrap break-words" data-testid="note-card-body">
        {note.body}
      </p>
      <div className="break-all font-mono text-xs text-muted-foreground">{anchorText(note.anchor)}</div>
      {wide && (
        <p className="text-xs text-muted-foreground" data-testid="note-card-scope">
          {note.kind === "instruction"
            ? "Claude Code follows this in every session"
            : "Applies to the whole project: shown at the start of every agent session once confirmed."}
        </p>
      )}
      {own && (
        <p className="text-xs text-muted-foreground">The assistant wrote this. Confirm only what you said or know is true.</p>
      )}
      {!own && proposed && (
        <p className="text-xs text-muted-foreground" data-testid="note-card-foreign">
          Already proposed by {note.proposed_by_name ?? "another member"}.
        </p>
      )}
      <p className="text-xs text-muted-foreground">Everyone who can open this project can see it.</p>
      {canChat && (
        <div className="flex flex-wrap items-center gap-2">
          {own && !noConfirm && (
            <Button size="sm" disabled={!proposed || act.isPending} onClick={() => act.mutate("confirm")}>
              Confirm
            </Button>
          )}
          {own && (
            <Button size="sm" variant="outline" disabled={!proposed || act.isPending} onClick={() => act.mutate("discard")}>
              Discard
            </Button>
          )}
          {((own && noConfirm) || (!own && proposed)) && review}
        </div>
      )}
      {saved !== undefined && needsSecond && proposed && (
        <p className="text-xs text-warning" data-testid="note-card-second">
          {errorMessage(new ApiError(403, "", "note_needs_second_confirmer"))}
        </p>
      )}
      {saved !== undefined && proposed && !needsSecond && !act.isError && !!problem && problemCode !== "note_state" && (
        <ErrorState size="inline" error={problem} />
      )}
      {act.isError && !needsSecond && <ErrorState size="inline" error={act.error} />}
    </div>
  );
}
