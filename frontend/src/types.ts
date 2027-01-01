export type Severity = 'normal' | 'warning' | 'critical' | 'unknown';

export interface BootstrapData {
  csrf: string;
  login: string;
  origin: string;
  refresh_seconds: number;
}

export interface DiskRow {
  id: string;
  name?: string;
  kind: 'windows' | 'wsl' | string;
  mount?: string;
  status: string;
  error?: string;
  severity?: string;
  total_bytes?: number | null;
  used_bytes?: number | null;
  available_bytes?: number | null;
  reserved_bytes?: number | null;
  available_percent?: number | null;
  used_percent?: number | null;
  checked_at?: number | null;
  observed_at?: number | null;
  vhd?: {
    path?: string;
    file_bytes?: number | null;
    host_drive?: string;
    status?: string;
  };
  insight?: {
    hours_to_warning?: number | null;
    hours_to_critical?: number | null;
    days_to_warning?: number | null;
    days_to_critical?: number | null;
    recent_gib_per_hour?: number | null;
    daily_delta_gib?: number | null;
    gib_per_day?: number | null;
    vhd_reclaim_gib?: number | null;
  };
}

export interface HostSnapshot {
  schema?: number;
  status: string;
  source?: string;
  error?: string;
  attempted_at?: number | null;
  observed_at?: number | null;
  failures?: number;
  memory?: {
    total_bytes?: number | null;
    available_bytes?: number | null;
    commit_used_bytes?: number | null;
    commit_limit_bytes?: number | null;
    commit_peak_bytes?: number | null;
    commit_source?: 'performance_info' | 'estimate' | 'cim' | null;
    pagefile_allocated_bytes?: number | null;
    pagefile_used_bytes?: number | null;
    pagefile_peak_bytes?: number | null;
  };
  vmmem?: {
    working_set_bytes?: number | null;
    private_bytes?: number | null;
  };
  wslconfig?: {
    present?: boolean | null;
    memory?: string | null;
    swap?: string | null;
    processors?: string | null;
    auto_memory_reclaim?: string | null;
    sparse_vhd?: string | null;
  };
  windows?: {
    build?: string;
    boot_at?: number | null;
  };
  processes?: Array<{
    name: string;
    working_set_bytes?: number | null;
    private_working_set_bytes?: number | null;
  }>;
  distros?: Array<{
    name: string;
    state?: string;
    version?: string | number;
    default?: boolean;
    vhd_dir?: string;
  }>;
  gpu?: GpuSnapshot;
}

export interface GpuDevice {
  name: string;
  util_percent?: number | null;
  utilization_percent?: number | null;
  memory_used_mib?: number | null;
  memory_total_mib?: number | null;
  memory_used_bytes?: number | null;
  memory_total_bytes?: number | null;
  temperature_c?: number | null;
}

export interface GpuSnapshot {
  status?: string;
  devices?: GpuDevice[];
  error?: string;
}

export interface MetricsData {
  timestamp?: number;
  mem_total_kib?: number;
  mem_available_kib?: number;
  swap_total_kib?: number;
  swap_free_kib?: number;
  psi_some_avg10?: number | null;
  psi_some_avg60?: number | null;
  psi_full_avg10?: number | null;
  psi_full_avg60?: number | null;
  swap_in_mib_per_minute?: number | null;
  swap_out_mib_per_minute?: number | null;
  oom_kills?: number;
  vmmem_bytes?: number | null;
  vmmem_observed_at?: number | null;
  disks?: DiskRow[];
  host?: HostSnapshot | null;
  gpu?: GpuSnapshot | null;
  host_status?: string | null;
  host_memory?: HostSnapshot['memory'] & { observed_at?: number | null };
  gpu_summary?: {
    util_percent?: number | null;
    utilization_percent?: number | null;
    vram_used_mib?: number | null;
    vram_total_mib?: number | null;
    used_bytes?: number | null;
    total_bytes?: number | null;
    temperature_c?: number | null;
  };
}

export interface ProjectUsage {
  project: string;
  provider: string;
  root_pid: number;
  rss_kib: number;
  swap_kib: number;
  cpu_percent?: number | null;
  process_count: number;
  mcp_count: number;
  mcp_rss_kib?: number;
}

export interface TargetIdentitySummary {
  id: string;
  kind?: string;
  name?: string;
  tasks?: Array<{ thread_id: string; title?: string; title_status?: string; source?: string }>;
}

