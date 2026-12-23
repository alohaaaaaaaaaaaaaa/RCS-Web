<script setup lang="ts">
// 车辆管理：发现 → 接入 → 检查（连接、调度、位置、试走）→ 日常查看。
// 新车接入后直接打开它的详情，按检查清单一步步确认能用。
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { NDrawer, NDrawerContent, NModal, NPopover, NSwitch, useDialog, useMessage } from 'naive-ui'
import { Check, ChevronRight, CircleAlert, Copy, LoaderCircle, Play, RadioTower, Trash2 } from '@lucide/vue'
import { bff } from '../shared/bff'
import { request } from '../shared/http'
import { useRefresh } from '../shared/useRefresh'
import { api } from '../monitor/api'
import type { PlantModel } from '../monitor/api'
import { friendlyError } from '../shared/errors'
import MiniMap from '../shared/MiniMap.vue'
import type { DiscoveredVehicle, Discovery, VdaDiagnostics, VdaVehicleInfo } from '../shared/bff'
import { useI18n } from '../i18n'

const props = defineProps<{ initialVehicle?: string }>()
const message = useMessage()
const { t: tr } = useI18n()
const confirm = useDialog()

const diagnostics = ref<VdaDiagnostics | null>(null)
const discovery = ref<Discovery | null>(null)
const model = ref<PlantModel | null>(null)
const loadError = ref('')
const loaded = ref(false)
let timer: number | null = null
let modelTimer: number | null = null

const ALIVE_S = 30
const ALIGN_TOLERANCE_MM = 500
const canControl = ref(false)
const loadControl = useRefresh(
  (signal) => request<{ permissions?: string[] }>('/auth/me', { signal }),
  (me) => { canControl.value = me.permissions?.includes('vehicle:control') === true },
  () => { canControl.value = false },
)

const refresh = useRefresh(
  (signal) => Promise.all([bff.vdaVehicles(signal), bff.vdaDiscovered(signal)]),
  ([d, s]) => {
    diagnostics.value = d
    discovery.value = s
    loadError.value = ''
    loaded.value = true
  },
  (error) => {
    loadError.value = friendlyError(error)
    loaded.value = true
  },
)
const loadModel = useRefresh(api.plantModel, (value) => { model.value = value }, () => {
  // 地图读不到时保留上次结果。
})

const pointPos = computed(() => new Map((model.value?.points ?? []).map((p) => [p.name, p.position])))
const heard = computed(() => {
  const m = new Map<string, DiscoveredVehicle>()
  // 厂商和序列号可以跨不同的接口或协议版本重复，按完整主题匹配。
  for (const d of discovery.value?.vehicles ?? []) m.set(d.topic_prefix || d.key, d)
  return m
})
const heardOf = (v: VdaVehicleInfo) => heard.value.get(v.topic_prefix)
const alive = (d: DiscoveredVehicle | undefined) => !!d && d.connection_state === 'ONLINE' && d.silent_s < ALIVE_S
function pauseNotice(v: VdaVehicleInfo) {
  const h = heardOf(v)
  if (h && alive(h) && (h.paused === true && !v.device_paused || h.paused === false && v.device_paused)) {
    return { label: 'vehicles.pauseUnknown', text: 'vehicles.pauseMismatch' }
  }
  if (v.device_paused) return { label: 'vehicle.status.paused.label', text: canResume(v) ? 'vehicles.resumeHint' : 'vehicles.devicePaused' }
  return v.paused ? { label: 'vehicle.status.paused.label', text: 'vehicles.kernelPaused' } : null
}

function ago(s: number): string {
  if (s < 3) return tr('vehicles.justNow')
  if (s < 60) return tr('vehicles.secondsAgo', { n: Math.round(s) })
  if (s < 3600) return tr('vehicles.minutesAgo', { n: Math.round(s / 60) })
  return tr('vehicles.hoursAgo', { n: Math.round(s / 3600) })
}


const pending = computed(() =>
  (discovery.value?.vehicles ?? [])
    .filter((v) => !v.registered_as)
    .sort((a, b) => Number(alive(b)) - Number(alive(a))),
)

/** VDA5050 上报的是米和弧度，地图是毫米和度 */
function markerOfSeen(d: DiscoveredVehicle) {
  if (!d.position) return null
  return { x: d.position.x * 1000, y: d.position.y * 1000, theta: ((d.position.theta ?? 0) * 180) / Math.PI }
}

function pendingNote(d: DiscoveredVehicle): { tone: 'ok' | 'warn' | 'muted'; text: string } {
  if (!alive(d)) return { tone: 'muted', text: tr('vehicles.offlineAgo', { ago: ago(d.silent_s) }) }
  if (!d.last_node_id) return { tone: 'warn', text: tr('vehicles.noReportedPoint') }
  if (!d.node_known) return { tone: 'warn', text: tr('vehicles.nodeNotOnMap', { node: d.last_node_id }) }
  return { tone: 'ok', text: tr('vehicles.atNode', { node: d.last_node_id }) }
}


type Tone = 'ok' | 'warn' | 'err' | 'muted' | 'busy'
interface Check {
  key: 'broker' | 'kernel' | 'align' | 'route' | 'drive'
  title: string
  tone: Tone
  text: string
}

const fleet = computed(() => {
  const rank = (v: VdaVehicleInfo) => ({ err: 0, warn: 1, muted: 2, busy: 3, ok: 4 })[summary(v).tone]
  return [...(diagnostics.value?.vehicles ?? [])].sort((a, b) => rank(a) - rank(b) || a.name.localeCompare(b.name))
})

