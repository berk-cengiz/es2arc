// Backend ile konuşan ince katman. Veri değiştiren isteklerde CSRF başlığı zorunlu.

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const res = await fetch(path, {
    method,
    credentials: "same-origin",
    headers: {
      "X-Requested-With": "es2arc",
      ...(body !== undefined ? { "Content-Type": "application/json" } : {}),
    },
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) {
    let message = res.statusText;
    try {
      const data = await res.json();
      if (typeof data.detail === "string") message = data.detail;
      else if (Array.isArray(data.detail))
        message = data.detail.map((d: { loc?: string[]; msg: string }) =>
          `${(d.loc ?? []).slice(1).join(".")}: ${d.msg}`).join("; ");
    } catch {
      /* gövde JSON değil */
    }
    if (res.status === 401 && !path.startsWith("/api/auth/")) {
      window.dispatchEvent(new Event("es2arc:unauthorized"));
    }
    throw new ApiError(res.status, message);
  }
  return res.json() as Promise<T>;
}

export const api = {
  get: <T>(path: string) => request<T>("GET", path),
  post: <T>(path: string, body?: unknown) => request<T>("POST", path, body ?? {}),
  put: <T>(path: string, body: unknown) => request<T>("PUT", path, body),
  patch: <T>(path: string, body: unknown) => request<T>("PATCH", path, body),
  del: <T>(path: string) => request<T>("DELETE", path),
};

export function qs(params: Record<string, string | number | null | undefined>): string {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v !== null && v !== undefined && v !== "") p.set(k, String(v));
  }
  const s = p.toString();
  return s ? `?${s}` : "";
}

/** Dosya indiren POST (CSV dışa aktarma). */
export async function download(path: string, body: unknown): Promise<void> {
  const res = await fetch(path, {
    method: "POST",
    credentials: "same-origin",
    headers: { "X-Requested-With": "es2arc", "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    let message = res.statusText;
    try {
      message = (await res.json()).detail ?? message;
    } catch {
      /* yok say */
    }
    throw new ApiError(res.status, message);
  }
  const blob = await res.blob();
  const name = /filename="([^"]+)"/.exec(res.headers.get("Content-Disposition") ?? "")?.[1] ?? "es2arc.csv";
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  a.click();
  URL.revokeObjectURL(url);
}

// --- tipler -------------------------------------------------------------------

export type Role = "viewer" | "admin";
export interface Me { username: string; role: Role }
export interface Meta { version: string; timezone: string; max_search_days: number; max_limit: number; max_export: number; secrets?: boolean }

export interface TenantSummary {
  id: string; name: string; notes: string; bucket: string; es_days: number; archive_years: number;
  sources: number; source_names: string[];
}

export interface SourceSummary {
  tenant_id: string; source_name: string; verified_days: number; empty_days: number;
  failed_days: number; running_days: number; locked_days: number; first_day: string | null; last_day: string | null;
  rows: number; bytes: number;
}

export type JobStatus = "running" | "written" | "verified" | "failed" | "empty";
export interface Job {
  id: number; tenant_id: string; source_name: string; day: string; status: JobStatus;
  es_count: number | null; rows_written: number | null; bytes_written: number | null;
  finished_at: string | null; verified_at: string | null; locked_until?: string | null; error: string | null;
  manifest_path?: string | null;
}
export interface ArchiveFile { path: string; rows: number; bytes: number; sha256: string; min_ts: string; max_ts: string }
export interface JobDetail { job: Job; files: ArchiveFile[]; manifest: Record<string, any> | null; manifest_error: string | null }

export interface ArchiveRange { first_day: string | null; last_day: string | null; days: number }
export interface SearchResult { date_from: string; date_to: string; columns: string[]; rows: (string | number | null)[][]; truncated: boolean; cancelled?: boolean; elapsed_ms: number;
  scan?: { days_total: number; days_done: number; days_indexed: number; days_skipped: number } | null }
export interface SearchProgress { running: boolean; days_done?: number; days_total?: number; rows?: number; days_indexed?: number; days_skipped?: number }

export type TaskKind = "export" | "recompact" | "verify" | "lock" | "restore" | "index";
export type TaskStatus = "queued" | "running" | "paused" | "done" | "failed" | "cancelled";
export interface TaskProgress {
  day?: string; index?: number; total?: number; message?: string; worker?: string;
  done?: number | null; of?: number | null; rate?: number | null; day_started_at?: string; attempt?: number;
}
export interface TaskEvent { at: string; level: "info" | "warn" | "error"; message: string; day?: string }
export interface Task {
  id: number; kind: TaskKind; tenant_id: string; source_name: string; date_from: string; date_to: string;
  options: Record<string, any>; status: TaskStatus; progress: TaskProgress;
  control: "pause" | "abort" | "cancel" | "pause_global" | null;
  pause_reason: "user" | "global" | "error" | "stale" | null;
  results?: TaskResult[]; log?: TaskEvent[];
  days_total: number; days_ok: number; days_failed: number; avg_day_seconds: number | null;
  error: string | null; created_by: string; created_at: string; started_at: string | null;
  finished_at: string | null; heartbeat_at: string | null;
}
export interface WorkerRow { id: string; kinds: string[]; started_at: string; last_seen: string; current_task: number | null; alive: boolean }
export interface QueueState { global_pause: { paused: boolean; updated_at?: string; updated_by?: string }; workers: WorkerRow[] }
export interface TaskResult {
  day: string; status: string; rows?: number; bytes?: number; bytes_before?: number;
  blobs_noted?: number; skipped?: boolean; slowdowns?: number; followup_task?: number | null;
  duration_s?: number; attempt?: number; locked_until?: string | null; error?: string | null;
  created?: number; existed?: number; failed?: number; indices?: string[]; warnings?: string[];
}

