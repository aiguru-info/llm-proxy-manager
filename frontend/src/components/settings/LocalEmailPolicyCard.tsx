import { useEffect, useRef, useState, type FormEvent } from 'react'
import { useInfiniteQuery, useQuery, useQueryClient } from '@tanstack/react-query'
import { api, PrivateRequestError } from '@/api/client'
import { Button } from '@/components/ui/Button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/Card'
import { Input } from '@/components/ui/Input'
import { Switch } from '@/components/ui/Switch'
import { useAuth } from '@/context/AuthContext'
import { formatTimeForUser } from '@/utils/time'

const path = '/api/auth/local-email-policy'
const policyKey = ['local-email-policy']
const delivery = {
  standalone: 'This gateway runs independently.',
  unverified: 'Delivery is unverified. Other gateways may still use the previous rule.',
  confirmed: 'All peers confirmed this rule.',
}

interface Policy {
  required: boolean
  revision: string | null
  delivery: keyof typeof delivery
  recovery_warning?: boolean
}

// Keep only the fields used by this card. A malformed reply must never
// appear to be an optional rule or a successful confirmation.
function readPolicy({ required, revision, delivery: status, recovery_warning = false }: Policy): Policy {
  if (
    typeof required !== 'boolean' ||
    (revision === null ? required : typeof revision !== 'string' || !revision) ||
    typeof recovery_warning !== 'boolean' ||
    typeof status !== 'string' || !Object.hasOwn(delivery, status)
  ) {
    throw new Error('Policy unavailable')
  }
  return { required, revision, delivery: status, recovery_warning }
}

interface HistoryPage {
  changes: {
    revision: string
    changed_at: string
    actor_id: string
    actor_username: string
    previous: boolean
    required: boolean
    origin: string
  }[]
  next_before: string | null
}

function readHistory({ changes, next_before }: HistoryPage): HistoryPage {
  if (!Array.isArray(changes) || (next_before !== null && typeof next_before !== 'string')) {
    throw new Error('History unavailable')
  }
  return {
    next_before,
    changes: changes.map(({ revision, changed_at, actor_id, actor_username, previous, required, origin }) => {
      if (![revision, changed_at, actor_id, actor_username, origin].every(value => typeof value === 'string')
        || typeof previous !== 'boolean' || typeof required !== 'boolean') {
        throw new Error('History unavailable')
      }
      return { revision, changed_at, actor_id, actor_username, previous, required, origin }
    }),
  }
}

const label = (required: boolean) => required ? 'Required' : 'Optional'

function PolicyHistory({ refreshedAt }: { refreshedAt: number }) {
  const { user } = useAuth()
  const history = useInfiniteQuery({
    // A returning peer can add history without changing the winning revision.
    queryKey: [...policyKey, 'history', refreshedAt],
    initialPageParam: null as string | null,
    queryFn: ({ pageParam, signal }) => api.get<HistoryPage>(
      path + '/history' + (pageParam ? '?before=' + encodeURIComponent(pageParam) : ''),
      { sensitive: true, signal },
    ).then(readHistory),
    getNextPageParam: page => page.next_before,
    networkMode: 'always',
    gcTime: 0,
    retry: false,
  })

  if (history.isPending) return <p role="status">Loading changes…</p>
  if (history.isError) return (
    <div role="alert">
      History unavailable. <Button variant="outline" size="sm" onClick={() => history.refetch()}>Retry</Button>
    </div>
  )
  const changes = history.data.pages.flatMap(page => page.changes)
  return (
    <div className="space-y-2">
      {changes.length === 0 && <p>No changes recorded.</p>}
      <ol className="divide-y divide-gray-200 dark:divide-gray-700">
        {changes.map(change => (
          <li key={change.revision} className="py-2 break-words">
            <p><strong>{change.actor_username || change.actor_id}</strong> · {label(change.previous)} → {label(change.required)}</p>
            <p className="text-xs text-gray-500 dark:text-gray-400">
              <time dateTime={change.changed_at}>{formatTimeForUser(change.changed_at, user)}</time> · {change.origin}
            </p>
          </li>
        ))}
      </ol>
      {history.hasNextPage && (
        <Button variant="outline" size="sm" loading={history.isFetchingNextPage} onClick={() => history.fetchNextPage()}>
          Load older changes
        </Button>
      )}
    </div>
  )
}

