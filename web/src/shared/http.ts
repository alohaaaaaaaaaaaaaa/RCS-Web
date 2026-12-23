// 统一 HTTP 客户端。会话结束、页面切换、请求超时均可中止请求及响应体读取。
import { clearSession, LOGOUT_KEY, session, sessionSignal } from './session'

interface RequestOptions extends RequestInit {
  timeoutMs?: number
}

export class HttpError extends Error {
  readonly detail: unknown
  readonly code?: string
  readonly state?: string
  constructor(readonly status: number, readonly body: string, readonly headers: Headers) {
    super(`${status} ${body}`)
    this.name = 'HttpError'
    try {
      const data = JSON.parse(body)
      if (typeof data?.code === 'string') this.code = data.code
      if (typeof data?.state === 'string') this.state = data.state
      this.detail = data?.detail ?? data?.message ?? data
    } catch {
      this.detail = body
    }
  }
}

const REFRESH_MARK = 'rcs_cookie_generation'
let refreshPromise: { signal: AbortSignal; promise: Promise<void> } | undefined

/** 同一会话的并发 401 共享一次续期，单个页面离开不影响其他页面。 */
function refreshOnce(signal: AbortSignal, generation: string | null): Promise<void> {
  if (refreshPromise?.signal === signal) return refreshPromise.promise
  const rotate = async () => {
    signal.throwIfAborted()
    if (localStorage.getItem(LOGOUT_KEY)) throw new DOMException('Signed out', 'AbortError')
    // 另一个标签页或同页的其他请求已经成功换过 Cookie 时，直接重试原请求。
    if (localStorage.getItem(REFRESH_MARK) !== generation) return
    await request<void>('/auth/refresh', { method: 'POST', timeoutMs: 15000, signal }, false)
    localStorage.setItem(REFRESH_MARK, String(Date.now()))
  }
  const pending = navigator.locks
    ? navigator.locks.request('rcs-refresh', { signal }, rotate)
    : rotate()
  const promise = pending.finally(() => {
    if (refreshPromise?.signal === signal) refreshPromise = undefined
  })
  refreshPromise = { signal, promise }
  return promise
}

// 续期由多个页面共享。调用方可立即取消等待，续期本身只随会话结束而取消。
function waitForRefresh(promise: Promise<void>, signal: AbortSignal) {
  return new Promise<void>((resolve, reject) => {
    const stop = () => reject(signal.reason)
    if (signal.aborted) stop()
    else signal.addEventListener('abort', stop, { once: true })
    promise.then(resolve, reject).finally(() => signal.removeEventListener('abort', stop))
  })
}

async function send<T>(
  path: string,
  init: RequestOptions,
  authenticated: boolean,
  read: (response: Response) => Promise<T>,
): Promise<T> {
  const { timeoutMs, ...options } = init
  const lifetime = sessionSignal()
  const generation = localStorage.getItem(REFRESH_MARK)
  if (authenticated && ((session.ready && !session.loggedIn) || localStorage.getItem(LOGOUT_KEY))) {
    throw new DOMException('Signed out', 'AbortError')
  }
  const headers = new Headers(options.headers)
  if (typeof options.body === 'string' && !headers.has('Content-Type')) headers.set('Content-Type', 'application/json')
  const timeout = new AbortController()
  const signals = [timeout.signal]
  if (options.signal) signals.push(options.signal)
  if (authenticated) signals.push(lifetime)
  const signal = AbortSignal.any(signals)
  const duration = timeoutMs ?? (options.method && options.method !== 'GET' ? 90000 : 15000)
  const timer = window.setTimeout(() => timeout.abort(new DOMException('Timed out', 'TimeoutError')), duration)
  const fetchOnce = () => fetch('/api' + path, { ...options, headers, signal })
  try {
    let response = await fetchOnce()
    if (authenticated && response.status === 401) {
      await response.body?.cancel()
      try {
        await waitForRefresh(refreshOnce(lifetime, generation), signal)
      } catch (error) {
        if (!lifetime.aborted && error instanceof HttpError && [401, 403].includes(error.status)) clearSession()
        throw error
      }
      signal.throwIfAborted()
      response = await fetchOnce()
    }
    if (!response.ok) {
      const error = new HttpError(response.status, await response.text(), response.headers)
      if (authenticated && response.status === 401 && !lifetime.aborted) clearSession()
      throw error
    }
    return await read(response)
  } finally {
    window.clearTimeout(timer)
  }
}

export function request<T>(path: string, init: RequestOptions = {}, authenticated = true): Promise<T> {
  return send(path, init, authenticated, async (response) => {
    const raw = await response.text()
    return (raw ? JSON.parse(raw) : undefined) as T
  })
}

export function requestBlob(path: string, init: RequestOptions = {}): Promise<Blob> {
  return send(path, init, true, (response) => response.blob())
}

export async function openEventSource(signal?: AbortSignal): Promise<EventSource> {
  const data = await request<{ ticket: string }>('/realtime/ticket', { method: 'POST', signal, timeoutMs: 15000 })
  signal?.throwIfAborted()
  return new EventSource(`/api/events?ticket=${encodeURIComponent(data.ticket)}`)
}
