<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { Check, Clock3, RefreshCw, ShieldCheck, UserRound, X } from '@lucide/vue'
import { useDialog } from 'naive-ui'
import { bff } from '../shared/bff'
import { friendlyError } from '../shared/errors'
import { useRefresh } from '../shared/useRefresh'
import { useI18n } from '../i18n'
import type { ApprovalRow } from '../shared/bff'
import { getToken } from '../shared/auth'

const { t, locale } = useI18n()
const dialog = useDialog()

const rows = ref<ApprovalRow[]>([])
const msg = ref('')
const busy = ref(false)
const now = ref(Date.now())
let timer: number | null = null

const refresh = useRefresh(
  (signal) => bff.approvals('pending', signal),
  (items) => {
    rows.value = items
    now.value = Date.now()
    msg.value = ''
  },
  (error) => { msg.value = t('approvals.loadFail', { err: friendlyError(error) }) },
  busy,
)

function fmt(value: string): string {
  if (!value) return '—'
  const d = new Date(value)
  if (Number.isNaN(d.getTime())) return value
  return d.toLocaleString(locale.value === 'zh' ? 'zh-CN' : 'en-US', { hour12: false })
}

function remaining(row: ApprovalRow): string {
  if (row.expired) return t('approvals.expired')
  const ms = new Date(row.expires_at).getTime() - now.value
  if (ms <= 0) return t('approvals.expired')
  const minutes = Math.ceil(ms / 60_000)
  return minutes <= 1 ? t('approvals.remainingShort') : t('approvals.remaining', { n: minutes })
}

function ago(value: string): string {
  const then = new Date(value).getTime()
  if (Number.isNaN(then)) return value
  const minutes = Math.max(0, Math.floor((now.value - then) / 60_000))
  if (minutes < 1) return t('approvals.justNow')
  if (minutes < 60) return t('approvals.minutesAgo', { n: minutes })
  const hours = Math.floor(minutes / 60)
  if (hours < 24) return t('approvals.hoursAgo', { n: hours })
  return fmt(value)
}

function urgent(row: ApprovalRow): boolean {
  if (row.expired) return true
  return new Date(row.expires_at).getTime() - now.value <= 5 * 60_000
}

function askDecision(row: ApprovalRow, approve: boolean) {
  dialog.warning({
    title: approve ? t('approvals.approveTitle') : t('approvals.rejectTitle'),
    content: approve
      ? t('approvals.approveContent', { target: row.target_label })
      : t('approvals.rejectContent', { target: row.target_label }),
    positiveText: approve ? t('approvals.approveAction') : t('approvals.rejectAction'),
    negativeText: t('common.cancel'),
    onPositiveClick: () => decide(row, approve),
  })
}

async function decide(row: ApprovalRow, approve: boolean) {
  busy.value = true
  try {
    const r = approve ? await bff.approve(row.id) : await bff.reject(row.id)
    await refresh()
    msg.value = approve ? t('approvals.approved', { job: r.job_id ?? t('approvals.created') }) : t('approvals.rejected')
  } catch (e) {
    msg.value = t('approvals.actionFail', { err: friendlyError(e) })
  } finally {
    busy.value = false
  }
}