export interface SessionRow {
  session_id?: string;
  root_pid: number;
  provider: string;
  root_name: string;
  project: string;
  age_seconds: number;
  youngest_process_age_seconds?: number;
  rss_kib: number;
  swap_kib: number;
  process_count: number;
  mcp_rss_kib: number;
  mcp_count: number;
  cgroup?: string;
  cpu_percent?: number | null;
  persistent?: boolean;
  stale: boolean;
  killable: boolean;
  kill_block_reason?: string;
  projects?: ProjectUsage[];
  identity?: TargetIdentitySummary;
}

export interface McpRow {
  root_pid: number;
  provider: string;
  root_name: string;
  project: string;
  age_seconds: number;
  rss_kib: number;
  swap_kib: number;
  process_count: number;
  killable: boolean;
  kill_block_reason?: string;
  identity?: TargetIdentitySummary;
}

export interface OtherProcessRow {
  pid: number;
  name: string;
  rss_kib: number;
  swap_kib: number;
  age_seconds: number;
}

export interface ServiceLeak {
  id: string;
  name: string;
  from_bytes: number;
  to_bytes: number;
  hours: number;
}

export type TrendKey = 'rss_kib' | 'cpu_percent' | 'children' | 'mcp' | 'mcp_processes' | 'fds';

export interface ProcessTrend {
  since: number;
  samples: number;
  findings: TrendKey[];
  first: Record<TrendKey, number | null>;
  last: Record<TrendKey, number | null>;
  started: number;
  exited: number;
}

export interface MemoryDiagnosis {
  kind: 'wsl_cache_starvation' | string;
  severity?: string;
  title: string;
  detail: string;
  hint?: string;
  host_available_gib?: number;
  host_commit_percent?: number;
  wsl_available_gib?: number;
  vmmem_gib?: number | null;
}

export interface GmailPolicySummary {
  day?: string;
  sent_count?: number;
  buffered_count?: number;
  last_alert_sent_at?: number;
  daily_limit?: number;
}

export interface SimulationBucket {
  incidents: number;
  critical_incidents: number;
  estimated_emails: number;
  daily_avg_emails: number;
  peak_day_emails: number;
  by_cause_incidents: Record<string, number>;
  by_cause_emails: Record<string, number>;
}

export interface SimulationResult {
  days: number;
  sample_count: number;
  applied_changes: Record<string, number | string | boolean>;
  current: SimulationBucket;
  proposed: SimulationBucket;
  delta_emails: number;
  reduction_percent: number;
}

export interface MonitorData {
  process_trends?: {
    observed_at: number;
    sessions: Record<string, ProcessTrend>;
    residual: Array<{ name: string; count: number; idle_seconds: number }>;
  } | null;
  collected_at: number;
  daemon_updated_at?: number | null;
  stale_after_seconds?: number;
  metrics: MetricsData;
  severity: Severity;
  thresholds: Record<string, number>;
  reasons: string[];
  observations: string[];
  pending_reasons: string[];
  top: ProjectUsage[];
  sessions: SessionRow[];
  mcp: McpRow[];
  mcp_count: number;
  mcp_process_count: number;
  mcp_rss_kib: number;
  stale_session_hours: number;
  top_other: OtherProcessRow[];
  leaks: ServiceLeak[];
  memory_diagnosis?: MemoryDiagnosis | null;
  snooze_until?: number;
  alerts: {
    channels: Record<string, string>;
    channel_errors: Record<string, string>;
    email_heartbeat_enabled: boolean;
    last_alert?: number | null;
    last_email_status?: number | null;
    gmail_policy?: GmailPolicySummary | null;
  };
}

export interface SummaryData {
  severity: Severity;
  updated_at?: number | null;
  stale_after_seconds?: number;
  reasons: string[];
  disk_alerts: string[];
  disk_critical: boolean;
  service_problems: number;
  service_failed: boolean;
  stale_sessions: number;
  snooze_until: number;
}

export interface ServiceContainer {
  name: string;
  state: string;
  health?: string;
  restart_policy?: string;
  memory_bytes?: number | null;
  restart_count?: number;
  health_log?: string[];
}

export interface ServiceHealth {
  ok: boolean | null;
  status: number | null;
  latency_ms?: number | null;
  checked_at?: number | null;
  error?: string;
  stale?: boolean;
  summary?: string;
  detail?: string;
}

