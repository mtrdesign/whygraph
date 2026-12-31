// Typed client for the WhyGraph Explorer API. Shapes mirror `serve/routes.py`
// exactly — the same payloads the MCP tools serve, over HTTP.

import { hardNavigate } from "./lib/navigation";

export interface Symbol {
  id: string;
  qualified_name: string;
  name: string;
  kind: string;
  file_path: string;
  start_line: number;
  end_line: number;
  signature: string | null;
}

export interface SearchResult extends Symbol {
  analyzed: boolean;
}

export interface TreeEntry {
  id: string;
  label: string;
  kind: string; // "directory" | file/class/method/…
  has_children: boolean;
  node_id?: string;
  qualified_name?: string;
  path?: string;
  dir?: string;
}

export interface RelationSymbol extends Symbol {
  edge_kind?: string;
  edge_line?: number | null;
}

export interface NodeRelations {
  callers: RelationSymbol[];
  callees: RelationSymbol[];
  imports: RelationSymbol[];
  container: Symbol | null;
  children: Symbol[];
}

export interface NodeDetail {
  symbol: Symbol;
  analyzed: boolean;
  relations: NodeRelations;
}

export interface EgoNode {
  id: string;
  position: { x: number; y: number };
  data: Symbol & { is_focus: boolean };
}

export interface EgoEdge {
  id: string;
  source: string;
  target: string;
  kind: string;
}

export interface EgoGraph {
  focus: string;
  nodes: EgoNode[];
  edges: EgoEdge[];
}

export interface OverviewNodeDto {
  id: string;
  kind: "directory" | "file";
  label: string;
  path: string;
  coverage: { analyzed: number; total: number; fraction: number };
  internal_edges: number;
}

export interface OverviewEdgeDto {
  id: string;
  source: string;
  target: string;
  kind: string;
  weight: number;
}

export interface OverviewGraph {
  expanded: string[];
  nodes: OverviewNodeDto[];
  edges: OverviewEdgeDto[];
}

export interface RationaleItemRef {
  kind: "commit" | "pr" | "issue";
  /** Full commit SHA, or the PR / issue number as a string. */
  id: string;
  url?: string;
}

/** One constraint or risk, with where it came from. */
export interface RationaleItem {
  text: string;
  basis: "quoted" | "cited" | "inferred" | "unknown";
  refs: RationaleItemRef[];
  quote?: string;
}

/** What a card was built from (`RationaleCard.coverage`); every field is absent on an older card. */
export interface RationaleCoverage {
  line_commits?: number;
  context_commits?: number;
  context_omitted?: number;
  descriptions_missing?: number;
  full_prs_demoted?: number;
  threads_lost?: number;
  source?: "included" | "omitted" | "unavailable";
}

/** A price range in dollars (p50 to p90 of the sampled targets). */
export interface CostRange {
  low: number;
  high: number;
}

/** One level of the depth estimate; tokens and prices are `null` when hidden or unpriced. */
export interface DepthProfileLevel {
  calls: number;
  input_tokens: { p50: number; p90: number } | null;
  output_tokens: number | null;
  cost: CostRange | null;
  first_card: CostRange | null;
}

/** `GET /api/projects/<slug>/rationale/depth-profile`. */
export type DepthProfile =
  | { status: "computing" }
  | { status: "no_index" }
  | { status: "no_history" }
  | {
      status: "ready";
      head: string | null;
      computed_at: string;
      sampled: number;
      model: { provider: string; model: string | null; source: "pinned" | "served" | null; price_known: boolean };
      prices_as_of: string | null;
      output_source: "ledger" | "default";
      cost_hidden: boolean;
      levels: Record<"low" | "medium", DepthProfileLevel>;
      descriptions: { undescribed_share: number; per_commit_usd: number | null };
      cheaper_descriptions: {
        provider: string;
        model: string | null;
        per_commit_usd: number;
        current_per_commit_usd: number;
      } | null;
    };

export interface RationaleCard {
  status: "cached" | "not_generated" | "no_evidence";
  target?: { path: string; line_start: number; line_end: number };
  purpose?: string;
  why?: string;
  constraints?: RationaleItem[];
  tradeoffs?: string[];
  risks?: RationaleItem[];
  model?: string;
  provider?: string;
  cached_at?: string;
  evidence_count?: { commits: number; prs: number; issues: number };
  // Partial card (plan 49): absent or null (an older platform) means a complete card.
  partial?: boolean | null;
  describing?: number | null;
  completing?: boolean | null;
  /** Plans linked to the symbol (symbol scope); the key is absent when there are none. */
  plans?: PlanRef[];
  /** The level the card was built at; `reason` is empty on a read (it is not stored). */
  depth?: { requested: string; resolved: string; reason: string };
  /** What the next level would add for this target; `null` or absent at the ceiling. */
  deeper?: { level: string; adds: string } | null;
  coverage?: RationaleCoverage;
  /** Commits to the file newer than the card's context are not reflected. */
  context_stale?: boolean;
}

export const PLAN_STATUS_VALUES = ["shipped", "in_flight", "not_implemented"] as const;
export type PlanStatus = (typeof PLAN_STATUS_VALUES)[number];

export interface PlanHint {
  id: string;
  title?: string;
  n: number;
}

/** One committed plan, as the list and a rationale answer carry it. */
export interface PlanRef {
  stem: string;
  title: string;
  status: PlanStatus;
  uri: string;
  path?: string;
  present?: boolean;
  objective?: string | null;
  updated_at?: string;
  /** Beside a card only. */
  link?: "commit" | "pr" | "declared" | "file";
  hints?: PlanHint[];
  /** File-level answers only. */
  sections?: number[];
}

export interface PlanList {
  plans: PlanRef[];
  total: number;
  dir: string;
}

export interface PlanOutlineEntry {
  n: number;
  level: number;
  title: string;
  part: [number, number] | null;
  step: number | null;
}

export interface PlanRecord extends PlanRef {
  kind: "plan";
  reading?: string;
  path: string;
  present: boolean;
  objective: string | null;
  line_count: number;
  redacted_lines: number;
  updated_at: string;
  publishing_links: unknown;
  implementing_commits: { sha: string; subject: string; on_default_branch: boolean }[];
  implementing_commits_total: number;
  pull_requests: { number: number; title: string; state: string }[];
  pull_requests_total: number;
  paths: string[];
  paths_total: number;
  body: string;
  truncated: boolean;
  digest: string;
  outline: PlanOutlineEntry[];
}

export interface CommitDict {
  sha: string;
  subject: string;
  body: string | null;
  llm_description: string | null;
  author_name: string;
  author_email: string;
  authored_at: string;
  committed_at: string;
}

export interface PullRequestDict {
  number: number;
  title: string;
  html_url: string | null;
  state: string;
}

export interface IssueDict {
  number: number;
  title: string;
  html_url: string | null;
  state: string;
}

export interface EvidenceItem {
  commit: CommitDict;
  pull_requests: PullRequestDict[];
  issues: IssueDict[];
  source: string;
}

export interface EvidenceResponse {
  target: unknown;
  evidence: EvidenceItem[];
}

export interface HistoryResponse {
  path: string;
  include_renames: boolean;
  evidence: EvidenceItem[];
}

// ---- chat (serve/chat.py) -------------------------------------------------

export interface ChatProvider {
  provider: string;
  configured: boolean;
  default_model: string;
  default: boolean;
  // The merged `[chat].effort`: what a chat with no level of its own runs at (null = the provider's own default).
  default_effort?: string | null;
}

/** One chat mode as `GET /chat/modes` lists it; starters already name the project's area. */
export interface ChatModeInfo {
  id: string;
  label: string;
  description: string;
  starters: string[];
}

export interface ChatModes {
  /** The caller's last-used mode, else the project's `[chat].mode`, else engineer. */
  default: string;
  modes: ChatModeInfo[];
}

export interface ChatModel {
  id: string;
  display_name: string;
}

export interface ChatModels {
  provider: string;
  // "live" = fetched from the provider; "fallback" = the built-in short list,
  // used when listing failed (a scoped key can chat but not enumerate).
  source: "live" | "fallback";
  default_model: string;
  models: ChatModel[];
  error?: string;
}

export interface ChatSession {
  id: number;
  title: string;
  provider: string;
  model: string;
  created_at: string;
  updated_at: string;
  message_count?: number;
  // Chat harness v2: the session's own effort level (null = inherit) and whether a turn holds its lease right now.
  effort?: string | null;
  streaming?: boolean;
  // The session's chat mode (null on rows from before modes existed).
  mode?: string | null;
}

export interface ChatToolCall {
  id: string;
  name: string;
  arguments: Record<string, unknown>;
}

export interface ChatMessage {
  id: number;
  role: "user" | "assistant" | "tool";
  content: string;
  tool_calls: ChatToolCall[];
  tool_call_id: string | null;
  input_tokens: number | null;
  output_tokens: number | null;
  // Which provider/model produced this row — assistant rows only. Recorded
  // per row because the model can be switched mid-conversation.
  provider: string | null;
  model: string | null;
  // Why this assistant turn failed, if it did — persisted so the banner
  // survives a refresh instead of living only in the SSE stream.
  error: string | null;
  created_at: string;
  // Chat harness v2. `finish_reason` is why the provider stopped this row (`max_tokens` / `length` =
  // the output limit, `refusal` / `content_filter` = declined); `parent_id` is its place in the tree.
  finish_reason?: string | null;
  effort?: string | null;
  // The mode the turn ran under (assistant rows; null on user / tool rows and old rows).
  mode?: string | null;
  parent_id?: number | null;
  // The round's reasoning (summarized thinking), for display only; never copied or sent back.
  reasoning?: string | null;
  // The answer rating (turn-ending assistant rows only; null elsewhere): 1 up, -1 down.
  rating?: 1 | -1 | null;
  rating_reason?: string | null;
  rating_comment?: string | null;
  rated_at?: string | null;
}

/** Where a private suggestion stands. */
export type ChatDraftStatus = "open" | "saved" | "dismissed";

/** What saving a note draft led to; a preference draft answers `created` or `existing`. */
export type ChatDraftOutcome = "created" | "existing" | "own_pending" | "own_other" | "confirmed" | "other_pending";

/** The note a `propose_note` draft would save (`draft_view` in `serve/chat_memory.py`). */
export interface ChatDraftNote {
  body: string;
  kind: NoteKind;
  anchor: NoteAnchor;
  refs: string[];
  basis: "supported" | "not_checked";
  replaces: Note | null;
}

/** `GET /chat/drafts/{uid}`, and the answer of its save and dismiss. Only its owner can read it. */
export interface ChatDraft {
  draft_uid: string;
  kind: "note" | "preference";
  status: ChatDraftStatus;
  created_at: string;
  /** Open note drafts only. */
  note?: ChatDraftNote;
  /** Open preference drafts only. */
  body?: string;
  /** Saved drafts only, as are the four below. */
  outcome?: ChatDraftOutcome;
  note_id?: number | null;
  /** The note's current status, `null` when the note is gone. */
  note_status?: NoteStatus | null;
  preference_id?: number | null;
}

/** One of the caller's own chat preferences in this project. */
export interface ChatPreference {
  id: number;
  body: string;
  enabled: boolean;
  created_at: string;
  updated_at: string;
}

export interface ChatPreferences {
  preferences: ChatPreference[];
  limit: number;
}

/** The body of `rateMessage`; `reason` and `comment` go only with a `-1`. */
export interface ChatRatingBody {
  rating: 1 | -1;
  reason?: string;
  comment?: string;
}

/** The versions of one message: its siblings in the tree (same parent), ids ascending, `index` 1-based. */
export interface ChatVersions {
  index: number;
  count: number;
  siblings: number[];
}

export interface ChatTranscript extends ChatSession {
  /** The active path only, root to leaf. */
  messages: ChatMessage[];
  active_leaf_id?: number | null;
  /** Keyed by message id; only path rows that have siblings are present. */
  versions?: Record<string, ChatVersions>;
}

// The SSE frame union from serve/chat.py §7.2. `error` and `done` are both
// terminal — the UI must stop its spinner on either.
export type ChatEvent =
  | { type: "text_delta"; text: string }
  | { type: "reasoning_delta"; text: string }
  | { type: "tool_call"; id: string; name: string; arguments: Record<string, unknown> }
  | { type: "tool_result"; id: string; name: string; result: string }
  | { type: "round_limit"; rounds: number }
  // Chat harness v2: the reply hit the output limit and continues (its text keeps appending to the same
  // bubble); the model was nudged once after saying nothing; older tool results of this turn were elided.
  | { type: "continuation"; attempt: number }
  | { type: "empty_reply" }
  | { type: "context_trimmed"; rounds_elided: number }
  // A hard stop ended the turn (M2f-2); the terminal `done` frame follows it.
  | { type: "budget_exceeded"; scope: BudgetScope | null; message_id: number | null; message: string }
  | {
      type: "done";
      message_id: number | null;
      input_tokens: number | null;
      output_tokens: number | null;
      finish_reason: string | null;
    }
  // `code` (M2f-3): `no_llm_key` (with `provider`), `llm_unavailable` or `provider_error`;
  // `message` is the server's own text, kept for older clients and "Show details".
  | { type: "error"; message: string; code?: string; provider?: string };

// ---- portal (portal/routes.py) --------------------------------------------

export interface PortalUser {
  uid: string;
  display_name: string;
  role: string | null;
  // Production only (M2c). `email` is null for a GitHub account (M2d-1).
  email?: string | null;
  is_instance_admin?: boolean;
  // Production only (M2d-1).
  github_login?: string | null;
  avatar_url?: string | null;
  has_password?: boolean;
}

// The update-notice block (local `state.update`, `PUT /portal/update-check`, `GET /admin/config`).
export interface UpdateInfo {
  enabled: boolean | null;
  source: "do_not_track" | "env" | "setting" | "default" | null;
  current: string | null;
  latest: string | null;
  available: boolean;
  manual_steps: boolean;
  notes_url: string | null;
  upgrading_url: string;
  checked_at: string | null;
  error: "network" | "rate_limited" | "bad_response" | null;
}

// `GET /api/portal/state` is public. In degraded mode (the portal DB failed to
// migrate) the body is just `{ error }`.
export interface PortalState {
  mode?: string;
  setup_complete?: boolean;
  user?: PortalUser | null;
  port?: number;
  shared_folders?: string[];
  // Local mode: the filesystem type of the first shared folder (`fuse.grpcfuse`,
  // `virtiofs`, ...), probed once at start-up; null off Linux or without a folder.
  file_sharing?: string | null;
  // `null` only when the package metadata is missing.
  version?: string | null;
  // What the portal did when it started on a new port (computed once at start).
  port_change?: PortChange | null;
  // Local mode after setup: the update notice (null otherwise).
  update?: UpdateInfo | null;
  // Local mode: is CodeGraph hosted and running (counts only; the route is public).
  codegraph?: { available: boolean; live: number };
  // Production, org host: set while the caller's membership in this org still shows
  // the first-visit banner (M2f-3); cleared by `DELETE /api/org/welcome`.
  welcome?: { org_name: string; role: MemberRole } | null;
  // The organization the request is in (M2b); null before setup. `reader` is an
  // instance admin looking at an org they are not a member of (read-only).
  org?: PortalOrg | null;
  // Production only (M2c); a missing `host_kind` means local mode.
  host_kind?: "local" | "base" | "org";
  base_url?: string;
  bootstrap_required?: boolean;
  // Local mode: this machine's name, the prefilled name a platform shows for the connection.
  hostname?: string;
  // Usage & cost (M2f-2): `null` before setup or without an org.
  usage?: StateUsage | null;
  // Production only, platform configuration (plan 59 section 4.13). The route is public,
  // so the announcement is too. `can_create_org` leaves the org quota out.
  announcement?: { text: string; level: "info" | "warning" } | null;
  org_creation?: "everyone" | "admins";
  can_create_org?: boolean;
  error?: string;
}

