<script setup lang="ts">
// 订单运营：查看全部订单（账本为准）、下发多站任务、管理常用任务、内核重启后恢复订单。
// 快速单站派车在实时监控页，这里不重复。
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { NSpin, useDialog, useMessage } from 'naive-ui'
import { ArrowRight, ChevronRight, Clock, Play, Plus, RefreshCw, Search, Trash2, Truck, X } from '@lucide/vue'
import { api } from '../monitor/api'
import type { VehicleState } from '../monitor/api'
import { bff, type OrderDetail, type OrderRow, type ReconcileDiff } from '../shared/bff'
import { friendlyError } from '../shared/errors'
import { orderFailure, orderNotice } from '../shared/orderSubmission'
import { dispatchableLocations, type LocationTypeLike } from '../shared/plantModel'
import { operationLabel } from '../shared/vehicleStatus'
import { autoOrderLabel, TERMINAL_ORDER_STATES, orderVehicleLabel, withdrawalNotice } from '../shared/orderInsights'
import TaskEditor, { type TaskStop } from './TaskEditor.vue'
import { useI18n } from '../i18n'

const message = useMessage()
const { t: tr, locale } = useI18n()
const dialog = useDialog()

const locations = ref<{ name: string; typeName?: string }[]>([])
const locationTypes = ref<LocationTypeLike[]>([])
const vehicles = ref<VehicleState[]>([])

type Filter = 'all' | 'active' | 'finished' | 'failed' | 'withdrawn'
const FILTERS = computed<{ key: Filter; label: string }[]>(() => [
  { key: 'all', label: tr('orders.filter.all') },
  { key: 'active', label: tr('orders.filter.active') },
  { key: 'finished', label: tr('orders.filter.finished') },
  { key: 'failed', label: tr('orders.filter.failed') },
  { key: 'withdrawn', label: tr('orders.filter.withdrawn') },
])
const filter = ref<Filter>('all')
const query = ref('')
const rows = ref<OrderRow[]>([])
const counts = ref<Record<string, number>>({})
const more = ref(false)
const loading = ref(false)
const loadingMore = ref(false)

let listRequest = new AbortController()
async function loadOrders() {
  listRequest.abort()
  listRequest = new AbortController()
  const { signal } = listRequest
  loading.value = true
  try {
    const r = await bff.orderList({ status: filter.value, q: query.value.trim(), limit: 50 }, signal)
    if (signal.aborted) return
    rows.value = r.items
    counts.value = r.counts
    more.value = r.more
  } catch (e) {
    if (!signal.aborted) message.error(tr('orders.loadFail', { err: friendlyError(e) }))
  } finally {
    if (!signal.aborted) loading.value = false
  }
}
async function loadMore() {
  const last = rows.value.at(-1)
  if (!last?.created_at || loadingMore.value || loading.value) return
  const { signal } = listRequest
  loadingMore.value = true
  try {
    const r = await bff.orderList({ status: filter.value, q: query.value.trim(), limit: 50, before: last.created_at, before_name: last.name }, signal)
    if (signal.aborted) return
    rows.value = [...rows.value, ...r.items.filter((i) => !rows.value.some((x) => x.name === i.name))]
    more.value = r.more
  } catch (e) {
    if (!signal.aborted) message.error(tr('orders.loadFail', { err: friendlyError(e) }))
  } finally {
    loadingMore.value = false
  }
}
let searchTimer: number | null = null
watch(filter, loadOrders)
watch(query, () => {
  if (searchTimer) window.clearTimeout(searchTimer)
  searchTimer = window.setTimeout(loadOrders, 250)
})

const STATE_META: Record<string, { labelKey: string; tone: string }> = {
  CREATED: { labelKey: 'order.state.RAW', tone: '' },
  DISPATCHABLE: { labelKey: 'order.state.DISPATCHABLE', tone: '' },
  RECONCILING: { labelKey: 'orders.reconciling', tone: 'warn' },
  DISPATCHED: { labelKey: 'order.state.BEING_PROCESSED', tone: 'accent' },
  FINISHED: { labelKey: 'order.state.FINISHED', tone: 'ok' },
  FAILED: { labelKey: 'order.state.FAILED', tone: 'err' },
  WITHDRAWING: { labelKey: 'order.state.WITHDRAWING', tone: 'warn' },
  WITHDRAWN: { labelKey: 'order.state.WITHDRAWN', tone: '' },
  LOST: { labelKey: 'orders.lostState', tone: 'warn' },
}
function stateMeta(s: string): { label: string; tone: string } {
  const meta = STATE_META[s]
  return meta ? { label: tr(meta.labelKey), tone: meta.tone } : { label: s, tone: '' }
}
const isActive = (r: OrderRow) => !TERMINAL_ORDER_STATES.includes(r.state)

function vehicleText(r: OrderRow): string {
  if (r.vehicle_conflict) return r.conflicting_vehicles?.join(' / ') || tr('orders.conflictingVehicles')
  return orderVehicleLabel(r.state, r.vehicle, r.intended_vehicle)
}

