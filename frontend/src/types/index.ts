// ── Auth ─────────────────────────────────────────────────────────────────────
export type TimeFormatPref = '12h' | '24h' | null
export interface AuthUser {
  username: string
  role: 'admin' | 'user'
  timezone?: string | null     // IANA name, null = browser default
  time_format?: TimeFormatPref // 12h | 24h | null = locale default
}

// ── Providers ─────────────────────────────────────────────────────────────────
export type ProviderType =
  | 'anthropic' | 'openai' | 'google' | 'vertex' | 'grok' | 'ollama' | 'compatible'
  | 'claude-oauth'   // v2.7.0: Claude Pro Max subscription via pasted OAuth credentials
  | 'ChatGPT-oauth-plan'    // v3.0.15: OpenAI Codex CLI / ChatGPT subscription via OAuth
  | 'cohere'         // v3.0.23: primarily embeddings (also rerank/chat)
  | 'azure'          // v3.0.66: Microsoft Azure OpenAI Service
  | 'openrouter'     // v3.1.3: OpenRouter multi-vendor marketplace
  | 'grok-web'       // v3.2.0: grok.com web subscription via cookie replay
  | 'cursor-oauth'   // v4.4.31: Cursor Pro/Business subscription via the cursor-bridge sidecar

export interface Provider {
  id: string
  name: string
  provider_type: ProviderType
  api_key: string | null        // masked: "sk-ant-ap..."
  base_url: string | null
  default_model: string | null
  priority: number
  enabled: boolean
  timeout_sec: number
  exclude_from_tool_requests: boolean
  hold_down_sec: number | null
  failure_threshold: number | null
  extra_config: Record<string, unknown>
  created_at: string
  // v2.7.0: surfaced only for claude-oauth providers. null otherwise.
  oauth_expires_at?: number | null
  has_oauth_refresh_token?: boolean
  // v5.15.0 (#508): per-provider fan-out pick strategy. null = inherit
  // app-wide default (currently 'least_utilized').
  oauth_account_strategy?: string | null
  // v2.7.8: when set, the provider's auth failed and admin must re-key
  // (or re-OAuth). UI renders a red "Needs re-auth" badge.
  auth_failed?: { since: number; last_error: string } | null
  // v3.0.64+: per-provider subscription-quota tracking. Surfaced when
  // ``usage_tracking_enabled=true`` on the provider AND a session/weekly
  // window has been computed by the usage tracker. Both pcts are 0-N
  // (can exceed 100 if the operator's configured limit is lower than
  // the actual upstream allowance — e.g. Anthropic Pro Max). Tokens
  // are absolute counts when the limit hasn't been set (pct == null).
  usage_tracking_enabled?: boolean
  usage_session_pct?: number | null
  usage_weekly_pct?: number | null
  usage_session_tokens?: number | null
  usage_weekly_tokens?: number | null
  usage_session_limit_tokens?: number | null
  usage_weekly_limit_tokens?: number | null
  // v3.9.8 — which source the pct values came from. ``external_scrape``
  // = authoritative from Anthropic Console / ChatGPT Cloud. ``internal_window``
  // = proxy-side traffic counter (only ~proxy slice of the account usage,
  // can be wildly off for shared accounts — see CHANGELOG v3.9.8). UI
  // shows a badge so operators can see which source is in play.
  usage_data_source?: 'external_scrape' | 'internal_window' | null
  usage_captured_at?: string | null
  // v3.7.0/v3.7.1/v3.7.2/v3.7.3 — Anthropic Console billing scrape +
  // auto-rotation surface. Operator pastes a captured browser cookie
  // blob; the scraper runs every 4h and writes ExternalUsageSnapshot
  // rows. When seven_day_utilization >= 95% the auto-rotation rule
  // sets auto_skip_until = snapshot.seven_day_resets_at; router
  // skips this provider until then. Cookies themselves are never
  // returned by the API — only the boolean has_anthropic_session_cookies.
  anthropic_org_uuid?: string | null
  has_anthropic_session_cookies?: boolean
  anthropic_session_captured_at?: number | null
  // v3.7.27 (#245) — Codex / ChatGPT Plus usage scrape. Operator-pasted
  // analytics endpoint URL + cookies. Same shape as the Anthropic
  // fields above. The cookies themselves are never returned by the API
  // — only has_codex_session_cookies plus the captured-at timestamp.
  codex_usage_endpoint_url?: string | null
  has_codex_session_cookies?: boolean
  codex_session_captured_at?: number | null
  // v3.7.28 (#252 phase 1) — manual override lock. When the operator
  // clicks Disable, manual_override_until is set so the upcoming AI
  // supervisor will not re-enable the provider. Enable clears it.
  // The UI banner reads ``manual_override_active`` to decide whether
  // to render at all.
  manual_override_active?: boolean
  manual_override_until?: string | null
  manual_override_set_by?: string | null
  manual_override_set_at?: string | null
  manual_override_reason?: string | null
  auto_skip_until?: string | null
  auto_skip_reason?: string | null
}

