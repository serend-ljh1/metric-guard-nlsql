<script setup>
import { computed, defineAsyncComponent, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import AgentPanel from './components/AgentPanel.vue'
import AuthGate from './components/AuthGate.vue'
import ChartsBoard from './components/ChartsBoard.vue'
import CommandPalette from './components/CommandPalette.vue'
import SessionMemory from './components/SessionMemory.vue'
import WatchBoard from './components/WatchBoard.vue'
import DecisionCard from './components/DecisionCard.vue'
import DataLineageCard from './components/DataLineageCard.vue'
// 非首屏 tab 组件异步拆分（Vite 自动 code-split）：分析台首屏不再携带这些代码，
// 切到对应 tab 时才按需加载。
const GovernanceBoard = defineAsyncComponent(() => import('./components/GovernanceBoard.vue'))
const MetricCenter = defineAsyncComponent(() => import('./components/MetricCenter.vue'))
const MyWorkspace = defineAsyncComponent(() => import('./components/MyWorkspace.vue'))
const AdminCenter = defineAsyncComponent(() => import('./components/AdminCenter.vue'))
import { reduceAgents, lastError } from './sse'
import { downloadShareCard } from './shareCard'
import { authUser, authHeaders, fetchMe, logout, logoutAll } from './auth'
import { theme, toggleTheme } from './theme'
import { showToast, toastMsg } from './toast'
import { copyToClipboard } from './clipboard'
import { buildHash, parseHash } from './urlState'

// 认证门：登录/注册独立成页，只有拿到身份（或显式选访客）才进入控制台。
const entered = ref(false)
function onEntered() { entered.value = true; error.value = '' }

// 初始 URL hash（#/view?q=...）：刷新/分享链接保留当前页签与问题
const initialUrl = parseHash(typeof window !== 'undefined' ? window.location.hash : '')
// ---- 顶部视图切换：分析台 / 治理 / 指标中心 / 工作台 / 系统管理（admin） ----
const view = ref(initialUrl.view || 'analyze')

// 收藏"复跑"：把收藏的问题回填到分析台并切过去（收藏若不指回分析，就只是文本摆设）
function onReuse(q) { question.value = q; view.value = 'analyze' }

// 同步取数（不走 Agent）：口径内直接编译执行，给"只要数不要归因"的场景用；
// CSV 走附件流端点，服务端不落盘，与分析报告的文件导出互补。
const syncBusy = ref(false)
const syncResult = ref(null)
const syncMsg = ref('')

function syncBody() {
  return { question: question.value || '', history: [] }
}

async function runSyncQuery() {
  syncBusy.value = true
  syncMsg.value = ''
  syncResult.value = null
  try {
    const r = await fetch('/api/query', {
      method: 'POST',
      headers: authHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify(syncBody()),
    })
    const j = await r.json().catch(() => ({}))
    if (!r.ok) throw new Error(j.detail || ('HTTP ' + r.status))
    syncResult.value = j
  } catch (e) {
    syncMsg.value = e.message || String(e)
  } finally {
    syncBusy.value = false
  }
}

async function downloadCsv() {
  syncMsg.value = ''
  try {
    const r = await fetch('/api/query/csv', {
      method: 'POST',
      headers: authHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify(syncBody()),
    })
    if (!r.ok) {
      const j = await r.json().catch(() => ({}))
      throw new Error(j.detail || ('HTTP ' + r.status))
    }
    const blob = await r.blob()
    const cd = r.headers.get('Content-Disposition') || ''
    const m = /filename="?([^";]+)"?/.exec(cd)
    const a = document.createElement('a')
    a.href = URL.createObjectURL(blob)
    a.download = m ? m[1] : 'query.csv'
    document.body.appendChild(a)
    a.click()
    a.remove()
    URL.revokeObjectURL(a.href)
    syncMsg.value = `已下载 ${r.headers.get('X-Result-Rows') || 0} 行 CSV`
    showToast('CSV 已下载')
  } catch (e) {
    syncMsg.value = e.message || String(e)
  }
}

// ---- 登录态（身份只来自凭据；登录/注册已移到独立入口页）----
onMounted(async () => {
  await fetchMe()
  // 本地已有有效会话或静态凭据 → 直接进入；否则交给 AuthGate 选择登录/注册/访客。
  const src = authUser.value && authUser.value.source
  if (src === 'session' || src === 'static') entered.value = true
  if (view.value === 'admin' && !(authUser.value && authUser.value.role === 'admin')) {
    view.value = 'analyze'
  }
  window.addEventListener('hashchange', syncFromHash)
  document.addEventListener('mousedown', onDocPointer)
  document.addEventListener('keydown', onDocKey)
})
onBeforeUnmount(() => {
  window.removeEventListener('hashchange', syncFromHash)
  document.removeEventListener('mousedown', onDocPointer)
  document.removeEventListener('keydown', onDocKey)
})

function identityText() {
  const u = authUser.value
  if (!u) return '未登录'
  if (u.source === 'session') return `${u.username}（${u.role}）`
  if (u.username && u.username.startsWith('token:')) return `凭据 ${u.username.slice(6)}（${u.role}）`
  return `访客 · ${u.role}`
}

async function doLogout() {
  userOpen.value = false
  await logout()
  await fetchMe()
  entered.value = false
  view.value = 'analyze'
}

// 登出所有设备：撤销该用户名下全部会话（含本次）；失败也清本地状态回到登录页
async function doLogoutAll() {
  userOpen.value = false
  try { await logoutAll() } catch (e) { error.value = e.message || String(e) }
  await fetchMe()
  entered.value = false
  view.value = 'analyze'
}