function routeText(r: OrderRow): string {
  if (!r.destinations.length) return '—'
  return r.destinations.map((d) => d.location ?? '—').join(' → ')
}
function opsText(r: OrderRow): string {
  if (r.kind === 'auto') return r.destinations.some((d) => d.operation === 'CHARGE') ? autoOrderLabel('charge') : autoOrderLabel('park')
  const ops = r.destinations.map((d) => d.operation).filter((op) => op && op !== 'NOP' && op !== 'PARK')
  return ops.length ? ops.map(operationLabel).join('、') : ''
}

const now = ref(Date.now())
function timeText(iso: string | null | undefined): string {
  if (!iso) return '—'
  const t = new Date(iso).getTime()
  if (Number.isNaN(t)) return '—'
  const d = (now.value - t) / 1000
  if (d < 60) return tr('orders.justNow')
  if (d < 3600) return tr('orders.minutesAgo', { n: Math.floor(d / 60) })
  const date = new Date(t)
  const today = new Date(now.value)
  const hm = date.toLocaleTimeString(locale.value === 'zh' ? 'zh-CN' : 'en-US', { hour: '2-digit', minute: '2-digit', hour12: false })
  if (date.toDateString() === today.toDateString()) return tr('orders.todayAt', { time: hm })
  const y = new Date(now.value - 86400000)
  if (date.toDateString() === y.toDateString()) return tr('orders.yesterdayAt', { time: hm })
  if (date.getFullYear() !== today.getFullYear()) return tr('orders.dateAtYear', { year: date.getFullYear(), month: date.getMonth() + 1, day: date.getDate() })
  return tr('orders.dateAt', { month: date.getMonth() + 1, day: date.getDate(), time: hm })
}
function fullTime(iso: string | null | undefined): string {
  if (!iso) return '—'
  const d = new Date(iso)
  return Number.isNaN(d.getTime()) ? '—' : d.toLocaleString(locale.value === 'zh' ? 'zh-CN' : 'en-US', { hour12: false })
}
function duration(a: string | null | undefined, b: string | null | undefined): string {
  if (!a || !b) return ''
  const s = Math.max(0, (new Date(b).getTime() - new Date(a).getTime()) / 1000)
  if (s < 60) return tr('orders.durationSeconds', { n: Math.round(s) })
  if (s < 3600) return tr('orders.durationMinutes', { m: Math.floor(s / 60), s: Math.round(s % 60) })
  return tr('orders.durationHours', { h: Math.floor(s / 3600), m: Math.floor((s % 3600) / 60) })
}

const detail = ref<OrderDetail | null>(null)
const detailLoading = ref(false)
let detailRequest: AbortController | undefined
const confirmedState = ref<'' | 'WITHDRAWN' | 'FINISHED' | 'REPLAY'>('')
const reason = ref('')
const confirming = ref(false)
const verification = ref(new Map<string, ReconcileDiff>())
const unconfirmed = computed(() => [...verification.value.keys()])
const checkFailed = ref(false)
const editing = computed(() => !!(confirming.value || reason.value || confirmedState.value))
const canConfirm = computed(() => detail.value?.in_kernel === false && detail.value.can_recover === true &&
  !!detail.value.recovery_token && ['RECONCILING', 'WITHDRAWING', 'LOST'].includes(detail.value.state) && !detailLoading.value)
const canReplay = computed(() => canConfirm.value && detail.value?.state === 'LOST' && detail.value.replay_allowed === true &&
  !detail.value.vehicle_conflict && !detail.value.execution_unconfirmed)
const staleReplay = computed(() => {
  if (confirmedState.value !== 'REPLAY' || !detail.value) return false
  const diff = verification.value.get(detail.value.name)
  return !canReplay.value || diff?.issue !== 'ledger_open_kernel_missing' || diff.replay_allowed === false ||
    (!!diff.recovery_token && diff.recovery_token !== detail.value.recovery_token)
})
const canSubmit = computed(() => canConfirm.value && !confirming.value && !!confirmedState.value && !!reason.value.trim() &&
  !checkFailed.value && !staleReplay.value)

function clearVerification() {
  confirmedState.value = ''
  reason.value = ''
}
function closeDetail() {
  detailRequest?.abort()
  detail.value = null
  clearVerification()
}
async function openDetail(row: OrderRow | string, mode: 'open' | 'poll' | 'recover' = 'open') {
  const name = typeof row === 'string' ? row : row.name
  if (mode === 'poll' && detailRequest) return
  if (detail.value?.name !== name) closeDetail()
  else if (mode !== 'recover' && editing.value) return
  detailRequest?.abort()
  detailRequest = new AbortController()
  const { signal } = detailRequest
  detailLoading.value = mode !== 'poll'
  try {
    const data = await bff.orderDetail(name, signal)
    // 在轮询发出后才开始填写，也不能覆盖用户正在核对的那份订单。
    if (signal.aborted || (mode === 'poll' && editing.value)) return
    if (detail.value?.recovery_token !== data.recovery_token || !data.can_recover) clearVerification()
    detail.value = data
  } catch (e) {
    if (!signal.aborted && mode !== 'poll') {
      closeDetail()
      message.error(tr('orders.detailFail', { err: friendlyError(e) }))
    }
  } finally {
    if (detailRequest?.signal === signal) {
      detailRequest = undefined
      detailLoading.value = false
    }
  }
}

