<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { FileClock, RefreshCw, Search } from '@lucide/vue'
import { NTooltip } from 'naive-ui'
import { bff } from '../shared/bff'
import { useI18n } from '../i18n'
import { getToken } from '../shared/auth'

interface AuditRow {
  id: number
  action: string
  target_type: string
  target_id: string
  actor: string | null
  actor_name: string | null
  reason: string
  ok: boolean
  created_at: string
}

const { t } = useI18n()

const rows = ref<AuditRow[]>([])
const filter = ref('')
const msg = ref('')
const busy = ref(false)

async function refresh() {
  busy.value = true
  try {
    rows.value = await bff.audit(100)
    msg.value = rows.value.length ? '' : t('audit.empty')
  } catch (e) {
    msg.value = t('msg.loadFailPerm', { err: String(e), perm: 'audit:read' })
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
})
function fmtTime(v: string | null | undefined): string {
  if (!v) return '—'
  const d = new Date(v)
  if (Number.isNaN(d.getTime())) return String(v)
  return d.toLocaleString('zh-CN', { hour12: false })
}

</script>

<template>
  <div class="audit">
    <header class="page-head">
      <span class="page-title">{{ t('audit.title') }}</span>
      <span v-if="msg" class="head-msg">{{ msg }}</span>
      <span class="spacer" />
      <div class="search">
        <Search :size="15" :stroke-width="1.75" />
        <input v-model="filter" :placeholder="t('audit.filter')" :aria-label="t('audit.filter')" />
      </div>
      <button class="icon-btn" :disabled="busy" :aria-label="t('common.refresh')" :title="t('common.refresh')" @click="refresh">
        <RefreshCw :size="15" :stroke-width="1.75" />
      </button>
    </header>
    <main class="page-body">
      <section class="card">
        <table>
          <colgroup>
            <col style="width: 176px" />
            <col style="width: 200px" />
            <col style="width: 260px" />
            <col style="width: 110px" />
            <col />
            <col style="width: 96px" />
          </colgroup>
          <thead>
            <tr>
              <th>{{ t('common.time') }}</th>
              <th>{{ t('common.action') }}</th>
              <th>{{ t('common.target') }}</th>
              <th>{{ t('common.operator') }}</th>
              <th>{{ t('common.reason') }}</th>
              <th>{{ t('common.result') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="r in rows.filter((x) => !filter || x.action.includes(filter))" :key="r.id">
              <td class="mono muted nowrap">{{ fmtTime(r.created_at) }}</td>
              <td class="nowrap"><span class="action">{{ r.action }}</span></td>
              <td class="mono">
                <NTooltip placement="top-start" :style="{ maxWidth: '520px', whiteSpace: 'pre-wrap' }">
                  <template #trigger>
                    <span class="ellipsis">
                      <span class="muted">{{ r.target_type }}:</span>{{ r.target_id }}
                    </span>
                  </template>
                  {{ r.target_type }}:{{ r.target_id }}
                </NTooltip>
              </td>
              <td>
                <span class="ellipsis" :class="{ mono: !r.actor_name && r.actor }" :title="r.actor_name || r.actor || t('common.system')">
                  {{ r.actor_name || (r.actor ? r.actor.slice(0, 8) + '…' : t('common.system')) }}
                </span>
              </td>
              <td>
                <NTooltip v-if="r.reason" placement="top-start" :style="{ maxWidth: '520px', whiteSpace: 'pre-wrap' }">
                  <template #trigger>
                    <span class="ellipsis">{{ r.reason }}</span>
                  </template>
                  {{ r.reason }}
                </NTooltip>
                <span v-else class="muted">—</span>
              </td>
              <td>
                <span class="result" :class="r.ok ? 'ok' : 'err'">
                  <span class="dot" :class="r.ok ? 'ok' : 'err'" />
                  {{ r.ok ? t('common.ok') : t('common.fail') }}
                </span>
              </td>
            </tr>
            <tr v-if="!rows.length" class="empty-row">
              <td colspan="6">
                <div class="empty">
                  <span class="empty-icon"><FileClock :size="20" :stroke-width="1.5" /></span>
                  <span class="empty-title">{{ t('audit.empty') }}</span>
                  <span>{{ t('audit.emptyHint') }}</span>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </section>
    </main>
  </div>
</template>
<style scoped>
.audit {
  display: flex;
  flex-direction: column;
  height: 100%;
}
.spacer {
  flex: 1;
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
.mono {
  font-family: var(--font-mono);
  font-size: 12.5px;
}
.muted {
  color: var(--muted);
}
.count {
  font-family: var(--font-mono);
  font-size: 12px;
  font-weight: 400;
  color: var(--muted);
}
.empty-row td {
  padding: 0;
}
table {
  table-layout: fixed;
}
.nowrap {
  white-space: nowrap;
}
.ellipsis {
  display: block;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.action {
  font-weight: 500;
  font-family: var(--font-mono);
  font-size: 12.5px;
}
.result {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
}
.result.err {
  color: var(--err);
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
  padding-left: 32px;
}
</style>
