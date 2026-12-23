import { useGatewayHealth } from '@/api/useGatewayHealth'
import { useState } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { useNavigate } from 'react-router-dom'
import { Plus, RefreshCw, Search, ChevronDown, ChevronUp, Trash2, Edit2, Copy, ToggleLeft, ToggleRight, Play, FileText } from 'lucide-react'
import { providersApi, monitoringApi } from '@/api'
import { Card, CardContent } from '@/components/ui/Card'
import { Button } from '@/components/ui/Button'
import { Badge } from '@/components/ui/Badge'
import { Spinner } from '@/components/ui/Spinner'
import { Modal, ModalHeader, ModalBody, ModalFooter } from '@/components/ui/Modal'
import { ConfirmDialog } from '@/components/ui/ConfirmDialog'
import { BreakerDelay, CircuitBreakerBadge } from '@/components/providers/CircuitBreakerBadge'
import { useToast } from '@/components/ui/Toast'
import type { Provider } from '@/types'
import { AttentionPanel } from '@/components/providers/AttentionPanel'
import { ProviderModels } from '@/components/providers/ProviderModels'
import { useAuth } from '@/context/AuthContext'
import { formatTimeForUser } from '@/utils/time'
import { ordinal } from '@/utils/ordinal'
import { ProviderForm, type ProviderFormState, emptyProviderForm, providerToForm, providerToDuplicateForm, OAUTH_PROVIDER_TYPES } from '@/components/providers/ProviderForm'
import { clsx } from 'clsx'


function breakerSetting(override: number | null, fallback?: number, unit = '') {
  // Zero inherits the gateway value in the routing layer.
  if (override) return String(override) + unit
  if (fallback == null) return 'Global setting'
  return String(fallback) + unit + ' (global)'
}

