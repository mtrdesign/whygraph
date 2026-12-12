import type { ScanRunStatus } from "../api";

// The query strings of the routes in `router.tsx`, validated in one place so a
// page reads typed values (`useSearch({ from: ... })`) and never re-parses the
// URL. Every validator returns each of its keys explicitly (even as
// `undefined`): a match's search is the raw search overlaid with the validated
// one, so an omitted key would let the unvalidated value through. Values arrive
// as strings (`parseSearch`) or, from a programmatic `navigate`, as the typed
// value itself; both are accepted.

const text = (v: unknown, max = 200): string | undefined =>
  typeof v === "string" && v !== "" && v.length <= max ? v : undefined;

function oneOf<T extends string>(allowed: readonly T[], v: unknown): T | undefined {
  return allowed.find((a) => a === v);
}

/** A comma list (`"ok,failed"`) or an array, filtered to `allowed`, de-duplicated; empty -> undefined. */
function listOf<T extends string>(allowed: readonly T[], v: unknown): T[] | undefined {
  const raw = Array.isArray(v) ? v : typeof v === "string" ? v.split(",") : [];
  const out: T[] = [];
  for (const item of raw) {
    const hit = oneOf(allowed, typeof item === "string" ? item.trim() : item);
    if (hit && !out.includes(hit)) out.push(hit);
  }
  return out.length ? out : undefined;
}

function positiveInt(v: unknown): number | undefined {
  const n = typeof v === "number" ? v : typeof v === "string" && /^\d{1,15}$/.test(v) ? Number(v) : NaN;
  return Number.isSafeInteger(n) && n > 0 ? n : undefined;
}

// ---- / (Projects) -------------------------------------------------------------------

export const PROJECT_SORTS = ["name", "scanned", "status", "cost"] as const;
/** The Projects list order: Name, Last scanned, Status, Cost (§4.10). */
export type ProjectSort = (typeof PROJECT_SORTS)[number];

/** `/?q=&sort=`: the client-side search text and order of the Projects list. */
export interface ProjectsSearch {
  q?: string;
  sort?: ProjectSort;
}

export function validateProjectsSearch(search: Record<string, unknown>): ProjectsSearch {
  return { q: text(search.q), sort: oneOf(PROJECT_SORTS, search.sort) };
}

// ---- /p/$slug/init (the add wizard after Source) ---------------------------------------

export const INIT_STEPS = ["setup", "configure"] as const;
/** The wizard step after Source: Set up (Initialize) or Configure. */
export type InitStep = (typeof INIT_STEPS)[number];

/** The step names before M2f-3, still in old links and bookmarks. */
const LEGACY_INIT_STEPS: Record<string, InitStep> = { initialize: "setup", scan: "configure" };

/** `/p/$slug/init?step=&run=`: the step and the first scan's run id. */
export interface InitSearch {
  step?: InitStep;
  run?: number;
}

/**
 * The init route's search. An old `?step=initialize` / `?step=scan` maps to
 * `setup` / `configure`, and the router rewrites the address to match, so an old
 * link is a redirect.
 */
export function validateInitSearch(search: Record<string, unknown>): InitSearch {
  const step = oneOf(INIT_STEPS, search.step) ?? (typeof search.step === "string" ? LEGACY_INIT_STEPS[search.step] : undefined);
  return { step, run: positiveInt(search.run) };
}

// ---- /p/$slug/scans (history filters) ------------------------------------------------

/** `models.py` `SCAN_STATUSES`. */
export const SCAN_STATUSES = [
  "queued",
  "running",
  "ok",
  "failed",
  "interrupted",
  "cancelled",
] as const satisfies readonly ScanRunStatus[];
/** `models.py` `SCAN_TRIGGERS`. */
export const SCAN_TRIGGERS = ["initial", "manual", "describe", "hook", "poll", "sync", "push", "reconcile", "forge"] as const;
export type ScanTrigger = (typeof SCAN_TRIGGERS)[number];
export const SCAN_TYPES = ["full", "quick", "sync"] as const;
/** The history's Type filter (`GET .../scans?type=`): full, quick or a sync that only fetched. */
export type ScanType = (typeof SCAN_TYPES)[number];

/**
 * `/p/$slug/scans?status=&trigger=&type=&requester=`: the history filters, in the
 * shape `projectApi(slug).scans()` takes (`status` and `trigger` are comma lists
 * in the URL). `requester` is a user uid or `system`.
 */
export interface ScansSearch {
  status?: ScanRunStatus[];
  trigger?: ScanTrigger[];
  type?: ScanType;
  requester?: string;
}

export function validateScansSearch(search: Record<string, unknown>): ScansSearch {
  const requester = text(search.requester, 64);
  return {
    status: listOf(SCAN_STATUSES, search.status),
    trigger: listOf(SCAN_TRIGGERS, search.trigger),
    type: oneOf(SCAN_TYPES, search.type),
    requester: requester && /^[A-Za-z0-9_-]+$/.test(requester) ? requester : undefined,
  };
}

