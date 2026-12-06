<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { ChevronRight, KeyRound, RefreshCw, UserPlus, Users as UsersIcon } from '@lucide/vue'
import { NModal, NSwitch, useDialog, useMessage } from 'naive-ui'
import { bff } from '../shared/bff'
import { useI18n } from '../i18n'
import { getToken, session } from '../shared/auth'
import { friendlyError } from '../shared/errors'

interface UserRow {
  id: string
  username: string
  display_name: string
  status: string
  roles: string[]
  last_login_at: string | null
}
interface RoleRow {
  id: string
  code: string
  name: string
  description: string
}

const { t, locale } = useI18n()
const dialog = useDialog()
const message = useMessage()

function roleName(code: string): string {
  return t(`users.role.${code}`) !== `users.role.${code}`
    ? t(`users.role.${code}`)
    : roles.value.find((r) => r.code === code)?.name ?? code
}
function roleDesc(code: string): string {
  const key = `users.role.${code}Desc`
  return t(key) !== key ? t(key) : roles.value.find((r) => r.code === code)?.description ?? ''
}
function roleSummary(codes: string[]): string {
  return codes.map(roleDesc).filter(Boolean).join(locale.value === 'zh' ? '；' : '; ')
}
function statusLabel(status: string): string {
  return status === 'active' ? t('users.active') : status === 'disabled' ? t('users.disabled') : status
}

const users = ref<UserRow[]>([])
const roles = ref<RoleRow[]>([])
const msg = ref('')
const busy = ref(false)

const createOpen = ref(false)
const form = ref({ username: '', password: '', display_name: '', roles: [] as string[] })
const createError = ref('')
const creating = ref(false)

const manageOpen = ref(false)
const managed = ref<UserRow | null>(null)
const managedRoles = ref<string[]>([])
const resetOpen = ref(false)
const newPassword = ref('')
const manageBusy = ref(false)
const manageError = ref('')

const sortedUsers = computed(() => {
  return [...users.value].sort((a, b) => {
    if (a.username === session.username) return -1
    if (b.username === session.username) return 1
    if (a.status !== b.status) return a.status === 'active' ? -1 : 1
    return a.username.localeCompare(b.username, 'zh-CN')
  })
})

async function refresh() {
  busy.value = true
  try {
    ;[users.value, roles.value] = await Promise.all([bff.users(), bff.roles()])
    msg.value = ''
  } catch (e) {
    msg.value = t('msg.loadFailPerm', { err: String(e), perm: 'user:manage' })
  } finally {
    busy.value = false
  }
}

function fmtTime(value: string | null): string {
  if (!value) return t('users.never')
  const d = new Date(value)
  if (Number.isNaN(d.getTime())) return value
  return d.toLocaleString(locale.value === 'zh' ? 'zh-CN' : 'en-US', { hour12: false })
}

function toggleRole(role: string, target: string[]) {
  const i = target.indexOf(role)
  if (i >= 0) target.splice(i, 1)
  else target.push(role)
}

function openCreate() {
  form.value = { username: '', password: '', display_name: '', roles: [] }
  createError.value = ''
  createOpen.value = true
}

async function createUser() {
  if (!form.value.username || !form.value.password) {
    createError.value = t('users.fillRequired')
    return
  }
  if (form.value.password.length < 8) {
    createError.value = t('users.passwordShort')
    return
  }
  if (!form.value.roles.length) {
    createError.value = t('users.chooseRole')
    return
  }
  creating.value = true
  createError.value = ''
  try {
    await bff.createUser({
      username: form.value.username,
      password: form.value.password,
      display_name: form.value.display_name || undefined,
      roles: form.value.roles,
    })
    message.success(t('users.created', { name: form.value.username }))
    createOpen.value = false
    await refresh()
  } catch (e) {
    createError.value = friendlyError(e)
  } finally {
    creating.value = false
  }
}

function openManage(u: UserRow) {
  managed.value = u
  managedRoles.value = [...u.roles]
  resetOpen.value = false
  newPassword.value = ''
  manageError.value = ''
  manageOpen.value = true
}

