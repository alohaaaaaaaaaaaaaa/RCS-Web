// 共享认证工具：令牌存取（access + refresh）、登录、引导
// session：全局响应式登录态。登录门卡由 App 外壳统一渲染，各视图只在已登录时挂载。
import { reactive } from 'vue'

const TOKEN_KEY = 'otw_token'
const REFRESH_KEY = 'otw_refresh'
const USER_KEY = 'otw_user'

export const session = reactive({
  loggedIn: Boolean(localStorage.getItem(TOKEN_KEY)),
  username: localStorage.getItem(USER_KEY) ?? '',
})

export function getToken(): string | null {
  return localStorage.getItem(TOKEN_KEY)
}

export function setToken(t: string | null): void {
  if (t) localStorage.setItem(TOKEN_KEY, t)
  else localStorage.removeItem(TOKEN_KEY)
  session.loggedIn = Boolean(t)
}

export function getRefreshToken(): string | null {
  return localStorage.getItem(REFRESH_KEY)
}

export function setTokens(access: string, refresh: string): void {
  localStorage.setItem(TOKEN_KEY, access)
  localStorage.setItem(REFRESH_KEY, refresh)
  session.loggedIn = true
}

export function clearTokens(): void {
  localStorage.removeItem(TOKEN_KEY)
  localStorage.removeItem(REFRESH_KEY)
  localStorage.removeItem(USER_KEY)
  session.loggedIn = false
  session.username = ''
}

export function setSessionUser(username: string): void {
  localStorage.setItem(USER_KEY, username)
  session.username = username
}

/** Revoke the refresh token server-side, then clear local credentials. */
export async function endSession(): Promise<void> {
  const refresh = getRefreshToken()
  if (refresh) {
    try {
      await fetch('/api/auth/logout', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ refresh_token: refresh }),
      })
    } catch {
      /* offline: still clear the local session */
    }
  }
  clearTokens()
}

export async function login(username: string, password: string): Promise<string> {
  const res = await fetch('/api/auth/login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username, password }),
  })
  if (!res.ok) throw new Error(`${res.status} ${await res.text()}`)
  const data = (await res.json()) as { access_token: string; refresh_token: string }
  setTokens(data.access_token, data.refresh_token)
  setSessionUser(username)
  return data.access_token
}

export async function bootstrap(
  username: string,
  password: string,
  siteCode = 'site-001',
  siteName = 'Demo Site',
  token = '',
): Promise<{ site_id: string | null }> {
  const res = await fetch('/api/auth/bootstrap', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      site_code: siteCode,
      site_name: siteName,
      admin_username: username,
      admin_password: password,
      token,
    }),
  })
  if (!res.ok) throw new Error(`${res.status} ${await res.text()}`)
  return res.json()
}
