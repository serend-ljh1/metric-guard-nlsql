<script setup>
// 指标中心：把已有的 /api/metrics/* CRUD 端点接成可视化页面。
// 后端此前已具备校验、版本历史与回滚，这里只做「看得见、改得动」的界面，不新增后端能力。
//
// 两条必须守住的不变量：
//  1. 口径只来自配置：写操作全部走 /api/metrics/*（落回权威 YAML），前端不自行拼 SQL；
//  2. 写操作仅 admin：按钮按登录态角色收敛，服务端仍有 403 兜底（不依赖前端隐藏）。
// 编辑表单会带回从 GET /api/metrics 拿到的**完整定义**（含 from_clause/where_core/
// join_clause/weight_metric/labels），避免「在页面里保存一次就静默改坏口径」。
import { ref, computed, onMounted } from 'vue'
import { authHeaders, authUser } from '../auth'

const isAdmin = computed(() => !!(authUser.value && authUser.value.role === 'admin'))

const metrics = ref([])
const dims = ref([])
const aliases = ref({})
const filterTemplates = ref([])
const busy = ref(false)
const msg = ref('')
const err = ref('')

// 编辑态：null = 新增；否则为原 key（重命名场景用 editing_key 传给后端）
const metricForm = ref(null)
const dimForm = ref(null)
const aliasForm = ref(null)
const history = ref([])
const historyKey = ref('')

async function jget(url) {
  const r = await fetch(url, { headers: authHeaders() })
  const j = await r.json().catch(() => ({}))
  if (!r.ok) throw new Error(j.detail || ('HTTP ' + r.status))
  return j
}

async function send(url, method, body) {
  const r = await fetch(url, {
    method,
    headers: authHeaders(body ? { 'Content-Type': 'application/json' } : {}),
    body: body ? JSON.stringify(body) : undefined,
  })
  const j = await r.json().catch(() => ({}))
  if (!r.ok) throw new Error(j.detail || ('HTTP ' + r.status))
  return j
}

async function loadAll() {
  busy.value = true
  err.value = ''
  try {
    const j = await jget('/api/metrics')
    metrics.value = j.metrics || []
    dims.value = j.dimensions || []
    aliases.value = j.alias || {}
    filterTemplates.value = j.filter_templates || []
  } catch (e) {
    err.value = e.message || String(e)
  } finally {
    busy.value = false
  }
}

function flash(text) { msg.value = text; err.value = '' }
function fail(e) { err.value = e.message || String(e); msg.value = '' }