function updateManaged(next: Partial<UserRow>) {
  if (!managed.value) return
  managed.value = { ...managed.value, ...next }
  users.value = users.value.map((u) => (u.id === managed.value!.id ? managed.value! : u))
}

async function saveRoles() {
  if (!managed.value) return
  manageBusy.value = true
  manageError.value = ''
  try {
    await bff.setUserRoles(managed.value.id, managedRoles.value)
    updateManaged({ roles: [...managedRoles.value] })
    message.success(t('users.roleSaved'))
  } catch (e) {
    manageError.value = friendlyError(e)
  } finally {
    manageBusy.value = false
  }
}

async function resetPassword() {
  if (!managed.value) return
  if (newPassword.value.length < 8) {
    manageError.value = t('users.passwordShort')
    return
  }
  manageBusy.value = true
  manageError.value = ''
  try {
    await bff.resetUserPassword(managed.value.id, newPassword.value)
    newPassword.value = ''
    resetOpen.value = false
    message.success(t('users.passwordReset'))
  } catch (e) {
    manageError.value = friendlyError(e)
  } finally {
    manageBusy.value = false
  }
}

function toggleStatus(next: boolean) {
  if (!managed.value) return
  const target = managed.value
  const status = next ? 'active' : 'disabled'
  if (status === target.status) return
  const run = async () => {
    manageBusy.value = true
    manageError.value = ''
    try {
      await bff.setUserStatus(target.id, status)
      updateManaged({ status })
      message.success(status === 'active' ? t('users.accountEnabled') : t('users.accountDisabled'))
    } catch (e) {
      manageError.value = friendlyError(e)
    } finally {
      manageBusy.value = false
    }
  }
  if (status === 'disabled') {
    dialog.warning({
      title: t('users.disableTitle'),
      content: t('users.disableContent', { name: target.username }),
      positiveText: t('users.disableAction'),
      negativeText: t('users.cancel'),
      onPositiveClick: run,
    })
  } else {
    void run()
  }
}

onMounted(() => {
  if (!getToken()) {
    msg.value = t('msg.needLogin')
    return
  }
  void refresh()
})
</script>

