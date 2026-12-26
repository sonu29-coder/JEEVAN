'use client'

import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { clearSavedAuth, loadSavedAuth, logoutUser, saveAuthSession, type AuthRole } from '@/lib/hemo-auth'
import { BANKS, ICUS, SEED_EMERGENCIES, seedStock, siteById, type Emergency, type StockItem } from '@/lib/hemo-data'

export type Tab = 'home' | 'map' | 'blood' | 'alerts' | 'verify' | 'request'
export type ToastTone = 'success' | 'error' | 'info'
export type Response = 'help' | 'declined'
export type Role = 'hospital' | 'donor' | 'driver' | 'new_donor'

interface Toast {
  id: number
  message: string
  tone: ToastTone
}

export interface ForbiddenInfo {
  path: string
  required: AuthRole | null
  session: AuthRole
}

interface GridContextValue {
  isAuthenticated: boolean
  setIsAuthenticated: (val: boolean) => void
  currentUser: any
  setCurrentUser: (user: any) => void
  showDashboardSelector: boolean
  setShowDashboardSelector: (val: boolean) => void
  login: (targetRole: Role, authRole: AuthRole, userData: any) => void
  logout: () => void
  isWorkspaceLoading: boolean
  enterWorkspace: (targetRole: Role, authRole: AuthRole, userData: any) => void
  finishWorkspaceLoading: () => void
  role: Role
  setRole: (role: Role) => void
  session: AuthRole
  setSession: (session: AuthRole) => void
  forbidden: ForbiddenInfo | null
  showForbidden: (info: ForbiddenInfo) => void
  dismissForbidden: () => void
  tab: Tab
  setTab: (tab: Tab) => void
  query: string
  setQuery: (query: string) => void
  stock: StockItem[]
  lockStock: (id: string, icuId: string, lockId: string, durationMs: number) => void
  completeDelivery: (id: string) => void
  emergencies: Emergency[]
  addEmergency: (emergency: Emergency) => void
  refreshEmergencies: () => Promise<void>
  responses: Record<string, Response>
  respond: (id: string, response: Response) => void
  toast: Toast | null
  notify: (message: string, tone?: ToastTone) => void
  nccAlertOpen: boolean
  nccAlertData: any
  openNccAlert: (data?: any) => void
  dismissNccAlert: () => void
  expiryRadarOpen: boolean
  openExpiryRadar: () => void
  dismissExpiryRadar: () => void
  prioritizedUnits: Record<string, { reason: string; timestamp: number }>
  redistributedUnits: Record<string, { targetBankId: string; targetBankName: string; dispatchCode: string; timestamp: number }>
  prioritizeStockUnit: (id: string, reason?: string) => Promise<boolean>
  redistributeStockUnit: (id: string, targetBankId: string, notes?: string) => Promise<string | null>
  quarantineStockUnit: (id: string) => Promise<boolean>
  createFastDispatch: (group?: string, bankId?: string, icuId?: string) => Promise<string | null>
}

const GridContext = createContext<GridContextValue | null>(null)