export interface ServiceRow {
  id: string;
  key: string;
  name: string;
  kind: 'systemd' | 'compose' | string;
  target: string;
  category: 'foundation' | 'app' | string;
  state: string;
  systemd_substate?: string;
  detail: string;
  autostart: boolean;
  autostart_label?: string;
  registered?: boolean;
  memory_bytes?: number | null;
  memory_high?: number | null;
  memory_max?: number | null;
  error?: string;
  drift?: boolean;
  notice?: string;
  url?: string;
  health?: ServiceHealth;
  containers?: ServiceContainer[];
  launcher?: string;
  launcher_state?: string;
  restart_count?: number | null;
}

export interface ServicesData {
  services: ServiceRow[];
  origin: string;
  updated_at?: number;
}

export interface DiscoverCandidate {
  key: string;
  id: string;
  kind: string;
  target: string;
  name: string;
  category: string;
  autostart: boolean;
  launcher?: string;
  launcher_error?: string;
}

export interface ServiceMemoryPoint {
  timestamp: number;
  services: Record<string, number>;
}

export interface DisksData {
  disks: DiskRow[];
  history: Array<{ timestamp: number; disks: DiskRow[] }>;
  updated_at: number;
  sample_interval_seconds: number;
  thresholds: {
    warning_free_percent: number;
    critical_free_percent: number;
  };
  threshold_lines: string[];
}

export interface DockerDfData {
  available: boolean;
  error?: string;
  checked_at?: number;
  rows: Array<{
    Type: string;
    TotalCount: string;
    Active: string;
    Size: string;
    Reclaimable: string;
  }>;
}

export interface HistorySample {
  bucket_start?: number;
  bucket_end?: number;
  samples?: number;
  cadence?: number;
  gap_before?: boolean;
  gap_reason?: 'interval' | 'boot' | null;
  legacy_aggregate?: boolean;
  bounds?: Record<string, { min: number; max: number; min_at: number; max_at: number }>;
  events?: Array<{ kind: string; at: number; increase?: number }>;
  timestamp: number;
  severity: Severity;
  reasons?: string[];
  observations?: string[];
  metrics: MetricsData;
  mcp_rss_kib?: number;
  mcp_count?: number;
}

export interface HistoricalUsage {
  project: string;
  provider: string;
  root_pid: number;
  rss_kib: number | null;
  delta_rss_kib?: number | null;
  swap_kib: number | null;
  mcp_count?: number | null;
  cpu_percent?: number | null;
  process_count?: number | null;
  mcp_rss_kib?: number | null;
  identity_quality?: 'verified' | 'legacy' | 'unknown';
}

export interface MomentDetail {
  mode: 'moment';
  status: 'ok' | 'gap' | 'unavailable';
  source?: 'history' | 'incident' | 'recent';
  timestamp?: number;
  previous_at?: number | null;
  next_at?: number | null;
  captures?: number[];
  metrics?: MetricsData;
  reasons?: string[];
  sessions?: HistoricalUsage[];
  projects?: Array<Pick<HistoricalUsage, 'project' | 'rss_kib' | 'delta_rss_kib'>>;
  mcp_count?: number | null;
  mcp_rss_kib?: number | null;
  mcp_process_count?: number | null;
  mcp_groups?: Array<HistoricalUsage & { root_name: string; session_root_pid: number }> | null;
  truncated?: boolean;
}

export interface RangeDetail {
  mode: 'range';
  start: number;
  end: number;
  samples: number;
  truncated?: boolean;
  sessions: Array<Pick<HistoricalUsage, 'provider' | 'project' | 'root_pid' | 'identity_quality'> & {
    samples: number;
    first_seen: number;
    last_seen: number;
    duration_seconds: number;
    mean_rss_kib: number | null;
    peak_rss_kib: number | null;
    peak_at?: number | null;
  }>;
}

export interface AttributionData {
  keys: string[];
  rows: Array<{
    timestamp: number;
    projects: Record<string, number>;
  }>;
}

export interface SessionHistoryItem {
  provider: string;
  root_pid: number;
  root_name: string;
  project: string;
  started_at: number;
  first_seen: number;
  last_seen: number;
  peak_rss_kib: number;
  peak_mcp_count: number;
  persistent: boolean;
  ended: boolean;
  duration_seconds: number;
}

export interface IncidentDelivery {
  channel: string;
  label: string;
  status: string;
  attempts?: number;
  attempted_at?: number;
  finished_at?: number;
  detail?: string;
  reason?: string;
}

export interface IncidentDeliveryEnvelope {
  revision?: number;
  state?: string;
  alerted_at?: number;
  next_reminder_at?: number;
  destinations?: Record<string, IncidentDelivery>;
  recovery_keys?: string[];
}