function confirmResult() {
  const order = detail.value
  const token = order?.recovery_token
  const state = confirmedState.value
  const note = reason.value.trim()
  if (!order || !token || !state || !canSubmit.value) return
  const name = order.name
  const replay = state === 'REPLAY'
  const conflict = order.vehicle_conflict ? tr('orders.checkAllVehicles', { vehicles: vehicleText(order) }) + ' ' : ''
  dialog.warning({
    title: tr(replay ? 'orders.replay' : 'orders.confirmTitle'),
    content: conflict + (replay
      ? tr('orders.replayContent', { name, reason: note })
      : tr('orders.confirmCheck', { name, result: stateMeta(state).label, reason: note })),
    positiveText: tr(replay ? 'orders.replayConfirmed' : 'orders.confirmSubmit'),
    negativeText: tr('common.cancel'),
    onPositiveClick: async () => {
      if (!canSubmit.value || detail.value !== order || order.recovery_token !== token ||
          confirmedState.value !== state || reason.value.trim() !== note) {
        message.warning(tr('orders.verifyAgain'))
        return
      }
      confirming.value = true
      try {
        if (state === 'REPLAY') {
          const result = await bff.replayOrder(name, note, token)
          if (result.failed_count !== 0 || result.replayed_count !== 1) {
            const outcome = result.applied?.find((entry) => entry.order === name)?.result
            message.warning(outcome?.startsWith('error: ') ? tr('orders.replayFail', { err: outcome.slice(7) }) : tr('orders.verifyAgain'))
          } else {
            clearVerification()
            if (result.dispatch_pending) message.warning(tr('orders.replayPending'))
            else message.success(tr('orders.replayDone', { name }))
          }
        } else {
          const response = await bff.confirmOrderResult(name, state, note, token)
          message.success(tr('orders.confirmDone', { name, result: stateMeta(response.state).label }))
          if (detail.value === order) closeDetail()
        }
      } catch (error) {
        message.error(tr(replay ? 'orders.replayFail' : 'orders.confirmFail', { err: friendlyError(error) }))
      } finally {
        // 有可能响应丢失或服务端已拒绝旧凭据。先重读详情，绝不自动重发。
        await Promise.all([refreshLists(), detail.value === order ? openDetail(name, 'recover') : undefined])
        confirming.value = false
      }
    },
  })
}

const EVENT_LABEL: Record<string, string> = {
  created: 'orders.createdEvent',
  replay_requested: 'orders.replayRequested',
  adopted_from_kernel: 'orders.adoptedEvent',
  kernel_failed_after_withdraw: 'orders.kernelWithdrawEvent',
  queued_withdrawal_accepted: 'orders.queuedWithdrawEvent',
  terminal_conflict: 'orders.terminalConflict',
  stalled: 'alarms.orderStalled',
}
function eventText(e: OrderDetail['events'][number]): string {
  if (e.type === 'state_changed' && e.kernel_state === 'MANUAL') return tr('orders.confirmTitle')
  if (e.type === 'state_changed') return stateMeta(e.state ?? KERNEL_TO_ROW[e.kernel_state ?? ''] ?? e.kernel_state ?? '').label
  return EVENT_LABEL[e.type] ? tr(EVENT_LABEL[e.type]) : e.type
}
const KERNEL_TO_ROW: Record<string, string> = {
  RAW: 'CREATED',
  ACTIVE: 'CREATED',
  DISPATCHABLE: 'DISPATCHABLE',
  BEING_PROCESSED: 'DISPATCHED',
  FINISHED: 'FINISHED',
  WITHDRAWN: 'WITHDRAWN',
  FAILED: 'FAILED',
  UNROUTABLE: 'FAILED',
}

function withdraw(r: OrderRow) {
  dialog.warning({
    title: tr('orders.withdrawTitle'),
    content: tr('orders.withdrawContent', { name: r.name }),
    positiveText: tr('orders.withdrawOrder'),
    negativeText: tr('common.cancel'),
    onPositiveClick: async () => {
      try {
        const result = await bff.withdrawOrder(r.name)
        message.warning(withdrawalNotice(r.name, result))
        if (detail.value?.name === r.name) detail.value.state = result.pending ? 'WITHDRAWING' : result.state ?? 'WITHDRAWING'
        await Promise.all([refreshLists(), detail.value?.name === r.name ? openDetail(r.name) : undefined])
      } catch (e) {
        message.error(tr('orders.withdrawFailed', { err: friendlyError(e) }))
      }
    },
  })
}