export interface ProviderFormData {
  name: string
  provider_type: ProviderType
  api_key?: string
  base_url?: string
  default_model?: string
  priority: number
  enabled: boolean
  timeout_sec: number
  exclude_from_tool_requests: boolean
  hold_down_sec: number | null
  failure_threshold: number | null
  extra_config: Record<string, unknown>
  // v2.7.0: the JSON blob (or bare token) the admin pastes for claude-oauth
  oauth_credentials_blob?: string
}

export interface ModelCapability {
  id: number
  provider_id: string
  model_id: string
  tasks: string[]
  latency: 'low' | 'medium' | 'high'
  cost_tier: 'economy' | 'standard' | 'premium'
  safety: number
  context_length: number
  regions: string[]
  modalities: string[]
  native_reasoning: boolean
  native_tools: boolean
  native_vision: boolean
  source: 'inferred' | 'manual'
  // v3.5.0+ — model-identity fields. Optional on the wire; older
  // proxies omit them. See docs/rfc/2026-05-model-identity.md
  // for the canonical naming convention + family/variant rationale.
  aliases?: string[]
  model_family?: string | null
  model_variant?: string | null
}

export interface TestResult {
  success: boolean
  response?: string
  error?: string
  model: string
}

// v4.4 M-5 (Path A) — per-node bridge auth state for providers that
// maintain a node-local credentialed session (today only grok-web
// when running on the per-node-bridge topology; the type is reused
// for any future per-node-session provider).
export type NodeAuthStateValue =
  | 'ok'
  | 'expired'
  | 'needs_reauth'
  | 'never_authed'
  | 'bridge_down'

export interface NodeAuthState {
  node_id: string
  auth_state: NodeAuthStateValue
  last_ok_at: string | null
  last_check_at: string | null
  reauth_url: string | null
  last_error: string | null
}

export interface ScannedModel {
  model_id: string
  tasks: string[]
  cost_tier: string
  native_reasoning: boolean
}

// ── Circuit Breaker ───────────────────────────────────────────────────────────
export type CBState = 'closed' | 'open' | 'half-open'

export interface CircuitBreakerInfo {
  state: CBState
  failures: number
  hold_down_remaining: number
  retry_in_sec?: number
}

// ── API Keys ──────────────────────────────────────────────────────────────────
// v3.7.17 — 'admin-readonly-catalog' is the narrow-scope key the
// coordinator-hub team provisions in their "Proxy Catalog Admin Key"
// setting. Backed by app/auth/catalog_scope.py (v3.7.2): can edit
// /api/llm/models/{id} per-model aliases/family/variant, but
// verify_api_key rejects it on /v1/messages + /v1/chat/completions,
// so it cannot make inference calls.
export type KeyType = 'standard' | 'claude-code' | 'admin-readonly-catalog'

export interface ApiKey {
  id: string
  name: string
  key_prefix: string
  key_type: KeyType
  enabled: boolean
  total_requests: number
  total_tokens: number
  total_cost_usd: number
  spending_cap_usd: number | null
  rate_limit_rpm: number | null
  last_used_at: string | null
  created_at: string
  can_reveal?: boolean
  raw_key?: string  // only on create response
  // v5.0.0 compliance fields. blocked_companies / allowed_paths are JSON
  // arrays of strings; nulls mean "no per-key restriction" (system policy
  // still applies). debug_echo_enabled gates /api/debug/echo-client.
  blocked_companies?: string[] | null
  allowed_paths?: string[] | null
  // v5.2.1 / Batch V2 — fine-grained policy. allowed_companies non-empty
  // switches that dimension to allowlist mode. blocked_models /
  // allowed_models entries can be exact names or fnmatch globs
  // ("claude-*", "gpt-4-*-turbo"); null = no per-key restriction.
  allowed_companies?: string[] | null
  blocked_models?: string[] | null
  allowed_models?: string[] | null
  debug_echo_enabled?: boolean
  // v5.20.7 — refusal detection + cascade flags
  refusal_detection_enabled?: boolean
  refusal_prompt_hardening?: boolean
  refusal_retry_enabled?: boolean
  refusal_retry_max_attempts?: number | null
  // v5.20.10 — self-edit permissions list. null = self-edit disabled.
  self_edit_permissions?: string[] | null
  // v5.21.2 — per-key default LMRH refuse-tolerance dim.
  default_refuse_tolerance?: string | null
  // v5.1.1 / Batch B1 UI — present when ?include_deleted=true is used
  // (Trash tab). null/undefined for live keys.
  deleted_at?: string | null
}