/** One scope's spend this month against its budget (`state.usage.me` / `.org`). */
export interface UsageGauge {
  spent_usd: number;
  budget_usd: number | null;
  pct: number | null;
  hard_stop: boolean;
  /** The budget is spent and its hard stop is on: no new LLM spend for this scope. */
  blocked: boolean;
}

/** `GET /api/portal/state`'s `usage`: everything the sidebar and banners need. */
export interface StateUsage {
  /** `YYYY-MM`, UTC. */
  month: string;
  resets_at: string;
  /** The caller's own budget: production memberships only (`null` in local mode and for a reader). */
  me: UsageGauge | null;
  /** The org's spend: `org.usage` callers only (owners, org admins, readers; local mode's user). */
  org: UsageGauge | null;
  /** Projects at or over 50% of their budget, highest first (`org.usage` only). */
  projects_over: { slug: string; name: string; pct: number }[] | null;
}

export interface PortalOrg {
  slug: string;
  name: string;
  role: "owner" | "admin" | "member" | "reader" | (string & {});
  // What a member without a project grant gets on an unrestricted project (M2f-1).
  default_project_role?: "admin" | "contributor" | "viewer" | "none";
  // Production: set while a platform administrator suspends the org (plan 59, D6).
  suspended?: { at: string; reason: string } | null;
  // Only on a reader: when the platform administrator's read-only grant ends (D59).
  reader_until?: string;
}

// ---- port change (portal/port_change.py) ----------------------------------------

export interface PortChangeAgent {
  agent: string;
  file: string;
  // env: nothing rewritten, `hint` says what to do; manual: tracked or unparseable,
  // `line` is the entry to set (plus `diff` / `snippet`); skipped: see `reason`.
  action: "rewritten" | "up_to_date" | "env" | "manual" | "skipped";
  hint?: string;
  // The lines to set: the whygraph entry first, then the codegraph one when the
  // file carries ours. `line` (the first) is the fallback for an older portal.
  lines?: string[];
  line?: string;
  diff?: string | null;
  snippet?: string | null;
  reason?: string | null;
}

export interface PortChangeProject {
  slug: string;
  root: string;
  previous_port: number;
  markers: "rewritten" | "skipped";
  reason?: string;
  agents: PortChangeAgent[];
}

export interface PortChange {
  port: number;
  previous_port: number | null;
  projects: PortChangeProject[];
  // Initialized projects whose folder was not available at start.
  unmounted: { slug: string; root: string }[];
}

/** `GET /api/projects/{slug}`'s `port_change`: this project's item, or unmounted. */
export type ProjectPortChange =
  | PortChangeProject
  | { slug: string; root: string; unmounted: true; port: number };

export interface ProjectSummary {
  slug: string;
  name: string;
  source: "local" | "github" | "platform";
  // `null` for a production GitHub project: the server path is never sent there.
  root: string | null;
  remote_url: string | null;
  initialized: boolean;
  initialized_at: string | null;
  last_scan_at: string | null;
  created_at: string;
  root_status: "ok" | "missing" | "not_git";
  // `analyze` is whether the run may spend LLM tokens (a full scan).
  running_scan: { id: number; status: string; trigger: string; analyze?: boolean } | null;
  // Access (M2f-1): the caller's effective role and the project actions it grants.
  restricted?: boolean;
  my_role?: ProjectRole;
  permissions?: string[];
  // Status of the newest *ended* run, or `null` when none has ended yet.
  last_scan_status?: "ok" | "failed" | "interrupted" | "cancelled" | null;
  // `null` = up to date / never scanned; `commits_behind` is null after a history rewrite.
  stale: { commits_behind: number | null } | null;
  // False for a local-mode GitHub clone of an older build: listed, not scannable, removable.
  source_supported: boolean;
  // A production project GitHub no longer lets WhyGraph read (scans are refused).
  access_lost: boolean;
  access_lost_reason: AccessLostReason | null;
  // An imported repo's `owner/name` and the account the app is installed on.
  github_full_name: string | null;
  installation_account: string | null;
  // A `platform` project's link to its platform project (local mode, M2e); absent otherwise.
  link?: ProjectLink | null;
  // Why the caller cannot spend LLM tokens here (M2f-2): their role, or an exhausted
  // hard-stopped budget (`llm_block_scope` names it); the role wins when both apply.
  llm_block?: "role" | "budget_exceeded" | "org_suspended" | null;
  llm_block_scope?: BudgetScope | null;
  // This month's spend on the project: `project.usage` callers only.
  usage?: ProjectUsageBlock | null;
  // A GitHub import whose clone is still running (M2f-3).
  importing?: boolean;
  // Counts from the newest finished scan; `null` before the first one.
  last_scan_stats?: LastScanStats | null;
}

/** `ProjectSummary.last_scan_stats`: the coverage snapshot of the newest finished scan. */
export interface LastScanStats {
  commits: number;
  described_pct: number;
  rationale_cards: number;
  as_of: string;
  /** `"no_token"` when that scan skipped pull requests and issues for want of a GitHub token. */
  github?: "no_token" | null;
  /** The checkout's branch status at that scan (plan 64); `null` when the scan did not record one. */
  branch?: { current: string | null; default: string | null; ahead: number | null; behind: number | null } | null;
}

/** What a budget caps, as refusals and alerts name it. */
export type BudgetScope = "org" | "project" | "member";

/** A project payload's `usage` block. */
export interface ProjectUsageBlock {
  month_spend_usd: number;
  budget: { monthly_usd: number; hard_stop: boolean } | null;
  pct: number | null;
}

/** How a linked project's connection to its platform stands (plan section 4.11). */
export type LinkStatus = "ok" | "access_lost" | "removed" | "revoked" | "unreachable" | "update_required";

/** A user's effective role on one project (M2f-1). */
export type ProjectRole = "admin" | "contributor" | "viewer";

/** `_summary`'s `link` of a `platform` project. The three URLs are built by the server. */
export interface ProjectLink {
  platform_origin: string;
  org: string;
  remote_slug: string;
  status: LinkStatus;
  status_reason: string | null;
  last_platform_head: string | null;
  // The platform's `[rationale]` depth and effective ceiling as its last status answer said; `null` until one did.
  rationale_depth?: string | null;
  rationale_max_depth?: string | null;
  // The caller's role on the platform project as last reported; `null` until seen.
  // A viewer has no chat there.
  project_role: ProjectRole | null;
  explorer_url: string;
  chat_url: string;
  manage_url: string;
  notes_url: string;
}

export type AccessLostReason = "no_access" | "git_access_denied" | "repo_deleted" | "tracked_whygraph_state";

export interface AgentFilesStatus {
  /** `null` for a project initialized before the manifest existed. */
  installed_version: string | null;
  current_version: string | null;
  outdated: boolean;
}

export interface ProjectDetails extends ProjectSummary {
  agents: string[];
  missing_key: string | null;
  // `null` in production (no MCP endpoint there).
  mcp_url: string | null;
  // The repo's 1.x / agent-file state, recomputed on every read; `null` while
  // the project folder is unusable.
  detected?: Detected | null;
  port_change?: ProjectPortChange | null;
  // The installed vs packaged agent-file version (the upgrade manifest); `null`
  // in production, without a configured agent or a usable folder.
  agent_files?: AgentFilesStatus | null;
  stats: {
    commits: number;
    described: number;
    described_pct: number;
    /** Core coverage; `null` before the first complete core pass. */
    core_described_pct?: number | null;
    pull_requests: number;
    issues: number;
    rationale_cards: number;
  } | null;
}

// ---- portal setup / add wizard ------------------------------------------------

export interface RepoEntry {
  path: string;
  name: string;
  registered: boolean;
}

export interface CheckPathResult {
  path: string;
  /** Whether the path exists (BUG-9: a missing folder answers `path_missing`). */
  exists?: boolean;
  shared: boolean;
  is_git: boolean;
  protected: boolean;
  folder_suggestion: string | null;
  command: string | null;
  github: { slug: string; remote_url: string } | null;
}

export interface DetectedAgent {
  agent: string;
  file: string;
  key: string;
  shape: "stdio" | "http" | "unknown";
  stale: boolean;
  tracked: boolean;
}

// A `codegraph` entry that is not the portal's (`foreign` only).
export interface DetectedCodegraphEntry {
  agent: string;
  file: string;
  key: string;
  shape: "stdio" | "http" | "unknown";
  tracked: boolean;
}

export interface CustomDbPath {
  key: string;
  path: string;
  exists: boolean;
  message: string;
}

// The 1.x state a repo already carries; returned once, by `POST /api/projects`.
export interface Detected {
  existing_db: boolean;
  managed_hooks: string[];
  detected_agents: DetectedAgent[];
  custom_db_paths: CustomDbPath[];
  // The user's own CodeGraph wiring (Step 4a); absent on older portals.
  codegraph_entries?: DetectedCodegraphEntry[];
  // Files holding a CodeGraph instruction section.
  codegraph_sections?: string[];
  codegraph_hooks?: string[];
}

export interface ImportReport {
  found: boolean;
  error: string | null;
  secrets_moved: string[];
  dropped: { key: string; hint: string }[];
  custom_db_paths: CustomDbPath[];
  warnings: string[];
}

export interface AddProjectResult {
  project: ProjectDetails;
  detected: Detected;
  import: ImportReport;
  // The scan queued for the new project; `null` when none was (`scan_error` says why).
  initial_run_id?: number | null;
  scan_error?: string;
}

export type AddProjectBody =
  | { source: "local"; path: string; name?: string; token?: string }
  | { source: "github"; installation_id: number; repo_id: number; name?: string }
  | { source: "platform"; link_id: string; path: string };

/** A v2 config layer (`[llm]`, `[analyze]`, ... as nested tables). */
export type ConfigDict = Record<string, unknown>;

/** `GET .../areas/suggest`: at most 12 candidate `[areas]` entries. */
export interface AreasSuggestResponse {
  suggestions: { name: string; paths: string[]; labels: string[]; description: string }[];
}

/** `GET .../areas/ai/estimate`: the model the AI suggestion would use and what it would cost. */
export type AreasAiEstimate = Pick<ScanEstimate, "model" | "tokens" | "cost" | "missing_key"> & { cost_hidden?: boolean };

/** `POST .../areas/ai`: suggestions plus what the checks left out. */
export interface AreasAiResponse {
  suggestions: AreasSuggestResponse["suggestions"];
  dropped: { areas: number; paths: number; labels: number; descriptions: number };
  model: { provider: string; model: string };
  tokens_in: number | null;
  tokens_out: number | null;
}

export interface SecretStatus {
  set: boolean;
  hint: string | null;
  unreadable?: boolean;
}

export interface SecretsView {
  llm: Record<string, SecretStatus>;
  github_token: SecretStatus;
}

/** Write-only: a string sets, `null` deletes, an absent key leaves it alone. */
export interface SecretsPatch {
  llm?: Record<string, string | null>;
  github_token?: string | null;
}

export interface ConfigPut {
  config?: ConfigDict;
  secrets?: SecretsPatch;
}

/** Fields both the project config and the portal defaults payloads gain (M2f-3). */
export interface ConfigViewExtras {
  // The caller cannot change anything here.
  read_only?: boolean;
  // The caller may test keys (`project.configure`, not linked).
  can_test_keys?: boolean;
  // Configurers only: when each key was last used.
  key_last_used?: { llm: Record<string, string | null>; github_token: string | null };
}

export interface ProjectConfigView extends ConfigViewExtras {
  config: ConfigDict;
  secrets: SecretsView;
  import: ImportReport;
  // A linked project: the platform owns its settings.
  managed_on_platform?: boolean;
  effective_keys?: Record<string, KeyScope>;
  // Whether the organization layer has a key per provider (no hint).
  inherited?: Record<string, { set: boolean }>;
  // The GitHub remote and where the token for it comes from.
  github?: { remote: string | null; token: "project" | "org" | "none" };
  // Present on a PUT response only.
  hooks?: unknown;
  hooks_error?: string | null;
}

export interface DefaultsView extends ConfigViewExtras {
  config: ConfigDict;
  secrets: SecretsView;
  no_provider_key: boolean;
  // Present on a PUT response only: projects whose own key for a provider was
  // cleared because the global endpoint they inherit changed.
  cleared_project_keys?: { slug: string; provider: string }[];
}

/** The outcome words of a key test. */
export type KeyTestResult =
  | "ok"
  | "rejected"
  | "rate_limited"
  | "unreachable"
  | "no_repo_access"
  | "unexpected";

/** `POST .../keys/{provider}/test` and `.../github-token/test`. */
export interface ModelListResponse {
  provider: string;
  source: "live" | "fallback";
  result: string;
  models: { id: string; display_name: string }[];
}

export interface KeyTestResponse {
  ok: boolean;
  result: KeyTestResult;
  scope_tested: string;
  checked_at: string;
}

export type FileStatus = "write" | "overwrite" | "skip" | "refused" | "needs_confirmation" | "delete";

export interface FileOutcome {
  file: string;
  status: FileStatus;
  agent: string | null;
  reason: string | null;
  snippet: string | null;
  diff: string | null;
  // `.claude/settings.json`: hook entries that run the WhyGraph helper but are not its own.
  foreign_hooks?: string | null;
  // Asset files: a team override in `.whygraph-overrides/`, and WhyGraph's change since it was written.
  override?: "replace" | "append" | "replace+append" | null;
  upstream_diff?: string | null;
}

export type OverlayWarningKind =
  | "unsafe"
  | "too_large"
  | "not_text"
  | "unknown_path"
  | "no_longer_bundled"
  | "append_unsupported"
  | "cannot_disable_merged"
  | "overlay_unreadable"
  | "marker_in_text"
  | "still_referenced"
  | "append_frontmatter"
  | "overridden_but_disabled"
  | "truncated"
  | (string & {});

export interface OverlayWarning {
  path: string;
  kind: OverlayWarningKind;
  detail?: string;
}

export interface InitBody {
  agents: string[];
  force?: boolean;
  dry_run?: boolean;
  confirm_tracked?: string[];
  agent_actions?: Record<string, "migrate" | "remove">;
  // Files whose foreign `codegraph` entry becomes the portal's.
  replace_codegraph?: string[];
  // Sent only with "Update agent files": accept WhyGraph's change behind a team override.
  acknowledge_upstream?: boolean;
  // The beta skills to switch on; omitted leaves them unchanged. Local projects only.
  beta_skills?: string[];
}

export interface InitResult {
  dry_run: boolean;
  gitignore_added: string[];
  hooks: { installed: string[]; removed: string[]; actions: Record<string, string> } | null;
  hooks_error: string | null;
  agent_files: FileOutcome[];
  asset_files: FileOutcome[];
  configured_agents: string[];
  needs_confirmation: string[];
  refused: string[];
  marker_written: boolean;
  // Non-blocking: a `codegraph` entry that is not the portal's (left as it was).
  foreign_codegraph?: { file: string; description: string }[];
  codegraph_hooks?: string[];
  // Non-blocking problems in `.whygraph-overrides/` (absent from older responses).
  overlay_warnings?: OverlayWarning[];
  initialized: boolean;
  custom_db_paths: CustomDbPath[];
  // A linked project's leftover `.whygraph/whygraph.db`, which is never opened.
  ignored_db?: string | null;
  // The scan queued after the initialization; `null` when none was (`scan_error` says why).
  initial_run_id?: number | null;
  scan_error?: string;
}

