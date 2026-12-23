<script setup lang="ts">
import { computed, defineAsyncComponent, h, onBeforeUnmount, onMounted, ref, type Component } from 'vue'
import {
  NConfigProvider,
  NDialogProvider,
  NLayout,
  NLayoutSider,
  NMenu,
  NMessageProvider,
  NTooltip,
  zhCN,
  dateZhCN,
  type MenuOption,
} from 'naive-ui'
import {
  Activity,
  Building2,
  ClipboardList,
  FileClock,
  CodeXml,
  Languages,
  LogOut,
  Map as MapIcon,
  MessagesSquare,
  PanelLeftClose,
  PanelLeftOpen,
  ShieldCheck,
  Siren,
  Truck,
  Users,
} from '@lucide/vue'
import { useI18n } from './i18n'
import { SOURCE_URL } from './shared/about'
import { request } from './shared/http'
import { endSession, initSession, session } from './shared/auth'
import { themeOverrides } from './shared/theme'
import ContactDialog from './shared/ContactDialog.vue'
import LoginGate from './shared/LoginGate.vue'

const { t, locale, toggle } = useI18n()

// 现场断网或更新后旧页面可能无法加载新模块。给操作员保留明确的刷新入口。
function lazyView<T extends Component>(loader: () => Promise<{ default: T }>) {
  return defineAsyncComponent<T>({
    loader,
    loadingComponent: () => h('div', { role: 'status' }, t('monitor.loading')),
    errorComponent: () => h('button', { onClick: () => window.location.reload() }, t('shell.reloadPage')),
  })
}
const ApprovalsView = lazyView(() => import('./approvals/ApprovalsView.vue'))
const AuditView = lazyView(() => import('./audit/AuditView.vue'))
const CenterView = lazyView(() => import('./center/CenterView.vue'))
const EditorView = lazyView(() => import('./editor/EditorView.vue'))
const OpsView = lazyView(() => import('./ops/OpsView.vue'))
const MonitorView = lazyView(() => import('./monitor/MonitorView.vue'))
const OrdersView = lazyView(() => import('./orders/OrdersView.vue'))
const UsersView = lazyView(() => import('./users/UsersView.vue'))
const VehicleOnboardingView = lazyView(() => import('./onboarding/VehicleOnboardingView.vue'))

type Tab = 'monitor' | 'editor' | 'orders' | 'vehicles' | 'ops' | 'approvals' | 'center' | 'audit' | 'users'
type OpsSection = 'exceptions' | 'alarms'
type Mode = 'site' | 'center'
interface RouteState {
  tab: Tab
  mapId?: string
  vehicleName?: string
  opsSection?: OpsSection
}

const allTabs: { key: Tab; label: string }[] = [
  { key: 'monitor', label: 'nav.monitor' },
  { key: 'editor', label: 'nav.editor' },
  { key: 'orders', label: 'nav.orders' },
  { key: 'vehicles', label: 'nav.vehicles' },
  { key: 'ops', label: 'nav.ops' },
  { key: 'approvals', label: 'nav.approvals' },
  { key: 'center', label: 'nav.center' },
  { key: 'audit', label: 'nav.audit' },
  { key: 'users', label: 'nav.users' },
]
const validTabs = new Set(allTabs.map((item) => item.key))

function readRoute(): RouteState {
  const parts = window.location.pathname.split('/').filter(Boolean)
  const key = parts[0] as Tab | undefined
  if (key === 'editor') return { tab: 'editor', mapId: parts[1] }
  if (key === 'ops') {
    const section = parts[1]
    // 旧地址兼容：车辆接入已提升为一级「车辆管理」
    if (section === 'diagnostics') return { tab: 'vehicles' }
    return { tab: 'ops', opsSection: ['exceptions', 'alarms'].includes(section ?? '') ? (section as OpsSection) : 'exceptions' }
  }
  if (key && validTabs.has(key)) return { tab: key }
  return { tab: 'monitor' }
}

function pathFor(route: RouteState): string {
  if (route.tab === 'editor' && route.mapId) return `/editor/${encodeURIComponent(route.mapId)}`
  if (route.tab === 'ops') return `/ops/${route.opsSection ?? 'exceptions'}`
  return `/${route.tab}`
}