function alignment(v: VdaVehicleInfo): { delta: number | null; moving: boolean } {
  const p = v.precise_position
  const pt = v.current_position ? pointPos.value.get(v.current_position) : undefined
  const moving = v.state === 'EXECUTING'
  if (!p || !pt) return { delta: null, moving }
  return { delta: Math.hypot(p.x - pt.x, p.y - pt.y), moving }
}

function canResume(v: VdaVehicleInfo): boolean {
  const h = heardOf(v)
  if (!canControl.value || loadError.value || !discovery.value?.listening || !h || !alive(h)) return false
  if (!v.topic_prefix || !v.current_position || !h.node_known || h.last_node_id !== v.current_position) return false
  return v.device_paused === true && h.paused === true && h.driving === false && !h.errors.length &&
    v.state === 'IDLE' && v.proc_state === 'IDLE' && !v.transport_order && !Object.values(v.errors).some(Boolean) &&
    ['TO_BE_UTILIZED', 'TO_BE_RESPECTED'].includes(v.integration_level)
}

function checks(v: VdaVehicleInfo): Check[] {
  const h = heardOf(v)
  const broker: Check = alive(h)
    ? { key: 'broker', title: tr('vehicles.check.broker'), tone: 'ok', text: tr('vehicles.check.brokerOk', { ago: ago(h!.silent_s) }) }
    : {
        key: 'broker',
        title: tr('vehicles.check.broker'),
        tone: 'err',
        text: h
          ? tr('vehicles.check.brokerStale', { ago: ago(h.silent_s) })
          : tr('vehicles.check.brokerNone', { prefix: v.topic_prefix }),
      }
  const pause = pauseNotice(v)
  let kernel: Check
  if (v.state === 'UNKNOWN') {
    kernel = { key: 'kernel', title: tr('vehicles.check.kernel'), tone: broker.tone === 'ok' ? 'busy' : 'muted', text: broker.tone === 'ok' ? tr('vehicles.check.establishing') : tr('vehicles.check.waitConnect') }
  } else if (v.errors['vda5050:errors.fatal']) {
    kernel = { key: 'kernel', title: tr('vehicles.check.kernel'), tone: 'err', text: tr('vehicles.check.vehicleFault', { error: v.errors['vda5050:errors.fatal'] }) }
  } else if (pause) {
    kernel = { key: 'kernel', title: tr('vehicles.check.kernel'), tone: 'warn', text: tr(pause.text) }
  } else if (v.integration_level !== 'TO_BE_UTILIZED') {
    kernel = { key: 'kernel', title: tr('vehicles.check.kernel'), tone: 'warn', text: tr('vehicles.check.notDispatch') }
  } else {
    kernel = { key: 'kernel', title: tr('vehicles.check.kernel'), tone: 'ok', text: tr('vehicles.check.inDispatch') }
  }
  const a = alignment(v)
  let align: Check
  if (kernel.tone !== 'ok' && kernel.tone !== 'warn') align = { key: 'align', title: tr('vehicles.check.align'), tone: 'muted', text: tr('vehicles.check.afterConnect') }
  else if (a.delta == null) align = { key: 'align', title: tr('vehicles.check.align'), tone: 'warn', text: tr('vehicles.check.noCoord') }
  else if (a.moving) align = { key: 'align', title: tr('vehicles.check.align'), tone: 'busy', text: tr('vehicles.check.moving') }
  else if (a.delta <= ALIGN_TOLERANCE_MM)
    align = { key: 'align', title: tr('vehicles.check.align'), tone: 'ok', text: tr('vehicles.check.deltaMm', { point: v.current_position ?? '', n: Math.round(a.delta) }) }
  else
    align = {
      key: 'align',
      title: tr('vehicles.check.align'),
      tone: 'err',
      text: tr('vehicles.check.deltaM', { point: v.current_position ?? '', n: (a.delta / 1000).toFixed(2) }),
    }
  let route: Check
  if (!v.current_position) route = { key: 'route', title: tr('vehicles.check.route'), tone: 'muted', text: tr('vehicles.check.noPoint') }
  else if (!model.value) route = { key: 'route', title: tr('vehicles.check.route'), tone: 'muted', text: tr('vehicles.check.noMap') }
  else {
    const hasExit =
      model.value.paths.some((p) => !p.locked && p.srcPointName === v.current_position && (p.maxVelocity ?? 1) > 0) ||
      model.value.paths.some(
        (p) => !p.locked && p.destPointName === v.current_position && (p.maxReverseVelocity ?? 0) > 0,
      )
    route = hasExit
      ? { key: 'route', title: tr('vehicles.check.route'), tone: 'ok', text: tr('vehicles.check.canEnter', { point: v.current_position }) }
      : { key: 'route', title: tr('vehicles.check.route'), tone: 'err', text: tr('vehicles.check.noExit', { point: v.current_position }) }
  }
  const t = drives.value[v.name]
  let drive: Check
  if (t?.state === 'running') drive = { key: 'drive', title: tr('vehicles.check.drive'), tone: 'busy', text: tr('vehicles.check.driving', { from: t.from, to: t.to }) }
  else if (t?.state === 'passed') drive = { key: 'drive', title: tr('vehicles.check.drive'), tone: 'ok', text: tr('vehicles.check.drivePassed', { from: t.from, to: t.to }) }
  else if (t?.state === 'failed') drive = { key: 'drive', title: tr('vehicles.check.drive'), tone: 'err', text: t.error ?? tr('vehicles.check.driveFailed') }
  else drive = { key: 'drive', title: tr('vehicles.check.drive'), tone: 'muted', text: tr('vehicles.check.driveIdle') }
  return [broker, kernel, align, route, drive]
}

