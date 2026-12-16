<script setup>
// 独立认证入口：未登录时整页接管，登录后由 App.vue 切到控制台。
// 三条路径：账号口令登录 / 自助注册（仅 analyst）/ API 凭据与访客（兼容未启用鉴权的演示环境）。
import { ref } from 'vue'
import { login, register, useStaticToken, fetchMe } from '../auth'
import { theme, toggleTheme } from '../theme'

const emit = defineEmits(['entered'])

const mode = ref('login')
const username = ref('')
const password = ref('')
const confirm = ref('')
const busy = ref(false)
const msg = ref('')
const showToken = ref(false)
const apiToken = ref('')

const FEATURES = [
  { no: '01', title: '确定性语义层', desc: '白名单算子 + 口径防篡改，敢答且答错为 0' },
  { no: '02', title: '六 Agent 编排', desc: '从归因下钻到建议动作，每一步可追溯' },
  { no: '03', title: 'HITL 决策闭环', desc: '告警、工单、人工复核与留痕都在一处' },
]

function switchMode(m) {
  mode.value = m
  msg.value = ''
}

async function submit() {
  msg.value = ''
  if (!username.value.trim() || !password.value) { msg.value = '请填写用户名与口令'; return }
  if (mode.value === 'register') {
    if (password.value !== confirm.value) { msg.value = '两次输入的口令不一致'; return }
    if (password.value.length < 8 || !/[A-Za-z]/.test(password.value) || !/\d/.test(password.value)) {
      msg.value = '口令至少 8 位，且须同时包含字母和数字'
      return
    }
  }
  busy.value = true
  try {
    if (mode.value === 'login') await login(username.value.trim(), password.value)
    else await register(username.value.trim(), password.value)
    emit('entered')
  } catch (e) {
    msg.value = e.message || String(e)
  } finally {
    busy.value = false
  }
}

async function applyToken() {
  msg.value = ''
  if (!apiToken.value.trim()) { msg.value = '请粘贴 API 凭据'; return }
  busy.value = true
  try {
    const u = await useStaticToken(apiToken.value)
    if (u) { apiToken.value = ''; emit('entered') }
    else msg.value = '凭据无效'
  } catch (e) {
    msg.value = e.message || String(e)
  } finally {
    busy.value = false
  }
}

