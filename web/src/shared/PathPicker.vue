<script setup lang="ts">
import { computed } from 'vue'
import { ArrowLeft, ArrowLeftRight, ArrowRight, ChevronDown } from '@lucide/vue'
import { NDropdown } from 'naive-ui'
import { useI18n } from '../i18n'
import { pathArrow, pathLabel, type PathLink } from './pathDirections'

const props = defineProps<{
  paths: PathLink[]
  selected: PathLink
  pair: { left: PathLink; right: PathLink } | null
}>()
const emit = defineEmits<{ pick: [name: string]; point: [name: string] }>()
const { t } = useI18n()
const from = computed(() => props.pair?.left.destPointName ?? props.selected.srcPointName)
const to = computed(() => props.pair?.right.destPointName ?? props.selected.destPointName)
const arrow = computed(() => ({ '←': ArrowLeft, '→': ArrowRight, '↔': ArrowLeftRight })[pathArrow(props.selected)])
function label(path: PathLink) {
  return pathLabel(path) + (path.locked ? ' · ' + t('editor.locked') : '')
}
// 若同一方向有多条命名路径，仅凭箭头无法区分。
const options = computed(() => props.paths.map((p) => ({ key: p.name, label: label(p) + ' · ' + p.name })))
function pick(name: string) {
  if (name !== props.selected.name) emit('pick', name)
}
</script>

<template>
  <div class="path-ends">
    <button class="chip mono" :title="from" @click="emit('point', from)"><span>{{ from }}</span></button>
    <div v-if="pair" class="segmented" role="group" :aria-label="t('editor.switchPath')">
      <button v-for="p in [pair.left, pair.right]" :key="p.name"
        :class="{ active: selected.name === p.name, locked: p.locked }"
        :aria-pressed="selected.name === p.name" :aria-label="label(p)" :title="label(p)" @click="pick(p.name)">
        <component :is="p === pair.left ? ArrowLeft : ArrowRight" :size="16" />
      </button>
    </div>
    <NDropdown v-else-if="paths.length > 1" trigger="click" placement="bottom"
      :options="options" :value="selected.name" @select="pick">
      <button class="ghost menu" :aria-label="t('editor.switchPath')" :title="t('editor.switchPath')">
        <component :is="arrow" :size="16" /><ChevronDown :size="13" />
      </button>
    </NDropdown>
    <component :is="arrow" v-else :size="14" class="direction" />
    <button class="chip mono" :title="to" @click="emit('point', to)"><span>{{ to }}</span></button>
    <slot v-if="!pair" />
  </div>
</template>

<style scoped>
.path-ends {
  display: flex;
  align-items: center;
  gap: 8px;
}
.chip {
  height: 26px;
  min-width: 0;
  padding: 0 9px;
  border-radius: var(--radius-xs);
  border-color: transparent;
  box-shadow: none;
  color: var(--accent-ink);
  background: var(--accent-soft);
  font: 11.5px var(--font-mono);
}
.chip span {
  overflow: hidden;
  text-overflow: ellipsis;
}
.chip:hover {
  background: #e2eafc;
  color: var(--accent-ink);
}
.segmented, .direction {
  flex: none;
}
.direction {
  color: var(--muted);
}
.segmented button {
  width: 34px;
  padding: 0;
}
.segmented button.active {
  color: var(--accent-ink);
}
.segmented button.locked {
  color: var(--err);
}
.menu {
  padding: 0 6px;
  gap: 3px;
}
</style>
