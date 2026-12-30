import { useId } from "react";
import { TriangleAlertIcon } from "lucide-react";
import { cn } from "@/lib/utils";
import type { FileOutcome, FileStatus, InitResult, OverlayWarning } from "../../api";
import { isHooksFile, selectionNotes, TRACKED_REASON, trackedAssets } from "../../lib/agents";
import { Alert, AlertDescription, AlertTitle } from "../ui/alert";
import { Badge } from "../ui/badge";
import { Checkbox } from "../ui/checkbox";
import { CopyButton } from "./CopyButton";

// Soft badges only (§4.2): "Create" in the brand tint, never the solid primary.
const STATUS: Record<
  FileStatus,
  { label: string; variant: "brand" | "secondary" | "outline" | "destructive" | "warning" }
> = {
  write: { label: "Create", variant: "brand" },
  overwrite: { label: "Update", variant: "secondary" },
  skip: { label: "Up to date", variant: "outline" },
  refused: { label: "Paste manually", variant: "destructive" },
  needs_confirmation: { label: "Committed file", variant: "secondary" },
  // An asset file WhyGraph no longer ships (e.g. Cursor's old commands).
  delete: { label: "Remove", variant: "warning" },
};

// What each `.whygraph-overrides/` warning kind says; an unknown kind shows its raw value.
const OVERLAY_WARNING_TEXT: Record<string, string> = {
  unsafe: "Skipped: a symbolic link, an unreadable entry, or a path that leaves the folder",
  too_large: "Skipped: larger than the size limit",
  not_text: "Skipped: not UTF-8 text",
  unknown_path: "Matches no file this WhyGraph version ships",
  no_longer_bundled: "WhyGraph no longer ships this file; your override is unused",
  append_unsupported: "Only .md and .mdc files can be appended to",
  cannot_disable_merged:
    "A shared instructions file cannot be switched off; replace or append to its block instead",
  overlay_unreadable: "The overrides folder could not be read; these agent files were left as they are",
  marker_in_text: "Skipped: contains WhyGraph's block markers",
  still_referenced: "Switched off, but still used: {detail}. The file that uses it may now fail",
  append_frontmatter: "Append ignored: {detail}",
  overridden_but_disabled: "This file is switched off in disabled; the override is unused",
  truncated: "More warnings were found than shown",
};

function overlayWarningLine(w: OverlayWarning): string {
  const template = OVERLAY_WARNING_TEXT[w.kind];
  if (template === undefined) return `${w.kind} - ${w.path}${w.detail ? ` (${w.detail})` : ""}`;
  if (template.includes("{detail}")) {
    return `${template.replace("{detail}", w.detail ?? "another file")} - ${w.path}`;
  }
  return `${template} - ${w.path}${w.detail ? ` (${w.detail})` : ""}`;
}

export function StatusBadge({ status }: { status: FileStatus }) {
  const s = STATUS[status];
  return (
    <Badge variant={s.variant} data-status={status}>
      {s.label}
    </Badge>
  );
}

/** A unified diff with added / removed lines tinted. */
export function DiffView({ diff }: { diff: string }) {
  return (
    <pre
      data-testid="diff"
      className="max-h-56 overflow-auto rounded-md border border-border bg-muted/40 p-2 font-mono text-xs leading-relaxed"
    >
      {diff.split("\n").map((line, i) => (
        <div
          key={i}
          className={cn(
            "whitespace-pre-wrap break-all",
            line.startsWith("+") && !line.startsWith("+++") && "bg-success/15 text-foreground",
            line.startsWith("-") && !line.startsWith("---") && "bg-destructive/15 text-foreground",
            (line.startsWith("@@") || line.startsWith("+++") || line.startsWith("---")) &&
              "text-muted-foreground",
          )}
        >
          {line || " "}
        </div>
      ))}
    </pre>
  );
}

