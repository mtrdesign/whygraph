import { useState, type ReactNode } from "react";
import { useMutation } from "@tanstack/react-query";
import type { NoteAnchor, NoteKind } from "../../api";
import { KIND_LABEL, NOTE_BODY_MAX, NOTE_KINDS, useInvalidateNotes } from "../../lib/notes";
import { useProjectApi } from "../../lib/project";
import { Button } from "../ui/button";
import { Textarea } from "../ui/textarea";
import { ErrorState } from "../state/ErrorState";
import { nativeSelect } from "../portal/Field";
import { CheckFields, NO_CHECK, checkOf, draftProblem } from "./CheckFields";

/**
 * Proposes a note on `anchor`. A human proposal still waits for a confirm (its own or another member's).
 * `kind` fixes the kind (no kind select): the Notes page's team-instruction form passes `instruction`,
 * with `maxLength` 500, its own button label and a `hint` under the text.
 */
export function AddNoteForm({
  anchor,
  kind: fixedKind,
  maxLength = NOTE_BODY_MAX,
  label = "Add note",
  placeholder = "A decision, constraint, gotcha or convention the code does not show",
  hint = "Everyone who can open this project can see it.",
}: {
  anchor: NoteAnchor;
  kind?: NoteKind;
  maxLength?: number;
  label?: string;
  placeholder?: string;
  hint?: ReactNode;
}) {
  const api = useProjectApi();
  const invalidate = useInvalidateNotes();
  const [body, setBody] = useState("");
  const [chosenKind, setKind] = useState<NoteKind>("decision");
  const kind = fixedKind ?? chosenKind;
  const [open, setOpen] = useState(false);
  const [check, setCheck] = useState(NO_CHECK);
  const [existing, setExisting] = useState<number | null>(null);

  const withCheck = kind === "constraint" && check.kind !== "";
  const problem = withCheck ? draftProblem(check) : null;
  const add = useMutation({
    mutationFn: () =>
      api.proposeNote({
        body: body.trim(),
        kind,
        anchor,
        ...(kind === "constraint" && check.kind !== "" ? { check: checkOf(check) ?? undefined } : {}),
      }),
    onSuccess: (note) => {
      setExisting(note.duplicate ? note.id : null);
      setBody("");
      setCheck(NO_CHECK);
      setOpen(false);
      void invalidate();
    },
  });

  if (!open) {
    return (
      <div className="flex flex-col gap-2">
        <Button size="sm" variant="outline" className="self-start" onClick={() => setOpen(true)}>
          {label}
        </Button>
        {existing !== null && (
          <p className="text-xs text-muted-foreground" data-testid="note-duplicate">
            That note already exists as note #{existing}.
          </p>
        )}
      </div>
    );
  }
  return (
    <form
      className="flex flex-col gap-2"
      data-testid="add-note-form"
      onSubmit={(e) => {
        e.preventDefault();
        add.mutate();
      }}
    >
      <Textarea
        aria-label="Note text"
        placeholder={placeholder}
        value={body}
        maxLength={maxLength}
        onChange={(e) => setBody(e.target.value)}
      />
      {fixedKind === undefined && (
        <select aria-label="Kind" className={nativeSelect("w-40")} value={kind} onChange={(e) => setKind(e.target.value as NoteKind)}>
          {NOTE_KINDS.map((k) => (
            <option key={k} value={k}>
              {KIND_LABEL[k]}
            </option>
          ))}
        </select>
      )}
      {kind === "constraint" && <CheckFields value={check} onChange={setCheck} />}
      <div className="text-xs text-muted-foreground">{hint}</div>
      <div className="flex gap-2">
        <Button size="sm" type="submit" disabled={add.isPending || body.trim().length === 0 || (withCheck && problem !== null)}>
          Propose note
        </Button>
        <Button size="sm" type="button" variant="ghost" onClick={() => setOpen(false)}>
          Cancel
        </Button>
      </div>
      {add.isError && <ErrorState size="inline" error={add.error} />}
    </form>
  );
}
