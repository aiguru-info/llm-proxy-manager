import { useEffect, useState } from 'react'
import { BrowserRouter, Routes, Route, Navigate } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { AuthProvider, useAuth } from '@/context/AuthContext'
import { getBasePath } from '@/lib/basePath'
import { ThemeProvider } from '@/context/ThemeContext'
import { Toaster } from '@/components/ui/Toast'
import { Layout } from '@/components/layout/Layout'
import { LoginPage } from '@/pages/LoginPage'
import { ResetPasswordPage } from '@/pages/ResetPasswordPage'
import { DashboardPage } from '@/pages/DashboardPage'
import { ProvidersPage } from '@/pages/ProvidersPage'
import { RoutingPage } from '@/pages/RoutingPage'
import { APIKeysPage } from '@/pages/APIKeysPage'
import { UsersPage } from '@/pages/UsersPage'
import { ClusterPage } from '@/pages/ClusterPage'
import { MetricsPage } from '@/pages/MetricsPage'
import { ActivityPage } from '@/pages/ActivityPage'
import { SettingsPage } from '@/pages/SettingsPage'
import { MyCompliancePage } from '@/pages/MyCompliancePage'
import { CompliancePage } from '@/pages/CompliancePage'
import { McpPage } from '@/pages/McpPage'
import { IntegrationPage } from '@/pages/IntegrationPage'

function SessionViews() {
  // Remount the whole client on identity changes. A delayed response can only
  // update the retired client, even when both users visit the same route.
  const [client] = useState(() => new QueryClient({
    defaultOptions: { queries: { retry: 1, staleTime: 10_000 } },
  }))
  useEffect(() => () => client.clear(), [client])

  return (
    <QueryClientProvider client={client}>
      <AppRoutes />
      <Toaster />
    </QueryClientProvider>
  )
}

function SessionBoundary() {
  const { user } = useAuth()
  return <SessionViews key={JSON.stringify([user?.username, user?.role])} />
}

function RequireAuth({ children }: { children: React.ReactNode }) {
  const { user, loading } = useAuth()
  if (loading) return null
  if (!user) return <Navigate to="/login" replace />
  return <>{children}</>
}

// v5.0.0 — admin-only route gate. The admin compliance page reads
// /api/admin/* endpoints which the backend already enforces, but
// hiding the route entirely keeps non-admins out of a 403'd page.
function AdminGate({ children }: { children: React.ReactNode }) {
  const { user } = useAuth()
  if (!user) return <Navigate to="/login" replace />
  if (user.role !== 'admin') return <Navigate to="/" replace />
  return <>{children}</>
}

function AppRoutes() {
  return (
    <Routes>
      <Route path="/login" element={<LoginPage />} />
      {/* v5.22.7 — unauthenticated: reached from the emailed reset link */}
      <Route path="/reset-password" element={<ResetPasswordPage />} />
      <Route
        element={
          <RequireAuth>
            <Layout />
          </RequireAuth>
        }
      >
        <Route index element={<DashboardPage />} />
        <Route path="providers" element={<AdminGate><ProvidersPage /></AdminGate>} />
        <Route path="routing" element={<RoutingPage />} />
        <Route path="keys" element={<AdminGate><APIKeysPage /></AdminGate>} />
        <Route path="users" element={<AdminGate><UsersPage /></AdminGate>} />
        <Route path="cluster" element={<AdminGate><ClusterPage /></AdminGate>} />
        <Route path="metrics" element={<AdminGate><MetricsPage /></AdminGate>} />
        <Route path="activity" element={<AdminGate><ActivityPage /></AdminGate>} />
        <Route path="settings" element={<SettingsPage />} />
        <Route path="compliance" element={<MyCompliancePage />} />
        <Route path="admin/compliance" element={<AdminGate><CompliancePage /></AdminGate>} />
        <Route path="admin/mcp" element={<AdminGate><McpPage /></AdminGate>} />
        <Route path="admin/integration" element={<AdminGate><IntegrationPage /></AdminGate>} />
        <Route path="*" element={<Navigate to="/" replace />} />
      </Route>
    </Routes>
  )
}

export default function App() {
  return (
    <ThemeProvider>
      <BrowserRouter basename={getBasePath()}>
        <AuthProvider>
          <SessionBoundary />
        </AuthProvider>
      </BrowserRouter>
    </ThemeProvider>
  )
}