// ---------- 指标 ----------
function blankMetric() {
  return {
    key: '', name: '', desc: '', metric_expr: '', from_clause: '', join_clause: '',
    where_core: '1=1', owner: '未指定', version: 'v1',
    support_dims: '', support_filters: '', additive: null, weight_metric: '',
  }
}
function editMetric(m) {
  metricForm.value = {
    ...blankMetric(), ...m,
    support_dims: (m.support_dims || []).join(', '),
    support_filters: (m.support_filters || []).join(', '),
    weight_metric: m.weight_metric || '',
    editing_key: m.key,
  }
  window.scrollTo({ top: 0, behavior: 'smooth' })
}
function splitList(s) {
  return String(s || '').split(/[,，]/).map(x => x.trim()).filter(Boolean)
}
async function saveMetric() {
  const f = metricForm.value
  if (!f.key.trim() || !f.name.trim() || !f.metric_expr.trim() || !f.from_clause.trim()) {
    fail('指标 key / 名称 / 计算表达式 / 数据来源（FROM …）不能为空'); return
  }
  const payload = {
    key: f.key.trim(), name: f.name.trim(), desc: f.desc || '',
    metric_expr: f.metric_expr.trim(), from_clause: f.from_clause.trim(),
    join_clause: f.join_clause || '', where_core: f.where_core || '1=1',
    owner: f.owner || '未指定', version: f.version || 'v1',
    support_dims: splitList(f.support_dims), support_filters: splitList(f.support_filters),
    editing_key: f.editing_key || '',
  }
  // 高级字段：只在原配置确实有值时回传，避免给普通指标凭空写入空值
  if (f.additive !== null && f.additive !== undefined && f.additive !== '') payload.additive = f.additive
  if (f.weight_metric) payload.weight_metric = f.weight_metric
  try {
    const j = await send('/api/metrics/upsert', 'POST', payload)
    flash(j.message || '指标已保存')
    metricForm.value = null
    await loadAll()
  } catch (e) { fail(e) }
}
async function delMetric(m) {
  if (!confirm(`确认删除指标「${m.name}」（${m.key}）？可在版本历史中回滚。`)) return
  try {
    const j = await send('/api/metrics/' + encodeURIComponent(m.key), 'DELETE')
    flash(j.message || '指标已删除')
    if (historyKey.value === m.key) { history.value = []; historyKey.value = '' }
    await loadAll()
  } catch (e) { fail(e) }
}
async function showHistory(m) {
  try {
    history.value = await jget('/api/metrics/history?metric=' + encodeURIComponent(m.key) + '&limit=20')
    historyKey.value = m.key
  } catch (e) { fail(e) }
}
async function rollback(row) {
  if (!confirm(`把「${historyKey.value}」回滚到版本 ${row.version_seq}？此次回滚也会记一条版本。`)) return
  try {
    const j = await send('/api/metrics/rollback?metric=' + encodeURIComponent(historyKey.value)
      + '&version_seq=' + row.version_seq, 'POST')
    flash(j.message || '已回滚')
    await loadAll()
    await showHistory({ key: historyKey.value })
  } catch (e) { fail(e) }
}

// ---------- 维度 ----------
function blankDim() { return { key: '', name: '', sql_fragment: '', labels_text: '', editing_key: '' } }
function editDim(d) {
  dimForm.value = {
    ...blankDim(), ...d, editing_key: d.key,
    labels_text: d.labels && Object.keys(d.labels).length ? JSON.stringify(d.labels, null, 2) : '',
  }
}
async function saveDim() {
  const f = dimForm.value
  if (!f.key.trim() || !f.name.trim() || !f.sql_fragment.trim()) {
    fail('维度 key / 名称 / SQL 片段不能为空'); return
  }
  const payload = { key: f.key.trim(), name: f.name.trim(), sql_fragment: f.sql_fragment.trim(),
                    editing_key: f.editing_key || '' }
  if (f.labels_text.trim()) {
    try {
      const parsed = JSON.parse(f.labels_text)
      if (typeof parsed !== 'object' || Array.isArray(parsed)) throw new Error('labels 需为 JSON 对象')
      payload.labels = parsed
    } catch (e) { fail('labels 不是合法 JSON 对象：' + e.message); return }
  }
  try {
    const j = await send('/api/metrics/dimensions/upsert', 'POST', payload)
    flash(j.message || '维度已保存')
    dimForm.value = null
    await loadAll()
  } catch (e) { fail(e) }
}
async function delDim(d) {
  if (!confirm(`确认删除维度「${d.name}」（${d.key}）？`)) return
  try {
    const j = await send('/api/metrics/dimensions/' + encodeURIComponent(d.key), 'DELETE')
    flash(j.message || '维度已删除')
    await loadAll()
  } catch (e) { fail(e) }
}

// ---------- 别名 ----------
function blankAlias() { return { name: '', table: '', col: '' } }
function editAlias(name, entry) {
  aliasForm.value = { name, table: entry.table || '', col: entry.col || '' }
}
async function saveAlias() {
  const f = aliasForm.value
  if (!f.name.trim() || !f.table.trim()) { fail('别名与表名不能为空'); return }
  try {
    const j = await send('/api/metrics/aliases', 'POST',
      { name: f.name.trim(), table: f.table.trim(), col: (f.col || '').trim() })
    flash(j.message || '别名已保存')
    aliasForm.value = null
    await loadAll()
  } catch (e) { fail(e) }
}
async function delAlias(name) {
  if (!confirm(`确认删除别名「${name}」？`)) return
  try {
    const j = await send('/api/metrics/aliases/' + encodeURIComponent(name), 'DELETE')
    flash(j.message || '别名已删除')
    await loadAll()
  } catch (e) { fail(e) }
}

