import { useEffect } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { projectApi, projectKey, type SearchIndexState } from "../../api";
import { formatNumber } from "../../lib/format";
import { searchModeLabel } from "../../lib/labels";
import { DisabledReason } from "../state/DisabledReason";
import { ErrorState } from "../state/ErrorState";
import { QueryState } from "../state/QueryState";
import { DetailSkeleton } from "../state/Skeletons";
import { Button } from "../ui/button";

/** The query key of a project's search index state. */
export const searchIndexKey = (slug: string) => projectKey(slug, "search-index");

/** How often the index state is read again while a sync runs. */
const POLL_MS = 3000;

/**
 * A project's search index state (`GET .../search-index`), read again every three
 * seconds while a sync runs. The Search section's key line and the index block share it.
 */
export function useSearchIndex(slug: string | null) {
  return useQuery({
    queryKey: searchIndexKey(slug ?? ""),
    queryFn: () => projectApi(slug!).searchIndex(),
    enabled: slug !== null,
    retry: false,
    refetchInterval: (q) => (q.state.data?.running ? POLL_MS : false),
  });
}

// One sentence for each fixed code of a sync's end (`ERROR_CODES` in `analyze/embeddings.py`).
const LAST_ERROR: Record<string, string> = {
  no_key: "The last update stopped: the provider, its model or its key is not set.",
  rejected: "The last update stopped: the provider refused the key.",
  bad_request: "The last update stopped: the provider refused the request. Check the embedding model's name.",
  rate_limited: "The last update stopped: the provider's rate limit was reached. Try again later.",
  input_rejected: "The provider refused the text of some commits. Keyword search still finds them.",
  unreachable: "The last update stopped: the provider could not be reached.",
  budget: "The last update stopped: the monthly budget is used up.",
  unexpected: "The last update stopped with an unexpected error.",
};

/** A sync's `last_error` code as a sentence; a code this build does not know reads as `unexpected`. */
export function searchIndexErrorText(code: string): string {
  return LAST_ERROR[code] ?? LAST_ERROR.unexpected;
}

/** "312 of 314 commits indexed, 2 failed" (the failed part only when there is one). */
function countsText(index: SearchIndexState): string {
  const counts = `${formatNumber(index.embedded)} of ${formatNumber(index.total)} commits indexed`;
  return index.failed > 0 ? `${counts}, ${formatNumber(index.failed)} failed` : counts;
}

/** The index line: what the stored mode has indexed, or why there is nothing to index. */
export function searchIndexLine(index: SearchIndexState): string {
  if (index.mode !== "semantic") {
    return index.embedded > 0
      ? `Keyword search needs no index. ${countsText(index)} stay stored for the next switch to ${searchModeLabel("semantic")}.`
      : "Keyword search needs no index.";
  }
  if (index.running) return `Indexing: ${countsText(index)} so far`;
  if (index.embedded === 0 && index.failed === 0) return "Not indexed yet: starts at the next scan or search";
  return countsText(index);
}

/**
 * The index block of a project's Search section: how many default-branch commits
 * have a vector, whether a sync runs (the state is read again while it does), the
 * last sync's error in words, and **Update index**. The button is off in keyword
 * mode and for a caller who cannot configure the project. Never mount it for a
 * linked project or on the org defaults: there is no index route there.
 */
export function SearchIndexStatus({ slug, readOnly }: { slug: string; readOnly: boolean }) {
  const client = useQueryClient();
  const index = useSearchIndex(slug);
  const rebuild = useMutation({
    mutationFn: () => projectApi(slug).rebuildSearchIndex(),
    onSuccess: (data) => client.setQueryData(searchIndexKey(slug), data),
    // A refusal (keyword mode by now, or no permission) means the block is out of date.
    onError: () => client.invalidateQueries({ queryKey: searchIndexKey(slug) }),
  });
  // The "runs once more" note describes the sync that ran when the button was pressed:
  // once that sync has ended, the answer is dropped, so a later sync does not show it again.
  const running = index.data?.running;
  const { reset } = rebuild;
  useEffect(() => {
    if (running === false) reset();
  }, [running, reset]);

  return (
    <div className="flex flex-col gap-2 border-t border-border pt-4" data-testid="search-index">
      <h3 className="text-[13px] font-medium">Index</h3>
      <QueryState
        query={index}
        loading={<DetailSkeleton label="Loading the search index" />}
        errorTitle="Couldn't load the search index"
        forbidden={{ what: "the search index" }}
      >
        {(data) => {
          const semantic = data.mode === "semantic";
          const reason = readOnly
            ? "You can view these settings but not change them."
            : !semantic
              ? `This project searches by keyword. Save ${searchModeLabel("semantic")} first.`
              : undefined;
          const button = (
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={!!reason || rebuild.isPending}
              onClick={() => rebuild.mutate()}
            >
              {rebuild.isPending ? "Starting…" : "Update index"}
            </Button>
          );
          return (
            <>
              <p className="text-sm" data-testid="search-index-line" data-running={data.running ? "true" : undefined}>
                {searchIndexLine(data)}
              </p>
              {semantic && data.running && rebuild.data?.queued && (
                <p className="text-xs text-muted-foreground" role="status" data-testid="search-index-queued">
                  An update runs already. It runs once more when it ends.
                </p>
              )}
              {semantic && !data.running && data.last_error && (
                <p className="text-xs text-warning" data-testid="search-index-error">
                  {searchIndexErrorText(data.last_error)}
                </p>
              )}
              {rebuild.isError && <ErrorState error={rebuild.error} size="inline" />}
              <div className="flex flex-wrap items-center gap-2">
                {reason ? <DisabledReason reason={reason}>{button}</DisabledReason> : button}
                <span className="text-xs text-muted-foreground">
                  Indexes the commits that are new or changed, and tries the failed ones again.
                </span>
              </div>
            </>
          );
        }}
      </QueryState>
    </div>
  );
}
