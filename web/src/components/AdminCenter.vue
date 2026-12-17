<script setup>
// 系统管理（admin）：数据源注册 / 用户管理 / 审计与存储事实。
// 这三块后端端点早已存在或本轮补齐，但前端没有入口；把管理面接出来，
// 让"换库、建号、查审计"都能在页面上完成，而不必改 YAML 或写脚本。
// 所有写操作仍是 admin-only（服务端 403 兜底），密码只写不读。
import { ref, onMounted } from 'vue'
import { authHeaders, authUser } from '../auth'

const msg = ref('')
const busy = ref(false)

const ds = ref([])
const dsForm = ref({ id: '', name: '', kind: 'mysql', host: '', port: '',
                     user: '', password: '', database: '', timeout: 8 })
const dsTestResult = ref({})

const users = ref([])
const userForm = ref({ username: '', password: '', role: 'analyst' })
const resetPwd = ref({})

const auditRows = ref([])
const auditOffset = ref(0)
const auditLimit = 50
const storageInfo = ref(null)

async function jget(url) {
  const r = await fetch(url, { headers: authHeaders() })
  const j = await r.json().catch(() => ({}))
  if (!r.ok) throw new Error(typeof j.detail === 'string' ? j.detail : ('HTTP ' + r.status))
  return j
}

