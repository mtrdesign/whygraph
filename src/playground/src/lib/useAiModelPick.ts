import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { projectApi, projectKey, type AreasAiEstimate, type ModelListResponse } from "../api";
import { KEYED_PROVIDERS, PROVIDERS } from "./configForm";

type ModelOption = ModelListResponse["models"][number];

function readPick(storageKey: string, slug: string): { provider: string; model: string } | null {
  try {
    const raw = JSON.parse(localStorage.getItem(storageKey + slug) ?? "null") as { provider?: unknown; model?: unknown } | null;
    if (raw && typeof raw.provider === "string" && typeof raw.model === "string" && PROVIDERS.includes(raw.provider)) {
      return { provider: raw.provider, model: raw.model };
    }
  } catch {
    // Invalid JSON or no storage: fall back to the server's pick.
  }
  return null;
}

/**
 * The provider / model picker's state shared by "Suggest areas" and "Suggest notes": provider
 * and model are local state (never form fields, so they cannot dirty a section or reach the
 * saved config), the estimate for them, and the stored pick.
 *
 * Parameters
 * ----------
 * opts.storageKey : string
 *     localStorage key prefix; the project slug is appended.
 * opts.estimateKey : string
 *     `projectKey` segment of the estimate query.
 * opts.fetchEstimate : function
 *     Asks the server for the estimate of a pick (no pick: the project's default model).
 * opts.canList : boolean
 *     Whether to ask for the provider's model suggestions.
 * opts.fallback : object, optional
 *     Provider and model used until the first estimate loads, when nothing is stored.
 * opts.enabled : boolean, optional
 *     Set false to hold the estimate query back (default true).
 */
export function useAiModelPick<E extends AreasAiEstimate>(opts: {
  slug: string;
  storageKey: string;
  estimateKey: string;
  fetchEstimate: (provider?: string, model?: string) => Promise<E>;
  canList: boolean;
  fallback?: { provider: string | null; model: string | null };
  enabled?: boolean;
}): {
  provider: string;
  model: string;
  setProvider: (next: string) => void;
  setModel: (next: string) => void;
  models: ModelOption[] | undefined;
  estimate: E | undefined;
  remember: () => void;
} {
  const { slug, storageKey, estimateKey, fetchEstimate, canList, fallback, enabled = true } = opts;
  const [stored] = useState(() => readPick(storageKey, slug));
  const [pick, setPick] = useState<{ provider: string; model: string } | null>(stored);
  const [debounced, setDebounced] = useState(stored?.model ?? "");
  useEffect(() => {
    const t = setTimeout(() => setDebounced(pick?.model ?? ""), 400);
    return () => clearTimeout(t);
  }, [pick?.model]);
  const estimateQuery = useQuery<E>({
    queryKey: projectKey(slug, estimateKey, pick?.provider ?? "", debounced),
    queryFn: () => fetchEstimate(pick?.provider, debounced),
    enabled,
    staleTime: 60 * 1000,
    retry: false,
  });
  const estimate = estimateQuery.data;
  const provider = pick?.provider ?? estimate?.model.provider ?? fallback?.provider ?? PROVIDERS[0];
  const model = pick ? pick.model : (estimate?.model.model ?? fallback?.model ?? "");
  // After a provider change, fill the model once with that provider's default,
  // which the estimate asked without a model returns.
  const [fillModel, setFillModel] = useState(false);
  useEffect(() => {
    if (!fillModel || !pick || pick.model || debounced !== "") return;
    if (estimate?.model.provider !== pick.provider) return;
    setFillModel(false);
    if (estimate.model.model) setPick({ provider: pick.provider, model: estimate.model.model });
  }, [fillModel, pick, debounced, estimate]);
  const listing = useQuery<ModelListResponse>({
    queryKey: projectKey(slug, "models", provider),
    queryFn: () => projectApi(slug).models(provider),
    enabled: canList && KEYED_PROVIDERS.includes(provider),
    staleTime: 10 * 60 * 1000,
    retry: false,
  });
  return {
    provider,
    model,
    setProvider: (next: string) => {
      setPick({ provider: next, model: next === provider ? model : "" });
      setFillModel(next !== provider);
    },
    setModel: (next: string) => {
      setFillModel(false);
      setPick({ provider, model: next });
    },
    models: canList && KEYED_PROVIDERS.includes(provider) ? listing.data?.models : undefined,
    estimate,
    remember: () => {
      try {
        localStorage.setItem(storageKey + slug, JSON.stringify({ provider, model: model.trim() }));
      } catch {
        // No storage: the pick is simply not remembered.
      }
    },
  };
}