/** 卡片上只给一个状态 + 一句话：取检查清单里第一个没通过的 */
function summary(v: VdaVehicleInfo): { tone: Tone; label: string; text: string } {
  const cs = checks(v)
  const [broker, kernel, align, route] = cs
  if (broker.tone === 'err') return { tone: 'err', label: tr('vehicles.summary.notConnected'), text: broker.text }
  if (kernel.tone === 'err') return { tone: 'err', label: tr('vehicles.summary.fault'), text: kernel.text }
  if (kernel.tone === 'busy' || kernel.tone === 'muted') return { tone: 'busy', label: tr('vehicles.summary.connecting'), text: kernel.text }
  if (kernel.tone === 'warn') {
    return { tone: 'warn', label: tr(pauseNotice(v)?.label ?? 'vehicles.summary.notDispatch'), text: kernel.text }
  }
  if (align.tone === 'err') return { tone: 'warn', label: tr('vehicles.summary.notAligned'), text: align.text }
  if (!v.current_position) return { tone: 'warn', label: tr('vehicles.positionUnknown'), text: route.text }
  if (route.tone === 'err') return { tone: 'warn', label: tr('vehicles.summary.notAligned'), text: route.text }
  const where = v.current_position ? tr('vehicles.atPoint', { point: v.current_position }) : tr('vehicles.positionUnknown')
  if (v.transport_order) return { tone: 'ok', label: tr('vehicles.summary.executing'), text: tr('vehicles.executingText', { where }) }
  return { tone: 'ok', label: tr('vehicles.summary.ready'), text: tr('vehicles.readyText', { where }) }
}

const markerOf = (v: VdaVehicleInfo) =>
  v.precise_position
    ? { x: v.precise_position.x, y: v.precise_position.y, theta: typeof v.orientation_angle === 'number' ? v.orientation_angle : 0 }
    : v.current_position && pointPos.value.get(v.current_position)
      ? { ...pointPos.value.get(v.current_position)!, theta: 0 }
      : null

const TONE_COLOR: Record<Tone, string> = { ok: '#15803d', warn: '#b45309', err: '#c2312f', muted: '#8b94a1', busy: '#2563eb' }


const openName = ref<string | null>(props.initialVehicle ?? null)
const opened = computed(() => fleet.value.find((v) => v.name === openName.value) ?? null)
const resuming = ref(false)

function confirmResume(vehicle: VdaVehicleInfo) {
  const { name, topic_prefix, current_position } = vehicle
  if (resuming.value || !current_position || !canResume(vehicle)) return
  confirm.warning({
    title: tr('vehicles.resumeTitle', { name }),
    content: tr('vehicles.resumeCheck', { point: current_position, topic: topic_prefix }),
    positiveText: tr('vehicles.resumeConfirm'),
    negativeText: tr('common.cancel'),
    onPositiveClick: async () => {
      if (resuming.value) return
      resuming.value = true
      try {
        // 确认期间可能换车、换点或恢复行驶。服务端还会在站点锁内再次核对。
        await Promise.all([refresh(), loadControl()])
        const current = opened.value
        if (!current || current.name !== name || current.topic_prefix !== topic_prefix ||
            current.current_position !== current_position || !canResume(current)) {
          message.warning(tr('vehicles.resumeChanged'))
          return
        }
        const result = await bff.resumeVehicle(name, { topic_prefix, current_position })
        if (result.ok && result.vehicle === name && result.level === 'TO_BE_RESPECTED') {
          message.success(tr('vehicles.resumeDone', { name }))
        } else {
          message.warning(tr('vehicles.resumeUnconfirmed'))
        }
      } catch (error) {
        message.error(tr('vehicles.resumeFailed', { err: friendlyError(error) }))
      } finally {
        await refresh()
        resuming.value = false
      }
    },
  })
}

async function enableDispatch(name: string) {
  if (resuming.value || !opened.value || opened.value.name !== name || pauseNotice(opened.value)) return
  try {
    await api.setIntegrationLevel(name, 'TO_BE_UTILIZED')
    message.success(tr('vehicles.enabled', { name }))
    await refresh()
  } catch (e) {
    message.error(friendlyError(e))
  }
}

async function copy(text: string) {
  try {
    await navigator.clipboard.writeText(text)
    message.success(tr('vehicles.copyOk'))
  } catch {
    message.error(tr('vehicles.copyFail'))
  }
}

const resyncing = ref(false)
function confirmResync(name: string) {
  if (resyncing.value) return
  confirm.warning({
    title: tr('vehicles.resyncTitle', { name }),
    content: tr('vehicles.resyncWarning'),
    positiveText: tr('vehicles.resyncConfirm'),
    negativeText: tr('common.cancel'),
    onPositiveClick: async () => {
      if (resyncing.value) return
      const current = fleet.value.find((v) => v.name === name)
      if (!current || current.current_position || current.transport_order) {
        message.warning(tr('vehicles.resyncChanged'))
        return
      }
      resyncing.value = true
      try {
        const result = await bff.resyncPosition(name)
        if (result.currentPosition) message.success(tr('vehicles.resyncDone', { name, point: result.currentPosition }))
        else message.warning(tr('vehicles.resyncPending', { name }))
      } catch (error) {
        message.error(friendlyError(error))
      } finally {
        await refresh()
        resyncing.value = false
      }
    },
  })
}