export interface IncidentRow {
  id: string;
  key: string;
  kind?: string;
  state: 'new' | 'active' | 'resolving' | 'resolved' | 'unknown' | string;
  severity: Severity;
  reason: string;
  guidance?: string;
  stale?: boolean;
  recovery_pending?: boolean;
  recovery_unconfirmed?: boolean;
  opened_at: number;
  observed_at?: number;
  updated_at?: number;
  resolved_at?: number | null;
  revision?: number;
  target_id?: string;
  targets?: Array<{
    id: string;
    name: string;
    root_pid: number;
    rss_kib: number;
    project?: string;
    killable?: boolean;
  }>;
  decision?: {
    choice?: 'acknowledge' | 'defer' | 'resume' | string;
    at?: number;
    until?: number;
    actor?: string;
  };
  delivery?: IncidentDeliveryEnvelope | Record<string, IncidentDelivery>;
  history?: Array<{ at: number; event: string; severity?: string; reason?: string }>;
}

export interface IncidentsStore {
  version?: number;
  updated_at: number;
  stale: boolean;
  incidents: IncidentRow[];
  reasons_7d?: Array<{ label: string; episodes?: number; count?: number; total_seconds: number }>;
  delivery_unavailable?: boolean;
}

export interface TargetChild {
  pid: number;
  ppid: number;
  name: string;
  rss_kib: number;
  swap_kib: number;
  state: string;
  age_seconds: number;
}

export interface TargetDetail {
  id: string;
  root_pid: number;
  start_ticks?: number;
  kind: string;
  provider: string;
  name: string;
  cwd: string;
  project: string;
  projects: Array<{ project: string; rss_kib?: number; process_count?: number }>;
  tasks: Array<{ thread_id: string; title?: string; title_status?: string; source?: string }>;
  task_identity?: string;
  identity_note: string;
  rss_kib: number;
  swap_kib: number;
  age_seconds: number;
  process_count: number;
  mcp_tree_count: number;
  member_names?: string[];
  children?: TargetChild[];
  tools?: Array<{ id: string; root_pid: number; name: string; project: string; rss_kib: number; process_count: number }>;
  killable: boolean;
  kill_block_reason: string;
  impact: string;
  recovery_note: string;
  memory_note: string;
  observed_at: number;
}

export interface ActionRecord {
  id: string;
  status: 'preview' | 'executing' | 'verifying' | 'remaining' | 'partial' | 'completed' | 'rejected' | 'expired' | 'unknown';
  created_at?: number;
  expires_at?: number;
  checked_at?: number;
  escalated_at?: number;
  target: TargetDetail;
  signalled: number[];
  remaining: number[];
  escalated_pids?: number[];
  errors?: Array<{ pid: number; kind: string }>;
  replacement_observed?: boolean;
  message: string;
}

export interface ConfigRule {
  key: string;
  value: number | string | boolean | null;
  kind: 'int' | 'float' | 'bool' | 'quiet' | 'channels' | 'quiet_mode';
  editable: boolean;
  min: number | null;
  max: number | null;
  description: string;
  group: string;
  default: number | string | boolean | null;
}

export interface ConfigRequestStatus {
  id?: string;
  key?: string;
  value?: unknown;
  requested_at?: number;
  interval_seconds?: number;
  daemon_updated_at?: number;
  state?: 'pending' | 'applied' | 'failed';
  message?: string;
}

export interface SettingsData {
  config_path: string;
  load_warnings: string[];
  groups: string[];
  rules: ConfigRule[];
  disk_drives: string[];
  disk_thresholds?: Record<string, Record<string, number>>;
  disk_limit_keys?: Record<string, [number, number]>;
  wsl_vhd_path: string;
  project_roots: string[];
  channels: Record<string, string>;
  channel_errors: Record<string, string>;
  config_request?: ConfigRequestStatus;
  interval_seconds?: number;
  weekly_report?: { slot?: string; sent_at?: number; status?: string };
  code_copies?: { level: string; detail: string; cli_commit?: string; web_commit?: string };
}

export interface PushKeyData {
  available: boolean;
  public_key?: string;
  reason?: string;
  subscriptions: number;
}

export interface PushDevice {
  id: string;
  label: string;
  created_at: number;
  host: string;
}

export interface AuditRecord {
  time: string;
  uid?: number;
  actor?: string;
  op: string;
  id?: string;
  action?: string;
  ok: boolean;
  error?: string;
  detail?: Record<string, unknown>;
}