export function GridProvider({ children, initialRole }: { children: ReactNode; initialRole?: Role }) {
  const [isAuthenticated, setIsAuthenticated] = useState<boolean>(false)
  const [currentUser, setCurrentUser] = useState<any>(null)
  const [showDashboardSelector, setShowDashboardSelector] = useState<boolean>(false)
  const [isWorkspaceLoading, setIsWorkspaceLoading] = useState<boolean>(false)
  const [role, setRoleState] = useState<Role>(initialRole || 'hospital')
  const [session, setSessionState] = useState<AuthRole>(
    initialRole === 'donor' || initialRole === 'new_donor'
      ? 'REGISTERED_DONOR'
      : initialRole === 'driver'
      ? 'DELIVERY_PARTNER'
      : 'ICU_HOSPITAL'
  )
  const [forbidden, setForbidden] = useState<ForbiddenInfo | null>(null)
  const dismissForbidden = useCallback(() => setForbidden(null), [])
  const [tab, setTabState] = useState<Tab>('home')

  const enterWorkspace = useCallback((targetRole: Role, authRole: AuthRole, userData: any) => {
    // 1. Immediately activate workspace loading logo screen
    setIsWorkspaceLoading(true)

    // 2. Set authenticated state and role
    setRoleState(targetRole)
    setSessionState(authRole)
    setCurrentUser(userData)
    setIsAuthenticated(true)
    setShowDashboardSelector(false)
    saveAuthSession(authRole, targetRole, userData)

    if (typeof window !== 'undefined') {
      localStorage.setItem('jeevan_is_authenticated', 'true')
      const targetRoute =
        targetRole === 'hospital'
          ? '/icu/dashboard'
          : targetRole === 'donor'
          ? '/donor/dashboard'
          : targetRole === 'new_donor'
          ? '/new-donor/dashboard'
          : '/delivery/dashboard'
      try {
        window.history.replaceState(null, '', targetRoute)
      } catch {}
    }
  }, [])

  const finishWorkspaceLoading = useCallback(() => {
    setIsWorkspaceLoading(false)
  }, [])

  const login = useCallback((targetRole: Role, authRole: AuthRole, userData: any) => {
    setRoleState(targetRole)
    setSessionState(authRole)
    setCurrentUser(userData)
    setIsAuthenticated(true)
    setShowDashboardSelector(false)
    saveAuthSession(authRole, targetRole, userData)
    if (typeof window !== 'undefined') {
      localStorage.setItem('jeevan_is_authenticated', 'true')
    }
  }, [])

  const logout = useCallback(async () => {
    const saved = loadSavedAuth()
    const token = currentUser?.token || currentUser?.access_token || saved?.user?.token || saved?.user?.access_token
    if (token) {
      await logoutUser(token).catch(() => {})
    }
    setIsAuthenticated(false)
    setShowDashboardSelector(false)
    setCurrentUser(null)
    if (typeof window !== 'undefined') {
      localStorage.removeItem('jeevan_is_authenticated')
      clearSavedAuth()
      try {
        window.history.replaceState(null, '', '/')
      } catch {}
    }
  }, [currentUser])

  const setRole = useCallback((nextRole: Role) => {
    setRoleState(nextRole)
    const saved = loadSavedAuth()
    saveAuthSession(saved?.session || session, nextRole, saved?.user || currentUser)
  }, [session, currentUser])

  const setSession = useCallback((nextSession: AuthRole) => {
    setSessionState(nextSession)
    const saved = loadSavedAuth()
    saveAuthSession(nextSession, saved?.role || role, saved?.user || currentUser)
  }, [role, currentUser])

  useEffect(() => {
    if (typeof window === 'undefined') return
    const params = new URLSearchParams(window.location.search)
    const roleParam = params.get('role') as Role | null
    const targetRole =
      roleParam && (roleParam === 'hospital' || roleParam === 'donor' || roleParam === 'driver' || roleParam === 'new_donor')
        ? roleParam
        : initialRole

    // Only restore session if explicitly targeting a specific portal/role route
    if (targetRole) {
      const saved = loadSavedAuth()
      const token = saved?.user?.token || saved?.user?.access_token

      if (!token) {
        setIsAuthenticated(false)
        setCurrentUser(null)
        return
      }

      // Verify session with backend /api/auth/me
      fetch('/api/auth/me', {
        headers: { Authorization: `Bearer ${token}` },
      })
        .then(async (res) => {
          if (!res.ok) {
            throw new Error('Token invalid or revoked')
          }
          const data = await res.json()
          const verifiedRole: AuthRole = data.role
          const allowedPortals =
            verifiedRole === 'ADMIN'
              ? ['hospital', 'donor', 'driver']
              : verifiedRole === 'ICU_HOSPITAL'
              ? ['hospital']
              : verifiedRole === 'REGISTERED_DONOR'
              ? ['donor']
              : verifiedRole === 'DELIVERY_PARTNER'
              ? ['driver']
              : []

          // If targetRole is requested and allowed, use it; otherwise default to authorized portal
          const resolvedPortal: Role =
            targetRole && allowedPortals.includes(targetRole)
              ? targetRole
              : (allowedPortals[0] as Role) || 'hospital'

          setRoleState(resolvedPortal)
          setSessionState(verifiedRole)
          setCurrentUser({ ...saved?.user, ...data, token })
          setIsAuthenticated(true)
        })
        .catch(() => {
          // Token invalid, revoked, or expired
          clearSavedAuth()
          setIsAuthenticated(false)
          setCurrentUser(null)
        })
    } else {
      setIsAuthenticated(false)
    }
  }, [initialRole])

  // Tabs belong to the hospital portal, so navigating to one switches back to that role.
  const setTab = useCallback((next: Tab) => {
    setRoleState('hospital')
    setTabState(next)
  }, [])
  const [query, setQuery] = useState('')
  const [stock, setStock] = useState<StockItem[]>(() => seedStock(1740000000000))
  const [emergencies, setEmergencies] = useState<Emergency[]>(SEED_EMERGENCIES)

  // Hydrate live stock and emergency requests from backend using active authenticated token
  useEffect(() => {
    const saved = loadSavedAuth()
    const activeToken =
      currentUser?.token ||
      currentUser?.access_token ||
      saved?.user?.token ||
      saved?.user?.access_token
    if (!activeToken) return

    fetch('/api/inventory', {
      headers: { Authorization: `Bearer ${activeToken}` },
      signal: AbortSignal.timeout(4000),
    })
      .then((res) => (res.ok ? res.json() : null))
      .then((items) => {
        if (Array.isArray(items) && items.length > 0) {
          setStock((prev) => {
            const prevLockedMap = new Map(
              prev.filter((p) => p.lockedByIcuId).map((p) => [p.id, { lockedByIcuId: p.lockedByIcuId, lockedUntil: p.lockedUntil, lockId: p.lockId }])
            )
            return items.map((it: any) => {
              const prevLock = prevLockedMap.get(it.id)
              const lockInfo = prevLock || { lockedByIcuId: null, lockedUntil: null, lockId: null }

              return {
                id: it.id,
                bankId: it.blood_bank_id,
                group: it.blood_group,
                component: it.component === 'PRBC' ? 'PRBC' : it.component === 'Platelets' ? 'Platelets' : 'Whole Blood',
                units: it.available_units ?? it.units,
                expiresInDays: Math.max(0, Math.round((new Date(it.expiry_date).getTime() - Date.now()) / 86400000)),
                ...lockInfo,
              }
            })
          })
        }
      })
      .catch(() => {})

    refreshEmergencies()
  }, [isAuthenticated, currentUser?.token, currentUser?.access_token])

  const [responses, setResponses] = useState<Record<string, Response>>({})
  const [toast, setToast] = useState<Toast | null>(null)
  const toastTimer = useRef<ReturnType<typeof setTimeout> | null>(null)

  const notify = useCallback((message: string, tone: ToastTone = 'info') => {
    if (toastTimer.current) clearTimeout(toastTimer.current)
    setToast({ id: Date.now(), message, tone })
    toastTimer.current = setTimeout(() => setToast(null), 3400)
  }, [])

  const lockStock = useCallback((id: string, icuId: string, lockId: string, durationMs: number) => {
    setStock((items) =>
      items.map((item) =>
        item.id === id ? { ...item, lockedByIcuId: icuId, lockedUntil: Date.now() + durationMs, lockId } : item,
      ),
    )
  }, [])

  const completeDelivery = useCallback((id: string) => {
    setStock((items) =>
      items.map((item) =>
        item.id === id
          ? { ...item, units: Math.max(0, item.units - 1), lockedByIcuId: null, lockedUntil: null, lockId: null }
          : item,
      ),
    )
  }, [])

  const [nccAlertOpen, setNccAlertOpen] = useState(false)
  const [nccAlertData, setNccAlertData] = useState<any>(null)

  const openNccAlert = useCallback((data?: any) => {
    setNccAlertData(data || null)
    setNccAlertOpen(true)
  }, [])

  const dismissNccAlert = useCallback(() => {
    setNccAlertOpen(false)
  }, [])

  // Blood Expiry Radar State & Actions
  const [expiryRadarOpen, setExpiryRadarOpen] = useState(false)
  const openExpiryRadar = useCallback(() => setExpiryRadarOpen(true), [])
  const dismissExpiryRadar = useCallback(() => setExpiryRadarOpen(false), [])

  const [prioritizedUnits, setPrioritizedUnits] = useState<Record<string, { reason: string; timestamp: number }>>({})
  const [redistributedUnits, setRedistributedUnits] = useState<
    Record<string, { targetBankId: string; targetBankName: string; dispatchCode: string; timestamp: number }>
  >({})

  const prioritizeStockUnit = useCallback(async (id: string, reason: string = 'FEFO Surgical Priority') => {
    const saved = loadSavedAuth()
    const token =
      currentUser?.token ||
      currentUser?.access_token ||
      saved?.user?.token ||
      saved?.user?.access_token
    if (!token) {
      notify('Please sign in as a hospital or blood bank user to prioritize units.', 'error')
      return false
    }
    try {
      const res = await fetch(`/api/inventory/${encodeURIComponent(id)}/prioritize`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
        body: JSON.stringify({ reason, clinical_case: 'Emergency / Elective Surgery' }),
        signal: AbortSignal.timeout(5000),
      })
      const data = await res.json().catch(() => null)
      if (!res.ok || data?.persisted !== true) {
        notify(data?.detail || `Could not prioritize unit (HTTP ${res.status}).`, 'error')
        return false
      }
      setPrioritizedUnits((prev) => ({
        ...prev,
        [id]: { reason, timestamp: Date.now() },
      }))
      return true
    } catch {
      notify('Network error prioritizing unit. Change was not saved.', 'error')
      return false
    }
  }, [currentUser, notify])

  const redistributeStockUnit = useCallback(async (id: string, targetBankId: string, notes?: string): Promise<string | null> => {
    const saved = loadSavedAuth()
    const token =
      currentUser?.token ||
      currentUser?.access_token ||
      saved?.user?.token ||
      saved?.user?.access_token
    if (!token) {
      notify('Please sign in as a hospital or blood bank user to initiate transfers.', 'error')
      return null
    }
    const target = siteById(BANKS, targetBankId)
    try {
      const res = await fetch(`/api/inventory/${encodeURIComponent(id)}/redistribute`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
        body: JSON.stringify({ target_bank_id: targetBankId, courier_notes: notes }),
        signal: AbortSignal.timeout(5000),
      })
      const data = await res.json().catch(() => null)
      if (!res.ok || data?.persisted !== true || !data?.dispatch_code) {
        notify(data?.detail || `Transfer request failed (HTTP ${res.status}).`, 'error')
        return null
      }
      const code: string = data.dispatch_code
      setRedistributedUnits((prev) => ({
        ...prev,
        [id]: {
          targetBankId,
          targetBankName: data.target_blood_bank || target?.name || 'Designated Hospital Blood Bank',
          dispatchCode: code,
          timestamp: Date.now(),
        },
      }))
      return code
    } catch {
      notify('Network error initiating transfer. No transfer was created.', 'error')
      return null
    }
  }, [currentUser, notify])

  const quarantineStockUnit = useCallback(async (id: string) => {
    const saved = loadSavedAuth()
    const token =
      currentUser?.token ||
      currentUser?.access_token ||
      saved?.user?.token ||
      saved?.user?.access_token
    if (!token) {
      notify('Please sign in as a hospital or blood bank user to quarantine units.', 'error')
      return false
    }
    try {
      const res = await fetch(`/api/inventory/${encodeURIComponent(id)}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
        body: JSON.stringify({ status: 'quarantined' }),
        signal: AbortSignal.timeout(5000),
      })
      const data = await res.json().catch(() => null)
      if (!res.ok) {
        notify(data?.detail || `Could not quarantine unit (HTTP ${res.status}).`, 'error')
        return false
      }
      setStock((list) => list.filter((s) => s.id !== id))
      return true
    } catch {
      notify('Network error quarantining unit. Status was not changed.', 'error')
      return false
    }
  }, [currentUser, notify])

  const refreshEmergencies = useCallback(async () => {
    try {
      const saved = loadSavedAuth()
      const token =
        currentUser?.token ||
        currentUser?.access_token ||
        saved?.user?.token ||
        saved?.user?.access_token
      if (!token) return
      const activeRole = currentUser?.role || saved?.session
      if (activeRole && activeRole !== 'ICU_HOSPITAL' && activeRole !== 'ADMIN') return
      const res = await fetch('/api/requests/icu-view', {
        headers: { Authorization: `Bearer ${token}` },
        signal: AbortSignal.timeout(3500),
      })
      if (res.ok) {
        const reqs = await res.json()
        if (Array.isArray(reqs) && reqs.length > 0) {
          const liveEmergencies: Emergency[] = reqs.map((r: any) => {
            const matchedHosp = r.hospital_name ? ICUS.find((h: any) => h.name.toLowerCase() === r.hospital_name.toLowerCase()) : undefined
            return {
              id: r.id,
              icuId: r.icu_id || matchedHosp?.id || 'icu-rggh',
              hospitalName: r.hospital_name || matchedHosp?.name,
              group: r.blood_type,
              component:
                r.component === 'Platelets'
                  ? 'Platelets'
                  : r.component === 'Whole Blood'
                  ? 'Whole Blood'
                  : 'PRBC',
              urgency:
                r.urgency_level === 'CRITICAL'
                  ? 'CRITICAL'
                  : r.urgency_level === 'ROUTINE'
                  ? 'ROUTINE'
                  : 'HIGH',
              units: r.units,
              pledgedCount: typeof r.pledged_count === 'number' ? r.pledged_count : 0,
            }
          })
          setEmergencies(liveEmergencies)
        }
      }
    } catch {}
  }, [currentUser])

  const addEmergency = useCallback(
    (emergency: Emergency) => {
      setEmergencies((list) => [emergency, ...list.filter((e) => e.id !== emergency.id)])
      // Automatically trigger high-priority NCC Coordinator Pop-Up!
      const hospObj = siteById(ICUS, emergency.icuId)
      openNccAlert({
        hospital_name: emergency.hospitalName || hospObj?.name || 'Chennai Emergency Care Hospital',
        blood_group: emergency.group,
        units: emergency.units,
        urgency: emergency.urgency,
      })
    },
    [openNccAlert],
  )

  const respond = useCallback((id: string, response: Response) => {
    setResponses((prev) => ({ ...prev, [id]: response }))
  }, [])

  const createFastDispatch = useCallback(
    async (group: string = 'O-', bankId: string = 'bank-ima', icuId: string = 'icu-rggh'): Promise<string | null> => {
      const saved = loadSavedAuth()
      const token =
        currentUser?.token ||
        currentUser?.access_token ||
        saved?.user?.token ||
        saved?.user?.access_token
      if (!token) {
        notify('Please sign in as a courier or admin to create a dispatch.', 'error')
        return null
      }

      const newLockId = `LCK-${Math.random().toString(16).slice(2, 6).toUpperCase()}`
      try {
        const res = await fetch('/api/dispatches/fast-create', {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            Authorization: `Bearer ${token}`,
          },
          body: JSON.stringify({
            blood_group: group,
            component_type: 'PRBC',
            bank_id: bankId,
            icu_id: icuId,
            lock_id: newLockId,
          }),
        })
        const data = await res.json().catch(() => null)
        if (!res.ok) {
          const detail = data?.detail || `Dispatch creation failed (HTTP ${res.status}).`
          notify(detail, 'error')
          return null
        }
        const persistedId: string = data?.dispatch_id
        if (!persistedId || data?.persisted !== true) {
          notify('Dispatch was not confirmed as saved by the server.', 'error')
          return null
        }
        notify(`Priority dispatch ${persistedId} saved for ${group} PRBC.`, 'success')
        return persistedId
      } catch {
        notify('Network error while creating dispatch. No record was saved.', 'error')
        return null
      }
    },
    [currentUser, notify],
  )

  const value = useMemo(
    () => ({
      isAuthenticated,
      setIsAuthenticated,
      currentUser,
      setCurrentUser,
      showDashboardSelector,
      setShowDashboardSelector,
      login,
      logout,
      isWorkspaceLoading,
      enterWorkspace,
      finishWorkspaceLoading,
      role,
      setRole,
      session,
      setSession,
      forbidden,
      showForbidden: setForbidden,
      dismissForbidden,
      tab,
      setTab,
      query,
      setQuery,
      stock,
      lockStock,
      completeDelivery,
      emergencies,
      addEmergency,
      refreshEmergencies,
      responses,
      respond,
      toast,
      notify,
      nccAlertOpen,
      nccAlertData,
      openNccAlert,
      dismissNccAlert,
      expiryRadarOpen,
      openExpiryRadar,
      dismissExpiryRadar,
      prioritizedUnits,
      redistributedUnits,
      prioritizeStockUnit,
      redistributeStockUnit,
      quarantineStockUnit,
      createFastDispatch,
    }),
    [
      isAuthenticated,
      currentUser,
      showDashboardSelector,
      login,
      logout,
      isWorkspaceLoading,
      enterWorkspace,
      finishWorkspaceLoading,
      role,
      setRole,
      session,
      setSession,
      forbidden,
      dismissForbidden,
      tab,
      setTab,
      query,
      stock,
      lockStock,
      completeDelivery,
      emergencies,
      addEmergency,
      refreshEmergencies,
      responses,
      respond,
      toast,
      notify,
      nccAlertOpen,
      nccAlertData,
      openNccAlert,
      dismissNccAlert,
      expiryRadarOpen,
      openExpiryRadar,
      dismissExpiryRadar,
      prioritizedUnits,
      redistributedUnits,
      prioritizeStockUnit,
      redistributeStockUnit,
      quarantineStockUnit,
      createFastDispatch,
    ],
  )

  return <GridContext.Provider value={value}>{children}</GridContext.Provider>
}

export function useGrid() {
  const ctx = useContext(GridContext)
  if (!ctx) throw new Error('useGrid must be used within GridProvider')
  return ctx
}