function removeVehicle(v: VdaVehicleInfo) {
  const stillTalking = alive(heardOf(v))
  confirm.warning({
    title: tr('vehicles.removeTitle', { name: v.name }),
    content: stillTalking
      ? tr('vehicles.removeConnected')
      : tr('vehicles.removeOffline'),
    positiveText: tr('vehicles.removeAction'),
    negativeText: tr('common.cancel'),
    onPositiveClick: async () => {
      try {
        await bff.vdaRemove(v.name)
        message.success(tr('vehicles.removed', { name: v.name }))
        openName.value = null
        await refresh()
      } catch (e) {
        message.error(friendlyError(e))
        return false
      }
    },
  })
}


interface DriveRun {
  state: 'running' | 'passed' | 'failed'
  order: string
  from: string
  to: string
  error?: string
  startedAt: number
}
const drives = ref<Record<string, DriveRun>>({})
const driveTimers: Record<string, number> = {}
const startingDrives = ref(new Set<string>())

async function testDrive(v: VdaVehicleInfo) {
  if (startingDrives.value.has(v.name) || drives.value[v.name]?.state === 'running') return
  startingDrives.value.add(v.name)
  try {
    const r = await bff.vdaTestDrive(v.name)
    if (r.dispatch_pending) message.warning(tr('vehicles.drivePending', { order: r.order }))
    drives.value[v.name] = { state: 'running', order: r.order, from: r.from, to: r.to, startedAt: Date.now() }
    pollDrive(v.name)
  } catch (e) {
    message.error(friendlyError(e))
  } finally {
    startingDrives.value.delete(v.name)
  }
}

function pollDrive(name: string) {
  window.clearTimeout(driveTimers[name])
  driveTimers[name] = window.setTimeout(async () => {
    const run = drives.value[name]
    if (!run || run.state !== 'running') return
    try {
      const o = await api.order(run.order)
      if (o.state === 'FINISHED') {
        drives.value[name] = { ...run, state: 'passed' }
        message.success(tr('vehicles.driveDone', { name }))
        return
      }
      if (['FAILED', 'WITHDRAWN', 'UNROUTABLE'].includes(o.state)) {
        drives.value[name] = { ...run, state: 'failed', error: o.state === 'UNROUTABLE' ? tr('vehicles.driveNoRoute', { from: run.from, to: run.to }) : tr('vehicles.driveAborted') }
        return
      }
    } catch {
      /* 偶发读不到时继续等 */
    }
    if (Date.now() - run.startedAt > 90_000) {
      drives.value[name] = { ...run, state: 'failed', error: tr('vehicles.driveTimeout') }
      return
    }
    pollDrive(name)
  }, 1500)
}

const driveRoute = (name: string) => {
  const t = drives.value[name]
  return t && t.state !== 'failed' ? [t.from, t.to] : []
}


const joining = ref<DiscoveredVehicle | null>(null)
const joiningPaused = computed(() => {
  const d = joining.value
  return !!d && (heard.value.get(d.topic_prefix || d.key) ?? d).paused === true
})
const form = ref({ name: '', mapId: '', utilize: true })
const showAdvanced = ref(false)
const submitting = ref(false)
const formError = ref('')

function suggestName(d: DiscoveredVehicle): string {
  const taken = new Set(fleet.value.map((v) => v.name))
  const n = /^\d+$/.test(d.serial_number) ? `AGV-${d.serial_number.padStart(2, '0')}` : `AGV-${d.serial_number}`
  return taken.has(n) ? `${d.manufacturer}-${d.serial_number}` : n
}

function openJoin(d: DiscoveredVehicle) {
  joining.value = d
  form.value = { name: suggestName(d), mapId: d.map_id ?? 'map', utilize: true }
  showAdvanced.value = false
  formError.value = ''
}

const nameProblem = computed(() => {
  const n = form.value.name.trim()
  if (!n) return tr('vehicles.nameRequired')
  if (!/^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/.test(n)) return tr('vehicles.nameInvalid')
  if (fleet.value.some((v) => v.name === n)) return tr('vehicles.nameTaken')
  return ''
})

async function submitJoin() {
  const d = joining.value
  if (!d || nameProblem.value || submitting.value) return
  const name = form.value.name.trim()
  submitting.value = true
  formError.value = ''
  try {
    const result = await bff.vdaOnboard({
      name,
      manufacturer: d.manufacturer,
      serial_number: d.serial_number,
      version: d.version || '2.0',
      interface_name: d.interface_name,
      map_id: form.value.mapId.trim() || null,
      utilize: !joiningPaused.value && form.value.utilize,
    })
    joining.value = null
    if (result.warning) message.warning(`${name} · ${result.warning}`, { duration: 0, closable: true })
    await refresh()
    // 接入后直接进入它的检查清单
    openName.value = name
  } catch (e) {
    formError.value = friendlyError(e)
  } finally {
    submitting.value = false
  }
}