export interface SearchAudit { id: number; at: string; actor: string; tenant_id: string; query: string; rows: number | null; error: string | null; duration_ms: number | null }
export interface Activity { id: number; at: string; actor: string; action: string; detail: Record<string, unknown> }
export interface RiskDay {
  tenant_id: string; source_name: string; day: string; deletes_on: string; days_left: number;
  status: string; scheduled: boolean; es_count: number | null;
}
export interface UserRow { username: string; role: Role; active: boolean; created_at: string; last_login_at: string | null }

export interface EsAuth {
  type: "none" | "basic" | "api_key"; username?: string | null; password_env?: string | null; api_key_env?: string | null;
  password_secret?: string | null; api_key_secret?: string | null;
}

// Yeni proje sihirbazı: ES keşfi
export interface DiscoveryFamily {
  prefix: string; pattern: string; name: string;
  granularity: "daily" | "monthly" | "monthly-split" | "yearly" | "rollover" | "none" | "mixed" | "datastream";
  index_count: number; docs: number; pri_bytes: number; indices: string[];
  timestamp_field: string | null; date_fields: string[]; profile: "ecs" | "serilog" | "generic"; field_count: number;
  fields: Record<string, string[]>; sensitive: string[];
  first_day: string | null; last_day: string | null; days: number; active: boolean; missing_ts: number | null;
  spill: { index: string; first: string; last: string; named: string }[]; spill_count: number;
  test_day: string | null; ilm_policies: string[]; es_delete_days: number | null;
  settings: { parallel_slices: number; batch_size: number; max_file_mb: number; bytes_per_day: number; avg_doc_bytes: number };
  archive_estimate: number; warnings: string[]; blocked: string[]; status: "ok" | "warn" | "blocked"; selected: boolean;
}
export interface DiscoveryResult {
  cluster: { name?: string; version: string; health?: string; nodes?: number; unassigned?: number;
    disk_used?: number; disk_total?: number; warnings: string[] };
  families: DiscoveryFamily[];
}
export interface DiscoveryJob {
  id: string; status: "running" | "done" | "failed"; started_at: string; finished_at?: string; url: string;
  result?: DiscoveryResult; error?: string;
}

export interface SourceConfig {
  name: string; url: string;
  auth: EsAuth;
  indices: string; timestamp_field: string; profile: string; fields: Record<string, string[]>;
  verify_certs: boolean; ca_certs?: string | null; batch_size: number; throttle_ms: number; max_retries: number;
  rows_per_file: number; max_file_mb: number;
  blobs: { mode: "note" | "keep"; when: "export" | "recompact"; keep_kinds: string[]; min_length: number };
  parallel_slices: number; recompact_level: number; recompact_workers?: number;
  schedule: {
    enabled: boolean; window_start: string; window_end: string; timezone: string;
    weekend_start?: string | null; weekend_end?: string | null; weekly_deep_verify?: boolean; deep_verify_sample?: number;
    backfill_all?: boolean; peak_start?: string | null; peak_end?: string | null; peak_slices?: number;
  };
  maintenance?: { auto_delete: boolean; grace_days: number };
  sort_by: string[];
  restore_targets?: RestoreTarget[];
}
export interface TenantConfig {
  id: string; name: string; notes?: string;
  storage: { endpoint?: string | null; region: string; bucket: string; prefix: string; access_key_env?: string | null; secret_key_env?: string | null };
  retention: { es_days: number; es_deletes: boolean; archive_years: number; lock: "none" | "governance" | "compliance"; delete_expired?: boolean };
  sources: SourceConfig[];
}

