import { useEffect, useRef, useState } from 'react'
import { providersApi } from '@/api'
import { Input } from '@/components/ui/Input'
import { Button } from '@/components/ui/Button'
import type { ProviderFormState } from './ProviderForm'

interface Props {
  form: ProviderFormState
  set: (patch: Partial<ProviderFormState>) => void
  editing: boolean
}

type Mode = 'bridge' | 'manual'

interface BridgeStatus {
  logged_in: boolean
  cookie_count: number
  cookies_present: Record<string, boolean>
  last_refresh_at: number
  last_refresh_status: string
  url: string | null
  current_conversation_id?: string | null
}

// Default bridge URL when llm-proxy2 + bridge live in the same docker-compose
// network. Operator can override for split-host setups.
const DEFAULT_BRIDGE_URL = 'http://llm-proxy2-grok-bridge:8443'
const DEFAULT_BRIDGE_PUBLIC = '/grok-bridge'
// v5.22.12 — must NOT ship a working shared secret. This literal was the
// token actually enforced by the bridge, published on a public repo, and
// verified on 2026-08-12 to authenticate against the internet-facing
// /grok-bridge/api/chat endpoint. The operator pastes the real token into
// the provider form instead; blank means 'not configured'.
const DEFAULT_BRIDGE_TOKEN = ''

