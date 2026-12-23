import type { CircuitBreakerInfo } from '@/types'
import { Badge } from '@/components/ui/Badge'

interface Props {
  state: 'closed' | 'open' | 'half-open'
}

export function CircuitBreakerBadge({ state }: Props) {
  if (state === 'closed') return <Badge variant="success">Online</Badge>
  if (state === 'open') return <Badge variant="danger">Tripped</Badge>
  return <Badge variant="warning">Recovering</Badge>
}

export function BreakerDelay({ breaker }: { breaker?: CircuitBreakerInfo }) {
  if (!breaker || breaker.state !== 'open') return null
  // Older peers report only the provider hold. Keep that label on mixed versions.
  const wait = breaker.retry_in_sec ?? breaker.hold_down_remaining
  if (!(wait > 0)) return null
  return (
    <p className="text-xs text-amber-600 dark:text-amber-400">
      {breaker.retry_in_sec == null ? 'Provider hold' : 'Retry delay'} at last check {Math.ceil(wait)}s
    </p>
  )
}