export interface ScanEstimate {
  commits: number;
  upper_bound: boolean;
  large_commits: number;
  model: { provider: string | null; model: string | null };
  // `tokens` and `cost` are `null` when `cost_hidden` is set (the caller lacks `project.usage`).
  tokens: {
    input: number;
    output: number;
    input_range: { low: number; high: number };
    output_range: { low: number; high: number };
  } | null;
  cost_hidden?: true;
  cost: {
    usd: number;
    low: number;
    high: number;
    currency: string;
    prices_as_of: string;
  } | null;
  missing_key: string | null;
  /** Pending per-file slices of bulk commits (also described by Describe all); optional, older fixtures omit it. */
  file_slices?: number;
  /** The core set's own estimate; `null` until a first complete pass. Optional, older fixtures omit it. */
  core?: ScanEstimateCore | null;
  /** Non-null once a core pass has started and none has completed. */
  core_progress?: { done: number; total: number } | null;
}

/**
 * Which commits a Describe run covers: `core_commits` is Describe core without the
 * per-file slices of large commits (the cheapest), `core` with them, `all` everything.
 */
export type DescribeScope = "all" | "core" | "core_commits";

/** `ScanEstimateCore.commits_only`: Describe core without the per-file slices. */
export interface ScanEstimateFigure {
  commits: number;
  file_slices: number;
  tokens?: ScanEstimate["tokens"];
  cost?: ScanEstimate["cost"];
}

/** `ScanEstimate.core`: what Describe core would cost. */
export interface ScanEstimateCore {
  commits: number;
  file_slices: number;
  files: number;
  selection: "codegraph" | "all_text";
  /** HEAD moved since the last complete core pass. */
  stale: boolean;
  as_of: string;
  upper_bound?: boolean;
  large_commits?: number;
  model?: { provider: string | null; model: string | null };
  tokens?: ScanEstimate["tokens"];
  cost?: ScanEstimate["cost"];
  /** The same figure without the per-file slices; optional, older fixtures omit it. */
  commits_only?: ScanEstimateFigure;
}

export type ScanRunStatus =
  | "queued"
  | "running"
  | "ok"
  | "failed"
  | "interrupted"
  | "cancelled";

/** The `codegraph` block of a run's `result` event and `summary` (`scan/child.py`). */
export interface ScanCodegraphSummary {
  status: "ok" | "failed" | "skipped";
  error?: string;
  files?: number | null;
  /** The index's recorded state after the step: `complete`, `partial`, `indexing`, `failed`, or null. */
  index_state?: string | null;
}

/** The fields of a run's `summary` the UI reads (the backend may add more). */
export interface ScanRunSummary {
  status?: string;
  elapsed_sec?: number;
  phase_timings?: Record<string, number>;
  crawlers?: { name: string; status: string; summary?: string; error?: string; warning?: string }[];
  analyze_skipped?: string | null;
  exit_code?: number;
  moved?: boolean;
  error?: string;
  merged_into?: number;
  /** `"user"` when someone cancelled the run, `"budget"` when a hard stop did (vs. a merged or orphaned one). */
  cancelled_by?: string;
  /** What the run's LLM calls cost (M2f-2); a zero block when it made none. */
  usage?: ScanRunUsage;
  /** What the run was expected to cost (M2f-3); `project.usage` callers only. */
  estimate?: ScanRunEstimate;
  /** The coverage snapshot taken at the end of the run. */
  coverage?: { commits: number; described: number; described_pct: number; rationale_cards: number };
  /** Stored only for a Describe core run (`"core_commits"` without the file slices); absent means all. */
  describe_scope?: "core" | "core_commits";
  /** The CodeGraph step's outcome. */
  codegraph?: ScanCodegraphSummary;
  /** `"no_token"` when the run skipped pull requests and issues for want of a GitHub token. */
  github?: "no_token" | null;
  /** A production GitHub project: whether the sync cloned the repository. */
  cloned?: boolean;
  /** Whether a sync went on to scan. */
  scanned?: boolean;
  [k: string]: unknown;
}

/** `summary.estimate` of a scan run: the cost guard's figure when it was queued. */
export interface ScanRunEstimate {
  commits: number;
  cost_usd: number | null;
  [k: string]: unknown;
}

/** `summary.usage` of a scan run. */
export interface ScanRunUsage {
  calls: number;
  input_tokens: number;
  output_tokens: number;
  cost_usd: number;
  cost_source: CostSource | null;
}

/** `GET .../scans/{id}/log`: the tail (at most 64 KiB) of a run's log. */
export interface ScanLog {
  run_id: number;
  text: string;
  size: number;
  truncated: boolean;
}

export interface DeleteProjectBody {
  strip_agent_entries?: boolean;
  confirm_tracked?: string[];
  confirm_name?: string;
  /** Omitted: the server resolves it from the mode. Ignored for a linked project. */
  delete_history?: boolean;
}

export interface DeleteProjectResult {
  removed: string;
  hooks: unknown;
  agent_files: FileOutcome[];
  checkout_deleted: boolean;
  history_deleted: boolean;
  warnings: string[];
  // A removed linked project (M2e): whether this machine's token was revoked on the platform.
  token_revoked?: boolean;
  // Why the token was or was not revoked (M2f-3); `token_revoked` stays for older readers.
  token_revoke_result?: string;
  // Production (plan 59): the removal only hid the project; an administrator can restore it.
  soft?: boolean;
}

export interface ScanRunRow {
  id: number;
  kind: "scan" | "sync";
  trigger: string;
  analyze: boolean;
  status: ScanRunStatus;
  queued_at?: string | null;
  requested_by: RunPerson | null;
  cancelled_by?: RunPerson | null;
  started_at: string | null;
  finished_at: string | null;
  summary: ScanRunSummary | null;
  // `project.usage` callers only.
  cost_usd?: number | null;
  estimate_usd?: number | null;
}

/** A scan run's requester or canceller; `null` where it is typed means System. */
export interface RunPerson {
  uid: string;
  label: string;
}

/** One run, as the scan routes return it. */
export type ScanRun = ScanRunRow;

/** `GET .../scans` query filters (M2f-3). */
export interface ScanFilters {
  before?: number;
  limit?: number;
  status?: string[];
  trigger?: string[];
  type?: "full" | "quick" | "sync";
  requester?: string;
}

// The scan events stream (`portal/runner.py`): the child's JSONL events plus the
// runner's own `sync` / `error` / `end` / `shutdown` frames.
export type ScanEvent =
  | { type: "start"; phase_total: number; phases?: string[] }
  | { type: "phase"; phase: number; title: string }
  | {
      type: "task";
      name: string;
      completed?: number;
      total?: number | null;
      description?: string;
    }
  | {
      type: "result";
      status: "ok" | "failed";
      elapsed_sec?: number;
      crawlers?: { name: string; status: string; summary?: string; error?: string }[];
      codegraph?: ScanCodegraphSummary;
      [k: string]: unknown;
    }
  | {
      type: "sync";
      status: "cloning" | "fetching" | "ok" | "failed";
      moved?: boolean;
      error?: string;
      full_name?: string;
      cloned?: boolean;
    }
  | { type: "error"; message: string }
  | { type: "end"; run_id: number; status: ScanRunStatus; summary: ScanRunSummary | null }
  /** The stream was cut because the viewer lost access (signed out, removed, disabled); the run goes on. */
  | { type: "end"; run_id: number; status: null; summary: null; reason: "access_revoked" }
  | { type: "shutdown"; run_id: number };

// ---- transport --------------------------------------------------------------

/** One invalid field of a `422 invalid_request` (FastAPI's validation `detail`). */
export interface FieldError {
  /** Where, without the `body` / `query` / `path` prefix: `"title"`, `"grants.0.role"`. */
  path: string;
  msg: string;
}

/**
 * A failed API call. `status` is `0` when the portal could not be reached at all
 * (`code: "portal_unreachable"`). Never render `message` directly: the error
 * registry (`lib/apiErrors.ts`) words every code; the server's own text stays
 * in `serverMessage` for the "Show details" disclosure.
 */
export class ApiError extends Error {
  /** The server's own text (or the transport's), for "Show details". */
  readonly serverMessage: string;
  /** The invalid fields of a `422 invalid_request`; `undefined` otherwise. */
  readonly fields?: FieldError[];

  constructor(
    public status: number,
    message: string,
    // The portal's machine-readable `code` (`setup_required`, `not_found`, ...).
    public code?: string,
    // Extra top-level fields of the error body (`command`, `folder_suggestion`, `keys`, ...).
    public extra: Record<string, unknown> = {},
  ) {
    super(message);
    this.serverMessage = message;
    if (Array.isArray(extra.fields)) this.fields = extra.fields as FieldError[];
  }
}

// Every request - GETs included - carries this header. The portal refuses a
// request without it (403): a cross-origin page cannot add a custom header
// without a CORS preflight, which is the CSRF guard (`portal/security.py`).
const CLIENT_HEADERS = { "X-WhyGraph-Client": "1" } as const;

function init(method: string, body?: unknown, signal?: AbortSignal): RequestInit {
  const headers: Record<string, string> = { ...CLIENT_HEADERS };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  return {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
    signal,
  };
}

/** A raw (non-JSON) request body, still carrying the client header (the CSRF guard). */
function rawInit(method: string, body: Blob, contentType: string): RequestInit {
  return { method, headers: { ...CLIENT_HEADERS, "Content-Type": contentType }, body };
}

// The public base URL, set by the root gate from the portal state (production only).
let baseUrl: string | null = null;

/** Tell the transport where the sign-in page lives; `null` in local mode. */
export function setBaseUrl(url: string | null): void {
  baseUrl = url;
}

export type ErrorMode = "local" | "production";

// The portal's mode, for the error registry's mode-aware wording. Set once by the
// root gate when `GET /api/portal/state` lands (the QueryClient is module-local
// to main.tsx, so the registry cannot read the state from it).
let errorMode: ErrorMode = "local";

/** Tell the error registry which portal it words errors for. */
export function setErrorMode(mode: ErrorMode): void {
  errorMode = mode;
}

/** The mode {@link setErrorMode} last set (`"local"` until then). */
export function getErrorMode(): ErrorMode {
  return errorMode;
}

// An org host without a session answers `401 login_required`: send the browser to
// the base host's sign-in with a way back. `bad_credentials` (also 401) never gets
// here, and the base host's own /signin never redirects to itself. `reauth=1` tells
// the sign-in page the org host sent the person back (a session that ended, or a
// cookie the org host never received).
function redirectToSignIn(): void {
  if (!baseUrl) return;
  let base: URL;
  try {
    base = new URL(baseUrl);
  } catch {
    return;
  }
  if (window.location.origin === base.origin && window.location.pathname === "/signin") return;
  hardNavigate(`${base.origin}/signin?next=${encodeURIComponent(window.location.href)}&reauth=1`);
}

// Admin app (plan 59, D48): set once `GET /api/admin/me` has answered, so a 401 that
// follows is "the session ended" (`reauth=1`) and a first visit's 401 is not.
let adminSessionSeen = false;

/** Whether an admin session answered in this page load (the admin shell sets it). */
export function setAdminSessionSeen(seen: boolean): void {
  adminSessionSeen = seen;
}

// A signed-out admin call answers `401 admin_login_required`: send the browser to
// the base host's admin sign-in with an absolute way back (`safe_admin_redirect`).
// It does nothing without a base URL or on `/admin/login` itself (no reload loop).
function redirectToAdminLogin(): void {
  if (!baseUrl) return;
  let base: URL;
  try {
    base = new URL(baseUrl);
  } catch {
    return;
  }
  if (window.location.origin === base.origin && window.location.pathname === "/admin/login") return;
  const reauth = adminSessionSeen ? "&reauth=1" : "";
  hardNavigate(`${base.origin}/admin/login?next=${encodeURIComponent(window.location.href)}${reauth}`);
}

// FastAPI's validation `loc` starts with where the value came from; the rest is the field.
const LOC_SOURCES = new Set(["body", "query", "path", "header", "cookie"]);

function fieldErrors(detail: unknown[]): FieldError[] {
  return detail.map((item) => {
    const entry = (item ?? {}) as { loc?: unknown; msg?: unknown };
    const loc = Array.isArray(entry.loc) ? entry.loc.map(String) : [];
    const path = (LOC_SOURCES.has(loc[0]) ? loc.slice(1) : loc).join(".");
    return { path, msg: typeof entry.msg === "string" ? entry.msg : "is not valid" };
  });
}

async function failure(res: Response): Promise<ApiError> {
  const body: unknown = await res.json().catch(() => null);
  const fallback = res.statusText || `HTTP ${res.status}`;
  if (!body || typeof body !== "object" || Array.isArray(body)) return new ApiError(res.status, fallback);
  const { detail, error, code, ...extra } = body as Record<string, unknown>;
  const retryAfter = Number(res.headers?.get?.("Retry-After"));
  if (Number.isFinite(retryAfter) && retryAfter > 0 && extra.retry_after === undefined) {
    extra.retry_after = retryAfter;
  }
  const serverCode = typeof code === "string" ? code : undefined;
  if (res.status === 401 && serverCode === "login_required") redirectToSignIn();
  if (res.status === 401 && serverCode === "admin_login_required") redirectToAdminLogin();
  if (Array.isArray(detail)) {
    // A 422 from request validation: `detail` is a list of {loc, msg, type}.
    const fields = fieldErrors(detail);
    const text = fields.map((f) => (f.path ? `${f.path}: ${f.msg}` : f.msg)).join("; ");
    return new ApiError(res.status, text || (typeof error === "string" ? error : fallback), serverCode ?? "invalid_request", {
      ...extra,
      fields,
    });
  }
  const message = typeof detail === "string" ? detail : typeof error === "string" ? error : fallback;
  return new ApiError(res.status, message, serverCode, extra);
}

/**
 * `fetch`, with a network failure turned into `ApiError(0, ..., "portal_unreachable")`.
 * An `AbortError` (the chat's Stop, a cancelled query) is rethrown unchanged, so a
 * deliberate stop never reads as "portal unreachable".
 */
async function request(input: string, options: RequestInit): Promise<Response> {
  try {
    return await fetch(input, options);
  } catch (err) {
    if ((err as { name?: unknown } | null)?.name === "AbortError") throw err;
    if (err instanceof TypeError) {
      throw new ApiError(0, err.message || "the portal could not be reached", "portal_unreachable");
    }
    throw err;
  }
}

// Turn a Response into JSON, with clear errors. A non-JSON body on a 200 (e.g. an
// unmatched route falling through to the SPA's index.html) becomes a plain
// ApiError instead of a cryptic "did not match the expected pattern" JSON crash.
async function parse<T>(res: Response): Promise<T> {
  if (!res.ok) throw await failure(res);
  if (!res.headers.get("content-type")?.includes("application/json")) {
    throw new ApiError(res.status, "unexpected non-JSON response from the API");
  }
  return res.json() as Promise<T>;
}

// The Explorer endpoints take everything in the query string; the chat and
// portal endpoints take JSON bodies.
async function send<T>(method: string, path: string, body?: unknown): Promise<T> {
  return parse<T>(await request(`/api${path}`, init(method, body)));
}

