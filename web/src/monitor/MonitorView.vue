<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { NDropdown, NPopover, NSwitch, NTooltip, useDialog, useMessage, type DropdownOption } from 'naive-ui'
import { h } from 'vue'
import {
  ArrowLeft,
  ArrowRight,
  BatteryLow,
  Clock,
  Copy,
  Crosshair,
  Ellipsis,
  Layers,
  MapPin,
  Maximize,
  Minus,
  MousePointerClick,
  MoveHorizontal,
  Plus,
  Power,
  Trash2,
  Truck,
  X,
} from '@lucide/vue'
import { api } from './api'
import { useI18n } from '../i18n'
import type { OrderState, PlantModel, PlantModelLocation, VehicleState } from './api'
import { createRenderer, type MapLayers, type MapSelection } from './render'
import { session } from '../shared/auth'
import { bff } from '../shared/bff'
import { orderFailure, orderNotice } from '../shared/orderSubmission'
import { routeIndex, vehicleRouteProblem } from '../shared/reachability'
import { dispatchableLocations, operationsFor } from '../shared/plantModel'
import { HttpError } from '../shared/http'
import { friendlyError } from '../shared/errors'
import DispatchBar from '../shared/DispatchBar.vue'
import { formatDistance, routeLength } from '../shared/routing'
import { directionPair, pathKind, pathLabel, pathsBetween, restoreTwoWayPaths } from '../shared/pathDirections'
import PathPicker from '../shared/PathPicker.vue'
import {
  canDispatch,
  devicePaused,
  integrationLabel,
  LOCATION_KIND_COLOR,
  locationKindLabel,
  locationKind,
  operationLabel,
  VEHICLE_STATUS,
  statusLabel,
  statusHint,
  vehicleStatus,
} from '../shared/vehicleStatus'
import {
  ACTIVE_ORDER_STATES,
  TERMINAL_ORDER_STATES,
  withdrawalConfirmed,
  withdrawalNotice,
  autoOrderLabel,
  autoOrderKind,
  applyLedgerState,
  BLOCK_CONFIRM_MS,
  findNextBlockedStep,
  formatDuration,
  isQueuedOrder,
  orderAgeSeconds,
  orderVehicleLabel,
  orderDestination,
  orderInsight,
  orderRoute,
  orderStops,
  remainingSteps,
  type BlockedStep,
} from '../shared/orderInsights'

const { t } = useI18n()
const message = useMessage()
const dialog = useDialog()
const emit = defineEmits<{ (e: 'open-vehicle', name: string): void }>()

const canvasEl = ref<HTMLCanvasElement | null>(null)
type ConnState = 'loading' | 'live' | 'offline' | 'error'
const connState = ref<ConnState>('loading')
const connDetail = ref('')
const kernelVer = ref('')
const locations = ref<PlantModelLocation[]>([])
const plantModel = ref<PlantModel | null>(null)
const vehicles = reactive<VehicleState[]>([])
const orders = reactive<OrderState[]>([])
const ledgerStates = reactive<Record<string, string>>({})
// 用户视角的路线问题：位置不匹配 / 无法出发 / 路线不通
const topology = computed(() => routeIndex(plantModel.value))
const routeProblems = computed(() => {
  const problems = new Map<string, { label: string; tone: 'warn' | 'err'; text: string }>()
  for (const v of vehicles) {
    const problem = vehicleRouteProblem(topology.value, v, orders)
    if (problem) problems.set(v.name, problem)
  }
  return problems
})
const dest = ref('')
const selectedVehicle = ref('')
const operation = ref('NOP')
const selection = ref<MapSelection | null>(null)
const sideTab = ref<'vehicles' | 'orders'>('vehicles')
const orderFilter = ref<'active' | 'abnormal' | 'withdrawn' | 'finished' | 'all'>('active')
const clock = ref(Date.now())
const hoverTip = ref<{ text: string; sub?: string; x: number; y: number } | null>(null)
const loggedIn = computed(() => session.loggedIn)
const busy = ref(false)
const levelBusy = ref(false)
const zoomLevel = ref(1)
const highlightOrder = ref<string | null>(null)
const layers = reactive<MapLayers>({
  locationLabels: true,
  vehicleLabels: true,
  pointNames: false,
  blocks: false,
  envelopes: false,
  directions: true,
})
try {
  Object.assign(layers, JSON.parse(localStorage.getItem('rcs_map_layers') || '{}'))
} catch {
  /* ignore */
}
watch(
  layers,
  (v) => {
    renderer?.setLayers(v)
    try {
      localStorage.setItem('rcs_map_layers', JSON.stringify(v))
    } catch {
      /* ignore */
    }
  },
  { deep: true },
)

let renderer: ReturnType<typeof createRenderer> | null = null
/** 模板里的地图按钮：renderer 不是响应式的，经这层转发 */
const mapCtl = {
  zoomIn: () => renderer?.zoomIn(),
  zoomOut: () => renderer?.zoomOut(),
  reset: () => renderer?.resetView(),
}
let es: EventSource | null = null
let resizeObserver: ResizeObserver | null = null
let sseRetryTimer: number | null = null
let sseRetryDelay = 1500
let clockTimer: number | null = null
let realtime: AbortController | null = null
let leavingPage = false

function orderStateLabel(s: string, o?: OrderState): string {
  if (o && (s === 'FAILED' || s === 'WITHDRAWN')) {
    const kind = autoOrderKind(o)
    if (kind === 'park' || kind === 'charge') return t('order.state.CANCELLED')
  }
  const key = `order.state.${s}`
  return t(key) !== key ? t(key) : s
}
function orderTone(s: string, o?: OrderState): string {
  if (o && (s === 'FAILED' || s === 'WITHDRAWN')) {
    const kind = autoOrderKind(o)
    if (kind === 'park' || kind === 'charge') return ''
  }
  if (s === 'WITHDRAWING') return 'warn'
  if (s === 'BEING_PROCESSED') return 'accent'
  if (s === 'FINISHED') return 'ok'
  if (s === 'FAILED' || s === 'UNROUTABLE') return 'err'
  return ''
}
function orderStage(s: string) {
  const map: Record<string, number> = {
    RAW: 1,
    ACTIVE: 1,
    DISPATCHABLE: 2,
    BEING_PROCESSED: 3,
    FINISHED: 4,
  }
  return map[s] ?? 0
}

/** 车辆还挂着一张已经结束的订单：车没回报完成，调度不会再给它派单 */
// 撤单后内核要几秒到十几秒才放开车辆（等车回报取消、释放占用的点位），这段时间
// 车上仍挂着已结束的订单，属于正常收尾。超过这个时长还没放开，才算卡单。
const STUCK_AFTER_MS = 30_000
const terminalSince = reactive<Record<string, number>>({})
watch(
  () => orders.map((o) => `${o.name}:${o.state}`).join('|'),
  () => {
    const now = Date.now()
    for (const o of orders) {
      if (TERMINAL_ORDER_STATES.includes(o.state)) terminalSince[o.name] ??= now
      else delete terminalSince[o.name]
    }
  },
  { immediate: true },
)
/** 车辆挂着已结束的订单：'wrapping' 正在收尾，'stuck' 超时仍未放开 */
function endedOrderOf(v: VehicleState): { order: OrderState; phase: 'wrapping' | 'stuck' } | null {
  if (!v.transportOrder) return null
  const o = orders.find((x) => x.name === v.transportOrder)
  if (!o || !TERMINAL_ORDER_STATES.includes(o.state)) return null
  const since = terminalSince[o.name] ?? clock.value
  return { order: o, phase: clock.value - since >= STUCK_AFTER_MS ? 'stuck' : 'wrapping' }
}
function stuckOrderOf(v: VehicleState): OrderState | null {
  const e = endedOrderOf(v)
  return e?.phase === 'stuck' ? e.order : null
}
const pickedEnding = computed(() => (pickedVehicle.value ? endedOrderOf(pickedVehicle.value) : null))
const pickedStuck = computed(() => (pickedVehicle.value ? stuckOrderOf(pickedVehicle.value) : null))

/** 车辆详情顶部：一个状态标签 + 一句话；受阻优先于车辆自身状态 */
const vehicleNow = computed(() => {
  const v = pickedVehicle.value
  if (!v) return { label: '', tone: '', color: '#8b94a1', sentence: '' }
  const status = vehicleStatus(v)
  const meta = VEHICLE_STATUS[status]
  const ending = pickedEnding.value
  if (ending?.phase === 'wrapping') {
    return {
      label: t('monitor.closing'),
      tone: '',
      color: meta.color,
      sentence: t('monitor.closingSentence', { state: orderStateLabel(ending.order.state, ending.order) }),
    }
  }
  const stuck = pickedStuck.value
  if (stuck) {
    return {
      label: t('monitor.orderStuck'),
      tone: 'warn',
      color: '#c26a0a',
      sentence: v.paused ? t('monitor.orderStuckSentence', { state: orderStateLabel(stuck.state, stuck) }) : t('monitor.pauseBeforeRelease'),
    }
  }
  if (status === 'paused') {
    return { label: pauseLabel(v), tone: meta.tone, color: meta.color, sentence: pauseHint(v) }
  }
  const routeProblem = routeProblems.value.get(v.name)
  if (routeProblem) {
    return {
      label: routeProblem.label,
      tone: routeProblem.tone,
      color: routeProblem.tone === 'err' ? '#c2312f' : '#c26a0a',
      sentence: routeProblem.text,
    }
  }
  const block = pickedBlock.value
  if (block) {
    return block.confirmed
      ? { label: t('monitor.blocked'), tone: 'err', color: '#c2312f', sentence: '' }
      : { label: t('monitor.waitingAhead'), tone: 'warn', color: '#c26a0a', sentence: '' }
  }
  const order = pickedOrder.value
  // 普通空闲/未调度不需要再写一句“可以接受派单/不会派单”：
  // 状态标签和下面的信息行已经表达了，重复反而显得吵。
  const sentence = ['offline', 'error'].includes(status) ? statusHint(status) : ''
  if (order && autoOrderKind(order)) {
    return { label: autoLabel(order), tone: '', color: meta.color, sentence: '' }
  }
  return { label: statusLabel(status), tone: meta.tone, color: meta.color, sentence }
})

function pauseLabel(v: VehicleState) {
  return devicePaused(v) ? t('monitor.devicePaused') : statusLabel('paused')
}
function pauseHint(v: VehicleState) {
  return devicePaused(v) ? t('monitor.checkPause') : statusHint('paused')
}

/** 订单最后一个目的地的操作；仅到达时不显示 */
function orderOp(o: OrderState): string {
  if (autoOrderKind(o)) return ''
  const op = o.driveOrders?.at(-1)?.destination?.operation
  return op && op !== 'NOP' && op !== 'MOVE' ? operationLabel(op) : ''
}
function autoLabel(o: OrderState): string {
  const kind = autoOrderKind(o)
  return kind ? autoOrderLabel(kind) : ''
}
/** 车辆当前执行的是自动停车/充电单 */
function vehicleAutoOrder(v: VehicleState): OrderState | null {
  const o = v.transportOrder ? orders.find((x) => x.name === v.transportOrder) : null
  return o && autoOrderKind(o) && isActiveOrder(o) ? o : null
}
const isActiveOrder = (o: OrderState) => ACTIVE_ORDER_STATES.includes(o.state)

/** 订单卡上的一句人话：为什么这单还没动。 */
function orderProblem(o: OrderState): string {
  if (!isActiveOrder(o)) return ''
  const vehicle = o.processingVehicle || o.intendedVehicle
  if (!vehicle) return ''
  const problem = routeProblems.value.get(vehicle)
  return problem ? `${vehicle} ${problem.label}：${problem.text}` : ''
}

// 排队超过一分钟才补充实时车况。看不出原因时保留“等待派车”，不推断调度内核的选择。
const queueHints = computed(() => {
  const hints = new Map<string, string>()
  if (connState.value !== 'live') return hints
  const queued = orders.filter((o) => isQueuedOrder(o.state) && !o.processingVehicle && orderAgeSeconds(o, clock.value) >= 60)
  if (!queued.length) return hints
  const byName = new Map(vehicles.map((v) => [v.name, v]))
  const fleet = vehicles.filter((v) => v.integrationLevel === 'TO_BE_UTILIZED')
  const busy = (v: VehicleState) => !!v.transportOrder && v.procState === 'PROCESSING_ORDER' && vehicleStatus(v) === 'executing'
  const fleetHint = !fleet.length ? t('oi.queueNoVehicles')
    : fleet.every(busy) ? t('oi.queueAllBusy')
    : fleet.every((v) => !canDispatch(v) || !v.currentPosition) ? t('oi.queueUnavailable') : ''
  const assigned = new Set(vehicles.map((v) => v.transportOrder))
  for (const o of queued) {
    if (assigned.has(o.name)) continue
    if (!o.intendedVehicle) {
      if (fleetHint) hints.set(o.name, fleetHint)
      continue
    }
    const v = byName.get(o.intendedVehicle)
    if (!v) continue
    if (!canDispatch(v)) hints.set(o.name, t('oi.queueStatus', { status: statusLabel(vehicleStatus(v)) }))
    else if (busy(v)) hints.set(o.name, t('oi.queueBusy'))
    else if (!v.currentPosition) hints.set(o.name, t('oi.queuePosition'))
  }
  return hints
})

const ROW_COLOR: Record<string, string> = { ok: '#15803d', accent: '#2563eb', warn: '#c26a0a', err: '#c2312f', '': '#b4bac3' }

/**
 * 车辆在列表和统计里的归类：统计、筛选、行内状态都用这一份，保证数字和列表对得上。
 * ready 可派单 · busy 在执行任务（含自动停车/充电）· attention 要人看一眼 · off 不参与（离线/未调度）
 */
