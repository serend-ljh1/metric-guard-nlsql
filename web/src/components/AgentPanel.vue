<script setup>
// Agent 执行面板：三段式呈现「编排管线 → 执行时间线 → 决策轨迹」。
// 旧版只是逐张卡片罗列，看不出编排关系；现在顶部给出整条管线的状态总览，
// 下方用导轨把每个环节串起来，决策轨迹单独收进带标签的区块。
import { computed, defineProps } from 'vue'

const props = defineProps({
  agents: { type: Array, default: () => [] },
  streaming: { type: Boolean, default: false },
})

const doneCount = computed(() => props.agents.filter((a) => a.status === 'done').length)

/** 把"选中"对象压成一行可读文本（供决策轨迹展示）。 */
function fmtChosen(c) {
  if (!c || typeof c !== 'object') return ''
  const parts = []
  for (const [k, v] of Object.entries(c)) {
    if (v === null || v === undefined || v === '') continue
    let s
    if (Array.isArray(v)) s = v.map((x) => (typeof x === 'object' ? JSON.stringify(x) : String(x))).join(', ')
    else if (typeof v === 'object') s = JSON.stringify(v)
    else s = String(v)
    if (s.length > 60) s = s.slice(0, 57) + '…'
    parts.push(k + '=' + s)
  }
  return parts.join(' · ')
}

/** 门控判据的可读文本（z / p / α / 结论）。 */
function fmtGate(g) {
  if (!g || typeof g !== 'object') return ''
  const parts = []
  if (g.threshold_pct !== undefined && g.threshold_pct !== null) parts.push('α=' + g.threshold_pct)
  if (g.z !== undefined && g.z !== null) parts.push('z=' + g.z)
  if (g.p_value !== undefined && g.p_value !== null) parts.push('p=' + g.p_value)
  if (g.tested === false) parts.push('未做显著性检验')
  if (g.conclusion) parts.push('→ ' + g.conclusion)
  return parts.join(' · ')
}

function statusText(s) {
  if (s === 'done') return '已完成'
  if (s === 'running') return '执行中'
  return '待执行'
}
</script>

<template>
  <section class="panel">
    <div class="panel-head">
      <div class="head-left">
        <span class="kicker">Agent Orchestration</span>
        <h2>协作执行链路</h2>
      </div>
      <span class="head-state">
        <i v-if="props.streaming" class="live-dot"></i>
        {{ props.streaming ? '编排进行中' : (props.agents.length ? `${doneCount} / ${props.agents.length} 环节完成` : '等待任务') }}
      </span>
    </div>

    <!-- ① 管线总览：让"一个接一个"变成一眼可见的编排拓扑 -->
    <div v-if="props.agents.length" class="pipeline">
      <div class="pipe-track">
        <template v-for="(a, i) in props.agents" :key="a.name">
          <div class="pipe-node" :class="a.status" :title="a.name">
            <span class="node-idx">{{ String(i + 1).padStart(2, '0') }}</span>
            <span class="node-name">{{ a.name }}</span>
            <span class="node-state">{{ a.status === 'done' ? '✓' : (a.status === 'running' ? '◆' : '·') }}</span>
          </div>
          <span v-if="i < props.agents.length - 1" class="pipe-link"
                :class="{ conducted: a.status === 'done' }"></span>
        </template>
      </div>
    </div>

    <!-- 空态：用扫描环暗示"编排器待命"，而不是一句干巴巴的提示 -->
    <div v-if="!props.agents.length" class="empty">
      <div class="scope"><span class="sweep"></span><i></i></div>
      <span class="kicker">Awaiting orchestration</span>
      <p>提交问题后，各 Agent 的执行步骤与决策依据会在这里逐层展开</p>
    </div>

    <!-- ② 时间线：左侧导轨把环节串成一条可追溯的执行流 -->
    <div v-if="props.agents.length" class="flow">
      <div v-for="(a, i) in props.agents" :key="a.name" class="agent"
           :class="{ running: a.status === 'running' }">
        <div class="rail">
          <span class="rail-dot" :class="a.status"></span>
          <span v-if="i < props.agents.length - 1" class="rail-line"
                :class="{ conducted: a.status === 'done' }"></span>
        </div>

        <div class="agent-body">
          <div class="agent-row">
            <span class="idx">{{ String(i + 1).padStart(2, '0') }}</span>
            <div class="ident">
              <strong>{{ a.name }}</strong>
              <span class="role">{{ a.role }}</span>
            </div>
            <span class="status" :class="a.status">{{ statusText(a.status) }}</span>
          </div>

          <p v-if="a.detail" class="detail">{{ a.detail }}</p>

          <ul v-if="a.steps.length" class="steps">
            <li v-for="(s, j) in a.steps" :key="j">
              <span class="step-dot"></span>
              <span class="st">{{ s.stage }}</span>
              <span class="step-detail">{{ s.detail }}</span>
            </li>
          </ul>

          <!-- ③ 决策轨迹：候选 / 选中 / 被拒+原因 / 门控判据，回答"为什么这么选" -->
          <div v-if="a.decisions && a.decisions.length" class="decisions">
            <div class="dec-label">
              <span class="kicker">Decision Trace</span>
              <span class="kicker">{{ a.decisions.length }} 条</span>
            </div>
            <div v-for="(d, k) in a.decisions" :key="k" class="dec">
              <div class="dec-head">
                <span class="dst">{{ d.stage }}</span>
                <span class="dtxt">{{ d.detail }}</span>
                <span v-if="d.candidates.length" class="dcand">候选 {{ d.candidates.length }}</span>
              </div>
              <p v-if="d.chosen" class="dchosen">✓ 选中：{{ fmtChosen(d.chosen) }}</p>
              <ul v-if="d.rejected.length" class="drej">
                <li v-for="(r, m) in d.rejected" :key="m">
                  <span class="x">✗</span>{{ r.option }}<span v-if="r.reason"> · {{ r.reason }}</span>
                </li>
              </ul>
              <p v-if="d.gate" class="dgate">门控：{{ fmtGate(d.gate) }}</p>
            </div>
          </div>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