const get = <T>(path: string) => send<T>("GET", path);

const q = (qn: string) => encodeURIComponent(qn);

// ---- portal-level calls -----------------------------------------------------

export const portalApi = {
  state: () => get<PortalState>("/portal/state"),
  projects: () => get<{ projects: ProjectSummary[] }>("/projects"),
  project: (slug: string) => get<ProjectDetails>(`/projects/${encodeURIComponent(slug)}`),
  setup: (display_name: string) =>
    send<{ setup_complete: boolean; user: PortalUser }>("POST", "/portal/setup", { display_name }),
  repos: (query = "") =>
    get<{ repos: RepoEntry[]; truncated: boolean }>(`/portal/repos?q=${encodeURIComponent(query)}`),
  checkPath: (path: string) => send<CheckPathResult>("POST", "/portal/check-path", { path }),
  defaults: () => get<DefaultsView>("/portal/defaults"),
  // Tests the organization layer's (local: the portal default) key for a provider.
  defaultsKeyTest: (provider: string) =>
    send<KeyTestResponse>("POST", `/portal/defaults/keys/${encodeURIComponent(provider)}/test`),
  // Model-id suggestions for the organization layer's key (owners; always 200).
  defaultsModels: (provider: string) =>
    get<ModelListResponse>(`/portal/defaults/models/${encodeURIComponent(provider)}`),
  setUpdateCheck: (enabled: boolean) => send<UpdateInfo>("PUT", "/portal/update-check", { enabled }),
  putDefaults: (body: ConfigPut) => send<DefaultsView>("PUT", "/portal/defaults", body),
  addProject: (body: AddProjectBody) => send<AddProjectResult>("POST", "/projects", body),
};

// ---- identity (portal/auth_routes.py, production only) ----------------------------

export interface Redirect {
  redirect: string;
}

export interface AccountView {
  uid: string;
  // Null for a GitHub account.
  email: string | null;
  display_name: string;
  is_instance_admin: boolean;
  github_login: string | null;
  avatar_url: string | null;
  has_password: boolean;
}

export interface OrgEntry {
  slug: string;
  name: string;
  role: string;
  url: string;
  // The caller's first visit to this org (the welcome flag).
  new?: boolean;
}

export interface AdminUser {
  uid: string;
  // Null for a GitHub account.
  email: string | null;
  display_name: string;
  is_instance_admin: boolean;
  github_login: string | null;
  has_password: boolean;
  disabled: boolean;
  created_at: string;
  org_count: number;
  // Phase 2 (plan 59, §4.6).
  owner_of: number;
  session_last_seen_at: string | null;
  deleted_at: string | null;
  // The uid of the administrator who deleted the account.
  deleted_by: string | null;
  erased: boolean;
}

/** One membership of a user (a deleted user's is the snapshot). */
export interface AdminMembership {
  org: string;
  name: string;
  role: MemberRole;
  owner: boolean;
  // Present on a deleted user's snapshot: the org itself is deleted.
  deleted?: boolean;
}

export interface AdminSession {
  id: string;
  kind: "user" | "admin";
  created_at: string;
  last_seen_at: string;
  user_agent: string | null;
}

export interface AdminToken {
  uid: string;
  org: string;
  project: string;
  project_name: string | null;
  client_name: string;
  created_at: string;
  last_used_at: string | null;
  revoked_at: string | null;
  revoked_reason: string | null;
}

/** `GET /api/admin/users/{uid}`. */
export interface AdminUserDetail extends AdminUser {
  memberships: AdminMembership[];
  sessions: AdminSession[];
  tokens: AdminToken[];
  spend: { org: string; spent_usd: number }[];
  events: AuditEventRow[];
}

export type MemberRole = "owner" | "admin" | "member";

// One org member (`portal/member_routes.py`); never an email.
export interface Member {
  uid: string;
  display_name: string;
  github_login: string | null;
  avatar_url: string | null;
  role: MemberRole;
  joined_at: string;
  disabled: boolean;
  // This month's spend (M2f-2): `GET /api/org/members` for `org.usage` callers only.
  month_spend_usd?: number;
  month_split?: { interactive: number; scans: number };
  // `org.members` holders only.
  grants?: MemberGrant[];
}

/** One project a member has a grant on (`project` is the slug). */
export interface MemberGrant {
  project: string;
  name: string;
  role: ProjectRole;
}

export interface AdminOrg {
  slug: string;
  name: string;
  url: string;
  member_count: number;
  created_at: string;
  // Phase 2 (plan 59, §4.7).
  project_count: number;
  owners: string[];
  suspended: { at: string; reason: string } | null;
  deleted_at: string | null;
  deleted_by: string | null;
  spend_mtd: number;
  // Null until the storage sampler exists (Phase 3), and for an org with no sample.
  storage_bytes: number | null;
  last_activity_day: string | null;
}

/** One member row of an organization's detail. */
export interface AdminOrgMember {
  uid: string;
  display_name: string;
  github_login: string | null;
  avatar_url?: string | null;
  role: MemberRole;
  joined_at: string;
  has_password: boolean;
  disabled: boolean;
}

export interface AdminOrgProject {
  slug: string;
  name: string;
  source: string;
  last_scan_at: string | null;
  last_run_status: string | null;
  access_lost_reason: string | null;
  storage_bytes: number | null;
  deleted_at: string | null;
}

export interface AdminOrgBudget {
  scope: string;
  monthly_usd: number;
  hard_stop: boolean;
  spent_usd: number;
  project: string | null;
  member: string | null;
}

/** `GET /api/admin/orgs/{slug}`. */
export interface AdminOrgDetail {
  slug: string;
  name: string;
  url: string;
  created_at: string;
  default_project_role: string;
  suspended: { at: string; reason: string; by?: string | null } | null;
  deleted_at: string | null;
  deleted_by: string | null;
  members: AdminOrgMember[];
  open_invitations: number;
  projects: AdminOrgProject[];
  budgets: AdminOrgBudget[];
  spend_mtd: number;
  rows: { usage_events: number; audit_events: number; agent_call_days: number };
}

export type SignupPolicy = "open" | "invite_only" | "closed";

// `settings` of `GET /api/admin/config` (plan 59, section 4.13); `updated_by` is a uid.
export interface AdminInstanceSettings {
  signup_policy: SignupPolicy;
  org_creation: "everyone" | "admins";
  max_orgs_per_user: number | null;
  max_projects_per_org: number | null;
  banner_text: string | null;
  banner_level: "info" | "warning";
  updated_at: string | null;
  updated_by: string | null;
}

export interface AdminConfig {
  settings: AdminInstanceSettings;
  instance: {
    base_url: string;
    // The base-URL self-check's warnings; `null` until it has run, `[]` when clean.
    base_check: string[] | null;
    version: string | null;
    update: UpdateInfo;
    github_app: { slug: string; client_id: string } | null;
    oauth_app: { client_id: string } | null;
    data_disk: { total: number; free: number } | null;
    postgres_bytes: number | null;
  };
}

// A partial update: only the keys a section owns; `null` clears a quota or the banner.
export type AdminConfigChanges = Partial<Omit<AdminInstanceSettings, "updated_at" | "updated_by">>;

export interface AllowlistEntry {
  id: number;
  github_login: string;
  note: string | null;
  created_at: string;
  // A uid.
  created_by: string | null;
  used_at: string | null;
}

export const authApi = {
  bootstrap: (body: { secret: string; email: string; display_name: string; password: string }) =>
    send<Redirect>("POST", "/auth/bootstrap", body),
  // GitHub sign-in (M2d-1): `start` returns GitHub's authorize URL; GitHub sends
  // the browser back to `/auth/github`, whose page posts `callback`.
  githubStart: (body: { next?: string }) => send<{ authorize_url: string }>("POST", "/auth/github/start", body),
  githubCallback: (body: { code: string; state: string }) =>
    send<Redirect>("POST", "/auth/github/callback", body),
  // Administration (plan 59): the password form and the GitHub flow of `/admin/login`.
  adminLogin: (body: { email: string; password: string; next?: string }) =>
    send<Redirect>("POST", "/auth/admin/login", body),
  githubAdminStart: (body: { next?: string }) =>
    send<{ authorize_url: string }>("POST", "/auth/github/admin/start", body),
  logout: () => send<Redirect>("POST", "/auth/logout"),
  reset: (body: { token: string; password: string }) => send<Redirect>("POST", "/auth/reset", body),
};

export const accountApi = {
  get: () => get<AccountView>("/account"),
  update: (display_name: string) => send<AccountView>("PATCH", "/account", { display_name }),
  orgs: () => get<OrgEntry[]>("/account/orgs"),
  // Production, base host (M2f-2).
  usage: () => get<AccountUsage>("/account/usage"),
};

// ---- connected portals (portal/connect_routes.py, production only) ----------------

/** The consent page's query: what a local portal sent in the address. */
export interface ConnectRequest {
  redirect_uri: string;
  code_challenge: string;
  code_challenge_method: string;
  state: string;
  client_name: string;
  org?: string;
  project?: string;
  /** The platform card's one-time intent (Phase 4): lets this page skip Allow when the server vouches for it. */
  intent?: string;
}

/** `POST /api/connect/validate`. Both URLs the page navigates to come from the server. */
export interface ConnectValidated {
  ok: true;
  client_name: string;
  port: number;
  org: string | null;
  project: string | null;
  orgs: { slug: string; name: string; role: string }[];
  cancel_url: string;
  /** True only when the request's intent was issued to this user for the hinted project and port. */
  pre_approved: boolean;
}

export interface ConnectProject {
  org: string;
  org_name: string;
  slug: string;
  name: string;
  github_full_name: string | null;
  access_lost: boolean;
}

/** Why a connection token was revoked (`REVOKED_REASONS` in `portal/models.py`). */
export type RevokedReason =
  | "user_revoked"
  | "admin_revoked"
  | "removed_locally"
  | "member_removed"
  | "member_left"
  | "user_disabled"
  | "project_deleted"
  | "org_deleted"
  | "idle"
  | "project_access_removed"
  | "user_deleted";

/** `GET /api/connect/tokens`: one of the caller's own connected portals. */
export interface MyConnection {
  uid: string;
  org: string | null;
  project: string | null;
  project_name: string | null;
  client_name: string;
  created_at: string;
  last_used_at: string | null;
  revoked_at: string | null;
  revoked_reason: RevokedReason | null;
}

/** `GET /api/projects/{slug}/connections`: a member's live token of that project. */
export interface ProjectConnection {
  uid: string;
  user_login: string | null;
  user_name: string | null;
  client_name: string;
  created_at: string;
  last_used_at: string | null;
  // Present with `include=revoked`.
  revoked_at?: string | null;
  revoked_reason?: RevokedReason | null;
}

/** The plan's name for a project's connection row. */
export type ConnectionRow = ProjectConnection;

/** `GET /api/projects/{slug}/connections/mine`: the caller's own machines linked to one project. */
export interface MyProjectConnection {
  uid: string;
  client_name: string;
  created_at: string;
  last_used_at: string | null;
}

export const connectApi = {
  validate: (body: ConnectRequest) => send<ConnectValidated>("POST", "/connect/validate", body),
  projects: () => get<ConnectProject[]>("/connect/projects"),
  authorize: (body: ConnectRequest & { org: string; project: string }) =>
    send<{ redirect: string; access_lost: boolean }>("POST", "/connect/authorize", body),
  tokens: () => get<MyConnection[]>("/connect/tokens"),
  revokeToken: (uid: string) => sendEmpty("DELETE", `/connect/tokens/${encodeURIComponent(uid)}`),
  projectConnections: (slug: string, opts: { includeRevoked?: boolean } = {}) =>
    get<ProjectConnection[]>(
      `/projects/${encodeURIComponent(slug)}/connections${opts.includeRevoked ? "?include=revoked" : ""}`,
    ),
  myProjectConnections: (slug: string) =>
    get<MyProjectConnection[]>(`/projects/${encodeURIComponent(slug)}/connections/mine`),
  connectIntent: (slug: string, port: number) =>
    send<{ intent: string; expires_in: number }>("POST", `/projects/${encodeURIComponent(slug)}/connect-intent`, {
      port,
    }),
  revokeProjectConnection: (slug: string, uid: string) =>
    sendEmpty("DELETE", `/projects/${encodeURIComponent(slug)}/connections/${encodeURIComponent(uid)}`),
};

// ---- connecting to a platform (portal/platform_routes.py, local mode only) ----------

export interface PlatformConnectBody {
  platform_url: string;
  client_name?: string;
  org?: string;
  project?: string;
  intent?: string;
}

/** What the platform sent back to `/connect/callback`. */
export interface PlatformCallbackBody {
  state: string;
  iss?: string;
  code?: string;
  error?: string;
}

export interface PendingPlatformLink {
  link_id: string;
  platform_origin: string;
  org: string;
  project: { slug: string; name: string; [key: string]: unknown };
  clone_url: string;
  /** One shell-quoted `cd <folder> && git clone <url>` per shared folder (built by the server). */
  clone_commands: { folder: string; command: string }[];
  /** A genuine name collision: that slug is a project here this link cannot reconnect. */
  slug_taken: boolean;
  /** The already-linked project this link reconnects (a new token), when it is one. */
  reconnect: { path: string; slug: string } | null;
  candidates: { path: string; name: string; match: "origin" }[];
  other_repos: { path: string; name: string }[];
  /** Origin-matching checkouts that are already a project here (remove it first). */
  already_projects: { path: string; slug: string }[];
}

export const platformApi = {
  connect: (body: PlatformConnectBody) =>
    send<{ authorize_url: string; platform_origin: string; known_platform: boolean }>(
      "POST",
      "/platform/connect",
      body,
    ),
  callback: (body: PlatformCallbackBody) => send<{ link_id: string }>("POST", "/platform/callback", body),
  pending: (linkId: string, refresh = false) =>
    get<PendingPlatformLink>(`/platform/pending/${encodeURIComponent(linkId)}${refresh ? "?refresh=1" : ""}`),
  abandon: (linkId: string) =>
    send<{ revoked: boolean }>("DELETE", `/platform/pending/${encodeURIComponent(linkId)}`),
};

export const orgsApi = {
  create: (body: { slug: string; name: string }) =>
    send<{ slug: string; url: string }>("POST", "/orgs", body),
  // The request's org (org host, owner, production only); the slug, typed, confirms it.
  remove: (confirm_slug: string) =>
    send<{ deleted: string; projects: number }>("DELETE", "/org", { confirm_slug }),
};

// ---- GitHub App (portal/github_app_routes.py, production only) -------------------

export interface GitHubInstallation {
  id: number;
  account_login: string;
  account_type: string;
  avatar_url: string | null;
  repository_selection: string;
}

export interface GitHubRepo {
  id: number;
  full_name: string;
  private: boolean;
  default_branch: string;
  /** Already a project in this org. */
  imported: boolean;
  /** Its project was removed (soft-deleted); an administrator can restore it. Check before `imported` (D47). */
  deleted?: boolean;
}

/** Query of `GET /api/github/installations/{id}/repos`. */
export interface InstallationReposQuery {
  q?: string;
  refresh?: boolean;
  page?: number;
}

/** Its answer; `total_count` is the filtered count. */
export interface InstallationRepos {
  repos: GitHubRepo[];
  total_count: number;
  page: number;
  per_page?: number;
  truncated?: boolean;
  // How many more repositories this org may import this hour.
  imports_left?: number;
}