// ---- 提问输入 ----
const question = ref(initialUrl.question || '2018年6月 GMV 为什么比上月跌？')
const running = ref(false)
const error = ref('')
// 会话级 Agent 记忆：页面上持有一个 session_id，跨轮复用后端的工作记忆
const sessionId = ref('session-' + Math.random().toString(36).slice(2, 10))
const memRefresh = ref(0)
const paletteOpen = ref(false)
function onPaletteClose(arg) {
  if (arg && arg.toggle) paletteOpen.value = !paletteOpen.value
  else paletteOpen.value = false
}
function onPaletteQuestion(q) { question.value = q; view.value = 'analyze' }
function onPaletteTab(v) {
  if (v === 'admin' && !(authUser.value && authUser.value.role === 'admin')) {
    showToast('系统管理仅管理员可见')
    return
  }
  view.value = v
}

// ---- URL hash 与页签/问题双向同步（刷新不丢状态） ----
function syncFromHash() {
  const st = parseHash(window.location.hash)
  const nextView = st.view || 'analyze'
  if (nextView === 'admin' && !(authUser.value && authUser.value.role === 'admin')) {
    view.value = 'analyze'
  } else {
    view.value = nextView
  }
  if (st.question && st.question !== question.value) question.value = st.question
}
watch([view, question], () => {
  if (typeof window === 'undefined') return
  const next = buildHash(view.value, question.value)
  if (window.location.hash !== next) window.history.replaceState(null, '', next)
})

// ---- 顶栏账号菜单：点击外部/Esc 关闭，打开时把焦点移到首个操作；关闭可还原焦点 ----
const userOpen = ref(false)
const userPopEl = ref(null)
const userBtnEl = ref(null)
function toggleUserMenu() {
  userOpen.value = !userOpen.value
  if (userOpen.value) nextTick(() => userPopEl.value?.querySelector('button')?.focus())
}
function closeUserMenu(refocus = false) {
  if (!userOpen.value) return
  userOpen.value = false
  if (refocus) userBtnEl.value?.focus()
}
function onDocPointer(e) {
  if (userOpen.value && userPopEl.value && !userPopEl.value.contains(e.target)) userOpen.value = false
}
function onDocKey(e) {
  if (e.key === 'Escape' && userOpen.value) { e.preventDefault(); closeUserMenu(true) }
}
function onDrillReuse(d) {
  question.value = d.path_desc ? `沿 ${d.path_desc} 继续下钻` : '继续下钻'
  view.value = 'analyze'
}

// ---- 流式事件收集 ----
const events = ref([])                 // 原始 SSE 事件（面板 + 时间线用）
const agents = ref([])                 // 归并后的 Agent 卡片（start/done 生命周期）
const final = ref(null)                // 最终聚合（结论/依据/决策/chart）
const streaming = ref(false)
// 口径待确认（HITL 前置）：LLM 推断的口径需要用户确认后才拉数归因
const confirmState = ref(null)         // { confirm_id, proposed, candidates }
const selectedMetric = ref('')

// ---- 结论摘要（结论先行）：只读 final 现有字段，不改后端契约 ----
const copied = ref('')
const resultSummary = computed(() => final.value?.chart?.summary || {})
const hasVerdict = computed(() => resultSummary.value
  && resultSummary.value.change_pct !== undefined && resultSummary.value.change_pct !== null)
const changePctNum = computed(() => Number(resultSummary.value.change_pct || 0) * 100)
const changeDown = computed(() => changePctNum.value < 0)
const changePctText = computed(() => {
  const n = changePctNum.value
  return (n > 0 ? '+' : n < 0 ? '−' : '') + Math.abs(n).toFixed(1) + '%'
})
const metricLabel = computed(() =>
  final.value?.metric_name || resultSummary.value.metric_name || '核心指标')
function fmtNum(v) {
  const n = Number(v)
  if (!Number.isFinite(n)) return '—'
  const a = Math.abs(n)
  if (a >= 1e8) return (n / 1e8).toFixed(2) + ' 亿'
  if (a >= 1e4) return (n / 1e4).toFixed(a >= 1e6 ? 0 : 1) + ' 万'
  if (a >= 100) return n.toLocaleString('zh-CN', { maximumFractionDigits: 0 })
  if (a >= 1) return n.toFixed(1)
  return n.toFixed(2)
}
function avatarText() {
  const t = identityText()
  if (t.startsWith('访客')) return '访'
  const m = /[A-Za-z0-9\u4e00-\u9fa5]/.exec(t || '')
  return m ? m[0].toUpperCase() : '·'
}
async function copyText(text, key) {
  const s = String(text || '')
  if (!s) return
  const ok = await copyToClipboard(s)
  if (!ok) {
    showToast('复制失败，请手动选择文本')
    return
  }
  copied.value = key
  showToast(key === 'report' ? '报告 Markdown 已复制' : '诊断结论已复制')
  setTimeout(() => { if (copied.value === key) copied.value = '' }, 1600)
}

function shareCard() {
  if (!final.value?.chart) return
  downloadShareCard(final.value)
  showToast('分享图卡 PNG 已导出')
}

const SAMPLE = [
  '2018年6月 GMV 为什么比上月跌？',
  '那 state 的 SP 呢？',   // 追问：靠会话记忆续下钻
  '2018年6月 GMV 下滑主要出在哪个州？',
  '2018年5月 GMV 高光，但运费涨了，是订单少了还是客单价低了？',
]

function useSample(q) { question.value = q }

let abortCtrl = null
function stopAnalysis() {
  if (abortCtrl) abortCtrl.abort()
}
function retryAnalysis() {
  if (running.value || !question.value.trim()) return
  runAnalysis()
}