<template>
  <div class="users">
    <header class="page-head">
      <span class="page-title">{{ t('users.title') }}</span>
      <span class="page-sub">{{ t('users.subtitle') }}</span>
      <span v-if="msg" class="head-msg">{{ msg }}</span>
      <span class="spacer" />
      <button class="primary new-user" :disabled="busy" @click="openCreate">
        <UserPlus :size="15" :stroke-width="1.75" />{{ t('users.new') }}
      </button>
      <button class="icon-btn" :disabled="busy" :aria-label="t('common.refresh')" :title="t('common.refresh')" @click="refresh">
        <RefreshCw :size="15" :stroke-width="1.75" />
      </button>
    </header>

    <main class="page-body">
      <section class="card">
        <div class="list-head">
          {{ t('users.accounts') }}
          <span class="count">{{ users.length }}</span>
        </div>
        <button v-for="u in sortedUsers" :key="u.id" class="user-row" @click="openManage(u)">
          <span class="avatar">{{ (u.display_name || u.username).slice(0, 1).toUpperCase() }}</span>
          <span class="user-main">
            <span class="user-name">
              {{ u.display_name || u.username }}
              <span v-if="u.username === session.username" class="self-tag">{{ t('users.current') }}</span>
            </span>
            <span class="user-account">{{ u.username }}</span>
          </span>
          <span class="role-cell">
            <span v-for="r in u.roles" :key="r" class="tag" :class="{ accent: r === 'admin' }">{{ roleName(r) }}</span>
            <span v-if="!u.roles.length" class="muted">{{ t('users.noRole') }}</span>
          </span>
          <span class="status" :class="{ off: u.status !== 'active' }">
            <span class="dot" :class="u.status === 'active' ? 'ok' : ''" />
            {{ statusLabel(u.status) }}
          </span>
          <span class="last-seen">{{ fmtTime(u.last_login_at) }}</span>
          <ChevronRight class="row-chev" :size="16" :stroke-width="1.75" />
        </button>
        <div v-if="!users.length" class="empty">
          <span class="empty-icon"><UsersIcon :size="20" :stroke-width="1.5" /></span>
          <span class="empty-title">{{ t('users.empty') }}</span>
        </div>
      </section>
    </main>

    <NModal v-model:show="createOpen" preset="card" :bordered="false" style="width: 500px"  :title="t('users.createTitle')">
      <div class="sheet-form">
        <label class="field">
          <span>{{ t('users.username') }}</span>
          <input v-model="form.username" autocomplete="off"  :placeholder="t('users.usernamePlaceholder')" />
        </label>
        <label class="field">
          <span>{{ t('users.displayName') }}</span>
          <input v-model="form.display_name"  :placeholder="t('users.displayNamePlaceholder')" />
        </label>
        <label class="field">
          <span>{{ t('users.initialPassword') }}</span>
          <input v-model="form.password" type="password" minlength="8" autocomplete="new-password"  :placeholder="t('users.passwordPlaceholder')" />
        </label>
        <div class="field">
          <span>{{ t('users.role') }}</span>
          <div class="role-pills">
            <button
              v-for="r in roles"
              :key="r.code"
              type="button"
              class="role-pill"
              :class="{ on: form.roles.includes(r.code) }"
              @click="toggleRole(r.code, form.roles)"
            >
              {{ roleName(r.code) }}
            </button>
          </div>
          <p class="role-desc">{{ roleSummary(form.roles) || t('users.roleHint') }}</p>
        </div>
        <p v-if="createError" class="form-error">{{ createError }}</p>
      </div>
      <template #footer>
        <div class="sheet-actions">
          <button class="ghost" @click="createOpen = false">{{ t('users.cancel') }}</button>
          <button class="primary" :disabled="creating" @click="createUser">{{ creating ? t('common.saving', {}) : t('users.createAction') }}</button>
        </div>
      </template>
    </NModal>

    <NModal v-model:show="manageOpen" preset="card" :bordered="false" style="width: 480px" :title="t('users.manageTitle')">
      <div v-if="managed" class="manage">
        <div class="manage-user">
          <span class="avatar">{{ (managed.display_name || managed.username).slice(0, 1).toUpperCase() }}</span>
          <div>
            <strong>{{ managed.display_name || managed.username }}</strong>
            <span>{{ managed.username }}</span>
          </div>
          <span class="tag" :class="managed.status === 'active' ? 'ok' : ''">{{ statusLabel(managed.status) }}</span>
        </div>

        <section class="manage-section">
          <div class="section-title">{{ t('users.roleSection') }}</div>
          <div class="role-pills">
            <button
              v-for="r in roles"
              :key="r.code"
              type="button"
              class="role-pill"
              :class="{ on: managedRoles.includes(r.code) }"
              @click="toggleRole(r.code, managedRoles)"
            >
              {{ roleName(r.code) }}
            </button>
          </div>
          <p class="role-desc">{{ roleSummary(managedRoles) || t('users.roleSummaryEmpty') }}</p>
          <button class="primary save-roles" :disabled="manageBusy" @click="saveRoles">{{ t('users.saveRoles') }}</button>
        </section>

        <section class="manage-section">
          <div class="section-title">{{ t('users.loginSection') }}</div>
          <div class="setting-row">
            <div>
              <strong>{{ t('users.allowLogin') }}</strong>
              <span>{{ t('users.loginHint') }}</span>
            </div>
            <NSwitch :value="managed.status === 'active'" :disabled="manageBusy" @update:value="toggleStatus" />
          </div>
        </section>

        <section class="manage-section">
          <div class="section-title"><KeyRound :size="14" />{{ t('users.passwordSection') }}</div>
          <button v-if="!resetOpen" class="link-action" @click="resetOpen = true">{{ t('users.resetAction') }}</button>
          <div v-else class="reset-form">
            <input v-model="newPassword" type="password" minlength="8" autocomplete="new-password"  :placeholder="t('users.passwordPlaceholder')" />
            <button :disabled="manageBusy" @click="resetPassword">{{ t('users.confirmReset') }}</button>
            <button class="ghost" @click="resetOpen = false">{{ t('users.cancel') }}</button>
          </div>
        </section>

        <p v-if="manageError" class="form-error">{{ manageError }}</p>
      </div>
    </NModal>
  </div>
