<script setup>
// 我的工作台：查询历史 / 收藏 / 反馈 / 分析 trace（可审计、可重放）。
// 三张表后端早就有，却一直没有入口 —— "看过什么、存了什么、觉得哪里答错了"在系统里
// 根本留不下来。这里把它们接上，并让收藏支持"一键复跑"（回填问题到分析台）。
// 分析 trace 是后加的第四块：每次分析的完整事件流水都落库，此处可按 analysis_id 重放。
// 第五块是 admin 的坏例标注：点踩只说明"答得不好"，gold 必须由人填；
// 这里只提供填写界面，登记校验在后端，并入评测集由 tools/merge_annotations.py 显式完成。
import { ref, computed, onMounted, onBeforeUnmount } from 'vue'
import AgentPanel from './AgentPanel.vue'
import { reduceAgents, lastError } from '../sse'
import { authHeaders, authUser } from '../auth'

const emit = defineEmits(['reuse'])

const history = ref([])
const favorites = ref([])
const feedback = ref([])
const histTotal = ref(0)
const busy = ref(false)
const msg = ref('')
const favTitle = ref('')
const comment = ref('')

// 分析 trace：列表 + 重放（重放渲染当初的 Agent 流水与结论，不重新调 LLM）
const traces = ref([])
const traceBusy = ref(false)
const replay = ref(null)        // { analysis_id, question, username, events, final }
const replayEvents = ref([])    // 完整事件流水（时间旅行游标在此之上切片）
const cursor = ref(0)           // 已"播放"的事件数
const playing = ref(false)
let playTimer = null
const replayAgents = computed(() => reduceAgents(replayEvents.value.slice(0, cursor.value)))
const replayFail = computed(() => lastError(replayEvents.value.slice(0, cursor.value)))
const replayDone = computed(() => {
  const evts = replayEvents.value.slice(0, cursor.value)
  const d = [...evts].reverse().find(e => e.type === 'done')
  return d?.payload || null
})
const curEvent = computed(() => replayEvents.value[cursor.value - 1] || null)

function pauseReplay() { playing.value = false; if (playTimer) { clearInterval(playTimer); playTimer = null } }
function stepReplay(n) {
  pauseReplay()
  cursor.value = Math.max(0, Math.min(replayEvents.value.length, cursor.value + n))
}
function togglePlay() {
  if (playing.value) { pauseReplay(); return }
  if (cursor.value >= replayEvents.value.length) cursor.value = 0
  playing.value = true
  playTimer = setInterval(() => {
    if (cursor.value >= replayEvents.value.length) { pauseReplay(); return }
    cursor.value += 1
  }, 500)
}
function seekReplay(v) { pauseReplay(); cursor.value = Math.max(0, Math.min(replayEvents.value.length, Number(v) || 0)) }

// 坏例标注（admin）：待标注队列 / 已标注清单 / 表单 / 配置登记候选值
const annQueue = ref([])
const annDone = ref([])
const annMetrics = ref([])
const annDims = ref([])
const annBusy = ref(false)
const annForm = ref({ feedback_id: null, q: '', expect: 'semantic', metric: '', dims: '', note: '' })

async function jget(url) {
  const r = await fetch(url, { headers: authHeaders() })
  const j = await r.json().catch(() => ({}))
  if (!r.ok) throw new Error(j.detail || ('HTTP ' + r.status))
  return j
}

async function loadAll() {
  busy.value = true
  msg.value = ''
  try {
    const [h, f, fb] = await Promise.all([
      jget('/api/history?limit=50'),
      jget('/api/favorites'),
      jget('/api/feedback?limit=50'),
    ])
    history.value = h.items || []
    histTotal.value = h.total || 0
    favorites.value = f || []
    feedback.value = fb.items || []
    await loadTraces()
    await loadAnnotations()
  } catch (e) {
    msg.value = e.message || String(e)
  } finally {
    busy.value = false
  }
}