onMounted(loadAll)
</script>

<template>
  <section class="mc">
    <div class="mc-head">
      <div>
        <h2>指标中心</h2>
        <p class="sub">口径只来自配置 · 写操作落回权威 YAML 并记版本 · 读操作对所有已登录角色开放</p>
      </div>
      <div class="mc-actions">
        <span v-if="!isAdmin" class="ro">只读（写操作需 admin）</span>
        <button class="ghost" :disabled="busy" @click="loadAll()">{{ busy ? '加载中…' : '刷新' }}</button>
      </div>
    </div>
    <p v-if="msg" class="msg ok">{{ msg }}</p>
    <p v-if="err" class="msg bad">⚠ {{ err }}</p>

    <!-- ============ 指标 ============ -->
    <div class="box">
      <div class="box-head">
        <h3>指标定义<span class="n">（{{ metrics.length }}）</span></h3>
        <button v-if="isAdmin && !metricForm" class="ghost tiny" @click="metricForm = blankMetric()">+ 新增指标</button>
      </div>

      <div v-if="metricForm" class="form">
        <div class="form-head"><b>{{ metricForm.editing_key ? '编辑指标 · ' + metricForm.editing_key : '新增指标' }}</b>
          <button class="ghost tiny" @click="metricForm = null">取消</button></div>
        <div class="fg">
          <label>key<input v-model="metricForm.key" class="q small" placeholder="如 gmv" /></label>
          <label>名称<input v-model="metricForm.name" class="q small" placeholder="成交总额" /></label>
          <label>负责人<input v-model="metricForm.owner" class="q small" /></label>
          <label>版本<input v-model="metricForm.version" class="q small" /></label>
          <label class="wide">说明<input v-model="metricForm.desc" class="q small" /></label>
          <label class="wide">计算表达式 *<input v-model="metricForm.metric_expr" class="q small mono"
            placeholder="SUM(oi.price)" /></label>
          <label class="wide">数据来源 *<input v-model="metricForm.from_clause" class="q small mono"
            placeholder="FROM orders o" /></label>
          <label class="wide">JOIN 子句<input v-model="metricForm.join_clause" class="q small mono"
            placeholder="JOIN order_items oi ON o.order_id=oi.order_id" /></label>
          <label class="wide">核心过滤<input v-model="metricForm.where_core" class="q small mono" /></label>
          <label>支持维度<input v-model="metricForm.support_dims" class="q small" placeholder="state, category" /></label>
          <label>支持过滤<input v-model="metricForm.support_filters" class="q small" placeholder="time_range, state" /></label>
          <label>权重指标<input v-model="metricForm.weight_metric" class="q small"
            placeholder="比率类分母指标（可留空）" /></label>
          <label>可加性
            <select v-model="metricForm.additive" class="q small">
              <option :value="null">按表达式推断</option>
              <option :value="true">可加</option>
              <option :value="false">不可加</option>
            </select>
          </label>
        </div>
        <p class="tip">可加性 / 权重指标 / JOIN / 核心过滤等高级字段会原样回写，保存不会静默丢失口径。</p>
        <div class="form-ops">
          <button class="primary" :disabled="busy" @click="saveMetric()">保存指标</button>
        </div>
      </div>

      <div class="list-wrap">
        <div v-for="m in metrics" :key="m.key" class="row">
          <div class="main">
            <span class="q-text"><b>{{ m.name }}</b> <code>{{ m.key }}</code></span>
            <span class="meta mono">{{ m.metric_expr }} · {{ m.from_clause }}</span>
            <span class="meta">{{ m.desc || '—' }} · 维度 {{ (m.support_dims || []).join('/') || '—' }}
              <span v-if="m.weight_metric"> · 权重 {{ m.weight_metric }}</span></span>
          </div>
          <div class="ops">
            <button class="ghost tiny" @click="showHistory(m)">历史</button>
            <template v-if="isAdmin">
              <button class="ghost tiny" @click="editMetric(m)">编辑</button>
              <button class="ghost tiny danger" @click="delMetric(m)">删除</button>
            </template>
          </div>
        </div>
      </div>

      <div v-if="historyKey" class="history">
        <div class="form-head"><b>口径版本历史 · {{ historyKey }}</b>
          <button class="ghost tiny" @click="history = []; historyKey = ''">收起</button></div>
        <p v-if="!history.length" class="empty">暂无版本记录（只有内容真的变化才记一条）。</p>
        <div v-for="h in history" :key="h.version_seq" class="row">
          <div class="main">
            <span class="q-text">v{{ h.version_seq }} · {{ h.action }}</span>
            <span class="meta">{{ h.created_at }} · {{ h.actor || '—' }}</span>
          </div>
          <div class="ops">
            <button v-if="isAdmin" class="ghost tiny" @click="rollback(h)">回滚到此版</button>
          </div>
        </div>
      </div>
    </div>

    <!-- ============ 维度 ============ -->
    <div class="box">
      <div class="box-head">
        <h3>维度定义<span class="n">（{{ dims.length }}）</span></h3>
        <button v-if="isAdmin && !dimForm" class="ghost tiny" @click="dimForm = blankDim()">+ 新增维度</button>
      </div>
      <div v-if="dimForm" class="form">
        <div class="form-head"><b>{{ dimForm.editing_key ? '编辑维度 · ' + dimForm.editing_key : '新增维度' }}</b>
          <button class="ghost tiny" @click="dimForm = null">取消</button></div>
        <div class="fg">
          <label>key<input v-model="dimForm.key" class="q small" /></label>
          <label>名称<input v-model="dimForm.name" class="q small" /></label>
          <label class="wide">SQL 片段 *<input v-model="dimForm.sql_fragment" class="q small mono"
            placeholder="c.customer_state" /></label>
          <label class="wide">取值展示名 labels（JSON 对象，可留空）
            <textarea v-model="dimForm.labels_text" class="q small mono" rows="3"
              placeholder='{"SP": "圣保罗州"}'></textarea></label>
        </div>
        <div class="form-ops"><button class="primary" :disabled="busy" @click="saveDim()">保存维度</button></div>
      </div>
      <div class="list-wrap">
        <div v-for="d in dims" :key="d.key" class="row">
          <div class="main">
            <span class="q-text"><b>{{ d.name }}</b> <code>{{ d.key }}</code></span>
            <span class="meta mono">{{ d.sql_fragment }}</span>
          </div>
          <div class="ops" v-if="isAdmin">
            <button class="ghost tiny" @click="editDim(d)">编辑</button>
            <button class="ghost tiny danger" @click="delDim(d)">删除</button>
          </div>
        </div>
      </div>
    </div>

    <!-- ============ 别名 ============ -->
    <div class="box">
      <div class="box-head">
        <h3>业务别名<span class="n">（{{ Object.keys(aliases).length }}）</span></h3>
        <button v-if="isAdmin && !aliasForm" class="ghost tiny" @click="aliasForm = blankAlias()">+ 新增别名</button>
      </div>
      <div v-if="aliasForm" class="form">
        <div class="form-head"><b>{{ aliasForm.name ? '编辑别名' : '新增别名' }}</b>
          <button class="ghost tiny" @click="aliasForm = null">取消</button></div>
        <div class="fg">
          <label>别名<input v-model="aliasForm.name" class="q small" placeholder="订单" /></label>
          <label>表名 *<input v-model="aliasForm.table" class="q small mono" placeholder="orders" /></label>
          <label>列名<input v-model="aliasForm.col" class="q small mono" /></label>
        </div>
        <div class="form-ops"><button class="primary" :disabled="busy" @click="saveAlias()">保存别名</button></div>
      </div>
      <div class="list-wrap">
        <div v-for="(entry, name) in aliases" :key="name" class="row">
          <div class="main">
            <span class="q-text"><b>{{ name }}</b> → <code>{{ entry.table }}</code><span v-if="entry.col">.{{ entry.col }}</span></span>
          </div>
          <div class="ops" v-if="isAdmin">
            <button class="ghost tiny" @click="editAlias(name, entry)">编辑</button>
            <button class="ghost tiny danger" @click="delAlias(name)">删除</button>
          </div>
        </div>
      </div>
    </div>

    <p class="foot-note">
      已登记过滤类型：{{ filterTemplates.join(' · ') || '—' }}。
      口径校验（公式非空、来源须 FROM、维度/过滤须已登记）由服务端执行；前端不做 SQL 拼装。
    </p>
  </section>