onMounted(() => {
  void loadControl()
  void refresh()
  void loadModel()
  timer = window.setInterval(() => void refresh(true), 3000)
  modelTimer = window.setInterval(() => void loadModel(true), 30_000)
})
onBeforeUnmount(() => {
  openName.value = null
  if (timer !== null) window.clearInterval(timer)
  if (modelTimer !== null) window.clearInterval(modelTimer)
  for (const t of Object.values(driveTimers)) window.clearTimeout(t)
})
</script>

<template>
  <div class="onboard">
    <header class="page-head">
      <span class="page-title">{{ tr('nav.vehicles') }}</span>
      <span class="page-sub">{{ tr('vehicles.subtitle') }}</span>
      <span class="spacer" />
      <NPopover trigger="click" placement="bottom-end" :show-arrow="false" raw>
        <template #trigger>
          <button class="broker" :class="{ bad: discovery && !discovery.listening }">
            <span class="dot" :class="discovery?.listening ? 'ok live' : 'err'" />
            {{ discovery?.listening ? tr('vehicles.listening') : tr('vehicles.notListening') }}
            <ChevronRight :size="14" :stroke-width="1.75" class="rot" />
          </button>
        </template>
        <div class="help">
          <div class="help-head">
            <RadioTower :size="16" :stroke-width="1.75" />
            <b>{{ tr('vehicles.howTo') }}</b>
          </div>
          <p>{{ tr('vehicles.howToText') }}</p>
          <dl>
            <div>
              <dt>{{ tr('vehicles.brokerAddress') }}</dt>
              <dd class="mono">
                {{ diagnostics?.broker.host ?? '—' }}:{{ diagnostics?.broker.port ?? '—' }}
                <span v-if="diagnostics?.broker.secure" class="tag ok">TLS</span>
              </dd>
            </div>
            <div><dt>{{ tr('vehicles.topicPrefix') }}</dt><dd class="mono">{{ tr('vehicles.topicPrefixHint') }}</dd></div>
            <div><dt>{{ tr('vehicles.protocol') }}</dt><dd>VDA5050 2.0</dd></div>
          </dl>
          <p v-if="discovery && !discovery.listening" class="help-err">{{ tr('vehicles.brokerError', { err: discovery.error ?? tr('vehicles.unknownReason') }) }}</p>
        </div>
      </NPopover>
    </header>

    <main class="page-body">
      <p v-if="loadError" class="banner">{{ loadError }}</p>

      <section v-if="pending.length" class="group">
        <h2 class="group-title">{{ tr('vehicles.discovered') }} <span class="count">{{ pending.length }}</span></h2>
        <div class="grid">
          <article v-for="d in pending" :key="d.key" class="card vcard new" :class="{ gone: !alive(d) }">
            <div class="thumb">
              <MiniMap :model="model" :marker="markerOfSeen(d)" :highlight="d.node_known ? d.last_node_id : null" :focus="2.2" />
              <span class="badge">{{ tr('vehicles.newVehicle') }}</span>
            </div>
            <div class="vbody">
              <div class="vtitle">
                <b>{{ d.manufacturer }} / {{ d.serial_number }}</b>
                <span class="sub mono">VDA5050 {{ d.version || '—' }}</span>
              </div>
              <p class="note" :class="pendingNote(d).tone">
                <CircleAlert v-if="pendingNote(d).tone === 'warn'" :size="14" :stroke-width="2" />
                {{ pendingNote(d).text }}<template v-if="d.battery != null && alive(d)"> · {{ tr('vehicles.battery', { n: Math.round(d.battery) }) }}</template>
              </p>
              <button class="primary block" :disabled="!alive(d)" @click="openJoin(d)">{{ tr('vehicles.join') }}</button>
            </div>
          </article>
        </div>
      </section>

      <section class="group">
        <h2 class="group-title">
          {{ tr('vehicles.fleet') }} <span class="count">{{ fleet.length }}</span>
          <span v-if="!pending.length && loaded" class="quiet">{{ tr('vehicles.noPending') }}</span>
        </h2>
        <div v-if="loaded && !fleet.length" class="card empty">
          <span class="empty-title">{{ tr('vehicles.noVehicles') }}</span>
          <span>{{ tr('vehicles.noVehiclesHint') }}</span>
        </div>
        <div class="grid">
          <article
            v-for="v in fleet"
            :key="v.name"
            class="card vcard clickable"
            tabindex="0"
            @click="openName = v.name"
            @keydown.enter="openName = v.name"
          >
            <div class="thumb">
              <MiniMap
                :model="model"
                :marker="markerOf(v)"
                :marker-color="TONE_COLOR[summary(v).tone]"
                :route="driveRoute(v.name)"
                :focus="2.2"
              />
            </div>
            <div class="vbody">
              <div class="vtitle">
                <b>{{ v.name }}</b>
                <span class="pill" :class="summary(v).tone"><span class="dot" />{{ summary(v).label }}</span>
              </div>
              <p class="note">{{ summary(v).text }}</p>
              <div class="meta">
                <span class="mono">{{ v.manufacturer }} / {{ v.serial_number }}</span>
                <span v-if="v.energy_level != null">{{ tr('vehicles.battery', { n: Math.round(v.energy_level) }) }}</span>
              </div>
            </div>
          </article>
        </div>
      </section>
    </main>

    <NModal
      :show="!!joining"
      preset="card"
      :title="joining ? tr('vehicles.join.title', { name: `${joining.manufacturer} / ${joining.serial_number}` }) : ''"
      :style="{ width: '480px' }"
      :bordered="false"
      :mask-closable="!submitting"
      :closable="!submitting"
      @update:show="(v: boolean) => !v && !submitting && (joining = null)"
    >
      <div v-if="joining" class="form">
        <div class="join-map">
          <MiniMap :model="model" :marker="markerOfSeen(joining)" :highlight="joining.node_known ? joining.last_node_id : null" :focus="1.6" />
          <span class="map-cap">
            {{ joining.last_node_id ? tr('vehicles.join.atPoint', { point: joining.last_node_id }) : tr('vehicles.join.noPoint') }}{{ tr('vehicles.join.confirm') }}
          </span>
        </div>
        <label class="field">
          <span>{{ tr('vehicles.join.name') }}</span>
          <input v-model="form.name" :disabled="submitting" spellcheck="false" @keydown.enter="submitJoin" />
          <small v-if="nameProblem" class="bad">{{ nameProblem }}</small>
          <small v-else>{{ tr('vehicles.join.nameHint') }}</small>
        </label>
        <div class="switch-row" @click="!submitting && !joiningPaused && (form.utilize = !form.utilize)">
          <div>
            <span>{{ tr('vehicles.join.enable') }}</span>
            <small>{{ tr(joiningPaused ? 'vehicles.join.paused' : 'vehicles.join.enableHint') }}</small>
          </div>
          <NSwitch :value="!joiningPaused && form.utilize" :disabled="submitting || joiningPaused" @click.stop @update:value="(v: boolean) => (form.utilize = v)" />
        </div>
        <button class="disclosure" type="button" @click="showAdvanced = !showAdvanced">
          <ChevronRight :size="14" :stroke-width="1.75" :class="{ rot: showAdvanced }" />
          {{ tr('vehicles.join.advanced') }}
        </button>
        <label v-if="showAdvanced" class="field">
          <span>{{ tr('vehicles.join.mapId') }}</span>
          <input v-model="form.mapId" :disabled="submitting" spellcheck="false" class="mono" />
          <small>{{ tr('vehicles.join.mapHint') }}</small>
        </label>
        <p v-if="formError" class="banner">{{ formError }}</p>
        <p v-else-if="submitting" class="hint">{{ tr('vehicles.join.writing') }}</p>
      </div>
      <template #footer>
        <div class="footer">
          <button :disabled="submitting" @click="joining = null">{{ tr('vehicles.join.cancel') }}</button>
          <button class="primary" :disabled="submitting || !!nameProblem" @click="submitJoin">
            <LoaderCircle v-if="submitting" :size="14" class="spin" />
            {{ submitting ? tr('vehicles.join.submitting') : tr('vehicles.join') }}
          </button>
        </div>
      </template>
    </NModal>

    <NDrawer :show="!!opened" :width="460" placement="right" :auto-focus="false" @update:show="(v: boolean) => !v && (openName = null)">
      <NDrawerContent v-if="opened" :native-scrollbar="false" closable>
        <template #header>
          <div class="sheet-title">
            <span>{{ opened.name }}</span>
            <span class="pill" :class="summary(opened).tone"><span class="dot" />{{ summary(opened).label }}</span>
          </div>
        </template>

        <div class="sheet-map">
          <MiniMap
            :model="model"
            :marker="markerOf(opened)"
            :marker-color="TONE_COLOR[summary(opened).tone]"
            :highlight="opened.current_position"
            :route="driveRoute(opened.name)"
            :focus="2.6"
          />
        </div>

        <h3 class="sheet-h">{{ tr('vehicles.detail.checks') }}</h3>
        <ol class="checks">
          <li v-for="c in checks(opened)" :key="c.key" :class="c.tone">
            <span class="ck">
              <Check v-if="c.tone === 'ok'" :size="13" :stroke-width="2.5" />
              <LoaderCircle v-else-if="c.tone === 'busy'" :size="13" :stroke-width="2.25" class="spin" />
              <CircleAlert v-else-if="c.tone === 'err' || c.tone === 'warn'" :size="13" :stroke-width="2.25" />
            </span>
            <div class="ct">
              <b>{{ c.title }}</b>
              <span>{{ c.text }}</span>
            </div>
            <button
              v-if="c.key === 'kernel' && canResume(opened)"
              class="sm"
              :disabled="resuming"
              @click="confirmResume(opened)"
            >
              {{ tr(resuming ? 'common.processing' : 'vehicles.resume') }}
            </button>
            <button
              v-else-if="c.key === 'kernel' && c.tone === 'warn' && !pauseNotice(opened)"
              class="primary sm"
              :disabled="resuming || !!loadError"
              @click="enableDispatch(opened.name)"
            >
              {{ tr('vehicles.detail.participate') }}
            </button>
            <button
              v-if="c.key === 'align' && !opened.current_position"
              class="sm"
              :disabled="resyncing || !!opened.transport_order"
              @click="confirmResync(opened.name)"
            >
              {{ tr('vehicles.resync') }}
            </button>
            <button
              v-if="c.key === 'drive' && c.tone !== 'busy'"
              class="sm"
              :class="{ primary: c.tone === 'muted' }"
              :disabled="resuming || startingDrives.has(opened.name) || summary(opened).label !== tr('vehicles.summary.ready')"
              :title="summary(opened).label !== tr('vehicles.summary.ready') ? tr('vehicles.detail.readyOnly') : ''"
              @click="testDrive(opened)"
            >
              <Play :size="12" :stroke-width="2" />
              {{ c.tone === 'muted' ? tr('vehicles.detail.tryDrive') : tr('vehicles.detail.tryAgain') }}
            </button>
          </li>
        </ol>

        <h3 class="sheet-h">{{ tr('vehicles.detail.info') }}</h3>
        <dl class="kv">
          <div><dt>{{ tr('vehicles.detail.manufacturer') }}</dt><dd class="mono">{{ opened.manufacturer }} / {{ opened.serial_number }}</dd></div>
          <div><dt>{{ tr('vehicles.protocol') }}</dt><dd>VDA5050 {{ opened.version }}</dd></div>
          <div>
            <dt>{{ tr('vehicles.topicPrefix') }}</dt>
            <dd class="mono copyable" @click="copy(opened.topic_prefix)">
              {{ opened.topic_prefix }} <Copy :size="12" :stroke-width="1.75" />
            </dd>
          </div>
          <div><dt>{{ tr('vehicles.join.mapId') }}</dt><dd class="mono">{{ opened.map_id }}</dd></div>
          <div><dt>{{ tr('vehicles.detail.currentPoint') }}</dt><dd class="mono">{{ opened.current_position ?? '—' }}</dd></div>
          <div><dt>{{ tr('vehicles.detail.energy') }}</dt><dd>{{ opened.energy_level != null ? `${Math.round(opened.energy_level)}%` : '—' }}</dd></div>
          <div class="wide"><dt>{{ tr('vehicles.detail.currentTask') }}</dt><dd class="mono">{{ opened.transport_order ?? tr('vehicles.detail.none') }}</dd></div>
        </dl>

        <div class="danger">
          <div>
            <b>{{ tr('vehicles.detail.remove') }}</b>
            <span>{{ tr('vehicles.detail.removeHint') }}</span>
          </div>
          <button class="danger-btn" :disabled="!!opened.transport_order" @click="removeVehicle(opened)">
            <Trash2 :size="14" :stroke-width="1.75" />
            {{ tr('vehicles.removeAction') }}
          </button>
        </div>
      </NDrawerContent>
    </NDrawer>
  </div>