export function GrokWebProviderFields({ form, set, editing }: Props) {
  // Determine initial mode from existing extra_config: if bridge_url is
  // set, we're in bridge mode; otherwise default to bridge for new
  // providers (the easier path) or manual for existing legacy ones.
  const initialMode: Mode = (() => {
    if (form.extra_config?.bridge_url) return 'bridge'
    if (editing && form.extra_config?.cookie_header) return 'manual'
    return 'bridge'
  })()
  const [mode, setMode] = useState<Mode>(initialMode)
  const [status, setStatus] = useState<BridgeStatus | null>(null)
  const [statusErr, setStatusErr] = useState<string | null>(null)
  const [creatingConv, setCreatingConv] = useState(false)
  const [createConvErr, setCreateConvErr] = useState<string | null>(null)

  // Auto-populate bridge_url + bridge_token on initial mount when in bridge
  // mode. Without this, a new provider with bridge mode pre-selected (the
  // default) would submit with empty bridge_url and the backend would
  // reject it as "missing extra_config fields". Only fills if the operator
  // hasn't already typed a value.
  useEffect(() => {
    if (mode !== 'bridge') return
    const cur = form.extra_config || {}
    const next = { ...cur }
    let changed = false
    if (!cur.bridge_url) {
      next.bridge_url = DEFAULT_BRIDGE_URL
      changed = true
    }
    if (!cur.bridge_token) {
      next.bridge_token = DEFAULT_BRIDGE_TOKEN
      changed = true
    }
    if (changed) set({ extra_config: next })
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mode])

  // v5.22.68 — on a signed-out -> signed-in transition, tell the backend to
  // reset the breaker on every node and clear the keepalive gate.
  const wasSignedOut = useRef(false)
  useEffect(() => {
    if (!status) return
    if (!status.logged_in) { wasSignedOut.current = true; return }
    if (wasSignedOut.current) {
      wasSignedOut.current = false
      providersApi.grokBridgeSignedIn().catch(() => undefined)
    }
  }, [status?.logged_in]) // eslint-disable-line react-hooks/exhaustive-deps

  // Live-poll bridge status when in bridge mode so operator sees login
  // state update immediately after they sign in.
  useEffect(() => {
    if (mode !== 'bridge') return
    let cancelled = false
    const poll = async () => {
      try {
        const r = await fetch(`${DEFAULT_BRIDGE_PUBLIC}/api/status`, {
          redirect: 'manual',
          cache: 'no-store',
          signal: AbortSignal.timeout(4500),
        })
        if (r.status === 404) {
          throw new Error('Bridge controls are unavailable on this gateway. Open Grok settings on the gateway hosting the bridge.')
        }
        if (r.type === 'opaqueredirect' || r.status === 401 || r.status === 403) {
          throw new Error('Sign in to this gateway as an administrator to check the bridge.')
        }
        if (!r.ok) throw new Error(`Bridge status check failed (HTTP ${r.status}).`)
        const j = (await r.json()) as BridgeStatus
        if (typeof j?.logged_in !== 'boolean') throw new Error('Bridge status unavailable.')
        if (!cancelled) {
          setStatus(j)
          setStatusErr(null)
        }
      } catch (e) {
        if (!cancelled) {
          setStatus(null)
          setStatusErr(e instanceof Error && /^(Bridge |Sign in )/.test(e.message)
            ? e.message
            : 'Could not check the local bridge. Retrying automatically.')
        }
      }
    }
    poll()
    const id = window.setInterval(poll, 5000)
    return () => {
      cancelled = true
      window.clearInterval(id)
    }
  }, [mode])

  // When operator switches to bridge mode for a new provider, prefill
  // the URL fields automatically — they shouldn't have to type these.
  function switchToBridge() {
    setMode('bridge')
    if (!form.extra_config?.bridge_url) {
      set({
        extra_config: {
          ...form.extra_config,
          bridge_url: DEFAULT_BRIDGE_URL,
        },
      })
    }
  }

  function switchToManual() {
    setMode('manual')
    // Strip bridge_url so the backend dispatcher knows to use cookie path.
    const next = { ...form.extra_config }
    delete next.bridge_url
    delete next.bridge_token
    set({ extra_config: next })
  }

  return (
    <div className="space-y-3 p-3 bg-purple-50 dark:bg-purple-950/20 border border-purple-200 dark:border-purple-900 rounded">
      <p className="text-xs text-purple-900 dark:text-purple-200 leading-snug">
        <strong>grok.com web subscription</strong> — proxies through your
        existing grok.com browser session. No xAI API key needed.
      </p>

      {/* Mode tabs */}
      <div className="flex gap-1 text-xs border-b border-purple-200 dark:border-purple-900">
        <button
          type="button"
          onClick={switchToBridge}
          className={
            'px-3 py-1.5 -mb-px border-b-2 font-medium focus:outline-none focus-visible:ring-2 focus-visible:ring-purple-500 rounded-sm ' +
            (mode === 'bridge'
              ? 'border-purple-600 text-purple-900 dark:text-purple-100'
              : 'border-transparent text-gray-500 dark:text-gray-400 hover:text-gray-700')
          }
        >
          Bridge (recommended)
        </button>
        <button
          type="button"
          onClick={switchToManual}
          className={
            'px-3 py-1.5 -mb-px border-b-2 font-medium focus:outline-none focus-visible:ring-2 focus-visible:ring-purple-500 rounded-sm ' +
            (mode === 'manual'
              ? 'border-purple-600 text-purple-900 dark:text-purple-100'
              : 'border-transparent text-gray-500 dark:text-gray-400 hover:text-gray-700')
          }
        >
          Manual paste
        </button>
      </div>

      {/* Common: conversation_id */}
      <div>
        <label className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">
          Conversation ID <span className="text-gray-500 dark:text-gray-400">(UUID after <code>grok.com/c/</code>)</span>
        </label>
        <div className="flex gap-2">
          <Input
            value={(form.extra_config?.conversation_id as string) || ''}
            onChange={e =>
              set({
                extra_config: {
                  ...form.extra_config,
                  conversation_id: e.target.value,
                },
              })
            }
            placeholder="e41fca28-3df3-44ae-ad27-1cb65d5fe2a5"
            required={!editing}
          />
          {mode === 'bridge' && status?.current_conversation_id &&
            (form.extra_config?.conversation_id as string) !== status.current_conversation_id && (
            <Button
              type="button"
              variant="secondary"
              onClick={() =>
                set({
                  extra_config: {
                    ...form.extra_config,
                    conversation_id: status.current_conversation_id || '',
                  },
                })
              }
              title={`Bridge is on ${status.current_conversation_id}`}
            >
              Use bridge's
            </Button>
          )}
          {mode === 'bridge' && (
            <Button
              type="button"
              variant="secondary"
              disabled={creatingConv || !status}
              onClick={async () => {
                setCreatingConv(true)
                setCreateConvErr(null)
                // v5.22.64 — creating a conversation drives grok.com in the
                // bridge's browser; signed out, it hangs until nginx 504s and
                // the old message wrongly blamed a dead browser.
                if (status && !status.logged_in) {
                  setCreateConvErr(
                    'The bridge is not signed in to grok.com yet. Click "Connect Grok" ' +
                    'below and sign in, then try Create new again.',
                  )
                  setCreatingConv(false)
                  return
                }
                try {
                  const r = await fetch(`${DEFAULT_BRIDGE_PUBLIC}/api/conversation/new`, {
                    method: 'POST',
                  })
                  // v5.22.8 — do NOT r.json() blindly. When the bridge's
                  // Playwright browser dies it returns a plain-text 500
                  // ("Internal Server Error"), and JSON.parse surfaced that to
                  // the operator as `Unexpected token 'I', "Internal S"... is
                  // not valid JSON` — which says nothing about the real fault.
                  const raw = await r.text()
                  let j: { conversation_id?: string; hint?: string; error?: string } = {}
                  try {
                    j = raw ? JSON.parse(raw) : {}
                  } catch {
                    if (r.status === 504) {
                      throw new Error(
                        'The bridge timed out driving grok.com. This usually means it is not ' +
                        'signed in: click "Connect Grok" and sign in, then retry.',
                      )
                    }
                    throw new Error(
                      `Bridge returned HTTP ${r.status}: ${raw.slice(0, 120) || 'empty response'}. ` +
                      `Check the grok-bridge sidecar (its browser may have died — ` +
                      `"docker restart llm-proxy2-grok-bridge").`,
                    )
                  }
                  if (!r.ok) {
                    throw new Error(j.hint || j.error || `Bridge returned HTTP ${r.status}`)
                  }
                  if (j.conversation_id) {
                    set({
                      extra_config: {
                        ...form.extra_config,
                        conversation_id: j.conversation_id,
                      },
                    })
                  } else {
                    setCreateConvErr(j.hint || j.error || 'No conversation_id returned')
                  }
                } catch (e) {
                  setCreateConvErr((e as Error).message)
                } finally {
                  setCreatingConv(false)
                }
              }}
              title="Have the bridge open a fresh grok.com chat and capture its UUID"
            >
              {creatingConv ? 'Creating…' : 'Create new'}
            </Button>
          )}
        </div>
        {createConvErr && (
          <p className="text-[11px] text-red-600 dark:text-red-400 mt-1">
            Create failed: {createConvErr}
          </p>
        )}
        <p className="text-[11px] text-gray-500 dark:text-gray-400 mt-1">
          Reusing a Grok conversation can share earlier messages across calls. Keep unrelated callers separate.{' '}
          {mode === 'bridge' && statusErr ? (
            <>Local controls are unavailable. The gateway may still send requests to a shared bridge.</>
          ) : mode === 'bridge' && !status?.current_conversation_id ? (
            <>
              Click <strong>Create new</strong> to have the bridge open a
              fresh grok.com chat and auto-fill its UUID. Or paste one
              from your own browser's URL.
            </>
          ) : (
            <>
              Use a dedicated conversation for each workload. Start a new chat
              when the thread becomes too long.
            </>
          )}
        </p>
      </div>

      {mode === 'bridge' ? (
        <>
          <div className="rounded bg-white/60 dark:bg-gray-900/40 p-2.5 border border-purple-200 dark:border-purple-900">
            <div className="flex items-center gap-3 mb-2">
              <div className="text-xs flex-1">
                {statusErr ? (
                  <span className="text-amber-700 dark:text-amber-400">
                    {statusErr}
                  </span>
                ) : status ? (
                  <span>
                    {status.logged_in ? (
                      <span className="text-green-700 dark:text-green-400">
                        ✓ Signed in to grok.com
                      </span>
                    ) : (
                      <span className="text-amber-700 dark:text-amber-400">
                        ⚠ Not signed in yet
                      </span>
                    )}
                    <span className="text-gray-500 dark:text-gray-400 ml-2">
                      · {status.cookie_count} cookies · last refresh{' '}
                      {status.last_refresh_at
                        ? new Date(status.last_refresh_at * 1000).toLocaleTimeString()
                        : 'never'}
                    </span>
                  </span>
                ) : (
                  <span className="text-gray-500 dark:text-gray-400">Checking bridge…</span>
                )}
              </div>
              <Button
                type="button"
                variant="primary"
                disabled={Boolean(statusErr)}
                onClick={() => window.open(`${DEFAULT_BRIDGE_PUBLIC}/login`, '_blank', 'noopener,noreferrer')}
              >
                {status?.logged_in ? 'Re-sign in' : 'Connect Grok'}
              </Button>
            </div>
            {!statusErr && (
              <p className="text-[11px] text-gray-500 dark:text-gray-400">
                Open the bridge login tab to sign in to Grok when needed.
              </p>
            )}
          </div>
          <div>
            <label className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">
              Bridge URL <span className="text-gray-500 dark:text-gray-400">(internal docker network)</span>
            </label>
            <Input
              value={(form.extra_config?.bridge_url as string) || ''}
              onChange={e =>
                set({
                  extra_config: { ...form.extra_config, bridge_url: e.target.value },
                })
              }
              placeholder={DEFAULT_BRIDGE_URL}
            />
            <p className="text-[11px] text-gray-500 dark:text-gray-400 mt-1">
              Default works when llm-proxy2 and the bridge run in the same
              docker-compose stack. Override for split-host or custom-port setups.
            </p>
          </div>
          <div>
            <label className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">
              Bridge token <span className="text-gray-500 dark:text-gray-400">(must match BRIDGE_TOKEN env on the bridge container)</span>
            </label>
            <Input
              type="password"
              value={(form.extra_config?.bridge_token as string) || ''}
              onChange={e =>
                set({
                  extra_config: { ...form.extra_config, bridge_token: e.target.value },
                })
              }
              placeholder="paste the bridge token (BRIDGE_TOKEN env on the sidecar)"
            />
          </div>
        </>
      ) : (
        <>
          <p className="text-xs text-purple-900 dark:text-purple-200 leading-snug">
            From a logged-in browser tab on grok.com: DevTools Network → find a{' '}
            <code className="px-1 bg-white/40 rounded">/responses</code> request →
            Copy as cURL → paste below.
          </p>
          <div>
            <label className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">
              Cookie header (raw, from cURL)
            </label>
            <textarea
              value={(form.extra_config?.cookie_header as string) || ''}
              onChange={e =>
                set({
                  extra_config: { ...form.extra_config, cookie_header: e.target.value },
                })
              }
              rows={4}
              placeholder="cf_clearance=…; __cf_bm=…; sso=…; sso-rw=…; x-userid=…"
              className="w-full px-3 py-2 text-xs font-mono bg-white dark:bg-gray-900 text-gray-900 dark:text-gray-100 border border-gray-300 dark:border-gray-700 rounded focus:outline-none focus:ring-2 focus:ring-purple-500"
              required={!editing}
            />
            <p className="text-[11px] text-gray-500 dark:text-gray-400 mt-1">
              <code>cf_clearance</code> rotates every few hours and <code>__cf_bm</code> every 30 min —
              expect to re-paste periodically. (Bridge mode handles this automatically.)
            </p>
          </div>
          <div>
            <label className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">
              x-statsig-id header
            </label>
            <Input
              value={(form.extra_config?.x_statsig_id as string) || ''}
              onChange={e =>
                set({
                  extra_config: { ...form.extra_config, x_statsig_id: e.target.value },
                })
              }
              placeholder="d91JSvHnOYpC8kO+mqgfzEoKkCG…"
              required={!editing}
            />
          </div>
          <div>
            <label className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">
              x-userid header <span className="text-gray-500 dark:text-gray-400">(optional — also pulled from cookies)</span>
            </label>
            <Input
              value={(form.extra_config?.x_userid as string) || ''}
              onChange={e =>
                set({
                  extra_config: { ...form.extra_config, x_userid: e.target.value },
                })
              }
              placeholder="d5f586ee-8593-47a8-ba5f-8ca6f8d383aa"
            />
          </div>
          <div>
            <label className="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">
              user-agent <span className="text-gray-500 dark:text-gray-400">(optional — defaults to Chrome 147)</span>
            </label>
            <Input
              value={(form.extra_config?.user_agent as string) || ''}
              onChange={e =>
                set({
                  extra_config: { ...form.extra_config, user_agent: e.target.value },
                })
              }
              placeholder="Mozilla/5.0 (Windows NT 10.0; Win64; x64) …"
            />
          </div>
        </>
      )}
    </div>
  )
}