async function addFav(row) {
  const title = favTitle.value.trim() || row.user_input || '未命名收藏'
  const r = await fetch('/api/favorites', {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ title, user_input: row.user_input || '', generated_sql: row.generated_sql || '' }),
  })
  const j = await r.json().catch(() => ({}))
  msg.value = r.ok ? '已收藏：' + title : (j.detail || '收藏失败')
  if (r.ok) { favTitle.value = ''; await loadAll() }
}

async function delFav(f) {
  const r = await fetch('/api/favorites/' + f.id, { method: 'DELETE', headers: authHeaders() })
  msg.value = r.ok ? '已删除收藏' : '删除失败'
  if (r.ok) await loadAll()
}

async function rate(row, rating) {
  const r = await fetch('/api/feedback', {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({
      query_id: row.query_id || '', user_input: row.user_input || '',
      generated_sql: row.generated_sql || '', rating, comment: comment.value,
    }),
  })
  const j = await r.json().catch(() => ({}))
  msg.value = r.ok ? (rating === 1 ? '已点赞' : '已记录问题') : (j.detail || '反馈失败')
  if (r.ok) { comment.value = ''; await loadAll() }
}

function reuse(f) { emit('reuse', f.user_input || f.title) }

/** 导出点踩坏例（仅 admin 可见）。后端返回 JSONL 附件流，这里用 Blob 触发下载。
 *  注意：下载的是「待标注候选集」——gold 列为空，需人工补 expect/metric/dims 才能并入评测集。 */
async function exportBadcases() {
  busy.value = true
  msg.value = ''
  try {
    const r = await fetch('/api/feedback/export?rating=-1', { headers: authHeaders() })
    if (!r.ok) {
      const j = await r.json().catch(() => ({}))
      throw new Error(j.detail || ('导出失败 HTTP ' + r.status))
    }
    const blob = await r.blob()
    const cd = r.headers.get('Content-Disposition') || ''
    const m = /filename="?([^";]+)"?/.exec(cd)
    const a = document.createElement('a')
    a.href = URL.createObjectURL(blob)
    a.download = m ? m[1] : 'badcases.jsonl'
    document.body.appendChild(a)
    a.click()
    a.remove()
    URL.revokeObjectURL(a.href)
    msg.value = `已导出 ${r.headers.get('X-Badcase-Count') || 0} 条点踩坏例（待人工标注后并入评测集）`
  } catch (e) {
    msg.value = e.message || String(e)
  } finally {
    busy.value = false
  }
}

/** admin 坏例标注：队列 + 已标注 + 配置登记候选（用于表单提示，校验仍以后端为准）。 */
async function loadAnnotations() {
  if (!authUser.value || authUser.value.role !== 'admin') return
  try {
    const [q, done, meta] = await Promise.all([
      jget('/api/feedback/annotations/queue?limit=50'),
      jget('/api/feedback/annotations?limit=50'),
      jget('/api/metrics'),
    ])
    annQueue.value = q.items || []
    annDone.value = done.items || []
    annMetrics.value = (meta.metrics || []).map(m => m.key)
    annDims.value = (meta.dimensions || []).map(d => d.key)
  } catch (e) {
    msg.value = e.message || String(e)
  }
}

function pickAnn(row) {
  annForm.value = {
    feedback_id: row.id, q: row.user_input || '', expect: 'semantic',
    metric: '', dims: '', note: row.comment || '',
  }
}

/** 提交人工 gold：dims 按逗号/空白切分；后端校验 expect 与登记，失败如实显示。 */
async function submitAnnotation() {
  const f = annForm.value
  if (!f.feedback_id) { msg.value = '请先从待标注队列里选一条'; return }
  annBusy.value = true
  msg.value = ''
  try {
    const r = await fetch('/api/feedback/annotations', {
      method: 'POST',
      headers: authHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({
        feedback_id: f.feedback_id,
        q: f.q,
        expect: f.expect,
        metric: f.metric || null,
        dims: f.dims.split(/[,，\s]+/).filter(Boolean),
        note: f.note,
      }),
    })
    const j = await r.json().catch(() => ({}))
    if (!r.ok) throw new Error(j.detail || ('标注失败 HTTP ' + r.status))
    msg.value = `已标注「${f.q}」：${f.expect}`
    annForm.value = { feedback_id: null, q: '', expect: 'semantic', metric: '', dims: '', note: '' }
    await loadAll()
  } catch (e) {
    msg.value = e.message || String(e)
  } finally {
    annBusy.value = false
  }
}

