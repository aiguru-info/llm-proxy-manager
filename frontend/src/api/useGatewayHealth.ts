import { useQuery } from '@tanstack/react-query'
import { useAuth } from '@/context/AuthContext'
import { clusterApi } from '@/api'

export function useGatewayHealth(refetchInterval = 15_000) {
  const { user } = useAuth()
  const admin = user?.role === 'admin'
  const query = useQuery({
    queryKey: ['health', user?.role, user?.username],
    queryFn: admin ? clusterApi.diagnostics : clusterApi.health,
    refetchInterval,
    gcTime: 0,
    retry: false,
  })
  // A rejected refresh must hide the last successful admin snapshot.
  return { ...query, data: query.isError ? undefined : query.data }
}