.panel { margin-bottom: 16px; padding: 18px 20px 16px; background: var(--surface);
         border: 1px solid var(--border); border-radius: var(--radius); box-shadow: var(--shadow); }
.panel-head { display: flex; align-items: flex-end; justify-content: space-between;
              gap: 14px; margin-bottom: 14px; }
.head-left { display: flex; flex-direction: column; gap: 4px; }
.panel-head h2 { margin: 0; font-size: 16px; font-weight: 650; letter-spacing: .01em; }
.head-state { font-family: var(--mono); font-size: 11px; color: var(--text-muted);
              padding: 6px 11px; border: 1px solid var(--border); border-radius: 999px;
              background: var(--surface-muted); white-space: nowrap; }
.live-dot { display: inline-block; width: 6px; height: 6px; border-radius: 50%;
            background: var(--brand); margin-right: 7px; vertical-align: middle;
            animation: blink 1.4s ease-in-out infinite; }
@keyframes blink { 50% { opacity: .25; } }

/* ---- 管线总览 ---- */
.pipeline { margin-bottom: 16px; padding: 10px 12px; border: 1px solid var(--border);
            border-radius: 11px; background: var(--surface-muted); overflow-x: auto; }
.pipe-track { display: flex; align-items: center; min-width: max-content; }
.pipe-node { display: flex; align-items: center; gap: 8px; padding: 7px 11px;
             border: 1px solid var(--border); border-radius: 9px; background: var(--surface);
             color: var(--text-muted); font-size: 12px; white-space: nowrap; }
.node-idx { font-family: var(--mono); font-size: 10px; color: var(--text-muted); }
.node-name { max-width: 120px; overflow: hidden; text-overflow: ellipsis; }
.node-state { font-family: var(--mono); font-size: 11px; }
.pipe-node.done { border-color: rgba(var(--brand-rgb), .34); color: var(--text); }
.pipe-node.done .node-state { color: var(--ok); }
.pipe-node.done .node-idx { color: var(--brand); }
.pipe-node.running { border-color: var(--brand); color: var(--text);
                     box-shadow: 0 0 0 3px rgba(var(--brand-rgb), .12); }
.pipe-node.running .node-state { color: var(--brand-2); }
.pipe-link { width: 22px; height: 1px; background: var(--border-strong); flex: none; }
.pipe-link.conducted { background: linear-gradient(90deg, var(--brand), var(--border-strong)); }

/* ---- 空态 ---- */
.empty { padding: 34px 20px; text-align: center; color: var(--text-muted);
         border: 1px dashed var(--border); border-radius: 14px; background: var(--surface-muted); }
.empty .kicker { display: block; margin-top: 12px; }
.empty p { margin: 7px 0 0; font-size: 13px; }
.scope { position: relative; width: 44px; height: 44px; margin: 0 auto;
         border: 1px solid var(--border-strong); border-radius: 50%; overflow: hidden; }