</template>

<style scoped>
.onboard {
  display: flex;
  flex-direction: column;
  height: 100%;
}
.spacer {
  flex: 1;
}
.mono {
  font-family: var(--font-mono);
  font-size: 12.5px;
}
.banner {
  margin: 0;
  padding: 10px 14px;
  border-radius: var(--radius);
  background: var(--warn-soft);
  color: var(--warn);
  font-size: 13px;
}

/* Broker 状态 + 连接说明 */
.broker {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  height: 30px;
  padding: 0 10px 0 12px;
  border-radius: 999px;
  font-size: 12.5px;
  color: var(--text-2);
}
.broker.bad {
  background: var(--err-soft);
  color: var(--err);
  border-color: transparent;
}
.broker .rot {
  transform: rotate(90deg);
  color: var(--muted);
}
.help {
  width: 340px;
  padding: 16px 18px;
  background: var(--panel);
  border-radius: var(--radius-lg);
  box-shadow: var(--shadow-float);
  font-size: 13px;
  color: var(--text-2);
}
.help-head {
  display: flex;
  align-items: center;
  gap: 8px;
  color: var(--text);
}
.help p {
  margin: 8px 0 12px;
  line-height: 1.6;
}
.help dl {
  margin: 0;
  display: grid;
  gap: 8px;
}
.help dl div {
  display: grid;
  grid-template-columns: 76px 1fr;
  align-items: center;
}
.help dt {
  color: var(--muted);
  font-size: 12px;
}
.help dd {
  margin: 0;
  display: flex;
  align-items: center;
  gap: 6px;
  color: var(--text);
}
.help-err {
  color: var(--err);
  margin-bottom: 0 !important;
}