/** GitHub's redirect query, as `/auth/github-app` received it (minus `error`). */
export interface GitHubAppCallbackBody {
  code?: string;
  state?: string;
  iss?: string;
  installation_id?: number;
  setup_action?: "install" | "update" | "request";
}

export const githubApi = {
  // Org host: GitHub's authorize URL, or with `install` the app's install page.
  authorize: (install = false) => send<{ url: string }>("POST", "/github/app/authorize", { install }),
  // Base host: the server names where to go next (`null` for a request it did not start).
  callback: (body: GitHubAppCallbackBody) =>
    send<{ return_to: string | null; requested?: boolean }>("POST", "/github/app/callback", body),
  installations: () => get<{ installations: GitHubInstallation[] }>("/github/installations"),
  // A bare number is the page (the form older callers use).
  repos: (installationId: number, opts: number | InstallationReposQuery = {}) => {
    const o = typeof opts === "number" ? { page: opts } : opts;
    const params = new URLSearchParams({ page: String(o.page ?? 1) });
    if (o.q) params.set("q", o.q);
    if (o.refresh) params.set("refresh", "1");
    return get<InstallationRepos>(`/github/installations/${installationId}/repos?${params}`);
  },
};

/** `GET /api/admin/me`: the admin session's own account and its two timestamps. */
export interface AdminMe {
  uid: string;
  display_name: string;
  github_login: string | null;
  avatar_url: string | null;
  has_password: boolean;
  session: { created_at: string; expires_at: string };
  // Live per-org reader grants, soonest first (plan 59, §4.4).
  reader_grants: AdminReaderGrant[];
}

export interface AdminReaderGrant {
  id: number;
  org_slug: string;
  org_name: string;
  org_url: string;
  expires_at: string;
}

/** One row of `GET /api/admin/projects` (plan 59, §4.8). */
export interface AdminProjectRow {
  org: string;
  org_deleted_at: string | null;
  slug: string;
  name: string;
  source: string;
  created_at: string;
  last_scan_at: string | null;
  last_run: { status: string; finished_at: string | null } | null;
  access_lost_reason: string | null;
  restricted: boolean;
  deleted_at: string | null;
  storage_bytes: number | null;
  spend_mtd: number;
}

/** A project's storage measurement, in bytes per part. */
export interface AdminStorageSample {
  day: string;
  measured_at: string;
  history_bytes: number;
  git_bytes: number;
  codegraph_bytes: number;
  worktree_bytes: number;
  runs_bytes: number;
  total_bytes: number;
}

/** `GET /api/admin/projects/{org}/{slug}`. */
export interface AdminProjectDetail {
  org: string;
  org_deleted_at: string | null;
  org_suspended: { at: string; reason: string | null } | null;
  slug: string;
  name: string;
  source: string;
  created_at: string;
  last_scan_at: string | null;
  access_lost_reason: string | null;
  restricted: boolean;
  deleted_at: string | null;
  deleted_by: string | null;
  overview: ProjectOverview;
  runs: ScanRunRow[];
  storage: {
    latest: AdminStorageSample | null;
    series: { from: string; to: string; columns: string[]; rows: [string, number][] };
  };
}

/** One thing the dashboard says needs the administrator (`GET /api/admin/stats/overview`). */
export interface AdminAttention {
  kind:
    | "scan_failed"
    | "access_lost"
    | "budget_stopped"
    | "base_check"
    | "update"
    | "password_owner"
    | "password_not_admin"
    | "org_suspended"
    | "deleted_with_data";
  org?: { slug: string; name: string };
  project?: { org: string; slug: string; name: string };
  user?: { uid: string; label: string };
  at?: string;
  bytes?: number;
  text?: string;
  count?: number;
  url?: string;
}

export interface AdminKpi {
  value: number;
  previous: number | null;
}

export interface AdminStatsOverview {
  from: string;
  to: string;
  kpis: {
    users: AdminKpi;
    orgs: AdminKpi;
    projects: AdminKpi;
    llm_spend_mtd: AdminKpi;
    tokens_mtd: AdminKpi;
    storage_bytes: AdminKpi;
    agent_calls_7d: AdminKpi;
  };
  attention: AdminAttention[];
}

/** A stacked series: the rows, and the server-built stack dict `readStack` turns into a chart's stack. */
export interface AdminStatsSeries {
  from: string;
  to: string;
  columns: string[];
  rows: unknown[][];
  stack: Record<string, unknown> | null;
}

export type AdminTopMetric = "spend" | "storage" | "agent_calls";

export interface AdminStatsTop {
  from: string;
  to: string;
  metric: AdminTopMetric;
  items: { slug: string; name: string; value: number }[];
}

export const adminApi = {
  me: () => get<AdminMe>("/admin/me"),
  logout: () => send<Redirect>("POST", "/admin/me/logout"),
  changePassword: (body: { current: string; new: string }) =>
    send<{ changed: boolean }>("POST", "/admin/me/password", body),
  config: () => get<AdminConfig>("/admin/config"),
  saveConfig: (body: AdminConfigChanges) => send<AdminInstanceSettings>("PUT", "/admin/config", body),
  allowlist: () => get<AllowlistEntry[]>("/admin/config/signup-allowlist"),
  addToAllowlist: (body: { github_login: string; note?: string }) =>
    send<AllowlistEntry & { added: boolean }>("POST", "/admin/config/signup-allowlist", body),
  removeFromAllowlist: (id: number) =>
    send<{ removed: boolean }>("DELETE", `/admin/config/signup-allowlist/${id}`),
  orgs: () => get<AdminOrg[]>("/admin/orgs"),
  org: (slug: string) => get<AdminOrgDetail>(`/admin/orgs/${encodeURIComponent(slug)}`),
  createOrg: (body: { slug: string; name: string; owner_uid: string }) =>
    send<{ slug: string; name: string; url: string }>("POST", "/admin/orgs", body),
  renameOrg: (slug: string, name: string) =>
    send<{ slug: string; name: string }>("PATCH", `/admin/orgs/${encodeURIComponent(slug)}`, { name }),
  suspendOrg: (slug: string, reason: string) =>
    send<unknown>("POST", `/admin/orgs/${encodeURIComponent(slug)}/suspend`, { reason }),
  unsuspendOrg: (slug: string) => send<unknown>("POST", `/admin/orgs/${encodeURIComponent(slug)}/unsuspend`),
  deleteOrg: (slug: string) =>
    send<unknown>("DELETE", `/admin/orgs/${encodeURIComponent(slug)}`, { confirm_slug: slug }),
  restoreOrg: (slug: string) => send<unknown>("POST", `/admin/orgs/${encodeURIComponent(slug)}/restore`),
  purgeOrg: (slug: string) =>
    send<unknown>("POST", `/admin/orgs/${encodeURIComponent(slug)}/purge`, { confirm_slug: slug }),
  readerGrant: (slug: string) =>
    send<{ id: number; org_url: string; expires_at: string }>(
      "POST",
      `/admin/orgs/${encodeURIComponent(slug)}/reader-grant`,
    ),
  revokeReaderGrant: (id: number) => sendEmpty("DELETE", `/admin/reader-grants/${id}`),
  addOrgMember: (slug: string, body: { uid: string; role: MemberRole }) =>
    send<AdminOrgMember>("POST", `/admin/orgs/${encodeURIComponent(slug)}/members`, body),
  setOrgMemberRole: (slug: string, uid: string, role: MemberRole) =>
    send<AdminOrgMember>(
      "PATCH",
      `/admin/orgs/${encodeURIComponent(slug)}/members/${encodeURIComponent(uid)}`,
      { role },
    ),
  removeOrgMember: (slug: string, uid: string) =>
    sendEmpty("DELETE", `/admin/orgs/${encodeURIComponent(slug)}/members/${encodeURIComponent(uid)}`),
  deleteProject: (org: string, slug: string, confirm_name: string) =>
    send<DeleteProjectResult>(
      "DELETE",
      `/admin/projects/${encodeURIComponent(org)}/${encodeURIComponent(slug)}`,
      { confirm_name },
    ),
  restoreProject: (org: string, slug: string) =>
    send<unknown>("POST", `/admin/projects/${encodeURIComponent(org)}/${encodeURIComponent(slug)}/restore`),
  purgeProject: (org: string, slug: string, confirm_name: string) =>
    send<DeleteProjectResult>(
      "POST",
      `/admin/projects/${encodeURIComponent(org)}/${encodeURIComponent(slug)}/purge`,
      { confirm_name },
    ),
  projects: () => get<{ projects: AdminProjectRow[] }>("/admin/projects"),
  project: (org: string, slug: string) =>
    get<AdminProjectDetail>(`/admin/projects/${encodeURIComponent(org)}/${encodeURIComponent(slug)}`),
  rescanProject: (org: string, slug: string) =>
    send<{ run_id: number }>(
      "POST",
      `/admin/projects/${encodeURIComponent(org)}/${encodeURIComponent(slug)}/rescan`,
    ),
  cancelProjectRun: (org: string, slug: string, runId: number) =>
    send<{ run_id: number; was?: string }>(
      "POST",
      `/admin/projects/${encodeURIComponent(org)}/${encodeURIComponent(slug)}/scans/${runId}/cancel`,
    ),
  projectRunLog: (org: string, slug: string, runId: number) =>
    get<{ run_id: number; text: string; size: number; truncated: boolean }>(
      `/admin/projects/${encodeURIComponent(org)}/${encodeURIComponent(slug)}/scans/${runId}/log`,
    ),
  measureProjectStorage: (org: string, slug: string) =>
    send<{ measured: boolean; sample: AdminStorageSample | null }>(
      "POST",
      `/admin/projects/${encodeURIComponent(org)}/${encodeURIComponent(slug)}/storage`,
    ),
  statsOverview: (from: string, to: string) =>
    get<AdminStatsOverview>(`/admin/stats/overview?${new URLSearchParams({ from, to })}`),
  statsSeries: (metric: "spend" | "scans", from: string, to: string) =>
    get<AdminStatsSeries>(`/admin/stats/series?${new URLSearchParams({ metric, from, to })}`),
  statsTop: (metric: AdminTopMetric, from: string, to: string) =>
    get<AdminStatsTop>(`/admin/stats/top?${new URLSearchParams({ metric, limit: "10", from, to })}`),
  users: () => get<AdminUser[]>("/admin/users"),
  user: (uid: string) => get<AdminUserDetail>(`/admin/users/${encodeURIComponent(uid)}`),
  deleteUser: (uid: string, confirm: string) =>
    send<{ deleted: string; orgs: string[] }>("DELETE", `/admin/users/${encodeURIComponent(uid)}`, { confirm }),
  restoreUser: (uid: string) =>
    send<{ restored: { org: string; role: string; deleted?: boolean }[]; skipped: unknown[] }>(
      "POST",
      `/admin/users/${encodeURIComponent(uid)}/restore`,
    ),
  eraseUser: (uid: string, confirm: string) =>
    send<{ erased: string }>("POST", `/admin/users/${encodeURIComponent(uid)}/erase`, { confirm }),
  revokeSessions: (uid: string, kind?: "user" | "admin") =>
    send<{ revoked: number }>(
      "DELETE",
      `/admin/users/${encodeURIComponent(uid)}/sessions`,
      kind ? { kind } : undefined,
    ),
  revokeSession: (uid: string, id: string) =>
    send<{ revoked: number }>(
      "DELETE",
      `/admin/users/${encodeURIComponent(uid)}/sessions/${encodeURIComponent(id)}`,
    ),
  revokeToken: (uid: string, tokenUid: string) =>
    sendEmpty("DELETE", `/admin/users/${encodeURIComponent(uid)}/tokens/${encodeURIComponent(tokenUid)}`),
  setAdmin: (uid: string, is_instance_admin: boolean) =>
    send<unknown>("PATCH", `/admin/users/${encodeURIComponent(uid)}`, { is_instance_admin }),
  setDisabled: (uid: string, disabled: boolean) =>
    send<unknown>("PATCH", `/admin/users/${encodeURIComponent(uid)}`, { disabled }),
  resetLink: (uid: string) =>
    send<{ url: string }>("POST", `/admin/users/${encodeURIComponent(uid)}/reset-link`),
};

// A call answered with `204 No Content` (no JSON body to parse).
async function sendEmpty(method: string, path: string): Promise<void> {
  const res = await request(`/api${path}`, init(method));
  if (!res.ok) throw await failure(res);
}

// Org members (`portal/member_routes.py`): org host, production only.
export const membersApi = {
  list: () => get<Member[]>("/org/members"),
  // An account is added at once (a `Member`); anyone else gets an invitation (`pending: true`).
  add: (body: { github_login: string; role: MemberRole; grants?: ProjectGrant[] }) =>
    send<Member | PendingInvite>("POST", "/org/members", body),
  setRole: (uid: string, role: MemberRole) =>
    send<Member>("PATCH", `/org/members/${encodeURIComponent(uid)}`, { role }),
  remove: (uid: string) => sendEmpty("DELETE", `/org/members/${encodeURIComponent(uid)}`),
  leave: () => sendEmpty("DELETE", "/org/membership"),
};

/** A project grant carried by an invitation or a new member. */
export interface ProjectGrant {
  project: string;
  role: ProjectRole;
}

/** One invitation as `GET /api/org/invitations` lists it (never an email). */
export interface Invitation {
  uid: string;
  github_login: string;
  role: MemberRole;
  status: "open" | "expired" | "redeemed" | "revoked";
  invited_by: { uid: string; display_name: string; github_login: string | null } | null;
  created_at: string;
  expires_at: string;
  redeemed_at: string | null;
  revoked_at: string | null;
  grants: ProjectGrant[];
}

/** The `201` of an invite for someone with no account yet. */
export type PendingInvite = Invitation & { pending: true };

export const invitationsApi = {
  list: () => get<Invitation[]>("/org/invitations"),
  revoke: (uid: string) => sendEmpty("DELETE", `/org/invitations/${encodeURIComponent(uid)}`),
};

// Org settings (`PATCH /api/org`, `POST /api/org/transfer`; production, org host).
export const orgSettingsApi = {
  patch: (body: { name?: string; default_project_role?: "contributor" | "viewer" | "none" }) =>
    send<{ slug: string; name: string; default_project_role: string }>("PATCH", "/org", body),
  transfer: (user_uid: string, confirm_slug: string) =>
    send<unknown>("POST", "/org/transfer", { user_uid, confirm_slug }),
};

/** One person on a project's access list (`GET /api/projects/<slug>/access`). */
export interface AccessPerson {
  uid: string;
  login: string | null;
  name: string;
  avatar: string | null;
  org_role: MemberRole;
  project_role: ProjectRole | null;
  source: "org_admin" | "grant" | "default";
  // Their spend on this project this month (M2f-2).
  month_spend_usd?: number;
}

export interface ProjectAccessData {
  restricted: boolean;
  org_default: "admin" | "contributor" | "viewer" | "none";
  people: AccessPerson[];
  invitations: { uid: string; github_login: string; role: ProjectRole; created_at: string; expires_at: string }[];
}

export const accessApi = (slug: string) => {
  const base = `/projects/${encodeURIComponent(slug)}/access`;
  return {
    get: () => get<ProjectAccessData>(base),
    setRestricted: (restricted: boolean) => send<{ restricted: boolean }>("PATCH", base, { restricted }),
    setGrant: (uid: string, role: ProjectRole) => send<unknown>("PUT", `${base}/${encodeURIComponent(uid)}`, { role }),
    removeGrant: (uid: string) => sendEmpty("DELETE", `${base}/${encodeURIComponent(uid)}`),
  };
};