interface SavedTask {
  id: string
  name: string
  stops: TaskStop[]
  vehicle?: string
}
const tasks = ref<SavedTask[]>([])
async function loadTasks() {
  try {
    const list = await bff.templates()
    tasks.value = list.map((t) => ({
      id: t.id,
      name: t.name,
      stops: ((t.payload.destinations ?? []) as { locationName?: string; operation?: string }[]).map((d) => ({
        locationName: d.locationName ?? '',
        operation: d.operation ?? 'NOP',
      })),
      vehicle: (t.payload as { intendedVehicle?: string | null }).intendedVehicle ?? undefined,
    }))
  } catch {
    tasks.value = []
  }
}
function taskRoute(t: SavedTask): string {
  return t.stops.map((s) => (s.operation === 'NOP' ? s.locationName : `${s.locationName} ${operationLabel(s.operation)}`)).join(' → ')
}
const busy = ref(false)
async function runTask(t: SavedTask) {
  if (busy.value) return
  busy.value = true
  try {
    const o = await bff.createTask(t.stops, t.vehicle)
    const notice = orderNotice(o, tr('orders.taskSubmitted', { name: t.name }))
    message[notice.type](notice.text)
    filter.value = 'all'
    await loadOrders()
    highlight(o.name)
  } catch (e) {
    message.error(orderFailure(e))
    await refreshAll()
  } finally {
    busy.value = false
  }
}
function deleteTask(t: SavedTask) {
  dialog.warning({
    title: tr('orders.deleteTaskTitle', { name: t.name }),
    content: tr('orders.deleteTaskHint'),
    positiveText: tr('common.delete'),
    negativeText: tr('common.cancel'),
    onPositiveClick: async () => {
      try {
        await bff.deleteTemplate(t.id)
        await loadTasks()
      } catch (e) {
        message.error(tr('orders.actionFail', { err: friendlyError(e) }))
      }
    },
  })
}

const editorOpen = ref(false)
const editorInitial = ref<{ name?: string; stops: TaskStop[]; vehicle?: string } | null>(null)
function newTask() {
  editorInitial.value = null
  editorOpen.value = true
}
function editTask(t: SavedTask) {
  editorInitial.value = { name: t.name, stops: t.stops, vehicle: t.vehicle }
  editorOpen.value = true
}
let storedTemplate = ''
async function onDispatch(stops: TaskStop[], vehicle: string, saveAs: string | null) {
  if (busy.value) return
  busy.value = true
  try {
    // 模板已保存但下单响应丢失时，重试不能再创建同名模板。
    const signature = JSON.stringify([saveAs, stops, vehicle])
    if (saveAs && signature !== storedTemplate) {
      try {
        await bff.saveTemplate(saveAs, stops, vehicle || undefined)
        storedTemplate = signature
      } catch (error) {
        message.error(tr('orders.actionFail', { err: friendlyError(error) }))
        return
      }
    }
    const o = await bff.createTask(stops, vehicle || undefined)
    storedTemplate = ''
    const notice = orderNotice(o, saveAs ? tr('orders.taskSavedAndSubmitted', { name: saveAs }) : tr('orders.taskSubmittedShort'))
    message[notice.type](notice.text)
    editorOpen.value = false
    filter.value = 'all'
    await Promise.all([loadOrders(), saveAs ? loadTasks() : Promise.resolve()])
    highlight(o.name)
  } catch (e) {
    message.error(orderFailure(e))
    await refreshAll()
  } finally {
    busy.value = false
  }
}
const flash = ref<string | null>(null)
function highlight(name: string) {
  flash.value = name
  window.setTimeout(() => (flash.value = null), 2400)
}

let checkRequest: AbortController | undefined
async function checkLost() {
  checkRequest?.abort()
  checkRequest = new AbortController()
  const { signal } = checkRequest
  try {
    const r = await bff.reconcile(signal)
    if (signal.aborted) return
    checkFailed.value = false
    const issues = ['ledger_open_kernel_missing', 'submission_unconfirmed', 'withdrawal_unconfirmed',
      'execution_unconfirmed', 'terminal_conflict', 'vehicle_conflict']
    verification.value = new Map(r.diffs.filter((d) => d.action === 'verify' || issues.includes(d.issue)).map((d) => [d.order, d]))
  } catch {
    if (!signal.aborted) checkFailed.value = true
  } finally {
    if (checkRequest?.signal === signal) checkRequest = undefined
  }
}

