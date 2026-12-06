<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { BellOff, Info, OctagonAlert, RefreshCw, TriangleAlert } from '@lucide/vue'
import { bff } from '../shared/bff'
import { useI18n } from '../i18n'
import { getToken } from '../shared/auth'

interface AlarmRow {
  id: string
  severity: string
  source: string
  code: string
  title: string
  detail: Record<string, unknown>
  status: string
  created_at: string
  resolved_at: string | null
}

interface AlarmGroup {
  key: string
  rows: AlarmRow[]
  latest: AlarmRow
  severity: string
  status: 'open' | 'acked' | 'resolved'
  sources: string[]
  openIds: string[]
  order: string
  count: number
}

defineProps<{ embedded?: boolean }>()
const { t } = useI18n()

const rows = ref<AlarmRow[]>([])
type AlarmFilter = 'open' | 'acked' | ''
const filter = defineModel<AlarmFilter>('filter', { default: '' })
const msg = ref('')
const busy = ref(false)
let timer: number | null = null

function sourceLabel(source: string): string {
  const key = `alarms.source.${source}`
  return t(key) !== key ? t(key) : source
}

function statusLabel(status: string): string {
  const key = `alarms.state.${status}`
  return t(key) !== key ? t(key) : status
}

function alarmTitle(alarm: AlarmRow): string {
  if (alarm.code === 'order.stalled') {
    const order = String(alarm.detail?.order ?? alarm.detail?.dedup_key ?? '')
    return `${t('alarms.orderStalled')}${order ? `: ${order}` : ''}`
  }
  return alarm.title
}

function statusTone(status: string): string {
  if (status === 'open') return 'err'
  if (status === 'acked') return 'warn'
  return 'ok'
}

function groupKey(a: AlarmRow): string {
  const order = String(a.detail?.order ?? a.detail?.dedup_key ?? '')
  return order ? `${a.code}:${order}` : `${a.code}:${a.id}`
}

function groupAlarms(list: AlarmRow[]): AlarmGroup[] {
  const byKey = new Map<string, AlarmRow[]>()
  for (const alarm of list) {
    const key = groupKey(alarm)
    const bucket = byKey.get(key)
    if (bucket) bucket.push(alarm)
    else byKey.set(key, [alarm])
  }
  return [...byKey.entries()]
    .map(([key, bucket]) => {
      const sorted = [...bucket].sort((a, b) => b.created_at.localeCompare(a.created_at))
      const latest = sorted[0]
      const statuses = new Set(bucket.map((a) => a.status))
      const status: AlarmGroup['status'] = statuses.has('open')
        ? 'open'
        : statuses.has('acked')
          ? 'acked'
          : 'resolved'
      const severity = bucket.some((a) => a.severity === 'critical')
        ? 'critical'
        : bucket.some((a) => a.severity === 'warning')
          ? 'warning'
          : 'info'
      return {
        key,
        rows: sorted,
        latest,
        severity,
        status,
        sources: [...new Set(bucket.map((a) => sourceLabel(a.source)))],
        openIds: bucket.filter((a) => a.status === 'open').map((a) => a.id),
        order: String(latest.detail?.order ?? latest.detail?.dedup_key ?? ''),
        count: bucket.length,
      }
    })
    .sort((a, b) => b.latest.created_at.localeCompare(a.latest.created_at))
}

const groups = computed(() => groupAlarms(rows.value))

async function refresh(silent = false) {
  if (!silent) busy.value = true
  try {
    const fetched = await bff.alarms(filter.value || undefined)
    // 订单滞留是「待处理」里的行动项；事件记录只保留它恢复后的历史，
    // 避免同一张订单在两个页面同时催用户。
    rows.value = fetched.filter(
      (alarm) => alarm.code !== 'order.stalled' || alarm.status === 'resolved',
    )
    msg.value = ''
  } catch (e) {
    msg.value = t('msg.loadFailPerm', { err: String(e), perm: 'alarm:read' })
  } finally {
    if (!silent) busy.value = false
  }
}

defineExpose({ refresh })

async function ack(group: AlarmGroup) {
  if (!group.openIds.length) return
  busy.value = true
  try {
    for (const id of group.openIds) await bff.ackAlarm(id)
    await refresh()
  } catch (e) {
    msg.value = t('msg.ackFail', { err: String(e) })
  } finally {
    busy.value = false
  }
}

function switchFilter(f: AlarmFilter) {
  filter.value = f
}

watch(filter, () => void refresh())

function fmtTime(v: string | null | undefined): string {
  if (!v) return '—'
  const d = new Date(v)
  if (Number.isNaN(d.getTime())) return String(v)
  return d.toLocaleString('zh-CN', { hour12: false })
}