async function runAnalysis(confirmId) {
  if (!question.value.trim()) return
  // 新请求先中止上一轮未结束的流（避免两个 SSE 同时往页面写事件）
  if (abortCtrl) abortCtrl.abort()
  const ctrl = new AbortController()
  abortCtrl = ctrl
  running.value = true
  streaming.value = true
  error.value = ''
  events.value = []
  agents.value = []
  final.value = null
  confirmState.value = null

  try {
    // 后端 /api/analyze/stream 是 SSE（text/event-stream），用 fetch 读流逐行解析。
    const body = { question: question.value, role: 'analyst', session_id: sessionId.value }
    // 确认口径后重跑：携带**落库的 confirm_id**，后端按该记录的口径逐字执行
    if (confirmId) body.confirm_id = confirmId
    const resp = await fetch('/api/analyze/stream', {
      method: 'POST',
      headers: authHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify(body),
      signal: ctrl.signal,
    })
    if (!resp.ok || !resp.body) throw new Error('流式请求失败 HTTP ' + resp.status)

    const reader = resp.body.getReader()
    const decoder = new TextDecoder('utf-8')
    let buf = ''
    // 记录最后一帧的最终载荷（done 事件里带 conclusion/decision/chart）
    let lastDone = null

    // 逐块读取流直到 reader 报 done（for(;;) 避免 lint 的 no-constant-condition）
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      if (ctrl.signal.aborted) break
      buf += decoder.decode(value, { stream: true })
      let idx
      while ((idx = buf.indexOf('\n\n')) >= 0) {
        const chunk = buf.slice(0, idx)
        buf = buf.slice(idx + 2)
        if (!chunk.trim()) continue
        const line = chunk.trim()
        if (!line.startsWith('data: ')) continue
        try {
          const payload = JSON.parse(line.slice(6))
          if (payload.type === 'session_start') events.value = []
          events.value.push(payload)
          if (payload.type === 'done' && payload.payload) lastDone = payload.payload
        } catch { /* 忽略无法解析的事件帧 */ }
      }
      agents.value = reduceAgents(events.value)
      const le = lastError(events.value)
      if (le) error.value = le
    }
    if (ctrl.signal.aborted) return
    if (!lastDone) {
      // 流正常关闭却没收到 done：属于连接被网关/网络提前中断，不能装作"没有结果"
      throw new Error('连接已中断，未收到完成事件')
    }
    final.value = lastDone
    memRefresh.value += 1
    // 口径待确认：回显 proposed 口径 + 候选，供用户确认/改选后重跑
    if (lastDone && lastDone.need_confirm) {
      confirmState.value = { confirm_id: lastDone.confirm_id, proposed: lastDone.proposed, candidates: lastDone.candidates || [] }
      selectedMetric.value = lastDone.proposed?.metric || ''
    }
  } catch (e) {
    if (ctrl.signal.aborted || e?.name === 'AbortError') {
      error.value = '已停止本轮分析（已到达的中间产物保留可查）'
    } else {
      error.value = e.message || String(e)
    }
  } finally {
    if (abortCtrl === ctrl) abortCtrl = null
    streaming.value = false
    running.value = false
  }
}

// 确认口径：携带落库的 confirm_id 重新发起（改选走 override 换一张确认记录）
async function confirmAndRun() {
  if (!selectedMetric.value || running.value) return
  const cur = confirmState.value
  // 用户改了指标 → 先按新指标换一张确认记录（原记录置 dismissed 留痕）
  if (cur && selectedMetric.value !== cur.proposed?.metric) {
    const url = '/api/confirmations/' + cur.confirm_id +
                '/override?metric=' + encodeURIComponent(selectedMetric.value)
    const r = await fetch(url, { method: 'POST', headers: authHeaders() })
    const j = await r.json().catch(() => ({}))
    if (!r.ok) { error.value = j.detail || '改选口径失败'; return }
    runAnalysis(j.confirm_id)
    return
  }
  runAnalysis(cur && cur.confirm_id)
}

// ---- 报告导出（Markdown 预览 + Word 下载）----
const reportBusy = ref(false)
const reportOpen = ref(false)
const reportMd = ref('')

// 把**当前持有的 final 原样回传**给后端出报告：不重跑分析、不再调 LLM（零额外成本）。
// 后端默认返回 Markdown（前端预览）；Word 走**文件流端点**（download=docx，直接下 blob），
// 不再把二进制 base64 塞进 JSON。
async function exportReport() {
  if (!final.value || running.value || reportBusy.value) return
  reportBusy.value = true
  error.value = ''
  try {
    const resp = await fetch('/api/analyze/report', {
      method: 'POST',
      headers: authHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ question: question.value, role: 'analyst', final: final.value }),
    })
    const body = await resp.json().catch(() => ({}))
    if (!resp.ok || !body.ok) throw new Error(body.detail || body.reject || ('导出报告失败 HTTP ' + resp.status))
    reportMd.value = body.markdown || body.report || ''
    reportOpen.value = true
    if (await downloadWord()) showToast('报告已生成，Markdown 预览与 Word 下载完成')
  } catch (e) {
    error.value = e.message || String(e)
  } finally {
    reportBusy.value = false
  }
}

// 下载 Word：命中 /api/analyze/report?download=docx，响应是文件流，直接落盘。
async function downloadWord() {
  if (!final.value) return
  const resp = await fetch('/api/analyze/report?download=docx', {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ question: question.value, role: 'analyst', final: final.value }),
  })
  if (!resp.ok) { error.value = '下载 Word 失败 HTTP ' + resp.status; return false }
  const blob = await resp.blob()
  const cd = resp.headers.get('Content-Disposition') || ''
  const m = /filename="?([^"]+)"?/.exec(cd)
  const filename = m ? m[1] : 'analysis-report.docx'
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  document.body.appendChild(a)
  a.click()
  a.remove()
  URL.revokeObjectURL(url)
  return true
}
</script>