/* 分组 */
.group {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.group + .group {
  margin-top: 12px;
}
.group-title {
  display: flex;
  align-items: baseline;
  gap: 8px;
  margin: 0;
  font-size: 15px;
  font-weight: 600;
}
.count {
  font-family: var(--font-mono);
  font-size: 12px;
  font-weight: 400;
  color: var(--muted);
}
.quiet {
  margin-left: 8px;
  font-size: 12.5px;
  font-weight: 400;
  color: var(--muted);
}
.grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
  gap: 16px;
}
.empty {
  padding: 40px 0;
}

/* 车辆卡片 */
.vcard {
  display: flex;
  flex-direction: column;
  overflow: hidden;
  transition:
    box-shadow var(--dur) var(--ease),
    transform var(--dur) var(--ease);
}
.vcard.clickable {
  cursor: pointer;
}
.vcard.clickable:hover {
  box-shadow: var(--shadow-float);
  transform: translateY(-1px);
}
.vcard.clickable:focus-visible {
  outline: none;
  box-shadow: var(--ring), var(--shadow);
}
.vcard.new {
  box-shadow: 0 0 0 1.5px var(--accent), var(--shadow);
}
.vcard.gone {
  box-shadow: var(--shadow);
  opacity: 0.7;
}
.thumb {
  position: relative;
  height: 132px;
  border-bottom: 1px solid var(--border);
}
.badge {
  position: absolute;
  top: 10px;
  left: 10px;
  padding: 2px 8px;
  border-radius: 999px;
  background: var(--accent);
  color: #fff;
  font-size: 11.5px;
  font-weight: 600;
}
.vcard.gone .badge {
  background: var(--muted);
}
.vbody {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 14px 16px 16px;
}
.vtitle {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.vtitle b {
  font-size: 14.5px;
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.sub {
  font-size: 12px;
  color: var(--muted);
}
.note {
  display: flex;
  align-items: center;
  gap: 5px;
  margin: 0;
  min-height: 20px;
  font-size: 13px;
  color: var(--text-2);
}
.note.warn {
  color: var(--warn);
}
.note.muted {
  color: var(--muted);
}
.meta {
  display: flex;
  justify-content: space-between;
  font-size: 12px;
  color: var(--muted);
}
.meta .mono {
  font-size: 12px;
}
button.block {
  width: 100%;
  margin-top: 6px;
}

/* 状态胶囊 */
.pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex: none;
  height: 22px;
  padding: 0 9px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 500;
}
.pill .dot {
  width: 6px;
  height: 6px;
  background: currentColor;
}
.pill.ok {
  background: var(--ok-soft);
  color: var(--ok);
}
.pill.warn {
  background: var(--warn-soft);
  color: var(--warn);
}
.pill.err {
  background: var(--err-soft);
  color: var(--err);
}
.pill.busy {
  background: var(--accent-soft);
  color: var(--accent-ink);
}
.pill.muted {
  background: var(--panel-2);
  color: var(--muted);
}

/* 接入弹窗 */
.form {
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.join-map {
  position: relative;
  height: 180px;
  border-radius: var(--radius);
  overflow: hidden;
  border: 1px solid var(--border);
}
.map-cap {
  position: absolute;
  left: 8px;
  right: 8px;
  bottom: 8px;
  padding: 6px 10px;
  border-radius: var(--radius-sm);
  background: rgba(255, 255, 255, 0.92);
  backdrop-filter: blur(8px);
  font-size: 12.5px;
  color: var(--text-2);
}
.field {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.field > span {
  font-size: 13px;
  font-weight: 500;
}
.field small,
.switch-row small {
  font-size: 12px;
  color: var(--muted);
}
.field small.bad {
  color: var(--err);
}
.switch-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  cursor: pointer;
}
.switch-row > div {
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: 13px;
  font-weight: 500;
}
.disclosure {
  align-self: flex-start;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: auto;
  padding: 0;
  border: none;
  background: none;
  box-shadow: none;
  font-size: 13px;
  color: var(--muted);
}
.disclosure:hover:not(:disabled) {
  background: none;
  color: var(--text);
}
.disclosure svg {
  transition: transform var(--dur) var(--ease);
}
.disclosure .rot {
  transform: rotate(90deg);
}
.footer {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}

/* 详情抽屉 */
.sheet-title {
  display: flex;
  align-items: center;
  gap: 10px;
}
.sheet-map {
  height: 200px;
  margin-bottom: 20px;
  border-radius: var(--radius);
  overflow: hidden;
  border: 1px solid var(--border);
}
.sheet-h {
  margin: 0 0 10px;
  font-size: 13px;
  font-weight: 600;
  color: var(--muted);
}
.checks {
  list-style: none;
  margin: 0 0 24px;
  padding: 0;
  border: 1px solid var(--border);
  border-radius: var(--radius);
}
.checks li {
  display: flex;
  align-items: flex-start;
  gap: 12px;
  padding: 12px 14px;
}
.checks li + li {
  border-top: 1px solid var(--border);
}
.ck {
  flex: none;
  width: 20px;
  height: 20px;
  margin-top: 1px;
  display: grid;
  place-items: center;
  border-radius: 50%;
  border: 1.5px solid var(--border-strong);
  color: #fff;
}
.checks li.ok .ck {
  background: var(--ok);
  border-color: var(--ok);
}
.checks li.err .ck {
  background: var(--err);
  border-color: var(--err);
}
.checks li.warn .ck {
  background: #e08a12;
  border-color: #e08a12;
}
.checks li.busy .ck {
  border-color: transparent;
  color: var(--accent);
}
.ct {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.ct b {
  font-size: 13.5px;
  font-weight: 500;
}
.checks li.muted .ct b {
  color: var(--muted);
}
.ct span {
  font-size: 12.5px;
  color: var(--muted);
  line-height: 1.5;
}
.checks li.err .ct span {
  color: var(--err);
}
button.sm {
  flex: none;
  height: 28px;
  padding: 0 10px;
  font-size: 12.5px;
  gap: 5px;
}
.kv {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 14px 20px;
  margin: 0 0 28px;
}
.kv .wide {
  grid-column: 1 / -1;
}
.kv dt {
  font-size: 12px;
  color: var(--muted);
  margin-bottom: 3px;
}
.kv dd {
  margin: 0;
  font-size: 13px;
  overflow-wrap: anywhere;
}
.copyable {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  cursor: pointer;
}
.copyable svg {
  color: var(--muted);
}
.copyable:hover svg {
  color: var(--accent);
}
.danger {
  display: flex;
  align-items: center;
  gap: 12px;
  padding-top: 16px;
  border-top: 1px solid var(--border);
}
.danger > div {
  flex: 1;
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: 13px;
}
.danger span {
  font-size: 12px;
  color: var(--muted);
}
.danger-btn {
  color: var(--err);
  gap: 6px;
}
.spin {
  animation: spin 0.9s linear infinite;
}
@keyframes spin {
  to {
    transform: rotate(360deg);
  }
}
</style>
