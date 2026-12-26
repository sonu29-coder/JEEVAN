'use client'

import dynamic from 'next/dynamic'
import { useCallback, useEffect, useRef, useState } from 'react'
import {
  AlertTriangle,
  ArrowRight,
  Check,
  CheckCircle2,
  Copy,
  Gauge,
  Hospital,
  KeyRound,
  Loader2,
  Navigation,
  PackageCheck,
  Play,
  RefreshCw,
  Siren,
  ThermometerSnowflake,
  Zap,
} from 'lucide-react'
import { loadSavedAuth } from '@/lib/hemo-auth'
import {
  BANKS,
  COMPONENT_LABELS,
  ICUS,
  distanceKm,
  siteById,
} from '@/lib/hemo-data'
import { cn } from '@/lib/utils'
import { useTranslations } from 'next-intl'
import { useGrid } from './grid-store'
import { ViewHeader } from './view-header'

const RouteMap = dynamic(() => import('./route-map'), {
  ssr: false,
  loading: () => (
    <div className="grid h-full place-items-center bg-muted">
      <Loader2 className="size-5 animate-spin text-muted-foreground" aria-label="Loading map" />
    </div>
  ),
})

const NavigationScreen = dynamic(
  () => import('./navigation-screen').then((mod) => mod.NavigationScreen),
  { ssr: false }
)

type TransitStage = 'assigned' | 'accepted' | 'picked_up' | 'in_transit' | 'arrived' | 'delivered' | 'exception' | 'cancelled'

interface BackendDispatch {
  dispatch_id: string
  courier_id: string
  pickup_otp: string
  delivery_otp: string
  cold_chain_temp: number
  stock_id?: string | null
  bank_id?: string | null
  icu_id?: string | null
  blood_group?: string | null
  component_type?: string | null
  status: string
  locked_until?: number | null
  cold_chain_alert?: boolean
  cusum_score?: number
  temperature_readings?: number[]
  pickup_name?: string | null
  destination_name?: string | null
  units?: number
  persisted?: boolean
  created_at?: string | null
}

const DEFAULT_BANK_POS: [number, number] = [13.0827, 80.2707]
const DEFAULT_ICU_POS: [number, number] = [13.0815, 80.2785]

function toStage(status?: string): TransitStage {
  const norm = (status || 'assigned').toLowerCase()
  if (
    norm === 'assigned' ||
    norm === 'accepted' ||
    norm === 'picked_up' ||
    norm === 'in_transit' ||
    norm === 'arrived' ||
    norm === 'delivered' ||
    norm === 'exception' ||
    norm === 'cancelled'
  ) {
    return norm
  }
  return 'assigned'
}

function progressForStage(stage: TransitStage): number {
  switch (stage) {
    case 'assigned':
    case 'accepted':
      return 0.05
    case 'picked_up':
      return 0.2
    case 'in_transit':
      return 0.55
    case 'arrived':
    case 'delivered':
      return 1
    default:
      return 0.25
  }
}

