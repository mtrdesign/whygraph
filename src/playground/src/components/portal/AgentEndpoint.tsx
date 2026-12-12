import { useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { ApiError, agentEndpointApi, type AgentToken } from "../../api";
import { errorMessage } from "../../lib/apiErrors";
import { useSuspended } from "../../lib/identity";
import { Alert, AlertDescription } from "../ui/alert";
import { Badge } from "../ui/badge";
import { Button } from "../ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "../ui/dialog";
import { Input } from "../ui/input";
import { Skeleton } from "../ui/skeleton";
import { Switch } from "../ui/switch";
import { SettingsSection } from "../settings/SettingsLayout";
import { ErrorState } from "../state/ErrorState";
import { ConfirmDialog } from "./ConfirmDialog";
import { CopyButton } from "./CopyButton";
import { Field } from "./Field";
import { When } from "./When";

const DOCS = "https://mtrdesign.github.io/whygraph/portal/agent-endpoint/";

const keyFor = (slug: string) => ["@project", slug, "agent-endpoint"] as const;

const REASONS: Record<string, string> = {
  revoked: "Revoked",
  project_deleted: "Project deleted",
  org_deleted: "Organization deleted",
  idle: "Unused for 90 days",
};
const reasonLabel = (reason: string | null) => (reason && REASONS[reason]) || "Revoked";

/**
 * "New token": one name field. After the create the same dialog shows the raw token once,
 * in component state only (never in the query cache); closing the dialog drops it.
 */
function NewTokenDialog({ slug, open, onOpenChange }: { slug: string; open: boolean; onOpenChange: (open: boolean) => void }) {
  const queryClient = useQueryClient();
  const [name, setName] = useState("");
  const [token, setToken] = useState<string | null>(null);
  const create = useMutation({
    mutationFn: () => agentEndpointApi(slug).createToken(name.trim()),
    onSuccess: async (row) => {
      setToken(row.token);
      await queryClient.invalidateQueries({ queryKey: keyFor(slug) });
    },
  });
  const code = create.error instanceof ApiError ? create.error.code : undefined;
  // Every way out drops the token and the typed name.
  const close = () => {
    setToken(null);
    setName("");
    create.reset();
    onOpenChange(false);
  };
  const submit = (e: FormEvent) => {
    e.preventDefault();
    create.mutate();
  };
  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (next) onOpenChange(true);
        else close();
      }}
    >
      <DialogContent data-testid="new-agent-token-dialog">
        {token ? (
          <div className="flex flex-col gap-4" data-testid="agent-token-created">
            <DialogHeader>
              <DialogTitle>New agent token</DialogTitle>
              <DialogDescription>Copy it now. It is not shown again.</DialogDescription>
            </DialogHeader>
            <div className="flex flex-wrap items-center gap-2">
              <code className="min-w-0 flex-1 overflow-x-auto rounded-md bg-muted px-2 py-1.5 font-mono text-xs">{token}</code>
              <CopyButton text={token} />
            </div>
            <DialogFooter>
              <Button type="button" onClick={close}>
                Done
              </Button>
            </DialogFooter>
          </div>
        ) : (
          <form noValidate className="flex flex-col gap-4" onSubmit={submit}>
            <DialogHeader>
              <DialogTitle>New agent token</DialogTitle>
            </DialogHeader>
            <Field
              label="Name"
              hint="For example, the agent that uses it."
              error={code === "bad_token_name" ? errorMessage(create.error) : undefined}
            >
              {(p) => <Input {...p} autoFocus value={name} onChange={(e) => setName(e.target.value)} />}
            </Field>
            {create.isError && code !== "bad_token_name" && (
              <Alert variant="destructive">
                <AlertDescription>{errorMessage(create.error)}</AlertDescription>
              </Alert>
            )}
            <DialogFooter>
              <Button type="button" variant="outline" onClick={close}>
                Cancel
              </Button>
              <Button type="submit" disabled={create.isPending || !name.trim()}>
                Create token
              </Button>
            </DialogFooter>
          </form>
        )}
      </DialogContent>
    </Dialog>
  );
}

/**
 * Project settings -> Agent endpoint (production, `project.configure`): the two switches,
 * the endpoint URL and the project's agent tokens. Nothing here shows a raw token except
 * the dialog that just created it.
 */
