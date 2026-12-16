<script setup>
// 会话记忆可视化：只读回显后端 session_memory，让"那 SP 呢"式多轮追问有据可查。
import { ref, watch, onMounted } from 'vue'
import { authHeaders } from '../auth'

const props = defineProps({ sessionId: { type: String, default: '' }, refreshKey: { type: Number, default: 0 } })
const emit = defineEmits(['reuse'])
const mem = ref({})
const loading = ref(false)

async function load() {
  if (!props.sessionId) return
  loading.value = true
  try {
    const r = await fetch(`/api/analyze/session-memory?session_id=${encodeURIComponent(props.sessionId)}`,
                          { headers: authHeaders() })
    const j = await r.json().catch(() => ({}))
    mem.value = j.memory || {}
  } catch { mem.value = {} } finally { loading.value = false }
}
onMounted(load)
watch(() => [props.sessionId, props.refreshKey], load)

function timeText() {
  const t = mem.value.time_spec
  if (!t) return '—'
  if (typeof t === 'string') return t
  return [t.label || t.text, t.start && t.end ? `${t.start} → ${t.end}` : ''].filter(Boolean).join(' · ') || '—'
}
function dimsText() { return (mem.value.dims || []).join(' / ') || '—' }
function drillText() {
  const d = mem.value.last_drill
  if (!d) return '—'
  return [d.path_desc || `${d.dim || ''}·${d.value || ''}`, d.metric || ''].filter(Boolean).join(' · ')
}
</script>

<template>
  <section class="mem card">
    <div class="mem-head">
      <span class="kicker">Session state / 会话记忆</span>
      <button class="ghost" :disabled="loading" @click="load()">{{ loading ? '读取中…' : '刷新' }}</button>
      <button v-if="mem.last_drill && (mem.last_drill.dim || mem.last_drill.value)" class="ghost"
              @click="emit('reuse', mem.last_drill)">复用到提问</button>
    </div>
    <div class="mem-grid">
      <div><span class="k">当前口径</span><span class="v">{{ mem.metric || '—' }}</span></div>
      <div><span class="k">时间范围</span><span class="v">{{ timeText() }}</span></div>
      <div><span class="k">拆解维度</span><span class="v">{{ dimsText() }}</span></div>
      <div><span class="k">上次下钻</span><span class="v">{{ drillText() }}</span></div>
    </div>
    <p class="hint">后端按「调用者 + session_id」隔离，重启后可从持久层恢复；此处只读。</p>
  </section>
</template>

<style scoped>
.mem { padding: 12px 14px; }
.mem-head { display: flex; align-items: center; gap: 8px; }
.kicker { font-family: var(--mono); font-size: 10px; color: var(--text-muted); letter-spacing: .6px; }
.ghost { margin-left: auto; border: 1px solid var(--border); background: transparent; color: var(--text);
         border-radius: 6px; padding: 3px 9px; font-size: 11px; cursor: pointer; }
.ghost + .ghost { margin-left: 0; }
.ghost:hover:not(:disabled) { color: var(--brand); border-color: var(--brand); }
.ghost:disabled { opacity: .6; cursor: not-allowed; }
.mem-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 8px; margin-top: 9px; }
.mem-grid > div { display: flex; flex-direction: column; gap: 3px; min-width: 0; padding: 7px 9px;
                  border-radius: 8px; background: var(--surface-muted); border: 1px solid var(--border); }
.k { font-size: 10.5px; color: var(--text-muted); }
.v { font-size: 12px; color: var(--text); font-family: var(--mono); overflow: hidden;
     text-overflow: ellipsis; white-space: nowrap; }
.hint { margin: 8px 0 0; font-size: 10.5px; color: var(--text-muted); }
</style>
