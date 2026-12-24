import { Link } from 'react-router-dom'
import { useAuth } from '@/context/AuthContext'
import { formatTimeForUser } from '@/utils/time'
import { useGatewayHealth } from '@/api/useGatewayHealth'
import { useQuery } from '@tanstack/react-query'
import { Server, Activity, DollarSign, Zap, AlertTriangle, Clock, Gauge } from 'lucide-react'
import { AreaChart, Area, XAxis, YAxis, Tooltip, ResponsiveContainer, CartesianGrid } from 'recharts'
import { monitoringApi, providersApi } from '@/api'
import { StatCard } from '@/components/ui/StatCard'
import { Card, CardHeader, CardTitle, CardContent } from '@/components/ui/Card'
import { Badge } from '@/components/ui/Badge'
import { Spinner } from '@/components/ui/Spinner'
import { ActivityEventRow } from '@/components/activity/ActivityEventRow'
import { CircuitBreakerBadge } from '@/components/providers/CircuitBreakerBadge'
import type { AuthUser, Provider } from '@/types'

function fmtCost(v: number) {
  if (v === 0) return '$0.00'
  if (v < 0.01) return `$${v.toFixed(5)}`
  return `$${v.toFixed(3)}`
}

function fmtLatency(ms: number | null) {
  if (ms === null) return '—'
  return ms > 1000 ? `${(ms / 1000).toFixed(1)}s` : `${Math.round(ms)}ms`
}

export function DashboardPage() {
  const { user } = useAuth()
  return user?.role === 'admin' ? <AdminDashboard user={user} /> : <UserDashboard />
}

function UserDashboard() {
  const { data: health, isLoading } = useGatewayHealth()
  return (
    <div className="p-6 space-y-6 max-w-3xl">
      <h1 className="text-xl font-bold text-gray-900 dark:text-gray-100">Dashboard</h1>
      <Card>
        <CardContent className="space-y-4">
          <div className="flex items-center gap-2 text-sm text-gray-500 dark:text-gray-400">
            <Server aria-hidden="true" className="h-4 w-4" />
            <h2>Gateway health</h2>
          </div>
          <p role="status" className="text-lg font-semibold text-gray-900 dark:text-gray-100">
            {isLoading ? 'Checking health…' : !health ? 'Health unavailable' : (
              <>{health.healthyProviders} of {health.totalProviders} providers healthy</>
            )}
          </p>
          <Link
            to="/compliance"
            className="inline-block text-sm font-medium text-indigo-700 dark:text-indigo-300 underline underline-offset-4"
          >
            My Compliance
          </Link>
        </CardContent>
      </Card>
    </div>
  )
}

