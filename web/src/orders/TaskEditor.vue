<script setup lang="ts">
// 新建多站任务：依次去每个库位、执行对应操作。可另存为常用任务。
import { computed, ref, watch } from 'vue'
import { useI18n } from '../i18n'
import { NDrawer, NDrawerContent, NSelect, NSwitch, type SelectGroupOption, type SelectOption } from 'naive-ui'
import { ArrowDown, GripVertical, Plus, Truck, X } from '@lucide/vue'
import type { VehicleState } from '../monitor/api'
import { defaultOperation, operationsFor, type LocationTypeLike } from '../shared/plantModel'
import {
  canDispatch,
  locationKindLabel,
  locationKind,
  operationLabel,
  statusLabel,
  vehicleStatus,
  type LocationKind,
} from '../shared/vehicleStatus'

export interface TaskStop {
  locationName: string
  operation: string
}

const { t } = useI18n()
const props = defineProps<{
  show: boolean
  locations: { name: string; typeName?: string }[]
  locationTypes: LocationTypeLike[]
  vehicles: VehicleState[]
  /** 编辑 / 套用已有常用任务时的初始值 */
  initial?: { name?: string; stops: TaskStop[]; vehicle?: string } | null
  busy?: boolean
}>()
const emit = defineEmits<{
  (e: 'update:show', v: boolean): void
  (e: 'dispatch', stops: TaskStop[], vehicle: string, saveAs: string | null): void
}>()

const stops = ref<TaskStop[]>([])
const vehicle = ref('')
const save = ref(false)
const saveName = ref('')

watch(
  () => props.show,
  (open) => {
    if (!open) return
    const init = props.initial
    stops.value = init?.stops?.length ? init.stops.map((s) => ({ ...s })) : [blankStop()]
    vehicle.value = init?.vehicle ?? ''
    save.value = false
    saveName.value = init?.name ?? ''
  },
)

function typeOf(name: string) {
  return props.locations.find((l) => l.name === name)?.typeName ?? ''
}
function opsOf(name: string) {
  return operationsFor(typeOf(name), props.locationTypes)
}
function blankStop(): TaskStop {
  return { locationName: '', operation: 'NOP' }
}
function setLocation(i: number, name: string) {
  stops.value[i].locationName = name
  const ops = opsOf(name)
  if (!ops.includes(stops.value[i].operation)) stops.value[i].operation = defaultOperation(ops)
}
function addStop() {
  stops.value.push(blankStop())
}
function removeStop(i: number) {
  stops.value.splice(i, 1)
  if (!stops.value.length) stops.value.push(blankStop())
}

// 拖动排序
let dragFrom: number | null = null
function onDragStart(i: number) {
  dragFrom = i
}
function onDrop(i: number) {
  if (dragFrom === null || dragFrom === i) return
  const [item] = stops.value.splice(dragFrom, 1)
  stops.value.splice(i, 0, item)
  dragFrom = null
}

const ORDER: LocationKind[] = ['transfer', 'work', 'charge', 'door', 'other']
const locationOptions = computed<SelectGroupOption[]>(() => {
  const groups = new Map<LocationKind, SelectOption[]>()
  for (const l of props.locations) {
    const k = locationKind(l.typeName ?? '')
    if (!groups.has(k)) groups.set(k, [])
    groups.get(k)!.push({ label: l.name, value: l.name })
  }
  return ORDER.filter((k) => groups.has(k)).map((k) => ({
    type: 'group',
    key: k,
    label: locationKindLabel(k),
    children: groups.get(k)!,
  }))
})
const vehicleOptions = computed<SelectOption[]>(() => [
  { label: t('dispatch.autoVehicle'), value: '' },
  ...props.vehicles.map((v) => ({
    label: `${v.name} · ${statusLabel(vehicleStatus(v))}`,
    value: v.name,
    disabled: !canDispatch(v),
  })),
])

const valid = computed(() => stops.value.every((s) => s.locationName) && (!save.value || saveName.value.trim()))
const summary = computed(() =>
  stops.value
    .filter((s) => s.locationName)
    .map((s) => (s.operation === 'NOP' ? s.locationName : `${s.locationName} ${operationLabel(s.operation)}`))
    .join(' → '),
)

function submit() {
  if (!valid.value) return
  emit('dispatch', stops.value.map((s) => ({ ...s })), vehicle.value, save.value ? saveName.value.trim() : null)
}
</script>