let timer: number | null = null
function refreshLists() {
  return Promise.all([loadOrders(), checkLost()])
}
function refreshDetail() {
  if (detail.value && isActive(detail.value)) return openDetail(detail.value, 'poll')
}
async function refreshAll() {
  await Promise.all([refreshLists(), refreshDetail()])
}
onMounted(async () => {
  void refreshAll()
  void loadTasks()
  // 列表里有进行中的订单时，每 5 秒刷新一次
  timer = window.setInterval(() => {
    now.value = Date.now()
    if (!loading.value && !loadingMore.value && !query.value && (rows.value.some(isActive) || unconfirmed.value.length)) {
      void loadOrders()
      if (!checkRequest) void checkLost()
    }
    void refreshDetail()
  }, 5000)
  try {
    const [m, vs] = await Promise.all([bff.kernelModel(), api.vehicles()])
    locationTypes.value = m.locationTypes ?? []
    locations.value = dispatchableLocations(m.locations ?? [], m.locationTypes)
    vehicles.value = vs
  } catch {
    /* 地图读取失败时新建任务只是无库位可选 */
  }
})
onBeforeUnmount(() => {
  listRequest.abort()
  checkRequest?.abort()
  closeDetail()
  if (timer) window.clearInterval(timer)
  if (searchTimer) window.clearTimeout(searchTimer)
})
</script>