const current = ref<RouteState>(readRoute())
const lastEditorMapId = ref<string | undefined>(current.value.tab === 'editor' ? current.value.mapId : undefined)
const lastOpsSection = ref<OpsSection>(current.value.tab === 'ops' ? (current.value.opsSection ?? 'exceptions') : 'exceptions')
const mode = ref<Mode>('site')
const tab = computed(() => current.value.tab)
const editorMapId = computed(() => (current.value.tab === 'editor' ? current.value.mapId : undefined))
const opsSection = computed<OpsSection>(() => (current.value.tab === 'ops' ? (current.value.opsSection ?? 'exceptions') : 'exceptions'))
const tabs = computed(() =>
  mode.value === 'center'
    ? allTabs.filter((item) => item.key === 'center' || item.key === 'users')
    : allTabs,
)

function writeRoute(route: RouteState, replace = false) {
  const path = pathFor(route)
  if (window.location.pathname !== path) {
    if (replace) window.history.replaceState(route, '', path)
    else window.history.pushState(route, '', path)
  }
  current.value = route
  if (route.tab === 'editor') lastEditorMapId.value = route.mapId
  if (route.tab === 'ops') lastOpsSection.value = route.opsSection ?? 'exceptions'
}

function go(nextTab: Tab, mapId?: string) {
  if (nextTab === 'editor' && mapId === undefined) mapId = lastEditorMapId.value
  if (nextTab === 'ops') {
    writeRoute({ tab: 'ops', opsSection: lastOpsSection.value })
    return
  }
  writeRoute({ tab: nextTab, ...(nextTab === 'editor' ? { mapId } : {}) })
}

function goOps(section: OpsSection) {
  lastOpsSection.value = section
  writeRoute({ tab: 'ops', opsSection: section })
}

function onEditorMap(mapId: string) {
  lastEditorMapId.value = mapId || undefined
  if (current.value.tab === 'editor') {
    writeRoute({ tab: 'editor', ...(mapId ? { mapId } : {}) }, true)
  }
}

function onPopState() {
  current.value = readRoute()
  if (current.value.tab === 'editor') lastEditorMapId.value = current.value.mapId
  if (current.value.tab === 'ops') lastOpsSection.value = current.value.opsSection ?? 'exceptions'
}

onMounted(async () => {
  window.addEventListener('popstate', onPopState)
  await initSession() // cookie 还在就恢复登录态；旧 localStorage token 会在这里清掉
  if (window.location.pathname === '/' || !validTabs.has(window.location.pathname.split('/').filter(Boolean)[0] as Tab)) {
    writeRoute({ tab: 'monitor' }, true)
  } else if (window.location.pathname === '/ops') {
    writeRoute({ tab: 'ops', opsSection: 'exceptions' }, true)
  }
  try {
    const data = await request<{ mode?: Mode }>('/auth/status', {}, false)
    if (data.mode === 'center') {
      mode.value = 'center'
      if (!['center', 'users'].includes(current.value.tab)) writeRoute({ tab: 'center' }, true)
    }
  } catch {
    /* 保持 site 默认；由各页面的登录/错误提示兜底 */
  }
})

onBeforeUnmount(() => {
  window.removeEventListener('popstate', onPopState)
})

const icons: Record<Tab, Component> = {
  monitor: Activity,
  editor: MapIcon,
  orders: ClipboardList,
  vehicles: Truck,
  ops: Siren,
  approvals: ShieldCheck,
  center: Building2,
  audit: FileClock,
  users: Users,
}
const groups: { label: string; keys: (Tab | 'contact')[] }[] = [
  { label: 'shell.groupRun', keys: ['monitor', 'orders', 'vehicles', 'ops', 'editor'] },
  { label: 'shell.groupManage', keys: ['approvals', 'center', 'audit', 'users', 'contact'] },
]
const renderIcon = (c: Component) => () => h(c, { size: 18, strokeWidth: 1.75 })

const menuOptions = computed<MenuOption[]>(() => {
  const visible = new Set(tabs.value.map((item) => item.key))
  return groups
    .map((g) => ({
      type: 'group' as const,
      key: g.label,
      label: t(g.label),
      children: g.keys
        .filter((k) => k === 'contact' || visible.has(k))
        .map((k): MenuOption => {
          if (k === 'contact') return { key: k, label: t('nav.contact'), icon: renderIcon(MessagesSquare) }
          return { key: k, label: t(allTabs.find((x) => x.key === k)!.label), icon: renderIcon(icons[k]) }
        }),
    }))
    .filter((g) => g.children.length > 0)
})
const menuValue = computed(() => tab.value)
const expandedKeys = ref<string[]>([])
const contactDialog = ref<InstanceType<typeof ContactDialog> | null>(null)

function menuNodeProps(option: MenuOption) {
  if (option.key !== 'contact') return {}
  return {
    tabindex: 0,
    'aria-haspopup': 'dialog' as const,
    'aria-controls': 'contact-dialog',
    'aria-label': t('nav.contact'),
  }
}

