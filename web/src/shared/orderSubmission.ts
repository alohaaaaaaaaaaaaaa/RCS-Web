// 单站、多站、让行共用同一建单协议。断网后再次提交相同任务时沿用原键，
// 新的成功提交才结束本次意图。sessionStorage 按操作员和标签页隔离。
import { useI18n } from '../i18n'
import { session } from './auth'
import { friendlyError } from './errors'
import { HttpError, request } from './http'

export interface CreatedOrder {
  id: string
  name: string
  intendedVehicle?: string
  reused?: boolean
  dispatch_pending?: boolean
}

const pending = new Map<string, string>()

function attemptKey(signature: string): string {
  let key = pending.get(signature)
  try {
    key ??= sessionStorage.getItem(signature) ?? undefined
  } catch { /* 禁用浏览器存储时仍可在当前页面重试 */ }
  if (!key) {
    // 内网 HTTP 也支持 getRandomValues，randomUUID 仅适用于安全上下文。
    key = Array.from(crypto.getRandomValues(new Uint8Array(16)), (n) => n.toString(16).padStart(2, '0')).join('')
    try { sessionStorage.setItem(signature, key) } catch { /* 使用内存 */ }
  }
  pending.set(signature, key)
  return key
}

export async function submitOrder(
  destinations: { locationName: string; operation: string }[],
  intendedVehicle?: string,
  yieldOrder = false,
): Promise<CreatedOrder> {
  const signature = 'rcs_order:' + JSON.stringify([
    session.username, intendedVehicle || null, yieldOrder, destinations.map((d) => [d.locationName, d.operation]),
  ])
  const key = attemptKey(signature)
  try {
    const result = await request<CreatedOrder>('/orders', {
      method: 'POST',
      body: JSON.stringify({
        idempotency_key: key,
        destinations,
        ...(intendedVehicle ? { intendedVehicle } : {}),
        ...(yieldOrder ? { name: `Yield-${key}` } : {}),
      }),
    })
    forgetAttempt(signature)
    return result
  } catch (error) {
    if (isRejected(error)) forgetAttempt(signature)
    throw error
  }
}

function isRejected(error: unknown): boolean {
  return error instanceof HttpError && ['FAILED', 'WITHDRAWN'].includes(error.headers.get('X-Order-State') ?? '')
}

function forgetAttempt(signature: string) {
  pending.delete(signature)
  try { sessionStorage.removeItem(signature) } catch { /* 使用内存 */ }
}

export function orderNotice(order: CreatedOrder): string {
  const { t } = useI18n()
  if (order.dispatch_pending) return t('orders.dispatchPending', { name: order.name })
  if (order.reused) return t('orders.alreadyCreated', { name: order.name })
  return ''
}

export function orderFailure(e: unknown): string {
  const { t } = useI18n()
  const err = friendlyError(e)
  // 没收到明确的拒绝时，不能断言车辆没有执行。
  if (e instanceof HttpError && e.headers.get('X-Order-State') === 'WITHDRAWING') return t('orders.withdrawHint')
  if (isRejected(e)) return t('orders.taskSendFailed', { err })
  if (e instanceof HttpError && e.status < 500 && e.headers.get('X-Order-State') !== 'RECONCILING') {
    return t('orders.taskSendFailed', { err })
  }
  return t('orders.uncertain', { err })
}
