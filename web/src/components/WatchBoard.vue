<script setup>
// 主动异常巡检台：只读后端快照，明确是"轮询快照"而非实时流式监控。
// 点卡片把当时的问题带到分析台，由人工确认口径后再跑归因（不绕过 HITL 门禁）。
import { ref, onMounted } from 'vue'
import { authHeaders, authUser } from '../auth'

const emit = defineEmits(['reuse'])
const snap = ref(null)
const busy = ref(false)
const msg = ref('')
const isAdmin = ref(false)

async function load() {
  busy.value = true
  try {
    const r = await fetch('/api/watch/latest', { headers: authHeaders() })
    const j = await r.json().catch(() => ({}))
    snap.value = j.snapshot || null
  } catch (e) { msg.value = e.message || String(e) } finally { busy.value = false }
}
async function runNow() {
  busy.value = true
  msg.value = ''
  try {
    const r = await fetch('/api/watch/run', { method: 'POST', headers: authHeaders() })
    const j = await r.json().catch(() => ({}))
    if (!r.ok) throw new Error(j.detail || ('HTTP ' + r.status))
    msg.value = `巡检完成：${j.item_count} 项，告警 ${j.alert_count} 项`
    await load()
  } catch (e) { msg.value = e.message || String(e) } finally { busy.value = false }
}
onMounted(() => { isAdmin.value = authUser.value?.role === 'admin'; load() })

const FLAG = { alert: '告警', suppressed: '已抑制', ok: '正常', skipped: '跳过', error: '错误' }
function pct(a) { return ((a.change_pct || 0) * 100).toFixed(1) + '%' }
</script>

<template>
  <section class="card watch">
    <div class="watch-head">
      <div>
        <h2>主动异常巡检<span class="n">（轮询快照 · 非实时流）</span></h2>
        <p class="sub" v-if="snap">最近一轮 {{ snap.run_at }} · {{ snap.item_count }} 项 · 告警 {{ snap.alert_count }} 项</p>
        <p class="sub" v-else>暂无快照。可由 admin 点「立即巡检」或 cron 调 <code>tools/run_watch.py</code> 生成。</p>
      </div>
      <div class="ops">
        <button class="ghost tiny" :disabled="busy" @click="load()">刷新</button>
        <button v-if="isAdmin" class="run tiny" :disabled="busy" @click="runNow()">
          {{ busy ? '巡检中…' : '立即巡检' }}
        </button>
      </div>
    </div>
    <p v-if="msg" class="msg">{{ msg }}</p>
    <p v-if="snap && !snap.items.length" class="empty">本轮无订阅项；先在系统管理中添加订阅规则。</p>
    <div v-for="(a, i) in (snap?.items || [])" :key="i" :class="['item', a.status]">
      <div class="i-main">
        <span class="flag">{{ FLAG[a.status] || a.status }}</span>
        <b>{{ a.metric_name || a.metric }}</b>
        <span class="pct">{{ pct(a) }}</span>
        <span class="time">{{ a.time_spec }}</span>
      </div>
      <p class="why">{{ a.reason || a.summary || '波动在正常范围内' }}</p>
      <button v-if="a.status === 'alert'" class="ghost tiny" @click="emit('reuse', a.question || (a.metric_name || a.metric) + ' 为什么波动')">
        带问题去分析台 →
      </button>
    </div>
  </section>
</template>

<style scoped>
.watch { padding: 14px 16px; }
.watch-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; }
h2 { margin: 0; font-size: 15px; color: var(--text); }
.n, .sub { font-size: 11.5px; color: var(--text-muted); font-weight: 400; }
.sub { margin: 4px 0 0; }
code { font-family: var(--mono); font-size: 11px; }
.ops { display: flex; gap: 8px; flex: none; }
.ghost { border: 1px solid var(--border); background: var(--surface-muted); color: var(--text-muted);
         border-radius: 8px; padding: 5px 11px; font-size: 12px; cursor: pointer; }
.ghost:hover:not(:disabled) { color: var(--brand-2); border-color: var(--brand); }
.run { border: none; background: var(--brand); color: var(--on-brand); border-radius: 8px;
       padding: 5px 12px; font-size: 12px; cursor: pointer; }
.run:disabled, .ghost:disabled { opacity: .55; cursor: not-allowed; }
.msg { margin: 8px 0 0; font-size: 12px; color: var(--brand-2); }
.empty { margin: 12px 0 0; color: var(--text-muted); font-size: 12.5px; }
.item { margin-top: 10px; padding: 10px 12px; border-radius: 9px; background: var(--surface-muted);
        border: 1px solid var(--border); border-left: 2px solid var(--muted); }
.item.alert { border-left-color: var(--danger); }
.item.suppressed { border-left-color: var(--warn); }
.i-main { display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; font-size: 13px; }
.flag { font-family: var(--mono); font-size: 10.5px; padding: 2px 7px; border-radius: 5px;
        background: var(--brand-soft); color: var(--brand-2); }
.item.alert .flag { background: var(--danger-soft); color: var(--danger); }
.item.suppressed .flag { background: var(--warn-soft); color: var(--warn); }
.pct { font-family: var(--mono); color: var(--text); }
.time { color: var(--text-muted); font-size: 11.5px; }
.why { margin: 6px 0 0; font-size: 12px; color: var(--text-muted); line-height: 1.6; }
</style>
