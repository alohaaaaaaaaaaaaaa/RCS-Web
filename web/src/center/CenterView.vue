<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { Building2, CircleCheck, RefreshCw } from '@lucide/vue'
import { bff } from '../shared/bff'
import { useI18n } from '../i18n'
import { clearTokens } from '../shared/auth'

interface SiteRow {
  id: string
  code: string
  name: string
  status: string
  online: boolean
  last_seen_at: string | null
}
interface AlarmRow {
  id: string
  site_code: string
  severity: string
  code: string
  title: string
  status: string
  created_at: string
}

const { t, locale } = useI18n()

const sites = ref<SiteRow[]>([])
const online = ref(0)
const total = ref(0)
const alarms = ref<AlarmRow[]>([])
const msg = ref('')
const busy = ref(false)
const now = ref(Date.now())
let timer: number | null = null

async function refresh(silent = false) {
  if (!silent) busy.value = true
  try {
    const r = await bff.centerOverview()
    sites.value = r.sites
    online.value = r.online
    total.value = r.total
    try {
      alarms.value = await bff.centerAlarms('open')
    } catch {
      alarms.value = []
    }
    now.value = Date.now()
    msg.value = ''
  } catch (e) {
    const text = String(e)
    if (text.includes('401') || text.includes('登录已过期') || text.includes('缺少认证')) {
      clearTokens()
    } else {
      msg.value = t('center.loadFail', { err: String(e) })
    }
  } finally {
    if (!silent) busy.value = false
  }
}

function fmtTime(iso: string | null): string {
  if (!iso) return t('center.neverReported')
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  return d.toLocaleString(locale.value === 'zh' ? 'zh-CN' : 'en-US', { hour12: false })
}

function relTime(iso: string | null): string {
  if (!iso) return t('center.neverReported')
  const then = new Date(iso).getTime()
  if (Number.isNaN(then)) return iso
  const minutes = Math.max(0, Math.floor((now.value - then) / 60_000))
  if (minutes < 1) return t('center.justNow')
  if (minutes < 60) return t('center.minutesAgo', { n: minutes })
  const hours = Math.floor(minutes / 60)
  if (hours < 24) return t('center.hoursAgo', { n: hours })
  return fmtTime(iso)
}

const offline = computed(() => total.value - online.value)

const sortedSites = computed(() =>
  [...sites.value].sort((a, b) => {
    if (a.online !== b.online) return a.online ? 1 : -1
    return a.name.localeCompare(b.name, 'zh-CN')
  }),
)

const alarmCountBySite = computed(() => {
  const out: Record<string, number> = {}
  for (const a of alarms.value) out[a.site_code] = (out[a.site_code] ?? 0) + 1
  return out
})

const SEVERITY_RANK: Record<string, number> = { critical: 0, warning: 1, info: 2 }
const sortedAlarms = computed(() =>
  [...alarms.value].sort((a, b) => {
    const rank = (SEVERITY_RANK[a.severity] ?? 9) - (SEVERITY_RANK[b.severity] ?? 9)
    return rank || new Date(b.created_at).getTime() - new Date(a.created_at).getTime()
  }),
)

function severityLabel(value: string): string {
  const key = `center.severity.${value}`
  return t(key) !== key ? t(key) : value
}
function alarmStatusLabel(value: string): string {
  const key = value === 'open' ? 'center.alarmOpen' : value === 'acked' ? 'center.alarmAcked' : 'center.alarmResolved'
  return t(key)
}

onMounted(() => {
  void refresh()
  timer = window.setInterval(() => {
    now.value = Date.now()
    void refresh(true)
  }, 15_000)
})
onBeforeUnmount(() => {
  if (timer !== null) window.clearInterval(timer)
})
</script>