type Bucket = 'ready' | 'busy' | 'attention' | 'off'
const LOW_BATTERY = 30

function bucketOf(v: VehicleState): Bucket {
  const s = vehicleStatus(v)
  if (s === 'offline' || s === 'standby') return 'off'
  if (
    s === 'error' || s === 'paused' ||
    stuckOrderOf(v) ||
    vehicleBlockState(v.name) === 'blocked' ||
    routeProblems.value.has(v.name)
  ) {
    return 'attention'
  }
  if (!v.currentPosition) return 'attention'
  if (v.transportOrder || s === 'executing' || s === 'charging') return 'busy'
  return 'ready'
}

/** 每辆车一个状态 + 一句话：列表行、地图悬停用 */
function rowOf(v: VehicleState): { label: string; tone: string; text: string } {
  const s = vehicleStatus(v)
  if (s === 'offline') return { label: t('vehicle.status.offline.label'), tone: '', text: t('monitor.offlineHint') }
  if (s === 'paused') {
    const text = devicePaused(v) && v.currentPosition ? t('vehicles.atPoint', { point: v.currentPosition }) : pauseHint(v)
    return { label: pauseLabel(v), tone: 'warn', text }
  }
  if (s === 'standby') return { label: t('vehicle.status.standby.label'), tone: '', text: t('monitor.standbyHint') }
  if (s === 'error') return { label: t('vehicle.status.error.label'), tone: 'err', text: t('monitor.errorHint') }
  if (stuckOrderOf(v)) return { label: t('monitor.orderStuck'), tone: 'warn', text: t('monitor.stuckHint') }
  const routeProblem = routeProblems.value.get(v.name)
  if (routeProblem) return { label: routeProblem.label, tone: routeProblem.tone, text: routeProblem.text }
  const block = blockedInfoFor(v.name)
  if (block) {
    const by = t('monitor.blockedBy', { name: block.blocker.name })
    return block.confirmed
      ? { label: t('monitor.blocked'), tone: 'err', text: `${vehicleOrderText(v) || t('monitor.waitingAhead')} · ${by}` }
      : { label: t('monitor.waitingAhead'), tone: 'warn', text: `${vehicleOrderText(v) || t('monitor.waitingAhead')} · ${t('monitor.waitingFor', { name: block.blocker.name })}` }
  }
  if (!v.currentPosition) return { label: t('monitor.notReady'), tone: 'warn', text: t('monitor.unknownPoint') }
  const auto = vehicleAutoOrder(v)
  if (auto) return { label: autoLabel(auto), tone: '', text: vehicleOrderText(v) }
  if (v.transportOrder) return { label: t('vehicle.status.executing.label'), tone: 'accent', text: vehicleOrderText(v) }
  if (s === 'charging') return { label: t('vehicle.status.charging.label'), tone: 'warn', text: t('monitor.chargingAt', { point: v.currentPosition ?? '—' }) }
  return { label: t('vehicle.status.idle.label'), tone: 'ok', text: t('monitor.atPoint', { point: v.currentPosition ?? '—' }) }
}

const fleet = computed(() => {
  const c: Record<Bucket, number> = { ready: 0, busy: 0, attention: 0, off: 0 }
  for (const v of vehicles) c[bucketOf(v)] += 1
  return c
})
const FLEET_CELLS = computed<{ key: Bucket; label: string; dot: string }[]>(() => [
  { key: 'ready', label: t('monitor.bucket.ready'), dot: 'ok' },
  { key: 'busy', label: t('monitor.bucket.busy'), dot: 'accent' },
  { key: 'attention', label: t('monitor.bucket.attention'), dot: 'err' },
  { key: 'off', label: t('monitor.bucket.off'), dot: '' },
])
const fleetFilter = ref<Bucket | null>(null)
function toggleFleetFilter(key: Bucket) {
  fleetFilter.value = fleetFilter.value === key ? null : key
  sideTab.value = 'vehicles'
}

const BUCKET_RANK: Record<Bucket, number> = { attention: 0, busy: 1, ready: 2, off: 3 }
const sortedVehicles = computed(() =>
  [...vehicles]
    .filter((v) => !fleetFilter.value || bucketOf(v) === fleetFilter.value)
    .sort((a, b) => BUCKET_RANK[bucketOf(a)] - BUCKET_RANK[bucketOf(b)] || a.name.localeCompare(b.name)),
)

function vehicleOrderText(v: VehicleState): string {
  if (!v.transportOrder) return ''
  const auto = vehicleAutoOrder(v)
  if (auto) {
    const kind = autoOrderKind(auto)
    return t(kind === 'charge' ? 'monitor.goCharge' : kind === 'test' ? 'monitor.goTest' : kind === 'yield' ? 'monitor.goYield' : 'monitor.goPark', { place: orderDestination(auto) || t('vehicle.location.other') })
  }
  const o = orders.find((x) => x.name === v.transportOrder)
  const d = o ? orderDestination(o) : ''
  const stops = o ? orderStops(o) : []
  if (stops.length > 1) {
    const cur = stops.findIndex((s) => s.status === 'current') + 1
    return t('monitor.toStop', { name: d, cur: cur || stops.length, total: stops.length })
  }
  return d ? t('monitor.toDestination', { name: d }) : t('monitor.orderRef', { name: v.transportOrder ?? '' })
}

const orderCounts = computed(() => {
  const c = { active: 0, abnormal: 0, withdrawn: 0, finished: 0 }
  for (const o of orders) c[orderInsight(o, vehicles, clock.value).category] += 1
  return c
})
const visibleOrders = computed(() =>
  orders
    .filter((o) => orderFilter.value === 'all' || orderInsight(o, vehicles, clock.value).category === orderFilter.value)
    .sort((a, b) => (b.creationTime ?? '').localeCompare(a.creationTime ?? '')),
)
function insightOf(o: OrderState) {
  return orderInsight(o, vehicles, clock.value)
}
const ORDER_FILTERS = computed(() => [
  { key: 'active', label: t('monitor.filter.active') },
  { key: 'abnormal', label: t('monitor.filter.abnormal') },
  { key: 'finished', label: t('monitor.filter.finished') },
  { key: 'withdrawn', label: t('monitor.filter.withdrawn') },
] as const)
function emptyOrderText(): string {
  if (orderFilter.value === 'abnormal') return t('monitor.empty.abnormal')
  if (orderFilter.value === 'withdrawn') return t('monitor.empty.withdrawn')
  if (orderFilter.value === 'finished') return t('monitor.empty.finished')
  return t('monitor.empty.active')
}

const pickedVehicle = computed(() =>
  selection.value?.kind === 'vehicle'
    ? (vehicles.find((v) => v.name === selection.value?.name) ?? null)
    : null,
)
const blockedCandidates = computed(() => {
  const result = new Map<string, BlockedStep>()
  for (const vehicle of vehicles) {
    if (!vehicle.transportOrder) continue
    if (routeProblems.value.has(vehicle.name)) continue
    const order = orders.find((o) => o.name === vehicle.transportOrder)
    if (!order || !isActiveOrder(order)) continue
    const info = findNextBlockedStep(order, vehicle, vehicles)
    if (info) result.set(vehicle.name, info)
  }
  return result
})

const blockedSince = reactive<Record<string, number>>({})

watch(
  blockedCandidates,
  (next) => {
    const now = Date.now()
    for (const key of Object.keys(blockedSince)) {
      if (!next.has(key)) delete blockedSince[key]
    }
    for (const key of next.keys()) {
      if (!(key in blockedSince)) blockedSince[key] = now
    }
  },
  { immediate: true },
)

function blockedInfoFor(name: string) {
  const info = blockedCandidates.value.get(name)
  if (!info) return null
  const since = blockedSince[name] ?? clock.value
  return { ...info, confirmed: clock.value - since >= BLOCK_CONFIRM_MS }
}

const pickedBlock = computed(() =>
  pickedVehicle.value ? blockedInfoFor(pickedVehicle.value.name) : null,
)

function vehicleBlockState(name: string): 'blocked' | 'waiting' | null {
  const info = blockedInfoFor(name)
  if (!info) return null
  return info.confirmed ? 'blocked' : 'waiting'
}
const pickedPoint = computed(() =>
  selection.value?.kind === 'point'
    ? (plantModel.value?.points.find((p) => p.name === selection.value?.name) ?? null)
    : null,
)
const pickedPath = computed(() =>
  selection.value?.kind === 'path'
    ? (plantModel.value?.paths.find((p) => p.name === selection.value?.name) ?? null)
    : null,
)
const pickedLocation = computed(() =>
  selection.value?.kind === 'location'
    ? (plantModel.value?.locations.find((l) => l.name === selection.value?.name) ?? null)
    : null,
)

function vehiclesAtPoint(pointName: string): VehicleState[] {
  return vehicles.filter((v) => v.currentPosition === pointName)
}
function locationsForPoint(pointName: string): PlantModelLocation[] {
  return (plantModel.value?.locations ?? []).filter((l) =>
    l.links.some((link) => link.pointName === pointName),
  )
}
const pathChoices = computed(() => {
  const p = pickedPath.value
  return p && plantModel.value ? pathsBetween(plantModel.value.paths, p.srcPointName, p.destPointName) : []
})
const pathPair = computed(() => directionPair(pathChoices.value, plantModel.value?.points ?? []))
const pathIcon = computed(() => {
  const path = pickedPath.value
  if (path?.maxVelocity === 0) return ArrowLeft
  if (pathPair.value || path?.returnPathName || (path?.maxReverseVelocity ?? 0) > 0) return MoveHorizontal
  return ArrowRight
})
const pointConnections = computed(() => {
  const graph = topology.value?.graph
  const name = pickedPoint.value?.name
  if (!graph || !name) return { out: 0, in: 0 }
  let incoming = 0
  for (const neighbors of graph.values()) if (neighbors.has(name)) incoming++
  return { out: graph.get(name)?.size ?? 0, in: incoming }
})
function vehiclesAtLocation(loc: PlantModelLocation): VehicleState[] {
  const points = new Set(loc.links.map((l) => l.pointName))
  return vehicles.filter((v) => v.currentPosition && points.has(v.currentPosition))
}
function blocksForPath(pathName: string) {
  return (plantModel.value?.blocks ?? []).filter((b) => b.memberNames.includes(pathName))
}
function pathEnvelopeKeys(pathName: string): string[] {
  const path = plantModel.value?.paths.find((p) => p.name === pathName)
  return (path?.vehicleEnvelopes ?? []).map((e) => e.key ?? '').filter(Boolean)
}
function fmtPos(p?: { x: number; y: number; z?: number } | null): string {
  return p ? `${p.x}, ${p.y}${p.z ? `, ${p.z}` : ''}` : '—'
}

const pickedOrder = computed(() => {
  const v = pickedVehicle.value
  if (!v?.transportOrder) return null
  const o = orders.find((x) => x.name === v.transportOrder) ?? null
  return o && (isActiveOrder(o) || o.state === 'WITHDRAWING') ? o : null
})
const pickedLocationMeta = computed(() => {
  const l = pickedLocation.value
  if (!l) return null
  const kind = locationKind(l.typeName)
  const all = operationsFor(l.typeName, plantModel.value?.locationTypes)
  return {
    kindLabel: locationKindLabel(kind),
    ops: all.filter((op) => op !== 'NOP').map(operationLabel),
    options: all,
    dispatchable: all.length > 0,
  }
})

const dispatchVehicle = computed(() => vehicles.find((v) => v.name === selectedVehicle.value))
const dispatchSource = computed(() => dispatchVehicle.value?.currentPosition)
const dispatchPreview = ref<{ source: string; points: string[]; length: number } | null>(null)
// 实时推送会替换车辆对象。逐项监听查路参数，避免坐标、电量等更新重复查路。
watch(
  [dest, selectedVehicle, dispatchSource, plantModel],
  async ([d, name, at, model], [oldDest, oldName, , oldModel], onCleanup) => {
    if (!d || !name || !at || !model) {
      dispatchPreview.value = null
      return
    }
    // 仅起点变化时保留上次距离，等新路线返回后替换。换车、换库位或换地图则立即清空。
    if (d !== oldDest || name !== oldName || model !== oldModel) dispatchPreview.value = null
    const controller = new AbortController()
    onCleanup(() => controller.abort())
    try {
      const r = (await bff.routes(name, [d], at, controller.signal)).routes[0]
      if (controller.signal.aborted) return
      dispatchPreview.value = r ? { source: at, points: r.points, length: r.length_mm ?? routeLength(model, r.points) } : null
    } catch {
      if (!controller.signal.aborted) dispatchPreview.value = null
    }
  },
)
const dispatchIntent = ref(false)
const dispatchColor = computed(() => dispatchVehicle.value && VEHICLE_STATUS[vehicleStatus(dispatchVehicle.value)].color)
watch([dispatchPreview, dispatchIntent, dispatchSource, dispatchColor], ([r, on, at, color]) => {
  renderer?.setPreviewRoute(on && r && r.source === at && color ? { points: r.points, color } : null)
})
const dispatchDistance = computed(() => (dispatchPreview.value ? formatDistance(dispatchPreview.value.length) : null))
watch(dest, (d) => renderer?.setPreviewDest(d || null))
watch(
  () => vehicles.map((v) => v.name).join('\u0000'),
  () => {
    const names = new Set(vehicles.map((v) => v.name))
    if (selection.value?.kind === 'vehicle' && !names.has(selection.value.name)) {
      selection.value = null
      renderer?.setSelection(null)
    }
    if (selectedVehicle.value && !names.has(selectedVehicle.value)) {
      selectedVehicle.value = ''
    }
  },
)
const dispatchBar = ref<InstanceType<typeof DispatchBar> | null>(null)
const dispatchVehicles = computed(() =>
  vehicles.filter((v) => !routeProblems.value.has(v.name)),
)
watch(routeProblems, (problems) => {
  if (selectedVehicle.value && problems.has(selectedVehicle.value)) {
    selectedVehicle.value = ''
  }
})