/** 导出已标注用例（评测集同构 JSONL）；并入需服务端显式执行脚本，不在此写文件。 */
async function exportAnnotations() {
  annBusy.value = true
  msg.value = ''
  try {
    const r = await fetch('/api/feedback/annotations/export', { headers: authHeaders() })
    if (!r.ok) {
      const j = await r.json().catch(() => ({}))
      throw new Error(j.detail || ('导出失败 HTTP ' + r.status))
    }
    const blob = await r.blob()
    const cd = r.headers.get('Content-Disposition') || ''
    const m = /filename="?([^";]+)"?/.exec(cd)
    const a = document.createElement('a')
    a.href = URL.createObjectURL(blob)
    a.download = m ? m[1] : 'annotated.jsonl'
    document.body.appendChild(a)
    a.click()
    a.remove()
    URL.revokeObjectURL(a.href)
    msg.value = `已导出 ${r.headers.get('X-Annotation-Count') || 0} 条已标注用例；`
      + '在服务端执行 python tools/merge_annotations.py --input <下载文件>（默认 dry-run，确认后加 --apply）'
  } catch (e) {
    msg.value = e.message || String(e)
  } finally {
    annBusy.value = false
  }
}

/** 拉取最近的分析 trace 摘要（不含事件流水，避免列表响应过大）。 */
async function loadTraces() {
  try {
    const j = await jget('/api/analyze/traces?limit=20')
    traces.value = j.traces || []
  } catch (e) {
    msg.value = e.message || String(e)
  }
}

/** 取回某条 trace 的完整事件流水并重放：用与实时流同一套归并逻辑渲染当时的 Agent 过程。 */
async function openTrace(t) {
  traceBusy.value = true
  msg.value = ''
  try {
    const j = await jget('/api/analyze/trace/' + encodeURIComponent(t.analysis_id))
    const evts = j.events || []
    replay.value = j
    replayEvents.value = evts
    cursor.value = evts.length
    playing.value = false
  } catch (e) {
    msg.value = e.message || String(e)
  } finally {
    traceBusy.value = false
  }
}

function closeReplay() {
  pauseReplay()
  replay.value = null
  replayEvents.value = []
  cursor.value = 0
}
onBeforeUnmount(pauseReplay)

onMounted(loadAll)
</script>

