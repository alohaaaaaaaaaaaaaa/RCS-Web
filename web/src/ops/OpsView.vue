<script setup lang="ts">
import AlarmsView from '../alarms/AlarmsView.vue'
import ExceptionsView from '../exceptions/ExceptionsView.vue'
import { ChevronDown, RefreshCw } from '@lucide/vue'
import { NDropdown, type DropdownOption } from 'naive-ui'
import { computed, ref } from 'vue'
import { useI18n } from '../i18n'

type OpsSection = 'exceptions' | 'alarms'
const props = defineProps<{ section: OpsSection }>()
const emit = defineEmits<{ (e: 'navigate', section: OpsSection): void }>()
const { t } = useI18n()

const exceptionsRef = ref<{ refresh: () => Promise<void> | void } | null>(null)
const alarmsRef = ref<{ refresh: (silent?: boolean) => Promise<void> | void } | null>(null)
const alarmFilter = ref<'open' | 'acked' | ''>('')

const filterOptions = computed<DropdownOption[]>(() => [
  { label: t('ops.all'), key: '' },
  { label: t('ops.open'), key: 'open' },
  { label: t('ops.acked'), key: 'acked' },
])

const filterLabel = computed(
  () => ({ open: t('ops.open'), acked: t('ops.acked'), '': t('ops.all') })[alarmFilter.value] ?? t('ops.all'),
)

function selectFilter(key: string | number) {
  alarmFilter.value = String(key) as 'open' | 'acked' | ''
}

function refreshActive() {
  if (props.section === 'exceptions') void exceptionsRef.value?.refresh()
  else void alarmsRef.value?.refresh()
}
</script>

<template>
  <div class="ops">
    <header class="page-head ops-head">
      <span class="page-title">{{ t('nav.ops') }}</span>
      <span class="auto"><span class="dot ok live" />{{ section === 'exceptions' ? t('ops.auto5') : t('ops.auto10') }}</span>
      <span class="spacer" />
      <div class="segmented" role="tablist">
        <button
          role="tab"
          :aria-selected="section === 'exceptions'"
          :class="{ active: section === 'exceptions' }"
          @click="emit('navigate', 'exceptions')"
        >
          {{ t('nav.exceptions') }}
        </button>
        <button
          role="tab"
          :aria-selected="section === 'alarms'"
          :class="{ active: section === 'alarms' }"
          @click="emit('navigate', 'alarms')"
        >
          {{ t('nav.alarms') }}
        </button>
      </div>
      <NDropdown
        v-if="section === 'alarms'"
        trigger="click"
        placement="bottom-end"
        :options="filterOptions"
        @select="selectFilter"
      >
        <button class="filter-btn" :aria-label="t('ops.filterEvents')">
          {{ filterLabel }}<ChevronDown :size="13" :stroke-width="2" />
        </button>
      </NDropdown>
      <button class="icon-btn" :aria-label="t('common.refresh')" :title="t('common.refresh')" @click="refreshActive">
        <RefreshCw :size="15" :stroke-width="1.75" />
      </button>
    </header>
    <div class="ops-content">
      <ExceptionsView v-if="section === 'exceptions'" ref="exceptionsRef" embedded />
      <AlarmsView v-else-if="section === 'alarms'" ref="alarmsRef" v-model:filter="alarmFilter" embedded />
    </div>
  </div>
</template>

<style scoped>
.ops {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  background: var(--bg);
}
.ops-head {
  flex: none;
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
.filter-btn {
  height: 30px;
  padding: 0 10px;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--panel);
  color: var(--text-2);
  box-shadow: none;
  font-size: 12.5px;
  font-weight: 500;
}
.filter-btn:hover:not(:disabled) {
  color: var(--text);
  background: var(--panel-2);
}
.filter-btn svg {
  color: var(--muted);
}
.ops-content {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
}
.ops-content > :deep(*) {
  flex: 1;
  min-height: 0;
}
</style>