<template>
  <AuthGate v-if="!entered" @entered="onEntered" />
  <template v-else>
  <CommandPalette :open="paletteOpen" @close="onPaletteClose"
                  @question="onPaletteQuestion" @tab="onPaletteTab" />

  <header class="topbar">
    <div class="topbar-in">
      <button class="brand" type="button" title="回到分析台" @click="view = 'analyze'">
        <span class="mark" aria-hidden="true"><i></i><i></i><i></i></span>
        <span class="brand-text">
          <strong>Metric Guard</strong>
          <small>NL2SQL · 可审计分析工作台</small>
        </span>
      </button>

      <nav class="nav" aria-label="视图切换">
        <button :class="['nav-item', { active: view === 'analyze' }]" @click="view = 'analyze'">分析台</button>
        <button :class="['nav-item', { active: view === 'governance' }]" @click="view = 'governance'">治理 / 复核</button>
        <button :class="['nav-item', { active: view === 'metrics' }]" @click="view = 'metrics'">指标中心</button>
        <button :class="['nav-item', { active: view === 'workspace' }]" @click="view = 'workspace'">我的工作台</button>
        <button v-if="authUser && authUser.role === 'admin'"
                :class="['nav-item', { active: view === 'admin' }]" @click="view = 'admin'">系统管理</button>
      </nav>

      <div class="top-ops">
        <button class="op-btn search" type="button" title="命令面板" @click="paletteOpen = true">
          <span class="glyph">⌕</span><span class="op-label">搜索</span><kbd>⌘K</kbd>
        </button>
        <button class="op-btn square" type="button"
                :title="theme === 'dark' ? '切换到纸墨浅色' : '切换到曜石深色'"
                :aria-label="theme === 'dark' ? '切换到纸墨浅色' : '切换到曜石深色'"
                @click="toggleTheme()">{{ theme === 'dark' ? '☀' : '☾' }}</button>
        <div ref="userPopEl" class="user-pop">
          <button ref="userBtnEl" class="user-btn" type="button" title="账号与登录状态"
                  aria-haspopup="menu" :aria-expanded="userOpen" @click="toggleUserMenu()">
            <span class="avatar">{{ avatarText() }}</span>
            <span class="who">{{ identityText() }}</span>
            <span class="caret">▾</span>
          </button>
          <div v-if="userOpen" class="user-panel" role="menu" aria-label="账号菜单"
               @keydown.esc.stop.prevent="closeUserMenu(true)">
            <span class="kicker">Account</span>
            <p class="user-name">{{ identityText() }}</p>
            <p v-if="!(authUser && (authUser.source === 'session' || authUser.source === 'static'))"
               class="user-hint">当前是访客 / 演示身份；登录后可退出或管理会话。</p>
            <button v-if="authUser && (authUser.source === 'session' || authUser.source === 'static')"
                    type="button" role="menuitem" @click="doLogout()">退出登录</button>
            <button v-if="authUser && authUser.source === 'session'"
                    type="button" role="menuitem" @click="doLogoutAll()">登出所有设备</button>
          </div>
        </div>
      </div>
    </div>
  </header>

  <main class="shell">
    <div v-show="view === 'analyze'">
    <section class="ask">
      <div class="ask-intro">
        <span class="kicker">Deterministic Analysis Desk</span>
        <h1>把「为什么」<em>问清楚。</em></h1>
        <p class="ask-lede">口径先认证，归因可追溯，决策能闭环。每个数字都来自确定性编译，而不是模型的猜测。</p>
        <div class="ask-signals">
          <span><i></i>六 Agent 编排</span>
          <span><i></i>口径可复核</span>
          <span><i></i>决策留痕</span>
        </div>
      </div>

      <div class="ask-console card">
        <div class="console-head">
          <span class="kicker">New Analysis</span>
          <span class="kicker">Session / {{ sessionId.slice(-6) }}</span>
        </div>
        <div class="input-row">
          <input v-model="question" class="q" maxlength="120"
                 placeholder="例如：2018年6月 GMV 为什么比上月跌？" @keyup.enter="runAnalysis()" />
          <button v-if="running" class="stop" type="button"
                  title="中止本轮分析（保留已到达的中间产物）" @click="stopAnalysis()">■ 停止</button>
          <button class="run" :disabled="running" @click="runAnalysis()">
            <span>{{ running ? '分析中…' : '开始分析' }}</span><i>→</i>
          </button>
        </div>
        <div v-if="error" class="err-row">
          <span class="err">⚠ {{ error }}</span>
          <button class="mini" type="button" :disabled="running || !question.trim()"
                  @click="retryAnalysis()">重试</button>
        </div>
        <div class="samples">
          <button v-for="s in SAMPLE" :key="s" class="chip" type="button" @click="useSample(s)">{{ s }}</button>
        </div>
        <div class="console-foot">
          <span>点击示例问法自动填充</span>
          <span>Enter 提交 · 追问沿会话记忆续钻</span>
        </div>
      </div>
    </section>

    <AgentPanel :agents="agents" :streaming="streaming" />

    <SessionMemory :session-id="sessionId" :refresh-key="memRefresh" @reuse="onDrillReuse" />
    <WatchBoard @reuse="onPaletteQuestion" />

    <!-- 口径待确认（HITL 前置）：LLM 推断的口径需人工确认后才拉数归因 -->
    <div v-if="final && final.need_confirm" class="outcome card confirm-card">
      <div class="confirm-head">
        <span class="kicker">Human-in-the-loop</span>
        <h2>口径待确认</h2>
      </div>
      <p class="conclusion">
        系统由 LLM 把问题解析为口径「<b>{{ confirmState?.proposed?.metric_name || final.metric_name }}</b>」
        （{{ confirmState?.proposed?.metric || final.metric }}）。
        确认口径后才会拉取并归因；也可在下拉中改选其他官方口径。
      </p>
      <div class="confirm-row">
        <select v-model="selectedMetric" class="q" :disabled="running">
          <option v-for="c in confirmState?.candidates || []" :key="c.key" :value="c.key">
            {{ c.name }}（{{ c.key }}）
          </option>
        </select>
        <button class="run" :disabled="running || !selectedMetric" @click="confirmAndRun">
          {{ running ? '确认并分析中…' : '确认口径，开始分析' }}
        </button>
      </div>
    </div>

    <div v-if="final && !final.need_confirm" class="results">
      <div class="report-bar">
        <span class="hint">本次分析可一键导出为可交付报告（结论 / 依据 / 决策闭环 / 复现 SQL）。</span>
        <span class="share-ops">
          <button class="ghost" :disabled="!final?.chart" @click="shareCard()">↓ 分享图卡 PNG</button>
          <button class="export" :disabled="reportBusy" @click="exportReport()">
            {{ reportBusy ? '正在生成报告…' : '↓ 导出分析报告' }}
          </button>
        </span>
      </div>

      <section v-if="reportOpen" class="outcome card report-view">
        <div class="report-head">
          <h2>报告预览（Markdown）</h2>
          <div class="report-head-ops">
            <button class="ghost" @click="copyText(reportMd, 'report')">{{ copied === 'report' ? '已复制' : '复制 Markdown' }}</button>
            <button class="ghost" @click="reportOpen = false">收起</button>
          </div>
        </div>
        <pre class="md">{{ reportMd }}</pre>
      </section>

      <!-- 结论先行：大号指标 + 环比 + 诊断结论，其余卡片作为证据支撑 -->
      <section class="card verdict" :class="{ 'is-down': changeDown }">
        <div class="verdict-grid">
          <div class="verdict-kpi">
            <span class="kicker">Verdict / 本期诊断</span>
            <span class="verdict-metric">{{ metricLabel }}</span>
            <template v-if="hasVerdict">
              <div class="verdict-figure">
                <span class="big">{{ changePctText }}</span>
                <span class="trend">{{ changeDown ? '↓ 下行' : '↑ 上行' }}</span>
              </div>
              <div class="verdict-meta">
                <div><span>当期</span><b>{{ fmtNum(resultSummary.current) }}</b></div>
                <div><span>上期</span><b>{{ fmtNum(resultSummary.previous) }}</b></div>
              </div>
            </template>
            <template v-else>
              <div class="verdict-figure"><span class="big sm">{{ metricLabel }}</span></div>
              <p class="verdict-plain">本次为定性归因，无数值瀑布摘要；结论与证据见右侧。</p>
            </template>
          </div>

          <div class="verdict-copy">
            <div class="copy-row">
              <span class="kicker">诊断结论</span>
              <button class="mini" type="button" @click="copyText(final.conclusion, 'concl')">
                {{ copied === 'concl' ? '已复制' : '复制' }}
              </button>
            </div>
            <p class="conclusion">{{ final.conclusion }}</p>
            <div v-if="final.actions && final.actions.action" class="action-box">
              <span class="kicker">建议动作</span>
              <p>{{ final.actions.action }}</p>
            </div>
          </div>
        </div>

        <div v-if="(final.evidence || []).length" class="evidence">
          <div v-for="(ev, i) in final.evidence" :key="i" class="ev">
            <span class="tag">{{ ev.type }}</span>
            <span class="ev-detail">{{ ev.detail }}</span>
          </div>
        </div>
      </section>

      <ChartsBoard :chart="final.chart" :metric_name="final.metric_name"
                   :attribution="final.attribution" />

      <DataLineageCard :compile="final.compile" :sql="final.sql"
                       :row-count="(final.rows || []).length" />

      <DecisionCard :decision="final.decision" />
    </div>

    <section class="outcome card sync">
      <div class="sync-head">
        <div>
          <span class="kicker">Direct Query</span>
          <h2>同步取数</h2>
        </div>
        <span class="ops">
          <button class="ghost" :disabled="syncBusy || !question" @click="runSyncQuery()">
            {{ syncBusy ? '取数中…' : '直接取数' }}
          </button>
          <button class="ghost" :disabled="syncBusy || !question" @click="downloadCsv()">↓ 下载 CSV</button>
        </span>
      </div>
      <p class="sync-hint">口径内直接编译执行（不走六阶段分析），只要数不要归因时用。</p>
      <p v-if="syncMsg" class="err">⚠ {{ syncMsg }}</p>
      <template v-if="syncResult && !syncResult.ok">
        <p class="err">⚠ {{ syncResult.reject || '未命中口径' }}</p>
      </template>
      <template v-if="syncResult && syncResult.ok">
        <p class="sync-meta">
          指标 {{ syncResult.metric }} · {{ (syncResult.rows || []).length }} 行 ·
          <code>{{ syncResult.path }}</code>
        </p>
        <div class="table-wrap">
          <table class="sync-table">
            <thead>
              <tr><th v-for="(c, i) in (syncResult.columns || [])" :key="i">{{ c }}</th></tr>
            </thead>
            <tbody>
              <tr v-for="(row, i) in (syncResult.rows || [])" :key="i">
                <td v-for="(v, j) in row" :key="j">{{ v }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>
    </section>
    </div>

    <!-- 治理 / 人工复核看板：口径冲突、HITL 队列、待确认口径、订阅规则 -->
    <GovernanceBoard v-if="view === 'governance'" />

    <!-- 指标中心：指标/维度/别名可视化 CRUD（写操作仅 admin）+ 口径版本历史/回滚 -->
    <MetricCenter v-if="view === 'metrics'" />

    <!-- 我的工作台：查询历史 / 收藏（可复跑）/ 反馈 / 坏例导出 -->
    <MyWorkspace v-if="view === 'workspace'" @reuse="onReuse" />
    <AdminCenter v-if="view === 'admin'" />

    <footer class="foot">
      <span>Metric Guard · 确定性语义层取数（口径已认证）</span>
      <span>六 Agent 协作编排 · 决策闭环写入 HITL</span>
    </footer>
  </main>
  <transition name="toast">
    <div v-if="toastMsg" class="toast" role="status" aria-live="polite">{{ toastMsg }}</div>
  </transition>
  </template>
</template>

<style scoped>
/* ---------- 顶栏 ---------- */
.topbar { position: sticky; top: 0; z-index: 40; border-bottom: 1px solid var(--border);
          background: var(--bg);
          background: color-mix(in srgb, var(--bg) 82%, transparent);
          backdrop-filter: blur(18px) saturate(1.2); -webkit-backdrop-filter: blur(18px) saturate(1.2); }
.topbar-in { max-width: 1240px; margin: 0 auto; padding: 0 24px; height: 64px;
             display: flex; align-items: center; gap: 22px; }
.brand { display: flex; align-items: center; gap: 11px; border: none; background: transparent;
         padding: 0; color: var(--text); text-align: left; flex: none; }
.mark { width: 32px; height: 32px; flex: none; border: 1px solid var(--border-strong);
        border-radius: 9px; background: var(--surface); display: flex; flex-direction: row;
        align-items: flex-end; justify-content: center; gap: 3px; padding: 0 0 8px;
        box-shadow: var(--shadow); transition: transform .2s; }
.brand:hover .mark { transform: translateY(-1px); }
.mark i { display: block; width: 3px; border-radius: 1px; background: var(--brand); }
.mark i:nth-child(1) { height: 7px; opacity: .45; }
.mark i:nth-child(2) { height: 11px; opacity: .72; }
.mark i:nth-child(3) { height: 15px; }
.brand-text { display: flex; flex-direction: column; gap: 1px; }
.brand-text strong { font-family: var(--serif); font-size: 17px; font-weight: 700; letter-spacing: .02em; }
.brand-text small { font-family: var(--mono); font-size: 9.5px; letter-spacing: .06em; color: var(--text-muted); }

.nav { display: flex; align-items: center; gap: 2px; padding: 3px; border-radius: 10px;
       background: var(--surface-muted); border: 1px solid var(--border); overflow-x: auto;
       scrollbar-width: none; }
.nav::-webkit-scrollbar { display: none; }
.nav-item { border: none; background: transparent; color: var(--text-muted); padding: 6px 13px;
            border-radius: 7px; font-size: 12.5px; font-weight: 600; white-space: nowrap;
            transition: color .16s, background .16s, box-shadow .16s; }
.nav-item:hover { color: var(--text); }
.nav-item.active { color: var(--text); background: var(--surface); box-shadow: var(--shadow); }

.top-ops { margin-left: auto; display: flex; align-items: center; gap: 8px; flex: none; }
.op-btn { display: inline-flex; align-items: center; gap: 7px; height: 34px; padding: 0 11px;
          border: 1px solid var(--border); border-radius: 9px; background: var(--surface);
          color: var(--text-muted); font-size: 12px; font-weight: 600; transition: .16s; }
.op-btn:hover { border-color: var(--border-strong); color: var(--text); }
.op-btn.square { width: 34px; padding: 0; justify-content: center; font-size: 15px; }
.op-btn .glyph { font-size: 14px; color: var(--brand); }
.op-btn kbd { font-family: var(--mono); font-size: 9.5px; color: var(--text-muted);
              border: 1px solid var(--border); border-radius: 4px; padding: 1px 5px;
              background: var(--surface-muted); }

.user-pop { position: relative; }
.user-btn { display: flex; align-items: center; gap: 8px; height: 34px;
            padding: 0 10px 0 5px; border: 1px solid var(--border); border-radius: 999px;
            background: var(--surface); cursor: pointer; color: var(--text); }
.user-btn:hover, .user-btn[aria-expanded='true'] { border-color: var(--border-strong); }
.user-btn[aria-expanded='true'] { box-shadow: 0 0 0 3px rgba(var(--brand-rgb), .1); }
.avatar { width: 24px; height: 24px; border-radius: 50%; display: grid; place-items: center;
          background: var(--brand); color: var(--on-brand); font-family: var(--serif);
          font-size: 12px; font-weight: 700; }
.who { font-size: 12px; color: var(--text); max-width: 150px; overflow: hidden;
       text-overflow: ellipsis; white-space: nowrap; }
.caret { font-size: 9px; color: var(--text-muted); }
.user-panel { position: absolute; right: 0; top: calc(100% + 8px); min-width: 190px; z-index: 50;
              background: var(--surface); border: 1px solid var(--border); border-radius: 12px;
              padding: 13px; box-shadow: var(--shadow-lg); display: flex; flex-direction: column; gap: 8px; }
.user-name { margin: 0 0 2px; font-size: 12.5px; color: var(--text); word-break: break-all; }
.user-hint { margin: 0; font-size: 11px; line-height: 1.6; color: var(--text-muted); }
.user-panel button { border: 1px solid var(--border); background: var(--surface-muted); color: var(--text);
                     border-radius: 8px; padding: 8px 10px; font-size: 12px; text-align: left; }
.user-panel button:hover { border-color: var(--brand); color: var(--brand-2); }

/* ---------- 页面骨架 ---------- */
.shell { max-width: 1240px; margin: 0 auto; padding: 34px 24px 56px; }

/* ---------- 提问台 ---------- */
.ask { display: grid; grid-template-columns: minmax(0, .82fr) minmax(0, 1.18fr); gap: 28px;
       align-items: center; margin: 6px 0 26px; }
.ask-intro h1 { margin: 12px 0 0; font-family: var(--serif); font-weight: 700;
                font-size: clamp(30px, 4vw, 44px); line-height: 1.18; letter-spacing: -.01em; }
.ask-intro h1 em { font-style: normal; color: var(--brand); }
.ask-lede { margin: 14px 0 0; color: var(--text-muted); font-size: 13.5px; line-height: 1.8;
            max-width: 42ch; }
.ask-signals { display: flex; gap: 16px; flex-wrap: wrap; margin-top: 18px; font-size: 11.5px;
               color: var(--text-muted); }
.ask-signals span { display: inline-flex; align-items: center; gap: 7px; }
.ask-signals i { width: 5px; height: 5px; border-radius: 50%; background: var(--brand); }

.card { position: relative; background: var(--surface); border: 1px solid var(--border);
        border-radius: var(--radius); padding: 20px; box-shadow: var(--shadow); }
.ask-console { padding: 20px 20px 14px; box-shadow: var(--shadow-lg); }
.ask-console::before { content: ''; position: absolute; top: 0; left: 22px; right: 22px; height: 2px;
                       background: linear-gradient(90deg, var(--brand), transparent 65%); opacity: .65; }
.console-head { display: flex; justify-content: space-between; gap: 12px; margin-bottom: 11px; }
.input-row { display: flex; gap: 10px; }
.q { flex: 1; padding: 15px 16px; border-radius: 11px; border: 1px solid var(--border);
     background: var(--surface); color: var(--text); font-size: 15px; outline: none;
     transition: border-color .18s, box-shadow .18s; }
.q::placeholder { color: var(--text-muted); opacity: .75; }
.q:focus { border-color: var(--brand); box-shadow: 0 0 0 3px rgba(var(--brand-rgb), .14); }
.run { display: inline-flex; align-items: center; justify-content: center; gap: 8px;
       padding: 0 22px; border-radius: 11px; border: 1px solid transparent;
       font-size: 14px; font-weight: 700; letter-spacing: .01em; white-space: nowrap;
       color: var(--on-brand); background: var(--brand);
       box-shadow: 0 14px 30px -18px rgba(var(--brand-rgb), .85);
       transition: transform .15s, filter .15s, opacity .15s; }
.run:hover:not(:disabled) { transform: translateY(-1px); filter: brightness(.95); }
:root[data-theme='dark'] .run:hover:not(:disabled) { filter: brightness(1.08); }
.run:disabled { opacity: .55; cursor: not-allowed; }
.run i { font-style: normal; font-family: var(--mono); }
.stop { padding: 0 14px; border-radius: 11px; border: 1px solid var(--border);
        background: var(--surface); color: var(--text); font-size: 12.5px; font-weight: 600;
        white-space: nowrap; transition: border-color .15s, color .15s, background .15s; }
.stop:hover { border-color: var(--danger); color: var(--danger); background: var(--danger-soft); }

.samples { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 13px; }
.chip { border: 1px solid var(--border); background: var(--surface-muted); color: var(--text-muted);
        border-radius: 999px; padding: 6px 13px; font-size: 12px; line-height: 1.4;
        transition: .16s; text-align: left; }
.chip:hover { color: var(--text); border-color: var(--brand); background: var(--surface); }
.console-foot { display: flex; justify-content: space-between; gap: 12px; flex-wrap: wrap;
                margin-top: 13px; padding-top: 10px; border-top: 1px solid var(--border);
                font-family: var(--mono); font-size: 10px; letter-spacing: .04em; color: var(--text-muted); }

.err { color: var(--danger); font-size: 13px; margin: 12px 0 0; padding: 9px 12px;
       border-left: 2px solid var(--danger); background: var(--danger-soft);
       border-radius: 0 8px 8px 0; }
.err-row { display: flex; align-items: flex-start; gap: 10px; margin-top: 12px; }
.err-row .err { margin: 0; flex: 1; min-width: 0; word-break: break-word; }
.err-row .mini { flex: none; margin-top: 2px; padding: 6px 10px; font-size: 11px; }

/* ---------- 结果区 ---------- */
.results { margin-top: 6px; display: flex; flex-direction: column; gap: 16px; }
.outcome h2 { margin: 0 0 14px; font-size: 16px; font-weight: 650; color: var(--text);
              letter-spacing: .01em; }
.report-bar { display: flex; align-items: center; justify-content: space-between; gap: 14px;
              padding: 10px 14px; border-radius: 12px; border: 1px solid var(--border);
              background: var(--surface); }
.report-bar .hint { color: var(--text-muted); font-size: 12px; }
.share-ops { display: flex; align-items: center; gap: 8px; flex: none; }
.export { border: 1px solid rgba(var(--brand-rgb), .35); cursor: pointer; white-space: nowrap;
          background: var(--brand-soft); color: var(--brand-2);
          border-radius: 9px; padding: 9px 16px; font-size: 12.5px; font-weight: 700; letter-spacing: .01em;
          transition: .15s; }
.export:hover:not(:disabled) { border-color: var(--brand); background: rgba(var(--brand-rgb), .16);
          transform: translateY(-1px); }
.export:disabled { opacity: .55; cursor: not-allowed; }
.ghost { border: 1px solid var(--border); background: transparent; color: var(--text-muted);
         border-radius: 9px; padding: 8px 13px; font-size: 12.5px; font-weight: 600; transition: .15s; }
.ghost:hover:not(:disabled) { border-color: var(--brand); color: var(--text); background: var(--surface-muted); }
.ghost:disabled { opacity: .5; cursor: not-allowed; }

.report-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.report-head h2 { margin: 0; }
.report-head-ops { display: flex; gap: 8px; }
.md { margin: 12px 0 0; padding: 15px; border-radius: 10px; background: var(--surface-muted);
      border: 1px solid var(--border); color: var(--text); font-family: var(--mono);
      font-size: 12px; line-height: 1.7; white-space: pre-wrap; word-break: break-word; overflow-x: auto; }

/* 结论先行：左侧大号指标，右侧诊断结论 */
.verdict { padding: 0; overflow: hidden; }
.verdict-grid { display: grid; grid-template-columns: minmax(240px, .78fr) minmax(0, 1.22fr); }
.verdict-kpi { padding: 24px 26px 22px; border-right: 1px solid var(--border);
               background: linear-gradient(160deg, var(--surface-muted), transparent 78%);
               display: flex; flex-direction: column; gap: 7px; }
.verdict-metric { font-size: 13px; font-weight: 600; color: var(--text-muted); letter-spacing: .04em; }
.verdict-figure { display: flex; align-items: baseline; gap: 12px; margin-top: 6px; }
.verdict-figure .big { font-family: var(--serif); font-size: clamp(42px, 5vw, 58px);
                       line-height: 1; letter-spacing: -.02em; color: var(--ok);
                       font-variant-numeric: tabular-nums; }
.verdict-figure .big.sm { font-size: clamp(26px, 3vw, 34px); color: var(--text); }
.verdict.is-down .verdict-figure .big { color: var(--danger); }
.trend { font-family: var(--mono); font-size: 11px; padding: 4px 9px; border-radius: 999px;
         color: var(--ok); background: var(--ok-soft); border: 1px solid rgba(var(--ok-rgb), .2); }
.verdict.is-down .trend { color: var(--danger); background: var(--danger-soft);
                          border-color: rgba(var(--danger-rgb), .22); }
.verdict-meta { display: flex; gap: 24px; margin-top: 10px; padding-top: 12px;
                border-top: 1px solid var(--border); }
.verdict-meta div { display: flex; flex-direction: column; gap: 2px; }
.verdict-meta span { font-family: var(--mono); font-size: 10px; letter-spacing: .08em;
                     color: var(--text-muted); text-transform: uppercase; }
.verdict-meta b { font-family: var(--mono); font-size: 13px; font-weight: 500; color: var(--text); }
.verdict-plain { margin: 4px 0 0; font-size: 12.5px; line-height: 1.7; color: var(--text-muted); }

.verdict-copy { padding: 24px 26px 22px; display: flex; flex-direction: column; gap: 10px; min-width: 0; }
.copy-row { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
.mini { border: 1px solid var(--border); background: transparent; color: var(--text-muted);
        border-radius: 7px; padding: 3px 9px; font-size: 10.5px; font-family: var(--mono); }
.mini:hover { color: var(--brand-2); border-color: var(--brand); }
.conclusion { margin: 0; font-size: 15px; line-height: 1.85; color: var(--text); }
.action-box { margin-top: 4px; padding: 12px 14px; border-radius: 10px;
              background: var(--accent-soft); border: 1px solid rgba(var(--accent-rgb), .22);
              border-left: 2px solid var(--accent); display: flex; flex-direction: column; gap: 5px; }
.action-box .kicker { color: var(--accent); }
.action-box p { margin: 0; font-size: 13px; line-height: 1.65; color: var(--text); }

.evidence { border-top: 1px solid var(--border); padding: 15px 26px 18px;
            display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr));
            gap: 8px 24px; background: var(--surface-muted); }