function AdminDashboard({ user }: { user: AuthUser }) {
  const { data: health } = useGatewayHealth()
  const { data: metrics } = useQuery({ queryKey: ['metrics', 24], queryFn: () => monitoringApi.metrics(24), refetchInterval: 60_000 })
  const { data: providers } = useQuery({ queryKey: ['providers'], queryFn: providersApi.list, refetchInterval: 30_000 })
  const { data: activity } = useQuery({ queryKey: ['activity'], queryFn: () => monitoringApi.activity({ limit: 20 }), refetchInterval: 10_000 })
  const { data: extStatus, isError: statusError } = useQuery({ queryKey: ['status-pages'], queryFn: monitoringApi.statusPages, refetchInterval: 300_000 })
  const { data: probeState, isError: probeError, isLoading: probesLoading } = useQuery({
    queryKey: ['probe-state', user.username],
    queryFn: monitoringApi.probeState,
    refetchInterval: 30_000,
    retry: false,
    gcTime: 0,
  })

  const totalRequests = metrics?.providers.reduce((s, p) => s + p.requests, 0) ?? 0
  const totalCost = metrics?.providers.reduce((s, p) => s + p.total_cost_usd, 0) ?? 0
  // Older gateways omit the sample count. Zero is a valid count.
  let totalLatency = 0
  let timedRequests = 0
  for (const provider of metrics?.providers ?? []) {
    const samples = provider.latency_samples ?? provider.requests
    timedRequests += samples
    totalLatency += samples * provider.avg_latency_ms
  }
  const avgLatency = timedRequests > 0 ? totalLatency / timedRequests : null
  const openCBs = Object.values(health?.circuitBreakers ?? {}).filter(cb => cb.state === 'open').length

  // v3.5.3 — subscription quota summary. Computes the worst (highest)
  // weekly_pct across providers that have usage tracking enabled. The
  // session window resets every few hours; the weekly window is the
  // load-bearing limit for Anthropic Pro Max / Codex / similar. Three
  // states drive the color + label:
  //   green  : all enabled providers <80% weekly
  //   yellow : at least one in 80-100% (approaching cap, plan rotation)
  //   red    : at least one >100% (over cap — caller is consuming
  //            Anthropic-side quota beyond the operator-configured
  //            limit, or the operator's limit was set too low)
  // Banner only shows on the red path so the dashboard doesn't get
  // noisy. Stat card always shows so the green state is reassuring.
  const quotaProviders = (providers ?? []).filter(p => p.usage_tracking_enabled)
  const quotaWorst = quotaProviders.reduce((worst, p) => {
    const w = p.usage_weekly_pct ?? 0
    const s = p.usage_session_pct ?? 0
    const m = Math.max(w, s)
    return m > worst.pct ? { pct: m, name: p.name, weekly: w, session: s } : worst
  }, { pct: 0, name: '', weekly: 0, session: 0 })
  const quotaOverLimit = quotaProviders.filter(p => (p.usage_weekly_pct ?? 0) > 100 || (p.usage_session_pct ?? 0) > 100)
  const quotaApproaching = quotaProviders.filter(p =>
    !((p.usage_weekly_pct ?? 0) > 100 || (p.usage_session_pct ?? 0) > 100)
    && ((p.usage_weekly_pct ?? 0) >= 80 || (p.usage_session_pct ?? 0) >= 80)
  )
  // v3.9.9 — surface which source the displayed quota came from.
  // The v3.9.8 quota fix prefers ExternalUsageSnapshot (authoritative
  // Anthropic Console / ChatGPT Cloud scrape) over ProviderUsageWindow
  // (proxy-side traffic counter, ~3 OOM lower for shared accounts).
  // After today's fix, operators need to see which source is in play
  // so a stale snapshot or a fallback isn't misread as the new normal.
  const quotaSources = new Set(quotaProviders.map(p => p.usage_data_source).filter(Boolean))
  const quotaSourceLabel =
    quotaSources.size === 0 ? null :
    quotaSources.size > 1 ? 'mixed sources' :
    quotaSources.has('external_scrape') ? 'Anthropic Console' :
    'internal counter'

  // Build chart data from metrics buckets (last 6h from any provider)
  const chartData = buildChartData(metrics?.providers ?? [])


  return (
    <div className="p-6 space-y-6 max-w-7xl">
      <div>
        <h1 className="text-xl font-bold text-gray-900 dark:text-gray-100">Dashboard</h1>
        <p className="text-sm text-gray-500 dark:text-gray-400 mt-0.5">Last 24 hours</p>
      </div>

      {/* v3.5.3 — subscription quota over-limit banner. Only renders
          when at least one provider has crossed 100% on its weekly OR
          session window. Stays out of the way otherwise — the stat
          card below carries the always-visible status. */}
      {quotaOverLimit.length > 0 && (
        <div className="rounded-lg border border-red-300 dark:border-red-800 bg-red-50 dark:bg-red-950/40 px-4 py-3 flex items-start gap-3">
          <AlertTriangle className="h-5 w-5 text-red-600 dark:text-red-400 shrink-0 mt-0.5" />
          <div className="flex-1 text-sm">
            <p className="font-semibold text-red-700 dark:text-red-300">
              {quotaOverLimit.length === 1
                ? `${quotaOverLimit[0].name} is over its subscription quota`
                : `${quotaOverLimit.length} providers are over their subscription quota`}
            </p>
            <p className="text-xs text-red-600 dark:text-red-400 mt-1">
              {quotaOverLimit.map(p => {
                const w = p.usage_weekly_pct ?? 0
                const s = p.usage_session_pct ?? 0
                const which = w > 100 && s > 100
                  ? `weekly ${w.toFixed(0)}% + session ${s.toFixed(0)}%`
                  : w > 100 ? `weekly ${w.toFixed(0)}%` : `session ${s.toFixed(0)}%`
                return `${p.name} (${which})`
              }).join('; ')}.
              {' '}Either the operator's configured limit is below the actual upstream allowance, or the caller is genuinely over budget. Open the provider's settings to raise the limit, or rotate to a peer subscription provider until the window resets.
            </p>
          </div>
        </div>
      )}

      {/* Stat cards */}
      <div className="grid grid-cols-2 lg:grid-cols-3 xl:grid-cols-6 gap-4">
        <StatCard
          label="Providers"
          value={`${health?.healthyProviders ?? '—'}/${health?.totalProviders ?? '—'}`}
          sub="healthy"
          icon={<Server className="h-5 w-5" />}
          variant={openCBs > 0 ? 'warning' : 'success'}
        />
        <StatCard
          label="Requests"
          value={totalRequests.toLocaleString()}
          sub="24h"
          icon={<Zap className="h-5 w-5" />}
        />
        <StatCard
          label="Cost (24h)"
          value={fmtCost(totalCost)}
          sub="USD"
          icon={<DollarSign className="h-5 w-5" />}
        />
        <StatCard
          label="Avg Latency"
          value={fmtLatency(avgLatency)}
          sub="per request"
          icon={<Clock className="h-5 w-5" />}
        />
        <StatCard
          label="Circuit Breakers"
          value={openCBs}
          sub={openCBs === 0 ? 'all closed' : 'open'}
          icon={<AlertTriangle className="h-5 w-5" />}
          variant={openCBs > 0 ? 'danger' : 'default'}
        />
        {/* v3.5.3 — subscription quota at-a-glance. Hides cleanly when
            no provider has usage tracking enabled (renders Activity
            card instead). When tracked, value is the worst weekly_pct
            across enabled providers — that's the load-bearing number
            for Anthropic Pro Max / Codex / similar subscriptions. */}
        {quotaProviders.length > 0 ? (
          <StatCard
            label="Sub Quota"
            value={`${quotaWorst.pct.toFixed(0)}%`}
            sub={
              <>
                {quotaOverLimit.length > 0 ? `${quotaOverLimit.length} over`
                  : quotaApproaching.length > 0 ? `${quotaApproaching.length} approaching`
                  : 'all healthy'}
                {quotaSourceLabel && (
                  <span className="block text-[10px] text-gray-400 dark:text-gray-400 mt-0.5">
                    {quotaSourceLabel}
                  </span>
                )}
              </>
            }
            icon={<Gauge className="h-5 w-5" />}
            variant={
              quotaOverLimit.length > 0 ? 'danger'
              : quotaApproaching.length > 0 ? 'warning'
              : 'success'
            }
          />
        ) : (
          <StatCard
            label="Activity"
            value={activity?.length ?? 0}
            sub="recent events"
            icon={<Activity className="h-5 w-5" />}
          />
        )}
      </div>

      <div className="grid grid-cols-1 xl:grid-cols-3 gap-6">
        {/* Provider status strip */}
        <Card className="xl:col-span-2">
          <CardHeader>
            <CardTitle>Provider Status</CardTitle>
          </CardHeader>
          <CardContent className="p-0">
            {!providers ? (
              <div className="flex items-center justify-center py-12"><Spinner /></div>
            ) : providers.length === 0 ? (
              <p className="text-sm text-gray-500 dark:text-gray-400 text-center py-8">No providers configured</p>
            ) : (
              <div className="divide-y divide-gray-100 dark:divide-gray-700">
                {providers.map(p => (
                  <ProviderStatusRow
                    key={p.id}
                    provider={p}
                    cb={health?.circuitBreakers?.[p.id]}
                    summary={metrics?.providers.find(m => m.provider_id === p.id)}
                  />
                ))}
              </div>
            )}
          </CardContent>
        </Card>

        {/* Right column — external status + probe state stacked */}
        <div className="space-y-6">
          <Card>
            <CardHeader><CardTitle>External Status</CardTitle></CardHeader>
            <CardContent className="space-y-3">
              {(['anthropic', 'openai', 'google'] as const).map(key => {
                const s = extStatus?.[key]
                const unavailable = statusError || s?.available === false
                return (
                  <div key={key} className="flex items-center justify-between">
                    <span className="text-sm font-medium text-gray-700 dark:text-gray-300 capitalize">{key}</span>
                    <Badge variant={!s || unavailable ? 'muted' : s.degraded ? 'danger' : 'success'}>
                      {unavailable ? 'Unavailable' : !s ? 'Checking…' : s.degraded ? 'Degraded' : 'Operational'}
                    </Badge>
                  </div>
                )
              })}
            </CardContent>
          </Card>

          <Card>
            <CardHeader><CardTitle>Probe Back-off</CardTitle></CardHeader>
            <CardContent>
              {probesLoading ? (
                <p>Checking probes…</p>
              ) : probeError || !probeState?.providers_in_backoff ? (
                <p role="alert">Probe status unavailable.</p>
              ) : Object.keys(probeState.providers_in_backoff).length === 0 ? (
                <Badge variant="muted">No active backoff</Badge>
              ) : (
                <div className="space-y-3">
                  {Object.entries(probeState.providers_in_backoff).map(([pid, state]) => {
                    const name = providers?.find(p => p.id === pid)?.name ?? 'Provider'
                    const seconds = Math.ceil(state.backoff_remaining_sec)
                    return (
                      <div key={pid} className="text-sm">
                        <p className="font-medium break-words">{name}</p>
                        <p className="text-xs text-gray-500 dark:text-gray-400">
                          {state.usage_resets_at ? (
                            <>
                              Estimated reset{' '}
                              <time dateTime={new Date(state.usage_resets_at * 1000).toISOString()}>
                                {formatTimeForUser(state.usage_resets_at, user)}
                              </time>
                              <br />
                              Next automatic check in {Math.floor(seconds / 60)}m {seconds % 60}s
                            </>
                          ) : (
                            <>{state.consecutive_rate_limits}× 429 · {Math.floor(seconds / 60)}m {seconds % 60}s left</>
                          )}
                        </p>
                      </div>
                    )
                  })}
                  <p className="text-xs text-gray-500 dark:text-gray-400">
                    Check times are estimates for this gateway. Requests follow normal routing rules.
                  </p>
                </div>
              )}
            </CardContent>
          </Card>
        </div>
      </div>

      {/* v3.7.22 (#255) — Routing balance tile for claude-oauth providers.
          Renders when at least 2 claude-oauth providers are configured (the
          one-provider case has no balance to display). Visualizes the BUG-020
          fix: with the utilization-bucket filter in place, traffic should
          consistently lean toward the lower-utilization provider.

          Shows per-provider:
            - share of claude-oauth requests over the last 24h
            - current weekly utilization (from the Anthropic billing scrape
              when available, else the proxy-side estimate)
          Hidden when no claude-oauth providers exist (e.g. dev/test stacks). */}
      {(() => {
        const oauthProviders = (providers ?? []).filter(p => p.provider_type === 'claude-oauth' && p.enabled)
        if (oauthProviders.length < 2) return null
        const oauthMetrics = oauthProviders.map(p => {
          const m = metrics?.providers.find(mp => mp.provider_id === p.id)
          return {
            id: p.id,
            name: p.name,
            requests: m?.requests ?? 0,
            utilization: p.usage_weekly_pct ?? null,
            skipped: !!p.auto_skip_until,
          }
        })
        const totalReqs = oauthMetrics.reduce((s, x) => s + x.requests, 0)
        // Sort by share desc so the dominant winner reads first.
        oauthMetrics.sort((a, b) => b.requests - a.requests)
        const utilColor = (u: number | null) =>
          u === null ? 'bg-gray-400'
          : u >= 95 ? 'bg-red-500'
          : u >= 80 ? 'bg-amber-500'
          : u >= 50 ? 'bg-blue-500'
          : 'bg-emerald-500'
        return (
          <Card>
            <CardHeader className="flex flex-row items-center justify-between">
              <CardTitle>Routing Balance — claude-oauth</CardTitle>
              <span className="text-[11px] text-gray-400 dark:text-gray-400">
                24h share · weekly utilization
              </span>
            </CardHeader>
            <CardContent>
              <div className="space-y-3">
                {oauthMetrics.map(o => {
                  const share = totalReqs > 0 ? (o.requests / totalReqs) * 100 : 0
                  return (
                    <div key={o.id} className="space-y-1">
                      <div className="flex items-center justify-between text-sm">
                        <span className="font-medium text-gray-800 dark:text-gray-200 truncate">
                          {o.name}
                          {o.skipped && (
                            <span className="ml-2 text-[10px] uppercase tracking-wide text-amber-600 dark:text-amber-400">
                              auto-skip
                            </span>
                          )}
                        </span>
                        <span className="text-xs text-gray-500 dark:text-gray-400 font-mono tabular-nums shrink-0">
                          {o.requests.toLocaleString()} req · {share.toFixed(1)}%
                          {o.utilization !== null && (
                            <>
                              {' · '}
                              <span className={
                                o.utilization >= 95 ? 'text-red-500'
                                : o.utilization >= 80 ? 'text-amber-500'
                                : 'text-gray-500 dark:text-gray-400'
                              }>
                                util {o.utilization.toFixed(0)}%
                              </span>
                            </>
                          )}
                        </span>
                      </div>
                      {/* Share bar (indigo) — stacked above a thinner util bar */}
                      <div className="h-1.5 w-full rounded-full bg-gray-100 dark:bg-gray-800 overflow-hidden">
                        <div
                          className="h-full bg-indigo-500 transition-all"
                          style={{ width: `${share}%` }}
                        />
                      </div>
                      {o.utilization !== null && (
                        <div className="h-1 w-full rounded-full bg-gray-100 dark:bg-gray-800 overflow-hidden">
                          <div
                            className={`h-full transition-all ${utilColor(o.utilization)}`}
                            style={{ width: `${Math.min(100, o.utilization)}%` }}
                          />
                        </div>
                      )}
                    </div>
                  )
                })}
              </div>
              {totalReqs === 0 ? (
                <p className="text-xs text-gray-400 dark:text-gray-400 mt-3">
                  No claude-oauth requests in the last 24h.
                </p>
              ) : (
                <p className="text-[11px] text-gray-400 dark:text-gray-400 mt-3 leading-snug">
                  Router prefers the lower-utilization provider (v3.7.20 bucket
                  filter). Heavily lopsided 24h share is expected when one
                  account is near its weekly cap and the other is fresh.
                </p>
              )}
            </CardContent>
          </Card>
        )
      })()}

      {/* Chart */}
      {chartData.length > 0 && (
        <Card>
          <CardHeader><CardTitle>Request Volume — 24h</CardTitle></CardHeader>
          <CardContent>
            <ResponsiveContainer width="100%" height={200}>
              <AreaChart data={chartData}>
                <defs>
                  <linearGradient id="reqGrad" x1="0" y1="0" x2="0" y2="1">
                    <stop offset="5%" stopColor="#6366f1" stopOpacity={0.3} />
                    <stop offset="95%" stopColor="#6366f1" stopOpacity={0} />
                  </linearGradient>
                </defs>
                <CartesianGrid strokeDasharray="3 3" stroke="#374151" opacity={0.4} />
                <XAxis dataKey="time" tick={{ fontSize: 11, fill: '#9ca3af' }} />
                <YAxis tick={{ fontSize: 11, fill: '#9ca3af' }} />
                <Tooltip
                  contentStyle={{ background: '#1f2937', border: '1px solid #374151', borderRadius: 8, fontSize: 12 }}
                  labelStyle={{ color: '#e5e7eb' }}
                />
                <Area type="monotone" dataKey="requests" stroke="#6366f1" fill="url(#reqGrad)" strokeWidth={2} dot={false} />
              </AreaChart>
            </ResponsiveContainer>
          </CardContent>
        </Card>
      )}

      {/* Recent activity */}
      <Card>
        <CardHeader className="flex flex-row items-center justify-between">
          <CardTitle>Recent Activity</CardTitle>
          <a href="/activity" className="text-xs text-indigo-500 hover:underline">View all →</a>
        </CardHeader>
        <CardContent className="p-0">
          {!activity ? (
            <div className="flex items-center justify-center py-8"><Spinner /></div>
          ) : activity.length === 0 ? (
            <p className="text-sm text-gray-500 dark:text-gray-400 text-center py-8">No recent activity</p>
          ) : (
            <div className="divide-y divide-gray-100 dark:divide-gray-700">
              {activity.slice(0, 10).map(e => <ActivityEventRow key={e.id} event={e} compact />)}
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  )
}

function ProviderStatusRow({ provider, cb, summary }: {
  provider: Provider
  cb?: { state: string; hold_down_remaining: number }
  summary?: { requests: number; success_rate: number; avg_latency_ms: number; total_cost_usd: number }
}) {
  return (
    <div className="flex items-center gap-3 px-4 py-3">
      <div className={`h-2 w-2 rounded-full shrink-0 ${provider.enabled ? 'bg-green-500' : 'bg-gray-400'}`} />
      <div className="flex-1 min-w-0">
        <p className="text-sm font-medium text-gray-900 dark:text-gray-100 truncate flex items-center gap-1.5">
          <span className="truncate">{provider.name}</span>
          {/* v3.7.29 (#252 phase 2) — manual-override 🔒 badge mirrors the
              ProvidersPage badge so operators see the lock state at a
              glance from the dashboard too. */}
          {provider.manual_override_active && (
            <span
              className="shrink-0 text-amber-600 dark:text-amber-400"
              title="Manual override — AI supervisor will not manage this provider"
            >
              🔒
            </span>
          )}
        </p>
        <p className="text-xs text-gray-500 dark:text-gray-400 truncate">{provider.provider_type} · {provider.default_model ?? 'no model set'}</p>
      </div>
      <div className="flex items-center gap-2 shrink-0">
        {summary && (
          <>
            <span className="text-xs text-gray-500 dark:text-gray-400 hidden sm:block">{summary.requests.toLocaleString()} req</span>
            <span className="text-xs text-gray-500 dark:text-gray-400 hidden md:block">{summary.success_rate}%</span>
          </>
        )}
        <CircuitBreakerBadge state={(cb?.state as 'closed' | 'open' | 'half-open') ?? 'closed'} />
      </div>
    </div>
  )
}

function buildChartData(providerSummaries: { provider_id: string; requests: number }[]) {
  // Since we only have aggregated data from the summary endpoint, generate a placeholder
  // The actual per-bucket data comes from /api/monitoring/metrics/:id
  if (providerSummaries.length === 0) return []
  return [] // Will be populated when we implement per-bucket chart data
}