onMounted(() => {
  if (!getToken()) {
    msg.value = t('msg.needLogin')
    return
  }
  void refresh()
  timer = window.setInterval(() => void refresh(true), 10_000)
})

onBeforeUnmount(() => {
  if (timer !== null) window.clearInterval(timer)
})
</script>

<template>
  <div class="alarms">
    <header v-if="!embedded" class="page-head">
      <span class="page-title">{{ t('alarms.title') }}</span>
      <span class="page-sub">{{ t('alarms.subtitle') }}</span>
      <span class="auto"><span class="dot ok live" />{{ t('ops.auto10') }}</span>
      <span v-if="msg" class="head-msg">{{ msg }}</span>
      <span class="spacer" />
      <div class="segmented" role="tablist">
        <button :class="{ active: filter === 'open' }" @click="switchFilter('open')">{{ t('alarms.open') }}</button>
        <button :class="{ active: filter === 'acked' }" @click="switchFilter('acked')">{{ t('alarms.acked') }}</button>
        <button :class="{ active: filter === '' }" @click="switchFilter('')">{{ t('alarms.all') }}</button>
      </div>
      <button class="icon-btn" :disabled="busy" :aria-label="t('common.refresh')" :title="t('common.refresh')" @click="refresh()">
        <RefreshCw :size="15" :stroke-width="1.75" />
      </button>
    </header>

    <main class="page-body">
      <section class="card">
        <div v-for="g in groups" :key="g.key" class="alarm" :class="g.severity">
          <span class="alarm-icon">
            <OctagonAlert v-if="g.severity === 'critical'" :size="17" :stroke-width="1.75" />
            <TriangleAlert v-else-if="g.severity === 'warning'" :size="17" :stroke-width="1.75" />
            <Info v-else :size="17" :stroke-width="1.75" />
          </span>
          <div class="alarm-main">
            <div class="alarm-title-row">
              <span class="alarm-title" :title="g.latest.code">{{ alarmTitle(g.latest) }}</span>
              <span class="tag" :class="statusTone(g.status)">{{ statusLabel(g.status) }}</span>
            </div>
            <div class="alarm-meta">
              <span>{{ g.sources.join('、') }}</span>
              <span v-if="g.order">{{ t('alarms.orderRef', { name: g.order }) }}</span>
              <span v-if="g.count > 1">{{ t('alarms.records', { n: g.count }) }}</span>
            </div>
          </div>
          <span class="alarm-time mono">{{ fmtTime(g.latest.created_at) }}</span>
          <button v-if="g.status === 'open'" :disabled="busy" @click="ack(g)">{{ t('alarms.ack') }}</button>
          <span v-else class="ack-placeholder" />
        </div>
        <div v-if="!groups.length" class="empty">
          <span class="empty-icon"><BellOff :size="20" :stroke-width="1.5" /></span>
          <span class="empty-title">{{ t('alarms.empty') }}</span>
          <span>{{ t('alarms.emptyHint') }}</span>
        </div>
      </section>
    </main>
  </div>
</template>

<style scoped>
.alarms {
  display: flex;
  flex-direction: column;
  height: 100%;
}
.spacer {
  flex: 1;
}
.auto {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 12.5px;
  color: var(--muted);
}
.head-msg {
  font-size: 13px;
  color: var(--warn);
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.mono {
  font-family: var(--font-mono);
  font-size: 12.5px;
}
.card {
  overflow: hidden;
}
.alarm {
  display: flex;
  align-items: center;
  gap: 14px;
  padding: 14px 20px;
  border-bottom: 1px solid var(--border);
}
.alarm:last-of-type {
  border-bottom: none;
}
.alarm-icon {
  width: 34px;
  height: 34px;
  flex: none;
  display: grid;
  place-items: center;
  border-radius: 9px;
  background: var(--panel-2);
  color: var(--muted);
}
.alarm.critical .alarm-icon {
  background: var(--err-soft);
  color: var(--err);
}
.alarm.warning .alarm-icon {
  background: var(--warn-soft);
  color: var(--warn);
}
.alarm-main {
  flex: 1;
  min-width: 0;
}
.alarm-title-row {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.alarm-title {
  font-size: 14px;
  font-weight: 500;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.alarm-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 14px;
  margin-top: 3px;
  font-size: 12.5px;
  color: var(--muted);
}
.alarm-meta .mono {
  font-size: 12px;
}
.alarm-time {
  flex: none;
  color: var(--muted);
  font-size: 12px;
}
.ack-placeholder {
  width: 0;
}
</style>