.ev { display: flex; gap: 10px; align-items: baseline; font-size: 12.5px; color: var(--text-muted);
      line-height: 1.65; }
.tag { flex: none; font-family: var(--mono); font-size: 10px; padding: 2px 7px; border-radius: 5px;
       background: var(--brand-soft); color: var(--brand-2);
       border: 1px solid rgba(var(--brand-rgb), .2); }
.ev-detail { min-width: 0; }

/* 确认口径 */
.confirm-card { border-color: rgba(var(--warn-rgb), .38);
                background: linear-gradient(180deg, var(--warn-soft), var(--surface) 70%); }
.confirm-head h2 { color: var(--warn); margin: 6px 0 10px; }
.confirm-row { margin-top: 14px; display: flex; gap: 10px; align-items: center; }
.confirm-row .q { flex: 1; padding: 12px 14px; }

/* 同步取数 */
.sync { margin-top: 16px; }
.sync-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; }
.sync-head h2 { margin: 6px 0 0; font-size: 16px; }
.sync-hint { margin: 8px 0 0; color: var(--text-muted); font-size: 12.5px; line-height: 1.6; }
.sync-meta { margin: 12px 0 0; font-size: 12.5px; color: var(--text-muted); }
.sync-meta code { color: var(--brand-2); }
.table-wrap { margin-top: 10px; overflow-x: auto; border: 1px solid var(--border); border-radius: 10px; }
.sync-table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
.sync-table th { text-align: left; font-family: var(--mono); font-size: 10.5px; letter-spacing: .05em;
                 color: var(--text-muted); background: var(--surface-muted); padding: 9px 12px;
                 border-bottom: 1px solid var(--border); white-space: nowrap; }