<template>
  <div class="ws">
    <div class="bar">
      <span class="hint">当前身份的历史 / 收藏 / 反馈（按调用者隔离）。</span>
      <button class="ghost" :disabled="busy" @click="loadAll()">{{ busy ? '加载中…' : '刷新' }}</button>
    </div>
    <p v-if="msg" class="msg">{{ msg }}</p>

    <section class="card">
      <h2>查询历史<span class="n">（共 {{ histTotal }} 条）</span></h2>
      <div class="fb-row">
        <input v-model="favTitle" class="q small" placeholder="收藏标题（留空则用问题原文）" />
        <input v-model="comment" class="q small" placeholder="反馈备注（点👍/👎时一并提交）" />
      </div>
      <p v-if="!history.length" class="empty">暂无查询历史。</p>
      <div v-for="h in history" :key="h.query_id || h.id" class="row">
        <div class="main">
          <span class="q-text">{{ h.user_input }}</span>
          <span class="meta">
            {{ h.created_at }} · 指标 {{ h.matched_metric || '—' }} ·
            {{ h.is_success ? '成功' : '未命中' }} · {{ h.result_rows }} 行
          </span>
        </div>
        <div class="ops">
          <button class="ghost tiny" @click="addFav(h)">收藏</button>
          <button class="ghost tiny" title="点赞" @click="rate(h, 1)">👍</button>
          <button class="ghost tiny" title="点踩" @click="rate(h, -1)">👎</button>
        </div>
      </div>
    </section>

    <section class="card">
      <h2>分析 trace<span class="n">（最近 {{ traces.length }} 条 · 可审计 / 可重放）</span></h2>
      <p v-if="!traces.length" class="empty">暂无 trace 记录。每次分析都会落一条完整事件流水。</p>
      <div v-for="t in traces" :key="t.id" class="row">
        <div class="main">
          <span class="q-text">{{ t.question }}</span>
          <span class="meta">
            {{ t.created_at }} · {{ t.username || '匿名' }} ·
            {{ t.ok ? '成功' : '未完成' }} · <code>{{ t.analysis_id }}</code>
          </span>
        </div>
        <div class="ops">
          <button class="ghost tiny" :disabled="traceBusy" @click="openTrace(t)">重放</button>
        </div>
      </div>

      <!-- 时间旅行：按事件游标逐帧重放当时的多 Agent 过程，不重新调用 LLM -->
      <div v-if="replay" class="replay">
        <div class="replay-head">
          <b>时间旅行 · {{ replay.question }}</b>
          <button class="ghost tiny" @click="closeReplay()">收起</button>
        </div>
        <div class="player">
          <button class="pbtn" @click="stepReplay(-1)" :disabled="cursor <= 0">◀</button>
          <button class="pbtn wide" @click="togglePlay()">{{ playing ? '❚❚ 暂停' : (cursor >= replayEvents.length ? '↻ 重播' : '▶ 播放') }}</button>
          <button class="pbtn" @click="stepReplay(1)" :disabled="cursor >= replayEvents.length">▶</button>
          <input class="seek" type="range" min="0" :max="replayEvents.length" :value="cursor"
                 @input="seekReplay($event.target.value)" />
          <span class="ppos">{{ cursor }} / {{ replayEvents.length }}</span>
        </div>
        <div class="frame">
          <span class="kicker">当前事件</span>
          <code v-if="curEvent">{{ curEvent.type }} · {{ curEvent.agent || curEvent.name || '' }}</code>
          <code v-else>—</code>
        </div>
        <p v-if="replayFail" class="err">⚠ 当时分析出错：{{ replayFail }}</p>
        <AgentPanel :agents="replayAgents" :streaming="playing" />
        <p v-if="replayDone && replayDone.conclusion" class="concl">
          <b>当时结论：</b>{{ replayDone.conclusion }}
        </p>
        <p v-else-if="cursor < replayEvents.length" class="concl muted">继续播放以查看当时结论…</p>
      </div>
    </section>

    <section class="card">
      <h2>我的收藏<span class="n">（{{ favorites.length }} 条）</span></h2>
      <p v-if="!favorites.length" class="empty">暂无收藏。可在上方历史里点「收藏」。</p>
      <div v-for="f in favorites" :key="f.id" class="row">
        <div class="main">
          <span class="q-text">{{ f.title }}</span>
          <span class="meta">{{ f.created_at }} · {{ f.user_input }}</span>
        </div>
        <div class="ops">
          <button class="ghost tiny" @click="reuse(f)">复跑</button>
          <button class="ghost tiny" @click="delFav(f)">删除</button>
        </div>
      </div>
    </section>

    <section class="card">
      <div class="sec-head">
        <h2>我的反馈<span class="n">（{{ feedback.length }} 条）</span></h2>
        <button v-if="authUser && authUser.role === 'admin'" class="ghost tiny"
                :disabled="busy" @click="exportBadcases()">
          导出坏例候选集
        </button>
      </div>
      <p v-if="!feedback.length" class="empty">暂无反馈。点踩的坏例可导出为补充评测集的候选。</p>
      <p v-if="authUser && authUser.role === 'admin'" class="tip">
        导出的 JSONL 是<b>待标注候选集</b>：<code>expect</code> / <code>metric</code> / <code>dims</code> 留空，
        需人工标注后才能并入 <code>evaluation/business_questions.jsonl</code> 跑回归（系统不推断真值）。
      </p>
      <div v-for="fb in feedback" :key="fb.id" class="row">
        <div class="main">
          <span class="q-text">{{ fb.rating === 1 ? '👍' : '👎' }} {{ fb.user_input }}</span>
          <span class="meta">{{ fb.created_at }}{{ fb.comment ? ' · ' + fb.comment : '' }}</span>
        </div>
      </div>
    </section>

    <section v-if="authUser && authUser.role === 'admin'" class="card">
      <div class="sec-head">
        <h2>坏例标注<span class="n">（待标注 {{ annQueue.length }} · 已标注 {{ annDone.length }}）</span></h2>
        <button class="ghost tiny" :disabled="annBusy" @click="exportAnnotations()">导出已标注 JSONL</button>
      </div>
      <p class="tip">
        点踩不等于真值：<code>expect</code> / <code>metric</code> / <code>dims</code> 必须人工填写，
        系统只校验是否已在配置登记、不推断。并入评测集用 <code>tools/merge_annotations.py</code>（默认 dry-run）。
      </p>
      <p v-if="!annQueue.length" class="empty">暂无待标注坏例。</p>
      <div v-for="r in annQueue" :key="r.id" class="row">
        <div class="main">
          <span class="q-text">👎 {{ r.user_input }}</span>
          <span class="meta">{{ r.created_at }} · {{ r.username || '匿名' }}{{ r.comment ? ' · ' + r.comment : '' }}</span>
        </div>
        <div class="ops"><button class="ghost tiny" @click="pickAnn(r)">标注</button></div>
      </div>

      <div v-if="annForm.feedback_id" class="ann-form">
        <h3>填写 gold · {{ annForm.q }}</h3>
        <div class="ann-grid">
          <label>expect
            <select v-model="annForm.expect" class="q small">
              <option value="semantic">semantic（口径内）</option>
              <option value="reject">reject（应拒答）</option>
              <option value="out_of_scope">out_of_scope（口径外）</option>
            </select>
          </label>
          <label>metric（已登记 key 或 ratio@A/B）
            <input v-model="annForm.metric" class="q small" list="ann-metric-list" placeholder="如 gmv" />
            <datalist id="ann-metric-list">
              <option v-for="m in annMetrics" :key="m" :value="m" />
            </datalist>
          </label>
          <label>dims（逗号分隔）
            <input v-model="annForm.dims" class="q small" placeholder="如 state,category" />
            <span class="meta">可选：{{ annDims.join(' / ') }}</span>
          </label>
          <label>note（为什么这个 gold 是对的）
            <input v-model="annForm.note" class="q small" placeholder="人工核对说明" />
          </label>
        </div>
        <div class="ann-ops">
          <button class="ghost tiny" :disabled="annBusy" @click="submitAnnotation()">提交标注</button>
          <button class="ghost tiny" @click="annForm.feedback_id = null">取消</button>
        </div>
      </div>

      <h3 class="ann-sub">已标注</h3>
      <p v-if="!annDone.length" class="empty">暂无已标注用例。</p>
      <div v-for="a in annDone" :key="a.id" class="row">
        <div class="main">
          <span class="q-text">{{ a.q }}</span>
          <span class="meta">
            {{ a.expect }} · {{ a.metric || '—' }} · [{{ (a.dims || []).join(', ') }}] ·
            {{ a.annotated_by }} · {{ a.annotated_at }}
          </span>
        </div>
        <div class="ops">
          <button class="ghost tiny" @click="pickAnn({ id: a.feedback_id, user_input: a.q, comment: a.note })">修正</button>
        </div>
      </div>
    </section>
  </div>