function clearDispatchTarget() {
  dest.value = ''
  selectedVehicle.value = ''
  dispatchPreview.value = null
  dispatchIntent.value = false
  renderer?.setPreviewDest(null)
}

/** 让行完成后，把参与这次让行的车辆选中态收掉，避免动作结束了车还亮着。 */
function clearVehicleSelection(names: string[]) {
  if (
    selection.value?.kind === 'vehicle' &&
    names.includes(selection.value.name)
  ) {
    selection.value = null
    renderer?.setSelection(null)
  }
  if (selectedVehicle.value && names.includes(selectedVehicle.value)) {
    selectedVehicle.value = ''
  }
}

function select(
  sel: MapSelection | null,
  opts: { center?: boolean; stageVehicle?: boolean } = {},
) {
  if (yielding.value) cancelYield()

  const same =
    !!sel &&
    !!selection.value &&
    sel.kind === selection.value.kind &&
    sel.name === selection.value.name
  if (same) {
    selection.value = null
    renderer?.setSelection(null)
    clearDispatchTarget()
    return
  }

  selection.value = sel
  renderer?.setSelection(sel)
  const stageVehicle = opts.stageVehicle ?? true
  if (sel?.kind === 'vehicle') {
    const v = vehicles.find((x) => x.name === sel.name)
    if (stageVehicle) {
      selectedVehicle.value =
        v && canDispatch(v) && v.currentPosition && !routeProblems.value.has(v.name)
          ? v.name
          : ''
    }
  } else if (!sel) {
    clearDispatchTarget()
  } else if (sel?.kind === 'location') {
    dest.value = locations.value.some((l) => l.name === sel.name) ? sel.name : ''
  } else {
    clearDispatchTarget()
  }
  if (sel?.kind === 'vehicle' && opts.center) {
    const p = renderer?.vehiclePosition(sel.name)
    if (p) renderer?.centerOn(p)
  }
}
const selectVehicle = (name: string, center = false, stage = true) =>
  select({ kind: 'vehicle', name }, { center, stageVehicle: stage })
const selectPointByName = (name: string) => select({ kind: 'point', name })
const selectLocationByName = (name: string) => select({ kind: 'location', name })
const clearSelection = () => select(null)

/** 派车栏的 ❌：同时收起库位选中态，避免“目标没了但库位还亮着”。 */
function onClearDestination() {
  dest.value = ''
  dispatchIntent.value = false
  if (selection.value?.kind === 'location') {
    selection.value = null
    renderer?.setSelection(null)
  }
}

function focusOrder(o: OrderState) {
  if (o.processingVehicle) selectVehicle(o.processingVehicle, false, false)
  else if (isQueuedOrder(o.state)) {
    message.info(o.intendedVehicle
      ? t('orders.waitingFor', { vehicle: o.intendedVehicle })
      : t('monitor.waitingDispatch', { name: o.name }))
  }
}

function locateVehicle(name: string) {
  const p = renderer?.vehiclePosition(name)
  if (p) renderer?.centerOn(p)
  else message.warning(t('monitor.noPositionReported'))
}

interface YieldSpot {
  point: string
  route: string[]
  distance: number
  park: boolean
}
const yielding = ref<{ blocker: string; victim: string; spots: YieldSpot[]; chosen: string | null; route: string[] } | null>(null)
const yieldBusy = ref(false)

/** 挡路的车能不能挪：只有空闲、没任务（或只是自动停车）的车可以 */
function canYield(v: VehicleState): boolean {
  return canDispatch(v) && (!v.transportOrder || !!vehicleAutoOrder(v)) && !!v.currentPosition
}

/** 让行候选：空着的、不在受阻车后续路线上的点，由调度内核算路线和距离；停车位优先 */
async function yieldSpots(blocker: VehicleState, victim: VehicleState): Promise<YieldSpot[]> {
  const m = plantModel.value
  if (!m || !blocker.currentPosition) return []
  const occupied = new Set(vehicles.map((v) => v.currentPosition).filter(Boolean) as string[])
  const order = victim.transportOrder ? orders.find((o) => o.name === victim.transportOrder) : null
  const onRoute = new Set<string>()
  for (const st of order ? remainingSteps(order) : []) {
    if (st.sourcePoint) onRoute.add(st.sourcePoint)
    if (st.destinationPoint) onRoute.add(st.destinationPoint)
  }
  const free = m.points.filter((p) => !occupied.has(p.name) && !onRoute.has(p.name))
  const { routes } = await bff.routes(blocker.name, free.map((p) => p.name), blocker.currentPosition)
  const types = new Map(m.points.map((p) => [p.name, p.type]))
  return routes
    .map((r) => ({
      point: r.destination,
      route: r.points,
      distance: r.length_mm ?? routeLength(m, r.points),
      park: types.get(r.destination) === 'PARK_POSITION',
    }))
    .sort((a, b) => Number(b.park) - Number(a.park) || a.distance - b.distance)
    .slice(0, 3)
    .sort((a, b) => a.distance - b.distance)
}

async function startYield() {
  const block = pickedBlock.value
  const victim = pickedVehicle.value
  if (!block || !victim) return
  const blocker = vehicles.find((v) => v.name === block.blocker.name)
  if (!blocker) return
  let spots: YieldSpot[]
  try {
    spots = await yieldSpots(blocker, victim)
  } catch (e) {
    message.error(t('monitor.yieldCalcFail', { err: friendlyError(e) }))
    return
  }
  if (!spots.length) {
    message.warning(t('monitor.yieldNoSpot', { name: blocker.name }))
    return
  }
  yielding.value = { blocker: blocker.name, victim: victim.name, spots, chosen: spots[0].point, route: spots[0].route }
  syncYieldMap()
}
async function chooseYield(point: string) {
  const y = yielding.value
  if (!y) return
  y.chosen = point
  const known = y.spots.find((sp) => sp.point === point)
  if (known) {
    y.route = known.route
  } else {
    // 地图上点的位置：同样让内核算一下能不能开过去
    const blocker = vehicles.find((v) => v.name === y.blocker)
    y.route = []
    try {
      const r = (await bff.routes(y.blocker, [point], blocker?.currentPosition ?? undefined)).routes[0]
      if (yielding.value?.chosen !== point) return
      if (!r) {
        message.warning(t('monitor.yieldCannotReach', { name: y.blocker, point }))
        y.chosen = y.spots[0]?.point ?? null
        y.route = y.spots[0]?.route ?? []
      } else {
        y.route = r.points
      }
    } catch {
      /* 算不出来就不画路线 */
    }
  }
  syncYieldMap()
}
function syncYieldMap() {
  const y = yielding.value
  renderer?.setYieldPick(y ? { vehicle: y.blocker, candidates: y.spots.map((sp) => sp.point), chosen: y.chosen, route: y.route } : null)
}
function cancelYield() {
  yielding.value = null
  renderer?.setYieldPick(null)
}
const yieldChosenOutside = computed(
  () => !!yielding.value?.chosen && !yielding.value.spots.some((s) => s.point === yielding.value!.chosen),
)

async function confirmYield() {
  const y = yielding.value
  if (!y?.chosen || yieldBusy.value || connState.value !== 'live') return
  yieldBusy.value = true
  try {
    const result = await bff.createPointOrder(y.chosen, y.blocker)
    const notice = orderNotice(result, t('monitor.yieldTo', { point: y.chosen }))
    message[notice.type](notice.text)
    cancelYield()
    // 让行单已提交，清除本次操作的选中态。
    clearVehicleSelection([y.blocker, y.victim])
    await refreshOrders()
  } catch (e) {
    message.error(orderFailure(e))
  } finally {
    yieldBusy.value = false
  }
}

function orderProgress(o: OrderState): string {
  if (o.state !== 'BEING_PROCESSED') return orderStateLabel(o.state, o)
  const drive = o.driveOrders?.[Math.max(0, o.currentDriveOrderIndex ?? 0)]
  const total = drive?.route?.steps?.length ?? 0
  const done = Math.max(0, o.currentRouteStepIndex ?? 0)
  if (!total) return t('vehicle.status.executing.label')
  const left = Math.max(0, total - done)
  return left === 0 ? t('monitor.arriving') : t('monitor.segmentsLeft', { n: left })
}
async function copyText(text: string) {
  try {
    await navigator.clipboard.writeText(text)
    message.success(t('monitor.copyOk'))
  } catch {
    message.error(t('monitor.copyFail'))
  }
}

const vehicleMenuOptions = computed<DropdownOption[]>(() => {
  const v = pickedVehicle.value
  if (!v) return []
  const out: DropdownOption[] = [{ key: 'locate', label: t('monitor.locate'), icon: () => h(Crosshair, { size: 15, strokeWidth: 1.75 }) }]
  const o = pickedOrder.value
  if (o) {
    out.push({ key: 'copy', label: t('monitor.copyOrder'), icon: () => h(Copy, { size: 15, strokeWidth: 1.75 }) })
    if (isActiveOrder(o) && !autoOrderKind(o)) out.push({ key: 'withdraw', label: t('monitor.withdrawTask'), icon: () => h(X, { size: 15, strokeWidth: 1.75 }) })
  }
  return out
})
function onVehicleMenu(key: string) {
  const v = pickedVehicle.value
  if (!v) return
  if (key === 'locate') locateVehicle(v.name)
  else if (key === 'copy' && pickedOrder.value) void copyText(pickedOrder.value.name)
  else if (key === 'withdraw' && pickedOrder.value) withdraw(pickedOrder.value.name)
}

/** 详情里唯一的一个操作：只在需要人处理时出现 */
const detailAction = computed<{ label: string; run: () => void } | null>(() => {
  const v = pickedVehicle.value
  if (!v) return null
  if (pickedStuck.value) return v.paused ? { label: t('monitor.releaseVehicle'), run: () => releaseStuck(v) } : null
  const block = pickedBlock.value
  if (block?.confirmed && canYield(block.blocker)) return { label: t('monitor.assignYield', { name: block.blocker.name }), run: () => void startYield() }
  return null
})

let drag: { x: number; y: number; moved: boolean } | null = null
const dragging = ref(false)

function onCanvasDown(e: PointerEvent) {
  if (e.button !== 0) return
  drag = { x: e.clientX, y: e.clientY, moved: false }
  ;(e.target as HTMLElement).setPointerCapture(e.pointerId)
}
function onCanvasMove(e: PointerEvent) {
  if (drag) {
    const dx = e.clientX - drag.x
    const dy = e.clientY - drag.y
    if (!drag.moved && Math.hypot(dx, dy) < 4) return
    drag.moved = true
    dragging.value = true
    hoverTip.value = null
    renderer?.panBy(dx, dy)
    drag.x = e.clientX
    drag.y = e.clientY
    return
  }
  const picked = renderer?.pick(e.clientX, e.clientY) ?? null
  renderer?.setHover(picked)
  hoverTip.value = picked ? { ...hoverText(picked), x: e.clientX + 14, y: e.clientY + 16 } : null
}
function onCanvasUp(e: PointerEvent) {
  const wasDrag = drag?.moved
  drag = null
  dragging.value = false
  if (wasDrag) return
  if (yielding.value) {
    const pt = renderer?.pickPoint(e.clientX, e.clientY)
    const occupied = new Set(vehicles.map((v) => v.currentPosition))
    if (pt && !occupied.has(pt)) void chooseYield(pt)
    else if (pt) message.warning(t('monitor.alreadyAt', { point: pt }))
    return
  }
  select(renderer?.pick(e.clientX, e.clientY) ?? null)
}
function onCanvasLeave() {
  hoverTip.value = null
  renderer?.setHover(null)
}
function onWheel(e: WheelEvent) {
  e.preventDefault()
  const rect = (e.target as HTMLElement).getBoundingClientRect()
  renderer?.zoomAt(Math.exp(-e.deltaY * 0.0015), e.clientX - rect.left, e.clientY - rect.top)
}

function hoverText(sel: MapSelection): { text: string; sub?: string } {
  if (sel.kind === 'vehicle') {
    const v = vehicles.find((x) => x.name === sel.name)
    return { text: sel.name, sub: v ? `${rowOf(v).label} · ${rowOf(v).text}` : undefined }
  }
  if (sel.kind === 'path') {
    const p = plantModel.value?.paths.find((item) => item.name === sel.name)
    return { text: p ? pathLabel(p) : sel.name, sub: t(p?.locked ? 'monitor.locked' : 'monitor.path') }
  }
  if (yielding.value && sel.kind === 'point') return { text: sel.name, sub: t('monitor.clickYieldPoint') }
  if (sel.kind === 'location') {
    const l = plantModel.value?.locations.find((item) => item.name === sel.name)
    return { text: sel.name, sub: l ? t('monitor.clickDispatchLocation', { kind: locationKindLabel(locationKind(l.typeName)) }) : t('vehicle.location.other') }
  }
  return { text: sel.name, sub: t('monitor.pointType') }
}

const LAYER_ITEMS = computed<{ key: keyof MapLayers; label: string }[]>(() => [
  { key: 'vehicleLabels', label: t('monitor.layer.vehicleLabels') },
  { key: 'locationLabels', label: t('monitor.layer.locationLabels') },
  { key: 'pointNames', label: t('monitor.layer.pointNames') },
  { key: 'directions', label: t('monitor.layer.directions') },
  { key: 'blocks', label: t('monitor.layer.blocks') },
  { key: 'envelopes', label: t('monitor.layer.envelopes') },
])