onMounted(() => {
  if (!getToken()) {
    msg.value = t('msg.needLogin')
    return
  }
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
  <div class="approvals">
    <header class="page-head">
      <span class="page-title">{{ t('approvals.title') }}</span>
      <span class="page-sub">{{ t('approvals.subtitle') }}</span>
      <span class="auto"><span class="dot ok live" />{{ t('approvals.auto') }}</span>
      <span v-if="msg" class="head-msg">{{ msg }}</span>
      <span class="spacer" />
      <button class="icon-btn" :disabled="busy" :aria-label="t('common.refresh')" :title="t('common.refresh')" @click="refresh()">
        <RefreshCw :size="15" :stroke-width="1.75" />
      </button>
    </header>

    <main class="page-body">
      <div v-if="rows.length" class="approval-list">
        <article v-for="r in rows" :key="r.id" class="approval-card">
          <div class="card-top">
            <span class="approval-icon"><ShieldCheck :size="19" :stroke-width="1.75" /></span>
            <div class="card-heading">
              <h3>{{ r.target_name || r.target_label }}</h3>
              <p>{{ r.action_label }}<span v-if="r.target_revision"> · rev {{ r.target_revision }}</span></p>
            </div>
            <span class="tag" :class="r.expired ? 'err' : r.can_decide ? 'warn' : ''">
              {{ r.expired ? t('approvals.expired') : r.can_decide ? t('approvals.pendingTag') : t('approvals.waiting') }}
            </span>
          </div>

          <div class="card-meta">
            <span class="meta-owner"><UserRound :size="13" :stroke-width="1.75" />{{ r.requested_by_name }}</span>
            <span class="dot-sep" />
            <span :title="fmt(r.created_at)">{{ ago(r.created_at) }}</span>
            <span class="dot-sep" />
            <span :class="{ urgent: urgent(r) }"><Clock3 :size="13" :stroke-width="1.75" />{{ remaining(r) }}</span>
          </div>

          <p v-if="r.expired" class="hint err-hint">{{ t('approvals.expiredHint') }}</p>
          <p v-else-if="!r.can_decide" class="hint">{{ t('approvals.selfHint') }}</p>
          <p v-else class="hint">{{ t('approvals.approveHint') }}</p>

          <div v-if="r.can_decide && !r.expired" class="actions">
            <button class="danger" :disabled="busy" @click="askDecision(r, false)">
              <X :size="15" :stroke-width="1.75" />{{ t('approvals.reject') }}
            </button>
            <button class="primary" :disabled="busy" @click="askDecision(r, true)">
              <Check :size="15" :stroke-width="2" />{{ t('approvals.approveAndPublish') }}
            </button>
          </div>
        </article>
      </div>

      <section v-else class="card empty">
        <span class="empty-icon ok"><ShieldCheck :size="22" :stroke-width="1.75" /></span>
        <span class="empty-title">{{ t('approvals.emptyTitle') }}</span>
        <span>{{ t('approvals.emptyHint') }}</span>
      </section>
    </main>
  </div>
</template>

<style scoped>
.approvals {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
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
.approval-list {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.approval-card {
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 18px 20px;
}
.card-top {
  display: flex;
  align-items: center;
  gap: 12px;
}
.approval-icon {
  width: 38px;
  height: 38px;
  flex: none;
  display: grid;
  place-items: center;
  border-radius: 10px;
  background: var(--accent-soft);
  color: var(--accent);
}
.card-heading {
  flex: 1;
  min-width: 0;
}
.card-heading h3 {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
  color: var(--text);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.card-heading p {
  margin: 4px 0 0;
  font-size: 12.5px;
  color: var(--muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.card-meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 7px;
  margin-top: 16px;
  color: var(--muted);
  font-size: 12.5px;
}
.card-meta > span {
  display: inline-flex;
  align-items: center;
  gap: 5px;
}
.card-meta .meta-owner {
  color: var(--text-2);
  font-weight: 500;
}
.card-meta .urgent {
  color: var(--warn);
}
.dot-sep {
  width: 2px;
  height: 2px;
  border-radius: 50%;
  background: var(--muted);
  opacity: 0.7;
}
.hint {
  margin: 16px 0 0;
  font-size: 12.5px;
  color: var(--muted);
  line-height: 1.5;
}
.hint.err-hint {
  color: var(--err);
}
.actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 16px;
  padding-top: 14px;
  border-top: 1px solid var(--border);
}
.empty {
  padding: 56px 24px;
}
.empty-icon.ok {
  color: var(--ok);
  background: var(--ok-soft);
  border-color: transparent;
}
</style>
