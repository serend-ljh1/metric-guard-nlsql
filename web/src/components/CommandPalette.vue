<script setup>
// 全局命令面板（⌘K / Ctrl+K）：历史问题、官方口径、页签跳转，键盘可全流程操作。
import { ref, computed, nextTick, onMounted, onBeforeUnmount, watch } from 'vue'
import { authHeaders } from '../auth'

const props = defineProps({ open: { type: Boolean, default: false } })
const emit = defineEmits(['close', 'question', 'tab'])
const q = ref('')
const input = ref(null)
const box = ref(null)
let prevFocus = null
const history = ref([])
const metrics = ref([])
const sel = ref(0)
const tabs = [
  { key: 'analyze', label: '分析台', hint: '提问与归因' },
  { key: 'governance', label: '治理看板', hint: '口径冲突与审计' },
  { key: 'metrics', label: '指标中心', hint: '指标与维度治理' },
  { key: 'workspace', label: '我的工作台', hint: '历史 / 收藏 / 标注' },
  { key: 'admin', label: '系统管理', hint: '数据源 / 用户 / 存储' },
]

async function load() {
  try {
    const r = await fetch('/api/history?limit=40', { headers: authHeaders() })
    const j = await r.json().catch(() => ({}))
    history.value = (j.items || []).map(x => x.user_input || x.question || '').filter(Boolean)
  } catch { history.value = [] }
  try {
    const r = await fetch('/api/metrics', { headers: authHeaders() })
    const j = await r.json().catch(() => ({}))
    metrics.value = j.metrics || []
  } catch { metrics.value = [] }
}

const groups = computed(() => {
  const kw = q.value.trim().toLowerCase()
  const hit = s => !kw || String(s).toLowerCase().includes(kw)
  const out = []
  const tq = tabs.filter(t => hit(t.label) || hit(t.hint))
  if (tq.length) out.push({ label: '跳转', items: tq.map(t => ({ kind: 'tab', title: t.label, sub: t.hint, val: t.key })) })
  const hq = [...new Set(history.value)].filter(hit).slice(0, 8)
  if (hq.length) out.push({ label: '历史问题', items: hq.map(h => ({ kind: 'question', title: h, sub: '复用到分析台', val: h })) })
  const mq = metrics.value.filter(m => hit(m.name) || hit(m.key)).slice(0, 8)
  if (mq.length) out.push({ label: '官方口径', items: mq.map(m => ({ kind: 'metric', title: m.name, sub: m.key, val: m.key })) })
  return out
})
const flat = computed(() => groups.value.flatMap(g => g.items))
watch(q, () => { sel.value = 0 })

function choose(item) {
  if (!item) return
  if (item.kind === 'tab') emit('tab', item.val)
  else if (item.kind === 'question') emit('question', item.val)
  else emit('question', `统计${item.title}`)
  emit('close')
}
function onKey(e) {
  if (!props.open) return
  if (e.key === 'Escape') { e.preventDefault(); emit('close'); return }
  if (e.key === 'Tab') {
    // 焦点陷阱：Tab / Shift+Tab 在面板内循环，不把焦点漏到背后的页面
    const root = box.value
    if (!root) return
    const els = [...root.querySelectorAll('button:not([disabled]), input:not([disabled]), [tabindex]:not([tabindex="-1"])')]
    if (!els.length) { e.preventDefault(); return }
    const first = els[0], last = els[els.length - 1]
    const active = document.activeElement
    if (e.shiftKey && (active === first || !root.contains(active))) { e.preventDefault(); last.focus() }
    else if (!e.shiftKey && (active === last || !root.contains(active))) { e.preventDefault(); first.focus() }
    return
  }
  if (e.key === 'ArrowDown') { e.preventDefault(); sel.value = Math.min(sel.value + 1, flat.value.length - 1) }
  if (e.key === 'ArrowUp') { e.preventDefault(); sel.value = Math.max(sel.value - 1, 0) }
  if (e.key === 'Enter') { e.preventDefault(); choose(flat.value[sel.value]) }
}
function globalKey(e) {
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
    e.preventDefault(); emit('close', { toggle: true })
  }
}
onMounted(() => { load(); window.addEventListener('keydown', globalKey); window.addEventListener('keydown', onKey) })
onBeforeUnmount(() => { window.removeEventListener('keydown', globalKey); window.removeEventListener('keydown', onKey) })
watch(() => props.open, async (v) => {
  if (v) {
    prevFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null
    await nextTick()
    input.value?.focus()
    load()
  } else {
    await nextTick()
    const back = prevFocus
    prevFocus = null
    // 打开时焦点元素还在且不是 body → 原路还原；否则回退到搜索触发按钮，避免焦点丢到 body
    if (back && back.isConnected && back !== document.body && typeof back.focus === 'function') {
      back.focus()
    } else {
      document.querySelector('.op-btn.search')?.focus()
    }
  }
})
</script>