function previewDest(name: string | null) {
  renderer?.setPreviewDest(name ?? (dest.value || null))
}

// REST 刷新期间，同名对象以较晚收到的 SSE 为准。只保留每个对象最后一个增量。
let vehicleRefresh: { controller: AbortController; changes: Map<string, VehicleState> } | null = null
let orderRefresh: AbortController | null = null
const orderChanges = new Map<string, OrderState>()
let orderRefreshTimer: number | null = null
const withdrawalRequests = new Set<string>()

function orderForView(order: OrderState, previous?: OrderState) {
  const normalized = applyLedgerState(order, ledgerStates, previous)
  // 内核撤单时的 FAILED 帧可能先于撤单接口返回，先等账本确认。
  if (normalized.state === 'FAILED' && withdrawalRequests.has(order.name)) {
    return { ...normalized, state: 'WITHDRAWING' }
  }
  return normalized
}

function mergeChanges<T extends { name: string }>(snapshot: T[], changes: Map<string, T>): T[] {
  if (!changes.size) return snapshot
  const merged = new Map(snapshot.map((item) => [item.name, item]))
  for (const [name, item] of changes) merged.set(name, item)
  return [...merged.values()]
}

function setOrders(os: OrderState[], states: Record<string, string>) {
  Object.keys(ledgerStates).forEach((key) => delete ledgerStates[key])
  Object.assign(ledgerStates, states)
  const previous = new Map(orders.map((o) => [o.name, o]))
  const normalized = os.map((o) => orderForView(o, previous.get(o.name)))
  orders.splice(0, orders.length, ...normalized)
  renderer?.setOrders(normalized)
}

async function refreshOrders() {
  if (connState.value !== 'live' || !realtime) return
  if (orderRefreshTimer !== null) window.clearTimeout(orderRefreshTimer)
  orderRefreshTimer = null
  orderRefresh?.abort()
  orderRefresh = new AbortController()
  const { signal } = orderRefresh
  try {
    const [os, ledger] = await Promise.all([api.orders(signal), bff.orders(signal)])
    if (signal.aborted) return
    setOrders(mergeChanges(os, orderChanges), ledger.ledger_states ?? {})
    orderChanges.clear()
  } catch {
    // 保留前一份账本及收到的增量，避免短暂的接口失败把已撤销显示为失败。
  } finally {
    if (!signal.aborted) orderRefresh = null
  }
}

// 内核最后一帧发出后，账本仍可能从待确认变为已撤单。只在待确认期间补读。
watch(
  () => connState.value === 'live' && orders.some((o) => o.state === 'WITHDRAWING'),
  (pending, _, onCleanup) => {
    if (!pending) return
    const timer = window.setInterval(() => {
      if (!orderRefresh && orderRefreshTimer === null) void refreshOrders()
    }, 5000)
    onCleanup(() => window.clearInterval(timer))
  },
)

// openTCS 7.5 的 SSE 与 REST 序列化不一致：
// REST /vehicles 的 state/procState 是字符串，SSE 里是 {state,timestamp}/{procState,timestamp}。
// 不归一化就会把对象塞进车辆列表，模板 .toLowerCase() 直接抛异常。
type SseVehicleState = Omit<VehicleState, 'state' | 'procState' | 'transportOrder'> & {
  transportOrder?: VehicleReference
  state: string | { state?: string }
  procState: string | { procState?: string }
  // 内核 SSE 把精确位姿序列化成 pose.position；REST 是 precisePosition。
  pose?: { position?: { x: number; y: number; z?: number } | null; orientationAngle?: number | null } | null
}
type VehicleReference = string | { name?: string } | null
type SseOrderState = Omit<OrderState, 'state' | 'processingVehicle' | 'intendedVehicle'> & {
  state: string | { state?: string }
  processingVehicle?: VehicleReference
  intendedVehicle?: VehicleReference
}

function normalizeVehicle(raw: SseVehicleState): VehicleState {
  const state = typeof raw.state === 'string' ? raw.state : raw.state?.state ?? 'UNKNOWN'
  const procState =
    typeof raw.procState === 'string' ? raw.procState : raw.procState?.procState ?? 'IDLE'
  const posePosition = raw.pose?.position
  const precisePosition =
    raw.precisePosition ?? (posePosition && posePosition.x !== undefined ? posePosition : null)
  const orientationAngle = raw.orientationAngle ?? raw.pose?.orientationAngle ?? 0
  const transportOrder = typeof raw.transportOrder === 'string' ? raw.transportOrder : raw.transportOrder?.name ?? null
  return { ...raw, state, procState, precisePosition, orientationAngle, transportOrder }
}

function normalizeOrder(raw: SseOrderState): OrderState {
  const state = typeof raw.state === 'string' ? raw.state : raw.state?.state ?? 'UNKNOWN'
  const vehicleName = (v?: VehicleReference) => typeof v === 'string' ? v : v?.name ?? null
  return { ...raw, state, processingVehicle: vehicleName(raw.processingVehicle), intendedVehicle: vehicleName(raw.intendedVehicle) }
}

function readEvent(e: MessageEvent) {
  let data: { currentObjectState?: SseVehicleState | SseOrderState }
  try {
    data = JSON.parse(e.data)
  } catch {
    return // 坏帧不应打断整个 SSE 事件流
  }
  const cur = data.currentObjectState
  if (!cur || typeof cur.name !== 'string') return
  return cur
}

function applyEvent(cur: SseVehicleState | SseOrderState) {
  if ('procState' in cur) {
    const vehicle = normalizeVehicle(cur)
    vehicleRefresh?.changes.set(vehicle.name, vehicle)
    renderer?.upsertVehicle(vehicle)
    const i = vehicles.findIndex((v) => v.name === vehicle.name)
    if (i >= 0) vehicles[i] = vehicle
    else vehicles.push(vehicle)
  } else if ('driveOrders' in cur || 'state' in cur) {
    const order = normalizeOrder(cur)
    orderChanges.set(order.name, order)
    const i = orders.findIndex((o) => o.name === order.name)
    const normalized = orderForView(order, orders[i])
    if (i >= 0) orders[i] = normalized
    else orders.push(normalized)
    renderer?.upsertOrder(normalized)
    if (orderRefreshTimer === null && !orderRefresh) {
      orderRefreshTimer = window.setTimeout(refreshOrders, 150)
    }
    // 订单结束后内核会陆续放开车辆，但空闲车不一定再推事件：几秒后按 REST 校正一次
    if (TERMINAL_ORDER_STATES.includes(order.state)) scheduleVehicleResync()
  }
}

const resyncTimers = new Set<number>()
function scheduleVehicleResync() {
  for (const delay of [3000, 10000, 30000]) {
    const timer = window.setTimeout(() => {
      resyncTimers.delete(timer)
      void reloadVehicles().catch(() => undefined)
    }, delay)
    resyncTimers.add(timer)
  }
}

function closeRealtime() {
  realtime?.abort()
  realtime = null
  vehicleRefresh?.controller.abort()
  vehicleRefresh = null
  orderRefresh?.abort()
  orderRefresh = null
  orderChanges.clear()
  if (orderRefreshTimer !== null) window.clearTimeout(orderRefreshTimer)
  orderRefreshTimer = null
  for (const timer of resyncTimers) window.clearTimeout(timer)
  resyncTimers.clear()
  if (sseRetryTimer !== null) {
    window.clearTimeout(sseRetryTimer)
    sseRetryTimer = null
  }
  es?.close()
  es = null
}

function scheduleSseReconnect() {
  if (leavingPage || sseRetryTimer !== null || !loggedIn.value) return
  // 指数退避 + 抖动（1.5s → 30s 封顶），避免断线时每 1.5s 反复换票据
  const delay = sseRetryDelay + Math.floor(Math.random() * 500)
  sseRetryTimer = window.setTimeout(() => {
    sseRetryTimer = null
    if (!leavingPage && loggedIn.value) void connectSse()
  }, delay)
  sseRetryDelay = Math.min(sseRetryDelay * 2, 30000)
}

async function connectSse() {
  if (leavingPage || realtime) return
  // 刷新/重连前先关旧连接，避免 Safari 把旧 SSE 留在 6 条同源连接配额里
  closeRealtime()
  realtime = new AbortController()
  const { signal } = realtime
  let source: EventSource
  try {
    // 先换短时票据（长期令牌不进查询串/日志，ADR-016）
    source = await api.sse(signal)
  } catch (e) {
    if (signal.aborted) return
    closeRealtime()
    connState.value = 'error'
    connDetail.value = t('monitor.sseTicketFail', { err: friendlyError(e) })
    if (!(e instanceof HttpError && [401, 403].includes(e.status))) scheduleSseReconnect()
    return
  }
  if (leavingPage || signal.aborted) {
    source.close()
    return
  }
  es = source
  // 先订阅，再取完整快照。加载期间暂存增量，防止 REST 响应覆盖更新的车位。
  // currentObjectState 是完整对象，按类型与名称仅保留最新帧，避免慢快照累积重复事件。
  const pending = new Map<string, SseVehicleState | SseOrderState>()
  function receive(event: Event) {
    if (es !== source) return
    const state = readEvent(event as MessageEvent)
    if (!state) return
    if (connState.value === 'live') applyEvent(state)
    else pending.set(('procState' in state ? 'vehicle:' : 'order:') + state.name, state)
  }
  function disconnect(error?: unknown) {
    if (es !== source) return
    pending.clear()
    closeRealtime()
    clearSelection()
    connState.value = error ? 'error' : 'offline'
    connDetail.value = error ? t('monitor.loadFailed', { err: friendlyError(error) }) : ''
    if (!(error instanceof HttpError && [401, 403].includes(error.status))) scheduleSseReconnect()
  }
  source.onmessage = receive
  for (const name of ['vehicles', '/events/vehicles', 'transportOrders', '/events/transportOrders']) {
    source.addEventListener(name, receive)
  }
  source.addEventListener('proxy-error', () => disconnect())
  source.onerror = () => disconnect()
  source.onopen = async () => {
    if (es !== source) return
    connState.value = 'loading'
    connDetail.value = ''
    try {
      await loadSnapshot(source, signal)
      if (es !== source) return
      connState.value = 'live'
      for (const state of pending.values()) applyEvent(state)
      pending.clear()
      sseRetryDelay = 1500
    } catch (error) {
      disconnect(error)
    }
  }
}

async function loadSnapshot(source: EventSource, signal: AbortSignal) {
  const [ver, snapshot, vs, os, ledger] = await Promise.all([
    api.version(signal).catch(() => null),
    api.plantModel(signal),
    api.vehicles(signal),
    api.orders(signal),
    bff.orders(signal),
  ])
  if (es !== source) return
  clearSelection() // 离线时操作的仍是旧地图，必须在新快照上重新选目标
  if (ver) kernelVer.value = ver.baselineVersion
  const model = restoreTwoWayPaths(snapshot)
  plantModel.value = model
  locations.value = dispatchableLocations(model.locations, model.locationTypes)
  renderer?.setModel(model)
  renderer?.setVehicles(vs)
  vehicles.splice(0, vehicles.length, ...vs)
  setOrders(os, ledger.ledger_states ?? {})
}

async function reloadVehicles() {
  if (connState.value !== 'live' || !realtime) return
  vehicleRefresh?.controller.abort()
  const current = { controller: new AbortController(), changes: new Map<string, VehicleState>() }
  vehicleRefresh = current
  const { signal } = current.controller
  try {
    const vs = await api.vehicles(signal)
    if (signal.aborted) return
    const merged = mergeChanges(vs, current.changes)
    vehicles.splice(0, vehicles.length, ...merged)
    renderer?.setVehicles(merged)
  } catch (error) {
    if (!signal.aborted) message.warning(t('monitor.loadFailed', { err: friendlyError(error) }))
  } finally {
    if (vehicleRefresh === current) vehicleRefresh = null
  }
}

const pickedLevelAction = computed<{ label: string; disabled: boolean; title: string } | null>(() => {
  const v = pickedVehicle.value
  if (!v) return null
  const inService = v.integrationLevel === 'TO_BE_UTILIZED'
  if (inService) {
    return { label: t('monitor.exitDispatch'), disabled: levelBusy.value, title: t('monitor.exitDispatchHint') }
  }
  const status = vehicleStatus(v)
  const offline = status === 'offline' || status === 'error'
  return {
    label: t('monitor.joinDispatch'),
    disabled: levelBusy.value || offline || status === 'paused',
    title: status === 'paused' ? pauseHint(v) : t(offline ? 'monitor.joinDispatchOffline' : 'monitor.joinDispatchHint'),
  }
})

function toggleVehicleLevel() {
  const v = pickedVehicle.value
  const action = pickedLevelAction.value
  if (!v || !action || action.disabled) return
  if (v.integrationLevel === 'TO_BE_UTILIZED') {
    dialog.warning({
      title: t('monitor.exitDispatchTitle', { name: v.name }),
      content: v.transportOrder
        ? t('monitor.exitDispatchBusy')
        : t('monitor.exitDispatchIdle'),
      positiveText: t('monitor.exitDispatch'),
      negativeText: t('common.cancel'),
      onPositiveClick: () => setVehicleLevel(v.name, false),
    })
    return
  }
  void setVehicleLevel(v.name, true)
}

async function setVehicleLevel(name: string, online: boolean) {
  if (levelBusy.value) return
  levelBusy.value = true
  try {
    await api.setIntegrationLevel(name, online ? 'TO_BE_UTILIZED' : 'TO_BE_RESPECTED')
    await reloadVehicles()
    message.success(online ? t('monitor.joinedDispatch', { name }) : t('monitor.leftDispatch', { name }))
  } catch (e) {
    message.error(t('monitor.dispatchChangeFail', { action: online ? t('monitor.joinDispatch') : t('monitor.exitDispatch'), err: friendlyError(e) }))
  } finally {
    levelBusy.value = false
  }
}

