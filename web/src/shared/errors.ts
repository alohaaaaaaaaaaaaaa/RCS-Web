import { useI18n } from '../i18n'
import { HttpError } from './http'

function detailOf(detail: unknown): string {
  if (Array.isArray(detail)) {
    return detail.map((item) => detailOf(item)).filter(Boolean).join('；')
  }
  if (detail && typeof detail === 'object') {
    if ('msg' in detail) return detailOf(detail.msg)
    if ('message' in detail) return detailOf(detail.message)
  }
  if (typeof detail !== 'string' || detail.trim().startsWith('<')) return ''
  return detail.length > 200 ? `${detail.slice(0, 200)}…` : detail
}

export function friendlyError(e: unknown): string {
  const { t } = useI18n()
  if (e instanceof DOMException && e.name === 'TimeoutError') return t('errors.timeout')
  if (!(e instanceof HttpError)) {
    const raw = e instanceof Error ? e.message : String(e)
    if (/Failed to fetch|NetworkError|Load failed/i.test(raw)) return t('errors.network')
    return raw
  }
  const { status } = e
  const detail = detailOf(e.detail)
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
      return detail || `HTTP ${status}`
  }
}