// v5.0.0 — taxonomy of company IDs the operator can preset in the
// blocked_companies multi-select. Backend ships the full map in
// app/compliance/company_map.py; we hard-code the display labels for
// the form so the picker works without a roundtrip.
export interface CompanyChoice {
  id: string
  label: string
}

export const KNOWN_COMPANIES: CompanyChoice[] = [
  { id: 'anthropic', label: 'Anthropic' },
  { id: 'openai',    label: 'OpenAI' },
  { id: 'google',    label: 'Google' },
  { id: 'xai',       label: 'xAI' },
  { id: 'cohere',    label: 'Cohere' },
  { id: 'meta',      label: 'Meta' },
  { id: 'mistral',   label: 'Mistral' },
  { id: 'aws',       label: 'AWS' },
  { id: 'microsoft', label: 'Microsoft (Azure)' },
  { id: 'amazon',    label: 'Amazon' },
]

// v5.0.0 — /api/me/compliance response shape.
// v5.0.8 — endpoint now returns one of two shapes depending on auth path:
//   view="per_key"  (called with api_key)     — original per-key transparency
//   view="system"   (called with session)     — admin operator's system-wide view
export interface PerKeyComplianceView {
  view: 'per_key'
  api_key_id: string
  api_key_name: string
  per_key_blocked_companies: string[]
  system_blocked_companies: string[]
  effective_blocked_companies: string[]
  allowed_paths: string[] | null
  debug_echo_enabled: boolean
  recent_substitutions_24h: number
  recent_451_count_24h: number
  last_policy_change: {
    changed_at: string | null
    reason: string | null
    changed_by_user_id: string | null
  } | null
  compliance_disclaimer_url: string | null
  policy_active_at: string
}

export interface SystemComplianceView {
  view: 'system'
  viewer_username: string
  viewer_role: string
  system_blocked_companies: string[]
  effective_blocked_companies: string[]
  keys_with_per_key_policy: number
  fleet_recent_substitutions_24h: number
  fleet_recent_451_count_24h: number
  last_policy_change: {
    changed_at: string | null
    scope: string
    reason: string | null
    changed_by_user_id: string | null
  } | null
  compliance_disclaimer_url: string | null
  policy_active_at: string
}

export type MyComplianceResponse = PerKeyComplianceView | SystemComplianceView

// v5.0.0 — compliance_events row.
export type ComplianceEventType =
  | 'model_substitution'
  | 'client_product_refusal'
  | 'compliance_no_substitute'
  | 'cache_filtered'
  | 'memory_filtered'
  | 'path_not_allowed'

export interface ComplianceEvent {
  audit_id: string
  api_key_id: string
  event_type: ComplianceEventType
  requested_at: string
  requested_model: string | null
  served_model: string | null
  served_provider_id: string | null
  blocked_company: string | null
  reason_code: string | null
  client_user_agent: string | null
  http_status: number | null
}

export interface CompliancePolicyChange {
  cluster_sync_status?: string | null
  policy_change_id: string
  changed_at: string
  changed_by_user_id: string | null
  scope: string
  target_id: string | null
  before_state: Record<string, unknown> | null
  after_state: Record<string, unknown> | null
  reason: string | null
}

export interface ClusterCompliancePeer {
  name: string
  status?: string
  healthy?: boolean
  last_heartbeat_at?: string | null
  last_sync_at?: string | null
  current_state_hash?: string | null
}

