import type { OrderState, VehicleState } from '../monitor/api'
import type { WithdrawalResult } from './bff'
import { useI18n } from '../i18n'

/** 前端异常提示阈值；后端 stall 告警仍按自己的策略执行。 */
export const STALL_WARN_SECONDS = 60
/** 下一步目标点被占后，连续观察多久才把“等待”升级为“受阻”。 */
export const BLOCK_CONFIRM_MS = 15000

const QUEUED_ORDER_STATES = ['RAW', 'ACTIVE', 'DISPATCHABLE']
export const ACTIVE_ORDER_STATES = [...QUEUED_ORDER_STATES, 'BEING_PROCESSED']
export const TERMINAL_ORDER_STATES = ['FINISHED', 'WITHDRAWN', 'FAILED', 'UNROUTABLE']
export const FAILED_ORDER_STATES = ['FAILED', 'UNROUTABLE']

export type OrderCategory = 'active' | 'abnormal' | 'withdrawn' | 'finished'

/** 账本把内核的 RAW 和 ACTIVE 统一记作 CREATED。 */
export function isQueuedOrder(state: string): boolean {
  return state === 'CREATED' || QUEUED_ORDER_STATES.includes(state)
}

export function orderVehicleLabel(state: string, vehicle?: string | null, intended?: string | null): string {
  const { t } = useI18n()
  if (isQueuedOrder(state)) {
    if (intended && (!vehicle || vehicle === intended)) return t('orders.requestedVehicle', { vehicle: intended })
    return vehicle || t('orders.waitingVehicle')
  }
  return vehicle || '—'
}

export interface OrderInsight {
  category: OrderCategory
  ageSeconds: number
  stalled: boolean
  reason: string
  destination: string
}

/**
 * 内核把“已撤单”最终落成 FAILED；BFF 账本保留 WITHDRAWN。
 * 前端以账本为准，避免把操作员撤销显示成执行失败。
 */
export function applyLedgerState(
  order: OrderState,
  ledgerStates?: Record<string, string>,
  previous?: OrderState,
): OrderState {
  if (ledgerStates?.[order.name] === 'WITHDRAWING') return { ...order, state: 'WITHDRAWING' }
  if (ledgerStates?.[order.name] === 'WITHDRAWN' && order.state !== 'FINISHED') {
    return { ...order, state: 'WITHDRAWN' }
  }
  if (order.state === 'BEING_PROCESSED') {
    return { ...order, lastProgressAt: progressTime(order, previous) }
  }
  return order
}

export function withdrawalConfirmed(result: WithdrawalResult): boolean {
  return result.ok && !result.pending && result.state === 'WITHDRAWN'
}

export function withdrawalNotice(name: string, result: WithdrawalResult): string {
  return useI18n().t(withdrawalConfirmed(result) ? 'orders.withdrawDone' : 'orders.withdrawPending', { name })
}

export interface BlockedStep {
  sourcePoint: string
  destinationPoint: string
  blocker: VehicleState
}

type DriveOrder = NonNullable<OrderState['driveOrders']>[number]

/** 当前正在执行的那一段（多站任务每站一段）；结束后停在最后一段 */
export function currentDriveIndex(order: OrderState): number {
  const n = order.driveOrders?.length ?? 0
  if (!n) return 0
  const i = order.currentDriveOrderIndex
  if (typeof i === 'number' && i >= 0) return Math.min(i, n - 1)
  return 0
}
export function currentDrive(order: OrderState): DriveOrder | undefined {
  return order.driveOrders?.[currentDriveIndex(order)]
}

/** 每一站：库位、操作、状态（已到 / 正在去 / 待去） */
export interface OrderStopProgress {
  location: string
  operation: string
  status: 'done' | 'current' | 'pending'
}
export function orderStops(order: OrderState): OrderStopProgress[] {
  const cur = currentDriveIndex(order)
  const finished = order.state === 'FINISHED'
  return (order.driveOrders ?? []).map((d, i) => ({
    location: d.destination?.destination ?? '',
    operation: d.destination?.operation ?? 'NOP',
    status: finished || i < cur || d.state === 'FINISHED' ? 'done' : i === cur ? 'current' : 'pending',
  }))
}