</template>

<style scoped>
.ws { display: flex; flex-direction: column; gap: 16px; margin-top: 4px; }
.bar { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.bar .hint { color: var(--text-muted); font-size: 13px; }
.card { background: var(--surface); border: 1px solid var(--border); border-radius: 16px; padding: 20px; }
.card h2 { margin: 0 0 14px; font-size: 17px; font-weight: 650; color: var(--text); }
.card h2 .n { color: var(--text-muted); font-size: 13px; font-weight: 500; }
.sec-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 14px; }
.sec-head h2 { margin: 0; }
.tip { margin: 0 0 10px; color: var(--text-muted); font-size: 12.5px; line-height: 1.6; }
.tip b { color: var(--text); }
.msg { margin: 0; color: var(--accent); font-size: 13px; }
.empty { color: var(--text-muted); font-size: 13.5px; margin: 6px 0 0; }
.fb-row { display: flex; gap: 10px; flex-wrap: wrap; margin-bottom: 12px; }
.q.small { padding: 9px 12px; font-size: 13px; border-radius: 10px; }
.row { display: flex; align-items: center; justify-content: space-between; gap: 12px;
       padding: 11px 0; border-top: 1px solid var(--border); }
.row .main { display: flex; flex-direction: column; gap: 4px; min-width: 0; }
.q-text { font-size: 14px; color: var(--text); word-break: break-word; }
.meta { color: var(--text-muted); font-size: 12px; }
.ops { display: flex; gap: 8px; flex: none; }
.ghost { border: 1px solid var(--border); background: transparent; color: var(--text);
         border-radius: 10px; padding: 8px 14px; font-size: 13px; font-weight: 600; transition: .15s; }
