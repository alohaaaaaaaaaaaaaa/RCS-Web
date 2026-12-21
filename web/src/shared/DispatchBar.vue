<script setup lang="ts">
// 派车栏：目的地（可搜索）· 到达后做什么 · 哪辆车 · 派车，始终都在。
// 点地图上的库位会填进目的地；选中车辆会填进车辆。没选目的地时「派车」不可用，不会误发。
import { computed, nextTick, ref, watch } from 'vue'
import { NPopover } from 'naive-ui'
import { ChevronDown, Search, Send, Truck, X } from '@lucide/vue'
import type { VehicleState } from '../monitor/api'
import {
  canDispatch,
  LOCATION_KIND_COLOR,
  locationKindLabel,
  locationKind,
  operationLabel,
  statusLabel,
  VEHICLE_STATUS,
  vehicleStatus,
  type LocationKind,
} from './vehicleStatus'
import { defaultOperation, operationsFor, type LocationTypeLike } from './plantModel'
import { useI18n } from '../i18n'

const props = defineProps<{
  locations: { name: string; typeName?: string }[]
  vehicles: VehicleState[]
  locationTypes?: LocationTypeLike[]
  busy?: boolean
  /** 估算的路线长度（毫米），有指定车辆时由页面算好传进来 */
  distance?: string | null
}>()
const dest = defineModel<string>('dest', { required: true })
const vehicle = defineModel<string>('vehicle', { required: true })
const operation = defineModel<string>('operation', { default: 'NOP' })
// preview：下拉里指着哪个库位就临时圈出哪个
// intent：鼠标移到或聚焦「派车」按钮，说明真的要派了，页面这时才画预览路线
const emit = defineEmits<{
  (e: 'place'): void
  (e: 'preview', name: string | null): void
  (e: 'intent', on: boolean): void
  (e: 'clear'): void
}>()

const { t } = useI18n()
const ORDER: LocationKind[] = ['transfer', 'work', 'charge', 'door', 'other']

const query = ref('')
const searching = ref(false)
const active = ref(0)
const input = ref<HTMLInputElement | null>(null)

const groups = computed(() => {
  const q = query.value.trim().toLowerCase()
  const map = new Map<LocationKind, { name: string; kind: LocationKind }[]>()
  for (const l of props.locations) {
    if (q && !l.name.toLowerCase().includes(q)) continue
    const kind = locationKind(l.typeName ?? '')
    if (!map.has(kind)) map.set(kind, [])
    map.get(kind)!.push({ name: l.name, kind })
  }
  return ORDER.filter((k) => map.has(k)).map((k) => ({ kind: k, items: map.get(k)! }))
})
const flat = computed(() => groups.value.flatMap((g) => g.items))
watch(query, () => {
  active.value = 0
  if (searching.value) emit('preview', flat.value[0]?.name ?? null)
})
watch(active, (i) => {
  if (searching.value) emit('preview', flat.value[i]?.name ?? null)
})
// 地图点击也能设置目标，不能让搜索词遮住刚刚选定的库位。
watch(dest, (name) => {
  if (name) closeSearch()
})

const placeholder = computed(() => vehicle.value ? t('dispatch.chooseVehicleDestination', { name: vehicle.value }) : t('dispatch.chooseDestination'))

function openSearch() {
  // 搜索文本不是确认过的库位。进入搜索就撤销原选择，取消搜索也不恢复旧目标。
  if (dest.value) clear()
  searching.value = true
  query.value = ''
  active.value = 0
  void nextTick(() => input.value?.focus())
}
function closeSearch() {
  searching.value = false
  query.value = ''
  if (!dest.value) emit('preview', null)
}
function choose(name: string) {
  dest.value = name
  searching.value = false
  query.value = ''
  emit('preview', name)
}
function onKey(e: KeyboardEvent) {
  if (e.key === 'ArrowDown') {
    e.preventDefault()
    active.value = Math.min(flat.value.length - 1, active.value + 1)
  } else if (e.key === 'ArrowUp') {
    e.preventDefault()
    active.value = Math.max(0, active.value - 1)
  } else if (e.key === 'Enter') {
    e.preventDefault()
    const pick = flat.value[active.value]
    if (pick) choose(pick.name)
  } else if (e.key === 'Escape') {
    closeSearch()
    input.value?.blur()
  }
}
function clear() {
  dest.value = ''
  emit('preview', null)
  emit('clear')
}

const destLoc = computed(() => props.locations.find((l) => l.name === dest.value))
const destKind = computed(() => locationKind(destLoc.value?.typeName ?? ''))
const ops = computed(() => operationsFor(destLoc.value?.typeName ?? '', props.locationTypes))
watch(
  ops,
  (list) => {
    if (!list.includes(operation.value)) operation.value = defaultOperation(list)
  },
  { immediate: true },
)

