import { useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError, projectApi, projectKey, type SuggestRun, type SuggestState } from "../../api";
import { errorMessage } from "../../lib/apiErrors";
import { providerLabel } from "../../lib/labels";
import { formatUsd } from "../../lib/format";
import { plural } from "../../lib/plural";
import { costPhrase, modelLabel } from "../../lib/scanFormat";
import { ErrorState } from "../state/ErrorState";
import { DisabledReason } from "../state/DisabledReason";
import { Button } from "../ui/button";
import { Skeleton } from "../ui/skeleton";

const CARD = "flex flex-col gap-3 rounded-xl border border-border bg-card p-5 shadow-card";

/** Suggested notes that wait for review and block a new run (`409 suggestions_pending`). */
export const PENDING_LIMIT = 10;

/** The query key of a project's suggest state; it sits under the notes key, so a notes refresh also reads it. */
export const suggestKey = (slug: string) => projectKey(slug, "notes", "suggestions");

/** How many sources a run read: the counted kinds plus the listed documents. */
export function sourcesRead(sources: SuggestRun["sources"]): number {
  return Object.values(sources).reduce<number>((n, v) => n + (Array.isArray(v) ? v.length : Number(v) || 0), 0);
}

/** "(about $0.40 on Anthropic, claude-sonnet-4-5)"; empty for a caller without `project.usage`. */
function costText(estimate: SuggestState["estimate"]): string {
  const model = estimate.model.provider ? modelLabel(providerLabel(estimate.model.provider), estimate.model.model) : null;
  const cost = estimate.cost && !estimate.cost_hidden ? costPhrase(estimate.cost.usd) : null;
  if (cost && model) return `${cost} on ${model}`;
  return cost ?? "";
}

/**
 * The Suggest notes card: one action that reads the project's history and proposes notes for a
 * person to review. States: loading, error, no key, running (survives a reload), idle with the
 * last run, and read-only. Never mount it for a linked project: the route is refused there.
 */
export function SuggestNotesCard({ slug }: { slug: string }) {
  const client = useQueryClient();
  const [unchanged, setUnchanged] = useState(false);

  const suggestions = useQuery({
    queryKey: suggestKey(slug),
    queryFn: () => projectApi(slug).getNoteSuggestions(),
    retry: false,
    refetchInterval: (q) => (q.state.data?.running ? 3000 : false),
  });
  // The suggestions key sits under the notes key: one refetch of it, and `running` is then false, so no loop.
  const refreshNotes = () => void client.invalidateQueries({ queryKey: projectKey(slug, "notes") });
  const start = useMutation({
    mutationFn: () => projectApi(slug).suggestNotes(),
    onMutate: () => setUnchanged(false),
    onSuccess: (data) => {
      client.setQueryData(suggestKey(slug), data);
      setUnchanged(data.unchanged === true);
    },
    onSettled: refreshNotes,
  });

  // A run that ends while the page is open leaves new notes behind: refresh the list once.
  const running = suggestions.data?.running;
  const wasRunning = useRef(false);
  useEffect(() => {
    if (running === undefined) return;
    if (wasRunning.current && !running) {
      refreshNotes();
    }
    wasRunning.current = running;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [running]);

  if (suggestions.isLoading) return <Skeleton className="h-28 rounded-xl" />;
  if (suggestions.isError || !suggestions.data) {
    return (
      <section className={CARD} data-testid="suggest-card">
        <ErrorState error={suggestions.error} title="Couldn't load note suggestions" onRetry={() => void suggestions.refetch()} />
      </section>
    );
  }

  const { pending, can_suggest, has_github_data, stale_prs, estimate, last_run } = suggestions.data;
  const busy = running || start.isPending;
  const missingKey = estimate.missing_key;
  const cost = costText(estimate);
  const failed = !busy && !!last_run?.error_code;
  const state = busy ? "running" : failed ? "failed" : last_run ? "done" : "none";

  const reason = busy
    ? "Already reading the history"
    : missingKey
      ? `Add the ${missingKey} key in the project's model settings first`
      : pending >= PENDING_LIMIT
        ? `${pending} suggestions wait for review. Review them first`
        : undefined;
  const button = (
    <Button size="sm" onClick={() => start.mutate()} disabled={!!reason || start.isPending}>
      {start.isPending ? "Starting…" : "Suggest notes"}
    </Button>
  );

  return (
    <section className={CARD} data-testid="suggest-card" data-state={state} aria-labelledby="suggest-title">
      <div>
        <h2 id="suggest-title" className="text-sm font-semibold">
          Suggest notes
        </h2>
        <p className="text-xs text-muted-foreground">
          Finds rules your team already wrote in reviews, pull requests, commits and rule documents, and proposes them
          as notes. Nothing reaches an agent until a person confirms it.
        </p>
      </div>

      {busy && (
        <p className="text-sm text-muted-foreground" data-testid="suggest-running">
          Reading the project's history…
        </p>
      )}
      {unchanged && !busy && (
        <p className="text-sm text-muted-foreground" data-testid="suggest-unchanged">
          Nothing new since the last run.
        </p>
      )}
      {last_run && !busy && last_run.status === "ok" && (
        <p className="break-words text-xs text-muted-foreground" data-testid="suggest-last-run">
          Last run: {plural(last_run.proposed, "note")} proposed from {plural(sourcesRead(last_run.sources), "source")}.
          {last_run.model && <> Model: {last_run.model}.</>}
          {last_run.cost_usd != null && <> Cost: {formatUsd(last_run.cost_usd)}.</>}
        </p>
      )}
      {last_run?.instructions_cut && !busy && (
        <p className="text-xs text-muted-foreground" data-testid="suggest-cut">
          Some instruction files were too long to check in full.
        </p>
      )}
      {!has_github_data && (
        <p className="text-xs text-muted-foreground" data-testid="suggest-no-github">
          No GitHub data: suggestions come from commits and documents.
        </p>
      )}
      {stale_prs > 0 && (
        <p className="text-xs text-muted-foreground" data-testid="suggest-stale">
          {plural(stale_prs, "pull request")} to refresh: the next GitHub scan refreshes older pull requests.
        </p>
      )}
      {missingKey && !busy && (
        <p className="text-sm text-muted-foreground" data-testid="suggest-no-key">
          The {missingKey} key is not set, so notes cannot be suggested. Add it in the project's model settings.
        </p>
      )}
      {failed && last_run?.error_code && (
        <p className="text-sm text-destructive" role="alert" data-testid="suggest-failed">
          {errorMessage(new ApiError(422, "", last_run.error_code))}
        </p>
      )}
      {start.isError && <ErrorState error={start.error} size="inline" />}

      {can_suggest ? (
        !busy && (
          <div className="flex flex-wrap items-center gap-2">
            {reason ? <DisabledReason reason={reason}>{button}</DisabledReason> : button}
            {cost && !reason && (
              <span className="text-xs text-muted-foreground" data-testid="suggest-cost">
                ({cost})
              </span>
            )}
          </div>
        )
      ) : (
        <p className="text-xs text-muted-foreground" data-testid="suggest-readonly">
          A project admin can suggest notes.
        </p>
      )}
    </section>
  );
}
