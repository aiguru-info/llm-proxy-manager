import { NavLink } from 'react-router-dom'
import { clsx } from 'clsx'
import { useQuery } from '@tanstack/react-query'
import {
  LayoutDashboard, Server, GitBranch, Key, Users,
  Network, BarChart2, Activity, Settings, ChevronLeft, ChevronRight,
  Zap, ShieldCheck, ShieldAlert, Puzzle, Share2,
} from 'lucide-react'
import { clusterApi } from '@/api'
import { useAuth } from '@/context/AuthContext'

interface NavItem {
  to: string
  icon: React.ElementType
  label: string
  badge?: string
  hidden?: boolean
}

interface SidebarProps {
  collapsed: boolean
  onToggle: () => void
  /** Mobile drawer open state (ignored at >=md, where the sidebar is in-flow). */
  mobileOpen?: boolean
  /** Close the mobile drawer — called on backdrop click and on nav. */
  onMobileClose?: () => void
  clusterEnabled?: boolean
  openCircuitBreakers?: number
  liveActivity?: boolean
}

export function Sidebar({
  collapsed, onToggle, mobileOpen = false, onMobileClose,
  openCircuitBreakers = 0, liveActivity = false,
}: Omit<SidebarProps, 'clusterEnabled'> & { clusterEnabled?: boolean }) {
  const { data: health } = useQuery({
    queryKey: ['sidebar-health'],
    queryFn: clusterApi.health,
    refetchInterval: 60_000,
    staleTime: 30_000,
  })
  const { user } = useAuth()
  const isAdmin = user?.role === 'admin'
  const version = health?.version ? `v${health.version}` : 'v2.x'
  const navItems: (NavItem | 'divider')[] = [
    { to: '/',         icon: LayoutDashboard, label: 'Dashboard' },
    { to: '/providers', hidden: !isAdmin, icon: Server,          label: 'Providers',
      badge: openCircuitBreakers > 0 ? String(openCircuitBreakers) : undefined },
    { to: '/routing',  icon: GitBranch,        label: 'Routing / LMRH' },
    'divider',
    { to: '/keys', hidden: !isAdmin,     icon: Key,              label: 'API Keys' },
    { to: '/users', hidden: !isAdmin,    icon: Users,            label: 'Users' },
    'divider',
    { to: '/cluster', hidden: !isAdmin,  icon: Network,          label: 'Cluster' },
    { to: '/metrics', hidden: !isAdmin,  icon: BarChart2,        label: 'Metrics' },
    { to: '/activity', hidden: !isAdmin, icon: Activity,         label: 'Activity',
      badge: liveActivity ? '●' : undefined },
    'divider',
    // v5.0.0 — compliance routes. /compliance is per-caller (always
    // visible); /admin/compliance is the admin events table.
    { to: '/compliance', icon: ShieldCheck,    label: 'My Compliance' },
    { to: '/admin/compliance', icon: ShieldAlert, label: 'Compliance Events', hidden: !isAdmin },
    // v5.7.5 — MCP aggregation dashboard. Admin-only because it shows
    // per-key tool inventories + activity.
    { to: '/admin/mcp', icon: Puzzle, label: 'MCP', hidden: !isAdmin },
    // v5.8.1 — AI Integration admin: passphrase + dev-handoff package.
    { to: '/admin/integration', icon: Share2, label: 'AI Integration', hidden: !isAdmin },
    'divider',
    { to: '/settings', icon: Settings,         label: 'Settings' },
  ]

  return (
    <aside
      className={clsx(
        'flex flex-col bg-gray-900 border-r border-gray-800 transition-all duration-200',
        // < md: off-canvas drawer (fixed, slides in/out, always full width).
        // >= md: an in-flow column whose width follows `collapsed`.
        'fixed inset-y-0 left-0 z-50 w-56 shadow-xl',
        'md:static md:z-auto md:shadow-none md:shrink-0 md:translate-x-0',
        mobileOpen ? 'translate-x-0' : '-translate-x-full',
        collapsed ? 'md:w-14' : 'md:w-56',
      )}
    >
      {/* Logo */}
      <div className={clsx(
        'flex items-center gap-2 px-3 py-4 border-b border-gray-800',
        collapsed && 'md:justify-center',
      )}>
        <div className="flex items-center justify-center h-8 w-8 bg-indigo-600 rounded-lg shrink-0">
          <Zap className="h-4 w-4 text-white" />
        </div>
        {/* label hidden only when collapsed AND on desktop — the mobile drawer
            always shows the full sidebar */}
        <div className={clsx('min-w-0', collapsed && 'md:hidden')}>
          <p className="text-sm font-bold text-white truncate">llm-proxy</p>
          <p className="text-xs text-gray-400">{version}</p>
        </div>
      </div>

      {/* Nav */}
      <nav className="flex-1 overflow-y-auto py-3 space-y-0.5 px-2">
        {navItems.map((item, i) => {
          if (item === 'divider') {
            if (!isAdmin) return null
            return <div key={i} className="h-px bg-gray-800 mx-1 my-2" />
          }
          if (item.hidden) return null
          const Icon = item.icon
          return (
            <NavLink
              key={item.to}
              to={item.to}
              end={item.to === '/'}
              onClick={onMobileClose}
              className={({ isActive }) => clsx(
                'flex items-center gap-2.5 px-2 py-2 rounded-lg text-sm transition-colors group',
                collapsed && 'md:justify-center',
                isActive
                  ? 'bg-indigo-600 text-white'
                  : 'text-gray-400 hover:text-white hover:bg-gray-800'
              )}
              title={collapsed ? item.label : undefined}
            >
              <Icon className="h-4 w-4 shrink-0" />
              <span className={clsx('flex-1 truncate', collapsed && 'md:hidden')}>
                {item.label}
              </span>
              {item.badge && (
                <span className={clsx(
                  'text-xs px-1.5 py-0.5 rounded-full font-medium shrink-0',
                  item.badge === '●' ? 'text-green-400 text-base leading-none' : 'bg-red-500 text-white',
                  collapsed && 'md:hidden',
                )}>
                  {item.badge}
                </span>
              )}
            </NavLink>
          )
        })}
      </nav>

      {/* Collapse toggle — desktop only; on mobile the drawer is the control */}
      <button
        onClick={onToggle}
        aria-label={collapsed ? "Expand sidebar" : "Collapse sidebar"}
        title={collapsed ? "Expand sidebar" : "Collapse sidebar"}
        className="hidden md:flex items-center justify-center p-3 border-t border-gray-800 text-gray-500 dark:text-gray-400 hover:text-white hover:bg-gray-800 transition-colors"
      >
        {collapsed ? <ChevronRight className="h-4 w-4" /> : <ChevronLeft className="h-4 w-4" />}
      </button>
    </aside>
  )
}
