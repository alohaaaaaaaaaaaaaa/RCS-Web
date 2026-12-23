<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { CircleCheck, Clock, MapPin, RefreshCw, Truck } from '@lucide/vue'
import { api } from '../monitor/api'
import type { OrderState, VehicleState } from '../monitor/api'
import { bff, type LedgerRow } from '../shared/bff'
import { friendlyError } from '../shared/errors'
import { ACTIVE_ORDER_STATES, applyLedgerState, formatDuration, orderInsight, withdrawalNotice } from '../shared/orderInsights'
import { useI18n } from '../i18n'

defineProps<{ embedded?: boolean }>()
const { t } = useI18n()

const orders = ref<OrderState[]>([])
const vehicles = ref<VehicleState[]>([])
const pending = ref<LedgerRow[]>([])
const ready = ref(false)
const now = ref(Date.now())
const busy = ref(false)
const msg = ref('')
const withdrawalMsg = ref('')
const lifetime = new AbortController()
const pendingWithdraw = ref<string | null>(null)
let refreshTimer: number | null = null

const rows = computed(() =>
  orders.value
    .map((order) => ({ order, insight: orderInsight(order, vehicles.value, now.value) }))
    .filter((row) => row.insight.category === 'abnormal')
    .sort((a, b) => {
      if (a.insight.stalled !== b.insight.stalled) return a.insight.stalled ? -1 : 1
      return b.insight.ageSeconds - a.insight.ageSeconds
    }),
)

const stalledCount = computed(() => rows.value.filter((row) => row.insight.stalled).length)
const failedCount = computed(
  () => rows.value.filter((row) => ['FAILED', 'UNROUTABLE'].includes(row.order.state)).length,
)

function stateLabel(state: string): string {
  if (state === 'WITHDRAWING') return t('order.state.WITHDRAWING')
  const key = `exceptions.state.${state}`
  return t(key) !== key ? t(key) : state
}

function badge(row: { order: OrderState; insight: { stalled: boolean } }): string {
  if (row.insight.stalled) return t('exceptions.stalled')
  if (row.order.state === 'FAILED') return t('exceptions.failed')
  if (row.order.state === 'UNROUTABLE') return t('exceptions.unroutable')
  return t('exceptions.abnormal')
}

async function refresh() {
  if (busy.value || lifetime.signal.aborted) return
  busy.value = true
  try {
    const [os, vs, ledger] = await Promise.all([
      api.orders(lifetime.signal),
      api.vehicles(lifetime.signal),
      bff.orders(lifetime.signal),
    ])
    // 同一份账本请求包含内核订单快照，不能把未结但已从内核消失的订单算成正常。
    pending.value = ledger.ledger_open.filter((o) => !(o.name in ledger.kernel_orders))
    ready.value = true
    const previous = new Map(orders.value.map((o) => [o.name, o]))
    orders.value = os.map((o) => applyLedgerState(o, ledger.ledger_states, previous.get(o.name)))
    vehicles.value = vs
    now.value = Date.now()
    msg.value = ''
  } catch (e) {
    ready.value = false
    msg.value = t('exceptions.refreshFail', { err: friendlyError(e) })
  } finally {
    busy.value = false
  }
}

async function confirmWithdraw() {
  const name = pendingWithdraw.value
  if (!name) return
  busy.value = true
  try {
    const result = await bff.withdrawOrder(name)
    pendingWithdraw.value = null
    withdrawalMsg.value = withdrawalNotice(name, result)
    busy.value = false
    await refresh()
  } catch (e) {
    withdrawalMsg.value = t('orders.withdrawFailed', { err: friendlyError(e) })
  } finally {
    busy.value = false
  }
}

onMounted(() => {
  void refresh()
  refreshTimer = window.setInterval(() => {
    now.value = Date.now()
    void refresh()
  }, 5000)
})

onBeforeUnmount(() => {
  lifetime.abort()
  if (refreshTimer !== null) window.clearInterval(refreshTimer)
})

defineExpose({ refresh })
</script>

