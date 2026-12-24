import { createContext, useContext, useState, useEffect, useCallback, useRef, type ReactNode } from 'react'
import { authApi } from '@/api'
import { getBasePath } from '@/lib/basePath'
import type { AuthUser } from '@/types'

interface AuthContextValue {
  user: AuthUser | null
  loading: boolean
  login: (username: string, password: string) => Promise<void>
  logout: () => Promise<void>
  refresh: () => Promise<void>
}

const AuthContext = createContext<AuthContextValue | null>(null)

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<AuthUser | null>(null)
  const [loading, setLoading] = useState(true)

  const revision = useRef(0)
  const channel = useRef<BroadcastChannel | null>(null)

  const replaceSession = useCallback((next: AuthUser | null) => {
    revision.current++
    setUser(next)
    setLoading(false)
  }, [])

  const checkSession = useCallback(async (initial = false) => {
    // Ignore a slow session probe after sign-out, sign-in or a newer check.
    const current = ++revision.current
    try {
      const s = await authApi.session()
      if (revision.current === current) {
        replaceSession(s.authenticated ? (s as AuthUser) : null)
      }
    } catch {
      // A failed periodic check during a restart does not invalidate the session.
      if (initial && revision.current === current) replaceSession(null)
    }
  }, [replaceSession])

  useEffect(() => {
    const expire = () => replaceSession(null)
    const recheck = () => {
      setUser(null)
      setLoading(true)
      void checkSession(true)
    }
    const restore = (event: PageTransitionEvent) => {
      if (event.persisted) recheck()
    }
    const onFocus = () => { void checkSession() }

    // A sibling tab may share cookies. Exchange only a change signal and
    // obtain the session from the server, including after a history restore.
    if (typeof BroadcastChannel !== 'undefined') {
      channel.current = new BroadcastChannel('dashboard-session:' + getBasePath())
      channel.current.onmessage = event => {
        if (event.data === 'changed') recheck()
      }
    } else {
      window.addEventListener('focus', onFocus)
    }

    void checkSession(true)
    window.addEventListener('auth:expired', expire)
    window.addEventListener('pageshow', restore)
    const interval = window.setInterval(() => { void checkSession() }, 5 * 60 * 1000)
    return () => {
      revision.current++
      channel.current?.close()
      channel.current = null
      window.removeEventListener('focus', onFocus)
      window.removeEventListener('auth:expired', expire)
      window.removeEventListener('pageshow', restore)
      window.clearInterval(interval)
    }
  }, [checkSession, replaceSession])

  const login = async (username: string, password: string) => {
    const me = await authApi.login(username, password)
    replaceSession(me)
    channel.current?.postMessage('changed')
  }

  const logout = async () => {
    await authApi.logout()
    replaceSession(null)
    channel.current?.postMessage('changed')
  }

  const refresh = useCallback(async () => {
    await checkSession(false)
  }, [checkSession])

  return (
    <AuthContext.Provider value={{ user, loading, login, logout, refresh }}>
      {children}
    </AuthContext.Provider>
  )
}

export function useAuth() {
  const ctx = useContext(AuthContext)
  if (!ctx) throw new Error('useAuth must be used inside AuthProvider')
  return ctx
}