/** One agent token of a project's agent endpoint (`portal/agent_endpoint_routes.py`); the raw token is never in a list. */
export interface AgentToken {
  uid: string;
  name: string;
  created_by: string | null;
  created_at: string;
  last_used_at: string | null;
  revoked_at: string | null;
  revoked_reason: string | null;
}

export interface AgentEndpointData {
  enabled: boolean;
  files: boolean;
  url: string;
  max_tokens: number;
  tokens: AgentToken[];
}

export const agentEndpointApi = (slug: string) => {
  const base = `/projects/${encodeURIComponent(slug)}/agent-endpoint`;
  return {
    get: () => get<AgentEndpointData>(base),
    patch: (body: { enabled?: boolean; files?: boolean }) =>
      send<{ enabled: boolean; files: boolean }>("PATCH", base, body),
    // The only answer that carries the raw token: show it once, never cache it.
    createToken: (name: string) => send<AgentToken & { token: string }>("POST", `${base}/tokens`, { name }),
    revokeToken: (uid: string) => sendEmpty("DELETE", `${base}/tokens/${encodeURIComponent(uid)}`),
  };
};

/** One persisted security event (`portal/audit_store.py` `_row`). */
export interface AuditEventRow {
  id: number;
  created_at: string;
  org: string | null;
  actor: { uid: string | null; label: string | null } | null;
  event: string;
  target: string | null;
  // A user uid as "Name (@login)", a project slug as its name.
  target_label?: string | null;
  ip: string | null;
  fields: Record<string, unknown>;
}

export interface AuditFilters {
  event?: string;
  actor?: string;
  // The admin log only: an org slug, and `orgless` for events that belong to no org (§4.9).
  org?: string;
  scope?: "all" | "orgless";
  from?: string;
  to?: string;
  before?: number;
}

function auditQuery(f: AuditFilters): string {
  const params = new URLSearchParams();
  for (const [k, v] of Object.entries(f)) if (v !== undefined && v !== "") params.set(k, String(v));
  const qs = params.toString();
  return qs ? `?${qs}` : "";
}

export const auditApi = {
  org: (f: AuditFilters = {}) =>
    get<{ events: AuditEventRow[]; next: number | null }>(`/org/audit${auditQuery(f)}`),
  admin: (f: AuditFilters = {}) =>
    get<{ events: AuditEventRow[]; next: number | null }>(`/admin/audit${auditQuery(f)}`),
  adminCsv: async (f: AuditFilters = {}): Promise<Blob> => {
    const { before: _before, ...rest } = f;
    const res = await request(`/api/admin/audit.csv${auditQuery(rest)}`, init("GET"));
    if (!res.ok) throw await failure(res);
    return res.blob();
  },
  // A fetch (the `X-WhyGraph-Client` header is required, so a plain link would be refused).
  csv: async (f: AuditFilters = {}): Promise<Blob> => {
    const { before: _before, ...rest } = f;
    const res = await request(`/api/org/audit.csv${auditQuery(rest)}`, init("GET"));
    if (!res.ok) throw await failure(res);
    return res.blob();
  },
};

// ---- usage & cost (portal/usage_routes.py, portal/budget_routes.py; M2f-2) ------
//
// Money is a JSON number (costs to 6 places, budgets to cents); a token sum is
// `null` when no row in it reported that kind of token.

export type UsageGroup = "project" | "member" | "task" | "model" | "source" | "machine" | "day";
export type UsageTask = "analyze" | "rationale" | "chat" | "embed";
export type UsageSource = "scan" | "explorer" | "chat" | "mcp" | "agent";
export type CostSource = "provider" | "estimated" | "unpriced";
export type KeyScope = "project" | "org" | "environment" | "none";

/** The query of every usage route. `from` is inclusive, `to` exclusive (UTC days); both default to this month. */
export interface UsageQuery {
  from?: string;
  to?: string;
  project?: string;
  /** A member's uid, or `"system"`. */
  member?: string;
  task?: UsageTask | string;
  source?: UsageSource | string;
  /** The served model (else the requested one). */
  model?: string;
  scan_run?: number;
  /** A chat session id: needs `project` (ids are per project). */
  chat_session?: number;
  group?: UsageGroup;
  sort?: "time" | "cost";
  /** The previous page's `next`. */
  before?: string;
}

export interface UsageTotals {
  calls: number;
  input_tokens: number | null;
  output_tokens: number | null;
  cache_read_tokens: number | null;
  cache_write_tokens: number | null;
  reasoning_tokens: number | null;
  cost_usd: number;
  /** Calls with no price: their tokens count, their cost does not. */
  unpriced_calls: number;
}

/** Interactive (chat, generate, agent calls, backfill) vs. scans started. */
export interface UsageSplit {
  interactive: { calls: number; cost_usd: number };
  scans: { calls: number; cost_usd: number };
}

export interface UsageDay {
  day: string;
  calls: number;
  cost_usd: number;
  input_tokens: number;
  output_tokens: number;
}

/**
 * One row of a `group=` breakdown, sorted costliest first (`day` by date).
 * `key` is the filter value: a project slug, a member uid, a connection id, or the
 * task / source / model itself; `null` for System, a deleted member, and the
 * machine buckets "Portal" / "Unknown machine".
 */
export interface UsageGroupRow extends UsageTotals, UsageSplit {
  key: string | number | null;
  label: string;
  /** `group=member` only. */
  top_project?: { slug: string; name: string; cost_usd: number } | null;
}

export interface UsageReport {
  range: { from: string; to: string };
  totals: UsageTotals;
  split: UsageSplit;
  /** One entry per day of the range, empty days included. */
  series: UsageDay[];
  /** Empty without `group`. */
  groups: UsageGroupRow[];
}

/** One LLM call (`GET /api/usage/calls`). */
export interface UsageCall {
  id: number;
  created_at: string;
  project_slug: string | null;
  project_name: string | null;
  actor_label: string | null;
  user_uid: string | null;
  source: UsageSource | string;
  task: UsageTask | string;
  provider: string;
  model_requested: string | null;
  model_served: string | null;
  key_scope: KeyScope | string;
  input_tokens: number | null;
  output_tokens: number | null;
  cache_read_tokens: number | null;
  cache_write_tokens: number | null;
  reasoning_tokens: number | null;
  cost_usd: number | null;
  cost_source: CostSource | string;
  price_version: string | null;
  scan_run_id: number | null;
  chat_session_id: number | null;
  /** The linked portal's machine name, for an agent call. */
  client_name: string | null;
  /** A commit SHA, a file path or a qualified name; never prompt text. */
  subject: string | null;
}

export interface UsageCallsPage {
  items: UsageCall[];
  /** Pass as `before` for the next page; `null` on the last. */
  next: string | null;
}

/** `GET /api/projects/{slug}/usage`: one project, with its members' spend (production). */
export interface ProjectUsageReport extends Omit<UsageReport, "groups"> {
  members: UsageGroupRow[];
}

/** A downloaded CSV, and whether the server cut it at 50,000 rows. */
export interface UsageCsv {
  blob: Blob;
  filename: string;
  truncated: boolean;
}

export interface Budget {
  monthly_usd: number;
  hard_stop: boolean;
  /** `null` for the member default (it caps each member separately). */
  spent_usd: number | null;
  pct: number | null;
}

export interface BudgetAlert {
  scope: BudgetScope;
  label: string | null;
  threshold: 50 | 75 | 100 | number;
  crossed_at: string;
  spent_usd: number | null;
}

/** `GET /api/budgets`. Local mode has no member parts. */
export interface BudgetsView {
  month: string;
  resets_at: string;
  org: Budget | null;
  member_default: Budget | null;
  members: (Budget & { uid: string; label: string | null })[];
  projects: (Budget & { slug: string; name: string })[];
  /** This month's threshold crossings. */
  alerts: BudgetAlert[];
  /** This month's calls with no price, which no money budget counts. */
  unpriced_calls: number;
}

export interface BudgetBody {
  monthly_usd: number;
  hard_stop: boolean;
}

/** A budget write's target. */
export type BudgetTarget =
  | { scope: "org" }
  | { scope: "member_default" }
  | { scope: "member"; uid: string }
  | { scope: "project"; slug: string };

/** One row of the merged price table (USD per million tokens). */
export interface PriceRow {
  provider: string;
  model: string;
  input_per_mtok: number | null;
  output_per_mtok: number | null;
  cache_read_per_mtok: number | null;
  cache_write_per_mtok: number | null;
  origin: "bundled" | "override";
  /** An override's last change; `null` for a bundled row (`as_of` dates those). */
  updated_at: string | null;
}

export interface PricesView {
  as_of: string;
  rows: PriceRow[];
}

export interface PriceBody {
  provider: string;
  model: string;
  input_per_mtok: number;
  output_per_mtok: number;
  cache_read_per_mtok?: number | null;
  cache_write_per_mtok?: number | null;
}

/** `GET /api/account/usage` (base host, production): the caller's spend this month in each org. */
export interface AccountUsage {
  month: string;
  resets_at: string;
  orgs: {
    slug: string;
    name: string;
    /** The org's origin; its My usage page is `url + "/usage/me"`. */
    url: string;
    spent_usd: number;
    calls: number;
    budget_usd: number | null;
    pct: number | null;
    hard_stop: boolean;
  }[];
}

function usageQuery(f: UsageQuery): string {
  const params = new URLSearchParams();
  for (const [k, v] of Object.entries(f)) if (v !== undefined && v !== null && v !== "") params.set(k, String(v));
  const qs = params.toString();
  return qs ? `?${qs}` : "";
}

/** The file name a `Content-Disposition` header names, or `fallback`. */
function attachmentName(res: Response, fallback: string): string {
  const header = res.headers.get("content-disposition") ?? "";
  const match = /filename="?([^";]+)"?/i.exec(header);
  return match?.[1] ?? fallback;
}

async function fetchCsv(path: string, fallback: string): Promise<UsageCsv> {
  const res = await request(`/api${path}`, init("GET"));
  if (!res.ok) throw await failure(res);
  return {
    blob: await res.blob(),
    filename: attachmentName(res, fallback),
    truncated: res.headers.get("x-whygraph-truncated") === "1",
  };
}

/**
 * The usage read routes for one viewpoint: `org` (`/api/usage*`, `org.usage`) or
 * `me` (`/api/usage/me*`, production; the server forces the caller and ignores
 * `member`). Both answer the same shapes.
 */
export function usageApi(scope: "org" | "me") {
  const base = scope === "me" ? "/usage/me" : "/usage";
  return {
    report: (f: UsageQuery = {}) => get<UsageReport>(`${base}${usageQuery(f)}`),
    calls: (f: UsageQuery = {}) => get<UsageCallsPage>(`${base}/calls${usageQuery(f)}`),
    // A fetch, not a link: the `X-WhyGraph-Client` header is required. `before` is not a CSV filter.
    csv: (f: UsageQuery = {}) => {
      const { before: _before, sort: _sort, ...rest } = f;
      return fetchCsv(`${base}.csv${usageQuery(rest)}`, scope === "me" ? "whygraph-my-usage.csv" : "whygraph-usage.csv");
    },
  };
}

/** Where a budget target is written. */
function budgetPath(target: BudgetTarget): string {
  switch (target.scope) {
    case "org":
      return "/budgets/org";
    case "member_default":
      return "/budgets/member-default";
    case "member":
      return `/budgets/members/${encodeURIComponent(target.uid)}`;
    case "project":
      return `/projects/${encodeURIComponent(target.slug)}/budget`;
  }
}

export const budgetsApi = {
  get: () => get<BudgetsView>("/budgets"),
  /** `422 invalid_amount` / `budget_above_org`, `409 budget_below_children`, `403 forbidden`, `404 not_member`. */
  put: (target: BudgetTarget, body: BudgetBody) => send<Budget>("PUT", budgetPath(target), body),
  remove: (target: BudgetTarget) => sendEmpty("DELETE", budgetPath(target)),
};

export const pricesApi = {
  get: () => get<PricesView>("/prices"),
  /** `422 bad_provider` / `bad_model` / `invalid_price` (with `field`). */
  put: (body: PriceBody) => send<PriceRow>("PUT", "/prices", body),
  // By query, not path: OpenRouter model ids contain `/`.
  revert: (provider: string, model: string) =>
    sendEmpty("DELETE", `/prices?${new URLSearchParams({ provider, model })}`),
};

export const projectUsageApi = (slug: string) => ({
  report: (f: Omit<UsageQuery, "project" | "group" | "sort" | "before"> = {}) =>
    get<ProjectUsageReport>(`/projects/${encodeURIComponent(slug)}/usage${usageQuery(f)}`),
});

// ---- project overview (portal/overview_routes.py; M2f-3) ----------------------

export interface OverviewCoveragePoint {
  run_id: number;
  at: string;
  commits: number;
  described: number;
  described_pct: number;
  rationale_cards: number;
}

export type OverviewEventKind = "import" | "first_scan" | "full_scan" | "describe" | "failed" | "budget_stop";

/** `GET /api/projects/{slug}/overview`. */
/** One tool's tally on the Overview; the three measures are `null` for a `v1:` kind (not measured) and `mean_ms` also without a timed call. */
export interface AgentKindStat {
  kind: string;
  calls: number;
  errors: number | null;
  internal_errors: number | null;
  mean_ms: number | null;
}

export interface ProjectOverview {
  coverage: { points: OverviewCoveragePoint[] };
  events: { run_id: number; at: string; kind: OverviewEventKind }[];
  last_failure: { run_id: number; at: string; message: string } | null;
  // `project.usage` callers only.
  usage: {
    month: string;
    spent_usd: number;
    budget_usd: number | null;
    pct: number | null;
    by_task: { task: string; calls: number; cost_usd: number }[];
  } | null;
  agents: {
    days: { day: string; mcp: number; agent: number }[];
    total_calls: number;
    llm_calls: number;
    // `null` without `project.usage`.
    llm_cost_usd: number | null;
    // Over every kind, not only the listed ones.
    errors: number;
    internal_errors: number;
    by_kind: AgentKindStat[];
    // Production, `project.usage` only.
    people: { label: string; calls: number; last_day: string | null }[] | null;
    // Production, `project.configure` only.
    connections: { client_name: string; user_label: string | null; last_used_at: string | null }[] | null;
    last_call_day: string | null;
    // The Chat assistant's own tool calls (names and counts only), kept apart from agent activity.
    chat_tools: { total_calls: number; errors: number; internal_errors: number; by_kind: AgentKindStat[] };
  };
  // Local mode with a CodeGraph host; `null` / absent otherwise.
  codegraph?: CodegraphOverview | null;
}

export type CodegraphServerState = "off" | "starting" | "live" | "restart_window" | "unavailable";

/** The overview's `codegraph` block (portal/codegraph_host.py `snapshot` plus the overview's own reads). */
export interface CodegraphOverview {
  server: {
    state: CodegraphServerState;
    pid: number | null;
    since: string | null;
    shared: boolean;
    available: boolean;
  };
  enabled: boolean;
  last_call_at: string | null;
  last_sync: {
    at: string;
    duration_ms: number;
    result: "ok" | "failed" | "timeout" | "killed";
    changed_files?: number;
  } | null;
  sync_failures_10m: number;
  sync_paused_until: string | null;
  guard: { ok: boolean; paths: string[]; checked_at: string } | null;
  index: { present: boolean; files: number | null; state?: string | null };
  withheld_tools: string[];
  last_index_failure: { run_id: number; at: string; message: string } | null;
  since_start: {
    calls: number;
    waited: number;
    still_updating: number;
    refresh_failed: number;
    busy: number;
    refused: number;
    timeouts: number;
    sum_wait_ms: number;
    max_wait_ms: number;
  };
}