/** 剩余路线：当前段剩下的步 + 之后各段的全部步 */
export function remainingSteps(order: OrderState): { sourcePoint?: string; destinationPoint?: string }[] {
  const drives = order.driveOrders ?? []
  const cur = currentDriveIndex(order)
  const out: { sourcePoint?: string; destinationPoint?: string }[] = []
  drives.forEach((d, i) => {
    if (i < cur) return
    const steps = d.route?.steps ?? []
    const from = i === cur ? Math.max(0, order.currentRouteStepIndex ?? 0) : 0
    out.push(...steps.slice(from))
  })
  return out
}

/** 只返回车辆当前真正要进入的下一步，不扫未来路线。 */
export function nextRouteStep(
  order: OrderState,
  vehicle: VehicleState,
): { sourcePoint?: string; destinationPoint?: string } | null {
  const steps = currentDrive(order)?.route?.steps ?? []
  if (!steps.length) return null
  const index = order.currentRouteStepIndex
  if (typeof index === 'number' && index >= 0 && index < steps.length) {
    const step = steps[index]
    if (step.sourcePoint === vehicle.currentPosition) return step
    if (step.destinationPoint === vehicle.currentPosition) return steps[index + 1] ?? null
    return step
  }
  const bySource = steps.find((step) => step.sourcePoint === vehicle.currentPosition)
  if (bySource) return bySource
  const atDestination = steps.findIndex((step) => step.destinationPoint === vehicle.currentPosition)
  if (atDestination >= 0) return steps[atDestination + 1] ?? null
  return steps[0]
}

export function findNextBlockedStep(
  order: OrderState,
  vehicle: VehicleState,
  vehicles: VehicleState[],
): BlockedStep | null {
  const step = nextRouteStep(order, vehicle)
  const destination = step?.destinationPoint
  if (!destination) return null
  const blocker = vehicles.find(
    (other) => other.name !== vehicle.name && other.currentPosition === destination,
  )
  if (!blocker) return null
  return {
    sourcePoint: step.sourcePoint ?? vehicle.currentPosition ?? '',
    destinationPoint: destination,
    blocker,
  }
}

/** 车辆现在要去的那一站 */
export function orderDestination(order: OrderState): string {
  return currentDrive(order)?.destination?.destination ?? ''
}

/** 整条路线：A → B → C */
export function orderRoute(order: OrderState): string {
  return (order.driveOrders ?? []).map((d) => d.destination?.destination ?? '—').join(' → ')
}

export function orderAgeSeconds(order: OrderState, now = Date.now()): number {
  if (!order.creationTime) return 0
  const created = new Date(order.creationTime).getTime()
  if (Number.isNaN(created)) return 0
  return Math.max(0, Math.floor((now - created) / 1000))
}

// 内核可能省略历史。沿用同一执行阶段的首次观察时间，不能把之前的排队时间算作执行滞留。
function progressTime(order: OrderState, previous?: OrderState): number {
  const now = Date.now()
  let latest = 0
  for (const event of order.history?.entries ?? []) {
    if (event.eventCode !== 'tcs:history:orderAssignedToVehicle' && event.eventCode !== 'tcs:history:orderFinishedDriveOrder') continue
    const time = Date.parse(event.timestamp)
    if (time > latest && time <= now) latest = time
  }
  if (previous?.state === 'BEING_PROCESSED' && previous.name === order.name &&
      (!order.creationTime || !previous.creationTime || Date.parse(order.creationTime) === Date.parse(previous.creationTime))) {
    if (previous.processingVehicle !== order.processingVehicle || currentDriveIndex(previous) !== currentDriveIndex(order)) return now
    latest = Math.max(latest, previous.lastProgressAt ?? 0)
  }
  return latest || now
}

export function formatDuration(totalSeconds: number): string {
  const { t } = useI18n()
  const s = Math.max(0, Math.floor(totalSeconds))
  if (s < 60) return t('oi.seconds', { n: s })
  const m = Math.floor(s / 60)
  const rest = s % 60
  if (m < 60) return rest ? t('oi.minutesSeconds', { m, s: rest }) : t('oi.minutes', { m })
  const h = Math.floor(m / 60)
  return t('oi.hoursMinutes', { h, m: m % 60 })
}

/** 前几个路径点里找占用者，解释订单为什么不动。 */
function blockingVehicle(
  order: OrderState,
  vehicles: VehicleState[],
): { point: string; vehicle: string } | null {
  const vehicle = vehicles.find((v) => v.name === order.processingVehicle)
  if (!vehicle) return null
  const blocked = findNextBlockedStep(order, vehicle, vehicles)
  return blocked ? { point: blocked.destinationPoint, vehicle: blocked.blocker.name } : null
}