async function placeOrder() {
  if (busy.value || connState.value !== 'live') return
  const destination = dest.value
  const location = locations.value.find((l) => l.name === destination)
  const op = operation.value
  if (!location || !operationsFor(location.typeName, plantModel.value?.locationTypes).includes(op)) return
  // 自动选车仅检查是否有候选车辆，分配由内核完成。
  const explicit = selectedVehicle.value
  if (!explicit && !dispatchVehicles.value.some((v) => canDispatch(v) && v.currentPosition)) {
    message.warning(t('monitor.noExecutableVehicle'))
    return
  }
  const target = dispatchVehicle.value
  if (explicit && !target) return
  if (explicit && target && !canDispatch(target)) {
    message.warning(t('monitor.cannotDispatchStatus', { name: target.name, status: statusLabel(vehicleStatus(target)) }))
    return
  }
  busy.value = true
  try {
    const created = await bff.createOrder(destination, explicit, op)
    const notice = orderNotice(created, op === 'NOP' ? destination : `${destination} ${operationLabel(op)}`)
    message[notice.type](notice.text)
    if (dest.value === destination && selectedVehicle.value === explicit && operation.value === op) {
      selection.value = null
      renderer?.setSelection(null)
      clearDispatchTarget()
    }
    await refreshOrders()
    sideTab.value = 'orders'
    orderFilter.value = 'active'
    highlightOrder.value = created?.name ?? null
    window.setTimeout(() => (highlightOrder.value = null), 2400)
  } catch (e) {
    message.error(orderFailure(e))
  } finally {
    busy.value = false
  }
}

function releaseStuck(v: VehicleState) {
  const o = stuckOrderOf(v)
  if (!o || !v.paused || connState.value !== 'live') return
  dialog.warning({
    title: t('monitor.releaseTitle', { name: v.name }),
    content: t('monitor.releaseContent', { order: o.name }),
    positiveText: t('monitor.releaseVehicle'),
    negativeText: t('common.cancel'),
    onPositiveClick: async () => {
      try {
        const latest = vehicles.find((item) => item.name === v.name)
        if (!latest?.paused || stuckOrderOf(latest)?.name !== o.name || connState.value !== 'live') {
          message.warning(t('monitor.pauseBeforeRelease'))
          return
        }
        const result = await bff.releaseStuckOrder(o.name)
        if (result.pending || !result.released) message.warning(t('orders.withdrawPending', { name: o.name }))
        else message.warning(t('monitor.releaseDone', { name: v.name }))
      } catch (e) {
        message.error(t('monitor.releaseFail', { err: friendlyError(e) }))
      } finally {
        await Promise.all([reloadVehicles(), refreshOrders()])
      }
    },
  })
}

async function requestWithdrawal(name: string) {
  withdrawalRequests.add(name)
  try {
    const result = await bff.withdrawOrder(name)
    if (result.pending || withdrawalConfirmed(result)) {
      // 即使紧随其后的快照读取失败，也要保留已收到的回执。
      const current = orders.find((o) => o.name === name)
      if (current && !TERMINAL_ORDER_STATES.includes(current.state)) {
        current.state = result.pending ? 'WITHDRAWING' : 'WITHDRAWN'
        ledgerStates[name] = current.state
        renderer?.upsertOrder(current)
      }
    }
    return result
  } finally {
    withdrawalRequests.delete(name)
  }
}

function withdraw(name: string) {
  dialog.warning({
    title: t('monitor.withdrawTitle'),
    content: t('orders.withdrawContent', { name }),
    positiveText: t('monitor.withdrawAction'),
    negativeText: t('common.cancel'),
    onPositiveClick: async () => {
      try {
        const result = await requestWithdrawal(name)
        message.warning(withdrawalNotice(name, result))
      } catch (e) {
        message.error(t('orders.withdrawFailed', { err: friendlyError(e) }))
      } finally {
        await refreshOrders()
      }
    },
  })
}

const moreOptions = computed<DropdownOption[]>(() => [
  {
    key: 'online',
    label: t('monitor.joinAll'),
    icon: () => h(Power, { size: 15, strokeWidth: 1.75 }),
  },
  { type: 'divider', key: 'd1' },
  {
    key: 'clear',
    label: t('monitor.withdrawAll'),
    disabled: !orders.some(isActiveOrder),
    icon: () => h(Trash2, { size: 15, strokeWidth: 1.75 }),
    props: { style: 'color: var(--err)' },
  },
])
function onMore(key: string) {
  if (key === 'online') void bringVehiclesOnline()
  else if (key === 'clear') clearActiveOrders()
}

async function bringVehiclesOnline() {
  const targets = vehicles.filter((v) => vehicleStatus(v) === 'standby')
  if (!targets.length) {
    const allJoined = vehicles.length && vehicles.every((v) => v.integrationLevel === 'TO_BE_UTILIZED')
    message.info(t(allJoined ? 'monitor.allJoined' : 'monitor.noneToJoin'))
    return
  }
  const results = await Promise.allSettled(targets.map((v) => api.setIntegrationLevel(v.name, 'TO_BE_UTILIZED')))
  await reloadVehicles()
  const ok = results.filter((r) => r.status === 'fulfilled').length
  if (ok === targets.length) message.success(t('monitor.joinResult', { n: ok }))
  else message.warning(t('monitor.joinPartial', { ok, total: targets.length }))
}

function clearActiveOrders() {
  const active = orders.filter(isActiveOrder)
  if (!active.length) return
  dialog.error({
    title: t('monitor.withdrawAllTitle', { n: active.length }),
    content: t('monitor.withdrawAllContent'),
    positiveText: t('monitor.withdrawAllAction'),
    negativeText: t('common.cancel'),
    onPositiveClick: async () => {
      const results = await Promise.allSettled(active.map((o) => requestWithdrawal(o.name)))
      await refreshOrders()
      const ok = results.filter((r) => r.status === 'fulfilled' && withdrawalConfirmed(r.value)).length
      if (ok === active.length) message.warning(t('monitor.withdrawAllDone', { n: ok }))
      else message.warning(t('monitor.withdrawAllPartial', { ok, total: active.length }))
    },
  })
}

async function startRealtime() {
  leavingPage = false
  connState.value = 'loading'
  clearSelection()
  await connectSse()
}

function handlePageHide() {
  // 刷新/关闭/跳转：Safari 必须显式 close，否则旧 SSE 会占住同源连接
  leavingPage = true
  closeRealtime()
}

function handlePageShow(event: PageTransitionEvent) {
  if (event.persisted && loggedIn.value) {
    // 从 bfcache 返回：连接已断，重新建
    leavingPage = false
    void startRealtime()
  }
}

function handleGlobalKey(event: KeyboardEvent) {
  const tag = (event.target as HTMLElement | null)?.tagName
  if (tag === 'INPUT' || tag === 'TEXTAREA') return
  if (event.key === '/') {
    event.preventDefault()
    dispatchBar.value?.openSearch()
  } else if (event.key === 'Escape') {
    if (yielding.value) cancelYield()
    else clearSelection()
  }
  else if (event.key === '+' || event.key === '=') renderer?.zoomIn()
  else if (event.key === '-') renderer?.zoomOut()
  else if (event.key === '0') renderer?.resetView()
}

onMounted(() => {
  window.addEventListener('pagehide', handlePageHide)
  window.addEventListener('beforeunload', handlePageHide)
  window.addEventListener('pageshow', handlePageShow)
  window.addEventListener('keydown', handleGlobalKey)
  clockTimer = window.setInterval(() => {
    clock.value = Date.now()
  }, 1000)
  if (canvasEl.value) {
    renderer = createRenderer(canvasEl.value)
    renderer.setLayers(layers)
    renderer.onViewChange((z) => (zoomLevel.value = z))
    resizeObserver = new ResizeObserver(() => renderer?.resize())
    resizeObserver.observe(canvasEl.value)
  }
  startRealtime().catch((e) => {
    connState.value = 'error'
    connDetail.value = t('monitor.loadFailed', { err: friendlyError(e) })
  })
})

onBeforeUnmount(() => {
  leavingPage = true
  if (clockTimer !== null) window.clearInterval(clockTimer)
  window.removeEventListener('pagehide', handlePageHide)
  window.removeEventListener('beforeunload', handlePageHide)
  window.removeEventListener('pageshow', handlePageShow)
  window.removeEventListener('keydown', handleGlobalKey)
  closeRealtime()
  resizeObserver?.disconnect()
  renderer?.dispose()
  renderer = null
})
</script>