// ---- /p/$slug/notes ---------------------------------------------------------------------

export const NOTE_FILTERS = ["review", "confirmed", "attention", "retired"] as const;
/** The Notes page lists: Waiting for review, Confirmed, Needs attention, Retired. */
export type NoteFilter = (typeof NOTE_FILTERS)[number];

/** `/p/$slug/notes?filter=&id=`: the list shown and a deep-linked note. */
export interface NotesSearch {
  filter?: NoteFilter;
  id?: number;
}

export function validateNotesSearch(search: Record<string, unknown>): NotesSearch {
  return { filter: oneOf(NOTE_FILTERS, search.filter), id: positiveInt(search.id) };
}

// ---- /p/$slug/plans ---------------------------------------------------------------------

export const PLAN_STATUSES = ["shipped", "in_flight", "not_implemented"] as const;
/** The Plans page's status tabs (besides All). */
export type PlanStatusFilter = (typeof PLAN_STATUSES)[number];

/** `/p/$slug/plans?status=&q=&stem=&section=`: the filters, the open plan and the part it opens at. */
export interface PlansSearch {
  status?: PlanStatusFilter;
  q?: string;
  stem?: string;
  section?: number;
}

export function validatePlansSearch(search: Record<string, unknown>): PlansSearch {
  const q = typeof search.q === "string" ? search.q.trim() : "";
  const rawStem = text(search.stem, 80);
  const stem = rawStem && /^[a-z0-9][a-z0-9-]{0,79}$/.test(rawStem) ? rawStem : undefined;
  const n =
    typeof search.section === "number"
      ? search.section
      : typeof search.section === "string" && /^\d{1,3}$/.test(search.section)
        ? Number(search.section)
        : NaN;
  return {
    status: oneOf(PLAN_STATUSES, search.status),
    q: q.length >= 1 && q.length <= 200 ? q : undefined,
    stem,
    section: stem && Number.isInteger(n) && n >= 0 && n <= 299 ? n : undefined,
  };
}

// ---- settings sections (§0.3 #22) -------------------------------------------------------
// Every id a settings page's section list renders, so each one deep-links (SET-1).

export const PROJECT_SETTINGS_SECTIONS = [
  "general",
  "models",
  "search",
  "depth",
  "github",
  "hooks",
  "scanning",
  "plans",
  "areas",
  "budgets",
  "agents",
  "access",
  "connections",
  "agent-endpoint",
  "transfer",
  "danger",
] as const;
export type ProjectSettingsSection = (typeof PROJECT_SETTINGS_SECTIONS)[number];
export const ORG_SETTINGS_SECTIONS = ["general", "models", "search", "github", "limits", "depth", "budgets", "danger"] as const;
export type OrgSettingsSection = (typeof ORG_SETTINGS_SECTIONS)[number];

/** `/p/$slug/settings?section=`: the section to scroll to. */
export interface ProjectSettingsSearch {
  section?: ProjectSettingsSection;
}
/** `/settings?section=` (org / global settings). */
export interface OrgSettingsSearch {
  section?: OrgSettingsSection;
}

export function validateProjectSettingsSearch(search: Record<string, unknown>): ProjectSettingsSearch {
  return { section: oneOf(PROJECT_SETTINGS_SECTIONS, search.section) };
}

export function validateOrgSettingsSearch(search: Record<string, unknown>): OrgSettingsSearch {
  return { section: oneOf(ORG_SETTINGS_SECTIONS, search.section) };
}

// ---- base-host pages (production) -------------------------------------------------------

const ORG_SLUG = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;

/**
 * `/signin`, `/orgs` and `/account` on the base host: `next` (where sign-in
 * returns to), `stay` (`?stay=1`: the org picker does not auto-open the only
 * org) and `from` (the org slug the visitor came from, for "Back to <org>"; the
 * page still checks it is one of the caller's orgs).
 */
export interface BaseSearch {
  next?: string;
  stay?: boolean;
  from?: string;
}

export function validateBaseSearch(search: Record<string, unknown>): BaseSearch {
  const stay = search.stay === true || search.stay === "1" || search.stay === "true";
  const from = text(search.from, 63);
  return { next: text(search.next, Infinity), stay: stay || undefined, from: from && ORG_SLUG.test(from) ? from : undefined };
}

// ---- admin app (plan 59) -----------------------------------------------------------------

/** `/admin/login?next=&reauth=1`: where to return to, and whether a session just ended. */
export interface AdminLoginSearch {
  next?: string;
  reauth?: boolean;
}

export function validateAdminLoginSearch(search: Record<string, unknown>): AdminLoginSearch {
  return {
    next: text(search.next, Infinity),
    reauth: search.reauth === "1" || search.reauth === true || undefined,
  };
}

export const ADMIN_USER_STATUSES = ["admins", "disabled", "deleted", "password"] as const;
/** The Users list's "Show" filter (All is the default, so it is never in the URL). */
export type AdminUserStatus = (typeof ADMIN_USER_STATUSES)[number];