export function ProvidersPage() {
  const qc = useQueryClient()
  const toast = useToast()
  const navigate = useNavigate()
  const { user } = useAuth()
  const [search, setSearch] = useState('')
  const [expanded, setExpanded] = useState<string | null>(null)
  const [showModal, setShowModal] = useState(false)
  const [editing, setEditing] = useState<Provider | null>(null)
  const [duplicateOf, setDuplicateOf] = useState<string | null>(null)
  const [form, setForm] = useState<ProviderFormState>(emptyProviderForm())
  const [deleteId, setDeleteId] = useState<string | null>(null)
  const [testResults, setTestResults] = useState<Record<string, { success: boolean; response?: string; error?: string }>>({})
  const [testingId, setTestingId] = useState<string | null>(null)

  const { data: providers, isLoading } = useQuery({ queryKey: ['providers'], queryFn: providersApi.list, refetchInterval: 30_000 })
  const { data: health } = useGatewayHealth()
  const defaults = health?.breakerDefaults
  // v3.0.6: per-provider metrics (24h window) shown inline on each card.
  // Lookup by provider_id; fall back to zeros when no data yet.
  const { data: metrics } = useQuery({
    queryKey: ['metrics', 24],
    queryFn: () => monitoringApi.metrics(24),
    refetchInterval: 60_000,
  })
  const metricsByProvider: Record<string, {
    requests: number; success_rate: number; avg_latency_ms: number; total_cost_usd: number; total_tokens: number;
  }> = {}
  for (const m of metrics?.providers ?? []) {
    metricsByProvider[m.provider_id] = m
  }

  // v3.0.39: rolling-window stats (1h / 24h / 7d / 30d) shown inline.
  const { data: rollingStats } = useQuery({
    queryKey: ['providers-rolling'],
    queryFn: providersApi.rollingStats,
    refetchInterval: 60_000,
  })
  const rollingByProvider: Record<string, {
    '1h':  { requests: number; success_pct: number | null }
    '24h': { requests: number; success_pct: number | null }
    '7d':  { requests: number; success_pct: number | null }
    '30d': { requests: number; success_pct: number | null }
  }> = {}
  for (const r of rollingStats ?? []) {
    rollingByProvider[r.provider_id] = r.windows as never
  }

  // Sort dropdown for the providers list — cards aren't column-clickable so
  // we expose the sort dimension as a small select. Default: priority asc
  // (matches routing precedence).
  const [sortBy, setSortBy] = useState<'priority' | 'name' | 'requests' | 'success_rate' | 'avg_latency_ms' | 'total_cost_usd'>('priority')

  const saveMutation = useMutation({
    mutationFn: async (data: ProviderFormState) => {
      // v2.7.1 / v3.0.15: OAuth providers (claude-oauth or codex-oauth) with an
      // authorize_url + callback go through their type-specific exchange/rotate
      // endpoints instead of the plain POST/PUT.
      const isOAuthExchange =
        data.oauth_state && data.oauth_callback &&
        (data.provider_type === 'claude-oauth' || data.provider_type === 'ChatGPT-oauth-plan' || data.provider_type === 'cursor-oauth')
      // v4.4.33: cursor-oauth's polished path uses state+poll (no callback paste).
      // Operator clicks Finish Authentication; backend polls Cursor's IDE auth
      // endpoint and returns the token.
      const isCursorPoll =
        data.provider_type === 'cursor-oauth' &&
        data.oauth_state && !data.oauth_callback
      if (!editing && isCursorPoll) {
        return providersApi.cursorOauthPoll({
          state: data.oauth_state,
          name: data.name,
          default_model: data.default_model || undefined,
          base_url: data.base_url || undefined,
          priority: data.priority,
          enabled: data.enabled,
          timeout_sec: data.timeout_sec,
          exclude_from_tool_requests: data.exclude_from_tool_requests,
          hold_down_sec: data.hold_down_sec,
          failure_threshold: data.failure_threshold,
          extra_config: data.extra_config,
        })
      }
      if (editing && isCursorPoll) {
        await providersApi.cursorOauthPollRotate(editing.id, { state: data.oauth_state })
        return providersApi.update(editing.id, data)
      }
      if (!editing && isOAuthExchange) {
        const payload = {
          state: data.oauth_state,
          callback: data.oauth_callback,
          name: data.name,
          default_model: data.default_model || undefined,
          base_url: data.base_url || undefined,
          priority: data.priority,
          enabled: data.enabled,
          timeout_sec: data.timeout_sec,
          exclude_from_tool_requests: data.exclude_from_tool_requests,
          hold_down_sec: data.hold_down_sec,
          failure_threshold: data.failure_threshold,
          extra_config: data.extra_config,
        }
        if (data.provider_type === 'ChatGPT-oauth-plan') return providersApi.codexOauthExchange(payload)
        if (data.provider_type === 'cursor-oauth') return providersApi.cursorOauthExchange(payload)
        return providersApi.oauthExchange(payload)
      }
      // v2.7.7 / v3.0.15: re-auth in place when editing with state+callback.
      if (editing && isOAuthExchange) {
        const rotatePayload = { state: data.oauth_state, callback: data.oauth_callback }
        if (data.provider_type === 'ChatGPT-oauth-plan') {
          await providersApi.codexOauthRotate(editing.id, rotatePayload)
        } else if (data.provider_type === 'cursor-oauth') {
          await providersApi.cursorOauthRotate(editing.id, rotatePayload)
        } else {
          await providersApi.oauthRotate(editing.id, rotatePayload)
        }
        return providersApi.update(editing.id, data)
      }
      return editing ? providersApi.update(editing.id, data) : providersApi.create(data)
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['providers'] })
      toast.success(editing ? 'Provider updated' : 'Provider created')
      closeModal()
    },
    onError: (e: Error) => toast.error(e.message),
  })

  const toggleMutation = useMutation({
    mutationFn: (id: string) => providersApi.toggle(id),
    onSuccess: () => qc.invalidateQueries({ queryKey: ['providers'] }),
    onError: (e: Error) => toast.error(e.message),
  })

  const clearAuthFailMutation = useMutation({
    mutationFn: (id: string) => providersApi.clearAuthFailure(id),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['providers'] })
      toast.success('Auth-failure flag cleared')
    },
    onError: (e: Error) => toast.error(e.message),
  })

  const deleteMutation = useMutation({
    mutationFn: (id: string) => providersApi.delete(id),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['providers'] })
      toast.success('Provider deleted')
    },
    onError: (e: Error) => toast.error(e.message),
  })

  const scanMutation = useMutation({
    mutationFn: (id: string) => providersApi.scanModels(id),
    onSuccess: (data, id) => {
      qc.invalidateQueries({ queryKey: ['providers'] })
      qc.invalidateQueries({ queryKey: ['capabilities', id] })
      if (data.warning) {
        toast.error(data.warning)
      } else {
        toast.success(`Scanned ${data.scanned} model${data.scanned !== 1 ? 's' : ''}`)
      }
      setExpanded(id)
    },
    onError: (e: Error) => toast.error(e.message),
  })

  // v3.9.19 (initial) + v5.3.5 (parity ship): bulk-refresh subscription
  // usage stats for EVERY credentialed claude-oauth + ChatGPT-oauth-plan +
  // cursor-oauth provider, re-evaluating rotation rules across all three.
  // Pre-v5.3.5 only fired the Anthropic endpoint; Codex + Cursor were
  // worker-only (4h cadence) with no manual trigger. Now fans out to all
  // three vendors in parallel and aggregates the per-vendor counts into
  // a single toast.
  const refreshBillingMutation = useMutation({
    mutationFn: async () => {
      const [anth, codex, cursor] = await Promise.allSettled([
        providersApi.refreshAllBilling(),
        providersApi.refreshAllCodexBilling(),
        providersApi.refreshAllCursorBilling(),
      ])
      const pick = <T extends { providers: number; scraped_ok: number; returned_to_service: number }>(
        r: PromiseSettledResult<T>,
      ): T => r.status === 'fulfilled' ? r.value : ({ providers: 0, scraped_ok: 0, returned_to_service: 0 } as T)
      const a = pick(anth)
      const c = pick(codex)
      const cu = pick(cursor)
      return {
        providers: a.providers + c.providers + cu.providers,
        scraped_ok: a.scraped_ok + c.scraped_ok + cu.scraped_ok,
        returned_to_service: a.returned_to_service + c.returned_to_service + cu.returned_to_service,
        per_vendor: {
          anthropic: { providers: a.providers, scraped_ok: a.scraped_ok, error: anth.status === 'rejected' ? anth.reason?.message : undefined },
          codex:     { providers: c.providers, scraped_ok: c.scraped_ok, error: codex.status === 'rejected' ? codex.reason?.message : undefined },
          cursor:    { providers: cu.providers, scraped_ok: cu.scraped_ok, error: cursor.status === 'rejected' ? cursor.reason?.message : undefined },
        },
      }
    },
    onSuccess: (data) => {
      qc.invalidateQueries({ queryKey: ['providers'] })
      qc.invalidateQueries({ queryKey: ['claude-oauth-snapshots'] })
      qc.invalidateQueries({ queryKey: ['subscription-snapshots'] })
      if (data.providers === 0) {
        toast.error('No subscription accounts (claude-oauth / codex-oauth / cursor-oauth) configured')
      } else if (data.scraped_ok === 0) {
        toast.error(`Usage refresh failed for all ${data.providers} accounts — check OAuth tokens / cookies`)
      } else if (data.returned_to_service > 0) {
        toast.success(`Refreshed ${data.scraped_ok}/${data.providers} accounts — ${data.returned_to_service} returned to service`)
      } else {
        toast.success(`Refreshed ${data.scraped_ok}/${data.providers} accounts — usage stats updated`)
      }
    },
    onError: (e: Error) => toast.error(e.message),
  })

  // v5.3.5 — per-provider scrape (mirrors the bulk button above but
  // for one row in the expanded card). Routes to the correct vendor
  // endpoint based on the provider's type. Single mutation handle so
  // the Expanded card's loading state only spins for the row that was
  // clicked (checked via .variables?.id === p.id in the render).
  const refreshOneUsageMutation = useMutation({
    mutationFn: async (provider: Provider) => {
      if (provider.provider_type === 'claude-oauth') {
        return await providersApi.refreshBillingNow(provider.id)
      }
      if (provider.provider_type === 'ChatGPT-oauth-plan') {
        return await providersApi.refreshCodexBillingNow(provider.id)
      }
      if (provider.provider_type === 'cursor-oauth') {
        return await providersApi.refreshCursorBillingNow(provider.id)
      }
      throw new Error(`No billing scrape endpoint for provider_type=${provider.provider_type}`)
    },
    onSuccess: (data) => {
      qc.invalidateQueries({ queryKey: ['providers'] })
      qc.invalidateQueries({ queryKey: ['subscription-snapshots'] })
      if (!data.ok) {
        toast.error(`Scrape failed: ${data.auth_state}${data.http_status ? ` (HTTP ${data.http_status})` : ''}`)
        return
      }
      const fh = (data as { five_hour_utilization?: number | null }).five_hour_utilization
      const sd = (data as { seven_day_utilization?: number | null }).seven_day_utilization
      const fhStr = fh != null ? `5h: ${fh.toFixed(0)}%` : null
      const sdStr = sd != null ? `7d: ${sd.toFixed(0)}%` : null
      const parts = [fhStr, sdStr].filter(Boolean)
      toast.success(parts.length > 0 ? `Scrape OK — ${parts.join(' · ')}` : 'Scrape OK')
    },
    onError: (e: Error) => toast.error(e.message),
  })

  function openCreate() {
    setDuplicateOf(null)
    setEditing(null)
    setForm(emptyProviderForm())
    setShowModal(true)
  }

  function openEdit(p: Provider) {
    setEditing(p)
    setForm(providerToForm(p))
    setShowModal(true)
  }

  function openDuplicate(p: Provider) {
    setEditing(null)
    setForm(providerToDuplicateForm(p))
    setDuplicateOf(p.name)
    setShowModal(true)
  }

  function closeModal() {
    setShowModal(false)
    setEditing(null)
    setDuplicateOf(null)
  }

  async function handleTest(id: string) {
    setTestingId(id)
    try {
      const res = await providersApi.test(id)
      setTestResults(prev => ({ ...prev, [id]: res }))
    } catch (e: unknown) {
      setTestResults(prev => ({ ...prev, [id]: { success: false, error: (e as Error).message } }))
    } finally {
      setTestingId(null)
    }
  }

  const filtered = (providers ?? []).filter(p =>
    p.name.toLowerCase().includes(search.toLowerCase()) ||
    p.provider_type.toLowerCase().includes(search.toLowerCase())
  )
  // v3.0.6: sort by metrics dimension. Priority is asc (lower priority
  // number = higher routing precedence); name is alpha asc; everything
  // else is desc (more interesting first).
  filtered.sort((a, b) => {
    const ma = metricsByProvider[a.id]
    const mb = metricsByProvider[b.id]
    switch (sortBy) {
      case 'priority': return (a.priority ?? 0) - (b.priority ?? 0)
      case 'name':     return a.name.localeCompare(b.name)
      case 'requests': return (mb?.requests ?? 0) - (ma?.requests ?? 0)
      case 'success_rate': return (mb?.success_rate ?? 0) - (ma?.success_rate ?? 0)
      case 'avg_latency_ms': return (mb?.avg_latency_ms ?? 0) - (ma?.avg_latency_ms ?? 0)
      case 'total_cost_usd': return (mb?.total_cost_usd ?? 0) - (ma?.total_cost_usd ?? 0)
    }
  })

  // v2.7.8 BUG-010: identify priorities shared by ≥2 enabled providers so the
  // UI can surface a yellow warning ("ties broken by created_at order").
  const priorityTies = new Set<number>()
  {
    const counts = new Map<number, number>()
    for (const p of (providers ?? [])) {
      if (!p.enabled) continue
      counts.set(p.priority, (counts.get(p.priority) ?? 0) + 1)
    }
    for (const [pri, n] of counts) if (n > 1) priorityTies.add(pri)
  }

  // v3.7.6 / v4.4.41 — fetch latest external snapshots for each
  // subscription-tier provider (claude-oauth via Anthropic Console
  // scrape; cursor-oauth via Cursor dashboard scrape) so we can render
  // the 🥇 router's pick today badge next to the one with the lowest
  // utilization in its account pool. The router uses the same signal
  // (see app/routing/external_rotation.py:reorder_subscription_by_utilization)
  // so the badge reflects actual routing behavior, not just stored
  // operator priority. Generalized in v4.4.41 to cover both types.
  const SUBSCRIPTION_TYPES = ['claude-oauth', 'cursor-oauth'] as const
  const subscriptionIds = (providers ?? [])
    .filter(p => SUBSCRIPTION_TYPES.includes(p.provider_type as typeof SUBSCRIPTION_TYPES[number]) && p.enabled)
    .map(p => p.id)
  const subscriptionIdsKey = subscriptionIds.join(',')
  const { data: subscriptionUtilMap } = useQuery({
    queryKey: ['subscription-snapshots', subscriptionIdsKey],
    queryFn: async () => {
      const out: Record<string, number> = {}
      for (const id of subscriptionIds) {
        try {
          const rows = await providersApi.listSnapshots(id, 1)
          if (rows.length && rows[0].seven_day_utilization != null) {
            out[id] = rows[0].seven_day_utilization
          }
        } catch { /* no snapshot yet — fine */ }
      }
      return out
    },
    enabled: subscriptionIds.length >= 2,
    staleTime: 60_000,
    refetchInterval: 120_000,
  })
  // Per-type "router's pick today" — within each subscription type,
  // the provider with the LOWEST utilization AND no active auto-skip.
  // Returns null per-type when we don't have enough data to rank
  // (e.g. only one provider of that type, or no snapshots).
  const pickPerType = (type: typeof SUBSCRIPTION_TYPES[number]): string | null => {
    if (!subscriptionUtilMap) return null
    const sameType = (providers ?? []).filter(p => p.provider_type === type)
    if (sameType.length < 2) return null
    const candidates = sameType
      .filter(p =>
        p.enabled &&
        !(p.auto_skip_until && new Date(p.auto_skip_until).getTime() > Date.now()) &&
        subscriptionUtilMap[p.id] !== undefined
      )
      .sort((a, b) => (subscriptionUtilMap[a.id] ?? 999) - (subscriptionUtilMap[b.id] ?? 999))
    return candidates.length > 0 ? candidates[0].id : null
  }
  const claudeOauthPreferred: string | null = pickPerType('claude-oauth')
  const cursorOauthPreferred: string | null = pickPerType('cursor-oauth')

  // v5.3.5 — gate the bulk button on ANY subscription provider type
  // (was just claude-oauth; now also includes ChatGPT-oauth-plan and
  // cursor-oauth so the button appears on the compliance-locked cluster
  // where claude-oauth is intentionally tombstoned).
  const hasAnySubscriptionProvider = (providers ?? []).some(
    p => p.provider_type === 'claude-oauth'
      || p.provider_type === 'ChatGPT-oauth-plan'
      || p.provider_type === 'cursor-oauth',
  )

  return (
    <div className="p-6 space-y-6 max-w-6xl">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-xl font-bold text-gray-900 dark:text-gray-100">Providers</h1>
          <p className="text-sm text-gray-500 dark:text-gray-400 mt-0.5">{providers?.length ?? 0} configured</p>
        </div>
        <div className="flex items-center gap-2 shrink-0">
          {hasAnySubscriptionProvider && (
            <Button
              onClick={() => refreshBillingMutation.mutate()}
              loading={refreshBillingMutation.isPending}
              size="sm"
              variant="outline"
              title="Scrape fresh subscription usage for every claude-oauth + ChatGPT-oauth-plan + cursor-oauth account in parallel and re-evaluate rotation rules. Use after a vendor resets counters early, after re-auth, or right after a tier upgrade to confirm propagation."
            >
              <RefreshCw className="h-4 w-4 mr-1.5" />Refresh Usage Stats
            </Button>
          )}
          <Button onClick={openCreate} size="sm"><Plus className="h-4 w-4 mr-1.5" />Add Provider</Button>
        </div>
      </div>

      <AttentionPanel providers={providers} />

      <div className="flex items-center gap-3 flex-wrap">
        <div className="relative max-w-sm flex-1 min-w-[14rem]">
          <Search className="absolute left-3 top-1/2 -translate-y-1/2 h-4 w-4 text-gray-400" />
          <input
            value={search}
            onChange={e => setSearch(e.target.value)}
            placeholder="Filter providers…"
            className="w-full pl-9 pr-3 py-2 text-sm bg-white dark:bg-gray-800 text-gray-900 dark:text-gray-100 placeholder:text-gray-400 dark:placeholder:text-gray-500 dark:text-gray-400 border border-gray-200 dark:border-gray-700 rounded-lg focus:outline-none focus:ring-2 focus:ring-indigo-500"
          />
        </div>
        <label className="text-xs text-gray-500 dark:text-gray-400 flex items-center gap-2 shrink-0">
          Sort by
          <select
            value={sortBy}
            onChange={e => setSortBy(e.target.value as typeof sortBy)}
            aria-label="Sort providers by"
            className="text-sm bg-white dark:bg-gray-800 border border-gray-200 dark:border-gray-700 rounded-md px-2 py-1.5 focus:outline-none focus:ring-2 focus:ring-indigo-500"
          >
            <option value="priority">Priority</option>
            <option value="name">Name</option>
            <option value="requests">Requests (24h)</option>
            <option value="success_rate">Success rate (24h)</option>
            <option value="avg_latency_ms">Avg latency (24h)</option>
            <option value="total_cost_usd">Cost (24h)</option>
          </select>
        </label>
      </div>

      {isLoading ? (
        <div className="flex justify-center py-16"><Spinner /></div>
      ) : filtered.length === 0 ? (
        <Card><CardContent><p className="text-center text-gray-500 dark:text-gray-400 py-10">No providers found</p></CardContent></Card>
      ) : (
        <div className="space-y-3">
          {filtered.map(p => {
            const cb = health?.circuitBreakers?.[p.id]
            const test = testResults[p.id]
            const open = expanded === p.id
            return (
              <Card key={p.id}>
                <div
                  className="flex items-center gap-3 px-5 py-4 cursor-pointer"
                  onClick={() => setExpanded(open ? null : p.id)}
                >
                  <div className={clsx('h-2.5 w-2.5 rounded-full shrink-0', p.enabled ? 'bg-green-500' : 'bg-gray-400')} />
                  <div className="flex-1 min-w-0">
                    <p className="font-medium text-gray-900 dark:text-gray-100 flex items-center gap-2 flex-wrap">
                      <span>{p.name}</span>
                      {/* v3.7.6 — effective-preference indicators for
                          claude-oauth providers. ``auto_skip_until`` in
                          the future = router is currently bypassing this
                          provider (red badge). Among claude-oauth
                          providers, the lowest-utilization one (per
                          latest snapshot) is the router's current first
                          choice — green "preferred" badge. */}
                      {/* v3.7.28 (#252 phase 2) — manual override badge.
                          When set, AI supervisor (Phase 4) will not
                          touch this provider; operator's explicit
                          Disable click is sticky. */}
                      {p.manual_override_active && (
                        <span
                          className="inline-flex items-center rounded-full bg-amber-100 dark:bg-amber-950 text-amber-800 dark:text-amber-200 px-2 py-0.5 text-xs font-normal"
                          title={
                            p.manual_override_reason
                              ? `Manual override — ${p.manual_override_reason}`
                              : 'Manual override — AI supervisor will not manage this provider until released via the banner.'
                          }
                        >
                          🔒 manual override
                        </span>
                      )}
                      {p.auto_skip_until && new Date(p.auto_skip_until).getTime() > Date.now() && (
                        <span
                          className="inline-flex items-center rounded-full bg-red-100 dark:bg-red-950 text-red-800 dark:text-red-200 px-2 py-0.5 text-xs font-normal"
                          title={p.auto_skip_reason ?? 'Auto-skipped by external rotation rules'}
                        >
                          🚦 auto-skipped
                        </span>
                      )}
                      {((p.provider_type === 'claude-oauth' && claudeOauthPreferred === p.id) ||
                        (p.provider_type === 'cursor-oauth' && cursorOauthPreferred === p.id)) && (
                        <span
                          className="inline-flex items-center rounded-full bg-emerald-100 dark:bg-emerald-950 text-emerald-800 dark:text-emerald-200 px-2 py-0.5 text-xs font-normal"
                          title={`Auto-computed from the ${p.provider_type === 'claude-oauth' ? 'Anthropic Console' : 'Cursor dashboard'} usage scrape: this ${p.provider_type} provider has the lowest current utilization among your enabled ${p.provider_type} accounts, so the router picks it first today. Not related to the operator-set Priority Score below — that's a separate, manually-configured field.`}
                        >
                          🥇 router&apos;s pick today
                        </span>
                      )}
                      {/* v5.4.4 — OAuth token expiry badge. Renders
                          whenever the provider carries an oauth_expires_at
                          stamp (cursor-oauth, claude-oauth, codex-oauth,
                          any future OAuth provider type).
                          v5.7.22 — distinguish "auto-rotating healthy"
                          from "needs operator action": if the provider
                          has a refresh token AND no auth_failed state,
                          short-lived tokens are routine (Anthropic
                          claude-oauth issues ~7-8h tokens that the
                          v5.7.21 sweep rotates every hour). Show
                          green "🔄 auto-rotating (Nh)" instead of the
                          alarmist red "expires in 0d". Without a
                          refresh token (or with auth_failed set), the
                          old amber/red urgency colors apply.
                          Threshold matches the backend watcher's
                          OAUTH_EXPIRY_WARN_DAYS_DEFAULT. */}
                      {p.oauth_expires_at && (() => {
                        const daysLeft = (Number(p.oauth_expires_at) - Date.now() / 1000) / 86400
                        if (daysLeft > 15) return null
                        const expDate = new Date(Number(p.oauth_expires_at) * 1000)
                        // v5.7.22 — auto-rotating green path. Triggers when:
                        //   - a refresh token exists (backend will use it), AND
                        //   - no auth_failed flag (last refresh didn't 401)
                        // Shows hours-remaining for sub-day tokens; "auto"
                        // for multi-day tokens with refresh. Either way the
                        // operator can see at a glance that no manual
                        // re-auth is needed.
                        const autoRotating = p.has_oauth_refresh_token && !p.auth_failed
                        if (autoRotating) {
                          const hours = Math.max(0, Math.round(daysLeft * 24))
                          const remaining = daysLeft < 1
                            ? `${hours}h left, auto-rotating`
                            : `auto-rotating · ${Math.round(daysLeft)}d`
                          return (
                            <span
                              className="inline-flex items-center rounded-full bg-emerald-100 dark:bg-emerald-950 text-emerald-800 dark:text-emerald-200 px-2 py-0.5 text-xs font-normal"
                              title={`OAuth refresh-token present; the proactive sweep refreshes within 24h of expiry. Next access-token expiry: ${expDate.toISOString()}. Manual re-auth NOT needed.`}
                            >
                              🔄 {remaining}
                            </span>
                          )
                        }
                        // Original "operator action needed" red/amber path
                        // — no refresh token, OR auth_failed is set, OR the
                        // proactive refresh is misconfigured for this type.
                        const tone = daysLeft <= 3
                          ? 'bg-red-100 dark:bg-red-950 text-red-800 dark:text-red-200'
                          : 'bg-amber-100 dark:bg-amber-950 text-amber-800 dark:text-amber-200'
                        const label = daysLeft < 0
                          ? `expired ${Math.abs(Math.round(daysLeft))}d ago`
                          : `expires in ${Math.round(daysLeft)}d`
                        return (
                          <span
                            className={clsx('inline-flex items-center rounded-full px-2 py-0.5 text-xs font-normal', tone)}
                            title={`OAuth token expiry: ${expDate.toISOString()}. Schedule a re-auth via Edit Provider → Re-authorize before the JWT lapses.`}
                          >
                            ⏰ {label}
                          </span>
                        )
                      })()}
                    </p>
                    <p className="text-xs text-gray-500 dark:text-gray-400">{p.provider_type} · {p.default_model ?? 'no default model'} · {ordinal(p.priority)} priority</p>
                    {/* v3.0.6: per-provider 24h metrics inline. Hidden when no
                        traffic to that provider, so configured-but-unused
                        providers stay clean. */}
                    {(() => {
                      const m = metricsByProvider[p.id]
                      if (!m || m.requests === 0) return null
                      const latency = m.avg_latency_ms > 1000
                        ? `${(m.avg_latency_ms / 1000).toFixed(1)}s`
                        : `${Math.round(m.avg_latency_ms)}ms`
                      const cost = m.total_cost_usd === 0
                        ? '$0.00'
                        : m.total_cost_usd < 0.01
                          ? `$${m.total_cost_usd.toFixed(5)}`
                          : `$${m.total_cost_usd.toFixed(3)}`
                      const successColor = m.success_rate >= 95
                        ? 'text-green-600 dark:text-green-400'
                        : m.success_rate >= 80
                          ? 'text-amber-500'
                          : 'text-red-500'
                      return (
                        <p className="text-xs text-gray-500 dark:text-gray-400 mt-1 font-mono">
                          24h: {m.requests.toLocaleString()} req
                          <span className="mx-1.5">·</span>
                          <span className={successColor}>{m.success_rate.toFixed(1)}%</span>
                          <span className="mx-1.5">·</span>
                          {latency}
                          <span className="mx-1.5">·</span>
                          {m.total_tokens.toLocaleString()} tok
                          <span className="mx-1.5">·</span>
                          {cost}
                        </p>
                      )
                    })()}
                    {/* v3.0.39: rolling-window request volume + success-rate
                        snapshot per operator ask. Compact — 4 windows in
                        one row, only renders when there's traffic. */}
                    {(() => {
                      const w = rollingByProvider[p.id]
                      if (!w) return null
                      const fmt = (label: string, win: { requests: number; success_pct: number | null }) => {
                        if (!win.requests) return null
                        const pctColor = win.success_pct == null
                          ? 'text-gray-400'
                          : win.success_pct >= 95 ? 'text-green-600 dark:text-green-400'
                          : win.success_pct >= 80 ? 'text-amber-500'
                          : 'text-red-500'
                        return (
                          <span key={label}>
                            <span className="text-gray-400 mr-0.5">{label}:</span>
                            {win.requests.toLocaleString()}
                            {win.success_pct != null && (
                              <>
                                <span className="text-gray-400">/</span>
                                <span className={pctColor}>{win.success_pct.toFixed(0)}%</span>
                              </>
                            )}
                          </span>
                        )
                      }
                      const cells = [
                        fmt('1h',  w['1h']),
                        fmt('24h', w['24h']),
                        fmt('7d',  w['7d']),
                        fmt('30d', w['30d']),
                      ].filter(Boolean)
                      if (!cells.length) return null
                      return (
                        <p className="text-[11px] text-gray-500 dark:text-gray-400 mt-1 font-mono flex flex-wrap gap-x-3">
                          {cells}
                        </p>
                      )
                    })()}
                    {/* v3.0.64: per-provider usage % indicator. Only shown
                        when usage tracking is enabled on this provider AND
                        a session_pct or weekly_pct has been computed. */}
                    {(() => {
                      const ext = p as unknown as {
                        usage_tracking_enabled?: boolean
                        usage_session_pct?: number | null
                        usage_weekly_pct?: number | null
                        usage_session_tokens?: number | null
                        usage_weekly_tokens?: number | null
                      }
                      if (!ext.usage_tracking_enabled) return null
                      const sPct = ext.usage_session_pct
                      const wPct = ext.usage_weekly_pct
                      const colorFor = (v: number | null | undefined) =>
                        v == null ? 'text-gray-400'
                          : v >= 90 ? 'text-red-500'
                          : v >= 70 ? 'text-amber-500'
                          : v >= 40 ? 'text-yellow-500 dark:text-yellow-400'
                          : 'text-emerald-600 dark:text-emerald-400'
                      return (
                        <p className="text-[11px] text-gray-500 dark:text-gray-400 mt-1 font-mono flex flex-wrap gap-x-3">
                          <span className="text-gray-400 mr-0.5">usage:</span>
                          <span>session{' '}
                            <span className={colorFor(sPct)}>
                              {sPct != null ? `${sPct.toFixed(1)}%` : (ext.usage_session_tokens != null ? `${(ext.usage_session_tokens/1000).toFixed(0)}k tok` : '—')}
                            </span>
                          </span>
                          <span>weekly{' '}
                            <span className={colorFor(wPct)}>
                              {wPct != null ? `${wPct.toFixed(1)}%` : (ext.usage_weekly_tokens != null ? `${(ext.usage_weekly_tokens/1000).toFixed(0)}k tok` : '—')}
                            </span>
                          </span>
                        </p>
                      )
                    })()}
                  </div>
                  <div className="flex items-center gap-2 shrink-0">
                    {/* v2.7.8 BUG-002: needs re-auth (admin must re-key).
                        Click expands the panel where the "Mark Re-Authed"
                        button + last-error detail live. */}
                    {p.auth_failed && (
                      <span title={p.auth_failed.last_error || 'auth failure'}>
                        <Badge
                          variant="danger"
                          onClick={(e) => { e.stopPropagation(); setExpanded(p.id) }}
                          className="cursor-pointer"
                        >
                          Needs re-auth
                        </Badge>
                      </span>
                    )}
                    {/* v2.7.8 BUG-010: priority tie warning */}
                    {p.enabled && priorityTies.has(p.priority) && (
                      <span title={`Multiple enabled providers share ${ordinal(p.priority)} priority; tiebreaker is creation order.`}>
                        <Badge variant="warning">Priority tie</Badge>
                      </span>
                    )}
                    {/*
                      Single status badge, most-specific-wins:
                      1. Last test result (if run this session)
                      2. Circuit-breaker state (live)
                    */}
                    {test ? (
                      <span title="Last test result this session">
                        <Badge variant={test.success ? 'success' : 'danger'}>
                          {test.success ? 'Test OK' : 'Test failed'}
                        </Badge>
                      </span>
                    ) : (
                      health?.circuitBreakers
                        ? <CircuitBreakerBadge state={cb?.state ?? 'closed'} />
                        : <Badge variant="muted">Status unavailable</Badge>
                    )}
                    {open ? <ChevronUp className="h-4 w-4 text-gray-400" /> : <ChevronDown className="h-4 w-4 text-gray-400" />}
                  </div>
                </div>

                {open && (
                  <div className="border-t border-gray-100 dark:border-gray-700 px-5 py-4 space-y-4">
                    {/* v2.8.0: re-auth drill-in panel — only when auth_failed is set */}
                    {p.auth_failed && (
                      <div className="rounded-md border border-red-200 dark:border-red-900/50 bg-red-50/60 dark:bg-red-950/30 p-3">
                        <div className="flex items-start justify-between gap-3">
                          <div className="min-w-0 flex-1">
                            <p className="text-sm font-medium text-red-700 dark:text-red-300">
                              Provider failed authentication — needs re-auth
                            </p>
                            <p className="text-xs text-gray-600 dark:text-gray-400 mt-0.5">
                              Failed since {formatTimeForUser(p.auth_failed.since * 1000, user)}
                              {' · '}
                              {(p.provider_type === 'claude-oauth' || p.provider_type === 'ChatGPT-oauth-plan')
                                ? 'Open Edit and click Generate New Auth URL to re-authorize.'
                                : 'Open Edit and paste a fresh API key.'}
                            </p>
                            <pre className="mt-2 text-[11px] font-mono text-red-700 dark:text-red-400 whitespace-pre-wrap break-all">{p.auth_failed.last_error}</pre>
                          </div>
                          <div className="flex flex-col gap-1.5 shrink-0">
                            <Button
                              size="sm"
                              variant="outline"
                              onClick={() => openEdit(p)}
                            >
                              <Edit2 className="h-3.5 w-3.5 mr-1" />Edit / Re-auth
                            </Button>
                            <Button
                              size="sm"
                              variant="ghost"
                              onClick={() => clearAuthFailMutation.mutate(p.id)}
                              loading={clearAuthFailMutation.isPending}
                              title="Clear the failed flag without changing the key. Useful when admin re-keyed externally."
                            >
                              Mark re-authed
                            </Button>
                          </div>
                        </div>
                      </div>
                    )}
                    <div className="grid grid-cols-2 md:grid-cols-4 gap-4 text-sm">
                      <div><p className="text-xs text-gray-400 mb-1">Base URL</p><p className="truncate text-gray-700 dark:text-gray-300">{p.base_url || '—'}</p></div>
                      <div><p className="text-xs text-gray-400 mb-1">Timeout</p><p className="text-gray-700 dark:text-gray-300">{p.timeout_sec}s</p></div>
                      <div>
                        <p className="text-xs text-gray-400 mb-1">Hold-down</p>
                        <p className="text-gray-700 dark:text-gray-300">
                          {breakerSetting(p.hold_down_sec, defaults?.holdDownSec, 's')}
                        </p>
                        <BreakerDelay breaker={cb} />
                      </div>
                      <div>
                        <p className="text-xs text-gray-400 mb-1">Failure threshold</p>
                        <p className="text-gray-700 dark:text-gray-300">
                          {breakerSetting(p.failure_threshold, defaults?.failureThreshold)}
                        </p>
                      </div>
                    </div>
                    {!test?.success && test?.error && <p className="text-xs text-red-400 bg-red-900/10 rounded p-2">{test.error}</p>}
                    <ProviderModels providerId={p.id} />
                    <div className="flex gap-2 flex-wrap">
                      <Button size="sm" variant="outline" onClick={() => handleTest(p.id)} loading={testingId === p.id}>
                        <Play className="h-3.5 w-3.5 mr-1" />Test
                      </Button>
                      <Button size="sm" variant="outline" onClick={() => scanMutation.mutate(p.id)} loading={scanMutation.isPending}>
                        <RefreshCw className="h-3.5 w-3.5 mr-1" />Scan Models
                      </Button>
                      {/* v5.3.5 — per-provider usage scrape button in the
                          expanded card, so the operator doesn't have to
                          open the Edit modal just to refresh one account's
                          subscription stats. Only rendered for provider
                          types with a billing scrape endpoint configured
                          (claude-oauth / ChatGPT-oauth-plan / cursor-oauth). */}
                      {(p.provider_type === 'claude-oauth'
                        || p.provider_type === 'ChatGPT-oauth-plan'
                        || p.provider_type === 'cursor-oauth') && (
                        <Button
                          size="sm"
                          variant="outline"
                          onClick={() => refreshOneUsageMutation.mutate(p)}
                          loading={refreshOneUsageMutation.isPending && refreshOneUsageMutation.variables?.id === p.id}
                          title={`Scrape this account's subscription usage from ${p.provider_type === 'claude-oauth' ? 'Anthropic Console' : p.provider_type === 'ChatGPT-oauth-plan' ? 'ChatGPT' : 'Cursor dashboard'} immediately and re-evaluate rotation rules.`}
                        >
                          <RefreshCw className="h-3.5 w-3.5 mr-1" />Refresh Usage
                        </Button>
                      )}
                      <Button size="sm" variant="outline" onClick={() => toggleMutation.mutate(p.id)} loading={toggleMutation.isPending}>
                        {p.enabled ? <ToggleRight className="h-3.5 w-3.5 mr-1" /> : <ToggleLeft className="h-3.5 w-3.5 mr-1" />}
                        {p.enabled ? 'Disable' : 'Enable'}
                      </Button>
                      <Button size="sm" variant="outline" onClick={() => openEdit(p)}>
                        <Edit2 className="h-3.5 w-3.5 mr-1" />Edit
                      </Button>
                      <Button size="sm" variant="outline" onClick={() => openDuplicate(p)}>
                        <Copy className="h-3.5 w-3.5 mr-1" />Duplicate
                      </Button>
                      <Button size="sm" variant="outline" onClick={() => navigate(`/activity?provider=${p.id}`)}>
                        <FileText className="h-3.5 w-3.5 mr-1" />Logs
                      </Button>
                      <Button size="sm" variant="danger" onClick={() => setDeleteId(p.id)}>
                        <Trash2 className="h-3.5 w-3.5 mr-1" />Delete
                      </Button>
                    </div>
                  </div>
                )}
              </Card>
            )
          })}
        </div>
      )}

      {/* Create/Edit Modal */}
      <Modal open={showModal} onClose={closeModal} size="lg">
        <ModalHeader onClose={closeModal}>{editing ? 'Edit Provider' : 'Add Provider'}</ModalHeader>
        <ModalBody>
          {duplicateOf && !editing && (
            <div className="mb-3 rounded border border-border bg-muted/40 p-2 text-xs text-muted-foreground">
              Duplicating &quot;{duplicateOf}&quot;. Credentials are not copied; nothing is saved until you press Create.
              {OAUTH_PROVIDER_TYPES.includes(form.provider_type) && (
                <> This copy needs its own sign-in (OAuth / session) after it is created.</>
              )}
            </div>
          )}
          <ProviderForm
            defaults={defaults}
            form={form}
            onChange={setForm}
            editing={!!editing}
            provider={editing ?? undefined}
            onProviderUpdated={() => qc.invalidateQueries({ queryKey: ['providers'] })}
          />
        </ModalBody>
        <ModalFooter>
          <Button variant="ghost" onClick={closeModal}>Cancel</Button>
          <Button onClick={() => saveMutation.mutate(form)} loading={saveMutation.isPending}>
            {editing ? 'Save Changes' : 'Create Provider'}
          </Button>
        </ModalFooter>
      </Modal>

      <ConfirmDialog
        open={!!deleteId}
        title="Delete Provider"
        message="This will permanently remove the provider and all its data. Are you sure?"
        confirmLabel="Delete"
        variant="danger"
        onConfirm={() => { deleteMutation.mutate(deleteId!); setDeleteId(null) }}
        onCancel={() => setDeleteId(null)}
      />
    </div>
  )
}