<template>
  <div class="monitor">
    <header class="page-head topbar">
      <span class="page-title">{{ t('nav.monitor') }}</span>
      <NTooltip>
        <template #trigger>
          <span class="conn" :class="connState === 'live' ? 'ok' : 'warn'">
            <span class="dot" :class="connState === 'live' ? 'ok live' : 'warn'" />
            {{ connState === 'live' ? t('monitor.live') : connState === 'offline' ? t('monitor.disconnected') : connState === 'error' ? (connDetail || t('monitor.loading')) : t('monitor.loading') }}
          </span>
        </template>
        {{ connState === 'live' ? t('monitor.connectedKernel', { ver: kernelVer }) : connState === 'loading' ? t('monitor.loading') : (connDetail || t('monitor.reconnecting')) }}
      </NTooltip>
      <div class="actions">
        <DispatchBar
          ref="dispatchBar"
          v-model:dest="dest"
          v-model:vehicle="selectedVehicle"
          v-model:operation="operation"
          :locations="locations"
          :location-types="plantModel?.locationTypes"
          :vehicles="dispatchVehicles"
          :busy="busy || connState !== 'live'"
          :distance="dispatchDistance"
          @place="placeOrder"
          @preview="previewDest"
          @intent="(on: boolean) => (dispatchIntent = on)"
          @clear="onClearDestination"
        />
        <NDropdown trigger="click" placement="bottom-end" :options="moreOptions" @select="onMore">
          <button class="icon-btn" :aria-label="t('common.more')">
            <Ellipsis :size="16" :stroke-width="1.75" />
          </button>
        </NDropdown>
      </div>
    </header>

    <main class="body">
      <div class="stage">
        <canvas
          ref="canvasEl"
          class="canvas"
          :class="{ dragging }"
          @pointerdown="onCanvasDown"
          @pointermove="onCanvasMove"
          @pointerup="onCanvasUp"
          @pointerleave="onCanvasLeave"
          @wheel="onWheel"
        />
        <div v-if="hoverTip" class="map-tip" :style="{ left: hoverTip.x + 'px', top: hoverTip.y + 'px' }">
          <b>{{ hoverTip.text }}</b>
          <span v-if="hoverTip.sub">{{ hoverTip.sub }}</span>
        </div>

        <div v-if="yielding" class="yield-bar" role="dialog" :aria-label="t('monitor.yieldTitle', { name: yielding.blocker })">
          <div class="yb-head">
            <b>{{ t('monitor.yieldTitle', { name: yielding.blocker }) }}</b>
            <span>{{ t('monitor.yieldHint') }}</span>
          </div>
          <div class="yb-row">
          <div class="yb-spots" role="radiogroup">
            <button
              v-for="(sp, i) in yielding.spots"
              :key="sp.point"
              role="radio"
              :aria-checked="yielding.chosen === sp.point"
              :class="{ on: yielding.chosen === sp.point }"
              @click="chooseYield(sp.point)"
            >
              <span class="yb-n">{{ i + 1 }}</span>
              <span class="mono">{{ sp.point }}</span>
              <small>{{ formatDistance(sp.distance) }}</small>
            </button>
            <button v-if="yieldChosenOutside" class="on" role="radio" aria-checked="true">
              <span class="yb-n">✓</span>
              <span class="mono">{{ yielding.chosen }}</span>
            </button>
          </div>
          <div class="yb-actions">
            <button class="ghost" @click="cancelYield">{{ t('monitor.yieldCancel') }}</button>
            <button class="primary" :disabled="!yielding.chosen || yieldBusy || connState !== 'live'" @click="confirmYield">{{ t('monitor.yieldConfirm') }}</button>
          </div>
          </div>
        </div>

        <div v-if="!yielding" class="legend" :aria-label="t('monitor.vehicleLegend')">
          <span v-for="st in (['executing', 'idle', 'charging', 'standby', 'error'] as const)" :key="st" class="li">
            <i class="sw" :style="{ background: VEHICLE_STATUS[st].color }" />{{ statusLabel(st) }}
          </span>
        </div>

        <div class="map-ctrl">
          <NPopover trigger="click" placement="top-end" :show-arrow="false" raw>
            <template #trigger>
              <button class="ctrl-btn" :aria-label="t('monitor.layers')" :title="t('monitor.layers')">
                <Layers :size="16" :stroke-width="1.75" />
              </button>
            </template>
            <div class="layer-panel">
              <div class="layer-title">{{ t('monitor.mapDisplay') }}</div>
              <div v-for="item in LAYER_ITEMS" :key="item.key" class="layer-row" @click="layers[item.key] = !layers[item.key]">
                <span>{{ item.label }}</span>
                <NSwitch :value="layers[item.key]" size="small" @click.stop @update:value="(v: boolean) => (layers[item.key] = v)" />
              </div>
              <div class="layer-title">{{ t('monitor.vehicleColors') }}</div>
              <div class="loc-legend">
                <span v-for="st in (['executing', 'idle', 'charging', 'error', 'standby'] as const)" :key="st">
                  <i class="sw" :style="{ background: VEHICLE_STATUS[st].color }" />{{ statusLabel(st) }}
                </span>
              </div>
              <div class="layer-title">{{ t('monitor.locationTypes') }}</div>
              <div class="loc-legend">
                <span v-for="kd in (['transfer', 'charge', 'work', 'door'] as const)" :key="kd">
                  <i class="lg" :class="`lg-${kd}`" :style="{ backgroundColor: LOCATION_KIND_COLOR[kd] }" />{{ locationKindLabel(kd) }}
                </span>
              </div>
            </div>
          </NPopover>
          <div class="ctrl-group">
            <button class="ctrl-btn" :aria-label="t('monitor.zoomIn')" :title="t('monitor.zoomIn')" @click="mapCtl.zoomIn">
              <Plus :size="16" :stroke-width="1.75" />
            </button>
            <span class="zoom-num">{{ Math.round(zoomLevel * 100) }}%</span>
            <button class="ctrl-btn" :aria-label="t('monitor.zoomOut')" :title="t('monitor.zoomOut')" @click="mapCtl.zoomOut">
              <Minus :size="16" :stroke-width="1.75" />
            </button>
          </div>
          <button class="ctrl-btn" :aria-label="t('monitor.fitView')" :title="t('monitor.fitView')" @click="mapCtl.reset">
            <Maximize :size="15" :stroke-width="1.75" />
          </button>
        </div>
      </div>

      <aside class="side">
        <template v-if="selection">
          <div class="detail-bar">
            <button class="ghost back" @click="clearSelection">
              <ArrowLeft :size="16" :stroke-width="1.75" />
              {{ sideTab === 'orders' ? t('monitor.orders') : t('monitor.vehicles') }}
            </button>
          </div>

          <div v-if="pickedVehicle" class="detail">
            <div class="d-head">
              <span class="d-icon" :style="{ color: vehicleNow.color, background: vehicleNow.color + '14' }">
                <Truck :size="20" :stroke-width="1.75" />
              </span>
              <div class="d-title">
                <h3>{{ pickedVehicle.name }}</h3>
              </div>
              <NDropdown trigger="click" placement="bottom-end" :options="vehicleMenuOptions" @select="onVehicleMenu">
                <button class="ghost icon-btn" :aria-label="t('common.more')">
                  <Ellipsis :size="16" :stroke-width="1.75" />
                </button>
              </NDropdown>
            </div>

            <dl class="kv-list">
              <div>
                <dt>{{ t('common.status') }}</dt>
                <dd class="status-cell"><span class="dot" :class="vehicleNow.tone" />{{ vehicleNow.label }}</dd>
              </div>
              <div v-if="pickedBlock">
                <dt>{{ t('monitor.ahead') }}</dt>
                <dd class="dd-row">
                  <span
                    class="blocked-copy"
                    :title="t('monitor.occupiedBy', { point: pickedBlock.destinationPoint, name: pickedBlock.blocker.name })"
                  >
                    {{ t('monitor.occupiedBy', { point: pickedBlock.destinationPoint, name: pickedBlock.blocker.name }) }}
                    <span v-if="!pickedBlock.confirmed" class="muted">{{ t('monitor.waitYield') }}</span>
                    <span v-else-if="!canYield(pickedBlock.blocker) && pickedBlock.blocker.transportOrder" class="muted">{{ t('monitor.willYieldAfterTask') }}</span>
                    <span v-else-if="!canYield(pickedBlock.blocker)" class="muted">{{ t('monitor.handleBlockerFirst') }}</span>
                  </span>
                  <button
                    v-if="pickedBlock.confirmed && detailAction"
                    class="row-action"
                    :title="detailAction.label"
                    :disabled="!!yielding"
                    @click="detailAction.run()"
                  >
                    {{ t('monitor.assignYieldShort') }}
                  </button>
                </dd>
              </div>

              <div v-if="pickedStuck">
                <dt>{{ t('monitor.orders') }}</dt>
                <dd class="dd-row">
                  <span class="mono muted">{{ pickedStuck.name }}</span>
                  <span class="dd-right">
                    <span class="o-op">{{ orderStateLabel(pickedStuck.state, pickedStuck) }}</span>
                    <button v-if="detailAction" class="text-action danger-text" @click="detailAction.run()">
                      {{ detailAction.label }}
                    </button>
                  </span>
                </dd>
              </div>

              <template v-else-if="pickedOrder">
                <div v-if="orderStops(pickedOrder).length > 1" class="stops-row">
                  <dt>{{ t('monitor.route') }}</dt>
                  <dd>
                    <ol class="mini-stops">
                      <li v-for="(st, i) in orderStops(pickedOrder)" :key="i" :class="st.status">
                        <span class="ms-num">{{ i + 1 }}</span>
                        <span class="ms-loc">{{ st.location }}</span>
                        <span v-if="st.operation !== 'NOP' && st.operation !== 'MOVE'" class="o-op">{{ operationLabel(st.operation) }}</span>
                      </li>
                    </ol>
                  </dd>
                </div>
                <div v-else>
                  <dt>{{ autoOrderKind(pickedOrder) ? autoOrderLabel(autoOrderKind(pickedOrder)!) : t('monitor.to') }}</dt>
                  <dd class="dd-row">
                    <span>{{ orderDestination(pickedOrder) || '—' }}</span>
                    <span v-if="orderOp(pickedOrder)" class="o-op">{{ orderOp(pickedOrder) }}</span>
                  </dd>
                </div>
                <div>
                  <dt>{{ t('monitor.progress') }}</dt>
                  <dd class="progress-cell">
                    <span class="pbar" :class="vehicleNow.tone">
                      <i v-for="n in 4" :key="n" :class="{ on: orderStage(pickedOrder.state) >= n }" />
                    </span>
                    <span class="pstage">{{ orderProgress(pickedOrder) }}</span>
                  </dd>
                </div>
                <div>
                  <dt>{{ t('monitor.orders') }}</dt>
                  <dd class="dd-row">
                    <span class="mono muted">{{ pickedOrder.name }}</span>
                    <button
                      v-if="isActiveOrder(pickedOrder) && !autoOrderKind(pickedOrder)"
                      class="text-action danger-text"
                      @click="withdraw(pickedOrder.name)"
                    >
                      {{ t('monitor.withdraw') }}
                    </button>
                  </dd>
                </div>
              </template>

              <div v-if="pickedEnding && !pickedStuck">
                <dt>{{ t('monitor.note') }}</dt>
                <dd>{{ t('monitor.endingDetail', { state: orderStateLabel(pickedEnding.order.state, pickedEnding.order) }) }}</dd>
              </div>
              <div v-else-if="!pickedStuck && vehicleNow.sentence">
                <dt>{{ t('monitor.note') }}</dt>
                <dd>
                  {{ vehicleNow.sentence }}
                  <button
                    v-if="vehicleStatus(pickedVehicle) === 'paused' && devicePaused(pickedVehicle)"
                    class="text-action"
                    @click="emit('open-vehicle', pickedVehicle.name)"
                  >{{ t('monitor.checkVehicle') }}</button>
                </dd>
              </div>

              <div><dt>{{ t('monitor.position') }}</dt><dd class="mono">{{ pickedVehicle.currentPosition ?? t('monitor.notReported') }}</dd></div>
              <div>
                <dt>{{ t('monitor.battery') }}</dt>
                <dd class="energy-cell" :class="{ low: (pickedVehicle.energyLevel ?? 100) < LOW_BATTERY }">
                  <span class="energy-bar"><i :style="{ width: (pickedVehicle.energyLevel ?? 0) + '%' }" /></span>
                  {{ pickedVehicle.energyLevel ?? '—' }}%
                </dd>
              </div>
              <div v-if="pickedVehicle.integrationLevel !== 'TO_BE_UTILIZED'">
                <dt>{{ t('monitor.dispatch') }}</dt>
                <dd>{{ integrationLabel(pickedVehicle.integrationLevel) }}</dd>
              </div>
            </dl>

            <div v-if="pickedLevelAction" class="detail-actions">
              <button
                class="level-btn"
                :class="{ primary: pickedVehicle.integrationLevel !== 'TO_BE_UTILIZED', leave: pickedVehicle.integrationLevel === 'TO_BE_UTILIZED' }"
                :disabled="pickedLevelAction.disabled"
                :title="pickedLevelAction.title"
                @click="toggleVehicleLevel"
              >
                <Power :size="15" :stroke-width="1.75" />
                {{ levelBusy ? t('common.processing') : pickedLevelAction.label }}
              </button>
            </div>
          </div>

          <div v-else-if="pickedLocation && pickedLocationMeta" class="detail">
            <div class="d-head">
              <span class="d-icon loc" :style="{ background: LOCATION_KIND_COLOR[locationKind(pickedLocation.typeName)] }"><MapPin :size="20" :stroke-width="1.75" /></span>
              <div class="d-title">
                <h3>{{ pickedLocation.name }}</h3>
                <span class="tag">{{ pickedLocationMeta.kindLabel }}</span>
              </div>
            </div>
            <dl class="kv-list">
              <div>
                <dt>{{ t('monitor.vehicles') }}</dt>
                <dd>{{ vehiclesAtLocation(pickedLocation).map((v) => v.name).join(', ') || t('vehicle.status.idle.label') }}</dd>
              </div>
              <div v-if="pickedLocationMeta.ops.length"><dt>{{ t('monitor.operations') }}</dt><dd>{{ pickedLocationMeta.ops.join('、') }}</dd></div>
              <div>
                <dt>{{ t('monitor.stopPoint') }}</dt>
                <dd class="chips">
                  <button v-for="link in pickedLocation.links" :key="link.pointName" class="chip mono" @click="selectPointByName(link.pointName)">
                    {{ link.pointName }}
                  </button>
                  <span v-if="!pickedLocation.links.length" class="muted">{{ t('monitor.unlinked') }}</span>
                </dd>
              </div>
              <div><dt>{{ t('monitor.coordinates') }}</dt><dd class="mono">{{ fmtPos(pickedLocation.position) }}</dd></div>
            </dl>
            <p v-if="!pickedLocationMeta.dispatchable" class="hint">{{ t('monitor.notDispatchable') }}</p>
          </div>

          <div v-else-if="pickedPoint" class="detail">
            <div class="d-head">
              <span class="d-icon"><MousePointerClick :size="20" :stroke-width="1.75" /></span>
              <div class="d-title">
                <h3 class="mono">{{ pickedPoint.name }}</h3>
                <span class="tag">{{ pickedPoint.type === 'PARK_POSITION' ? t('monitor.parkingSpot') : t('monitor.pointType') }}</span>
              </div>
            </div>
            <dl class="kv-list">
              <div><dt>{{ t('monitor.vehicles') }}</dt><dd>{{ vehiclesAtPoint(pickedPoint.name).map((v) => v.name).join(', ') || t('common.none') }}</dd></div>
              <div>
                <dt>{{ t('monitor.locations') }}</dt>
                <dd class="chips">
                  <button v-for="l in locationsForPoint(pickedPoint.name)" :key="l.name" class="chip" @click="selectLocationByName(l.name)">
                    {{ l.name }}
                  </button>
                  <span v-if="!locationsForPoint(pickedPoint.name).length" class="muted">{{ t('common.none') }}</span>
                </dd>
              </div>
              <div><dt>{{ t('monitor.connections') }}</dt><dd>{{ t('monitor.connectionsText', pointConnections) }}</dd></div>
              <div><dt>{{ t('monitor.coordinates') }}</dt><dd class="mono">{{ fmtPos(pickedPoint.position) }}</dd></div>
            </dl>
          </div>

          <div v-else-if="pickedPath" class="detail">
            <div class="d-head">
              <span class="d-icon"><component :is="pathIcon" :size="20" :stroke-width="1.75" /></span>
              <div class="d-title">
                <h3>{{ t('monitor.path') }}</h3>
                <span class="tag" :class="{ err: pickedPath.locked }">{{ pickedPath.locked ? t('monitor.locked') : t(pathKind(pickedPath, !!pathPair)) }}</span>
              </div>
            </div>
            <PathPicker :paths="pathChoices" :selected="pickedPath" :pair="pathPair"
              @pick="select({ kind: 'path', name: $event })" @point="selectPointByName" />
            <dl class="kv-list">
              <div><dt>{{ t('monitor.length') }}</dt><dd>{{ pickedPath.length != null ? `${(pickedPath.length / 1000).toFixed(2)} m` : '—' }}</dd></div>
              <div><dt>{{ t(pickedPath.returnPathName ? 'monitor.speedLimit' : 'editor.speedLimit') }}</dt><dd>{{ pickedPath.maxVelocity / 1000 }} m/s</dd></div>
              <div v-if="pickedPath.maxReverseVelocity > 0"><dt>{{ t('editor.reverseSpeedLimit') }}</dt><dd>{{ pickedPath.maxReverseVelocity / 1000 }} m/s</dd></div>
              <div v-if="blocksForPath(pickedPath.name).length"><dt>{{ t('monitor.blocks') }}</dt><dd>{{ blocksForPath(pickedPath.name).map((b) => b.name).join('、') }}</dd></div>
              <div v-if="pathEnvelopeKeys(pickedPath.name).length"><dt>{{ t('monitor.envelopes') }}</dt><dd>{{ pathEnvelopeKeys(pickedPath.name).join('、') }}</dd></div>
            </dl>
          </div>
        </template>

        <template v-else>
          <div class="fleet" role="group" :aria-label="t('monitor.fleetOverview')">
            <button
              v-for="c in FLEET_CELLS"
              :key="c.key"
              class="f-cell"
              :class="{ on: fleetFilter === c.key, alert: c.key === 'attention' && fleet.attention > 0, zero: fleet[c.key] === 0 }"
              :aria-pressed="fleetFilter === c.key"
              :disabled="fleet[c.key] === 0 && fleetFilter !== c.key"
              @click="toggleFleetFilter(c.key)"
            >
              <span class="f-num">{{ fleet[c.key] }}</span>
              <span class="f-label"><i class="dot" :class="c.dot" />{{ c.label }}</span>
            </button>
          </div>

          <div class="tabs" role="tablist">
            <button role="tab" :class="{ active: sideTab === 'vehicles' }" @click="sideTab = 'vehicles'">
              {{ t('monitor.vehicles') }} <span class="count">{{ vehicles.length }}</span>
            </button>
            <button role="tab" :class="{ active: sideTab === 'orders' }" @click="sideTab = 'orders'">
              {{ t('monitor.orders') }} <span class="count">{{ orderCounts.active }}</span>
              <span v-if="orderCounts.abnormal" class="tab-alert">{{ orderCounts.abnormal }}</span>
            </button>
          </div>

          <div v-if="sideTab === 'vehicles'" class="list">
            <div v-if="fleetFilter" class="filter-note">
              Only “{{ FLEET_CELLS.find((c) => c.key === fleetFilter)!.label }}”
              <button class="ghost small" @click="fleetFilter = null">{{ t('orders.showAll') }}</button>
            </div>
            <button
              v-for="v in sortedVehicles"
              :key="v.name"
              class="vrow"
              :class="{ dim: bucketOf(v) === 'off' }"
              @click="selectVehicle(v.name)"
            >
              <span class="v-mark" :style="{ background: ROW_COLOR[rowOf(v).tone] }" />
              <span class="v-main">
                <span class="v-name">{{ v.name }}</span>
                <span class="v-sub" :class="rowOf(v).tone === 'err' || rowOf(v).tone === 'warn' ? rowOf(v).tone : ''">{{ rowOf(v).text }}</span>
              </span>
              <span class="v-side">
                <span class="tag" :class="rowOf(v).tone">{{ rowOf(v).label }}</span>
                <span v-if="bucketOf(v) !== 'off' && (v.energyLevel ?? 100) < LOW_BATTERY" class="v-energy low">
                  <BatteryLow :size="13" :stroke-width="1.75" />{{ v.energyLevel }}%
                </span>
              </span>
            </button>
            <div v-if="!vehicles.length" class="empty small">{{ t('monitor.noVehicles') }}</div>
          </div>

          <div v-else class="list">
            <div class="filters" role="tablist">
              <button
                v-for="f in ORDER_FILTERS"
                :key="f.key"
                :class="{ active: orderFilter === f.key, alert: f.key === 'abnormal' && orderCounts.abnormal > 0 }"
                @click="orderFilter = f.key"
              >
                {{ f.label }}<span class="fc">{{ orderCounts[f.key] }}</span>
              </button>
            </div>
            <div
              v-for="o in visibleOrders"
              :key="o.name"
              class="ocard"
              :class="{ flash: highlightOrder === o.name, clickable: !!o.processingVehicle }"
              @click="focusOrder(o)"
            >
              <div class="ocard-top">
                <span class="o-dest">
                  <MapPin :size="14" :stroke-width="1.75" />
                  <span class="o-text" :title="orderRoute(o)">{{ orderRoute(o) || '—' }}</span>
                </span>
                <span class="tag" :class="orderTone(o.state, o)">{{ orderStateLabel(o.state, o) }}</span>
              </div>
              <div class="ocard-meta">
                <span class="o-veh">
                  <Truck :size="13" :stroke-width="1.75" />
                  <span class="o-text" :title="o.processingVehicle || o.intendedVehicle || undefined">{{ orderVehicleLabel(o.state, o.processingVehicle, o.intendedVehicle) }}</span>
                </span>
                <span v-if="orderOp(o)" class="o-op" :title="`${t('dispatch.afterArrival')} · ${orderOp(o)}`">
                  <span class="o-text">{{ orderOp(o) }}</span>
                </span>
                <span v-else-if="autoLabel(o)" class="o-op auto">{{ autoLabel(o) }}</span>
                <span v-if="insightOf(o).ageSeconds >= 30 && isActiveOrder(o)" class="o-age" :class="{ warn: insightOf(o).stalled }">
                  <Clock :size="12" :stroke-width="1.75" />{{ formatDuration(insightOf(o).ageSeconds) }}
                </span>
              </div>
              <div v-if="orderProblem(o)" class="ocard-hint warn">
                {{ orderProblem(o) }}
              </div>
              <div v-else-if="insightOf(o).reason && (insightOf(o).stalled || insightOf(o).category === 'abnormal')" class="ocard-hint warn">
                {{ insightOf(o).reason }}
              </div>
              <div v-else-if="queueHints.has(o.name)" class="ocard-wait">{{ queueHints.get(o.name) }}</div>
              <div v-if="isActiveOrder(o)" class="steps">
                <span class="seg" :class="{ on: orderStage(o.state) >= 1 }" />
                <span class="seg" :class="{ on: orderStage(o.state) >= 2 }" />
                <span class="seg" :class="{ on: orderStage(o.state) >= 3 }" />
                <span class="seg" :class="{ on: orderStage(o.state) >= 4 }" />
              </div>
              <div class="ocard-foot">
                <span class="mono muted">{{ o.name }}</span>
                <button
                  v-if="isActiveOrder(o)"
                  class="ghost small danger-text"
                  :title="t('monitor.withdrawTask')"
                  :aria-label="t('monitor.withdrawTask')"
                  @click.stop="withdraw(o.name)"
                >
                  <X :size="13" :stroke-width="2" />{{ t('monitor.withdrawShort') }}
                </button>
              </div>
            </div>
            <div v-if="!visibleOrders.length" class="empty small">
              {{ emptyOrderText() }}
              <span v-if="orderFilter === 'active'" class="muted">{{ t('monitor.searchDestinationHint') }}</span>
            </div>
          </div>
        </template>
      </aside>
    </main>
  </div>