const vehicleMenu = ref(false)
const vehicleChoices = computed(() =>
  [...props.vehicles]
    .sort((a, b) => Number(canDispatch(b)) - Number(canDispatch(a)) || a.name.localeCompare(b.name))
    .map((v) => ({ name: v.name, ok: canDispatch(v), meta: VEHICLE_STATUS[vehicleStatus(v)], label: statusLabel(vehicleStatus(v)) })),
)
function pickVehicle(name: string) {
  vehicle.value = name
  vehicleMenu.value = false
}

const canPlace = computed(() =>
  !searching.value && !props.busy && !!destLoc.value && ops.value.includes(operation.value),
)

function place() {
  if (!canPlace.value) return
  emit('place')
}

defineExpose({ openSearch })
</script>

<template>
  <div class="dispatch">
    <NPopover
      :show="searching && flat.length > 0"
      trigger="manual"
      placement="bottom-start"
      :show-arrow="false"
      raw
      @clickoutside="closeSearch"
    >
      <template #trigger>
        <label class="search" :class="{ focused: searching, filled: !!dest && !searching }" @mousedown="!searching && openSearch()">
          <Search :size="15" :stroke-width="2" class="s-icon" />
          <input
            v-if="searching || !dest"
            ref="input"
            v-model="query"
            :placeholder="placeholder"
            spellcheck="false"
            :aria-label="t('dispatch.destination')"
            @focus="!searching && openSearch()"
            @keydown="onKey"
          />
          <span v-else class="chosen">
            <i class="k-dot" :style="{ background: LOCATION_KIND_COLOR[destKind] }" />
            {{ dest }}
          </span>
          <button v-if="dest && !searching" class="clear" :aria-label="t('dispatch.clearDestination')" @mousedown.stop @click.stop="clear">
            <X :size="13" :stroke-width="2.25" />
          </button>
          <kbd v-else-if="!searching" class="kbd">/</kbd>
        </label>
      </template>
      <div class="menu" @mousedown.prevent>
        <template v-for="g in groups" :key="g.kind">
          <div class="m-group">{{ locationKindLabel(g.kind) }}</div>
          <button
            v-for="it in g.items"
            :key="it.name"
            class="m-item"
            :class="{ active: flat[active]?.name === it.name }"
            @mouseenter="active = flat.indexOf(it)"
            @click="choose(it.name)"
          >
            <i class="k-dot" :style="{ background: LOCATION_KIND_COLOR[it.kind] }" />
            {{ it.name }}
          </button>
        </template>
      </div>
    </NPopover>

    <span v-if="!dest || ops.length <= 1" class="ops-static" :class="{ muted: !dest }">
      {{ dest ? operationLabel(ops[0] ?? 'NOP') : t('dispatch.afterArrival') }}
    </span>
    <div v-else class="ops" role="radiogroup" :aria-label="t('dispatch.afterArrival')">
        <button
          v-for="op in ops"
          :key="op"
          role="radio"
          :aria-checked="operation === op"
          :class="{ on: operation === op }"
          @click="operation = op"
        >
          {{ operationLabel(op) }}
        </button>
      </div>

    <NPopover v-model:show="vehicleMenu" trigger="click" placement="bottom-end" :show-arrow="false" raw>
        <template #trigger>
          <button class="veh">
            <Truck :size="14" :stroke-width="1.75" />
            {{ vehicle || t('dispatch.autoVehicle') }}
            <span v-if="distance" class="dist">{{ distance }}</span>
            <ChevronDown :size="13" :stroke-width="2" class="chev" />
          </button>
        </template>
        <div class="menu veh-menu">
          <button class="m-item" :class="{ active: !vehicle }" @click="pickVehicle('')">
            <span class="m-main">{{ t('dispatch.autoVehicle') }}<small>{{ t('dispatch.autoVehicleHint') }}</small></span>
          </button>
          <div class="m-sep" />
          <button
            v-for="c in vehicleChoices"
            :key="c.name"
            class="m-item"
            :class="{ active: vehicle === c.name }"
            :disabled="!c.ok"
            @click="pickVehicle(c.name)"
          >
            <i class="k-dot" :style="{ background: c.meta.color }" />
            <span class="m-main">{{ c.name }}</span>
            <small>{{ c.label }}</small>
          </button>
        </div>
      </NPopover>

    <button
      class="primary go"
      :disabled="!canPlace"
      :title="dest ? '' : t('dispatch.pickDestination')"
      @mouseenter="emit('intent', true)"
      @mouseleave="emit('intent', false)"
      @focus="emit('intent', true)"
      @blur="emit('intent', false)"
      @click="place"
    >
      <Send :size="14" :stroke-width="2" />
      {{ t('dispatch.dispatch') }}
    </button>
  </div>
</template>

