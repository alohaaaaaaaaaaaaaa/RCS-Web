import { useI18n } from '../i18n'

// 把接口错误翻译成用户能看懂、知道下一步怎么做的一句话。
// shared/http.ts 抛出的错误格式为 "<status> <body>"，body 可能是 FastAPI 的 {"detail": ...}。

function detailOf(body: string): string {
  const text = body.trim()
  if (!text) return ''
  try {
    const data = JSON.parse(text) as { detail?: unknown; message?: unknown }
    const d = data.detail ?? data.message
    if (typeof d === 'string') return d
    if (Array.isArray(d)) {
      return d
        .map((item) => (item && typeof item === 'object' && 'msg' in item ? String((item as { msg: unknown }).msg) : String(item)))
        .join('；')
    }
  } catch {
    /* 不是 JSON，按纯文本处理 */
  }
  return text.length > 120 ? `${text.slice(0, 120)}…` : text
}

export function friendlyError(e: unknown): string {
  const { t } = useI18n()
  const raw = String(e instanceof Error ? e.message : e).replace(/^Error:\s*/, '')
  if (/Failed to fetch|NetworkError|Load failed/i.test(raw)) return t('errors.network')
  if (raw.includes('登录已过期')) return t('errors.expired')
  const m = /^(\d{3})\s*([\s\S]*)$/.exec(raw)
  if (!m) return raw
  const status = Number(m[1])
  const detail = detailOf(m[2])
  switch (status) {
    case 400:
      return detail || t('errors.badRequest')
    case 401:
      return t('errors.expired')
    case 403:
      return detail ? t('errors.forbiddenPrefix', { detail }) : t('errors.forbidden')
    case 404:
      return detail || t('errors.notFound')
    case 409:
      return detail || t('errors.conflict')
    case 422:
      return detail ? t('errors.unprocessablePrefix', { detail }) : t('errors.unprocessable')
    default:
      if (status >= 500) return detail ? t('errors.serverPrefix', { status, detail }) : t('errors.server', { status })
      return detail || raw
  }
}