<template>
  <NDrawer :show="show" :width="440" placement="right" :auto-focus="false" @update:show="(v: boolean) => emit('update:show', v)">
    <NDrawerContent :native-scrollbar="false" closable>
      <template #header>
        <div class="sheet-title">
          <span>{{ initial?.name ? initial.name : t('task.title') }}</span>
          <small>{{ t('task.hint') }}</small>
        </div>
      </template>

      <ol class="stops">
        <li
          v-for="(s, i) in stops"
          :key="i"
          class="stop"
          draggable="true"
          @dragstart="onDragStart(i)"
          @dragover.prevent
          @drop="onDrop(i)"
        >
          <div class="stop-rail">
            <span class="stop-num">{{ i + 1 }}</span>
            <ArrowDown v-if="i < stops.length - 1" class="stop-arrow" :size="14" :stroke-width="1.75" />
          </div>
          <div class="stop-body">
            <NSelect
              :value="s.locationName || null"
              :options="locationOptions"
              filterable
              :placeholder="t('task.chooseLocation')"
              @update:value="(v: string) => setLocation(i, v)"
            />
            <div v-if="s.locationName && opsOf(s.locationName).length > 1" class="segmented ops">
              <button
                v-for="op in opsOf(s.locationName)"
                :key="op"
                :class="{ active: s.operation === op }"
                @click="s.operation = op"
              >
                {{ operationLabel(op) }}
              </button>
            </div>
          </div>
          <div class="stop-tools">
            <GripVertical class="grip" :size="15" :stroke-width="1.75" />
            <button class="ghost icon-btn" :aria-label="t('task.deleteStop', { n: i + 1 })" @click="removeStop(i)">
              <X :size="15" :stroke-width="1.75" />
            </button>
          </div>
        </li>
      </ol>
      <button class="ghost add-stop" @click="addStop"><Plus :size="15" :stroke-width="1.75" />{{ t('task.addStop') }}</button>

      <div class="group">
        <div class="field-label"><Truck :size="14" :stroke-width="1.75" />{{ t('task.vehicle') }}</div>
        <NSelect v-model:value="vehicle" :options="vehicleOptions" />
      </div>

      <div class="group">
        <div class="switch-row" role="switch" :aria-checked="save" tabindex="0" @click="save = !save" @keydown.space.prevent="save = !save">
          <span>
            <b>{{ t('task.saveAs') }}</b>
            <small>{{ t('task.saveHint') }}</small>
          </span>
          <NSwitch :value="save" size="small" @click.stop @update:value="(v: boolean) => (save = v)" />
        </div>
        <input v-if="save" v-model="saveName" class="save-name" :placeholder="t('task.saveName')" />
      </div>

      <template #footer>
        <div class="sheet-foot">
          <p class="summary">{{ summary || t('task.noLocations') }}</p>
          <div class="foot-btns">
            <button class="ghost" @click="emit('update:show', false)">{{ t('common.cancel') }}</button>
            <button class="primary" :disabled="!valid || busy" @click="submit">{{ t('task.send') }}</button>
          </div>
        </div>
      </template>
    </NDrawerContent>
  </NDrawer>
</template>

<style scoped>
.sheet-title {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.sheet-title span {
  font-size: 17px;
  font-weight: 600;
}
.sheet-title small {
  font-size: 12.5px;
  font-weight: 400;
  color: var(--muted);
}
.stops {
  margin: 0;
  padding: 0;
  list-style: none;
}
.stop {
  display: flex;
  gap: 12px;
  padding-bottom: 8px;
}
.stop-rail {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 6px;
  padding-top: 6px;
}
.stop-num {
  width: 22px;
  height: 22px;
  display: grid;
  place-items: center;
  border-radius: 50%;
  background: var(--text);
  color: #fff;
  font-size: 12px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}
.stop-arrow {
  color: var(--border-strong);
}
.stop-body {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.ops {
  display: flex;
}
.ops button {
  flex: 1;
}
.stop-tools {
  display: flex;
  align-items: flex-start;
  gap: 2px;
  padding-top: 2px;
}
.grip {
  margin-top: 8px;
  color: var(--muted);
  cursor: grab;
}
.stop-tools .icon-btn {
  width: 30px;
  height: 30px;
  color: var(--muted);
}
.add-stop {
  margin: 0 0 24px 34px;
  color: var(--accent-ink);
}
.group {
  padding-top: 16px;
  margin-top: 4px;
  border-top: 1px solid var(--border);
}
.group + .group {
  margin-top: 16px;
}
.field-label {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-bottom: 8px;
  font-size: 13px;
  font-weight: 500;
  color: var(--text-2);
}
.switch-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  cursor: pointer;
}
.switch-row span {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.switch-row b {
  font-size: 13.5px;
  font-weight: 500;
}
.switch-row small {
  font-size: 12px;
  color: var(--muted);
}
.save-name {
  width: 100%;
  height: 36px;
  margin-top: 12px;
}
.sheet-foot {
  display: flex;
  flex-direction: column;
  gap: 12px;
  width: 100%;
}
.summary {
  margin: 0;
  font-size: 12.5px;
  color: var(--muted);
  line-height: 1.5;
}
.foot-btns {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}
.foot-btns button {
  height: 36px;
  padding: 0 18px;
}
</style>
