// 统一 HTTP 客户端（ADR-014）：鉴权 + 401 单飞刷新重试 + 登出回调 + SSE 票据
import { clearTokens } from './auth'

type UnauthorizedHandler = () => void
let onUnauthorized: UnauthorizedHandler | null = null

/** 刷新失败/被吊销时的回调（页面据此回到登录态）。 */
export function setUnauthorizedHandler(fn: UnauthorizedHandler): void {
  onUnauthorized = fn
}

let refreshPromise: Promise<boolean> | null = null

async function doRefresh(): Promise<boolean> {
  try {
    // refresh 令牌在 httpOnly cookie 里，同源 fetch 会自动带上
    const res = await fetch('/api/auth/refresh', { method: 'POST' })
    return res.ok
  } catch {
    return false
  }
}

/** 单飞刷新：并发多个 401 只触发一次 /auth/refresh。 */
function refreshOnce(): Promise<boolean> {
  if (!refreshPromise) {
    refreshPromise = doRefresh().finally(() => {
      refreshPromise = null
    })
  }
  return refreshPromise
}

/**
 * 统一请求：自动带 access token；401 时刷新一次并重试；仍失败触发登出回调。
 * path 不带 /api 前缀。
 */
async function authenticatedFetch(
  path: string,
  init: RequestInit = {},
  retry = true,
): Promise<Response> {
  const doFetch = () => {
    const headers: Record<string, string> = {
      ...(init.headers as Record<string, string> | undefined),
    }
    // 鉴权走 httpOnly cookie（同源 fetch 自动携带），不再往 header 塞 JWT
    // JSON 字符串体自动补 Content-Type（否则 fetch 用 text/plain → FastAPI pydantic 422；
    // 此前 login 等"手解 json"的端点侥幸可用，模板/批量/用户等模型端点全被拒）
    if (typeof init.body === 'string' && !headers['Content-Type']) {
      headers['Content-Type'] = 'application/json'
    }
    return fetch('/api' + path, { ...init, headers })
  }

  let res = await doFetch()
  if (res.status === 401 && retry) {
    const ok = await refreshOnce()
    if (ok) {
      res = await doFetch()
    } else {
      clearTokens()
      onUnauthorized?.()
      throw new Error('登录已过期，请重新登录')
    }
  }
  return res
}

export class HttpError extends Error {
  constructor(readonly status: number, body: string, readonly headers: Headers) {
    super(`${status} ${body}`)
  }
}

export async function request<T>(
  path: string,
  init: RequestInit = {},
  retry = true,
): Promise<T> {
  const res = await authenticatedFetch(path, init, retry)
  if (!res.ok) throw new HttpError(res.status, await res.text(), res.headers)
  if (res.status === 204) return undefined as T
  const raw = await res.text()
  return (raw ? JSON.parse(raw) : undefined) as T
}

/** 下载需要鉴权的二进制资源（底图）。 */
export async function requestBlob(
  path: string,
  init: RequestInit = {},
  retry = true,
): Promise<Blob> {
  const res = await authenticatedFetch(path, init, retry)
  if (!res.ok) throw new HttpError(res.status, await res.text(), res.headers)
  return res.blob()
}

/** 换短时票据后建立 SSE（长期令牌不进查询串，ADR-016）。 */
export async function openEventSource(): Promise<EventSource> {
  const data = await request<{ ticket: string }>('/realtime/ticket', { method: 'POST' })
  return new EventSource(`/api/events?ticket=${encodeURIComponent(data.ticket)}`)
}