/** `/admin/users?status=&q=`: the "Show" filter and the search box (filtered on the client). */
export interface AdminUsersSearch {
  status?: AdminUserStatus;
  q?: string;
}

export function validateAdminUsersSearch(search: Record<string, unknown>): AdminUsersSearch {
  return { status: oneOf(ADMIN_USER_STATUSES, search.status), q: text(search.q) };
}

export const ADMIN_ORG_STATUSES = ["suspended", "deleted"] as const;
/** The Organizations list's "Show" filter. */
export type AdminOrgStatus = (typeof ADMIN_ORG_STATUSES)[number];

/** `/admin/orgs?status=&q=`. */
export interface AdminOrgsSearch {
  status?: AdminOrgStatus;
  q?: string;
}

export function validateAdminOrgsSearch(search: Record<string, unknown>): AdminOrgsSearch {
  return { status: oneOf(ADMIN_ORG_STATUSES, search.status), q: text(search.q) };
}

/** The filters of the admin audit log, in the URL (plan 59, §4.15). `org` is a slug; `scope=orgless` is "no organization". */
export interface AdminAuditSearch {
  org?: string;
  scope?: "orgless";
  event?: string;
  actor?: string;
  from?: string;
  to?: string;
}

const DAY = /^\d{4}-\d{2}-\d{2}$/;

function auditSearch(search: Record<string, unknown>): AdminAuditSearch {
  const org = text(search.org, 63);
  const day = (v: unknown) => {
    const t = text(v, 10);
    return t && DAY.test(t) ? t : undefined;
  };
  const scope = oneOf(["orgless"] as const, search.scope);
  return {
    org: org && ORG_SLUG.test(org) && !scope ? org : undefined,
    scope,
    event: text(search.event, 64),
    actor: text(search.actor, 100),
    from: day(search.from),
    to: day(search.to),
  };
}

export function validateAdminAuditSearch(search: Record<string, unknown>): AdminAuditSearch {
  return auditSearch(search);
}

export const ADMIN_ORG_TABS = ["overview", "members", "projects", "usage", "audit"] as const;
/** An org detail's section. */
export type AdminOrgTab = (typeof ADMIN_ORG_TABS)[number];

/** `/admin/orgs/$slug?tab=`: the section, plus the audit filters of its Audit tab. */
export interface AdminOrgSearch extends Omit<AdminAuditSearch, "org" | "scope"> {
  tab?: AdminOrgTab;
}

export function validateAdminOrgSearch(search: Record<string, unknown>): AdminOrgSearch {
  const { event, actor, from, to } = auditSearch(search);
  return { tab: oneOf(ADMIN_ORG_TABS, search.tab), event, actor, from, to };
}

export const ADMIN_PROJECT_STATES = ["ok", "failing", "access_lost", "never_scanned", "deleted"] as const;
/** The Projects list's "State" filter (All is the default, so it is never in the URL). */
export type AdminProjectState = (typeof ADMIN_PROJECT_STATES)[number];

/** `/admin/projects?org=&state=&q=`: an org slug, a state and the search box (filtered on the client). */
export interface AdminProjectsSearch {
  org?: string;
  state?: AdminProjectState;
  q?: string;
}

export function validateAdminProjectsSearch(search: Record<string, unknown>): AdminProjectsSearch {
  const org = text(search.org, 63);
  return {
    org: org && ORG_SLUG.test(org) ? org : undefined,
    state: oneOf(ADMIN_PROJECT_STATES, search.state),
    q: text(search.q),
  };
}

export const ADMIN_CONFIG_SECTIONS = ["signup", "organizations", "limits", "announcement", "allowlist", "instance"] as const;
/** A Configuration page section. */
export type AdminConfigSection = (typeof ADMIN_CONFIG_SECTIONS)[number];

/** `/admin/config?section=`: the section to scroll to. */
export interface AdminConfigSearch {
  section?: AdminConfigSection;
}

export function validateAdminConfigSearch(search: Record<string, unknown>): AdminConfigSearch {
  return { section: oneOf(ADMIN_CONFIG_SECTIONS, search.section) };
}

export const ADMIN_RANKS = ["storage", "agent_calls"] as const;
/** The dashboard's top-organizations metric (spend is the default). */
export type AdminRank = (typeof ADMIN_RANKS)[number];

/** `/admin?from=&to=&rank=`: the range (`to` exclusive; both or neither) and the top-orgs metric. */
export interface AdminDashboardSearch {
  from?: string;
  to?: string;
  rank?: AdminRank;
}

export function validateAdminDashboardSearch(search: Record<string, unknown>): AdminDashboardSearch {
  const { from, to } = auditSearch({ from: search.from, to: search.to });
  const range = from && to && from < to ? { from, to } : {};
  return { ...range, rank: oneOf(ADMIN_RANKS, search.rank) };
}