// ---- onboarding (portal/onboarding_routes.py; M2f-3) ---------------------------

export type OnboardingItemId = "llm_key" | "project" | "agent" | "github" | "invite";

/** `GET /api/onboarding`: an item that does not apply is omitted. */
export interface Onboarding {
  items: { id: OnboardingItemId; done: boolean; can_act: boolean }[];
}

/** `GET /api/orgs/slug-check?slug=` (production, base host). */
export interface SlugCheck {
  slug: string;
  available: boolean;
  reason: "invalid" | "reserved" | "taken" | null;
}

export const onboardingApi = {
  onboarding: () => get<Onboarding>("/onboarding"),
  // Clears the caller's own welcome flag in the request's org (production, org host).
  dismissWelcome: () => sendEmpty("DELETE", "/org/welcome"),
  slugCheck: (slug: string) => get<SlugCheck>(`/orgs/slug-check?slug=${encodeURIComponent(slug)}`),
};

// ---- project notes ----------------------------------------------------------

export type NoteKind = "decision" | "constraint" | "gotcha" | "convention" | "purpose" | "instruction";
export type NoteStatus = "proposed" | "confirmed" | "retired";
export type NoteAnchorKind = "project" | "area" | "path" | "symbol" | "range";
export type NoteAnchorState = "current" | "changed" | "missing" | "unknown" | "n/a";
export type NoteSource = "human" | "chat" | "mcp" | "analysis";
export type NoteRetireReason = "rejected" | "outdated" | "wrong";

export interface NoteAnchor {
  kind: NoteAnchorKind;
  path?: string;
  line_start?: number;
  line_end?: number;
  qualified_name?: string;
  area?: string;
}

/** One applied import, as `GET /transfer` lists it. */
export interface TransferImportRow {
  id: number;
  imported_at: string;
  imported_by: string;
  imported_by_name: string | null;
  source_label: string;
  source_mode: string;
  whygraph_version: string;
  /** The stored result blocks of the import; `{}` or missing keys on an older or unreadable row. */
  counts: Partial<Pick<ImportResult, "notes" | "rationale" | "descriptions" | "chats">> & {
    purpose_runs?: ImportResult["purpose_runs"] | number;
  };
}

export interface TransferStatus {
  scanned: boolean;
  imported_rationale: number;
  // Commit and file descriptions a Claude Code session made.
  claude_descriptions: number;
  max_bundle_bytes: number;
  imports: TransferImportRow[];
}

/** A confirmed note that will reach agents broadly once imported (plan 42, Q5); `body` is verbatim. */
export interface WideNote {
  kind: string;
  anchor: string;
  target?: string | null;
  body: string;
  unresolved_area?: boolean;
}

/** The result of an import or its dry run (plan 42 section 7.2). */
export interface ImportResult {
  applied: boolean;
  source: { mode: string; label: string; whygraph_version: string; exported_at?: string | null };
  repo: { matched_roots: number; source_origin?: string | null; target_origin?: string | null };
  notes: {
    inserted: { proposed: number; confirmed: number; retired: number };
    skipped_duplicate: number;
    skipped_purpose: number;
    skipped_oversize: number;
    skipped_denied: number;
    skipped_instruction: number;
    refs_unresolved: number;
    revision_unlinked: number;
    downgraded: number;
  };
  wide_confirmed: WideNote[];
  purpose_runs: { inserted: number };
  /** `partial` (with a generic `error`) only when a batch failed after the core commit: the counts are what landed. */
  rationale: { inserted: number; existing: number; inactive_model: number; skipped_oversize: number; partial?: boolean; error?: string };
  descriptions: { filled: number; replaced: number; kept_target: number; missing_commit: number; skipped_oversize: number; partial?: boolean; error?: string };
  chats: { sessions: number; matched_existing: number; skipped_oversize: number; messages: number; providers: string[] };
  config: {
    present: boolean;
    invalid: string[];
    changes: { key: string; from: unknown; to: unknown }[];
    applied: boolean;
    error: string | null;
  };
  backup: { written: boolean; skipped_low_disk: boolean; path: string | null };
}

/** One note as `/notes` serves it (`mcp.notes.NoteView` plus the proposer's and confirmer's names). */
/** A text check on a confirmed constraint note (`absent`: must not appear, `present`: must appear). */
export interface NoteCheck {
  kind: "absent" | "present";
  text: string;
  glob: string;
}

export type NoteCheckState = "holds" | "broken" | "unknown";

export interface Note {
  id: number;
  kind: NoteKind;
  body: string;
  status: NoteStatus;
  anchor: NoteAnchor;
  anchor_state: NoteAnchorState;
  commits_since?: number | null;
  source: NoteSource;
  origin: string;
  /** A `link:` origin: the connected machine's name, when the platform has one. */
  origin_name?: string | null;
  proposed_by: string;
  proposed_by_name?: string | null;
  /** The proposer came in with an imported bundle (plan 42); the name is display-only provenance. */
  proposed_by_imported?: boolean;
  proposed_at: string;
  confirmed_by?: string | null;
  confirmed_by_name?: string | null;
  confirmed_by_imported?: boolean;
  confirmed_at?: string | null;
  reconfirmed_by?: string | null;
  reconfirmed_at?: string | null;
  retired_by?: string | null;
  retired_at?: string | null;
  retire_reason?: string | null;
  edited_on_confirm?: boolean;
  refs?: string[];
  supersedes_id?: number | null;
  resource?: string;
  duplicate?: boolean;
  /** `GET /notes/{id}` only. */
  superseded_by_ids?: number[];
  /** The text check of a constraint note, or `null`. */
  check?: NoteCheck | null;
  /** Only on a single-note view and the for-target view; absent from list views. */
  check_state?: NoteCheckState | null;
  /** A suggested note: the quote it came from (UI only); `null` for an imported one. */
  evidence?: NoteEvidence | null;
}

/** Where a suggested note came from (`note_suggestion`); the quote is untrusted repository text. */
export interface NoteEvidence {
  quote: string;
  ref: string | null;
  path: string | null;
  run_id: number;
  url: string | null;
}

export interface NotesSummary {
  proposed: number;
  proposed_by_agents: number;
  confirmed: number;
}

export interface NoteFilters {
  status?: NoteStatus;
  attention?: boolean;
  limit?: number;
  before_id?: number;
}

export interface NoteProposal {
  body: string;
  kind: NoteKind;
  anchor: NoteAnchor;
  refs?: string[];
  supersedes_id?: number;
  check?: NoteCheck;
}

/** One confirmed team instruction (`GET .../instructions`, plan 74). */
export type TeamInstruction = { id: number; body: string; confirmed_at: string | null };

/** A rules file's state; `off` when no agent is set up or the project is not initialized. */
export type InstructionsFileState = "ok" | "none" | "off" | "pending" | "blocked" | "stale" | "gone";

/** One agent's rules file (`files` of `GET .../instructions`, plan 83). */
export type InstructionsFile = {
  agent: string;
  path: string;
  state: InstructionsFileState;
  reason: string | null;
};

/** `GET .../instructions` (`portal/instructions_routes.py`); `state` is the overall state (`null` in production), `files` has one entry per set-up agent. */
export type TeamInstructions = {
  instructions: TeamInstruction[];
  used_chars: number;
  max_chars: number;
  source: "local" | "platform";
  platform_url: string | null;
  state: InstructionsFileState | null;
  reason: string | null;
  files: InstructionsFile[];
};

/** One recorded purpose run (`GET .../purpose` `last_run`); `cost_usd` is `null` without `project.usage`. */
export interface PurposeRun {
  status: string;
  model: string | null;
  provider: string | null;
  tokens_in: number | null;
  tokens_out: number | null;
  cost_usd: number | null;
  finished_at: string | null;
  sources: string[];
  error_code: string | null;
}

/** `GET .../purpose` and the `POST` answer (`portal/purpose_routes.py`). */
export interface PurposeState {
  confirmed: Note | null;
  proposed: Note | null;
  running: boolean;
  last_run: PurposeRun | null;
  /** `null` when the live note has no producing run. */
  stale: boolean | null;
  can_generate: boolean;
  estimate: Pick<ScanEstimate, "model" | "tokens" | "cost" | "missing_key"> & { cost_hidden?: boolean };
  /** POST only: the inputs had not changed, nothing was run. */
  unchanged?: boolean;
}

/** One recorded suggest run (`GET .../note-suggestions` `last_run`); `cost_usd` is absent or `null` without `project.usage`. */
export interface SuggestRun {
  id: number;
  status: string;
  proposed: number;
  finished_at: string | null;
  provider: string | null;
  model: string | null;
  tokens_in: number | null;
  tokens_out: number | null;
  /** Counts by source kind, and the document paths under `doc`. */
  sources: Record<string, number | string[]>;
  instructions_cut: boolean;
  error_code: string | null;
  cost_usd?: number | null;
}

/** The cost estimate of a Suggest notes run (same shape as `AreasAiEstimate`). */
export type SuggestEstimate = SuggestState["estimate"];

/** `GET .../note-suggestions` and the `POST` answer (`portal/suggest_routes.py`). */
export interface SuggestState {
  running: boolean;
  /** Suggested notes waiting for review. */
  pending: number;
  can_suggest: boolean;
  has_github_data: boolean;
  /** Merged pull requests that wait for the next GitHub scan. */
  stale_prs: number;
  estimate: Pick<ScanEstimate, "model" | "tokens" | "cost" | "missing_key"> & { cost_hidden?: boolean };
  last_run: SuggestRun | null;
  /** POST only: nothing new to read, no run started. */
  unchanged?: boolean;
}

/** The fixed codes a search-index sync ends with (`ERROR_CODES` in `analyze/embeddings.py`); never provider text. */
export type SearchIndexError =
  | "no_key"
  | "rejected"
  | "bad_request"
  | "rate_limited"
  | "input_rejected"
  | "unreachable"
  | "budget"
  | "unexpected";

/** `GET .../search-index` and the `POST .../search-index/rebuild` answer (`portal/search_routes.py`). */
export interface SearchIndexState {
  /** The resolved `[search].mode`. */
  mode: "keyword" | "semantic";
  provider: string | null;
  /** `[search].model`, else the provider's default; `null` with neither. */
  model: string | null;
  /** Which of the three the project's own layer does not set. */
  inherited: { mode: boolean; provider: boolean; model: boolean };
  /** The stored key of the resolved provider; `not_needed` in keyword mode and for Ollama. */
  key: "set" | "missing" | "not_needed";
  /** Default-branch commits with a vector, those the provider refused, and all of them. */
  embedded: number;
  failed: number;
  total: number;
  running: boolean;
  last_error: SearchIndexError | string | null;
  /** POST only: a sync ran already, so it runs once more after it ends. */
  queued?: boolean;
}

// ---- project-scoped calls ---------------------------------------------------

/**
 * The project-scoped API. Every data call lives under `/api/projects/<slug>`, so
 * a component holds a *slug*, not a base URL that could go stale on a switch.
 * Pair every use with a query key from {@link projectKey}.
 */