.ghost:hover:not(:disabled) { border-color: var(--brand); color: var(--brand-2); }
.ghost:disabled { opacity: .6; cursor: not-allowed; }
.ghost.tiny { padding: 5px 11px; font-size: 12.5px; border-radius: 8px; }
.replay { margin-top: 14px; padding: 14px; border-radius: 12px;
          border: 1px dashed var(--border); background: var(--surface-muted); }
.replay-head { display: flex; align-items: center; justify-content: space-between; gap: 12px;
               margin-bottom: 10px; font-size: 14px; }
.player { display: flex; align-items: center; gap: 8px; margin-bottom: 9px; }
.pbtn { border: 1px solid var(--border); background: var(--surface); color: var(--text);
        border-radius: 7px; padding: 4px 10px; font-size: 12px; cursor: pointer; }
.pbtn.wide { min-width: 74px; color: var(--brand-2); }
.pbtn:hover:not(:disabled) { border-color: var(--brand); }
.pbtn:disabled { opacity: .45; cursor: not-allowed; }
.seek { flex: 1; min-width: 80px; accent-color: var(--brand); }
.ppos { font-family: var(--mono); font-size: 11px; color: var(--text-muted); white-space: nowrap; }
.frame { display: flex; align-items: center; gap: 10px; padding: 5px 9px; margin-bottom: 8px;
         border-radius: 7px; background: var(--surface); border: 1px solid var(--border); }
.kicker { font-family: var(--mono); font-size: 10px; color: var(--text-muted); letter-spacing: .5px; }
.frame code { font-family: var(--mono); font-size: 11px; color: var(--accent); }
.concl.muted { color: var(--text-muted); font-size: 12.5px; }
.concl { margin: 12px 0 0; font-size: 13.5px; line-height: 1.7; color: var(--text); }
.err { color: var(--danger); font-size: 13px; margin: 6px 0 0; }
.ann-form { margin-top: 16px; padding: 14px; border: 1px dashed var(--border);
            border-radius: 12px; background: var(--surface-muted); }
.ann-form h3, .ann-sub { margin: 0 0 12px; font-size: 14px; color: var(--text); font-weight: 600; }
.ann-sub { margin-top: 18px; }
.ann-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; }
.ann-grid label { display: flex; flex-direction: column; gap: 6px; font-size: 12.5px; color: var(--text-muted); }
.ann-ops { display: flex; gap: 8px; margin-top: 12px; }
code { font-family: var(--mono); font-size: 11.5px; color: var(--text-muted); }
</style>