function onMenuKeydown(event: KeyboardEvent) {
  if (event.key !== 'Enter' && event.key !== ' ') return
  if (!(event.target instanceof HTMLElement) || event.target.getAttribute('aria-controls') !== 'contact-dialog') return
  event.preventDefault()
  event.stopPropagation()
  contactDialog.value?.open()
}

function onMenuSelect(key: string) {
  if (key === 'contact') return contactDialog.value?.open()
  go(key as Tab)
}

const collapsed = ref(false)
try {
  collapsed.value = localStorage.getItem('rcs_sider_collapsed') === '1'
} catch {
  /* ignore */
}
function toggleCollapsed() {
  collapsed.value = !collapsed.value
  try {
    localStorage.setItem('rcs_sider_collapsed', collapsed.value ? '1' : '0')
  } catch {
    /* ignore */
  }
}

const initials = computed(() => (session.username || 'U').slice(0, 1).toUpperCase())
function logout() {
  void endSession()
}
</script>

<template>
  <NConfigProvider
    :theme-overrides="themeOverrides"
    :locale="locale === 'zh' ? zhCN : null"
    :date-locale="locale === 'zh' ? dateZhCN : null"
    class="provider"
  >
    <NMessageProvider :key="session.loggedIn ? session.username : undefined" placement="top">
      <NDialogProvider>
        <div v-if="!session.ready" class="boot-wait" aria-hidden="true"></div>
        <LoginGate v-else-if="!session.loggedIn" :mode="mode" />

        <NLayout v-else has-sider class="app">
          <NLayoutSider
            class="sider"
            bordered
            collapse-mode="width"
            :collapsed-width="64"
            :width="248"
            :collapsed="collapsed"
            :native-scrollbar="false"
          >
            <div class="sider-inner">
              <div class="brand" :class="{ mini: collapsed }">
                <span class="brand-mark" aria-hidden="true">
                  <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                    <circle cx="6" cy="4" r="2.2" /><circle cx="18" cy="20" r="2.2" /><path d="M8.2 4H14a4 4 0 0 1 0 8h-4a4 4 0 0 0 0 8h5.8" />
                  </svg>
                </span>
                <div v-if="!collapsed" class="brand-text">
                  <div class="brand-name">RCS-Web</div>
                  <div class="brand-sub">{{ mode === 'center' ? t('shell.hq') : t('shell.site') }}</div>
                </div>
              </div>

              <NMenu
                class="menu"
                :options="menuOptions"
                :node-props="menuNodeProps"
                :value="menuValue"
                :collapsed="collapsed"
                :collapsed-width="64"
                :collapsed-icon-size="20"
                :icon-size="18"
                :indent="16"
                :root-indent="12"
                v-model:expanded-keys="expandedKeys"
                @keydown="onMenuKeydown"
                @update:value="onMenuSelect"
              />

              <div class="sider-foot" :class="{ mini: collapsed }">
                <div v-if="!collapsed" class="user">
                  <span class="avatar">{{ initials }}</span>
                  <span class="user-name">{{ session.username || '—' }}</span>
                </div>
                <div class="foot-actions">
                  <NTooltip :placement="collapsed ? 'right' : 'top'">
                    <template #trigger>
                      <a
                        class="icon-link"
                        :href="SOURCE_URL"
                        target="_blank"
                        rel="noopener noreferrer"
                        :aria-label="t('shell.sourceCode')"
                      >
                        <CodeXml :size="16" :stroke-width="1.75" />
                      </a>
                    </template>
                    {{ t('shell.sourceCode') }}
                  </NTooltip>
                  <NTooltip :placement="collapsed ? 'right' : 'top'">
                    <template #trigger>
                      <button class="ghost icon-btn" :aria-label="locale === 'zh' ? 'Switch to English' : '切换到中文'" @click="toggle">
                        <Languages :size="16" :stroke-width="1.75" />
                      </button>
                    </template>
                    {{ locale === 'zh' ? 'English' : '中文' }}
                  </NTooltip>
                  <NTooltip :placement="collapsed ? 'right' : 'top'">
                    <template #trigger>
                      <button class="ghost icon-btn" :aria-label="t('common.logout')" @click="logout">
                        <LogOut :size="16" :stroke-width="1.75" />
                      </button>
                    </template>
                    {{ t('common.logout') }}
                  </NTooltip>
                  <NTooltip :placement="collapsed ? 'right' : 'top'">
                    <template #trigger>
                      <button class="ghost icon-btn" :aria-label="collapsed ? t('shell.expand') : t('shell.collapse')" @click="toggleCollapsed">
                        <PanelLeftOpen v-if="collapsed" :size="16" :stroke-width="1.75" />
                        <PanelLeftClose v-else :size="16" :stroke-width="1.75" />
                      </button>
                    </template>
                    {{ collapsed ? t('shell.expand') : t('shell.collapse') }}
                  </NTooltip>
                </div>
              </div>
            </div>
          </NLayoutSider>

          <main class="main">
            <MonitorView v-if="tab === 'monitor'" @open-vehicle="(vehicleName) => writeRoute({ tab: 'vehicles', vehicleName })" />
            <KeepAlive v-else-if="tab === 'editor'">
              <EditorView :initial-map-id="editorMapId" :active="tab === 'editor'" @map-open="onEditorMap" />
            </KeepAlive>
            <OrdersView v-else-if="tab === 'orders'" />
            <VehicleOnboardingView v-else-if="tab === 'vehicles'" :initial-vehicle="current.vehicleName" />
            <OpsView v-else-if="tab === 'ops'" :section="opsSection" @navigate="goOps" />
            <ApprovalsView v-else-if="tab === 'approvals'" />
            <CenterView v-else-if="tab === 'center'" />
            <AuditView v-else-if="tab === 'audit'" />
            <UsersView v-else />
          </main>
          <ContactDialog ref="contactDialog" />
        </NLayout>
      </NDialogProvider>
    </NMessageProvider>
  </NConfigProvider>