</template>

<style scoped>
.monitor {
  display: flex;
  flex-direction: column;
  height: 100%;
}
.topbar {
  flex-wrap: wrap;
  gap: 10px 12px;
}
.conn {
  display: inline-flex;
  max-width: 100%;
  overflow-wrap: anywhere;
  align-items: center;
  gap: 7px;
  min-height: 24px;
  padding: 0 9px;
  border-radius: var(--radius-xs);
  background: var(--ok-soft);
  color: var(--ok);
  font-size: 12.5px;
  font-weight: 500;
  cursor: default;
}
.conn.warn {
  background: var(--warn-soft);
  color: var(--warn);
}
.actions {
  margin-left: auto;
  max-width: 100%;
  display: flex;
  align-items: center;
  gap: 8px;
}

.body {
  flex: 1;
  display: flex;
  min-height: 0;
}
.stage {
  position: relative;
  flex: 1;
  min-width: 0;
  display: flex;
}
.canvas {
  flex: 1;
  min-width: 0;
  cursor: grab;
  touch-action: none;
}
.canvas.dragging {
  cursor: grabbing;
}
.map-tip {
  position: fixed;
  z-index: 50;
  pointer-events: none;
  display: flex;
  flex-direction: column;
  gap: 1px;
  max-width: 280px;
  padding: 7px 10px;
  border-radius: 8px;
  background: #151a21;
  color: #fff;
  font-size: 12.5px;
  line-height: 1.4;
  box-shadow: var(--shadow-float);
}
.map-tip span {
  color: rgba(255, 255, 255, 0.68);
  font-size: 12px;
}