export function orderInsight(
  order: OrderState,
  vehicles: VehicleState[],
  now = Date.now(),
): OrderInsight {
  const { t } = useI18n()
  const ageSeconds = orderAgeSeconds(order, now)
  const destination = orderDestination(order)

  if (order.state === 'WITHDRAWING') {
    return { category: 'abnormal', ageSeconds, stalled: false, reason: t('orders.withdrawHint'), destination }
  }
  const auto = autoOrderKind(order)
  if ((auto === 'park' || auto === 'charge') && (order.state === 'FAILED' || order.state === 'WITHDRAWN')) {
    return {
      category: 'withdrawn',
      ageSeconds,
      stalled: false,
      reason: auto === 'park' ? t('oi.autoParkReplaced') : t('oi.autoChargeReplaced'),
      destination,
    }
  }
  if (order.state === 'FAILED') {
    return { category: 'abnormal', ageSeconds, stalled: false, reason: t('oi.failed'), destination }
  }
  if (order.state === 'UNROUTABLE') {
    return { category: 'abnormal', ageSeconds, stalled: false, reason: t('oi.unroutable'), destination }
  }
  if (order.state === 'WITHDRAWN') {
    return { category: 'withdrawn', ageSeconds, stalled: false, reason: '', destination }
  }
  if (order.state === 'FINISHED') {
    return { category: 'finished', ageSeconds, stalled: false, reason: '', destination }
  }

  // 订单可以在内核等待可用车辆。排队时长不能用来判定执行滞留。
  if (isQueuedOrder(order.state) && !order.processingVehicle) {
    return {
      category: 'active', ageSeconds, stalled: false, destination,
      reason: order.intendedVehicle ? t('orders.waitingFor', { vehicle: order.intendedVehicle }) : t('oi.waitingVehicle'),
    }
  }
  const stalled = order.state === 'BEING_PROCESSED' && order.lastProgressAt !== undefined &&
    now - order.lastProgressAt >= STALL_WARN_SECONDS * 1000
  const diagnostic = (reason: string): OrderInsight => ({
    category: stalled ? 'abnormal' : 'active', ageSeconds, stalled, reason, destination,
  })
  const blocker = blockingVehicle(order, vehicles)
  if (blocker) return diagnostic(t('oi.blockedBy', blocker))
  if (!order.processingVehicle) return diagnostic(t('oi.awaitingVehicleInfo'))

  const vehicle = vehicles.find((v) => v.name === order.processingVehicle)
  if (!vehicle) return diagnostic(t('oi.vehicleStatusLoading', { vehicle: order.processingVehicle }))
  if (vehicle.state === 'EXECUTING') {
    return { category: 'active', ageSeconds, stalled: false, reason: t('oi.executing', { vehicle: vehicle.name }), destination }
  }
  if (vehicle.procState === 'PROCESSING_ORDER' && vehicle.state === 'IDLE') {
    return diagnostic(t('oi.waiting', { vehicle: vehicle.name }))
  }
  return diagnostic(`${vehicle.name} · ${vehicle.state}`)
}

/** 调度内核自己生成的订单（空闲车自动停车 / 自动充电），不是人派的 */
export type AutoOrderKind = 'park' | 'charge' | 'test' | 'yield'
export function autoOrderKind(order: Pick<OrderState, 'type' | 'driveOrders'> & { name?: string }): AutoOrderKind | null {
  if (order.name?.startsWith('TestDrive-')) return 'test'
  if (order.name?.startsWith('Yield-')) return 'yield'
  const type = (order.type ?? '').toLowerCase()
  const op = order.driveOrders?.at(-1)?.destination?.operation ?? ''
  if (type === 'park' || op === 'PARK') return 'park'
  if (type === 'charge') return 'charge'
  return null
}
const AUTO_ORDER_KEYS: Record<AutoOrderKind, string> = {
  park: 'auto.park',
  charge: 'auto.charge',
  test: 'auto.test',
  yield: 'auto.yield',
}
export function autoOrderLabel(kind: AutoOrderKind): string {
  return useI18n().t(AUTO_ORDER_KEYS[kind])
}
