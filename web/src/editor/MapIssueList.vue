<script setup lang="ts">
import { computed, useId } from 'vue'
import { ChevronRight, CircleAlert, Crosshair } from '@lucide/vue'
import { useI18n } from '../i18n'
import type { MapIssue } from './api'

const props = defineProps<{
  issues: MapIssue[]
  format: (issue: MapIssue) => string
  canLocate: (issue: MapIssue) => boolean
}>()
const expanded = defineModel<string | null>('expanded', { required: true })
const emit = defineEmits<{ locate: [issue: MapIssue] }>()
const { t } = useI18n()
const id = useId()

// 分类只影响侧栏展示。错误等级和每一条诊断都沿用发布检查结果。
const categories = [
  { title: 'editor.issues.structure', codes: ['P1', 'P2', 'P3', 'P4', 'P5', 'P7', 'P10', 'P11', 'P12', 'P13', 'P14', 'P15'] },
  { title: 'editor.issues.stopExit', codes: ['M1'] },
  { title: 'editor.issues.unreachable', codes: ['M2', 'M9'] },
  { title: 'editor.issues.lockedRoutes', codes: ['M7', 'M8'] },
  { title: 'editor.issues.areas', codes: ['P9'] },
  { title: 'editor.issues.missingStop', codes: ['P6'] },
  { title: 'editor.issues.lockedPoints', codes: ['M5'] },
  { title: 'editor.issues.isolated', codes: ['M4'] },
  { title: 'editor.issues.inboundOnly', codes: ['M3'] },
  { title: 'editor.issues.unusable', codes: ['M6'] },
  { title: 'editor.issues.other', codes: [] },
]
const categoryByCode = new Map(categories.flatMap((c) => c.codes.map((code) => [code, c.title] as const)))
const groups = computed(() => {
  const byKey = new Map<string, MapIssue[]>()
  for (const issue of props.issues) {
    const title = categoryByCode.get(issue.code) ?? 'editor.issues.other'
    const key = issue.severity + '-' + title
    const items = byKey.get(key) ?? []
    items.push(issue)
    byKey.set(key, items)
  }
  // 同一类如同时有错误和提醒，分别列出，避免折叠后看不到阻止发布的错误。
  return ['error', 'warning'].flatMap((severity) => categories.flatMap(({ title }) => {
    const key = severity + '-' + title
    const items = byKey.get(key)
    if (!items) return []
    const count = t(severity === 'error' ? 'editor.issueErrors' : 'editor.issueWarnings', { n: items.length })
    return [{ key, severity, title: t(title), count, items }]
  }))
})
</script>

<template>
  <div class="issue-list" @keydown.space.stop>
    <div v-for="group in groups" :key="group.key" class="category">
      <button
        type="button"
        class="issue-category"
        :class="{ error: group.severity === 'error' }"
        :aria-label="group.title + ' ' + group.count"
        :aria-expanded="expanded === group.key"
        :aria-controls="id + group.key"
        @click="expanded = expanded === group.key ? null : group.key"
      >
        <ChevronRight class="disclosure" :size="14" :stroke-width="2.25" aria-hidden="true" />
        <span class="label">{{ group.title }}</span>
        <CircleAlert v-if="group.severity === 'error'" :size="14" aria-hidden="true" />
        <span class="quantity">{{ group.items.length }}</span>
      </button>
      <div :id="id + group.key" :hidden="expanded !== group.key" class="issue-items">
        <template v-if="expanded === group.key">
          <button
            v-for="(issue, index) in group.items" :key="issue.code + index"
            type="button" class="issue-row" :disabled="!canLocate(issue)"
            @click="emit('locate', issue)"
          >
            <span class="label">{{ format(issue) }}</span>
            <Crosshair v-if="canLocate(issue)" :size="14" :stroke-width="1.75" aria-hidden="true" />
          </button>
        </template>
      </div>
    </div>
  </div>
</template>

<style scoped>
.issue-list {
  overflow: clip;
  border-radius: var(--radius);
  background: var(--panel-2);
}
.category + .category {
  position: relative;
}
.category + .category::before {
  content: '';
  position: absolute;
  left: 34px;
  right: 0;
  top: 0;
  height: 1px;
  background: var(--border);
  pointer-events: none;
}
.issue-category, .issue-row {
  width: 100%;
  height: auto;
  min-height: 40px;
  justify-content: flex-start;
  padding: 8px 12px;
  gap: 8px;
  border: none;
  border-radius: 0;
  box-shadow: none;
  background: transparent;
  text-align: left;
  line-height: 1.45;
  font-size: 13.5px;
}
.label {
  flex: 1;
  white-space: normal;
  overflow-wrap: anywhere;
  color: var(--text);
}
.issue-category:hover:not(:disabled), .issue-row:hover:not(:disabled) {
  background: var(--raised);
}
.issue-category:active:not(:disabled), .issue-row:active:not(:disabled) {
  transform: none;
  background: var(--accent-soft);
}
.issue-category:focus-visible, .issue-row:focus-visible {
  box-shadow: inset 0 0 0 2px var(--accent);
}
.disclosure, .quantity, .issue-row svg {
  color: var(--muted);
}
.quantity {
  font-weight: 400;
  font-variant-numeric: tabular-nums;
}
.error, .error .quantity {
  color: var(--err);
}
.issue-category[aria-expanded="true"] .disclosure {
  transform: rotate(90deg);
}
@media (prefers-reduced-motion: no-preference) {
  .disclosure { transition: transform var(--dur) var(--ease); }
}
.issue-items {
  max-height: min(24vh, 184px);
  overflow-y: auto;
  overscroll-behavior: contain;
  background: var(--panel);
  box-shadow: inset 0 0 0 1px var(--border);
}
.issue-row {
  padding-left: 34px;
  font-size: 12.5px;
  font-weight: 400;
}
.issue-row .label {
  color: var(--text-2);
}
.issue-row:hover:not(:disabled) svg {
  color: var(--accent);
}
.issue-row:disabled {
  opacity: 1;
  cursor: default;
}
</style>