<style scoped>
.dispatch {
  display: flex;
  min-width: 0;
  flex-wrap: wrap;
  justify-content: flex-end;
  align-items: center;
  gap: 8px;
}
.search {
  display: flex;
  max-width: 100%;
  align-items: center;
  gap: 8px;
  width: 260px;
  height: 34px;
  padding: 0 8px 0 11px;
  border-radius: 10px;
  background: var(--raised);
  cursor: text;
  transition:
    background var(--dur) var(--ease),
    box-shadow var(--dur) var(--ease),
    width var(--dur) var(--ease);
}
.search:hover {
  background: #e4e7eb;
}
.search.focused {
  width: 300px;
  background: var(--panel);
  box-shadow: 0 0 0 1px var(--accent), var(--ring);
}
.search.filled {
  background: var(--panel);
  box-shadow: 0 0 0 1px var(--border-strong);
  cursor: pointer;
}
.s-icon {
  flex: none;
  color: var(--muted);
}
.search input {
  flex: 1;
  min-width: 0;
  height: 100%;
  padding: 0;
  border: none;
  background: none;
  box-shadow: none;
  font-size: 13.5px;
  outline: none;
}
.search input:focus {
  box-shadow: none;
}
.chosen {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13.5px;
  font-weight: 500;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}
.clear {
  flex: none;
  width: 20px;
  height: 20px;
  padding: 0;
  display: grid;
  place-items: center;
  border: none;
  border-radius: 50%;
  background: var(--raised);
  color: var(--muted);
  box-shadow: none;
}
.clear:hover:not(:disabled) {
  background: #dfe3e8;
  color: var(--text);
}
.kbd {
  flex: none;
  min-width: 18px;
  height: 18px;
  display: grid;
  place-items: center;
  border-radius: 5px;
  border: 1px solid var(--border-strong);
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--muted);
}
.k-dot {
  flex: none;
  width: 8px;
  height: 8px;
  border-radius: 50%;
}

.menu {
  min-width: 260px;
  max-height: 360px;
  overflow-y: auto;
  padding: 6px;
  background: var(--panel);
  border-radius: 12px;
  box-shadow: var(--shadow-float);
}
.m-group {
  padding: 8px 10px 4px;
  font-size: 11.5px;
  font-weight: 600;
  color: var(--muted);
}
.m-item {
  width: 100%;
  height: 32px;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 0 10px;
  border: none;
  border-radius: 8px;
  background: none;
  box-shadow: none;
  font-size: 13.5px;
  font-weight: 400;
  text-align: left;
  justify-content: flex-start;
}
.m-item:hover:not(:disabled),
.m-item.active {
  background: var(--accent-soft);
  color: var(--accent-ink);
}
.m-item:disabled {
  opacity: 0.45;
}
.m-item small {
  margin-left: auto;
  font-size: 12px;
  color: var(--muted);
}
.m-main {
  display: flex;
  align-items: baseline;
  gap: 8px;
}
.m-main small {
  margin-left: 0;
}
.m-sep {
  height: 1px;
  margin: 4px 6px;
  background: var(--border);
}
.veh-menu {
  min-width: 240px;
}

.ops {
  display: inline-flex;
  flex-wrap: wrap;
  min-height: 34px;
  padding: 3px;
  border-radius: 10px;
  background: var(--raised);
}
/* 分段控件：选中立刻变白，不等鼠标移开；悬停只改文字颜色，不改底色 */
.ops button,
.ops button:hover:not(:disabled),
.ops button:active:not(:disabled) {
  height: 28px;
  padding: 0 11px;
  border: none;
  border-radius: 7px;
  background: transparent;
  box-shadow: none;
  transform: none;
  font-size: 13px;
  font-weight: 500;
  color: var(--text-2);
  transition: background 120ms var(--ease), color 120ms var(--ease), box-shadow 120ms var(--ease);
}
.ops button:hover:not(:disabled) {
  color: var(--text);
}
.ops button.on,
.ops button.on:hover:not(:disabled),
.ops button.on:active:not(:disabled) {
  background: var(--panel);
  color: var(--text);
  box-shadow: 0 1px 3px rgba(15, 23, 42, 0.12), 0 0 0 0.5px rgba(15, 23, 42, 0.06);
}
.ops-static {
  display: inline-flex;
  align-items: center;
  height: 34px;
  padding: 0 12px;
  border-radius: 10px;
  background: var(--raised);
  font-size: 13px;
  font-weight: 500;
  color: var(--text-2);
}
.ops-static.muted {
  color: var(--muted);
  font-weight: 400;
}
.veh {
  height: 34px;
  gap: 6px;
  padding: 0 10px;
  border-radius: 10px;
  font-weight: 500;
}
.dist {
  font-size: 12px;
  font-weight: 400;
  color: var(--muted);
}
.chev {
  color: var(--muted);
}
.go {
  height: 34px;
  border-radius: 10px;
  padding: 0 16px;
  gap: 6px;
}
@media (max-width: 1150px) {
  .search, .search.focused {
    width: 202px;
  }
  .ops button, .ops button:hover:not(:disabled), .ops button:active:not(:disabled) {
    padding-inline: 8px;
  }
}
</style>