<template>
  <div class="orders">
    <header class="page-head">
      <span class="page-title">{{ tr('orders.title') }}</span>
      <span class="spacer" />
      <button class="icon-btn" :aria-label="tr('common.refresh')" :title="tr('common.refresh')" @click="refreshAll">
        <RefreshCw :size="15" :stroke-width="1.75" />
      </button>
      <button class="primary" @click="newTask"><Plus :size="15" :stroke-width="2" />{{ tr('orders.newTask') }}</button>
    </header>

    <div class="content">
      <main class="main">
        <div v-if="checkFailed" class="recover" role="alert">{{ tr('orders.checkFailed') }}</div>
        <div v-if="unconfirmed.length" class="recover" role="status">
          <div class="recover-text">
            <b>{{ tr('orders.unconfirmedTitle', { n: unconfirmed.length }) }}</b>
            <div class="verify-list">
              <button v-for="name in unconfirmed" :key="name" @click="openDetail(name)">{{ name }}</button>
            </div>
          </div>
        </div>
        <section v-if="tasks.length" class="tasks">
          <div class="section-head">
            <h2>{{ tr('orders.commonTasks') }}</h2>
          </div>
          <div class="task-row">
            <div v-for="t in tasks" :key="t.id" class="task" @click="editTask(t)">
              <div class="task-main">
                <span class="task-name">{{ t.name }}</span>
                <span class="task-route">{{ taskRoute(t) }}</span>
              </div>
              <div class="task-actions">
                <button class="ghost icon-btn" :aria-label="tr('common.delete')" :title="tr('common.delete')" @click.stop="deleteTask(t)">
                  <Trash2 :size="14" :stroke-width="1.75" />
                </button>
                <button class="run" :disabled="busy" @click.stop="runTask(t)">
                  <Play :size="13" :stroke-width="2" />{{ tr('orders.send') }}
                </button>
              </div>
            </div>
          </div>
        </section>

        <section class="list">
          <div class="list-bar">
            <div class="segmented" role="tablist">
              <button v-for="f in FILTERS" :key="f.key" role="tab" :class="{ active: filter === f.key }" @click="filter = f.key">
                {{ f.label }}<span v-if="f.key !== 'all' && counts[f.key]" class="fc" :class="{ alert: f.key === 'failed' }">{{ counts[f.key] }}</span>
              </button>
            </div>
            <div class="search">
              <Search :size="15" :stroke-width="1.75" />
              <input v-model="query" :placeholder="tr('orders.searchPlaceholder')" :aria-label="tr('orders.searchPlaceholder')" />
            </div>
          </div>

          <NSpin :show="loading && !rows.length">
            <div class="table">
              <div class="thead">
                <span>{{ tr('orders.col.route') }}</span>
                <span>{{ tr('orders.col.vehicle') }}</span>
                <span>{{ tr('orders.col.state') }}</span>
                <span>{{ tr('orders.col.created') }}</span>
                <span />
              </div>
              <button
                v-for="r in rows"
                :key="r.name"
                class="trow"
                :class="{ flash: flash === r.name, sel: detail?.name === r.name }"
                @click="openDetail(r)"
              >
                <span class="c-route">
                  <span class="route">{{ routeText(r) }}</span>
                  <span class="sub">
                    <span v-if="opsText(r)" class="op" :class="{ auto: r.kind === 'auto' }">{{ opsText(r) }}</span>
                    <span class="mono">{{ r.name }}</span>
                  </span>
                </span>
                <span class="c-veh" :title="vehicleText(r)">{{ vehicleText(r) }}</span>
                <span class="c-state"><span class="dot" :class="stateMeta(r.state).tone" />{{ stateMeta(r.state).label }}</span>
                <span class="c-time" :title="fullTime(r.created_at)">{{ timeText(r.created_at) }}</span>
                <ChevronRight class="c-go" :size="16" :stroke-width="1.75" />
              </button>
              <div v-if="!loading && !rows.length" class="empty">
                <span class="empty-title">{{ query ? tr('orders.noMatch') : filter === 'all' ? tr('orders.noOrdersYet') : tr('orders.noOrdersHere') }}</span>
                <span v-if="!query && filter === 'all'">{{ tr('orders.noOrdersHint') }}</span>
              </div>
            </div>
          </NSpin>
          <button v-if="more" class="ghost load-more" :disabled="loadingMore" @click="loadMore">
            {{ loadingMore ? tr('orders.loadingMore') : tr('orders.loadMore') }}
          </button>
        </section>
      </main>

      <aside v-if="detail" class="detail">
        <div class="d-bar">
          <span class="d-kind">{{ tr('orders.detailTitle') }}</span>
          <button class="ghost icon-btn" :aria-label="tr('common.close')" @click="closeDetail"><X :size="16" :stroke-width="1.75" /></button>
        </div>
        <NSpin :show="detailLoading">
          <div class="d-body">
            <div class="d-head">
              <h3>{{ routeText(detail) }}</h3>
              <span class="d-state"><span class="dot" :class="stateMeta(detail.state).tone" />{{ stateMeta(detail.state).label }}</span>
            </div>

            <ol class="d-stops">
              <li v-for="(s, i) in detail.destinations" :key="i">
                <span class="d-num">{{ i + 1 }}</span>
                <span class="d-loc">{{ s.location ?? '—' }}</span>
                <span v-if="s.operation && s.operation !== 'NOP'" class="op" :class="{ auto: detail.kind === 'auto' }">{{ detail.kind === 'auto' ? opsText(detail) : operationLabel(s.operation) }}</span>
              </li>
            </ol>

            <dl class="kv-list">
              <div><dt>{{ tr('orders.col.vehicle') }}</dt><dd class="dd-veh"><Truck :size="14" :stroke-width="1.75" />{{ vehicleText(detail) }}</dd></div>
              <div><dt>{{ tr('orders.orderedBy') }}</dt><dd>{{ detail.kind === 'auto' ? tr('orders.autoCreated') : detail.created_by ?? '—' }}</dd></div>
              <div><dt>{{ tr('orders.col.created') }}</dt><dd>{{ fullTime(detail.created_at) }}</dd></div>
              <div v-if="detail.finished_at">
                <dt>{{ tr('orders.finished') }}</dt>
                <dd>{{ fullTime(detail.finished_at) }}<small v-if="duration(detail.created_at, detail.finished_at)"> · {{ tr('orders.duration', { value: duration(detail.created_at, detail.finished_at) }) }}</small></dd>
              </div>
              <div><dt>{{ tr('orders.orderNo') }}</dt><dd class="mono">{{ detail.name }}</dd></div>
              <div v-if="detail.auto_cancelled">
                <dt>{{ tr('orders.note') }}</dt>
                <dd>{{ tr('orders.autoReplaced') }}</dd>
              </div>
            </dl>

            <div v-if="detail.events.length" class="timeline">
              <div class="t-title"><Clock :size="13" :stroke-width="1.75" />{{ tr('orders.timeline') }}</div>
              <ol>
                <li v-for="(e, i) in detail.events" :key="i" :class="{ last: i === detail.events.length - 1 }">
                  <span class="t-dot" />
                  <span class="t-text">{{ eventText(e) }}</span>
                  <span class="t-time">{{ fullTime(e.at) }}</span>
                </li>
              </ol>
            </div>

            <form v-if="canConfirm" class="confirm-result" @submit.prevent="confirmResult">
              <b>{{ tr(canReplay ? 'orders.verifyTitle' : 'orders.confirmTitle') }}</b>
              <p>
                {{ tr(canReplay ? 'orders.verifyHelp' : 'orders.confirmHelp') }}
                <template v-if="detail.vehicle_conflict">{{ tr('orders.checkAllVehicles', { vehicles: vehicleText(detail) }) }}</template>
              </p>
              <label>{{ tr('orders.confirmResult') }}
                <select v-model="confirmedState" :disabled="confirming" required>
                  <option value="" disabled>{{ tr('orders.chooseResult') }}</option>
                  <option value="FINISHED">{{ stateMeta('FINISHED').label }}</option>
                  <option value="WITHDRAWN">{{ stateMeta('WITHDRAWN').label }}</option>
                  <option v-if="canReplay" value="REPLAY">{{ tr('orders.notExecuted') }}</option>
                </select>
              </label>
              <label>{{ tr('orders.confirmReason') }}
                <textarea v-model="reason" :disabled="confirming" required maxlength="500" rows="3"></textarea>
              </label>
              <p v-if="staleReplay" role="status">{{ tr('orders.verifyStale') }}</p>
              <button class="danger" type="submit" :disabled="!canSubmit">
                {{ tr(confirmedState === 'REPLAY' ? 'orders.replay' : 'orders.confirmTitle') }}
              </button>
            </form>
            <div v-else-if="detail.vehicle_conflict && isActive(detail)" class="recover">
              {{ tr('orders.checkAllVehicles', { vehicles: vehicleText(detail) }) }}
            </div>
            <div v-else-if="detail.state === 'WITHDRAWING'" class="recover">{{ tr('orders.withdrawHint') }}</div>
            <div v-else-if="unconfirmed.includes(detail.name)" class="recover">{{ tr('orders.verifyHint') }}</div>
            <div v-else-if="detail.state === 'LOST' || detail.state === 'RECONCILING'" class="recover">
              {{ tr('orders.lostHint') }}
            </div>
            <div v-else-if="['CREATED', 'DISPATCHABLE', 'DISPATCHED'].includes(detail.state)" class="d-actions">
              <button class="danger" @click="withdraw(detail)">{{ tr('orders.withdrawOrder') }}</button>
            </div>
            <div v-else-if="!isActive(detail) && detail.kind === 'manual' && detail.destinations.length" class="d-actions">
              <button @click="editorInitial = { stops: detail.destinations.map((d) => ({ locationName: d.location ?? '', operation: d.operation })), vehicle: detail.intended_vehicle ?? undefined }; editorOpen = true">
                <ArrowRight :size="15" :stroke-width="1.75" />{{ tr('orders.again') }}
              </button>
            </div>
          </div>
        </NSpin>
      </aside>
    </div>

    <TaskEditor
      v-model:show="editorOpen"
      :initial="editorInitial"
      :locations="locations"
      :location-types="locationTypes"
      :vehicles="vehicles"
      :busy="busy"
      @dispatch="onDispatch"
    />
  </div>
