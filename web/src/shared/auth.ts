import { request } from './http'
import { clearSession, LOGOUT_KEY, session, sessionSignal } from './session'

export { session }

/** 仅用于各视图“是否已登录”的判断（不是真令牌）。 */
export function getToken(): string | null {
  return session.loggedIn ? 'cookie' : null
}

export async function initSession(): Promise<void> {
  for (const key of ['otw_token', 'otw_refresh', 'otw_user']) localStorage.removeItem(key)
  try {
    if (localStorage.getItem(LOGOUT_KEY)) return
    // 仅在访问令牌自然过期时尝试一次续期。主动退出后须重新输入账号密码。
    const me = await request<{ username: string }>('/auth/me')
    if (localStorage.getItem(LOGOUT_KEY)) return
    session.username = me.username
    session.loggedIn = true
  } catch {
    clearSession()
  } finally {
    session.ready = true
  }
}

export async function endSession(): Promise<void> {
  if (session.ending) return
  session.ending = true
  clearSession()
  session.logoutUnconfirmed = true
  localStorage.setItem(LOGOUT_KEY, 'pending')
  try {
    await request('/auth/logout', { method: 'POST', timeoutMs: 15000 }, false)
    if (localStorage.getItem(LOGOUT_KEY) === 'pending') localStorage.setItem(LOGOUT_KEY, 'done')
    session.logoutUnconfirmed = false
  } catch {
    // 离线或撤销失败时，保留提示与本机退出标记，允许用户重试服务端注销。
  } finally {
    session.ending = false
  }
}

export async function login(username: string, password: string): Promise<void> {
  const signal = sessionSignal()
  await request('/auth/login', {
    method: 'POST', signal, timeoutMs: 15000,
    body: JSON.stringify({ username, password }),
  }, false)
  signal.throwIfAborted()
  localStorage.removeItem(LOGOUT_KEY)
  session.logoutUnconfirmed = false
  session.username = username
  session.loggedIn = true
  session.ready = true
}

export async function bootstrap(
  username: string,
  password: string,
  siteCode: string,
  siteName: string,
  token: string,
): Promise<{ site_id: string | null }> {
  return request('/auth/bootstrap', {
    method: 'POST',
    body: JSON.stringify({
      site_code: siteCode,
      site_name: siteName,
      admin_username: username,
      admin_password: password,
      token,
    }),
  }, false)
}