export function LocalEmailPolicyCard() {
  const client = useQueryClient()
  const policy = useQuery({
    queryKey: policyKey,
    queryFn: ({ signal }) => api.get<Policy>(path, { sensitive: true, signal }).then(readPolicy),
    networkMode: 'always',
    staleTime: Infinity,
    gcTime: 0,
    retry: false,
  })
  const [editing, setEditing] = useState(false)
  const [saving, setSaving] = useState(false)
  const [notice, setNotice] = useState('')
  const [expanded, setExpanded] = useState(false)
  const [needsRefresh, setNeedsRefresh] = useState(false)
  const password = useRef<HTMLInputElement>(null)
  const pending = useRef<AbortController | null>(null)
  useEffect(() => {
    function disconnect() {
      setNeedsRefresh(true)
      setEditing(false)
      // A lost response does not tell us whether the gateway committed the edit.
      pending.current?.abort()
      setNotice(pending.current
        ? 'The save result is unknown. Reconnect and refresh the policy before trying again.'
        : 'Your browser reported going offline. Refresh the policy to check this gateway.')
    }
    window.addEventListener('offline', disconnect)
    return () => {
      pending.current?.abort()
      window.removeEventListener('offline', disconnect)
    }
  }, [])
  const current = needsRefresh || policy.isError ? undefined : policy.data

  async function refresh() {
    setEditing(false)
    setNotice('')
    const result = await policy.refetch()
    if (result.isSuccess) setNeedsRefresh(false)
  }

  async function save(event: FormEvent) {
    event.preventDefault()
    if (!current || !editing || pending.current || !password.current?.value) return
    pending.current = new AbortController()
    setSaving(true)
    setNotice('')
    try {
      // Keep the password out of React state and the mutation cache.
      const request = api.put<Policy>(path, {
        required: !current.required,
        expected_revision: current.revision,
        current_password: password.current.value,
      }, { sensitive: true, signal: pending.current.signal })
      password.current.value = ''
      const saved = readPolicy(await request)
      if (pending.current.signal.aborted) return
      if (!saved.revision || saved.revision === current.revision) throw new Error('Unconfirmed change')
      client.setQueryData(policyKey, saved)
      setEditing(false)
      setNotice(saved.required === current.required
        ? 'A newer change superseded your choice. Review the current rule and change history.'
        : 'Sign-in policy saved on this gateway.')
    } catch (error) {
      if (pending.current.signal.aborted) return
      const status = error instanceof PrivateRequestError ? error.status : undefined
      if (status === 409) {
        setEditing(false)
        setNotice('The policy changed. Review the latest rule before trying again.')
        await policy.refetch()
      } else if (status === 403) {
        setNotice('Could not confirm the change. Check your password and account email, then refresh.')
      } else if (status === 429) {
        setNotice('Too many attempts. Wait before trying again.')
      } else {
        setEditing(false)
        setNeedsRefresh(true)
        setNotice('The save result is unknown. Refresh the policy before trying again.')
      }
    } finally {
      pending.current = null
      setSaving(false)
    }
  }

  return (
    <Card>
      <CardHeader><CardTitle>Email for password sign-in</CardTitle></CardHeader>
      <CardContent className="space-y-3 text-sm text-gray-700 dark:text-gray-300">
        <p>
          This rule applies across the cluster. When enabled, accounts need a valid email
          address on file to sign in with a local password. Single sign-on always requires
          a verified email.
        </p>
        {policy.isPending && <p role="status">Loading policy…</p>}
        {policy.isError && <p role="alert">
          Sign-in policy unavailable. Check your connection and refresh the policy.
        </p>}
        {current && (
          <>
            <p aria-live="polite"><strong>Current rule on this gateway</strong> · {label(current.required)}</p>
            <p className="text-xs">{delivery[current.delivery]}</p>
            {current.recovery_warning && (
              <p role="alert">
                No administrator on this gateway has a valid email address. Before signing out,
                add one in Users and verify administrator access in a new browser session.
              </p>
            )}
            <Switch
              label="Require email for password sign-in"
              checked={editing ? !current.required : current.required}
              disabled={saving || policy.isFetching}
              onChange={value => { setEditing(value !== current.required); setNotice('') }}
            />
            {editing && (
              <form className="space-y-3" onSubmit={save} autoComplete="off">
                {!current.required && <p>Your own administrator account must have a valid email before you enable this rule.</p>}
                <p className="text-xs">The change history records your administrator account and the time of the change.</p>
                <Input
                  label="Current local password"
                  type="password"
                  ref={password}
                  required
                  disabled={saving}
                  autoComplete="off"
                />
                <Button type="submit" size="sm" loading={saving}>Save sign-in policy</Button>
              </form>
            )}
          </>
        )}
        {notice && <p role="status">{notice}</p>}
        <div className="flex flex-wrap gap-2">
          <Button variant="outline" size="sm" disabled={saving || policy.isFetching}
            onClick={refresh}>
            Refresh policy
          </Button>
          {current && (
            <Button variant="ghost" size="sm" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
              {expanded ? 'Hide change history' : 'Show change history'}
            </Button>
          )}
        </div>
        {expanded && current && <PolicyHistory refreshedAt={policy.dataUpdatedAt} />}
      </CardContent>
    </Card>
  )
}