</template>

<style scoped>
.mc { margin-top: 16px; }
.mc-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; }
.mc h2 { margin: 0; font-size: 18px; font-weight: 650; color: var(--text); }
.sub { margin: 4px 0 0; color: var(--text-muted); font-size: 12.5px; }
.mc-actions { display: flex; align-items: center; gap: 10px; }
.ro { color: var(--warn); font-size: 12.5px; }
.msg { margin: 12px 0 0; font-size: 13px; }
.msg.ok { color: var(--accent); }
.msg.bad { color: var(--danger); }
.box { margin-top: 14px; background: var(--surface); border: 1px solid var(--border);
       border-radius: 14px; padding: 16px; }
.box-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 10px; }
.box h3 { margin: 0; font-size: 15px; }
.box h3 .n { color: var(--text-muted); font-size: 12.5px; font-weight: 500; }
.list-wrap { max-height: 300px; overflow-y: auto; }
.row { display: flex; align-items: center; justify-content: space-between; gap: 12px;
       padding: 10px 0; border-top: 1px solid var(--border); }
.row .main { display: flex; flex-direction: column; gap: 3px; min-width: 0; }
.q-text { font-size: 13.5px; color: var(--text); word-break: break-word; }
.meta { color: var(--text-muted); font-size: 12px; }
.mono { font-family: var(--mono); font-size: 11.5px; }
code { font-family: var(--mono); font-size: 11.5px; color: var(--brand-2); }
.ops { display: flex; gap: 6px; flex: none; }
.ghost { border: 1px solid var(--border); background: transparent; color: var(--text);
         border-radius: 10px; padding: 8px 14px; font-size: 13px; font-weight: 600; }
