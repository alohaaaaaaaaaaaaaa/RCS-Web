// Cookie 由服务端管理。浏览器只保留主动退出标记，防止断网退出后刷新页面恢复旧账号。
import { reactive } from 'vue'

export const LOGOUT_KEY = 'rcs_signed_out'
export const session = reactive({
  loggedIn: false,
  ready: false,
  ending: false,
  logoutUnconfirmed: localStorage.getItem(LOGOUT_KEY) === 'pending',
  username: '',
})

let lifetime = new AbortController()
export function sessionSignal() {
  return lifetime.signal
}

export function clearSession() {
  lifetime.abort()
  lifetime = new AbortController()
  session.loggedIn = false
  session.username = ''
}

window.addEventListener('storage', (event) => {
  if (event.key !== LOGOUT_KEY) return
  session.logoutUnconfirmed = event.newValue === 'pending'
  if (event.newValue) clearSession()
})