</template>

<style scoped>
.orders {
  display: flex;
  flex-direction: column;
  height: 100%;
}
.spacer {
  flex: 1;
}
.page-head .primary {
  height: 34px;
  padding: 0 14px;
}
.content {
  flex: 1;
  min-height: 0;
  display: flex;
}
.main {
  flex: 1;
  min-width: 0;
  overflow-y: auto;
  padding: 28px 32px 48px;
}
.main > * + * {
  margin-top: 28px;
}

/* 恢复提示 */
.verify-list {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  max-height: 104px;
  overflow: auto;
}
.confirm-result {
  display: grid;
  gap: 12px;
  padding: 14px;
  border-radius: var(--radius-sm);
  background: var(--warn-soft);
  font-size: 13px;
}
.confirm-result p {
  margin: 0;
  line-height: 1.6;
}
.confirm-result label {
  display: grid;
  gap: 6px;
}
.confirm-result select,
.confirm-result textarea {
  width: 100%;
  min-width: 0;
  padding: 8px;
}
.recover {
  display: flex;
  align-items: center;
  gap: 14px;
  padding: 14px 16px;
  border-radius: 14px;
  background: var(--warn-soft);
}
.recover-text {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.recover-text b {
  font-size: 14px;
  font-weight: 600;
  color: var(--text);
}

/* 常用任务 */
.section-head h2 {
  margin: 0 0 12px;
  font-size: 15px;
  font-weight: 600;
}
.task-row {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
  gap: 12px;
}
.task {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 14px 14px 14px 16px;
  border-radius: 14px;
  background: var(--panel);
  box-shadow: 0 0 0 1px var(--border), var(--shadow-sm);
  cursor: pointer;
  transition: box-shadow var(--dur) var(--ease);
}
.task:hover {
  box-shadow: 0 0 0 1px var(--border-strong), var(--shadow);
}
.task-main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
}
.task-name {
  font-size: 14px;
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.task-route {
  font-size: 12.5px;
  line-height: 1.45;
  color: var(--muted);
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
.task-actions {
  flex: none;
  display: flex;
  align-items: center;
  gap: 2px;
}
.task-actions .icon-btn {
  width: 28px;
  height: 28px;
  color: var(--muted);
  opacity: 0;
  transition: opacity var(--dur) var(--ease);
}
.task:hover .task-actions .icon-btn {
  opacity: 1;
}
.run {
  height: 28px;
  padding: 0 12px;
  gap: 5px;
  border: none;
  border-radius: 14px;
  background: var(--accent-soft);
  box-shadow: none;
  color: var(--accent-ink);
  font-size: 12.5px;
  font-weight: 600;
}
.run:hover:not(:disabled) {
  background: var(--accent);
  color: #fff;
}

/* 订单列表 */
.list-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
}
.fc {
  margin-left: 6px;
  font-family: var(--font-mono);
  font-size: 11.5px;
  color: var(--muted);
}
.fc.alert {
  color: var(--err);
  font-weight: 600;
}
.search {
  position: relative;
  display: flex;
  align-items: center;
}
.search svg {
  position: absolute;
  left: 10px;
  color: var(--muted);
  pointer-events: none;
}
.search input {
  width: 240px;
  height: 32px;
  padding-left: 32px;
  border-radius: 9px;
  background: var(--panel);
}
.table {
  border-radius: 14px;
  background: var(--panel);
  box-shadow: 0 0 0 1px var(--border), var(--shadow-sm);
  overflow: hidden;
}
.thead,
.trow {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 190px 110px 110px 20px;
  align-items: center;
  gap: 16px;
  padding: 0 16px 0 20px;
}
.thead {
  height: 38px;
  font-size: 12px;
  color: var(--muted);
  border-bottom: 1px solid var(--border);
}
.trow {
  width: 100%;
  height: auto;
  min-height: 60px;
  border: none;
  border-radius: 0;
  border-bottom: 1px solid var(--border);
  background: transparent;
  box-shadow: none;
  text-align: left;
  font-weight: 400;
  transition: background-color var(--dur) var(--ease), background-color 600ms var(--ease);
}
.trow:last-of-type {
  border-bottom: none;
}
.trow:hover:not(:disabled) {
  background: #fafbfc;
}
.trow.sel,
.trow.sel:hover:not(:disabled) {
  background: var(--accent-soft);
}
.trow.flash {
  background: var(--accent-soft);
}
.c-route {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 10px 0;
}
.route {
  font-size: 14px;
  font-weight: 500;
  color: var(--text);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.sub {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.sub .mono {
  font-family: var(--font-mono);
  font-size: 11.5px;
  color: var(--muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.op {
  flex: none;
  display: inline-flex;
  align-items: center;
  height: 20px;
  padding: 0 7px;
  border-radius: 6px;
  background: var(--raised);
  color: var(--text-2);
  font-size: 11.5px;
  font-weight: 500;
}
.op.auto {
  background: transparent;
  box-shadow: inset 0 0 0 1px var(--border-strong);
  color: var(--muted);
}
.c-veh {
  font-size: 13px;
  color: var(--text-2);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.c-state {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  font-size: 13px;
  color: var(--text);
}
.c-time {
  font-size: 12.5px;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}
.c-go {
  color: var(--border-strong);
}
.trow:hover .c-go {
  color: var(--muted);
}
.empty {
  padding: 56px 24px;
}
.load-more {
  display: flex;
  margin: 12px auto 0;
  color: var(--accent-ink);
}

/* 详情 */
.detail {
  width: 380px;
  flex: none;
  display: flex;
  flex-direction: column;
  min-height: 0;
  background: var(--panel);
  border-left: 1px solid var(--border);
}
.detail :deep(.n-spin-container),
.detail :deep(.n-spin-content) {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
}
.d-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  height: 52px;
  padding: 0 12px 0 24px;
  border-bottom: 1px solid var(--border);
}
.d-kind {
  font-size: 13px;
  color: var(--muted);
}
.d-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 24px;
}
.d-head h3 {
  margin: 0;
  font-size: 18px;
  font-weight: 600;
  line-height: 1.35;
  overflow-wrap: anywhere;
}
.d-state {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  margin-top: 8px;
  font-size: 13.5px;
  color: var(--text-2);
}
.d-stops {
  margin: 20px 0 0;
  padding: 0;
  list-style: none;
}
.d-stops li {
  display: flex;
  align-items: center;
  gap: 12px;
  min-height: 36px;
}
.d-num {
  width: 20px;
  height: 20px;
  flex: none;
  display: grid;
  place-items: center;
  border-radius: 50%;
  background: var(--raised);
  color: var(--text-2);
  font-size: 11.5px;
  font-weight: 600;
}
.d-loc {
  flex: 1;
  min-width: 0;
  font-size: 14px;
}
.kv-list {
  margin: 20px 0 0;
}
.kv-list > div {
  display: grid;
  grid-template-columns: 72px 1fr;
  align-items: baseline;
  gap: 12px;
  padding: 10px 0;
  border-top: 1px solid var(--border);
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
.kv-list dd small {
  color: var(--muted);
}
.kv-list dd.mono {
  font-family: var(--font-mono);
  font-size: 12px;
}
.dd-veh {
  display: flex;
  align-items: center;
  gap: 6px;
}
.dd-veh svg {
  color: var(--muted);
}
.timeline {
  margin-top: 24px;
}
.t-title {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-bottom: 10px;
  font-size: 12.5px;
  color: var(--muted);
}
.timeline ol {
  margin: 0;
  padding: 0;
  list-style: none;
}
.timeline li {
  position: relative;
  display: flex;
  align-items: baseline;
  gap: 12px;
  padding: 0 0 14px 20px;
}
.timeline li::before {
  content: '';
  position: absolute;
  left: 4px;
  top: 12px;
  bottom: -2px;
  width: 1px;
  background: var(--border-strong);
}
.timeline li.last::before {
  display: none;
}
.t-dot {
  position: absolute;
  left: 0;
  top: 5px;
  width: 9px;
  height: 9px;
  border-radius: 50%;
  background: var(--panel);
  box-shadow: inset 0 0 0 2px var(--border-strong);
}
.timeline li.last .t-dot {
  box-shadow: inset 0 0 0 2px var(--accent);
}
.t-text {
  flex: 1;
  font-size: 13px;
}
.t-time {
  font-size: 12px;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}
.d-actions {
  margin-top: 24px;
  display: flex;
}
.d-actions button {
  flex: 1;
  height: 38px;
}
@media (max-width: 1280px) {
  .thead,
  .trow {
    grid-template-columns: minmax(0, 1fr) 150px 96px 96px 20px;
  }
  .detail {
    width: 340px;
  }
}
</style>
