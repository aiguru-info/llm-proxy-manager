// v5.0.0 — Admin CompliancePage. Surfaces compliance_events,
// compliance_policy_changes, and the cluster preflight readiness card
// (decision 32). Filterable + CSV-exportable per spec §3.2 / §9.3.
import { useMemo, useState } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { Download, RefreshCw, ShieldAlert, Server } from 'lucide-react'
import { complianceApi, keysApi, loggingApi, llmEmergencyApi, type RetentionEntry } from '@/api'
import { ConfirmDialog } from '@/components/ui/ConfirmDialog'
import { useToast } from '@/components/ui/Toast'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/Card'
import { Button } from '@/components/ui/Button'
import { Badge } from '@/components/ui/Badge'
import { Spinner } from '@/components/ui/Spinner'
import { useAuth } from '@/context/AuthContext'
import { formatTimeForUser } from '@/utils/time'
import { KNOWN_COMPANIES } from '@/types'
import type { ComplianceEventType, CompliancePolicyChange } from '@/types'

const EVENT_TYPES: { id: ComplianceEventType; label: string; variant: 'warning' | 'danger' | 'info' | 'muted' }[] = [
  { id: 'model_substitution',       label: 'model_substitution',       variant: 'warning' },
  { id: 'client_product_refusal',   label: 'client_product_refusal',   variant: 'danger'  },
  { id: 'compliance_no_substitute', label: 'compliance_no_substitute', variant: 'danger'  },
  { id: 'cache_filtered',           label: 'cache_filtered',           variant: 'info'    },
  { id: 'memory_filtered',          label: 'memory_filtered',          variant: 'info'    },
  { id: 'path_not_allowed',         label: 'path_not_allowed',         variant: 'muted'   },
]

function truncate(s: string | null | undefined, n: number): string {
  if (!s) return '—'
  return s.length > n ? s.slice(0, n) + '…' : s
}

function recordedDelivery(change: CompliancePolicyChange): string {
  switch (change.cluster_sync_status) {
    case 'local-only':
    case 'local_only':
      return 'Local record only'
    case 'unverified':
      return 'Peer delivery unverified'
    default:
      // Earlier acknowledgments did not establish remote application.
      return 'No verification recorded'
  }
}

const POLICY_LABELS: Record<string, string> = {
  blocked_companies: 'Blocked companies',
  allowed_companies: 'Allowed companies',
  blocked_models: 'Blocked models',
  allowed_models: 'Allowed models',
  allowed_paths: 'Allowed paths',
  compliance_system_blocked_companies: 'Blocked companies',
  compliance_custom_companies: 'Custom companies',
  mcp_tools_allow: 'Allowed tools',
  mcp_tools_deny: 'Denied tools',
  mcp_schema_token_budget: 'Tool schema token budget',
  activity_logging: 'Activity logging',
  activity_log_rows_in_window: 'Activity log retention',
  purge_intent: 'Audit retention',
  enabled: 'Enabled',
  deleted_at: 'Retirement',
}

function isKeyChange(change: CompliancePolicyChange): boolean {
  return change.scope === 'per_key' || change.scope === 'api_key'
}

function changedFields(change: CompliancePolicyChange): string {
  const before = change.before_state ?? {}
  const after = change.after_state ?? {}
  const labels = Object.entries(POLICY_LABELS)
    .filter(([field]) => JSON.stringify(before[field]) !== JSON.stringify(after[field]))
    .map(([, label]) => label)
  return labels.join(', ') || 'Other policy fields'
}