async function send(url, method, body) {
  const r = await fetch(url, {
    method,
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  const j = await r.json().catch(() => ({}))
  if (!r.ok) throw new Error(typeof j.detail === 'string' ? j.detail : ('HTTP ' + r.status))
  return j
}

async function loadAll() {
  if (!authUser.value || authUser.value.role !== 'admin') return
  busy.value = true
  try {
    const [dsRows, userData, auditData, info] = await Promise.all([
      jget('/api/datasources'),
      jget('/api/users'),
      jget(`/api/audit?limit=${auditLimit}&offset=${auditOffset.value}`),
      jget('/api/storage-info'),
    ])
    ds.value = dsRows || []
    users.value = userData.items || []
    auditRows.value = Array.isArray(auditData) ? auditData : []
    storageInfo.value = info
  } catch (e) {
    msg.value = e.message || String(e)
  } finally {
    busy.value = false
  }
}

function numPort(v) {
  const n = Number(v)
  return Number.isFinite(n) && n > 0 ? Math.trunc(n) : null
}

async function addDs() {
  const f = dsForm.value
  const payload = {
    id: f.id, name: f.name, kind: f.kind,
    host: f.host, port: numPort(f.port), user: f.user,
    password: f.password, database: f.database,
    timeout: Number(f.timeout) || 8,
  }
  try {
    const j = await send('/api/datasources', 'POST', payload)
    msg.value = `已注册数据源：${j.display}`
    dsForm.value = { id: '', name: '', kind: 'mysql', host: '', port: '',
                     user: '', password: '', database: '', timeout: 8 }
    await loadAll()
  } catch (e) { msg.value = e.message || String(e) }
}

async function testDs(row) {
  try {
    const payload = row
      ? { saved_id: row.id }
      : { ...dsForm.value, port: numPort(dsForm.value.port), timeout: Number(dsForm.value.timeout) || 8 }
    dsTestResult.value = await send('/api/datasources/test', 'POST', payload)
    msg.value = dsTestResult.value.message || ''
  } catch (e) { msg.value = e.message || String(e) }
}

async function delDs(row) {
  try {
    await send('/api/datasources/' + encodeURIComponent(row.id), 'DELETE')
    msg.value = `已删除数据源：${row.id}`
    await loadAll()
  } catch (e) { msg.value = e.message || String(e) }
}

async function addUser() {
  try {
    const j = await send('/api/users', 'POST', userForm.value)
    msg.value = `已创建账号：${j.username}（${j.role}）`
    userForm.value = { username: '', password: '', role: 'analyst' }
    await loadAll()
  } catch (e) { msg.value = e.message || String(e) }
}

async function patchUser(u, body, okMsg) {
  try {
    await send('/api/users/' + encodeURIComponent(u.username), 'PATCH', body)
    msg.value = okMsg
    await loadAll()
  } catch (e) { msg.value = e.message || String(e) }
}

async function delUser(u) {
  try {
    await send('/api/users/' + encodeURIComponent(u.username), 'DELETE')
    msg.value = `已删除账号：${u.username}（其会话同时撤销）`
    await loadAll()
  } catch (e) { msg.value = e.message || String(e) }
}

function shiftAudit(delta) {
  auditOffset.value = Math.max(0, auditOffset.value + delta * auditLimit)
  loadAll()
}

onMounted(loadAll)
</script>

<template>
  <div v-if="authUser && authUser.role === 'admin'" class="admin">
    <div class="bar">
      <span class="hint">管理面仅 admin 可见：连接信息与账号都是治理资产，写操作全部留审计痕。</span>
      <button class="ghost tiny" :disabled="busy" @click="loadAll()">{{ busy ? '加载中…' : '刷新' }}</button>
    </div>
    <p v-if="msg" class="msg">{{ msg }}</p>

    <section class="card">
      <h2>数据源注册<span class="n">（{{ ds.length }} 个 · 密码只写不读）</span></h2>
      <div class="grid">
        <label>id<input v-model="dsForm.id" class="q small" placeholder="留空自动生成" /></label>
        <label>名称<input v-model="dsForm.name" class="q small" placeholder="如 报表库" /></label>
        <label>类型
          <select v-model="dsForm.kind" class="q small">
            <option value="mysql">mysql</option>
            <option value="postgres">postgres</option>
            <option value="sqlite">sqlite</option>
          </select>
        </label>
        <label>主机<input v-model="dsForm.host" class="q small" placeholder="SQLite 留空" /></label>
        <label>端口<input v-model="dsForm.port" class="q small" placeholder="缺省 3306/5432" /></label>
        <label>用户<input v-model="dsForm.user" class="q small" /></label>
        <label>密码<input v-model="dsForm.password" type="password" class="q small" /></label>
        <label>库名 / 文件路径<input v-model="dsForm.database" class="q small" /></label>
        <label>超时（秒）<input v-model="dsForm.timeout" type="number" min="1" max="30" class="q small" /></label>
      </div>
      <div class="ops">
        <button class="ghost tiny" :disabled="busy" @click="addDs()">注册</button>
        <button class="ghost tiny" :disabled="busy" @click="testDs(null)">试连本次参数（不保存）</button>
      </div>
      <p v-if="dsTestResult.message" class="tip">试连结果：{{ dsTestResult.message }}</p>
      <div v-for="d in ds" :key="d.id" class="row">
        <div class="main">
          <span class="q-text">{{ d.name || d.id }}</span>
          <span class="meta">{{ d.id }} · {{ d.display }}</span>
        </div>
        <div class="ops">
          <button class="ghost tiny" :disabled="busy" @click="testDs(d)">试连</button>
          <button v-if="!d.builtin" class="ghost tiny" :disabled="busy" @click="delDs(d)">删除</button>
        </div>
      </div>
    </section>

    <section class="card">
      <h2>用户管理<span class="n">（{{ users.length }} 个账号 · 不可改自己 / 不可移除最后一个 admin）</span></h2>
      <div class="grid">
        <label>用户名<input v-model="userForm.username" class="q small" placeholder="如 alice" /></label>
        <label>初始密码<input v-model="userForm.password" type="password" class="q small" placeholder="≥8 位且含字母数字" /></label>
        <label>角色
          <select v-model="userForm.role" class="q small">
            <option value="analyst">analyst</option>
            <option value="admin">admin</option>
          </select>
        </label>
      </div>
      <div class="ops"><button class="ghost tiny" :disabled="busy" @click="addUser()">创建账号</button></div>
      <div v-for="u in users" :key="u.username" class="row">
        <div class="main">
          <span class="q-text">{{ u.username }}</span>
          <span class="meta">{{ u.role }} · {{ u.active ? '启用' : '已停用' }} · {{ u.created_at }}</span>
        </div>
        <div class="ops">
          <button class="ghost tiny" :disabled="busy" @click="patchUser(u, { role: u.role === 'admin' ? 'analyst' : 'admin' }, `已改角色：${u.username}`)">
            {{ u.role === 'admin' ? '降为 analyst' : '升为 admin' }}
          </button>
          <button class="ghost tiny" :disabled="busy" @click="patchUser(u, { active: !u.active }, `已${u.active ? '停用' : '启用'}：${u.username}`)">
            {{ u.active ? '停用' : '启用' }}
          </button>
          <input v-model="resetPwd[u.username]" type="password" class="q tiny" placeholder="新密码" />
          <button class="ghost tiny" :disabled="busy" @click="patchUser(u, { password: resetPwd[u.username] || '' }, `已重置密码：${u.username}`)">重置</button>
          <button class="ghost tiny" :disabled="busy" @click="delUser(u)">删除</button>
        </div>
      </div>
    </section>

    <section class="card">
      <h2>审计与存储事实</h2>
      <div v-if="storageInfo" class="facts">
        backend={{ storageInfo.backend }} · journal={{ storageInfo.journal_mode }} ·
        WAL={{ storageInfo.wal ? 'on' : 'off' }} · busy_timeout={{ storageInfo.busy_timeout_ms }}ms
        <span v-if="storageInfo.error"> · {{ storageInfo.error }}</span>
      </div>
      <p class="tip">{{ storageInfo && storageInfo.multiworker_note }}</p>
      <div class="ops">
        <button class="ghost tiny" :disabled="busy || auditOffset === 0" @click="shiftAudit(-1)">上一页</button>
        <span class="meta">第 {{ Math.floor(auditOffset / auditLimit) + 1 }} 页 · {{ auditRows.length }} 条</span>
        <button class="ghost tiny" :disabled="busy || auditRows.length < auditLimit" @click="shiftAudit(1)">下一页</button>
      </div>
      <div v-for="a in auditRows" :key="a.id" class="row">
        <div class="main">
          <span class="q-text">{{ a.user_input || '（无问题文本）' }}</span>
          <span class="meta">
            {{ a.created_at }} · {{ a.username || '匿名' }} · {{ a.user_role || '—' }} ·
            指标 {{ a.matched_metric || '—' }} · {{ a.is_success ? '成功' : '未命中' }} ·
            {{ a.mode || '—' }}{{ a.reject_reason ? ' · ' + a.reject_reason : '' }}
          </span>
        </div>
      </div>
    </section>
  </div>
  <div v-else class="card"><p class="tip">系统管理仅 admin 可用。</p></div>
</template>

<style scoped>
.admin { display: flex; flex-direction: column; gap: 16px; margin-top: 4px; }
.bar { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.bar .hint, .tip, .facts { color: var(--text-muted); font-size: 13px; line-height: 1.6; }
.card { background: var(--surface); border: 1px solid var(--border); border-radius: 16px; padding: 20px; }
.card h2 { margin: 0 0 14px; font-size: 17px; font-weight: 650; color: var(--text); }
.card h2 .n { color: var(--text-muted); font-size: 13px; font-weight: 500; }
.msg { margin: 0; color: var(--accent); font-size: 13px; }
.grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 10px; margin-bottom: 12px; }
.grid label { display: flex; flex-direction: column; gap: 5px; font-size: 12.5px; color: var(--text-muted); }
.q.small { padding: 9px 12px; font-size: 13px; border-radius: 10px; }
.q.tiny { padding: 5px 9px; font-size: 12px; border-radius: 8px; max-width: 140px; }
.ops { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 10px; }
.ghost { border: 1px solid var(--border); background: transparent; color: var(--text);
         border-radius: 10px; padding: 8px 14px; font-size: 13px; font-weight: 600; }
.ghost:hover:not(:disabled) { border-color: var(--brand); color: var(--brand-2); }
.ghost:disabled { opacity: .6; cursor: not-allowed; }
.ghost.tiny { padding: 5px 11px; font-size: 12.5px; border-radius: 8px; }
.row { display: flex; align-items: center; justify-content: space-between; gap: 12px;
       padding: 11px 0; border-top: 1px solid var(--border); }
.row .main { display: flex; flex-direction: column; gap: 4px; min-width: 0; }
.q-text { font-size: 14px; color: var(--text); word-break: break-word; }
.meta { color: var(--text-muted); font-size: 12px; }
</style>
