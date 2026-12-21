<script setup lang="ts">
// 统一登录 / 初始化门卡（v3）：原先监控页、中心视图、编辑器各有一份，现在由 App 外壳渲染。
import { onMounted, reactive, ref } from 'vue'
import { ArrowRight, Languages, LockKeyhole, User } from '@lucide/vue'
import { useI18n } from '../i18n'
import { HttpError, request } from './http'
import { friendlyError } from './errors'
import { bootstrap, endSession, session, login as doLogin } from './auth'

const props = defineProps<{ mode: 'site' | 'center' }>()
const appVersion = __APP_VERSION__
const { t, locale, toggle } = useI18n()

const busy = ref(false)
const msg = ref('')
const setupMode = ref(false)
const loginForm = reactive({ username: 'admin', password: '' })
const setupForm = reactive({
  siteCode: 'site-001',
  siteName: '一号现场',
  admin: 'admin',
  password: '',
  token: '',
})

async function checkInitStatus() {
  try {
    const data = await request<{ initialized: boolean }>('/auth/status', {}, false)
    if (data.initialized === false) setupMode.value = true
  } catch {
    /* 后端不可达时保持登录表单 */
  }
}

async function login() {
  if (busy.value || session.ending) return
  busy.value = true
  msg.value = ''
  try {
    await doLogin(loginForm.username, loginForm.password)
  } catch (e) {
    // 不在登录失败时自动 bootstrap：未初始化走显式设置向导
    msg.value = e instanceof HttpError && e.status === 401
      ? t('monitor.badCreds') : t('monitor.loginFail', { err: friendlyError(e) })
  } finally {
    busy.value = false
  }
}

async function runSetup() {
  if (busy.value || session.ending || !setupForm.token.trim()) return
  busy.value = true
  msg.value = ''
  try {
    if (props.mode === 'center') {
      // center 初始化不创建现场 Site（后端 center 分支会跳过）
      await bootstrap(setupForm.admin, setupForm.password, 'center', 'HQ', setupForm.token)
    } else {
      await bootstrap(setupForm.admin, setupForm.password, setupForm.siteCode, setupForm.siteName, setupForm.token)
    }
    setupMode.value = false
    loginForm.username = setupForm.admin
    setupForm.token = ''
    await doLogin(setupForm.admin, setupForm.password)
  } catch (e) {
    msg.value = t('monitor.initFail', { err: friendlyError(e) })
  } finally {
    busy.value = false
  }
}

onMounted(checkInitStatus)
</script>