export function CompliancePage() {
  const { user } = useAuth()
  const [apiKeyId, setApiKeyId] = useState<string>('')
  const [eventType, setEventType] = useState<string>('')
  const [start, setStart] = useState<string>('')
  const [end, setEnd] = useState<string>('')
  const [blockedCompany, setBlockedCompany] = useState<string>('')
  const [showReadiness, setShowReadiness] = useState(false)

  // Key list for the api_key dropdown (so the user sees names not opaque IDs).
  const { data: keys } = useQuery({ queryKey: ['apikeys'], queryFn: keysApi.list })

  const filters = useMemo(() => ({
    api_key_id: apiKeyId || null,
    event_type: eventType || null,
    start: start || null,
    end: end || null,
    blocked_company: blockedCompany || null,
  }), [apiKeyId, eventType, start, end, blockedCompany])

  const { data: events, isLoading: eventsLoading, refetch } = useQuery({
    queryKey: ['compliance-events', filters],
    queryFn: () => complianceApi.events(filters),
  })

  const { data: policyChanges, isFetching: historyLoading, isError: historyFailed } = useQuery({
    queryKey: ['compliance-policy-changes', apiKeyId],
    queryFn: () => complianceApi.policyChanges(apiKeyId || null, 50),
    retry: false,
    staleTime: 0,
  })

  // An older gateway returns every scope even when the key filter is set.
  const visibleChanges = Array.isArray(policyChanges?.changes)
    ? policyChanges.changes.filter(change => !apiKeyId || (isKeyChange(change) && change.target_id === apiKeyId))
    : []

  const {
    data: readiness, isFetching: readinessLoading, isError: readinessFailed, refetch: refetchReadiness,
  } = useQuery({
    queryKey: ['compliance-readiness'],
    queryFn: complianceApi.clusterReady,
    enabled: showReadiness,
    retry: false,
    staleTime: 0,
  })

  // An older gateway can claim readiness without comparing policy.
  const standalone = readiness?.policy_verification === 'standalone'
    && readiness.cluster_enabled === false && readiness.peers?.length === 0
    && readiness.ready_for_policy_change === true
    && readiness.current_compliance_state_consistent === true

  const csvHref = complianceApi.eventsCsvUrl(filters)

  function keyName(id: string | null | undefined): string {
    if (!id) return '—'
    const k = keys?.find(x => x.id === id)
    return k ? (k.name || k.key_prefix) : id.slice(0, 8) + '…'
  }

  function policyTarget(change: CompliancePolicyChange): string {
    if (isKeyChange(change)) return keyName(change.target_id)
    if (change.scope === 'system') return 'System'
    if (change.scope === 'per_provider') return 'Provider'
    return 'Other'
  }

  return (
    <div className="p-6 space-y-6 max-w-7xl">
      {/* v5.2.0 / Batch V1 — LLM-call emergency stop (kill switch) */}
      <LLMEmergencyStopPanel />
      {/* v5.1.0 / Batch C1 — activity-log on/off panic button */}
      <LoggingControlsPanel />
      {/* v5.1.1 / Batch C2 — time-range bulk purge */}
      <ActivityLogPurgePanel />
      {/* v5.1.2 / Batch C3 — retention period editable */}
      <RetentionPanel />
      <div className="flex items-start justify-between flex-wrap gap-3">
        <div>
          <h1 className="text-xl font-bold text-gray-900 dark:text-gray-100 flex items-center gap-2">
            <ShieldAlert className="h-5 w-5 text-indigo-500" />
            Compliance Events
          </h1>
          <p className="text-sm text-gray-400 mt-0.5">
            Audit log of every model substitution, 451 refusal, cache/memory filter, and path-denied event.
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Button
            size="sm"
            variant="outline"
            onClick={() => {
              if (showReadiness) void refetchReadiness()
              else setShowReadiness(true)
            }}
            disabled={readinessLoading}
          >
            <Server className="h-4 w-4 mr-1.5" />Cluster preflight
          </Button>
          <a href={csvHref} download>
            <Button size="sm" variant="outline">
              <Download className="h-4 w-4 mr-1.5" />Export CSV
            </Button>
          </a>
          <Button size="sm" onClick={() => refetch()}>
            <RefreshCw className="h-4 w-4 mr-1.5" />Refresh
          </Button>
        </div>
      </div>

      {showReadiness && (
        <Card>
          <CardHeader><CardTitle>Cluster preflight</CardTitle></CardHeader>
          <CardContent>
            {readinessLoading ? (
              <div className="flex justify-center py-4"><Spinner /></div>
            ) : readinessFailed || !readiness || readiness.error || !Array.isArray(readiness.peers) ? (
              <p role="alert" className="text-sm text-gray-600 dark:text-gray-300">Could not load cluster readiness.</p>
            ) : (
              <div className="space-y-4 text-sm text-gray-700 dark:text-gray-300">
                <div className="flex flex-wrap items-center gap-2">
                  <Badge variant={standalone ? 'info' : 'warning'}>
                    {standalone ? 'Single node' : 'Policy unverified'}
                  </Badge>
                  <span>
                    {standalone
                      ? 'Clustering is off. No peer comparison is required.'
                      : 'Check policy on each node. A healthy peer can still have different settings.'}
                  </span>
                </div>
                <dl className="grid gap-3 sm:grid-cols-3">
                  {['Active streams', 'Active requests', 'Oldest active request'].map(label => (
                    <div key={label}>
                      <dt className="text-xs text-gray-600 dark:text-gray-400">{label}</dt>
                      <dd className="mt-1 font-medium">Unavailable</dd>
                    </div>
                  ))}
                </dl>
                <p>This check cannot measure active work. Check for open requests and streams before maintenance.</p>
                {readiness.peers.length > 0 ? (
                  <div className="overflow-x-auto border-t border-gray-200 dark:border-gray-700 pt-2">
                    <table className="w-full text-xs">
                      <thead>
                        <tr className="text-left text-gray-600 dark:text-gray-400">
                          <th className="py-1">Peer</th>
                          <th className="py-1">Last reported status</th>
                          <th className="py-1">Last heartbeat</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-gray-100 dark:divide-gray-700">
                        {readiness.peers.map((peer, index) => {
                          const status = peer.status || (peer.healthy ? 'healthy' : 'unknown')
                          return (
                            <tr key={index}>
                              <td className="py-1.5 pr-2">{peer.name}</td>
                              <td className="py-1.5 pr-2">
                                <Badge variant={status === 'healthy' ? 'success' : 'warning'}>
                                  {status.charAt(0).toUpperCase() + status.slice(1)}
                                </Badge>
                              </td>
                              <td className="py-1.5">
                                {peer.last_heartbeat_at ? formatTimeForUser(peer.last_heartbeat_at, user) : 'Unknown'}
                              </td>
                            </tr>
                          )
                        })}
                      </tbody>
                    </table>
                  </div>
                ) : !standalone && (
                  <p>No peers reported. Check the cluster configuration and peer connections.</p>
                )}
              </div>
            )}
          </CardContent>
        </Card>
      )}

      {/* Filters */}
      <Card>
        <CardContent>
          <div className="grid grid-cols-1 md:grid-cols-5 gap-3">
            <div className="flex flex-col gap-1">
              <label htmlFor="filter-key" className="text-xs font-semibold text-gray-400 uppercase tracking-wide">API key</label>
              <select
                id="filter-key"
                value={apiKeyId}
                onChange={e => setApiKeyId(e.target.value)}
                className="px-2 py-1.5 text-sm rounded-lg border bg-white dark:bg-gray-800 text-gray-900 dark:text-gray-100 border-gray-300 dark:border-gray-600 focus:border-indigo-500 focus:ring-2 focus:ring-indigo-500 focus:outline-none"
              >
                <option value="">All keys</option>
                {(keys ?? []).map(k => (
                  <option key={k.id} value={k.id}>{k.name || k.key_prefix}</option>
                ))}
              </select>
            </div>
            <div className="flex flex-col gap-1">
              <label htmlFor="filter-event" className="text-xs font-semibold text-gray-400 uppercase tracking-wide">Event type</label>
              <select
                id="filter-event"
                value={eventType}
                onChange={e => setEventType(e.target.value)}
                className="px-2 py-1.5 text-sm rounded-lg border bg-white dark:bg-gray-800 text-gray-900 dark:text-gray-100 border-gray-300 dark:border-gray-600 focus:border-indigo-500 focus:ring-2 focus:ring-indigo-500 focus:outline-none"
              >
                <option value="">All events</option>
                {EVENT_TYPES.map(t => (
                  <option key={t.id} value={t.id}>{t.label}</option>
                ))}
              </select>
            </div>
            <div className="flex flex-col gap-1">
              <label htmlFor="filter-company" className="text-xs font-semibold text-gray-400 uppercase tracking-wide">Blocked company</label>
              <select
                id="filter-company"
                value={blockedCompany}
                onChange={e => setBlockedCompany(e.target.value)}
                className="px-2 py-1.5 text-sm rounded-lg border bg-white dark:bg-gray-800 text-gray-900 dark:text-gray-100 border-gray-300 dark:border-gray-600 focus:border-indigo-500 focus:ring-2 focus:ring-indigo-500 focus:outline-none"
              >
                <option value="">All companies</option>
                {KNOWN_COMPANIES.map(c => (
                  <option key={c.id} value={c.id}>{c.label}</option>
                ))}
              </select>
            </div>
            <div className="flex flex-col gap-1">
              <label htmlFor="filter-start" className="text-xs font-semibold text-gray-400 uppercase tracking-wide">Start</label>
              <input
                id="filter-start"
                type="datetime-local"
                value={start}
                onChange={e => setStart(e.target.value)}
                className="px-2 py-1.5 text-sm rounded-lg border bg-white dark:bg-gray-800 text-gray-900 dark:text-gray-100 border-gray-300 dark:border-gray-600 focus:border-indigo-500 focus:ring-2 focus:ring-indigo-500 focus:outline-none"
              />
            </div>
            <div className="flex flex-col gap-1">
              <label htmlFor="filter-end" className="text-xs font-semibold text-gray-400 uppercase tracking-wide">End</label>
              <input
                id="filter-end"
                type="datetime-local"
                value={end}
                onChange={e => setEnd(e.target.value)}
                className="px-2 py-1.5 text-sm rounded-lg border bg-white dark:bg-gray-800 text-gray-900 dark:text-gray-100 border-gray-300 dark:border-gray-600 focus:border-indigo-500 focus:ring-2 focus:ring-indigo-500 focus:outline-none"
              />
            </div>
          </div>
        </CardContent>
      </Card>

      {/* Events table */}
      <Card>
        <CardContent className="p-0">
          {eventsLoading ? (
            <div className="flex justify-center py-10"><Spinner /></div>
          ) : !events || events.events.length === 0 ? (
            <p className="text-sm text-gray-400 text-center py-10">No compliance events match these filters.</p>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-xs">
                <thead className="bg-gray-50 dark:bg-gray-800/50 border-b border-gray-200 dark:border-gray-700">
                  <tr className="text-left text-gray-400 uppercase tracking-wide">
                    <th className="px-3 py-2">Audit ID</th>
                    <th className="px-3 py-2">API key</th>
                    <th className="px-3 py-2">Event</th>
                    <th className="px-3 py-2">When</th>
                    <th className="px-3 py-2">Requested</th>
                    <th className="px-3 py-2">Served</th>
                    <th className="px-3 py-2">Provider</th>
                    <th className="px-3 py-2">Blocked co.</th>
                    <th className="px-3 py-2">Reason</th>
                    <th className="px-3 py-2">User-Agent</th>
                    <th className="px-3 py-2 text-right">Status</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-gray-100 dark:divide-gray-700">
                  {events.events.map(ev => {
                    const variant = EVENT_TYPES.find(t => t.id === ev.event_type)?.variant ?? 'muted'
                    return (
                      <tr key={ev.audit_id}>
                        <td className="px-3 py-2 font-mono text-gray-600 dark:text-gray-400" title={ev.audit_id}>
                          {truncate(ev.audit_id, 10)}
                        </td>
                        <td className="px-3 py-2 text-gray-700 dark:text-gray-300" title={ev.api_key_id}>
                          {keyName(ev.api_key_id)}
                        </td>
                        <td className="px-3 py-2">
                          <Badge variant={variant}>{ev.event_type}</Badge>
                        </td>
                        <td className="px-3 py-2 text-gray-600 dark:text-gray-400 whitespace-nowrap">
                          {formatTimeForUser(ev.requested_at, user)}
                        </td>
                        <td className="px-3 py-2 font-mono text-gray-700 dark:text-gray-300">
                          {ev.requested_model ?? '—'}
                        </td>
                        <td className="px-3 py-2 font-mono text-gray-700 dark:text-gray-300">
                          {ev.served_model ?? '—'}
                        </td>
                        <td className="px-3 py-2 font-mono text-gray-600 dark:text-gray-400">
                          {ev.served_provider_id ? truncate(ev.served_provider_id, 12) : '—'}
                        </td>
                        <td className="px-3 py-2 font-mono text-gray-700 dark:text-gray-300">
                          {ev.blocked_company ?? '—'}
                        </td>
                        <td className="px-3 py-2 text-gray-600 dark:text-gray-400">
                          {ev.reason_code ?? '—'}
                        </td>
                        <td
                          className="px-3 py-2 text-gray-600 dark:text-gray-400 max-w-[180px] truncate"
                          title={ev.client_user_agent ?? ''}
                        >
                          {truncate(ev.client_user_agent, 28)}
                        </td>
                        <td className="px-3 py-2 text-right text-gray-700 dark:text-gray-300 font-mono">
                          {ev.http_status ?? '—'}
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
          )}
        </CardContent>
      </Card>

      {/* Policy changes audit */}
      <Card>
        <CardHeader><CardTitle>Recent policy changes</CardTitle></CardHeader>
        <CardContent>
          {historyLoading ? (
            <div className="flex justify-center py-4"><Spinner /></div>
          ) : historyFailed || !Array.isArray(policyChanges?.changes) ? (
            <p role="alert" className="text-sm text-gray-600 dark:text-gray-300">Could not load policy changes.</p>
          ) : visibleChanges.length === 0 ? (
            <p className="text-sm text-gray-600 dark:text-gray-300">
              {apiKeyId ? 'No recent changes found for this key.' : 'No policy changes recorded yet.'}
            </p>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-xs">
                <thead className="text-left text-gray-600 dark:text-gray-400 uppercase tracking-wide">
                  <tr>
                    <th className="py-1">When</th>
                    <th className="py-1">Applies to</th>
                    <th className="py-1">Changed fields</th>
                    <th className="py-1">Delivery at edit time</th>
                    <th className="py-1">User ID</th>
                    <th className="py-1">Reason</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-gray-100 dark:divide-gray-700 text-gray-700 dark:text-gray-300">
                  {visibleChanges.map(change => (
                    <tr key={change.policy_change_id}>
                      <td className="py-1.5 whitespace-nowrap pr-3">{formatTimeForUser(change.changed_at, user)}</td>
                      <td className="py-1.5 pr-3">{policyTarget(change)}</td>
                      <td className="py-1.5 pr-3">{changedFields(change)}</td>
                      <td className="py-1.5 pr-3">{recordedDelivery(change)}</td>
                      <td className="py-1.5 font-mono break-all pr-3">{change.changed_by_user_id ?? 'Unknown'}</td>
                      <td className="py-1.5 whitespace-pre-wrap break-words">{change.reason ?? '—'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  )
}


// ── v5.2.0 / Batch V1 — LLM emergency stop (kill switch) ───────────
function LLMEmergencyStopPanel() {
  const qc = useQueryClient()
  const toast = useToast()
  const { user } = useAuth()
  const { data: status, isLoading } = useQuery({
    queryKey: ['llm-emergency-status'],
    queryFn: llmEmergencyApi.status,
    refetchInterval: 30_000,
  })
  const [reason, setReason] = useState('')
  const [confirmOn, setConfirmOn] = useState(false)

  const toggleMut = useMutation({
    mutationFn: (enabled: boolean) => llmEmergencyApi.toggle(enabled, reason || undefined),
    onSuccess: (r) => {
      qc.invalidateQueries({ queryKey: ['llm-emergency-status'] })
      toast.success(`LLM emergency stop ${r.enabled ? 'ENGAGED' : 'DISENGAGED'}` + (r.noop ? ' (no-op)' : ''))
      setReason('')
      setConfirmOn(false)
    },
    onError: (e: Error) => toast.error(e.message),
  })

  if (isLoading || !status) {
    return (
      <Card>
        <CardContent className="py-3 flex items-center justify-center">
          <Spinner />
        </CardContent>
      </Card>
    )
  }

  const on = status.enabled
  return (
    <Card className={on ? 'border-2 border-red-500' : undefined}>
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          <ShieldAlert className={'h-5 w-5 ' + (on ? 'text-red-500' : 'text-gray-400')} />
          LLM Emergency Stop
        </CardTitle>
      </CardHeader>
      <CardContent>
        <div className="flex flex-col sm:flex-row sm:items-start gap-4">
          <div className="flex-1 min-w-0">
            <div className="flex items-center gap-2 flex-wrap">
              <span className={
                'inline-flex items-center gap-1.5 text-sm font-semibold px-2 py-0.5 rounded ' +
                (on
                  ? 'bg-red-100 dark:bg-red-900/40 text-red-800 dark:text-red-300 ring-2 ring-red-500/40'
                  : 'bg-emerald-100 dark:bg-emerald-900/40 text-emerald-800 dark:text-emerald-300')
              }>
                {on ? '⛔ ENGAGED' : '● ROUTING'}
              </span>
              <span className="text-sm text-gray-700 dark:text-gray-300">
                {on
                  ? 'ALL upstream LLM dispatch is refused with 503 + compliance audit row. Per-key blocklists are bypassed (this is the master switch). Background workers also halt.'
                  : 'Provider routing is operating normally. Per-key + system blocklists apply as configured.'}
              </span>
            </div>
            {status.last_flip && (
              <p className="text-xs text-gray-500 dark:text-gray-400 mt-1.5">
                Last flip: {formatTimeForUser(status.last_flip.changed_at, user)}{' '}
                by <strong>{status.last_flip.changed_by ?? 'unknown'}</strong>
                {status.last_flip.reason && (
                  <> — <span className="italic">{status.last_flip.reason}</span></>
                )}
              </p>
            )}
            <div className="mt-3 flex flex-col sm:flex-row gap-2">
              <input
                type="text"
                placeholder={on
                  ? 'Reason for disengaging (audit trail)…'
                  : 'Reason for engaging (incident/cutover/investigation)…'}
                value={reason}
                onChange={e => setReason(e.target.value)}
                className="flex-1 px-2.5 py-1.5 text-sm rounded border bg-white dark:bg-gray-800 border-gray-300 dark:border-gray-600"
                maxLength={2000}
              />
              {on ? (
                <Button
                  size="sm"
                  onClick={() => toggleMut.mutate(false)}
                  loading={toggleMut.isPending}
                >
                  Disengage Stop
                </Button>
              ) : (
                <Button
                  size="sm" variant="danger"
                  onClick={() => setConfirmOn(true)}
                  loading={toggleMut.isPending}
                >
                  Engage Emergency Stop
                </Button>
              )}
            </div>
          </div>
        </div>

        <ConfirmDialog
          open={confirmOn}
          title="Engage LLM emergency stop?"
          message={
            'This halts ALL upstream LLM dispatch fleet-wide via cluster sync (~60s). Every /v1/messages, ' +
            '/v1/chat/completions, and background worker request returns 503 until disengaged. Use for ' +
            'compliance incidents, vendor outage cascades, or cutover windows. This flip and every blocked ' +
            'request are themselves recorded in compliance_events / compliance_policy_changes.'
          }
          confirmLabel="Engage emergency stop"
          variant="danger"
          loading={toggleMut.isPending}
          onConfirm={() => toggleMut.mutate(true)}
          onCancel={() => setConfirmOn(false)}
        />
      </CardContent>
    </Card>
  )
}


// ── v5.1.0 / Batch C1 — Activity-log toggle ─────────────────────────
function LoggingControlsPanel() {
  const qc = useQueryClient()
  const toast = useToast()
  const { user } = useAuth()
  const { data: status, isLoading } = useQuery({
    queryKey: ['logging-status'],
    queryFn: loggingApi.status,
    refetchInterval: 30_000,
  })
  const [reason, setReason] = useState('')
  const [confirmOff, setConfirmOff] = useState(false)

  const toggleMut = useMutation({
    mutationFn: (enabled: boolean) => loggingApi.toggle(enabled, reason || undefined),
    onSuccess: (r) => {
      qc.invalidateQueries({ queryKey: ['logging-status'] })
      toast.success(`Activity logging ${r.enabled ? 'ENABLED' : 'DISABLED'}` + (r.noop ? ' (no-op)' : ''))
      setReason('')
      setConfirmOff(false)
    },
    onError: (e: Error) => toast.error(e.message),
  })

  if (isLoading || !status) {
    return (
      <Card>
        <CardContent className="py-3 flex items-center justify-center">
          <Spinner />
        </CardContent>
      </Card>
    )
  }

  const on = status.enabled
  return (
    <Card>
      <CardHeader>
        <CardTitle>Activity Logging</CardTitle>
      </CardHeader>
      <CardContent>
        <div className="flex flex-col sm:flex-row sm:items-start gap-4">
          <div className="flex-1 min-w-0">
            <div className="flex items-center gap-2 flex-wrap">
              <span className={
                'inline-flex items-center gap-1.5 text-sm font-semibold px-2 py-0.5 rounded ' +
                (on
                  ? 'bg-emerald-100 dark:bg-emerald-900/40 text-emerald-800 dark:text-emerald-300'
                  : 'bg-red-100 dark:bg-red-900/40 text-red-800 dark:text-red-300 ring-2 ring-red-500/40')
              }>
                {on ? '● ON' : '◯ OFF'}
              </span>
              <span className="text-sm text-gray-700 dark:text-gray-300">
                {on
                  ? 'capturing full request + response metadata to activity_log + SSE dashboard'
                  : 'NO new activity log entries are being persisted or streamed. Compliance audit (this page) is unaffected.'}
              </span>
            </div>
            {status.last_flip && (
              <p className="text-xs text-gray-500 dark:text-gray-400 mt-1.5">
                Last flip: {formatTimeForUser(status.last_flip.changed_at, user)}{' '}
                by <strong>{status.last_flip.changed_by ?? 'unknown'}</strong>
                {status.last_flip.reason && (
                  <> — <span className="italic">{status.last_flip.reason}</span></>
                )}
              </p>
            )}
            <div className="mt-3 flex flex-col sm:flex-row gap-2">
              <input
                type="text"
                placeholder={on
                  ? 'Reason for turning OFF (encouraged for audit)…'
                  : 'Reason for turning ON…'}
                value={reason}
                onChange={e => setReason(e.target.value)}
                className="flex-1 px-2.5 py-1.5 text-sm rounded border bg-white dark:bg-gray-800 border-gray-300 dark:border-gray-600"
                maxLength={2000}
              />
              {on ? (
                <Button
                  size="sm" variant="danger"
                  onClick={() => setConfirmOff(true)}
                  loading={toggleMut.isPending}
                >
                  Turn OFF
                </Button>
              ) : (
                <Button
                  size="sm"
                  onClick={() => toggleMut.mutate(true)}
                  loading={toggleMut.isPending}
                >
                  Turn ON
                </Button>
              )}
            </div>
          </div>
        </div>

        <ConfirmDialog
          open={confirmOff}
          title="Disable activity logging?"
          message={
            'Activity log capture will halt until re-enabled. Existing rows are NOT deleted; the daily ' +
            'compliance audit chain continues for this page. This flip is itself recorded in compliance_policy_changes.'
          }
          confirmLabel="Disable logging"
          variant="danger"
          loading={toggleMut.isPending}
          onConfirm={() => toggleMut.mutate(false)}
          onCancel={() => setConfirmOff(false)}
        />
      </CardContent>
    </Card>
  )
}


// ── v5.1.1 / Batch C2 — Time-range bulk purge ──────────────────────
function ActivityLogPurgePanel() {
  const qc = useQueryClient()
  const toast = useToast()
  const [start, setStart] = useState('')
  const [end, setEnd] = useState('')
  const [reason, setReason] = useState('')
  const [confirmOpen, setConfirmOpen] = useState(false)

  const purgeMut = useMutation({
    mutationFn: () => {
      // Convert local datetime-local inputs to UTC Unix seconds.
      const s = new Date(start).getTime() / 1000
      const e = new Date(end).getTime() / 1000
      return loggingApi.purge(s, e, reason)
    },
    onSuccess: (r) => {
      qc.invalidateQueries({ queryKey: ['compliance-events'] })
      const peersFailed = r.peers.filter(p => p.status !== 'ok').length
      if (peersFailed > 0) {
        toast.error(
          `Local deleted ${r.local.deleted}; ${peersFailed}/${r.peers.length} peers failed — retry recommended`,
        )
      } else {
        toast.success(
          `Purged ${r.local.deleted} local${
            r.peers.length ? ` + ${r.peers.reduce((a,p)=>a+p.deleted,0)} across ${r.peers.length} peers` : ''
          }`,
        )
      }
      setStart(''); setEnd(''); setReason('')
      setConfirmOpen(false)
    },
    onError: (e: Error) => toast.error(e.message),
  })

  const startMs = start ? new Date(start).getTime() : NaN
  const endMs = end ? new Date(end).getTime() : NaN
  const windowDays = (endMs - startMs) / 86400000
  const validWindow = !!start && !!end && endMs > startMs && windowDays <= 90
  const canSubmit = validWindow && reason.trim().length > 0 && !purgeMut.isPending

  return (
    <Card>
      <CardHeader>
        <CardTitle>Activity Log — Time-range purge</CardTitle>
      </CardHeader>
      <CardContent>
        <p className="text-xs text-gray-500 dark:text-gray-400 mb-3">
          Permanently delete activity_log rows whose <code className="font-mono text-[10px]">created_at</code> falls in the window.
          Fans out to all peers via HMAC. Window is capped at 90 days. <strong>compliance_events</strong> and <strong>compliance_policy_changes</strong> are
          NOT touched — the audit chain stays intact. Every purge writes a system-scope audit row recording who, when, the window, the row count, and your reason.
        </p>
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
          <label className="flex flex-col gap-1">
            <span className="text-xs font-medium text-gray-700 dark:text-gray-300">Start (local time)</span>
            <input
              type="datetime-local"
              value={start}
              onChange={e => setStart(e.target.value)}
              className="px-2.5 py-1.5 text-sm rounded border bg-white dark:bg-gray-800 border-gray-300 dark:border-gray-600"
            />
          </label>
          <label className="flex flex-col gap-1">
            <span className="text-xs font-medium text-gray-700 dark:text-gray-300">End (local time)</span>
            <input
              type="datetime-local"
              value={end}
              onChange={e => setEnd(e.target.value)}
              className="px-2.5 py-1.5 text-sm rounded border bg-white dark:bg-gray-800 border-gray-300 dark:border-gray-600"
            />
          </label>
        </div>
        <label className="flex flex-col gap-1 mt-3">
          <span className="text-xs font-medium text-gray-700 dark:text-gray-300">Reason (required, captured in audit row)</span>
          <input
            type="text"
            value={reason}
            onChange={e => setReason(e.target.value)}
            placeholder="e.g. PII captured during 2026-06-06 cursor-bridge debugging session"
            className="px-2.5 py-1.5 text-sm rounded border bg-white dark:bg-gray-800 border-gray-300 dark:border-gray-600"
            maxLength={2000}
          />
        </label>
        <div className="mt-3 flex items-center gap-3 flex-wrap">
          {validWindow && (
            <span className="text-xs text-gray-500 dark:text-gray-400">
              Window: <strong>{windowDays.toFixed(1)} days</strong>
            </span>
          )}
          {start && end && endMs <= startMs && (
            <span className="text-xs text-red-600 dark:text-red-400">End must be after start.</span>
          )}
          {windowDays > 90 && (
            <span className="text-xs text-red-600 dark:text-red-400">Window exceeds 90-day cap.</span>
          )}
          <div className="ml-auto">
            <Button
              size="sm"
              variant="danger"
              onClick={() => setConfirmOpen(true)}
              disabled={!canSubmit}
              loading={purgeMut.isPending}
            >
              Purge window
            </Button>
          </div>
        </div>

        <ConfirmDialog
          open={confirmOpen}
          title="Purge activity log window?"
          message={
            `${windowDays.toFixed(1)} days of activity_log rows will be permanently deleted across this node ` +
            `AND every reachable peer. compliance audit tables are untouched. An audit row is written recording ` +
            `this action.`
          }
          confirmLabel="Purge"
          variant="danger"
          loading={purgeMut.isPending}
          onConfirm={() => purgeMut.mutate()}
          onCancel={() => setConfirmOpen(false)}
        />
      </CardContent>
    </Card>
  )
}


// ── v5.1.2 / Batch C3 — Retention editable ────────────────────────
function RetentionPanel() {
  const qc = useQueryClient()
  const toast = useToast()
  const { data: state, isLoading } = useQuery({
    queryKey: ['retention-state'],
    queryFn: loggingApi.retention,
  })
  const [infoDays,    setInfoDays]    = useState<string>('')
  const [warningDays, setWarningDays] = useState<string>('')
  const [errorDays,   setErrorDays]   = useState<string>('')
  const [reason,      setReason]      = useState<string>('')

  const saveMut = useMutation({
    mutationFn: () => {
      const body: {
        info_days?: number | null
        warning_days?: number | null
        error_days?: number | null
        clear_info?: boolean
        clear_warning?: boolean
        clear_error?: boolean
        reason?: string
      } = { reason: reason || undefined }
      // Send only fields the operator changed. Empty string + the
      // explicit "use default" radio means "clear" (handled by the
      // clear_* flag); a typed number sends that value.
      if (infoDays === 'clear')    body.clear_info = true
      else if (infoDays !== '')    body.info_days = Number(infoDays)
      if (warningDays === 'clear') body.clear_warning = true
      else if (warningDays !== '') body.warning_days = Number(warningDays)
      if (errorDays === 'clear')   body.clear_error = true
      else if (errorDays !== '')   body.error_days = Number(errorDays)
      return loggingApi.setRetention(body)
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['retention-state'] })
      toast.success('Retention updated; next prune sweep honors the new values')
      setInfoDays(''); setWarningDays(''); setErrorDays(''); setReason('')
    },
    onError: (e: Error) => toast.error(e.message),
  })

  if (isLoading || !state) {
    return (
      <Card>
        <CardContent className="py-3 flex items-center justify-center">
          <Spinner />
        </CardContent>
      </Card>
    )
  }

  function row(
    label: string, color: 'gray' | 'amber' | 'red',
    entry: RetentionEntry,
    value: string, setter: (v: string) => void,
  ) {
    const pill = (
      color === 'gray'  ? 'bg-gray-100 dark:bg-gray-800 text-gray-700 dark:text-gray-300' :
      color === 'amber' ? 'bg-amber-100 dark:bg-amber-900/40 text-amber-800 dark:text-amber-300' :
                          'bg-red-100   dark:bg-red-900/40   text-red-800   dark:text-red-300'
    )
    return (
      <div className="grid grid-cols-1 sm:grid-cols-12 gap-2 items-center py-2 border-b border-gray-200 dark:border-gray-700 last:border-0">
        <div className="sm:col-span-3">
          <span className={`inline-block text-xs font-semibold uppercase px-2 py-0.5 rounded ${pill}`}>{label}</span>
        </div>
        <div className="sm:col-span-3 text-xs text-gray-500 dark:text-gray-400">
          env default <strong>{entry.env_default}d</strong> ·
          override <strong>{entry.override ?? '—'}</strong> ·
          effective <strong>{entry.effective_days}d</strong>
        </div>
        <div className="sm:col-span-6 flex items-center gap-2">
          <input
            type="number" min={1} max={36500}
            value={value === 'clear' ? '' : value}
            onChange={e => setter(e.target.value)}
            placeholder={`new days (default ${entry.env_default})`}
            className="flex-1 px-2.5 py-1.5 text-sm rounded border bg-white dark:bg-gray-800 border-gray-300 dark:border-gray-600"
          />
          <label className="flex items-center gap-1 text-xs text-gray-500 dark:text-gray-400">
            <input
              type="checkbox"
              checked={value === 'clear'}
              onChange={e => setter(e.target.checked ? 'clear' : '')}
            />
            use default
          </label>
        </div>
      </div>
    )
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle>Activity Log Retention</CardTitle>
      </CardHeader>
      <CardContent>
        <p className="text-xs text-gray-500 dark:text-gray-400 mb-3">
          Per-severity retention. Each severity-tier of activity_log row is auto-deleted
          after its number of days. Override the env default per tier; clearing the override
          falls back to env. Edits land in <code className="font-mono text-[10px]">system_settings</code>{' '}
          (cluster-synced) and the next prune sweep honors them within ~24 hours.
        </p>
        <div className="rounded border border-gray-200 dark:border-gray-700">
          {row('info',    'gray',  state.info,    infoDays,    setInfoDays)}
          {row('warning', 'amber', state.warning, warningDays, setWarningDays)}
          {row('error',   'red',   state.error,   errorDays,   setErrorDays)}
        </div>
        <div className="mt-3 flex flex-col sm:flex-row gap-2 items-stretch">
          <input
            type="text"
            value={reason}
            onChange={e => setReason(e.target.value)}
            placeholder="Reason (captured in audit row)"
            className="flex-1 px-2.5 py-1.5 text-sm rounded border bg-white dark:bg-gray-800 border-gray-300 dark:border-gray-600"
            maxLength={2000}
          />
          <Button
            size="sm"
            onClick={() => saveMut.mutate()}
            loading={saveMut.isPending}
            disabled={infoDays === '' && warningDays === '' && errorDays === ''}
          >
            Save retention edits
          </Button>
        </div>
      </CardContent>
    </Card>
  )
}
