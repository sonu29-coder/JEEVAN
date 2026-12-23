import { getActiveLocale } from './i18n'

export const API_BASE = process.env.NEXT_PUBLIC_API_URL || '/api'

export interface ApiResult<T> {
  ok: boolean
  status: number
  data: T | null
  simulated: boolean
}

export interface SimulatedResponse<T> {
  status: number
  data: T
}

/**
 * POSTs to the JEEVAN backend.
 * - Real HTTP responses (including 401/403/409/429/5xx) are ALWAYS returned honestly
 *   so security rejections, rate limits, and database errors are never masked as success.
 * - Only when the backend is genuinely unreachable (network/offline/timeout in non-production
 *   hosted previews) does the provided simulator run, flagged with `simulated: true`.
 */
export async function postToGrid<T>(
  path: string,
  body: unknown,
  simulate: () => SimulatedResponse<T>,
  auth?: { token: string; authorized: boolean },
): Promise<ApiResult<T>> {
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    'X-User-Language': getActiveLocale(),
  }
  if (auth) headers.Authorization = `Bearer ${auth.token}`

  // Mirror the backend's RBAC check so unauthorized roles get a 403 even when the API is offline.
  if (auth && !auth.authorized) {
    await new Promise((resolve) => setTimeout(resolve, 450))
    const data = { detail: `Forbidden: insufficient role permissions for ${path}` } as unknown as T
    return { ok: false, status: 403, data, simulated: true }
  }

  try {
    const res = await fetch(`${API_BASE}${path}`, {
      method: 'POST',
      headers,
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(8000),
    })

    const data = (await res.json().catch(() => null)) as T | null
    return { ok: res.ok, status: res.status, data, simulated: false }
  } catch {
    // Only fall back to simulated responses outside production to avoid masking outages
    if (process.env.NODE_ENV === 'production') {
      return {
        ok: false,
        status: 503,
        data: { detail: 'Backend service is temporarily unreachable. Please retry.' } as unknown as T,
        simulated: false,
      }
    }
    await new Promise((resolve) => setTimeout(resolve, 500))
    const sim = simulate()
    return { ok: sim.status >= 200 && sim.status < 300, status: sim.status, data: sim.data, simulated: true }
  }
}

export function extractDetail(data: unknown, fallback: string) {
  if (data && typeof data === 'object' && 'detail' in data && typeof data.detail === 'string') {
    return data.detail
  }
  return fallback
}