export function projectApi(slug: string) {
  const base = `/projects/${encodeURIComponent(slug)}`;
  return {
    slug,
    // ---- management (portal/routes.py) --------------------------------------
    config: () => get<ProjectConfigView>(`${base}/config`),
    putConfig: (body: ConfigPut) => send<ProjectConfigView>("PUT", `${base}/config`, body),
    init: (body: InitBody) => send<InitResult>("POST", `${base}/init`, body),
    requestScan: (body: { trigger?: "manual" | "hook" | "describe"; analyze?: boolean; scope?: DescribeScope } = {}) =>
      send<{ run_id: number }>("POST", `${base}/scans`, body),
    scans: (f: ScanFilters = {}) => {
      const params = new URLSearchParams();
      if (f.before !== undefined) params.set("before", String(f.before));
      if (f.limit !== undefined) params.set("limit", String(f.limit));
      if (f.status?.length) params.set("status", f.status.join(","));
      if (f.trigger?.length) params.set("trigger", f.trigger.join(","));
      if (f.type) params.set("type", f.type);
      if (f.requester) params.set("requester", f.requester);
      const qs = params.toString();
      return get<{ runs: ScanRunRow[]; next?: number | null }>(`${base}/scans${qs ? `?${qs}` : ""}`);
    },
    scan: (runId: number) => get<ScanRun>(`${base}/scans/${runId}`),
    // Named apart from the graph `overview(expanded)` below.
    projectOverview: () => get<ProjectOverview>(`${base}/overview`),
    // The shared CodeGraph server's log tail; `404 not_found` without a host or a log.
    codegraphLog: () => get<{ text: string; size: number; truncated: boolean }>(`${base}/codegraph/log`),
    // Restarts the one server every project shares; `409 busy` while one is in progress.
    codegraphRestart: () => send<{ was: string; shared: boolean }>("POST", `${base}/codegraph/restart`),
    // Tests the key the project would use for a provider.
    keyTest: (provider: string) =>
      send<KeyTestResponse>("POST", `${base}/keys/${encodeURIComponent(provider)}/test`),
    // Area suggestions from the commit history (refused for a linked project).
    areasSuggest: () => get<AreasSuggestResponse>(`${base}/areas/suggest`),
    // Cost estimate of the AI area suggestion; without a pick the server uses the project's `[analyze]` model.
    areasAiEstimate: (provider?: string, model?: string) => {
      const q = new URLSearchParams();
      if (provider) q.set("provider", provider);
      if (model) q.set("model", model);
      const qs = q.toString();
      return get<AreasAiEstimate>(`${base}/areas/ai/estimate${qs ? `?${qs}` : ""}`);
    },
    // Area suggestions written by a model from the history (refused for a linked project).
    areasAiSuggest: (body: { provider: string; model: string }) =>
      send<AreasAiResponse>("POST", `${base}/areas/ai`, body),
    // Model-id suggestions for the key the project would use (always 200; linked projects get 403).
    models: (provider: string) => get<ModelListResponse>(`${base}/models/${encodeURIComponent(provider)}`),
    // Local mode only: tests the effective GitHub token against the project's remote.
    githubTokenTest: () => send<KeyTestResponse>("POST", `${base}/github-token/test`),
    scanLog: (runId: number) => get<ScanLog>(`${base}/scans/${runId}/log`),
    cancelScan: (runId: number) =>
      send<{ run_id: number; was: "queued" | "running" }>("POST", `${base}/scans/${runId}/cancel`),
    rename: (name: string) => send<ProjectDetails>("PATCH", base, { name }),
    remove: (body: DeleteProjectBody = {}) => send<DeleteProjectResult>("DELETE", base, body),
    scanEstimate: () => get<ScanEstimate>(`${base}/scan-estimate`),
    streamScanEvents: (
      runId: number,
      onEvent: (event: ScanEvent, id: string | null) => void,
      opts: { signal?: AbortSignal; lastEventId?: string | null } = {},
    ) => streamScanEvents(`${base}/scans/${runId}/events`, onEvent, opts),

    // ---- committed plans (portal/plans_routes.py) ----------------------------
    plans: (f: { q?: string; status?: PlanStatus; limit?: number; offset?: number } = {}) => {
      const params = new URLSearchParams();
      if (f.q) params.set("q", f.q);
      if (f.status) params.set("status", f.status);
      if (f.limit !== undefined) params.set("limit", String(f.limit));
      if (f.offset) params.set("offset", String(f.offset));
      const qs = params.toString();
      return get<PlanList>(`${base}/plans${qs ? `?${qs}` : ""}`);
    },
    plan: (stem: string) => get<PlanRecord>(`${base}/plans/${encodeURIComponent(stem)}`),

    // ---- project notes (portal/notes_routes.py) ------------------------------
    notes: (f: NoteFilters = {}) => {
      const params = new URLSearchParams();
      if (f.status) params.set("status", f.status);
      if (f.attention) params.set("attention", "true");
      if (f.limit !== undefined) params.set("limit", String(f.limit));
      if (f.before_id !== undefined) params.set("before_id", String(f.before_id));
      const qs = params.toString();
      return get<Note[]>(`${base}/notes${qs ? `?${qs}` : ""}`);
    },
    getPurpose: () => get<PurposeState>(`${base}/purpose`),
    generatePurpose: () => send<PurposeState>("POST", `${base}/purpose`),
    getNoteSuggestions: () => get<SuggestState>(`${base}/note-suggestions`),
    suggestNotes: (body?: { provider: string; model: string }) =>
      send<SuggestState>("POST", `${base}/note-suggestions`, body),
    // Cost estimate of a Suggest notes run; without a pick the server uses the project's `[analyze]` model.
    noteSuggestEstimate: (provider?: string, model?: string) => {
      const q = new URLSearchParams();
      if (provider) q.set("provider", provider);
      if (model) q.set("model", model);
      const qs = q.toString();
      return get<SuggestEstimate>(`${base}/note-suggestions/estimate${qs ? `?${qs}` : ""}`);
    },
    notesSummary: () => get<NotesSummary>(`${base}/notes/summary`),
    getInstructions: () => get<TeamInstructions>(`${base}/instructions`),
    notesForTarget: (qualified_name: string) =>
      get<Note[]>(`${base}/notes/for-target?qualified_name=${q(qualified_name)}`),
    note: (id: number) => get<Note>(`${base}/notes/${id}`),
    proposeNote: (body: NoteProposal) => send<Note>("POST", `${base}/notes`, body),
    confirmNote: (id: number, body: { body?: string; kind?: NoteKind; check?: NoteCheck | null } = {}) =>
      send<Note>("POST", `${base}/notes/${id}/confirm`, body),
    reconfirmNote: (id: number, body: { line_start?: number; line_end?: number } = {}) =>
      send<Note>("POST", `${base}/notes/${id}/reconfirm`, body),
    retireNote: (id: number, reason: NoteRetireReason) =>
      send<Note>("POST", `${base}/notes/${id}/retire`, { reason }),
    // ---- the search index (portal/search_routes.py) --------------------------
    searchIndex: () => get<SearchIndexState>(`${base}/search-index`),
    // "Update index": `409 search_not_semantic` in keyword mode.
    rebuildSearchIndex: () => send<SearchIndexState>("POST", `${base}/search-index/rebuild`),
    // ---- project transfer (portal/transfer_routes.py) -----------------------
    transfer: {
      status: () => get<TransferStatus>(`${base}/transfer`),
      export: async (chats: boolean, descriptionsOnly = false): Promise<UsageCsv> => {
        const query = `chats=${chats ? 1 : 0}${descriptionsOnly ? "&descriptions_only=1" : ""}`;
        const res = await request(`/api${base}/transfer/export?${query}`, init("GET"));
        if (!res.ok) throw await failure(res);
        return { blob: await res.blob(), filename: attachmentName(res, `${slug}-bundle.zip`), truncated: false };
      },
      import: async (file: Blob, opts: { dryRun: boolean; applyConfig: boolean; replaceDescriptions: boolean }) =>
        parse<ImportResult>(
          await request(
            `/api${base}/transfer/import?dry_run=${opts.dryRun ? 1 : 0}&apply_config=${opts.applyConfig ? 1 : 0}&replace_descriptions=${opts.replaceDescriptions ? 1 : 0}`,
            rawInit("POST", file, "application/zip"),
          ),
        ),
      removeImportedRationale: () => send<{ removed: number }>("DELETE", `${base}/transfer/rationale`),
      removeClaudeDescriptions: () => send<{ removed: number }>("DELETE", `${base}/transfer/claude-descriptions`),
    },
    rejectAgentProposals: (proposed_by: string, origin: string) =>
      send<{ rejected: number }>("POST", `${base}/notes/reject-agent-proposals`, { proposed_by, origin }),

    search: (query: string, limit = 20) =>
      get<{ query: string; results: SearchResult[] }>(
        `${base}/search?q=${encodeURIComponent(query)}&limit=${limit}`,
      ),
    tree: (opts: { dir?: string; node?: string } = {}) => {
      const params = new URLSearchParams();
      if (opts.dir) params.set("dir", opts.dir);
      if (opts.node) params.set("node", opts.node);
      const qs = params.toString();
      return get<{ entries: TreeEntry[] }>(`${base}/tree${qs ? `?${qs}` : ""}`);
    },
    overview: (expanded = "") =>
      get<OverviewGraph>(`${base}/graph/overview?expanded=${encodeURIComponent(expanded)}`),
    ego: (qualified_name: string) =>
      get<EgoGraph>(`${base}/graph/ego?qualified_name=${q(qualified_name)}`),
    // qualified_name goes in the query string (a file node's qn is a path with
    // slashes; a path segment would break routing - see serve/routes.py).
    node: (qualified_name: string) =>
      get<NodeDetail>(`${base}/node?qualified_name=${q(qualified_name)}`),
    rationaleRead: (qualified_name: string) =>
      get<RationaleCard>(`${base}/node/rationale?qualified_name=${q(qualified_name)}`),
    rationaleGenerate: (qualified_name: string, depth?: string) =>
      send<RationaleCard>(
        "POST",
        `${base}/node/rationale?qualified_name=${q(qualified_name)}${depth ? `&depth=${encodeURIComponent(depth)}` : ""}`,
      ),
    depthProfile: () => get<DepthProfile>(`${base}/rationale/depth-profile`),
    evidence: (qualified_name: string, limit = 20) =>
      get<EvidenceResponse>(
        `${base}/node/evidence?qualified_name=${q(qualified_name)}&limit=${limit}`,
      ),
    history: (path: string, limit = 20) =>
      get<HistoryResponse>(`${base}/history?path=${encodeURIComponent(path)}&limit=${limit}`),

    // ---- chat ---------------------------------------------------------------
    chatProviders: () => get<ChatProvider[]>(`${base}/chat/providers`),
    chatModes: () => get<ChatModes>(`${base}/chat/modes`),
    chatModels: (provider: string) =>
      get<ChatModels>(`${base}/chat/models?provider=${encodeURIComponent(provider)}`),
    chatSessions: () => get<ChatSession[]>(`${base}/chat/sessions`),
    chatCreateSession: (body: { provider?: string; model?: string; title?: string; effort?: string; mode?: string }) =>
      send<ChatSession>("POST", `${base}/chat/sessions`, body),
    chatTranscript: (id: number) => get<ChatTranscript>(`${base}/chat/sessions/${id}`),
    chatUpdateSession: (
      id: number,
      // `effort: null` resets the session to the default; leaving the key out leaves it alone.
      // `mode: null` resets to the project's mode (else engineer).
      body: { title?: string; provider?: string; model?: string; effort?: string | null; mode?: string | null },
    ) => send<ChatSession>("PATCH", `${base}/chat/sessions/${id}`, body),
    chatDeleteSession: async (id: number): Promise<void> => {
      const res = await request(`/api${base}/chat/sessions/${id}`, init("DELETE"));
      if (!res.ok) throw await failure(res);
    },
    streamChat: (
      sessionId: number,
      content: string,
      onEvent: (event: ChatEvent) => void,
      signal?: AbortSignal,
    ) => streamChat(`${base}/chat/sessions/${sessionId}/messages`, { content }, onEvent, signal),
    // A sibling version of a user message, streamed like a send.
    chatEditMessage: (
      sessionId: number,
      messageId: number,
      content: string,
      onEvent: (event: ChatEvent) => void,
      signal?: AbortSignal,
    ) =>
      streamChat(
        `${base}/chat/sessions/${sessionId}/messages/${messageId}/edit`,
        { content },
        onEvent,
        signal,
      ),
    // `messageId` is the user question whose reply is written again.
    chatRegenerate: (
      sessionId: number,
      messageId: number,
      onEvent: (event: ChatEvent) => void,
      signal?: AbortSignal,
    ) =>
      streamChat(
        `${base}/chat/sessions/${sessionId}/messages/${messageId}/regenerate`,
        undefined,
        onEvent,
        signal,
      ),
    // `messageId` is the truncated reply (the active leaf) to carry on from; no body, no user row.
    chatContinue: (
      sessionId: number,
      messageId: number,
      onEvent: (event: ChatEvent) => void,
      signal?: AbortSignal,
    ) =>
      streamChat(
        `${base}/chat/sessions/${sessionId}/messages/${messageId}/continue`,
        undefined,
        onEvent,
        signal,
      ),
    // Starts a new chat from the active path up to `messageId`; answers with the new session.
    chatFork: (sessionId: number, messageId: number) =>
      send<ChatSession>("POST", `${base}/chat/sessions/${sessionId}/fork`, {
        message_id: messageId,
      }),
    // Rates the final reply of a turn (422 `feedback_target_invalid` for any other row).
    rateMessage: (sessionId: number, messageId: number, body: ChatRatingBody) =>
      send<ChatMessage>("PUT", `${base}/chat/sessions/${sessionId}/messages/${messageId}/feedback`, body),
    clearRating: (sessionId: number, messageId: number) =>
      sendEmpty("DELETE", `${base}/chat/sessions/${sessionId}/messages/${messageId}/feedback`),
    // Private suggestions (serve/chat_memory.py): only their owner can read them.
    chatDraft: (uid: string) => get<ChatDraft>(`${base}/chat/drafts/${encodeURIComponent(uid)}`),
    saveChatDraft: (uid: string, body?: string) =>
      send<ChatDraft>("POST", `${base}/chat/drafts/${encodeURIComponent(uid)}/save`, body === undefined ? {} : { body }),
    dismissChatDraft: (uid: string) =>
      send<ChatDraft>("POST", `${base}/chat/drafts/${encodeURIComponent(uid)}/dismiss`),
    chatPreferences: () => get<ChatPreferences>(`${base}/chat/preferences`),
    createChatPreference: (body: string) => send<ChatPreference>("POST", `${base}/chat/preferences`, { body }),
    updateChatPreference: (id: number, patch: { body?: string; enabled?: boolean }) =>
      send<ChatPreference>("PATCH", `${base}/chat/preferences/${id}`, patch),
    deleteChatPreference: (id: number) => sendEmpty("DELETE", `${base}/chat/preferences/${id}`),
    // Switches the visible version; answers with the transcript of the new path.
    chatBranch: (sessionId: number, messageId: number) =>
      send<ChatTranscript>("POST", `${base}/chat/sessions/${sessionId}/branch`, {
        message_id: messageId,
      }),
  };
}

export type ProjectApi = ReturnType<typeof projectApi>;

/**
 * Query keys are prefixed with the project slug, so two projects can never share
 * a cache entry - isolation by construction, with no `queryClient.clear()` (which
 * races in-flight responses). Portal-level keys use the `@portal` prefix, which no
 * slug can equal (slugs match `[a-z0-9][a-z0-9-]*`).
 */
export const projectKey = (slug: string, ...parts: unknown[]) => [slug, ...parts] as const;
export const portalKey = (...parts: unknown[]) => ["@portal", ...parts] as const;

/**
 * POST to a turn-starting chat route (send, edit, regenerate) and consume the SSE
 * response, calling `onEvent` per frame. `body` is the JSON payload, or none.
 *
 * Hand-rolled rather than `EventSource`, which is GET-only and so cannot carry
 * the message body - and adding a dependency for ~20 lines of framing isn't
 * worth it. Must be called from a user action, never an effect: StrictMode
 * double-invokes effects in dev, which would send the turn twice.
 *
 * `signal` powers the Stop button. Aborting mid-stream leaves the server's
 * generator to persist whatever it has (GeneratorExit) - the transcript stays
 * consistent, so the caller can simply refetch it.
 *
 * Resolves when the stream ends. Rejects on a *transport* failure; a provider
 * failure arrives as an in-band `{type: "error"}` frame instead, because the
 * HTTP status was already committed before the first token.
 */
async function streamChat(
  path: string,
  body: unknown,
  onEvent: (event: ChatEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const res = await request(`/api${path}`, init("POST", body, signal));
  if (!res.ok) throw await failure(res);
  if (!res.body) throw new ApiError(res.status, "streaming is unsupported here");

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  // Frames are `data: <json>\n\n`. A chunk can split a frame anywhere, so keep
  // the trailing partial in the buffer until its terminator arrives.
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });

    let boundary: number;
    while ((boundary = buffer.indexOf("\n\n")) !== -1) {
      const block = buffer.slice(0, boundary);
      buffer = buffer.slice(boundary + 2);
      const line = block.split("\n").find((l) => l.startsWith("data:"));
      if (!line) continue;
      try {
        onEvent(JSON.parse(line.slice(5).trim()) as ChatEvent);
      } catch {
        // A truncated final frame (server killed mid-write) is not worth
        // failing the whole turn over - the UI already has everything before it.
      }
    }
  }
}

/**
 * Consume a scan run's SSE stream with `fetch` (never `EventSource`: the portal
 * requires the `X-WhyGraph-Client` header on every request, and `EventSource`
 * cannot send one). Mirrors {@link streamChat}'s framing, plus what a long-lived
 * GET needs: `id:` tracking and a `Last-Event-ID` resume header.
 *
 * `onEvent` receives each data frame, including the terminal `end` and the
 * `shutdown` frame (both carry their kind in the payload's `type`); `: heartbeat`
 * comments are ignored. Resolves when the stream closes, returning the last frame
 * id seen so the caller can reconnect with it. Rejects on a transport failure or a
 * non-2xx status.
 */
async function streamScanEvents(
  path: string,
  onEvent: (event: ScanEvent, id: string | null) => void,
  opts: { signal?: AbortSignal; lastEventId?: string | null } = {},
): Promise<string | null> {
  const headers: Record<string, string> = { ...CLIENT_HEADERS, Accept: "text/event-stream" };
  if (opts.lastEventId) headers["Last-Event-ID"] = opts.lastEventId;
  const res = await request(`/api${path}`, { method: "GET", headers, signal: opts.signal });
  if (!res.ok) throw await failure(res);
  if (!res.body) throw new ApiError(res.status, "streaming is unsupported here");

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let lastId = opts.lastEventId ?? null;

  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });

    let boundary: number;
    while ((boundary = buffer.indexOf("\n\n")) !== -1) {
      const block = buffer.slice(0, boundary);
      buffer = buffer.slice(boundary + 2);
      let id: string | null = null;
      let data: string | null = null;
      for (const line of block.split("\n")) {
        if (line.startsWith("id:")) id = line.slice(3).trim();
        else if (line.startsWith("data:")) data = line.slice(5).trim();
      }
      if (id !== null) lastId = id;
      if (data === null) continue; // a `: heartbeat` comment frame
      try {
        onEvent(JSON.parse(data) as ScanEvent, id);
      } catch {
        // A truncated final frame is not worth failing the view over.
      }
    }
  }
  return lastId;
}