<template>
  <div class="gate">
    <section class="gate-art" aria-hidden="true">
      <div class="art-brand">
        <span class="mark">
          <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <circle cx="6" cy="6" r="2.2" /><circle cx="18" cy="18" r="2.2" /><path d="M8.2 6H14a4 4 0 0 1 0 8h-4a4 4 0 0 0 0 8" transform="translate(0 -2)" />
          </svg>
        </span>
        <span class="art-name">RCS-Web</span>
      </div>

      <svg class="art-map" viewBox="0 0 520 420" preserveAspectRatio="xMidYMid meet">
        <defs>
          <pattern id="grid" width="26" height="26" patternUnits="userSpaceOnUse">
            <path d="M26 0H0V26" fill="none" stroke="rgba(17,24,39,0.06)" stroke-width="1" />
          </pattern>
        </defs>
        <rect width="520" height="420" fill="url(#grid)" />
        <g fill="none" stroke="#a3abb6" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M60 80H460V340H60Z" />
          <path d="M60 210H460M200 80V340M330 80V210M330 210l60 130" />
          <path d="M200 210l-70 130" />
        </g>
        <path class="route" d="M60 340H130l70-130h130V80h130" fill="none" stroke="#2563eb" stroke-width="3" stroke-linecap="round" stroke-linejoin="round" />
        <g fill="#ffffff" stroke="#6b7480" stroke-width="2">
          <circle cx="60" cy="80" r="5" /><circle cx="200" cy="80" r="5" /><circle cx="330" cy="80" r="5" /><circle cx="460" cy="80" r="5" />
          <circle cx="60" cy="210" r="5" /><circle cx="200" cy="210" r="5" /><circle cx="330" cy="210" r="5" /><circle cx="460" cy="210" r="5" />
          <circle cx="60" cy="340" r="5" /><circle cx="130" cy="340" r="5" /><circle cx="200" cy="340" r="5" /><circle cx="390" cy="340" r="5" /><circle cx="460" cy="340" r="5" />
        </g>
        <g>
          <rect x="446" y="66" width="28" height="28" rx="6" fill="#ffffff" stroke="#d48806" stroke-width="2" />
          <path d="M453 80h14M460 73v14" stroke="#d48806" stroke-width="2" stroke-linecap="round" />
        </g>
        <g class="vehicle">
          <rect x="318" y="134" width="24" height="16" rx="4" fill="#2563eb" />
          <rect x="336" y="138" width="4" height="8" rx="1.5" fill="#ffffff" opacity="0.85" />
        </g>
        <g>
          <rect x="88" y="332" width="24" height="16" rx="4" fill="#15803d" />
          <rect x="106" y="336" width="4" height="8" rx="1.5" fill="#ffffff" opacity="0.85" />
        </g>
      </svg>

      <ul class="art-legend">
        <li><span class="dot accent" />{{ locale === 'zh' ? '执行中' : 'Running' }}</li>
        <li><span class="dot ok" />{{ locale === 'zh' ? '空闲' : 'Idle' }}</li>
        <li><span class="sq" />{{ locale === 'zh' ? '库位' : 'Location' }}</li>
      </ul>
    </section>

    <section class="gate-form-side">
      <button class="ghost lang" :title="locale === 'zh' ? 'Switch to English' : '切换到中文'" @click="toggle">
        <Languages :size="15" :stroke-width="1.75" />
        {{ locale === 'zh' ? 'English' : '中文' }}
      </button>

      <div class="form-wrap">
        <p class="eyebrow">{{ props.mode === 'center' ? t('shell.hq') : t('shell.site') }}</p>
        <h1>{{ setupMode ? t('gate.setupTitle') : t('gate.title') }}</h1>
        <p class="lead">
          {{ setupMode ? t('gate.setupLead') : props.mode === 'center' ? t('gate.hqLead') : t('gate.lead') }}
        </p>

        <form v-if="setupMode" class="fields" @submit.prevent="runSetup">
          <template v-if="props.mode === 'site'">
            <div class="row2">
              <label>
                <span>{{ t('gate.siteCode') }}</span>
                <input v-model="setupForm.siteCode" />
              </label>
              <label>
                <span>{{ t('gate.siteName') }}</span>
                <input v-model="setupForm.siteName" />
              </label>
            </div>
          </template>
          <label>
            <span>{{ t('gate.adminUser') }}</span>
            <input v-model="setupForm.admin" autocomplete="username" />
          </label>
          <label>
            <span>{{ t('gate.adminPass') }}</span>
            <input v-model="setupForm.password" type="password" minlength="8" autocomplete="new-password" />
          </label>
          <label>
            <span>{{ t('gate.bootstrapToken') }}</span>
            <input v-model="setupForm.token" type="password" required autocomplete="off" />
          </label>
          <button class="primary submit" type="submit" :disabled="busy || !setupForm.password || !setupForm.token.trim()">
            {{ props.mode === 'center' ? t('gate.setupCenter') : t('gate.setupBtn') }}
          </button>
        </form>

        <form v-else class="fields" @submit.prevent="login">
          <label>
            <span>{{ t('gate.username') }}</span>
            <div class="with-icon">
              <User :size="16" :stroke-width="1.75" />
              <input v-model="loginForm.username" :placeholder="t('gate.username')" autocomplete="username" />
            </div>
          </label>
          <label>
            <span>{{ t('gate.password') }}</span>
            <div class="with-icon">
              <LockKeyhole :size="16" :stroke-width="1.75" />
              <input
                v-model="loginForm.password"
                type="password"
                :placeholder="t('gate.password')"
                autocomplete="current-password"
                autofocus
              />
            </div>
          </label>
          <button class="primary submit" type="submit" :disabled="busy || session.ending">
            {{ busy ? t('gate.signingIn') : t('common.login') }}
            <ArrowRight v-if="!busy" :size="16" :stroke-width="2" />
          </button>
        </form>

        <div v-if="session.logoutUnconfirmed && !session.ending" class="gate-msg" role="alert">
          {{ t('gate.logoutPending') }}
          <button :disabled="busy" @click="endSession">{{ t('gate.retryLogout') }}</button>
        </div>
        <p v-if="msg" class="gate-msg" role="alert">{{ msg }}</p>
      </div>

      <p class="foot">v{{ appVersion }}</p>
    </section>
  </div>
