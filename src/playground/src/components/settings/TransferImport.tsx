import { useRef, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { projectApi, projectKey, type ImportResult } from "../../api";
import { ErrorState } from "../state/ErrorState";
import { Button } from "../ui/button";
import { ImportPreviewDialog } from "./ImportPreviewDialog";

/**
 * The import flow, shared by the Settings section and the wizard card: choose a
 * file, dry run, preview dialog, Import re-sends the same `File` (nothing is read
 * in the browser). Everything the import can change is refetched when it applies.
 */
export function TransferImport({
  slug,
  disabled = false,
  label = "Choose a bundle…",
  onApplied,
}: {
  slug: string;
  disabled?: boolean;
  label?: string;
  onApplied?: (result: ImportResult) => void;
}) {
  const queryClient = useQueryClient();
  const input = useRef<HTMLInputElement>(null);
  const [file, setFile] = useState<File | null>(null);
  // The dry run's result and the replace option it was run with.
  const [preview, setPreview] = useState<{ result: ImportResult; replace: boolean } | null>(null);
  const [replace, setReplace] = useState(false);
  const [result, setResult] = useState<ImportResult | null>(null);
  const [open, setOpen] = useState(false);

  const dryRun = useMutation({
    // `first` is the dry run of a new file: only that one opens the dialog, so a
    // Cancel while the option is checked again keeps it closed.
    mutationFn: (v: { file: File; replace: boolean; first: boolean }) =>
      projectApi(slug).transfer.import(v.file, { dryRun: true, applyConfig: false, replaceDescriptions: v.replace }),
    onSuccess: (r, v) => {
      setPreview({ result: r, replace: v.replace });
      setResult(null);
      if (v.first) setOpen(true);
    },
  });
  const apply = useMutation({
    mutationFn: (applyConfig: boolean) =>
      projectApi(slug).transfer.import(file!, { dryRun: false, applyConfig, replaceDescriptions: replace }),
    onSuccess: (r) => {
      setResult(r);
      // Notes, the purpose card, chats, cards and the config all moved.
      void queryClient.invalidateQueries({ queryKey: [slug] });
      void queryClient.invalidateQueries({ queryKey: projectKey(slug, "transfer") });
      onApplied?.(r);
    },
  });

  const choose = (f: File | undefined) => {
    if (input.current) input.current.value = "";
    if (!f) return;
    setFile(f);
    setReplace(false);
    apply.reset();
    dryRun.mutate({ file: f, replace: false, first: true });
  };
  // The counts differ with the option, so a change runs the preview again.
  const changeReplace = (on: boolean) => {
    setReplace(on);
    apply.reset();
    dryRun.mutate({ file: file!, replace: on, first: false });
  };

  return (
    <div className="flex flex-col gap-2">
      <input
        ref={input}
        type="file"
        accept=".zip,application/zip"
        className="hidden"
        data-testid="import-file"
        aria-label="Bundle file"
        onChange={(e) => choose(e.target.files?.[0])}
      />
      <div>
        <Button variant="outline" disabled={disabled || dryRun.isPending} onClick={() => input.current?.click()}>
          {dryRun.isPending ? "Checking the bundle…" : label}
        </Button>
      </div>
      {dryRun.isError && <ErrorState error={dryRun.error} size="inline" />}
      {preview && (
        <ImportPreviewDialog
          open={open}
          onOpenChange={setOpen}
          preview={preview.result}
          result={result}
          pending={apply.isPending}
          error={apply.error ?? dryRun.error}
          onRetry={!apply.error && dryRun.error ? () => changeReplace(replace) : undefined}
          replace={replace}
          onReplaceChange={changeReplace}
          checking={dryRun.isPending}
          stale={preview.replace !== replace}
          onImport={(applyConfig) => apply.mutate(applyConfig)}
        />
      )}
    </div>
  );
}
