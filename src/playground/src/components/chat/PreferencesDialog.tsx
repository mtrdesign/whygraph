import { useState, type FormEvent } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { PencilIcon, SlidersHorizontalIcon, Trash2Icon } from "lucide-react";
import type { ChatPreference } from "../../api";
import { errorMessage } from "../../lib/apiErrors";
import { PREFERENCE_MAX } from "../../lib/notes";
import { useProjectApi, useProjectKey, useProjectQuery } from "../../lib/project";
import { ConfirmDialog } from "../portal/ConfirmDialog";
import { EmptyState } from "../state/EmptyState";
import { ErrorState } from "../state/ErrorState";
import { QueryState } from "../state/QueryState";
import { Button } from "../ui/button";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, DialogTrigger } from "../ui/dialog";
import { Input } from "../ui/input";
import { Skeleton } from "../ui/skeleton";
import { Switch } from "../ui/switch";

/** The Chat header's Preferences button and its dialog: the viewer's own preferences in this project. */
export function PreferencesDialog() {
  const [open, setOpen] = useState(false);
  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger render={<Button variant="ghost" size="sm" aria-label="Preferences" title="Preferences" />}>
        <SlidersHorizontalIcon />
        <span className="max-sm:hidden">Preferences</span>
      </DialogTrigger>
      <DialogContent className="max-h-[90vh] overflow-y-auto sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>Preferences</DialogTitle>
          <DialogDescription>
            These are private to you, apply in this project only, and are sent to the AI provider with each question.
          </DialogDescription>
        </DialogHeader>
        {open && <Preferences />}
      </DialogContent>
    </Dialog>
  );
}

function useInvalidatePreferences() {
  const key = useProjectKey();
  const client = useQueryClient();
  return () => client.invalidateQueries({ queryKey: key("chat", "preferences") });
}

function Preferences() {
  const api = useProjectApi();
  const invalidate = useInvalidatePreferences();
  const query = useProjectQuery(["chat", "preferences"], (a) => a.chatPreferences());
  const [text, setText] = useState("");
  const [removing, setRemoving] = useState<ChatPreference | null>(null);
  const add = useMutation({
    mutationFn: (body: string) => api.createChatPreference(body),
    onSuccess: () => {
      setText("");
      return invalidate();
    },
  });
  const remove = useMutation({
    mutationFn: (id: number) => api.deleteChatPreference(id),
    onSuccess: () => {
      setRemoving(null);
      return invalidate();
    },
  });

  return (
    <QueryState
      query={query}
      errorTitle="Couldn't load your preferences"
      loading={<Skeleton role="status" aria-label="Loading preferences" className="h-24 w-full" />}
    >
      {({ preferences, limit }) => {
        const full = preferences.length >= limit;
        const submit = (e: FormEvent) => {
          e.preventDefault();
          if (text.trim() && !full && !add.isPending) add.mutate(text.trim());
        };
        return (
          <div className="flex min-w-0 flex-col gap-3">
            {preferences.length === 0 ? (
              <EmptyState
                title="No preferences yet"
                description='Add one below, or tell Chat what you want, for example "always answer in Bulgarian".'
              />
            ) : (
              <ul className="flex flex-col gap-2">
                {preferences.map((p) => (
                  <Row
                    key={p.id}
                    preference={p}
                    onDelete={() => {
                      remove.reset();
                      setRemoving(p);
                    }}
                  />
                ))}
              </ul>
            )}
            <form className="flex gap-2" onSubmit={submit}>
              <Input
                aria-label="New preference"
                placeholder="For example: keep answers short"
                maxLength={PREFERENCE_MAX}
                value={text}
                disabled={full}
                onChange={(e) => setText(e.target.value)}
              />
              <Button type="submit" disabled={full || add.isPending || !text.trim()}>
                Add
              </Button>
            </form>
            <p className="text-xs text-muted-foreground" data-testid="preference-count">
              {preferences.length} of {limit}
              {full && ". Delete one to add another."}
            </p>
            {add.isError && <ErrorState size="inline" error={add.error} />}
            <ConfirmDialog
              open={removing !== null}
              onOpenChange={(next) => {
                if (!next) setRemoving(null);
              }}
              title="Delete this preference?"
              description={removing?.body ?? ""}
              confirmLabel="Delete"
              pending={remove.isPending}
              error={remove.isError ? errorMessage(remove.error) : null}
              onConfirm={() => removing && remove.mutate(removing.id)}
            />
          </div>
        );
      }}
    </QueryState>
  );
}

function Row({ preference, onDelete }: { preference: ChatPreference; onDelete: () => void }) {
  const api = useProjectApi();
  const invalidate = useInvalidatePreferences();
  const [editing, setEditing] = useState<string | null>(null);
  const update = useMutation({
    mutationFn: (patch: { body?: string; enabled?: boolean }) => api.updateChatPreference(preference.id, patch),
    onSuccess: async (_data, patch) => {
      await invalidate();
      if (patch.body !== undefined) setEditing(null);
    },
  });
  const save = (e: FormEvent) => {
    e.preventDefault();
    const next = editing?.trim();
    if (!next || update.isPending) return;
    if (next === preference.body) setEditing(null);
    else update.mutate({ body: next });
  };

  return (
    <li className="flex flex-col gap-1">
      {editing === null ? (
        <div className="flex items-center gap-2">
          <Switch
            aria-label={`Use preference: ${preference.body}`}
            checked={preference.enabled}
            disabled={update.isPending}
            onCheckedChange={(enabled) => update.mutate({ enabled })}
          />
          <span className={`min-w-0 flex-1 break-words ${preference.enabled ? "" : "text-muted-foreground"}`}>
            {preference.body}
          </span>
          <Button variant="ghost" size="icon-sm" aria-label={`Edit preference: ${preference.body}`} onClick={() => setEditing(preference.body)}>
            <PencilIcon />
          </Button>
          <Button variant="ghost" size="icon-sm" aria-label={`Delete preference: ${preference.body}`} onClick={onDelete}>
            <Trash2Icon />
          </Button>
        </div>
      ) : (
        <form className="flex flex-wrap gap-2" onSubmit={save}>
          <Input
            aria-label="Edit preference"
            autoFocus
            className="min-w-0 flex-1"
            maxLength={PREFERENCE_MAX}
            value={editing}
            onChange={(e) => setEditing(e.target.value)}
          />
          <Button type="submit" size="sm" disabled={update.isPending || !editing.trim()}>
            Save
          </Button>
          <Button type="button" size="sm" variant="outline" onClick={() => setEditing(null)}>
            Cancel
          </Button>
        </form>
      )}
      {update.isError && <ErrorState size="inline" error={update.error} />}
    </li>
  );
}