/** 未配置任何凭据时后端按默认角色放行，这里给一个显式的「演示进入」而不是把登录框藏掉。 */
async function guestEnter() {
  msg.value = ''
  busy.value = true
  try {
    const me = await fetchMe()
    if (me && me.source === 'default') emit('entered')
    else msg.value = '后端已启用鉴权，请登录或使用 API 凭据'
  } catch {
    msg.value = '无法连接后端，请确认服务已启动'
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <div class="gate">
    <button class="theme-toggle" type="button"
            :title="theme === 'dark' ? '切换到纸墨浅色' : '切换到曜石深色'"
            @click="toggleTheme()">{{ theme === 'dark' ? '☀' : '☾' }}</button>
    <section class="story">
      <div class="story-top">
        <div class="mark" aria-hidden="true"><span></span><span></span><span></span></div>
        <div>
          <span class="kicker">Metric Guard / NL2SQL</span>
          <p class="story-title">多 Agent 协作数据分析</p>
        </div>
      </div>

      <div class="story-main">
        <div class="orbit" aria-hidden="true"><i></i><i></i><i></i><b></b></div>
        <h1>让每一次「为什么」<br />都有可审计的答案。</h1>
        <p class="lede">不是又一个 SQL 生成器：口径先认证、归因可追溯、决策能闭环。</p>
        <div class="features">
          <div v-for="f in FEATURES" :key="f.no" class="feature">
            <span class="f-no">{{ f.no }}</span>
            <div><b>{{ f.title }}</b><small>{{ f.desc }}</small></div>
          </div>
        </div>
      </div>

      <div class="story-foot">
        <span>DETERMINISTIC · TRACEABLE · ACCOUNTABLE</span>
        <span>THESIS DEMO / V1.0</span>
      </div>
    </section>

    <section class="form-side">
      <div class="form-card">
        <span class="kicker">{{ mode === 'login' ? 'Secure Access' : 'New Account' }}</span>
        <h2>{{ mode === 'login' ? '登录控制台' : '注册账号' }}</h2>
        <p class="form-sub">
          {{ mode === 'login' ? '使用用户名与口令进入工作空间。' : '注册即获得 analyst 角色；管理员账号由系统管理员创建。' }}
        </p>

        <div class="seg">
          <button :class="{ active: mode === 'login' }" @click="switchMode('login')">账号登录</button>
          <button :class="{ active: mode === 'register' }" @click="switchMode('register')">注册账号</button>
        </div>

        <form @submit.prevent="submit">
          <label>
            <span>用户名</span>
            <input v-model="username" autocomplete="username" maxlength="32"
                   placeholder="2~32 位字母 / 数字 / . _ -" />
          </label>
          <label>
            <span>口令</span>
            <input v-model="password" type="password" autocomplete="current-password"
                   placeholder="至少 8 位，含字母和数字" />
          </label>
          <label v-if="mode === 'register'">
            <span>确认口令</span>
            <input v-model="confirm" type="password" autocomplete="new-password" placeholder="再输入一次" />
          </label>

          <p v-if="msg" class="msg">{{ msg }}</p>
          <button class="primary" :disabled="busy">
            {{ busy ? '请稍候…' : (mode === 'login' ? '登录并进入 →' : '注册并进入 →') }}
          </button>
        </form>

        <div class="divider"><span>或</span></div>
        <button class="alt" @click="showToken = !showToken">
          {{ showToken ? '收起 API 凭据' : '使用 API 凭据' }}
        </button>
        <div v-if="showToken" class="token-row">
          <input v-model="apiToken" placeholder="粘贴 SQLPA_API_TOKENS 静态凭据"
                 @keyup.enter="applyToken()" />
          <button class="alt small" :disabled="busy" @click="applyToken()">进入</button>
        </div>

        <button class="guest" :disabled="busy" @click="guestEnter()">
          以访客身份进入 <small>（仅后端未启用鉴权时可用）</small>
        </button>
        <p class="fineprint">本地演示未配置账号？可先以访客进入，或注册一个 analyst 账号。</p>
      </div>
    </section>
  </div>
</template>

<style scoped>
.gate { position: relative; min-height: 100vh; display: grid; grid-template-columns: minmax(0, 1.06fr) minmax(0, .94fr);
        background: var(--bg); }
.theme-toggle { position: fixed; top: 20px; right: 22px; z-index: 5; width: 34px; height: 34px;
                border: 1px solid var(--border); border-radius: 9px; background: var(--surface);
                color: var(--text-muted); font-size: 15px; display: grid; place-items: center; }
.theme-toggle:hover { color: var(--brand-2); border-color: var(--brand); }

/* ---- 左侧：研究简报式叙事 ---- */
.story { position: relative; display: flex; flex-direction: column; justify-content: space-between;
         padding: 44px 56px 34px; overflow: hidden; border-right: 1px solid var(--border);
         background:
           radial-gradient(620px 420px at 88% 4%, rgba(var(--brand-rgb), .14), transparent 64%),
           linear-gradient(158deg, var(--surface), var(--surface-muted) 72%, var(--bg-soft)); }
.story::before { content: ''; position: absolute; inset: 26px; pointer-events: none;
                 border: 1px solid var(--border); border-radius: 2px; opacity: .55; }
.story-top, .story-main, .story-foot { position: relative; z-index: 1; }
.story-top { display: flex; align-items: center; gap: 13px; }
.mark { width: 34px; height: 34px; flex: none; border: 1px solid var(--border-strong);
        border-radius: 9px; background: var(--surface); display: flex; flex-direction: row;
        align-items: flex-end; justify-content: center; gap: 3px; padding: 0 0 9px;
        box-shadow: var(--shadow); }
.mark span { display: block; width: 3px; border-radius: 1px; background: var(--brand); }
.mark span:nth-child(1) { height: 7px; opacity: .45; }
.mark span:nth-child(2) { height: 12px; opacity: .72; }
.mark span:nth-child(3) { height: 16px; }
.story-title { margin: 4px 0 0; font-size: 12px; color: var(--text-muted); letter-spacing: .04em; }

.story-main { max-width: 540px; margin: 0 auto; padding: 4vh 0; width: 100%; }
.orbit { position: relative; width: 96px; height: 96px; margin-bottom: 26px; }
.orbit i { position: absolute; inset: 0; border: 1px solid rgba(var(--brand-rgb), .24);
           border-radius: 50%; }
.orbit i:nth-child(2) { inset: 15px; border-color: rgba(var(--brand-rgb), .38); }
.orbit i:nth-child(3) { inset: 31px; border-color: rgba(var(--brand-rgb), .55); }
.orbit b { position: absolute; left: 42px; top: 42px; width: 12px; height: 12px;
           border-radius: 50%; background: var(--brand); }
.story-main h1 { margin: 0; font-family: var(--serif); font-weight: 700;
                 font-size: clamp(34px, 4.2vw, 54px); line-height: 1.22; letter-spacing: -.015em; }
.lede { margin: 18px 0 30px; color: var(--text-muted); font-size: 14px; line-height: 1.85; max-width: 38ch; }
.features { border-top: 1px solid var(--border); }
.feature { display: grid; grid-template-columns: 40px 1fr; gap: 8px; align-items: start;
           padding: 13px 0; border-bottom: 1px solid var(--border); }
.f-no { font-family: var(--mono); font-size: 10.5px; color: var(--brand); padding-top: 3px; letter-spacing: .06em; }
.feature div { display: flex; flex-direction: column; gap: 3px; }
.feature b { font-size: 13.5px; font-weight: 650; color: var(--text); }
.feature small { color: var(--text-muted); font-size: 12px; line-height: 1.5; }
.story-foot { display: flex; justify-content: space-between; gap: 12px; flex-wrap: wrap;
              font-family: var(--mono); font-size: 9.5px; letter-spacing: .12em; color: var(--text-muted); }

/* ---- 右侧：登录表单 ---- */
.form-side { display: grid; place-items: center; padding: 48px 28px; background: var(--bg); }
.form-card { width: 100%; max-width: 392px; padding: 30px 30px 26px; background: var(--surface);
             border: 1px solid var(--border); border-radius: var(--radius);
             box-shadow: var(--shadow-lg); position: relative; }
.form-card::before { content: ''; position: absolute; top: 0; left: 26px; right: 26px; height: 2px;
                     background: linear-gradient(90deg, var(--brand), transparent 70%); opacity: .6; }
.form-card h2 { margin: 10px 0 7px; font-family: var(--serif); font-size: 27px; font-weight: 700;
                letter-spacing: -.01em; }
.form-sub { margin: 0 0 22px; color: var(--text-muted); font-size: 12.5px; line-height: 1.65; }
.seg { display: flex; gap: 3px; padding: 3px; margin-bottom: 20px;
       border: 1px solid var(--border); border-radius: 10px; background: var(--surface-muted); }
.seg button { flex: 1; border: none; background: transparent; color: var(--text-muted);
              padding: 8px 0; border-radius: 7px; font-size: 12.5px; font-weight: 600; }
.seg button.active { background: var(--surface); color: var(--text); box-shadow: var(--shadow); }
form { display: flex; flex-direction: column; gap: 14px; }
label { display: flex; flex-direction: column; gap: 6px; }
label span { font-size: 11.5px; color: var(--text-muted); letter-spacing: .02em; }
input { width: 100%; padding: 11px 13px; border-radius: 10px; border: 1px solid var(--border);
        background: var(--surface); color: var(--text); font-size: 13.5px; outline: none;
        transition: border-color .16s, box-shadow .16s; }
input::placeholder { color: var(--text-muted); opacity: .7; }
input:focus { border-color: var(--brand); box-shadow: 0 0 0 3px rgba(var(--brand-rgb), .14); }
.primary { margin-top: 4px; padding: 12px 18px; border: 1px solid transparent;
           border-radius: 10px; color: var(--on-brand); font-size: 13.5px; font-weight: 700;
           background: var(--brand); box-shadow: 0 14px 28px -20px rgba(var(--brand-rgb), .9);
           transition: transform .15s, filter .15s; }
.primary:hover:not(:disabled) { transform: translateY(-1px); filter: brightness(.95); }
:root[data-theme='dark'] .primary:hover:not(:disabled) { filter: brightness(1.08); }
.primary:disabled { opacity: .55; cursor: not-allowed; }
.msg { margin: 0; padding: 9px 12px; border-radius: 8px; font-size: 12.5px;
       color: var(--danger); background: var(--danger-soft);
       border-left: 2px solid var(--danger); }
.msg.ok { color: var(--ok); background: var(--ok-soft); border-left-color: var(--ok); }
.divider { display: flex; align-items: center; gap: 12px; margin: 20px 0 13px;
           color: var(--text-muted); font-size: 10.5px; font-family: var(--mono); letter-spacing: .08em; }
.divider::before, .divider::after { content: ''; flex: 1; height: 1px; background: var(--border); }
.alt { width: 100%; padding: 10px; border: 1px solid var(--border); border-radius: 9px;
       background: var(--surface-muted); color: var(--text-muted); font-size: 12px; font-weight: 600;
       transition: .15s; }
.alt:hover { border-color: var(--border-strong); color: var(--text); }
.alt.small { width: auto; padding: 10px 16px; }
.token-row { display: flex; gap: 8px; margin-top: 10px; }
.guest { width: 100%; margin-top: 14px; padding: 9px; border: none; background: transparent;
         color: var(--brand-2); font-size: 12px; font-weight: 600; }
.guest small { color: var(--text-muted); font-weight: 400; }
.guest:hover { color: var(--text); }
.guest:disabled { opacity: .5; cursor: not-allowed; }
.fineprint { margin: 16px 0 0; color: var(--text-muted); font-size: 10.5px; line-height: 1.65; }

@media (max-width: 900px) {
  .gate { grid-template-columns: 1fr; }
  .story { display: none; }
  .form-side { padding: 44px 18px; }
}
</style>