export interface OverviewData {
  generated_at: string;
  totals: { bytes: number; rows: number; es_bytes: number; bytes_with_es: number; days: number; failed_days: number; locked_days: number; ratio: number | null };
  attention: ({ kind: "global_pause"; by?: string; at?: string } | { kind: "at_risk"; days: number; soonest: number }
    | { kind: "failed_tasks"; count: number; ids: number[] } | { kind: "failed_days"; count: number }
    | { kind: "no_worker"; kinds: string[] } | { kind: "worker_down"; workers: string[] }
    | { kind: "catalog_backup"; at: string | null; error?: string | null })[];
  running: Task[];
  active_counts?: { running: number; queued: number };
  workers: WorkerRow[];
  freshness: {
    tenant_id: string; tenant_name: string; source_name: string; first_day: string | null; last_day: string | null;
    verified_days: number; failed_days: number; bytes: number; es_last_day: string | null; es_error: string | null;
    days_behind: number | null; scheduled: boolean; next_window: string | null;
    missing_days: number; first_missing: string | null;
    es_first_day: string | null; data_first_day: string | null; es_data_last_day: string | null;
    target_days: number; done_days: number; rate_per_day: number; eta: string | null;
  }[];
  daily: { on_day: string; days: number; rows: number; bytes: number; es_bytes: number | null }[];
  projection: {
    tenant_id: string; source_name: string; avg_day_bytes: number; sample_days: number; years: number; projected_bytes: number;
    growing: boolean; last_data_day: string | null;
  }[];
  progress_groups: {
    tenant_id: string; tenant_name: string; url: string; server: string | null;
    remaining_rows: number; remaining_days: number; archived_rows: number; pct: number;
    rate_rows: number; inflow_rows: number; net_rows: number; eta_days: number | null; eta: string | null;
    bottleneck: { source_name: string; remaining_rows: number; share: number } | null;
    load: { reason: string | null; status: string | null; cap: number | null; block: boolean | null; peak_cap: number | null } | null;
    sources: { source_name: string; remaining_days: number; remaining_rows: number; first_missing: string | null;
      archived_rows: number; rate_rows: number; inflow_rows: number }[];
  }[];
  projection_groups: {
    tenant_id: string; tenant_name: string; url: string; server: string | null; years: number;
    current_bytes: number; caught_up_bytes: number; projected_bytes: number; daily_bytes: number; monthly_bytes: number;
    sources: { source_name: string; current_bytes: number; bytes_per_row: number; backlog_bytes: number; daily_bytes: number;
      caught_up_bytes: number; projected_bytes: number; growing: boolean }[];
  }[];
  storage: { used_bytes: number; capacity_gb: number | null; projected_bytes: number };
}

export interface MaintIndex {
  index: string; docs: number; pri_bytes: number; store_bytes: number; replicas: number | null; health: string | null;
  first_day: string | null; last_day: string | null; days: number; archived_days: number; locked_days: number;
  archived_rows: number; not_archived: string[]; not_archived_count: number; short_days: string[]; young_days: number;
  computed_at: string | null; last_verified_at: string | null;
  reasons: ("active" | "retention" | "not_archived" | "count_mismatch" | "not_locked" | "roundtrip_failed")[]; deletable: boolean;
  check: RoundtripCheck | null;
}
export interface RoundtripCheck {
  ok: boolean; checked_at: string; sampled: number; exact: number; blob: number; ts_precision: number; mismatch: number;
  es_missing: number; examples: { day: string; id: string; fields: string[] }[];
}
export interface RestoreTarget {
  name: string; url: string; verify_certs: boolean; ca_certs?: string | null;
  auth: EsAuth;
}
export interface MaintReport {
  indices: MaintIndex[]; deletable_bytes: number; deletable_count: number;
  disk: { node: string; used: number; total: number; percent: number; indices: number }[]; disk_error: string | null;
  disk_warn_percent: number;
  deletions: { id: number; index_name: string; docs: number; pri_bytes: number; first_day: string; last_day: string; deleted_by: string; deleted_at: string }[];
  settings: { auto_delete: boolean; grace_days: number }; es_days: number; lock: string; pattern: string;
}

export interface Page<T> { items: T[]; total: number }
export interface TaskPage extends Page<Task> { counts: Record<"all" | "active" | "failed" | "done", number> }

export interface ResourcePoint { at: string; role: string; anon: number; mem_max: number; cpu: number | null; cpu_max: number | null }
export interface ResourceTrend { role: string; samples: number; since: string; bytes_per_day: number | null; last_bytes: number }
export interface ResourceSeries { points: ResourcePoint[]; trends: ResourceTrend[]; sample_seconds: number }
export interface EsLoad {
  url: string; tenants: string[]; status: string | null; heap: number | null; cap: number | null; block: boolean;
  reason: string | null; error: string | null; at: string | null; last_trip_at: string | null; trips_24h: number;
}

export interface IntegrityRow {
  day: string; state: string; es_count: number | null; rows: number | null; rows_match: boolean | null;
  files: number | null; bytes: number | null; generation: number | null; zstd: number | null;
  lock_mode: string | null; locked_until: string | null; verified_at: string | null;
  deep_verified_at: string | null; deep_result: "ok" | "failed" | null; error: string | null;
}
export interface IntegrityReport {
  tenant: string; tenant_name: string; source: string; month: string; generated_at: string;
  lock_policy: string; archive_years: number; bucket: string;
  summary: { days_with_data: number; verified: number; not_archived: number; failed: number; count_mismatch: number;
    locked: number; deep_ok: number; deep_failed: number; rows: number; bytes: number; complete: boolean };
  rows: IntegrityRow[]; es_known: boolean;
}
