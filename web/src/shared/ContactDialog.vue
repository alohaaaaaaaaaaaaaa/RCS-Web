<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { Check, Copy, Mail, MessagesSquare, X } from '@lucide/vue'
import { useI18n } from '../i18n'

const { t } = useI18n()
const email = computed(() => t('contact.email'))
const dialog = ref<HTMLDialogElement | null>(null)
const address = ref<HTMLElement | null>(null)
const copyState = ref<'idle' | 'copied' | 'manual'>('idle')
let timer: number | undefined

function reset() {
  clearTimeout(timer)
  copyState.value = 'idle'
}

function close(event: MouseEvent) {
  dialog.value?.close()
  // 原生弹窗会把焦点还给入口。用鼠标或触屏关闭时，避免菜单残留焦点框。
  const trigger = document.activeElement
  if (event.detail > 0 && trigger instanceof HTMLElement && trigger.getAttribute('aria-controls') === dialog.value?.id) {
    trigger.blur()
  }
}

function selectEmail() {
  const selection = window.getSelection()
  if (!selection || !address.value) return
  selection.selectAllChildren(address.value)
  return selection
}

async function copyEmail() {
  reset()
  try {
    if (navigator.clipboard) {
      await navigator.clipboard.writeText(email.value)
    } else {
      // 内网 HTTP 页面可能没有 Clipboard API，旧版复制失败时保留选区。
      const selection = selectEmail()
      if (!selection || !document.execCommand?.('copy')) {
        copyState.value = 'manual'
        return
      }
      selection.removeAllRanges()
    }
  } catch {
    if (!dialog.value?.open) return
    selectEmail()
    copyState.value = 'manual'
    return
  }
  if (!dialog.value?.open) return
  copyState.value = 'copied'
  timer = window.setTimeout(reset, 2000)
}

onBeforeUnmount(reset)
defineExpose({ open: () => dialog.value?.showModal() })
</script>

<template>
  <dialog
    id="contact-dialog" ref="dialog" aria-labelledby="contact-title" aria-describedby="contact-intro"
    @close="reset" @click.self="close" @keydown.stop @keyup.stop
  >
    <section tabindex="-1" autofocus>
      <button
        type="button" class="ghost icon-btn close"
        :aria-label="t('common.close')" @click="close"
      >
        <X :size="16" />
      </button>
      <div class="symbol"><MessagesSquare :size="26" :stroke-width="1.75" /></div>
      <h2 id="contact-title">{{ t('nav.contact') }}</h2>
      <p id="contact-intro">{{ t('contact.intro') }}</p>
      <div class="contact-row">
        <a :href="'mailto:' + email" :title="t('contact.write', { email })">
          <Mail :size="17" :stroke-width="1.75" />
          <span ref="address">{{ email }}</span>
        </a>
        <button
          type="button" class="ghost icon-btn" :aria-label="t('contact.copy', { email })"
          :title="copyState === 'copied' ? t('contact.copied') : t('contact.copy', { email })"
          @click="copyEmail"
        >
          <Check v-if="copyState === 'copied'" :size="17" color="var(--ok)" />
          <Copy v-else :size="16" :stroke-width="1.75" />
        </button>
      </div>
      <div role="status">
        <span v-if="copyState === 'copied'" class="visually-hidden">{{ t('contact.copied') }}</span>
        <p v-if="copyState === 'manual'">{{ t('contact.manual') }}</p>
      </div>
    </section>
  </dialog>
</template>

<style scoped>
dialog {
  width: min(384px, 100vw - 32px);
  padding: 0;
  border: 0;
  border-radius: 20px;
  background: var(--panel);
  color: var(--text);
  box-shadow: 0 20px 64px rgba(15, 23, 42, 0.16), var(--shadow-float);
}
dialog::backdrop {
  background: rgba(15, 23, 42, 0.22);
  backdrop-filter: blur(2px);
}
section {
  outline: none;
  padding: 28px clamp(14px, 5vw, 24px) 24px;
  text-align: center;
}
.close {
  position: absolute;
  top: 12px;
  right: 12px;
  border-radius: 50%;
  background: var(--panel-2);
}
.symbol {
  display: grid;
  place-items: center;
  margin: auto;
  width: 50px;
  height: 50px;
  border-radius: var(--radius-lg);
  background: var(--accent-soft);
  color: var(--accent);
}
h2 {
  margin: 14px 0 0;
  font-size: 20px;
}
p {
  margin: 6px 0 0;
  color: var(--text-2);
  font-size: 13px;
  text-wrap: balance;
}
.contact-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) var(--control-h);
  align-items: center;
  margin-top: 20px;
  padding: 8px;
  border-radius: 12px;
  background: var(--panel-2);
}
a {
  display: grid;
  grid-template-columns: var(--control-h) minmax(0, 1fr);
  place-items: center;
  min-height: var(--control-h);
  color: var(--text);
  text-decoration: none;
  font-weight: 500;
  overflow-wrap: anywhere;
  user-select: text;
}
a svg {
  color: var(--muted);
}
a:hover, a:hover svg {
  color: var(--accent-ink);
}
a:focus-visible, button:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 2px;
}
.visually-hidden {
  position: absolute;
  width: 1px;
  height: 1px;
  overflow: hidden;
  clip-path: inset(50%);
}
@media (max-width: 374px) {
  .contact-row { padding-inline: 4px; }
  a { font-size: clamp(12px, 3.75vw, 14px); }
}
</style>