<template>
  <div class="exceptions">
    <header v-if="!embedded" class="page-head">
      <span class="page-title">{{ t('exceptions.title') }}</span>
      <span class="page-sub">{{ t('exceptions.subtitle') }}</span>
      <span class="auto"><span class="dot ok live" />{{ t('exceptions.auto') }}</span>
      <span v-if="msg" class="head-msg">{{ msg }}</span>
      <span class="spacer" />
      <button class="icon-btn" :disabled="busy" :aria-label="t('exceptions.refresh')" :title="t('exceptions.refresh')" @click="refresh">
        <RefreshCw :size="15" :stroke-width="1.75" />
      </button>
    </header>

    <main class="page-body">
      <p v-if="withdrawalMsg" role="status">{{ withdrawalMsg }}</p>
      <p v-if="embedded && msg" class="head-msg" role="alert">{{ msg }}</p>
      <div class="stat-strip">
        <div class="stat" :class="{ warnbg: stalledCount > 0 }">
          <span class="stat-label"><span class="dot warn" />{{ t('exceptions.stalled') }}</span>
          <span class="stat-value">{{ stalledCount }}</span>
        </div>
        <div class="stat" :class="{ errbg: failedCount > 0 }">
          <span class="stat-label"><span class="dot err" />{{ t('exceptions.failed') }}</span>
          <span class="stat-value">{{ failedCount }}</span>
        </div>
        <div class="stat">
          <span class="stat-label">{{ t('exceptions.total') }}</span>
          <span class="stat-value">{{ ready ? rows.length + pending.length : '—' }}</span>
        </div>
      </div>

      <div v-if="ready && !rows.length && !pending.length" class="card empty all-clear">
        <span class="empty-icon ok"><CircleCheck :size="22" :stroke-width="1.75" /></span>
        <span class="empty-title">{{ t('exceptions.empty') }}</span>
        <span>{{ t('exceptions.emptyHint') }}</span>
      </div>

      <div v-else class="list">
        <article v-for="order in pending" :key="'pending:' + order.name" class="card xcard">
          <div class="xcard-head">
            <span class="xname">{{ order.name }}</span>
            <span class="tag warn">{{ t(order.state === 'WITHDRAWING' ? 'order.state.WITHDRAWING' : order.state === 'RECONCILING' ? 'orders.reconciling' : 'orders.lostState') }}</span>
          </div>
          <p class="reason">{{ t(order.state === 'WITHDRAWING' ? 'orders.withdrawHint' : 'orders.lostHint') }}</p>
          <a href="/orders">{{ t('orders.title') }}</a>
        </article>
        <article v-for="row in rows" :key="row.order.name" class="card xcard" :class="{ stall: row.insight.stalled }">
          <div class="xcard-head">
            <span class="xname">{{ row.order.name }}</span>
            <span class="tag" :class="row.insight.stalled ? 'warn' : 'err'">{{ badge(row) }}</span>
            <span class="spacer" />
            <span class="age"><Clock :size="13" :stroke-width="1.75" />{{ formatDuration(row.insight.ageSeconds) }}</span>
          </div>

          <p class="reason">{{ row.insight.reason || '—' }}</p>

          <div class="meta">
            <span><MapPin :size="13" :stroke-width="1.75" />{{ row.insight.destination || '—' }}</span>
            <span><Truck :size="13" :stroke-width="1.75" />{{ row.order.processingVehicle || t('exceptions.noVehicle') }}</span>
            <span class="state-text">{{ stateLabel(row.order.state) }}</span>
          </div>

          <div class="actions">
            <template v-if="ACTIVE_ORDER_STATES.includes(row.order.state)">
              <template v-if="pendingWithdraw === row.order.name">
                <span class="confirm-tip">{{ t('exceptions.confirmTip') }}</span>
                <button class="ghost" :disabled="busy" @click="pendingWithdraw = null">{{ t('exceptions.cancel') }}</button>
                <button class="danger" :disabled="busy" @click="confirmWithdraw">{{ t('exceptions.confirm') }}</button>
              </template>
              <button v-else :disabled="busy" @click="pendingWithdraw = row.order.name">{{ t('exceptions.withdraw') }}</button>
            </template>
            <span v-else-if="row.order.state !== 'WITHDRAWING'" class="manual">{{ t('exceptions.manualOnly') }}</span>
          </div>
        </article>
      </div>
    </main>
  </div>
</template>
<style scoped>
.exceptions {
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
.mono {
  font-family: var(--font-mono);
  font-size: 12.5px;
}
.muted {
  color: var(--muted);
}
.state-text {
  font-size: 12.5px;
  color: var(--muted);
}
.auto {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 12.5px;
  color: var(--muted);
}
.stat.warnbg {
  background: var(--warn-soft);
}
.stat.warnbg .stat-value {
  color: var(--warn);
}
.stat.errbg {
  background: var(--err-soft);
}
.stat.errbg .stat-value {
  color: var(--err);
}
.all-clear {
  padding: 56px 24px;
}
.empty-icon.ok {
  color: var(--ok);
  background: var(--ok-soft);
  border-color: transparent;
}
.list {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(380px, 1fr));
  gap: 12px;
}
.xcard {
  padding: 16px 20px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.xcard-head {
  display: flex;
  align-items: center;
  gap: 8px;
}
.xname {
  font-family: var(--font-mono);
  font-size: 13px;
  font-weight: 500;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.age {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 12px;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}
.reason {
  margin: 0;
  font-size: 14px;
  font-weight: 500;
  line-height: 1.5;
}
.meta {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 16px;
  font-size: 12.5px;
  color: var(--text-2);
}
.meta span {
  display: inline-flex;
  align-items: center;
  gap: 5px;
}
.meta svg {
  color: var(--muted);
}
.actions {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
  padding-top: 12px;
  margin-top: 2px;
  border-top: 1px solid var(--border);
}
.confirm-tip {
  margin-right: auto;
  font-size: 13px;
  color: var(--err);
  font-weight: 500;
}
.manual {
  font-size: 12.5px;
  color: var(--muted);
}
</style>