<template>
  <div class="center">
    <header class="page-head">
      <span class="page-title">{{ t('center.title') }}</span>
      <span class="page-sub">{{ t('center.subtitle') }}</span>
      <span class="auto"><span class="dot ok live" />{{ t('center.auto') }}</span>
      <span v-if="msg" class="head-msg">{{ msg }}</span>
      <span class="spacer" />
      <button class="icon-btn" :disabled="busy" :aria-label="t('common.refresh')" :title="t('common.refresh')" @click="refresh()">
        <RefreshCw :size="15" :stroke-width="1.75" />
      </button>
    </header>

    <main class="page-body">
      <div class="stat-strip">
        <div class="stat">
          <span class="stat-label">{{ t('center.total') }}</span>
          <span class="stat-value">{{ total }}</span>
        </div>
        <div class="stat">
          <span class="stat-label"><span class="dot ok" />{{ t('center.online') }}</span>
          <span class="stat-value">{{ online }}</span>
        </div>
        <div class="stat" :class="{ errbg: offline > 0 }">
          <span class="stat-label"><span class="dot err" />{{ t('center.offline') }}</span>
          <span class="stat-value">{{ offline }}</span>
        </div>
        <div class="stat" :class="{ warnbg: alarms.length > 0 }">
          <span class="stat-label">{{ t('center.openAlarms') }}</span>
          <span class="stat-value">{{ alarms.length }}</span>
        </div>
      </div>

      <section class="card">
        <div class="card-head">
          {{ t('center.sites') }}
          <span class="count">{{ sites.length }}</span>
        </div>
        <div v-for="s in sortedSites" :key="s.id" class="site-row">
          <span class="site-mark" :class="{ online: s.online }"><span class="dot" :class="s.online ? 'ok live' : 'err'" /></span>
          <div class="site-main">
            <strong>{{ s.name }}</strong>
            <span>{{ s.code }} · {{ relTime(s.last_seen_at) }}</span>
          </div>
          <span v-if="alarmCountBySite[s.code]" class="alarm-count">{{ t('center.alarmCount', { n: alarmCountBySite[s.code] }) }}</span>
          <span class="tag" :class="s.online ? 'ok' : 'err'">{{ s.online ? t('center.online') : t('center.offline') }}</span>
        </div>
        <div v-if="!sites.length" class="empty">
          <span class="empty-icon"><Building2 :size="20" :stroke-width="1.5" /></span>
          <span class="empty-title">{{ t('center.empty') }}</span>
          <span>{{ t('center.siteAgentHint') }}</span>
        </div>
      </section>

      <section v-if="sortedAlarms.length" class="card">
        <div class="card-head">{{ t('center.alarms') }}<span class="count">{{ sortedAlarms.length }}</span></div>
        <div v-for="a in sortedAlarms" :key="a.id" class="alarm-row">
          <span class="severity" :class="a.severity">{{ severityLabel(a.severity) }}</span>
          <div class="alarm-main">
            <strong>{{ a.title }}</strong>
            <span>{{ a.site_code }} · {{ relTime(a.created_at) }}</span>
          </div>
          <span class="tag" :class="a.status === 'open' ? 'warn' : 'ok'">{{ alarmStatusLabel(a.status) }}</span>
        </div>
      </section>

      <section v-else class="card empty all-clear">
        <span class="empty-icon ok"><CircleCheck :size="22" :stroke-width="1.75" /></span>
        <span class="empty-title">{{ t('center.allNormal') }}</span>
        <span>{{ t('center.noOpenAlarms') }}</span>
      </section>
    </main>
  </div>
</template>

<style scoped>
.center {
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
.card {
  overflow: hidden;
}
.card-head {
  display: flex;
  align-items: center;
  gap: 8px;
}
.count {
  font-family: var(--font-mono);
  font-size: 12px;
  font-weight: 400;
  color: var(--muted);
}
.site-row,
.alarm-row {
  display: flex;
  align-items: center;
  gap: 12px;
  min-height: 64px;
  padding: 12px 20px;
  border-top: 1px solid var(--border);
}
.site-mark {
  width: 30px;
  height: 30px;
  flex: none;
  display: grid;
  place-items: center;
  border-radius: 9px;
  background: var(--err-soft);
}
.site-mark.online {
  background: var(--panel-2);
}
.site-main,
.alarm-main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
}
.site-main strong,
.alarm-main strong {
  font-size: 14px;
  font-weight: 500;
  color: var(--text);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.site-main span,
.alarm-main span {
  font-size: 12.5px;
  color: var(--muted);
}
.alarm-count {
  font-size: 12.5px;
  color: var(--warn);
  white-space: nowrap;
}
.alarm-row {
  align-items: flex-start;
}
.severity {
  min-width: 42px;
  margin-top: 2px;
  padding: 3px 7px;
  border-radius: 6px;
  text-align: center;
  font-size: 11.5px;
  font-weight: 500;
  background: var(--panel-2);
  color: var(--muted);
}
.severity.critical {
  background: var(--err-soft);
  color: var(--err);
}
.severity.warning {
  background: var(--warn-soft);
  color: var(--warn);
}
.all-clear {
  padding: 48px 24px;
}
.empty-icon.ok {
  color: var(--ok);
  background: var(--ok-soft);
  border-color: transparent;
}
.stat.errbg .stat-value {
  color: var(--err);
}
.stat.warnbg .stat-value {
  color: var(--warn);
}
</style>