</template>

<style scoped>
.gate {
  height: 100%;
  display: grid;
  grid-template-columns: minmax(0, 1.1fr) minmax(420px, 1fr);
  background: var(--panel);
}

/* ---- 左：路网示意 ---- */
.gate-art {
  position: relative;
  display: flex;
  flex-direction: column;
  padding: 32px 40px;
  background: var(--panel-2);
  border-right: 1px solid var(--border);
  overflow: hidden;
}
.art-brand {
  display: flex;
  align-items: center;
  gap: 10px;
}
.mark {
  width: 30px;
  height: 30px;
  display: grid;
  place-items: center;
  border-radius: 8px;
  background: var(--text);
  color: #ffffff;
}
.art-name {
  font-size: 16px;
  font-weight: 600;
  color: var(--text);
}
.art-map {
  flex: 1;
  min-height: 0;
  width: 100%;
  max-width: 620px;
  margin: 24px auto;
}
.route {
  stroke-dasharray: 900;
  stroke-dashoffset: 900;
  animation: draw 1.6s var(--ease) 0.2s forwards;
}
@keyframes draw {
  to { stroke-dashoffset: 0; }
}
.art-legend {
  display: flex;
  gap: 20px;
  margin: 0;
  padding: 0;
  list-style: none;
  font-size: 12px;
  color: var(--muted);
}
.art-legend li {
  display: flex;
  align-items: center;
  gap: 6px;
}
.sq {
  width: 9px;
  height: 9px;
  border-radius: 2px;
  border: 1.5px solid #d48806;
}

/* ---- 右：表单 ---- */
.gate-form-side {
  position: relative;
  display: flex;
  flex-direction: column;
  justify-content: center;
  padding: 32px 48px;
}
.lang {
  position: absolute;
  top: 24px;
  right: 24px;
}
.form-wrap {
  width: 100%;
  max-width: 360px;
  margin: 0 auto;
}
.eyebrow {
  margin: 0 0 8px;
  font-size: 13px;
  color: var(--muted);
}
h1 {
  margin: 0;
  font-size: 26px;
  font-weight: 600;
  letter-spacing: -0.01em;
}
.lead {
  margin: 8px 0 28px;
  font-size: 14px;
  color: var(--text-2);
}
.fields {
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.fields label {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.fields label > span {
  font-size: 13px;
  font-weight: 500;
  color: var(--text-2);
}
.fields input {
  width: 100%;
  height: 40px;
  font-size: 14px;
}
.row2 {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 12px;
}
.with-icon {
  position: relative;
}
.with-icon svg {
  position: absolute;
  left: 12px;
  top: 50%;
  transform: translateY(-50%);
  color: var(--muted);
  pointer-events: none;
}
.with-icon input {
  padding-left: 38px;
}
.submit {
  height: 42px;
  margin-top: 8px;
  font-size: 14px;
}
.gate-msg {
  margin: 16px 0 0;
  padding: 10px 12px;
  border-radius: var(--radius-sm);
  background: var(--err-soft);
  color: var(--err);
  font-size: 13px;
}
.foot {
  position: absolute;
  bottom: 20px;
  left: 48px;
  margin: 0;
  font-size: 12px;
  color: var(--muted);
}

@media (max-width: 900px) {
  .gate {
    grid-template-columns: 1fr;
  }
  .gate-art {
    display: none;
  }
  .gate-form-side {
    padding: 24px 16px;
  }
}
</style>
