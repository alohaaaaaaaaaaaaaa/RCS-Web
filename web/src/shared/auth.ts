// 共享认证工具：令牌只放在 httpOnly cookie 里（JS 读不到），本文件只管登录态。
import { reactive } from 'vue'

const USER_KEY = 'otw_user'
// 旧版本把 token 存在 localStorage；启动时清掉遗留
const LEGACY_KEYS = ['otw_token', 'otw_refresh']

export const session = reactive({
  loggedIn: false,
  // /auth/me 回来之前不要先渲染登录门卡（否则刷新会闪一下登录页）
  ready: false,
  username: localStorage.getItem(USER_KEY) ?? '',
})

/** 仅用于各视图“是否已登录”的判断（不是真令牌）。 */
export function getToken(): string | null {
  return session.loggedIn ? 'cookie' : null
}

export function clearTokens(): void {
  localStorage.removeItem(USER_KEY)
  for (const k of LEGACY_KEYS) localStorage.removeItem(k)
  session.loggedIn = false
  session.username = ''
}

export function setSessionUser(username: string): void {
  localStorage.setItem(USER_KEY, username)
  session.username = username
}

/** 页面加载时用 cookie 问一次 /auth/me，决定是否已登录。 */
export async function initSession(): Promise<void> {
  for (const k of LEGACY_KEYS) localStorage.removeItem(k)
  try {
    const res = await fetch('/api/auth/me')
    if (res.ok) {
      const me = (await res.json()) as { username?: string; display_name?: string }
      session.loggedIn = true
      if (me.username) setSessionUser(me.username)
    } else {
      session.loggedIn = false
    }
  } catch {
    /* 离线时保持未登录 */
  }
  // /auth/me 回来之前 App 先显示空白占位，避免闪一下登录页（可能 cookie 已登录）
  session.ready = true
}

/** Revoke the refresh cookie server-side, then clear local state. */
export async function endSession(): Promise<void> {
  try {
    await fetch('/api/auth/logout', { method: 'POST' })
  } catch {
    /* offline: still clear the local session */
  }
  clearTokens()
}

export async function login(username: string, password: string): Promise<void> {
  const res = await fetch('/api/auth/login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username, password }),
  })
  if (!res.ok) throw new Error(`${res.status} ${await res.text()}`)
  // 令牌在 Set-Cookie 里（httpOnly），这里只认状态
  session.loggedIn = true
  session.ready = true
  setSessionUser(username)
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