.legend {
  position: absolute;
  left: 16px;
  bottom: 16px;
  display: flex;
  align-items: center;
  gap: 14px;
  height: 32px;
  padding: 0 12px;
  background: rgba(255, 255, 255, 0.94);
  backdrop-filter: blur(6px);
  border: 1px solid var(--border);
  border-radius: 10px;
  box-shadow: var(--shadow);
  font-size: 12px;
  color: var(--text-2);
}
.li {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  white-space: nowrap;
}
.yield-bar {
  position: absolute;
  left: 50%;
  bottom: 72px;
  transform: translateX(-50%);
  display: flex;
  flex-direction: column;
  gap: 10px;
  width: max-content;
  max-width: calc(100% - 32px);
  padding: 14px;
  border-radius: 16px;
  background: rgba(255, 255, 255, 0.92);
  backdrop-filter: saturate(180%) blur(20px);
  box-shadow: var(--shadow-float);
  animation: rise 0.22s var(--ease);
}
@keyframes rise {
  from {
    opacity: 0;
    transform: translate(-50%, 8px);
  }
}
.yb-head {
  display: flex;
  align-items: baseline;
  gap: 10px;
  padding: 0 2px;
  white-space: nowrap;
}
.yb-head b {
  font-size: 13.5px;
  font-weight: 600;
}
.yb-head span {
  font-size: 12px;
  color: var(--muted);
}
.yb-spots {
  display: flex;
  gap: 6px;
}
.yb-spots button,
.yb-spots button:hover:not(:disabled) {
  height: 36px;
  gap: 7px;
  padding: 0 11px;
  border: none;
  border-radius: 10px;
  background: var(--raised);
  box-shadow: none;
  font-weight: 500;
}
.yb-spots button.on,
.yb-spots button.on:hover:not(:disabled) {
  background: var(--accent);
  color: #fff;
}
.yb-spots .mono {
  font-size: 12.5px;
}
.yb-spots small {
  font-size: 11.5px;
  font-weight: 400;
  opacity: 0.7;
}
.yb-n {
  width: 17px;
  height: 17px;
  display: grid;
  place-items: center;
  border-radius: 50%;
  background: var(--panel);
  color: var(--accent);
  font-size: 10.5px;
  font-weight: 700;
}
.yb-row {
  display: flex;
  align-items: center;
  gap: 14px;
}
.yb-actions {
  display: flex;
  gap: 6px;
  margin-left: auto;
}
.yb-actions button {
  height: 36px;
  border-radius: 10px;
}
.sw {
  width: 10px;
  height: 10px;
  border-radius: 50%;
}
.map-ctrl {
  position: absolute;
  right: 16px;
  bottom: 16px;
  display: flex;
  align-items: center;
  gap: 8px;
}
.ctrl-group {
  display: flex;
  align-items: center;
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 10px;
  box-shadow: var(--shadow);
}
.ctrl-group .ctrl-btn {
  border: none;
  box-shadow: none;
  background: transparent;
}
.ctrl-btn {
  width: 32px;
  height: 32px;
  padding: 0;
  border-radius: 10px;
  border-color: var(--border);
  box-shadow: var(--shadow);
  color: var(--text-2);
}
.zoom-num {
  min-width: 40px;
  text-align: center;
  font-family: var(--font-mono);
  font-size: 11.5px;
  color: var(--muted);
}
.layer-panel {
  width: 240px;
  padding: 12px;
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 12px;
  box-shadow: var(--shadow-float);
}
.layer-title {
  margin: 4px 0 6px;
  font-size: 12px;
  color: var(--muted);
}
.layer-title + .layer-row {
  margin-top: 0;
}
.layer-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  height: 32px;
  font-size: 13px;
  cursor: pointer;
}
.layer-row + .layer-title {
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px solid var(--border);
}
.loc-legend {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 8px;
  font-size: 12.5px;
  color: var(--text-2);
}
.loc-legend span {
  display: flex;
  align-items: center;
  gap: 7px;
}
.lg {
  width: 20px;
  height: 20px;
  border-radius: 50%;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.2);
  background-position: center !important;
  background-repeat: no-repeat !important;
  background-size: 11px !important;
}
.lg-transfer { background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='%23ffffff' stroke-width='2.4' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M11 21.73a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73z'/%3E%3Cpath d='M12 22V12M3.29 7 12 12l8.71-5'/%3E%3C/svg%3E"); }
.lg-charge { background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='%23ffffff' stroke-width='2.4' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M15.914 4a1.5 1.5 0 0 0-2.474-1.561l-9 9A1.5 1.5 0 0 0 5.5 14h4.002a.5.5 0 0 1 .471.666L8.086 20a1.5 1.5 0 0 0 2.475 1.56l9-9A1.5 1.5 0 0 0 18.5 10h-3.997a.5.5 0 0 1-.472-.667z'/%3E%3C/svg%3E"); }
.lg-work { background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='%23ffffff' stroke-width='2.4' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.106-3.105c.32-.322.863-.22.983.218a6 6 0 0 1-8.259 7.057l-7.91 7.91a1 1 0 0 1-2.999-3l7.91-7.91a6 6 0 0 1 7.057-8.259c.438.12.54.662.219.984z'/%3E%3C/svg%3E"); }
.lg-door { background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='%23ffffff' stroke-width='2.4' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M19 21V5a2 2 0 0 0-2-2H7a2 2 0 0 0-2 2v16M2 21h20M9 12h.01'/%3E%3C/svg%3E"); }

/* ---- 右栏 ---- */
.side {
  width: 368px;
  flex: none;
  display: flex;
  flex-direction: column;
  min-height: 0;
  background: var(--panel);
  border-left: 1px solid var(--border);
}
.fleet {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 6px;
  margin: 16px 16px 0;
}
.f-cell {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 6px;
  min-width: 0;
  height: auto;
  padding: 10px 11px;
  border: none;
  border-radius: 12px;
  background: var(--panel-2);
  box-shadow: none;
  text-align: left;
  font-weight: 400;
}
.f-cell:hover:not(:disabled) {
  background: var(--raised);
}
.f-cell:disabled {
  opacity: 1;
  cursor: default;
}
.f-cell.zero .f-num {
  color: var(--muted);
  font-weight: 500;
}
.f-cell.on {
  background: var(--accent-soft);
  box-shadow: inset 0 0 0 1.5px var(--accent);
}
.f-num {
  font-size: 22px;
  font-weight: 600;
  line-height: 1;
  font-variant-numeric: tabular-nums;
}
.f-label {
  display: flex;
  align-items: flex-start;
  gap: 5px;
  min-width: 0;
  font-size: 12px;
  line-height: 1.3;
  color: var(--muted);
  white-space: normal;
}
.f-label .dot {
  margin-top: 0.35em;
}
.f-label .dot:not(.ok):not(.accent):not(.err) {
  background: var(--border-strong);
}
.f-cell.alert {
  background: var(--err-soft);
}
.f-cell.alert .f-num {
  color: var(--err);
}
.f-cell.alert.on {
  box-shadow: inset 0 0 0 1.5px var(--err);
}
.filter-note {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0 6px 6px 8px;
  font-size: 12.5px;
  color: var(--muted);
}
.tabs {
  display: flex;
  gap: 20px;
  padding: 0 16px;
  margin-top: 12px;
  border-bottom: 1px solid var(--border);
}
.tabs button {
  position: relative;
  height: 40px;
  padding: 0 2px;
  border: none;
  border-radius: 0;
  background: transparent;
  box-shadow: none;
  color: var(--muted);
  font-size: 13.5px;
}
.tabs button:hover:not(:disabled) {
  background: transparent;
  color: var(--text);
}
.tabs button.active {
  color: var(--text);
  font-weight: 600;
}
.tabs button.active::after {
  content: '';
  position: absolute;
  left: 0;
  right: 0;
  bottom: -1px;
  height: 2px;
  border-radius: 1px;
  background: var(--accent);
}
.count {
  font-family: var(--font-mono);
  font-size: 12px;
  font-weight: 400;
  color: var(--muted);
}
.tab-alert {
  min-width: 18px;
  height: 18px;
  padding: 0 5px;
  border-radius: 9px;
  background: var(--err);
  color: #fff;
  font-size: 11px;
  font-weight: 600;
  line-height: 18px;
  text-align: center;
}
.list {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 8px 8px 16px;
}

/* 车辆行 */
.vrow {
  width: 100%;
  height: auto;
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 10px 10px 10px 12px;
  border: none;
  border-radius: 10px;
  background: transparent;
  box-shadow: none;
  text-align: left;
  font-weight: 400;
  line-height: 1.4;
}
.vrow:hover:not(:disabled) {
  background: var(--panel-2);
}
.v-mark {
  width: 4px;
  align-self: stretch;
  border-radius: 2px;
  flex: none;
}
.vrow.dim .v-mark {
  opacity: 0.55;
}
.v-main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.v-name {
  font-size: 13.5px;
  font-weight: 500;
  color: var(--text);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.vrow.dim .v-name {
  color: var(--text-2);
}
.v-sub {
  font-size: 12px;
  color: var(--muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.v-sub.warn {
  color: var(--warn);
}
.v-sub.err {
  color: var(--err);
}
.v-side {
  flex: none;
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 4px;
}
.v-energy {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  font-family: var(--font-mono);
  font-size: 11.5px;
  color: var(--muted);
}
.v-energy.low {
  color: var(--err);
}

/* 订单 */
.filters {
  display: flex;
  flex-wrap: nowrap;
  gap: 2px;
  padding: 4px 4px 10px;
}
.filters button {
  flex: 1 1 0;
  min-width: 0;
  justify-content: center;
  height: 28px;
  padding: 0 6px;
  gap: 4px;
  border-radius: 7px;
  border-color: var(--border);
  box-shadow: none;
  font-size: 12px;
  color: var(--text-2);
  white-space: nowrap;
}
.filters button.active {
  background: var(--text);
  border-color: var(--text);
  color: #fff;
}
.filters button.active:hover:not(:disabled) {
  background: var(--text);
  color: #fff;
}
.fc {
  font-family: var(--font-mono);
  font-size: 11.5px;
  opacity: 0.7;
}
.filters button.alert:not(.active) .fc {
  color: var(--err);
  opacity: 1;
  font-weight: 600;
}
.ocard {
  margin: 0 4px 8px;
  padding: 12px 14px;
  border: 1px solid var(--border);
  border-radius: 12px;
  background: var(--panel);
  transition: border-color var(--dur) var(--ease), background-color 600ms var(--ease);
}
.ocard.clickable {
  cursor: pointer;
}
.ocard.clickable:hover {
  border-color: var(--border-strong);
}
.ocard.flash {
  background: var(--accent-soft);
  border-color: rgba(37, 99, 235, 0.35);
}
.ocard-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.o-dest {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  font-size: 13.5px;
  font-weight: 500;
}
.o-text {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.o-op {
  flex: none;
  height: 20px;
  display: inline-flex;
  align-items: center;
  padding: 0 6px;
  border-radius: var(--radius-xs);
  background: var(--raised);
  color: var(--text-2);
  font-size: 11.5px;
  font-weight: 500;
}
.stops-row {
  align-items: start !important;
}
.mini-stops {
  margin: 0;
  padding: 0;
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.mini-stops li {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
}
.ms-num {
  width: 18px;
  height: 18px;
  flex: none;
  display: grid;
  place-items: center;
  border-radius: 50%;
  font-size: 11px;
  font-weight: 600;
  background: var(--raised);
  color: var(--text-2);
}
.mini-stops li.current .ms-num {
  background: var(--accent);
  color: #fff;
}
.mini-stops li.done {
  color: var(--muted);
}
.mini-stops li.done .ms-num {
  background: var(--ok-soft);
  color: var(--ok);
}
.ms-loc {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.o-op.auto {
  background: transparent;
  border: 1px dashed var(--border-strong);
  color: var(--muted);
}
.op-pick {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-bottom: 4px;
}
.op-label {
  flex: none;
  font-size: 12.5px;
  color: var(--muted);
}
.op-pick .segmented {
  flex: 1;
  display: flex;
}
.op-pick .segmented button {
  flex: 1;
}
.o-dest svg {
  color: var(--muted);
  flex: none;
}
.ocard-meta {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 6px;
  font-size: 12px;
  color: var(--text-2);
}
.ocard-meta .o-op {
  max-width: 50%;
}
.o-veh {
  min-width: 0;
}
.o-veh,
.o-age {
  display: inline-flex;
  align-items: center;
  gap: 5px;
}
.o-veh svg,
.o-age svg {
  flex: none;
  color: var(--muted);
}
.o-age {
  flex: none;
  margin-left: auto;
  white-space: nowrap;
  font-family: var(--font-mono);
  font-size: 11.5px;
  color: var(--muted);
}
.o-age.warn {
  color: var(--warn);
}
.ocard-wait {
  margin-top: 6px;
  font-size: 12px;
  color: var(--muted);
}
.ocard-hint {
  margin-top: 8px;
  padding: 6px 8px;
  border-radius: 6px;
  font-size: 12px;
  background: var(--warn-soft);
  color: var(--warn);
}
.ocard .steps {
  display: flex;
  gap: 3px;
  margin-top: 10px;
}
.ocard .seg {
  flex: 1;
  height: 3px;
  border-radius: 2px;
  background: var(--raised);
}
.ocard .seg.on {
  background: var(--accent);
}
.ocard-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-top: 8px;
  min-height: 24px;
}
.ocard-foot .mono {
  font-size: 11.5px;
}
button.small {
  height: 26px;
  padding: 0 8px;
  font-size: 12px;
  gap: 4px;
}
.danger-text {
  color: var(--muted);
}
.danger-text:hover:not(:disabled) {
  color: var(--err);
  background: var(--err-soft);
}
.empty.small {
  margin: 8px 4px;
  padding: 28px 16px;
  border: 1px dashed var(--border-strong);
  border-radius: 12px;
  gap: 4px;
}

/* ---- 详情 ---- */
.detail-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  height: 52px;
  padding: 0 12px 0 8px;
  border-bottom: 1px solid var(--border);
}
.back {
  gap: 4px;
  padding: 0 8px;
  color: var(--text-2);
}
.detail-kind {
  font-size: 12px;
  color: var(--muted);
}
.detail {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 16px;
}
.d-head {
  display: flex;
  align-items: center;
  gap: 12px;
}
.d-icon {
  width: 40px;
  height: 40px;
  flex: none;
  display: grid;
  place-items: center;
  border-radius: 10px;
  background: var(--panel-2);
  color: var(--text-2);
}
.d-icon.loc {
  color: #ffffff;
}
.d-title {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 4px;
}
.d-title h3 {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
  overflow-wrap: anywhere;
}
.dd-right {
  flex: none;
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.row-action {
  flex: none;
  height: 26px;
  padding: 0 9px;
  border: 1px solid var(--border-strong);
  border-radius: 7px;
  background: var(--panel);
  box-shadow: none;
  color: var(--text-2);
  font-size: 12px;
  font-weight: 500;
}
.row-action:hover:not(:disabled) {
  background: var(--accent-soft);
  border-color: rgba(37, 99, 235, 0.35);
  color: var(--accent-ink);
}
.blocked-copy {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  line-height: 1.5;
}
.blocked-copy .mono {
  font-family: var(--font-mono);
  font-size: 12.5px;
}
.status-cell {
  display: flex;
  align-items: center;
  gap: 7px;
}
.dd-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.progress-cell {
  display: flex;
  align-items: center;
  gap: 10px;
}
.pbar {
  display: flex;
  gap: 3px;
  width: 96px;
}
.pbar i {
  flex: 1;
  height: 4px;
  border-radius: 2px;
  background: var(--raised);
}
.pbar i.on {
  background: var(--accent);
}
.pbar.warn i.on {
  background: var(--warn);
}
.pbar.err i.on {
  background: var(--err);
}
.pstage {
  font-size: 12.5px;
  color: var(--text-2);
}
.text-action {
  height: 28px;
  padding: 0 8px;
  border: none;
  background: transparent;
  box-shadow: none;
  color: var(--muted);
  font-size: 12.5px;
  font-weight: 500;
}
.text-action:hover:not(:disabled) {
  background: var(--panel-2);
  color: var(--text);
}
.text-action.danger-text:hover:not(:disabled) {
  background: var(--err-soft);
  color: var(--err);
}
.link-btn {
  height: auto;
  padding: 2px 0;
  border: none;
  background: none;
  box-shadow: none;
  color: var(--accent);
  font-size: 13px;
  font-weight: 500;
}
.link-btn:hover:not(:disabled) {
  background: none;
  color: var(--accent-hover);
  text-decoration: underline;
  text-underline-offset: 3px;
}
.small {
  font-size: 12px;
}

.d-actions .text-action {
  align-self: center;
  height: 32px;
}
.hint.center {
  text-align: center;
  margin-top: -2px;
}
.link {
  display: inline;
  height: auto;
  padding: 0;
  border: none;
  background: none;
  box-shadow: none;
  color: inherit;
  font-weight: 600;
  text-decoration: underline;
  text-underline-offset: 2px;
}
.link:hover:not(:disabled) {
  background: none;
  color: inherit;
}
.kv-list {
  margin: 16px 0 0;
}
.kv-list > div {
  display: grid;
  grid-template-columns: 72px 1fr;
  align-items: center;
  gap: 12px;
  min-height: 36px;
  padding: 6px 0;
  border-bottom: 1px solid var(--border);
}
.kv-list > div:last-child {
  border-bottom: none;
}
.kv-list dt {
  font-size: 12.5px;
  color: var(--muted);
}
.kv-list dd {
  margin: 0;
  font-size: 13px;
  overflow-wrap: anywhere;
}
.kv-list dd.mono {
  font-size: 12.5px;
}
.detail-actions {
  margin-top: 18px;
  padding-top: 14px;
  border-top: 1px solid var(--border);
}
.level-btn {
  width: 100%;
  height: 38px;
  border-radius: var(--radius);
  font-size: 13px;
}
.level-btn.leave {
  color: var(--text-2);
  background: var(--panel);
  border-color: var(--border-strong);
  box-shadow: var(--shadow-sm);
}
.level-btn.leave:hover:not(:disabled) {
  color: var(--err);
  background: var(--err-soft);
  border-color: rgba(194, 49, 47, 0.35);
}
.energy-cell {
  display: flex;
  align-items: center;
  gap: 8px;
  font-family: var(--font-mono);
  font-size: 12.5px;
}
.energy-bar {
  width: 80px;
  height: 6px;
  border-radius: 3px;
  background: var(--raised);
  overflow: hidden;
}
.energy-bar i {
  display: block;
  height: 100%;
  border-radius: 3px;
  background: var(--ok);
}
.energy-cell.low {
  color: var(--err);
}
.energy-cell.low .energy-bar i {
  background: var(--err);
}
.chips {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}
.chip {
  height: 24px;
  padding: 0 8px;
  font-size: 12px;
  border-radius: var(--radius-xs);
  border-color: transparent;
  box-shadow: none;
  color: var(--accent-ink);
  background: var(--accent-soft);
}
.chip:hover:not(:disabled) {
  background: #e2eafc;
  color: var(--accent-ink);
}
.chip.mono {
  font-family: var(--font-mono);
  font-size: 11.5px;
}
.path-ends {
  margin-top: 14px;
}
.d-actions {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-top: 20px;
}
.d-actions button {
  height: 38px;
}
.d-actions .hint {
  margin: 0;
}
.muted {
  color: var(--muted);
}
.mono {
  font-family: var(--font-mono);
}
@media (max-width: 1280px) {
  .legend {
    display: none;
  }
  .side {
    width: 320px;
  }
}
@media (max-width: 1150px) {
  .topbar {
    padding-inline: 14px;
    gap: 8px;
  }
}
</style>