export function DriverDashboard() {
  const tDelivery = useTranslations('Delivery')
  const tCommon = useTranslations('Common')
  const { currentUser, completeDelivery, createFastDispatch, notify } = useGrid()

  const getToken = useCallback((): string | null => {
    const saved = loadSavedAuth()
    return (
      currentUser?.token ||
      currentUser?.access_token ||
      saved?.user?.token ||
      saved?.user?.access_token ||
      null
    )
  }, [currentUser])

  const [dispatches, setDispatches] = useState<BackendDispatch[]>([])
  const [loading, setLoading] = useState(true)
  const [fetchError, setFetchError] = useState<string | null>(null)
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [isCreating, setIsCreating] = useState(false)
  const [isUpdatingStatus, setIsUpdatingStatus] = useState(false)
  const [isVerifying, setIsVerifying] = useState(false)
  const [otpInput, setOtpInput] = useState('')
  const [actionError, setActionError] = useState<string | null>(null)

  const selected = dispatches.find((d) => d.dispatch_id === selectedId) ?? dispatches[0] ?? null

  const bankSite = selected?.bank_id ? siteById(BANKS, selected.bank_id) : undefined
  const icuSite = selected?.icu_id ? siteById(ICUS, selected.icu_id) : undefined

  const bankLabel = bankSite?.short ?? selected?.pickup_name ?? 'Blood Bank'
  const bankFullName = bankSite?.name ?? selected?.pickup_name ?? 'Red Cross Blood Centre Chennai'
  const bankPosition = bankSite?.position ?? DEFAULT_BANK_POS

  const icuLabel = icuSite?.short ?? selected?.destination_name ?? 'ICU'
  const icuFullName = icuSite?.name ?? selected?.destination_name ?? 'Chennai Emergency Hospital'
  const icuPosition = icuSite?.position ?? DEFAULT_ICU_POS

  const distance = distanceKm(bankPosition, icuPosition)

  // Full-Screen Turn-by-Turn Navigation State
  const [isNavOpen, setIsNavOpen] = useState(false)

  // Local visual animation state (actual status & temps always come from backend responses)
  const [progressMap, setProgressMap] = useState<Record<string, number>>({})
  const [speedMap, setSpeedMap] = useState<Record<string, number>>({})
  const [isSimulating, setIsSimulating] = useState(false)
  const [copiedPin, setCopiedPin] = useState(false)
  const simTimerRef = useRef<ReturnType<typeof setInterval> | null>(null)

  const currentStage: TransitStage = selected ? toStage(selected.status) : 'assigned'
  const currentProgress = selected
    ? (progressMap[selected.dispatch_id] ?? progressForStage(currentStage))
    : 0
  const currentSpeed = selected
    ? (speedMap[selected.dispatch_id] ?? (currentStage === 'in_transit' ? 62 : 0))
    : 0

  const fetchDispatches = useCallback(
    async (silent: boolean = false) => {
      const token = getToken()
      if (!token) {
        setLoading(false)
        setDispatches([])
        setFetchError('Please sign in with a courier or admin account to load persisted dispatches.')
        return
      }
      if (!silent) setLoading(true)
      setFetchError(null)
      try {
        const res = await fetch('/api/dispatches?include_delivered=true', {
          headers: { Authorization: `Bearer ${token}` },
          cache: 'no-store',
        })
        const data = await res.json().catch(() => null)
        if (!res.ok) {
          const msg = data?.detail || `Failed to load dispatches (HTTP ${res.status}).`
          setFetchError(msg)
          setDispatches([])
          return
        }
        if (!Array.isArray(data)) {
          setFetchError('Unexpected dispatch response format from server.')
          setDispatches([])
          return
        }
        setDispatches(data)
        setSelectedId((prev) => {
          if (prev && data.some((d: BackendDispatch) => d.dispatch_id === prev)) return prev
          const firstActive = data.find((d: BackendDispatch) => d.status !== 'DELIVERED')
          return (firstActive ?? data[0])?.dispatch_id ?? null
        })
      } catch {
        setFetchError('Could not reach the backend dispatch service. Please retry.')
      } finally {
        if (!silent) setLoading(false)
      }
    },
    [getToken],
  )

  useEffect(() => {
    fetchDispatches()
  }, [fetchDispatches])

  // Clear OTP input when switching dispatches
  useEffect(() => {
    setOtpInput('')
    setActionError(null)
  }, [selected?.dispatch_id])

  // Clean up timer on unmount
  useEffect(() => {
    return () => {
      if (simTimerRef.current) clearInterval(simTimerRef.current)
    }
  }, [])

  const stopSimulation = useCallback(() => {
    if (simTimerRef.current) {
      clearInterval(simTimerRef.current)
      simTimerRef.current = null
    }
    setIsSimulating(false)
  }, [])

  const patchDispatchStatus = useCallback(
    async (
      dispatchId: string,
      payload: { status?: string; cold_chain_temp?: number; speed_kmh?: number },
    ): Promise<boolean> => {
      const token = getToken()
      if (!token) {
        setActionError('Authentication token missing. Please sign in again.')
        return false
      }
      try {
        const res = await fetch(`/api/dispatches/${encodeURIComponent(dispatchId)}/status`, {
          method: 'PATCH',
          headers: {
            'Content-Type': 'application/json',
            Authorization: `Bearer ${token}`,
          },
          body: JSON.stringify(payload),
        })
        const data = await res.json().catch(() => null)
        if (!res.ok) {
          const msg = data?.detail || `Status update failed (HTTP ${res.status}).`
          setActionError(msg)
          notify(msg, 'error')
          return false
        }
        if (data?.persisted !== true) {
          const msg = 'Server did not confirm database persistence for status update.'
          setActionError(msg)
          notify(msg, 'error')
          return false
        }
        setActionError(null)
        setDispatches((prev) =>
          prev.map((d) => {
            if (d.dispatch_id !== dispatchId) return d
            const nextReadings =
              typeof payload.cold_chain_temp === 'number'
                ? [...(d.temperature_readings ?? []), payload.cold_chain_temp]
                : d.temperature_readings
            return {
              ...d,
              status: data.status ?? d.status,
              cold_chain_temp: typeof data.cold_chain_temp === 'number' ? data.cold_chain_temp : d.cold_chain_temp,
              cold_chain_alert: typeof data.cold_chain_alert === 'boolean' ? data.cold_chain_alert : d.cold_chain_alert,
              cusum_score: typeof data.cusum_score === 'number' ? data.cusum_score : d.cusum_score,
              temperature_readings: nextReadings,
            }
          }),
        )
        return true
      } catch {
        const msg = 'Network error updating dispatch status. Changes were not saved.'
        setActionError(msg)
        notify(msg, 'error')
        return false
      }
    },
    [getToken, notify],
  )

  const handleCreateDispatch = useCallback(async () => {
    setIsCreating(true)
    setActionError(null)
    try {
      const createdId = await createFastDispatch('O-', 'bank-ima', 'icu-apollo')
      if (createdId) {
        await fetchDispatches(true)
        setSelectedId(createdId)
      }
    } finally {
      setIsCreating(false)
    }
  }, [createFastDispatch, fetchDispatches])

  // Transit simulation that persists real status transitions & telemetry readings to SQL
  const runFastSimulation = useCallback(async () => {
    if (!selected) return
    if (currentStage === 'delivered' || currentStage === 'cancelled') return
    stopSimulation()
    setActionError(null)
    setIsSimulating(true)

    const dispatchId = selected.dispatch_id

    // Step 1: Persist PICKED_UP if currently ASSIGNED/ACCEPTED
    const firstStatus = currentStage === 'assigned' || currentStage === 'accepted' ? 'PICKED_UP' : currentStage.toUpperCase()
    const okStart = await patchDispatchStatus(dispatchId, {
      status: firstStatus,
      cold_chain_temp: 3.8,
      speed_kmh: 32,
    })
    if (!okStart) {
      setIsSimulating(false)
      return
    }
    setProgressMap((prev) => ({ ...prev, [dispatchId]: 0.12 }))
    setSpeedMap((prev) => ({ ...prev, [dispatchId]: 32 }))
    notify('Unit picked up and persisted to database. Launching Green Corridor.', 'info')

    let step = 0
    const totalSteps = 5
    let inFlight = false
    simTimerRef.current = setInterval(async () => {
      if (inFlight) return
      inFlight = true
      step += 1
      const progress = Math.min(1, step / totalSteps)
      const simulatedSpeed = progress >= 1 ? 0 : Math.floor(62 + Math.sin(step) * 10)
      const simulatedTemp = Number((3.8 + Math.sin(step) * 0.2).toFixed(1))
      const nextStatus = progress >= 1 ? 'ARRIVED' : 'IN_TRANSIT'

      const ok = await patchDispatchStatus(dispatchId, {
        status: nextStatus,
        cold_chain_temp: simulatedTemp,
        speed_kmh: simulatedSpeed,
      })
      inFlight = false

      if (!ok) {
        stopSimulation()
        return
      }

      setProgressMap((prev) => ({ ...prev, [dispatchId]: progress }))
      setSpeedMap((prev) => ({ ...prev, [dispatchId]: simulatedSpeed }))

      if (progress >= 1) {
        stopSimulation()
        notify('Arrived at ICU Emergency Bay. Enter 4-digit Handshake PIN to complete.', 'success')
      }
    }, 900)
  }, [selected, currentStage, patchDispatchStatus, stopSimulation, notify])

  const handleMarkArrived = useCallback(async () => {
    if (!selected) return
    setIsUpdatingStatus(true)
    try {
      const ok = await patchDispatchStatus(selected.dispatch_id, {
        status: 'ARRIVED',
        speed_kmh: 0,
      })
      if (ok) {
        setProgressMap((prev) => ({ ...prev, [selected.dispatch_id]: 1 }))
        setSpeedMap((prev) => ({ ...prev, [selected.dispatch_id]: 0 }))
        notify(tDelivery('stageArrived'), 'info')
      }
    } finally {
      setIsUpdatingStatus(false)
    }
  }, [selected, patchDispatchStatus, notify, tDelivery])

  // Real backend OTP verification — never simulates success
  const handleCompleteHandshake = useCallback(
    async (otpOverride?: string) => {
      if (!selected) return
      const candidateOtp = (otpOverride ?? otpInput).trim()
      if (!/^\d{4}$/.test(candidateOtp)) {
        const msg = 'Please enter the 4-digit hospital handshake OTP before confirming delivery.'
        setActionError(msg)
        notify(msg, 'error')
        return
      }

      setIsVerifying(true)
      setActionError(null)
      const token = getToken()
      try {
        const headers: Record<string, string> = { 'Content-Type': 'application/json' }
        if (token) headers.Authorization = `Bearer ${token}`
        const res = await fetch('/api/verify-otp', {
          method: 'POST',
          headers,
          body: JSON.stringify({
            stock_id: selected.stock_id || selected.dispatch_id,
            lock_id: selected.dispatch_id,
            otp: candidateOtp,
          }),
        })
        const data = await res.json().catch(() => null)
        if (!res.ok) {
          const msg = data?.detail || `OTP verification failed (HTTP ${res.status}).`
          setActionError(msg)
          notify(msg, 'error')
          return
        }
        if (data?.status !== 'VERIFIED') {
          const msg = 'Delivery handshake was not confirmed by backend.'
          setActionError(msg)
          notify(msg, 'error')
          return
        }

        if (selected.stock_id) {
          completeDelivery(selected.stock_id)
        }
        setProgressMap((prev) => ({ ...prev, [selected.dispatch_id]: 1 }))
        setSpeedMap((prev) => ({ ...prev, [selected.dispatch_id]: 0 }))
        setOtpInput('')
        notify(`Handshake verified! Dispatch ${selected.dispatch_id} marked DELIVERED in database.`, 'success')
        await fetchDispatches(true)
      } catch {
        const msg = 'Network error verifying OTP. Delivery was not marked complete.'
        setActionError(msg)
        notify(msg, 'error')
      } finally {
        setIsVerifying(false)
      }
    },
    [selected, otpInput, getToken, completeDelivery, fetchDispatches, notify],
  )

  const handleCopyPin = (pin: string) => {
    if (!pin || pin.includes('*')) return
    navigator.clipboard?.writeText(pin)
    setCopiedPin(true)
    notify(`PIN ${pin} ${tCommon('copied')}`, 'info')
    setTimeout(() => setCopiedPin(false), 2000)
  }

  const componentLabel = selected?.component_type
    ? (COMPONENT_LABELS[selected.component_type as keyof typeof COMPONENT_LABELS] ?? selected.component_type)
    : 'PRBC'

  const readingsCount = selected?.temperature_readings?.length ?? 0
  const displayTemp = typeof selected?.cold_chain_temp === 'number' ? selected.cold_chain_temp.toFixed(1) : '--'
  const isTempAlert = Boolean(selected?.cold_chain_alert)
  const cusumScore = typeof selected?.cusum_score === 'number' ? selected.cusum_score.toFixed(2) : '0.00'
  const pinAvailable = Boolean(selected?.delivery_otp && !selected.delivery_otp.includes('*'))

  return (
    <div className="no-scrollbar h-full overflow-y-auto px-4 pb-12 sm:px-5">
      <ViewHeader
        eyebrow={tDelivery('partnerDashboardTitle')}
        title={tDelivery('activeDispatches')}
        description={tDelivery('subtitle')}
      />

      {/* Quick Launch & Active State Actions */}
      <div className="mb-4 flex flex-wrap items-center justify-between gap-2 rounded-2xl border border-emerald-500/20 bg-emerald-500/5 p-3 dark:border-emerald-500/30 dark:bg-emerald-950/20">
        <div className="flex items-center gap-2">
          <span className="relative flex size-2.5">
            <span className="absolute inline-flex size-full animate-ping rounded-full bg-emerald-400 opacity-75"></span>
            <span className="relative inline-flex size-2.5 rounded-full bg-emerald-500"></span>
          </span>
          <span className="text-xs font-bold text-emerald-800 dark:text-emerald-300">
            {tDelivery('greenCorridorActive')}
          </span>
        </div>

        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => fetchDispatches()}
            disabled={loading}
            className="inline-flex items-center gap-1 rounded-xl border border-border bg-card px-2.5 py-1.5 text-xs font-bold text-foreground transition-colors hover:bg-muted disabled:opacity-50"
            title="Refresh dispatches from database"
          >
            <RefreshCw className={cn('size-3.5', loading && 'animate-spin')} />
            <span>Refresh</span>
          </button>

          <button
            type="button"
            disabled={isCreating}
            onClick={handleCreateDispatch}
            className="inline-flex items-center gap-1.5 rounded-xl bg-emerald-600 px-3 py-1.5 text-xs font-bold text-white shadow-xs transition-all hover:bg-emerald-700 active:scale-95 disabled:opacity-60"
            title="Create and persist a new emergency blood dispatch in the database"
          >
            {isCreating ? <Loader2 className="size-3.5 animate-spin" /> : <Zap className="size-3.5" />}
            <span>{tDelivery('activeDispatches')}</span>
          </button>
        </div>
      </div>

      {/* Direct Dispatcher / Hospital Contact Bar */}
      <div className="mb-4 grid grid-cols-2 gap-2 text-xs font-bold">
        <a
          href="tel:+914428178200"
          className="flex items-center justify-center gap-1.5 rounded-xl border border-border bg-card p-2.5 hover:bg-muted text-foreground transition-colors"
        >
          <Hospital className="size-3.5 text-coral" />
          <span>{tDelivery('contactDispatcher')}</span>
        </a>
        <a
          href="tel:+914428290200"
          className="flex items-center justify-center gap-1.5 rounded-xl border border-border bg-card p-2.5 hover:bg-muted text-foreground transition-colors"
        >
          <Hospital className="size-3.5 text-emerald-500" />
          <span>{tDelivery('contactIcu')}</span>
        </a>
      </div>

      {/* Fetch / Action Error Banner */}
      {(fetchError || actionError) && (
        <div
          role="alert"
          className="mb-4 flex items-start justify-between gap-3 rounded-2xl border border-red-500/30 bg-red-500/10 p-3 text-xs text-red-700 dark:text-red-300"
        >
          <div className="flex items-start gap-2">
            <AlertTriangle className="mt-0.5 size-4 shrink-0" />
            <span>{fetchError || actionError}</span>
          </div>
          {fetchError && (
            <button
              type="button"
              onClick={() => fetchDispatches()}
              className="shrink-0 rounded-lg bg-red-600 px-2.5 py-1 text-[11px] font-bold text-white hover:bg-red-700"
            >
              Retry
            </button>
          )}
        </div>
      )}

      {loading && dispatches.length === 0 ? (
        <div className="flex flex-col items-center rounded-3xl border bg-card px-6 py-12 text-center shadow-sm">
          <Loader2 className="size-7 animate-spin text-emerald-600" />
          <p className="mt-3 text-sm font-semibold text-muted-foreground">Loading persisted dispatches…</p>
        </div>
      ) : dispatches.length === 0 ? (
        <div className="flex flex-col items-center rounded-3xl border bg-card px-6 py-10 text-center shadow-sm">
          <div className="relative">
            <span className="grid size-16 place-items-center rounded-2xl bg-muted text-muted-foreground">
              <PackageCheck className="size-8" aria-hidden="true" />
            </span>
          </div>

          <h2 className="mt-4 text-xl font-bold">{tDelivery('completedDeliveries')}</h2>
          <p className="mt-1 max-w-sm text-sm text-muted-foreground">
            {fetchError ? 'Unable to load dispatches from the backend.' : tDelivery('tempOptimal')}
          </p>

          <button
            type="button"
            disabled={isCreating}
            onClick={handleCreateDispatch}
            className="mt-6 flex items-center gap-2 rounded-2xl bg-gradient-to-r from-emerald-600 to-teal-600 px-6 py-3.5 text-sm font-bold text-white shadow-md shadow-emerald-600/20 transition-all hover:from-emerald-700 hover:to-teal-700 active:scale-95 disabled:opacity-60"
          >
            {isCreating ? <Loader2 className="size-4 animate-spin" /> : <Zap className="size-4" />}
            {tDelivery('activeDispatches')}
          </button>
        </div>
      ) : (
        <div className="flex flex-col gap-4">
          {/* Dispatch Selector if multiple */}
          {dispatches.length > 1 && (
            <div className="no-scrollbar -mx-4 flex gap-2 overflow-x-auto px-4 sm:-mx-5 sm:px-5" role="radiogroup">
              {dispatches.map((item) => {
                const active = item.dispatch_id === selected?.dispatch_id
                const toSite = item.icu_id ? siteById(ICUS, item.icu_id) : undefined
                return (
                  <button
                    key={item.dispatch_id}
                    type="button"
                    role="radio"
                    aria-checked={active}
                    onClick={() => setSelectedId(item.dispatch_id)}
                    className={cn(
                      'flex shrink-0 items-center gap-2 rounded-full border px-3.5 py-1.5 text-xs font-bold transition-colors',
                      active
                        ? 'border-emerald-600 bg-emerald-600 text-white shadow-xs'
                        : 'border-border bg-card text-muted-foreground hover:border-emerald-500/50',
                    )}
                  >
                    <span className="rounded-md bg-white/20 px-1.5 py-0.5 text-[10px]">
                      {item.blood_group || 'O-'}
                    </span>
                    <span>{toSite?.short ?? item.destination_name ?? item.dispatch_id}</span>
                    {item.status === 'DELIVERED' && (
                      <CheckCircle2 className="size-3.5" />
                    )}
                    {item.cold_chain_alert && (
                      <AlertTriangle className="size-3.5 text-amber-300" />
                    )}
                  </button>
                )
              })}
            </div>
          )}

          {/* Active Job Card */}
          {selected && (
            <div className="relative overflow-hidden rounded-3xl border bg-card p-4 shadow-sm sm:p-5">
              <div className="flex items-start justify-between gap-3">
                <div className="flex items-center gap-3">
                  <span className="grid size-12 shrink-0 place-items-center rounded-2xl bg-coral-soft text-lg font-black text-coral-strong dark:text-coral">
                    {selected.blood_group || 'O-'}
                  </span>
                  <div>
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="text-xs font-extrabold uppercase tracking-wider text-emerald-600 dark:text-emerald-400">
                        {componentLabel}
                      </span>
                      <span className="rounded-full bg-muted px-2 py-0.5 text-[10px] font-bold text-muted-foreground">
                        {selected.dispatch_id}
                      </span>
                      <span
                        className={cn(
                          'rounded-full px-2 py-0.5 text-[10px] font-bold uppercase',
                          currentStage === 'delivered'
                            ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
                            : 'bg-sky-500/15 text-sky-700 dark:text-sky-300',
                        )}
                      >
                        {selected.status}
                      </span>
                    </div>
                    <p className="mt-0.5 text-base font-bold text-foreground">
                      {bankLabel} → {icuLabel}
                    </p>
                  </div>
                </div>

                <div className="text-right">
                  <span className="block text-xs text-muted-foreground">{tDelivery('liveRouteEta')}</span>
                  <span className="text-sm font-extrabold text-foreground">{distance.toFixed(1)} km</span>
                </div>
              </div>

              {/* Transit Stages Stepper */}
              <div className="mt-4 grid grid-cols-4 gap-1.5 rounded-2xl bg-muted/60 p-1.5 text-center text-[11px] font-bold">
                <div
                  className={cn(
                    'rounded-xl py-1.5 transition-colors truncate px-1',
                    currentStage === 'assigned' || currentProgress > 0
                      ? 'bg-card text-foreground shadow-xs'
                      : 'text-muted-foreground',
                  )}
                >
                  1. {tDelivery('stageAssigned')}
                </div>
                <div
                  className={cn(
                    'rounded-xl py-1.5 transition-colors truncate px-1',
                    currentStage === 'picked_up' || currentProgress >= 0.2
                      ? 'bg-card text-foreground shadow-xs'
                      : 'text-muted-foreground',
                  )}
                >
                  2. {tDelivery('stagePickedUp')}
                </div>
                <div
                  className={cn(
                    'rounded-xl py-1.5 transition-colors truncate px-1',
                    currentStage === 'in_transit' || currentProgress >= 0.5
                      ? 'bg-emerald-600 text-white shadow-xs'
                      : 'text-muted-foreground',
                  )}
                >
                  3. {tDelivery('stageInTransit')}
                </div>
                <div
                  className={cn(
                    'rounded-xl py-1.5 transition-colors truncate px-1',
                    currentStage === 'arrived' || currentStage === 'delivered' || currentProgress >= 1
                      ? 'bg-emerald-600 text-white shadow-xs'
                      : 'text-muted-foreground',
                  )}
                >
                  4. {currentStage === 'delivered' ? 'Delivered' : tDelivery('stageArrived')}
                </div>
              </div>

              {/* Speed & Progress Bar */}
              <div className="mt-4">
                <div className="flex items-center justify-between text-xs font-semibold text-muted-foreground">
                  <span className="flex items-center gap-1">
                    <Navigation className="size-3.5 text-emerald-500" />
                    <span>{tDelivery('liveRouteEta')}</span>
                  </span>
                  <span className="font-mono font-bold text-foreground">{Math.round(currentProgress * 100)}%</span>
                </div>
                <div className="mt-1.5 h-2.5 w-full overflow-hidden rounded-full bg-muted">
                  <div
                    className="h-full bg-gradient-to-r from-emerald-500 to-teal-500 transition-all duration-300"
                    style={{ width: `${Math.round(currentProgress * 100)}%` }}
                  />
                </div>
              </div>

              {/* Turn-by-Turn Full Navigation Launch Button */}
              <button
                type="button"
                onClick={() => setIsNavOpen(true)}
                className="mt-4 flex w-full items-center justify-center gap-2 rounded-2xl bg-gradient-to-r from-emerald-600 to-teal-600 py-3 text-sm font-extrabold text-white shadow-lg shadow-emerald-600/25 transition-all hover:from-emerald-700 hover:to-teal-700 active:scale-98 cursor-pointer"
              >
                <Navigation className="size-4 fill-white" />
                <span>{tDelivery('liveRouteEta')} (GPS)</span>
              </button>

              {/* Fast Action Buttons */}
              <div className="mt-2.5 grid grid-cols-2 gap-2">
                <button
                  type="button"
                  disabled={isSimulating || currentStage === 'delivered' || currentStage === 'cancelled'}
                  onClick={runFastSimulation}
                  className="flex items-center justify-center gap-1.5 rounded-2xl bg-neutral-800 py-2.5 text-xs font-bold text-neutral-200 border border-white/10 shadow-xs transition-all hover:bg-neutral-700 active:scale-95 disabled:opacity-50 cursor-pointer"
                >
                  {isSimulating ? (
                    <>
                      <Loader2 className="size-3.5 animate-spin" />
                      <span>{tDelivery('speedLabel')} ({currentSpeed} km/h)...</span>
                    </>
                  ) : (
                    <>
                      <Play className="size-3.5 fill-white" />
                      <span>{tDelivery('transitSimulation')}</span>
                    </>
                  )}
                </button>

                {currentStage === 'delivered' ? (
                  <div className="flex items-center justify-center gap-1.5 rounded-2xl bg-emerald-500/15 py-2.5 text-xs font-bold text-emerald-700 dark:text-emerald-300">
                    <CheckCircle2 className="size-3.5" />
                    <span>Handover Verified</span>
                  </div>
                ) : currentStage === 'arrived' ? (
                  <button
                    type="button"
                    disabled={isVerifying}
                    onClick={() => handleCompleteHandshake()}
                    className="flex items-center justify-center gap-1.5 rounded-2xl bg-coral-strong py-2.5 text-xs font-bold text-white shadow-xs transition-all hover:bg-coral active:scale-95 disabled:opacity-60 cursor-pointer"
                  >
                    {isVerifying ? <Loader2 className="size-3.5 animate-spin" /> : <CheckCircle2 className="size-3.5" />}
                    <span>{tDelivery('confirmDeliveryButton')}</span>
                  </button>
                ) : (
                  <button
                    type="button"
                    disabled={isUpdatingStatus || currentStage === 'cancelled'}
                    onClick={handleMarkArrived}
                    className="flex items-center justify-center gap-1.5 rounded-2xl border border-border bg-card py-2.5 text-xs font-bold text-foreground transition-all hover:bg-muted active:scale-95 disabled:opacity-50 cursor-pointer"
                  >
                    {isUpdatingStatus ? <Loader2 className="size-3.5 animate-spin" /> : <ArrowRight className="size-3.5" />}
                    <span>{tDelivery('stageArrived')}</span>
                  </button>
                )}
              </div>
            </div>
          )}

          {/* Live Telemetry HUD (backed by persisted SQL delivery_telemetry) */}
          <section className="grid grid-cols-3 gap-2">
            <div
              className={cn(
                'flex flex-col items-center justify-center rounded-2xl border p-3 text-center shadow-xs',
                isTempAlert
                  ? 'border-red-500/40 bg-red-500/10'
                  : 'bg-card',
              )}
            >
              <ThermometerSnowflake
                className={cn(
                  'size-4',
                  isTempAlert ? 'text-red-600 dark:text-red-400' : 'text-cyan-600 dark:text-cyan-400',
                )}
              />
              <span className="mt-1 text-xs font-bold text-foreground">{displayTemp}°C</span>
              <span
                className={cn(
                  'text-[10px]',
                  isTempAlert ? 'font-bold text-red-600 dark:text-red-400' : 'text-muted-foreground',
                )}
              >
                {isTempAlert ? 'CUSUM Alert' : tDelivery('tempOptimal')}
              </span>
            </div>

            <div className="flex flex-col items-center justify-center rounded-2xl border bg-card p-3 text-center shadow-xs">
              <Gauge className="size-4 text-emerald-600 dark:text-emerald-400" />
              <span className="mt-1 text-xs font-bold text-foreground">
                {currentSpeed > 0 ? `${currentSpeed} km/h` : 'Standby'}
              </span>
              <span className="text-[10px] text-muted-foreground">{tDelivery('speedLabel')}</span>
            </div>

            <div className="flex flex-col items-center justify-center rounded-2xl border bg-card p-3 text-center shadow-xs">
              <AlertTriangle
                className={cn(
                  'size-4',
                  isTempAlert ? 'text-red-600 dark:text-red-400' : 'text-emerald-600 dark:text-emerald-400',
                )}
              />
              <span className="mt-1 text-xs font-bold text-foreground">
                {readingsCount} {readingsCount === 1 ? 'log' : 'logs'}
              </span>
              <span className="text-[10px] text-muted-foreground">CUSUM {cusumScore}</span>
            </div>
          </section>

          {/* Security Handshake PIN Display & Verification */}
          {selected && (
            <section
              aria-labelledby="otp-card-title"
              className="relative overflow-hidden rounded-3xl bg-neutral-900 p-5 text-center text-white shadow-lg dark:bg-black"
            >
              <div className="flex items-center justify-between">
                <span id="otp-card-title" className="inline-flex items-center gap-1.5 text-xs font-semibold text-neutral-300">
                  <KeyRound className="size-3.5 text-emerald-400" />
                  <span>{tDelivery('deliveryOtp')}</span>
                </span>

                {pinAvailable && (
                  <button
                    type="button"
                    onClick={() => handleCopyPin(selected.delivery_otp)}
                    className="inline-flex items-center gap-1 rounded-lg bg-white/10 px-2 py-1 text-[11px] font-bold text-white transition-colors hover:bg-white/20 cursor-pointer"
                  >
                    {copiedPin ? <Check className="size-3 text-emerald-400" /> : <Copy className="size-3" />}
                    <span>{copiedPin ? tCommon('copied') : tCommon('copyPin')}</span>
                  </button>
                )}
              </div>

              {/* PIN Digits (shown only when backend returns unmasked dev/demo PIN) */}
              <div
                className="mt-3 flex justify-center gap-2.5"
                aria-label={pinAvailable ? `PIN ${selected.delivery_otp.split('').join(' ')}` : 'Masked PIN'}
              >
                {(selected.delivery_otp || '****')
                  .split('')
                  .map((digit, i) => (
                    <span
                      key={i}
                      className="grid h-14 w-12 place-items-center rounded-2xl bg-white/10 text-3xl font-extrabold tabular-nums tracking-wider text-emerald-300"
                    >
                      {digit}
                    </span>
                  ))}
              </div>

              <p className="mt-3 text-xs text-white/70">
                {tDelivery('enterOtpPlaceholder')} ({icuLabel}).
              </p>

              {currentStage !== 'delivered' && (
                <>
                  <input
                    type="text"
                    inputMode="numeric"
                    maxLength={4}
                    value={otpInput}
                    onChange={(e) => setOtpInput(e.target.value.replace(/\D/g, '').slice(0, 4))}
                    placeholder="Enter 4-digit OTP"
                    aria-label="Enter 4-digit hospital handshake OTP"
                    className="mt-3 w-full rounded-xl border border-white/15 bg-white/10 px-3 py-2.5 text-center text-base font-bold tracking-[0.4em] text-white placeholder:tracking-normal placeholder:text-white/40 focus:border-emerald-400 focus:outline-none"
                  />

                  <button
                    type="button"
                    disabled={isVerifying || otpInput.length !== 4}
                    onClick={() => handleCompleteHandshake()}
                    className="mt-3 inline-flex w-full items-center justify-center gap-2 rounded-2xl bg-gradient-to-r from-emerald-500 to-teal-500 py-3 text-sm font-bold text-white shadow-md transition-all hover:from-emerald-600 hover:to-teal-600 active:scale-98 disabled:opacity-50 cursor-pointer"
                  >
                    {isVerifying ? <Loader2 className="size-4 animate-spin" /> : <CheckCircle2 className="size-4" />}
                    <span>{tDelivery('confirmDeliveryButton')}</span>
                  </button>
                </>
              )}

              {currentStage === 'delivered' && (
                <div className="mt-4 inline-flex w-full items-center justify-center gap-2 rounded-2xl bg-emerald-500/20 py-3 text-sm font-bold text-emerald-300">
                  <CheckCircle2 className="size-4" />
                  <span>Delivery Verified & Persisted</span>
                </div>
              )}
            </section>
          )}

          {/* Interactive Live Route Map with Moving Courier Rider */}
          {selected && (
            <section
              aria-labelledby="driver-route-title"
              className="overflow-hidden rounded-3xl border bg-card shadow-sm"
            >
              <div className="flex items-center justify-between p-4">
                <div>
                  <h2 id="driver-route-title" className="text-base font-bold text-foreground">
                    {tDelivery('liveRouteEta')}
                  </h2>
                  <p className="text-xs text-muted-foreground">
                    {bankLabel} ({tDelivery('pickupLocation')}) → {icuLabel} ({tDelivery('dropoffLocation')})
                  </p>
                </div>

                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    onClick={() => setIsNavOpen(true)}
                    className="inline-flex items-center gap-1 rounded-xl bg-emerald-600 px-2.5 py-1 text-xs font-bold text-white shadow-xs hover:bg-emerald-700 active:scale-95 cursor-pointer"
                  >
                    <Navigation className="size-3 fill-white" />
                    <span>Open Nav</span>
                  </button>

                  <span className="inline-flex items-center gap-1 rounded-full bg-emerald-500/10 px-2.5 py-1 text-[11px] font-bold text-emerald-600 dark:text-emerald-400">
                    <Siren className="size-3 animate-pulse" />
                    Green Corridor
                  </span>
                </div>
              </div>

              <div className="h-64 border-t">
                <RouteMap
                  from={{ position: bankPosition, label: `${tDelivery('pickupLocation')} · ${bankLabel}`, kind: 'bank' }}
                  to={{ position: icuPosition, label: `${tDelivery('dropoffLocation')} · ${icuLabel}`, kind: 'icu' }}
                  color="#10b981"
                  progress={currentProgress}
                  onStartNavigation={() => setIsNavOpen(true)}
                />
              </div>
            </section>
          )}
        </div>
      )}

      {/* Full-Screen Google Maps Turn-by-Turn Navigation Experience */}
      {isNavOpen && selected && (
        <NavigationScreen
          origin={{
            name: bankFullName,
            short: bankLabel,
            position: bankPosition,
            type: 'bank',
          }}
          destination={{
            name: icuFullName,
            short: icuLabel,
            position: icuPosition,
            type: 'hospital',
          }}
          deliveryDetails={{
            requestId: selected.dispatch_id,
            bloodGroup: selected.blood_group || 'O-',
            component: componentLabel,
            units: selected.units ?? 1,
            lockId: selected.dispatch_id,
            isGreenCorridor: true,
            courierName: 'Swift Rider #42',
          }}
          onClose={() => setIsNavOpen(false)}
          onCompleteDelivery={() => {
            setIsNavOpen(false)
            if (pinAvailable && !otpInput) {
              setOtpInput(selected.delivery_otp)
            }
          }}
        />
      )}
    </div>
  )
}