function AgentFileRow({
  file,
  confirmed,
  onConfirmChange,
}: {
  file: FileOutcome;
  confirmed: boolean;
  onConfirmChange: (on: boolean) => void;
}) {
  const id = useId();
  return (
    <li className="flex flex-col gap-2 py-3" data-testid={`file-${file.file}`}>
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-mono text-sm break-all">{file.file}</span>
        <StatusBadge status={file.status} />
        {/* "Up to date" once: the badge already says what an "already up to date" reason would (SET-8). */}
        {file.reason && !(file.status === "skip" && /up to date/i.test(file.reason)) && (
          <span className="text-xs text-muted-foreground">{file.reason}</span>
        )}
      </div>

      {file.foreign_hooks && (
        <p className="text-xs text-muted-foreground" data-testid="foreign-hooks">
          Left as it was: {file.foreign_hooks}.
        </p>
      )}

      {file.status === "refused" && (
        <Alert>
          <TriangleAlertIcon />
          <AlertTitle>WhyGraph will not touch this file</AlertTitle>
          <AlertDescription>
            <p>
              It could not be merged safely (comments or invalid content would be lost). Add this
              entry to <span className="font-mono">{file.file}</span> yourself:
            </p>
            {file.snippet && (
              <div className="mt-2 flex flex-col gap-2">
                <pre className="max-h-48 overflow-auto rounded-md bg-muted p-2 font-mono text-xs text-foreground">
                  {file.snippet}
                </pre>
                <div>
                  <CopyButton text={file.snippet} label="Copy snippet" />
                </div>
              </div>
            )}
          </AlertDescription>
        </Alert>
      )}

      {file.status === "needs_confirmation" && (
        <div className="flex flex-col gap-2">
          {file.diff && <DiffView diff={file.diff} />}
          <label htmlFor={id} className="flex cursor-pointer items-start gap-2 text-sm">
            <Checkbox id={id} checked={confirmed} onCheckedChange={onConfirmChange} className="mt-0.5" />
            {isHooksFile(file.file) ? (
              <span>
                Add the WhyGraph hooks to this committed file
                <span className="block text-xs text-muted-foreground">
                  Optional. The hooks hold no port or project name and do nothing in a clone without
                  WhyGraph. Left unticked, the hooks are not installed.
                </span>
              </span>
            ) : (
              <span>
                This file is committed to git. Change it as shown above.
                <span className="block text-xs text-muted-foreground">
                  The entry is commit-safe: teammates get the same one.
                </span>
              </span>
            )}
          </label>
        </div>
      )}

      {file.status === "overwrite" && file.diff && (
        <details>
          <summary className="cursor-pointer text-xs text-muted-foreground hover:text-foreground">
            Show changes
          </summary>
          <div className="mt-1.5">
            <DiffView diff={file.diff} />
          </div>
        </details>
      )}
    </li>
  );
}

function AssetSummary({ files }: { files: FileOutcome[] }) {
  if (files.length === 0) return null;
  const count = (s: FileStatus) => files.filter((f) => f.status === s).length;
  const tracked = trackedAssets(files).length;
  const parts = [
    [count("write"), "to create"],
    [count("overwrite"), "to update"],
    [count("skip"), "already there"],
    [count("delete"), "to remove"],
    [count("needs_confirmation") - tracked, "edited by you"],
    [tracked, "committed to git"],
    [files.filter((f) => f.override).length, "overridden"],
  ]
    .filter(([n]) => (n as number) > 0)
    .map(([n, l]) => `${n} ${l}`);
  return (
    <details
      className="py-3"
      open={count("needs_confirmation") + count("delete") > 0 || files.some((f) => f.upstream_diff) || undefined}
    >
      <summary className="cursor-pointer text-sm">
        Agent assets <span className="text-muted-foreground">({parts.join(", ")})</span>
      </summary>
      <ul className="mt-2 flex flex-col gap-1">
        {files.map((f) => (
          <li key={f.file} className="flex flex-col gap-1 text-xs" data-testid={`asset-${f.file}`}>
            <div className="flex items-center gap-2">
              {f.status === "needs_confirmation" ? (
                <Badge variant="secondary" data-status="needs_confirmation">
                  {f.reason === TRACKED_REASON ? "Committed file" : "Edited"}
                </Badge>
              ) : (
                <StatusBadge status={f.status} />
              )}
              {f.override && (
                <Badge variant="outline" data-testid="overridden">
                  Overridden
                </Badge>
              )}
              <span className="font-mono text-muted-foreground">{f.file}</span>
            </div>
            {f.status === "delete" && f.reason && <p className="pl-2 text-muted-foreground">{f.reason}</p>}
            {f.status === "needs_confirmation" && (
              <details className="pl-2">
                <summary className="cursor-pointer text-muted-foreground hover:text-foreground">
                  {f.reason === TRACKED_REASON
                    ? "Left as is until you confirm it below: git tracks it. Show the change"
                    : f.reason && /switched off in Settings/.test(f.reason)
                    ? "Left as is: the beta skill is switched off, but you edited it. Show what removing it deletes"
                    : f.reason && /switched off/.test(f.reason)
                    ? "Left as is: switched off in .whygraph-overrides/disabled, but you edited it. Show what removing it deletes"
                    : f.reason && /no longer shipped/.test(f.reason)
                    ? "Left as is: WhyGraph no longer ships it, but you edited it. Show what removing it deletes"
                    : "Left as is: you edited it and this version's copy differs. Show the difference"}
                </summary>
                {f.diff && (
                  <div className="mt-1.5">
                    <DiffView diff={f.diff} />
                  </div>
                )}
              </details>
            )}
            {f.upstream_diff && (
              <details className="pl-2">
                <summary className="cursor-pointer text-muted-foreground hover:text-foreground">
                  {f.reason && /earlier WhyGraph copy is not kept/.test(f.reason)
                    ? "WhyGraph changed this file since your override was written. Show your override against WhyGraph's current copy"
                    : "WhyGraph changed this file since your override was written. Show WhyGraph's change"}
                </summary>
                <div className="mt-1.5">
                  <DiffView diff={f.upstream_diff} />
                </div>
              </details>
            )}
          </li>
        ))}
      </ul>
    </details>
  );
}