<template>
  <div v-if="open" class="mask" @click.self="emit('close')">
    <div ref="box" class="palette" role="dialog" aria-modal="true" aria-label="命令面板">
      <div class="p-row">
        <span class="glyph" aria-hidden="true">⌕</span>
        <input ref="input" v-model="q" placeholder="搜索问题、口径或页签…"
               aria-label="搜索问题、口径或页签" />
        <span class="esc">ESC</span>
      </div>
      <div class="results" role="listbox" aria-label="搜索结果">
        <template v-for="g in groups" :key="g.label">
          <div class="g-label">{{ g.label }}</div>
          <button v-for="it in g.items" :key="it.kind + it.val" role="option"
                  :aria-selected="Boolean(flat[sel] && flat[sel].val === it.val && flat[sel].kind === it.kind)"
                  :class="['item', { on: flat[sel] && flat[sel].val === it.val && flat[sel].kind === it.kind }]"
                  @click="choose(it)">
            <span class="i-title">{{ it.title }}</span><span class="i-sub">{{ it.sub }}</span>
          </button>
        </template>
        <p v-if="!flat.length" class="no">没有匹配项</p>
      </div>
      <div class="foot"><span>↑↓ 选择</span><span>↵ 执行</span><span>ESC 关闭</span></div>
    </div>
  </div>
</template>

<style scoped>
.mask { position: fixed; inset: 0; display: flex; align-items: flex-start; justify-content: center;
        padding-top: 14vh; background: var(--scrim); z-index: 90; backdrop-filter: blur(4px); }
.palette { width: min(560px, 92vw); max-height: 62vh; overflow: hidden; display: flex; flex-direction: column;
           background: var(--surface); border: 1px solid var(--border); border-radius: 14px;
           box-shadow: var(--shadow-lg); }
.p-row { display: flex; align-items: center; gap: 10px; padding: 12px 14px; border-bottom: 1px solid var(--border); }
.glyph { color: var(--brand); font-size: 18px; }
.p-row input { flex: 1; min-width: 0; background: transparent; border: none; outline: none;
               color: var(--text); font-size: 14px; }
.esc { font-family: var(--mono); font-size: 10px; color: var(--text-muted); border: 1px solid var(--border);
       border-radius: 4px; padding: 2px 5px; }
.results { overflow-y: auto; padding: 6px; }
.g-label { font-family: var(--mono); font-size: 10px; color: var(--text-muted); padding: 8px 8px 4px; }
.item { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; width: 100%;
        padding: 8px 10px; border: none; border-radius: 8px; background: transparent; color: var(--text);
        text-align: left; cursor: pointer; }
.item:hover, .item.on { background: var(--surface-muted); }
.i-title { font-size: 13px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.i-sub { flex: none; font-size: 10.5px; color: var(--text-muted); }
.no { padding: 16px; text-align: center; color: var(--text-muted); font-size: 12px; }
.foot { display: flex; gap: 16px; padding: 8px 14px; border-top: 1px solid var(--border);
        font-size: 10.5px; color: var(--text-muted); }
</style>