</template>

<style scoped>
.users {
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
.list-head {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 16px 20px 8px;
  font-size: 12px;
  font-weight: 600;
  color: var(--muted);
}
.count {
  font-family: var(--font-mono);
  font-size: 12px;
  font-weight: 400;
}
.user-row {
  display: flex;
  align-items: center;
  gap: 14px;
  width: 100%;
  min-height: 64px;
  padding: 10px 20px;
  border: 0;
  border-radius: 0;
  border-top: 1px solid var(--border);
  background: transparent;
  text-align: left;
}
.user-row:hover:not(:disabled) {
  background: var(--panel-2);
}
.avatar {
  width: 32px;
  height: 32px;
  flex: none;
  display: grid;
  place-items: center;
  border-radius: 50%;
  background: var(--raised);
  border: 1px solid var(--border);
  color: var(--text-2);
  font-weight: 600;
  font-size: 12px;
}
.user-main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.user-name {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 14px;
  font-weight: 500;
}
.user-account {
  font-size: 12.5px;
  color: var(--muted);
}
.self-tag {
  padding: 1px 5px;
  border-radius: 4px;
  background: var(--panel-2);
  color: var(--muted);
  font-size: 10.5px;
  font-weight: 400;
}
.role-cell {
  width: 110px;
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}
.muted {
  color: var(--muted);
}
.status {
  width: 62px;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12.5px;
}
.status.off {
  color: var(--muted);
}
.last-seen {
  width: 148px;
  color: var(--muted);
  font-size: 12.5px;
}
.row-chev {
  color: var(--muted);
}
.new-user {
  height: 32px;
  padding: 0 12px;
  gap: 6px;
  font-size: 12.5px;
}
.field {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.field > span,
.section-title {
  display: flex;
  align-items: center;
  gap: 5px;
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text-2);
}
.field input {
  width: 100%;
  height: 36px;
}
.sheet-form {
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.role-pills {
  display: flex;
  flex-wrap: wrap;
  gap: 7px;
}
.role-pill {
  height: 32px;
  padding: 0 13px;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: transparent;
  color: var(--text-2);
  font-size: 12.5px;
}
.role-pill:hover:not(:disabled) {
  background: var(--panel-2);
}
.role-pill.on {
  border-color: rgba(37, 99, 235, 0.45);
  background: var(--accent-soft);
  color: var(--accent);
}
.role-desc {
  min-height: 18px;
  margin: 7px 0 0;
  font-size: 12px;
  color: var(--muted);
  line-height: 1.5;
}
.form-error {
  margin: 0;
  color: var(--err);
  font-size: 12.5px;
}
.sheet-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}
.manage {
  display: flex;
  flex-direction: column;
  gap: 18px;
}
.manage-user {
  display: flex;
  align-items: center;
  gap: 10px;
}
.manage-user > div {
  display: flex;
  flex: 1;
  flex-direction: column;
  gap: 2px;
}
.manage-user strong {
  font-size: 14px;
  font-weight: 500;
}
.manage-user div span {
  font-size: 12.5px;
  color: var(--muted);
}
.manage-section {
  display: flex;
  flex-direction: column;
  gap: 9px;
  padding-top: 15px;
  border-top: 1px solid var(--border);
}
.save-roles {
  align-self: flex-start;
  height: 30px;
  margin-top: 2px;
  padding: 0 12px;
  font-size: 12.5px;
}
.setting-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
}
.setting-row > div {
  display: flex;
  flex-direction: column;
  gap: 3px;
}
.setting-row strong {
  font-size: 13px;
  font-weight: 500;
}
.setting-row span {
  font-size: 12px;
  color: var(--muted);
}
.link-action {
  align-self: flex-start;
  height: auto;
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--accent);
  font-size: 12.5px;
}
.reset-form {
  display: flex;
  gap: 8px;
}
.reset-form input {
  flex: 1;
  height: 32px;
}
@media (max-width: 1100px) {
  .last-seen {
    display: none;
  }
  .role-cell {
    width: 90px;
  }
}
</style>