</template>

<style scoped>
.provider {
  height: 100%;
}
.app {
  height: 100%;
}
.sider {
  background: var(--sidebar);
}
.sider-inner {
  display: flex;
  flex-direction: column;
  height: 100vh;
}
.brand {
  display: flex;
  align-items: center;
  gap: 10px;
  height: var(--header-h);
  padding: 0 20px;
  flex: none;
}
.brand.mini {
  padding: 0;
  justify-content: center;
}
.brand-mark {
  width: 30px;
  height: 30px;
  flex: none;
  display: grid;
  place-items: center;
  border-radius: 8px;
  background: var(--text);
  color: #ffffff;
}
.brand-name {
  font-size: 15px;
  font-weight: 600;
  color: var(--text);
  line-height: 1.2;
}
.brand-sub {
  font-size: 12px;
  color: var(--muted);
  margin-top: 2px;
}
.menu {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 4px 0 12px;
}
/* 签名细节：选中项左侧的短标线 */
.menu :deep(.n-menu-item-content--selected::after) {
  content: '';
  position: absolute;
  left: 2px;
  top: 9px;
  bottom: 9px;
  width: 3px;
  border-radius: 2px;
  background: var(--mark);
}
.menu :deep(.n-menu-item-content) {
  position: relative;
}
.menu :deep(.n-menu-item:focus-visible) {
  outline: 2px solid var(--accent);
  outline-offset: -2px;
  border-radius: var(--radius-sm);
}
.menu :deep(.n-menu-item-content--selected .n-menu-item-content-header) {
  font-weight: 600;
}
.menu :deep(.n-menu-item-group-title) {
  font-size: 12px;
  color: var(--muted);
  padding-top: 16px;
}
.sider-foot {
  flex: none;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 12px 12px 12px 16px;
  border-top: 1px solid var(--border);
}
.sider-foot.mini {
  flex-direction: column;
  padding: 12px 0;
}
.icon-link {
  width: 30px;
  height: 30px;
  display: grid;
  place-items: center;
  border-radius: var(--radius-sm);
  color: var(--text-2);
  text-decoration: none;
}
.icon-link:hover {
  background: var(--raised);
  color: var(--text);
}
.icon-link:focus-visible {
  outline: 2px solid var(--primary);
  outline-offset: 1px;
}
.sider-foot.mini .foot-actions {
  flex-direction: column;
}
.user {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 10px;
}
.avatar {
  width: 28px;
  height: 28px;
  flex: none;
  display: grid;
  place-items: center;
  border-radius: 50%;
  background: var(--raised);
  border: 1px solid var(--border);
  color: var(--text-2);
  font-size: 12px;
  font-weight: 600;
}
.user-name {
  font-size: 13px;
  font-weight: 500;
  color: var(--text);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.foot-actions {
  display: flex;
  gap: 2px;
}
.foot-actions .icon-btn {
  width: 30px;
  height: 30px;
}
.main {
  flex: 1;
  min-width: 0;
  height: 100vh;
  display: flex;
  flex-direction: column;
  background: var(--bg);
}
.main > * {
  flex: 1;
  min-height: 0;
}
</style>