export function ProjectAgentEndpoint({ slug }: { slug: string }) {
  const queryClient = useQueryClient();
  const key = keyFor(slug);
  const api = agentEndpointApi(slug);
  // A suspended organization is read-only: the section stays visible, its controls are off.
  const suspended = useSuspended();
  const data = useQuery({ queryKey: key, queryFn: api.get });
  const [creating, setCreating] = useState(false);
  const [revoking, setRevoking] = useState<AgentToken | null>(null);

  const patch = useMutation({
    mutationFn: (body: { enabled?: boolean; files?: boolean }) => api.patch(body),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: key }),
    onError: (err) => toast.error(errorMessage(err)),
  });
  const revoke = useMutation({
    mutationFn: (uid: string) => api.revokeToken(uid),
    onSuccess: async () => {
      setRevoking(null);
      await queryClient.invalidateQueries({ queryKey: key });
    },
  });

  const enabled = data.data?.enabled ?? false;
  const live = (data.data?.tokens ?? []).filter((t) => !t.revoked_at);
  const revoked = (data.data?.tokens ?? []).filter((t) => !!t.revoked_at);

  return (
    <SettingsSection
      id="agent-endpoint"
      title="Agent endpoint"
      testId="project-agent-endpoint"
      description="Let an outside agent or harness read this project's history and code structure through MCP. Read-only. Separate from the MCP that coding agents use."
    >
      {data.isLoading && <Skeleton className="h-24" />}
      {data.isError && (
        <ErrorState error={data.error} title="Couldn't load the agent endpoint" onRetry={() => void data.refetch()} />
      )}
      {data.data && (
        <>
          <label className="flex items-center gap-3 text-sm">
            <Switch
              aria-label="Agent endpoint"
              checked={enabled}
              disabled={patch.isPending || suspended}
              onCheckedChange={(v) => patch.mutate({ enabled: v })}
            />
            <span className="flex flex-col leading-tight">
              <span className="font-medium">Agent endpoint</span>
              <span className="text-xs text-muted-foreground">While off, every token is refused. The tokens are kept.</span>
            </span>
          </label>
          <label className="flex items-center gap-3 text-sm">
            <Switch
              aria-label="Allow file reading"
              checked={data.data.files}
              disabled={patch.isPending || suspended || !enabled}
              onCheckedChange={(v) => patch.mutate({ files: v })}
            />
            <span className="flex flex-col leading-tight">
              <span className="font-medium">Allow file reading</span>
              <span className="text-xs text-muted-foreground">
                Adds two tools that read whole files and list folders. Symbol names, signatures and docstrings are always
                available.
              </span>
            </span>
          </label>
          <div className="flex min-w-0 flex-col gap-0.5 sm:flex-row sm:gap-4" data-testid="agent-endpoint-url">
            <span className="shrink-0 text-sm text-muted-foreground sm:w-28">Endpoint URL</span>
            <div className="flex min-w-0 flex-1 flex-col gap-1">
              <span className="row-wrap gap-2">
                <span className="font-mono text-xs break-all">{data.data.url}</span>
                <CopyButton text={data.data.url} variant="ghost" />
              </span>
              <a
                href={DOCS}
                target="_blank"
                rel="noopener noreferrer"
                className="text-xs text-primary-text hover:underline"
              >
                How to connect a client
              </a>
            </div>
          </div>
          {live.length === 0 ? (
            <p className="text-sm text-muted-foreground">No tokens yet. Create one and give it to the agent that connects.</p>
          ) : (
            <ul className="flex flex-col divide-y divide-border" data-testid="agent-tokens">
              {live.map((t) => (
                <li key={t.uid} className="row-wrap py-2 text-sm" data-testid="agent-token-row">
                  <div className="flex min-w-0 flex-1 flex-col">
                    <span className="font-medium break-words">{t.name}</span>
                    <span className="text-xs text-muted-foreground">
                      {t.created_by && `${t.created_by} · `}
                      <When label="created" iso={t.created_at} />
                      {t.last_used_at && " · "}
                      <When label="last used" iso={t.last_used_at} />
                    </span>
                  </div>
                  <Button
                    size="sm"
                    variant="outline"
                    disabled={revoke.isPending || suspended}
                    onClick={() => {
                      revoke.reset();
                      setRevoking(t);
                    }}
                  >
                    Revoke
                  </Button>
                </li>
              ))}
            </ul>
          )}
          <div>
            <Button size="sm" disabled={suspended} onClick={() => setCreating(true)}>
              New token
            </Button>
          </div>
          {revoked.length > 0 && (
            <div className="flex flex-col gap-1" data-testid="revoked-agent-tokens">
              <h3 className="text-xs font-medium">Revoked (last 30 days)</h3>
              <ul className="flex flex-col divide-y divide-border">
                {revoked.map((t) => (
                  <li key={t.uid} className="row-wrap py-2 text-sm" data-testid="revoked-agent-token-row">
                    <div className="flex min-w-0 flex-1 flex-col">
                      <span className="break-words text-muted-foreground">{t.name}</span>
                      <span className="text-xs text-muted-foreground">
                        <When label="revoked" iso={t.revoked_at} />
                      </span>
                    </div>
                    <Badge variant="outline">{reasonLabel(t.revoked_reason)}</Badge>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </>
      )}
      <NewTokenDialog slug={slug} open={creating} onOpenChange={setCreating} />
      <ConfirmDialog
        open={revoking !== null}
        onOpenChange={(open) => {
          if (!open) setRevoking(null);
        }}
        title="Revoke this token?"
        description={`The agent that uses ${revoking?.name ?? "it"} loses access at once. This cannot be undone.`}
        confirmLabel="Revoke"
        pending={revoke.isPending}
        error={revoke.isError ? errorMessage(revoke.error) : null}
        onConfirm={() => revoking && revoke.mutate(revoking.uid)}
      />
    </SettingsSection>
  );
}