/**
 * One confirm checkbox for every installed file that git tracks (a removed agent's
 * files and blocks): ticking it sends them all in `confirm_tracked`.
 */
function TrackedAssetsRow({
  files,
  confirmed,
  onConfirmChange,
}: {
  files: string[];
  confirmed: ReadonlySet<string>;
  onConfirmChange: (file: string, on: boolean) => void;
}) {
  if (files.length === 0) return null;
  const all = files.every((f) => confirmed.has(f));
  const noun = files.length === 1 ? "file" : "files";
  return (
    <li className="flex items-start gap-2 py-3" data-testid="confirm-tracked-assets">
      <Checkbox
        id="confirm-tracked-assets"
        checked={all}
        onCheckedChange={(on) => files.forEach((f) => onConfirmChange(f, on === true))}
        className="mt-0.5"
      />
      <label htmlFor="confirm-tracked-assets" className="flex flex-col gap-0.5 text-sm">
        <span>
          Remove WhyGraph's {files.length} committed {noun}
        </span>
        <span className="text-xs text-muted-foreground">
          Git tracks {files.length === 1 ? "it" : "them"}. Your text outside WhyGraph's block stays. Once you
          commit the change, it reaches every teammate.
        </span>
      </label>
    </li>
  );
}

/** A repository-wide change Set up always makes, whatever the agents (BUG-16). */
function SetupRow({ id, label, children }: { id: string; label: React.ReactNode; children: React.ReactNode }) {
  return (
    <li className="flex flex-col gap-1 py-3" data-testid={`setup-${id}`}>
      <span className="text-sm">{label}</span>
      <span className="text-xs text-muted-foreground">{children}</span>
    </li>
  );
}

/**
 * Screen 6's per-file preview, from a dry-run `POST init`. Every status of §4.4.1
 * has its own rendering: `write` / `overwrite` / `skip` as a badge (an overwrite
 * expands to its diff), `refused` with the entry to paste (copyable), and
 * `needs_confirmation` (a git-tracked file) with its diff and a confirm checkbox.
 * `setupRows` lists the `.gitignore` entries and the git hooks first, which the
 * dry run does not report but every Set up writes. The notes below depend on the
 * selected agents.
 */
export function InitPreview({
  result,
  selectedAgents,
  confirmed,
  onConfirmChange,
  setupRows = true,
}: {
  result: InitResult;
  selectedAgents: readonly string[];
  confirmed: ReadonlySet<string>;
  onConfirmChange: (file: string, on: boolean) => void;
  /** Show the `.gitignore` and hooks rows (the wizard; settings leaves them out). */
  setupRows?: boolean;
}) {
  const notes = selectionNotes(selectedAgents);
  const none = result.agent_files.length === 0 && result.asset_files.length === 0;
  const overlayWarnings = result.overlay_warnings ?? [];
  return (
    <div className="flex flex-col gap-3" data-testid="init-preview">
      {none && (
        <p className="text-sm text-muted-foreground">
          No agent selected: only the repository's <span className="font-mono">.gitignore</span> and git
          hooks are set up.
        </p>
      )}
      {overlayWarnings.length > 0 && (
        <Alert data-testid="overlay-warnings">
          <TriangleAlertIcon />
          <AlertTitle>Problems in .whygraph-overrides/</AlertTitle>
          <AlertDescription>
            <ul className="flex flex-col gap-1 text-xs">
              {overlayWarnings.map((w, i) => (
                <li key={`${w.path}-${w.kind}-${i}`} className="break-all">
                  {overlayWarningLine(w)}
                </li>
              ))}
            </ul>
          </AlertDescription>
        </Alert>
      )}
      {(setupRows || !none) && (
        <ul className="flex flex-col divide-y divide-border">
          {setupRows && (
            <>
              <SetupRow id="gitignore" label={<span className="font-mono">.gitignore</span>}>
                Keeps WhyGraph's local files out of git: <span className="font-mono">whygraph.toml</span>,{" "}
                <span className="font-mono">.whygraph/</span> and <span className="font-mono">.codegraph/</span>.
              </SetupRow>
              <SetupRow id="hooks" label="Git hooks">
                After a commit, merge, rebase or checkout, the portal rescans the project in the background.
                Choose which in Settings.
              </SetupRow>
            </>
          )}
          {result.agent_files.map((f) => (
            <AgentFileRow
              key={f.file}
              file={f}
              confirmed={confirmed.has(f.file)}
              onConfirmChange={(on) => onConfirmChange(f.file, on)}
            />
          ))}
          <AssetSummary files={result.asset_files} />
          <TrackedAssetsRow
            files={trackedAssets(result.asset_files)}
            confirmed={confirmed}
            onConfirmChange={onConfirmChange}
          />
        </ul>
      )}
      {notes.length > 0 && (
        <ul className="flex flex-col gap-1 rounded-md bg-muted/50 p-3 text-xs text-muted-foreground">
          {notes.map((n) => (
            <li key={n}>{n}</li>
          ))}
        </ul>
      )}
    </div>
  );
}