export interface ClusterComplianceReadiness {
  ready_for_policy_change: boolean
  cluster_size: number | null
  quorum_size: number | null
  cluster_enabled?: boolean
  policy_verification?: 'standalone' | 'unverified'
  current_compliance_state_consistent: boolean | null
  active_streams_cluster_wide: number | null
  active_requests_cluster_wide: number | null
  oldest_active_request_started_at: string | null
  peers: ClusterCompliancePeer[]
  error?: string
}

// ── Users ─────────────────────────────────────────────────────────────────────
export interface User {
  id: string
  username: string
  role: 'admin' | 'user'
  // v5.22.7 — delivery address for self-service password reset. Null for
  // accounts created before the feature; those must be reset by an admin.
  email?: string | null
  created_at: string
}

// ── Activity Log ──────────────────────────────────────────────────────────────
export type Severity = 'info' | 'warning' | 'error' | 'critical'

export interface ActivityEvent {
  id: number
  event_type: string
  severity: Severity
  message: string
  provider_id: string | null
  timestamp: string
  metadata: Record<string, unknown>
}

// ── Metrics ───────────────────────────────────────────────────────────────────
export interface MetricBucket {
  ts: string
  requests: number
  successes: number
  failures: number
  total_tokens: number
  total_cost_usd: number
  avg_latency_ms: number
  circuit_state: CBState
}

export interface ProviderSummary {
  provider_id: string
  provider_name?: string
  requests: number
  successes: number
  failures: number
  success_rate: number
  total_tokens: number
  total_cost_usd: number
  avg_latency_ms: number
  avg_ttft_ms?: number
  circuit_state: CBState
}

export interface MetricsSummary {
  hours: number
  providers: ProviderSummary[]
  circuit_breakers: Record<string, CircuitBreakerInfo>
  // v4.4.21 — added so the UI can label which node served this slice.
  node_id?: string
}

// v4.4.21 — per-node Provider Summary: GET /api/monitoring/metrics-by-node
export interface MetricsByNodeNode {
  node_id: string
  ok: boolean
  providers?: ProviderSummary[]
  error?: string
}

export interface MetricsByNodeResponse {
  hours: number
  nodes: MetricsByNodeNode[]
}

// v3.0.73 — /api/monitoring/cache-stats response shape (rolling window).
export interface CacheStatsBucket {
  events: number
  events_with_cache_read: number
  events_with_cache_creation: number
  cache_read_tokens: number
  cache_creation_tokens: number
  new_input_tokens: number
  cache_hit_rate_pct: number
  cache_share_of_input_pct: number
  estimated_savings_usd: number
}

export interface CacheStatsGroup extends CacheStatsBucket {
  id: string
  name: string
}

export interface CacheStatsTimeBucket extends CacheStatsBucket {
  bucket_start: string  // ISO 8601 UTC
  bucket_end: string
}

export interface CacheStats {
  window_minutes: number
  rate_per_million_usd: number
  cache_discount_pct: number
  overall: CacheStatsBucket
  by_group: CacheStatsGroup[]
  group_by: 'provider' | 'api_key' | 'none'
  // v3.0.80+: present when caller passes bucket_minutes>0
  bucket_minutes?: number
  time_series?: CacheStatsTimeBucket[]
}

// ── Cluster ───────────────────────────────────────────────────────────────────
export interface ClusterNode {
  id: string
  name: string
  url: string
  status: 'healthy' | 'degraded' | 'unreachable' | 'unknown'
  latency_ms?: number
  last_heartbeat?: number
  healthy_providers?: number
  total_providers?: number
  // v5.1.0 / Batch A2 — peer's __version__ (from local; from /health for peers).
  // Used by the UI to surface version skew at a glance.
  version?: string | null
}

export interface ClusterStatus {
  cluster_enabled: boolean
  local_node: ClusterNode
  peers: ClusterNode[]
  total_nodes: number
  healthy_nodes: number
}

// ── Health ────────────────────────────────────────────────────────────────────
export interface BreakerDefaults {
  failureThreshold: number
  holdDownSec: number
  openTimeoutSec: number
}

export interface HealthStatus {
  status: 'healthy' | 'degraded'
  version: string
  nodeId?: string | null
  totalProviders: number
  healthyProviders: number
  circuitBreakers?: Record<string, CircuitBreakerInfo>
  breakerDefaults?: BreakerDefaults
}

export interface ExternalStatus {
  anthropic: { available?: boolean; degraded: boolean; description: string }
  openai: { available?: boolean; degraded: boolean; description: string }
  google: { available?: boolean; degraded: boolean; description: string }
}