.scope i { position: absolute; inset: 12px; border: 1px solid rgba(var(--brand-rgb), .38);
           border-radius: 50%; }
.sweep { position: absolute; inset: 0; background: conic-gradient(from 0deg,
         transparent 0 72%, rgba(var(--brand-rgb), .34) 92%, transparent 100%);
         animation: scan 2.6s linear infinite; }
@keyframes scan { to { transform: rotate(360deg); } }

/* ---- 时间线 ---- */
.flow { display: flex; flex-direction: column; }
.agent { display: grid; grid-template-columns: 22px 1fr; gap: 10px; }
.rail { position: relative; display: flex; justify-content: center; }
.rail-dot { position: relative; z-index: 1; width: 9px; height: 9px; margin-top: 17px;
            border-radius: 50%; background: var(--surface); border: 2px solid var(--border-strong); }
.rail-dot.done { background: var(--brand); border-color: var(--brand); }
.rail-dot.running { background: var(--warn); border-color: var(--warn);
                    box-shadow: 0 0 0 4px rgba(var(--warn-rgb), .14); }
.rail-line { position: absolute; top: 27px; bottom: -1px; width: 1px; background: var(--border); }
.rail-line.conducted { background: linear-gradient(180deg, rgba(var(--brand-rgb), .6), var(--border)); }

.agent-body { margin-bottom: 10px; padding: 14px 16px; border-radius: 12px;
              border: 1px solid var(--border); background: var(--surface);
              transition: border-color .25s, box-shadow .25s, background .25s; }
.agent-body:hover { border-color: var(--border-strong); }
.agent.running .agent-body { border-color: rgba(var(--warn-rgb), .48);
                             box-shadow: 0 0 0 3px rgba(var(--warn-rgb), .07); }
.agent-row { display: flex; align-items: center; gap: 12px; }
.idx { font-family: var(--mono); font-size: 11px; color: var(--text-muted); }
.ident { display: flex; flex-direction: column; gap: 3px; flex: 1; }
.ident strong { font-size: 14px; font-weight: 650; }
.role { color: var(--text-muted); font-size: 11.5px; }
.status { font-family: var(--mono); font-size: 10.5px; padding: 4px 10px;
          border-radius: 999px; border: 1px solid transparent; }
.status.done { background: var(--ok-soft); color: var(--ok);
               border-color: rgba(var(--ok-rgb), .24); }
.status.running { background: rgba(var(--warn-rgb), .12); color: var(--warn);
                  border-color: rgba(var(--warn-rgb), .26); }
.detail { margin: 11px 0 0; font-size: 13px; color: var(--text-muted); line-height: 1.6; }

.steps { margin: 12px 0 0; padding: 0; list-style: none; display: flex; flex-direction: column; gap: 7px; }
.steps li { display: flex; align-items: baseline; gap: 8px; font-size: 12.5px; line-height: 1.5; }
.step-dot { width: 4px; height: 4px; flex: none; border-radius: 50%; background: var(--border-strong); }
.st { flex: none; font-family: var(--mono); font-size: 10.5px; letter-spacing: .02em;
      color: var(--accent); min-width: 72px; }
.step-detail { color: var(--text-muted); }

/* ---- 决策轨迹 ---- */
.decisions { margin-top: 13px; padding: 11px 12px; display: flex; flex-direction: column; gap: 9px;
             border-radius: 10px; background: var(--surface-muted); border: 1px solid var(--border); }
.dec-label { display: flex; justify-content: space-between; padding-bottom: 7px;
             border-bottom: 1px solid var(--border); }
.dec { display: flex; flex-direction: column; gap: 5px; }
.dec-head { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; }
.dst { font-family: var(--mono); font-size: 10.5px; color: var(--brand-2); }
.dtxt { font-size: 12.5px; }
.dcand { font-family: var(--mono); font-size: 10px; color: var(--text-muted);
         padding: 1px 7px; border: 1px solid var(--border); border-radius: 999px; }
.dchosen { margin: 0; font-size: 11.5px; color: var(--ok); font-family: var(--mono);
           word-break: break-word; }
.drej { margin: 0; padding: 0; list-style: none; display: flex; flex-direction: column; gap: 3px; }
.drej li { font-size: 11.5px; color: var(--text-muted); }
.drej .x { color: var(--danger); margin-right: 6px; font-family: var(--mono); }
.dgate { margin: 0; font-size: 11.5px; color: var(--text-muted); font-family: var(--mono); }
</style>
