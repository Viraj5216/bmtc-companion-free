export const API_URL = (import.meta.env.VITE_API_URL || 'http://127.0.0.1:8000').replace(/\/$/, '')

export class ApiError extends Error {
  status: number
  detail: unknown
  constructor(status: number, detail: unknown) {
    super(typeof detail === 'string' ? detail : 'The BMTC service could not complete this request.')
    this.status = status
    this.detail = detail
  }
}

export async function api<T>(path: string, init: RequestInit = {}, timeout = 12_000): Promise<T> {
  const controller = new AbortController()
  const upstreamSignal = init.signal
  const abortFromCaller = () => controller.abort()
  if (upstreamSignal?.aborted) controller.abort()
  else upstreamSignal?.addEventListener('abort', abortFromCaller, { once: true })
  const timer = window.setTimeout(() => controller.abort(), timeout)
  try {
    const response = await fetch(`${API_URL}${path}`, {
      ...init,
      headers: { Accept: 'application/json', ...(init.body ? { 'Content-Type': 'application/json' } : {}), ...init.headers },
      signal: controller.signal,
    })
    const body = await response.json().catch(() => ({}))
    if (!response.ok) {
      throw new ApiError(response.status, body?.detail ?? body?.error ?? 'The request could not be completed.')
    }
    return body as T
  } catch (error) {
    if (error instanceof ApiError) throw error
    if (error instanceof DOMException && error.name === 'AbortError') throw new Error('The request took too long. Please try again.')
    throw new Error('Could not reach the BMTC service. Check that the API is running and try again.')
  } finally {
    window.clearTimeout(timer)
    upstreamSignal?.removeEventListener('abort', abortFromCaller)
  }
}

export const jsonPost = (body: unknown): RequestInit => ({ method: 'POST', body: JSON.stringify(body) })