.ghost:hover:not(:disabled) { border-color: var(--brand); color: var(--brand-2); }
.ghost:disabled { opacity: .6; cursor: not-allowed; }
.ghost.tiny { padding: 5px 11px; font-size: 12.5px; border-radius: 8px; }
.ghost.danger:hover { border-color: var(--danger); color: var(--danger); }
.primary { border: 0; border-radius: 10px; padding: 8px 18px; font-size: 13px; font-weight: 700;
           color: var(--on-brand); background: var(--brand); }
.primary:disabled { opacity: .6; cursor: not-allowed; }
.form { border: 1px dashed var(--border); background: var(--surface-muted);
        border-radius: 12px; padding: 14px; margin-bottom: 12px; }
.form-head { display: flex; align-items: center; justify-content: space-between; gap: 12px;
             font-size: 14px; margin-bottom: 10px; }
.fg { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
@media (max-width: 760px) { .fg { grid-template-columns: 1fr; } }
.fg label { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--text-muted); }
.fg label.wide { grid-column: 1 / -1; }
.q.small { padding: 8px 11px; font-size: 12.5px; border-radius: 9px; width: 100%; box-sizing: border-box;
           border: 1px solid var(--border); background: var(--surface); color: var(--text); }
textarea.q.small { resize: vertical; }
.tip { margin: 10px 0 0; color: var(--text-muted); font-size: 12px; line-height: 1.6; }
.form-ops { margin-top: 12px; display: flex; justify-content: flex-end; }
.history { margin-top: 12px; padding-top: 10px; border-top: 1px dashed var(--border); }
.empty { color: var(--text-muted); font-size: 13px; }
.foot-note { color: var(--text-muted); font-size: 12px; line-height: 1.7; margin: 14px 0 0; }
</style>