.sync-table td { padding: 9px 12px; border-bottom: 1px solid var(--border); color: var(--text); }
.sync-table tr:last-child td { border-bottom: none; }
.sync-table tbody tr:hover td { background: var(--surface-muted); }

.foot { margin-top: 40px; padding-top: 18px; border-top: 1px solid var(--border);
        display: flex; justify-content: space-between; gap: 10px; flex-wrap: wrap;
        color: var(--text-muted); font-family: var(--mono); font-size: 10px; letter-spacing: .06em; }

/* ---------- 响应式 ---------- */
.toast { position: fixed; left: 50%; bottom: 28px; transform: translateX(-50%); z-index: 120;
         max-width: min(86vw, 440px); padding: 10px 16px; border-radius: 10px;
         background: var(--text); color: var(--surface); font-size: 12.5px; font-weight: 600;
         box-shadow: var(--shadow-lg); border: 1px solid var(--border-strong); text-align: center; }
.toast-enter-active, .toast-leave-active { transition: opacity .18s ease, transform .18s ease; }
.toast-enter-from, .toast-leave-to { opacity: 0; transform: translate(-50%, 8px); }

@media (max-width: 980px) {
  .ask { grid-template-columns: 1fr; gap: 18px; }
  .ask-intro h1 { font-size: 32px; }
  .verdict-grid { grid-template-columns: 1fr; }
  .verdict-kpi { border-right: none; border-bottom: 1px solid var(--border); }
  .brand-text small, .who { display: none; }
  .topbar-in { gap: 12px; padding: 0 14px; }
  .shell { padding: 24px 16px 44px; }
}
@media (max-width: 720px) {
  .topbar-in { height: auto; min-height: 56px; padding: 9px 14px; flex-wrap: wrap; row-gap: 8px; }
  .nav { order: 3; width: 100%; }
  .op-label { display: none; }
  .op-btn.search kbd { display: none; }
  .input-row { flex-direction: column; }
  .run, .stop { padding: 12px 18px; }
  .user-panel { right: -8px; }
  .report-bar { flex-direction: column; align-items: flex-start; }
  .share-ops { width: 100%; flex-wrap: wrap; }
  .evidence { padding: 14px 18px 16px; grid-template-columns: 1fr; }
  .verdict-kpi, .verdict-copy { padding: 18px; }
}
</style>
