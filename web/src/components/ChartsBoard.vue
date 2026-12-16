<script setup>
// 归因可视化：主视图（瀑布）+ 辅视图（主因贡献 / 因子拆解）+ 下钻链。
// 只消费后端 final.chart 现有结构，不改数据契约、不新增后端调用。
import { ref, reactive, computed, onMounted, onBeforeUnmount, watch, nextTick } from 'vue'
import { chartColors, theme as uiTheme } from '../theme'
import { showToast } from '../toast'
// ECharts 按需引入（此前 `import * as echarts` 全量打包 ~1.2MB）：
// 只注册本组件实际用到的 图表（line/bar/pie）+ 组件（grid/tooltip/legend/graphic）。
import * as echarts from 'echarts/core'
import { BarChart, LineChart, PieChart } from 'echarts/charts'
import { AxisPointerComponent, GraphicComponent, GridComponent, LegendComponent, TooltipComponent } from 'echarts/components'
import { LabelLayout } from 'echarts/features'
import { CanvasRenderer } from 'echarts/renderers'

echarts.use([BarChart, LineChart, PieChart, AxisPointerComponent, GridComponent,
             TooltipComponent, LegendComponent, GraphicComponent, LabelLayout, CanvasRenderer])

const props = defineProps({
  chart: { type: Object, default: null },
  metric_name: { type: String, default: '' },
  attribution: { type: Object, default: null },
})

const els = {
  waterfall: ref(null),
  share: ref(null),
  factors: ref(null),
}
const drawn = reactive({ waterfall: false, share: false, factors: false })
let charts = {}


function fmtNum(v) {
  const n = Number(v) || 0
  const a = Math.abs(n)
  if (a >= 1e8) return (n / 1e8).toFixed(2) + '亿'
  if (a >= 1e4) return (n / 1e4).toFixed(a >= 1e5 ? 0 : 1) + '万'
  if (a >= 100) return n.toFixed(0)
  if (a >= 1) return n.toFixed(1)
  return n.toFixed(2)
}
function fmtSigned(v) {
  const n = Number(v) || 0
  return (n > 0 ? '+' : n < 0 ? '−' : '') + fmtNum(Math.abs(n))
}

const summary = computed(() => props.chart?.summary || {})
// change_pct 后端存的是比例（-0.2084 = -20.8%）；旧版只拼了 fmtSigned 没 ×100，会把 -20.8% 显示成 -0.2%。
const changePct = computed(() => Number(summary.value.change_pct || 0) * 100)
const changeText = computed(() => {
  const n = changePct.value
  return (n > 0 ? '+' : n < 0 ? '−' : '') + Math.abs(n).toFixed(1) + '%'
})
const changeDown = computed(() => changePct.value < 0)
const hasDrill = computed(() => !!(props.chart?.tree && props.chart.tree.length))
const drillPath = computed(() => {
  const name = props.chart?.tree?.[0]?.name || ''
  const parts = name.split(/\s*(?:→|->|›|>|\/)\s*/).map(s => s.trim()).filter(Boolean)
  return (parts.length ? parts : (name ? [name] : [])).map(p => p.replace(/\s*=\s*/, ' = '))
})
// 后端子节点名形如「订单状态「已送达」变化-84031.42」，拆成「维度 = 值」+ 变化数值，
// 否则 breadcrumb 里会塞进一长串原始文本，既不细致也读不出量级。
const drillLeaves = computed(() =>
  (props.chart?.tree?.[0]?.children || []).map(ch => {
    const raw = String(ch.name || '')
    const m = raw.match(/^(.+?)「(.+?)」变化\s*(-?[\d.]+)$/)
    if (m) return { label: `${m[1]} = ${m[2]}`, delta: Number(m[3]) }
    return { label: raw, delta: Number(ch.value) || 0 }
  }).filter(x => x.label))

// ---- 反事实推演：复用归因主因 delta，滑块调制"若该因子只产生 X% 影响" ----
// 线性敏感性模拟，不是因果反事实；基准=当期，恢复因子到 0 影响相当于把该 delta 抹掉。
const whatIfItems = computed(() =>
  (props.attribution?.top_contributors || []).slice(0, 5).map(c => ({
    key: `${c.dim || ''}·${c.key_label || c.key || ''}`,
    dim: c.dim_name || c.dim || '',
    label: c.key_label || c.key || '',
    delta: Number(c.delta) || 0,
    z: c.z_score ?? null,
  })))
const whatIfFactors = reactive({})
watch(whatIfItems, (items) => {
  items.forEach((it, i) => { if (whatIfFactors[i] == null) whatIfFactors[i] = 100 })
}, { immediate: true })
const whatIfBase = computed(() => Number(summary.value.current) || 0)
const whatIfValue = computed(() =>
  whatIfBase.value + whatIfItems.value.reduce(
    (acc, it, i) => acc + it.delta * ((Number(whatIfFactors[i] ?? 100) - 100) / 100), 0))
const whatIfDelta = computed(() => whatIfValue.value - whatIfBase.value)
function resetWhatIf() { whatIfItems.value.forEach((_, i) => { whatIfFactors[i] = 100 }) }

function disposeAll() {
  for (const k in charts) { charts[k]?.dispose() }
  charts = {}
}

function render() {
  const c = props.chart
  const theme = chartColors()
  const palette = theme.palette
  disposeAll()
  for (const k in drawn) drawn[k] = false
  if (!c) return
  const common = {
    backgroundColor: 'transparent',
    textStyle: { color: theme.text, fontFamily: 'Inter, Segoe UI, sans-serif' },
    animationDuration: 420,
  }

  // ---- 主视图：归因瀑布（上期 / 主因增量 / 当期 三段语义都正确） ----
  const wEl = els.waterfall.value
  if (wEl && c.waterfall && (c.waterfall.labels || []).length) {
    const w = c.waterfall
    const labels = w.labels || []
    const n = labels.length
    if (n >= 2) {
      const prev = Number(summary.value.previous ?? w.values?.[0] ?? 0)
      const cur = Number(summary.value.current ?? (prev + (w.deltas || []).reduce((a, b) => a + (Number(b) || 0), 0)))
      const raw = (w.deltas || []).map(v => Number(v) || 0)
      // 首/last 是总量柱，不能当增量画；末位 delta 是"其他/残差"，由当期总量柱体现。
      const deltaVals = Array.from({ length: n }, (_, i) =>
        (i === 0 || i === n - 1) ? 0 : (Number(raw[i]) || 0))
      // 三条 series 一律与 labels 一一对应：连接线不再生成 2n-1 个点，
      // 否则 tooltip 的 dataIndex 会越界写成 undefined，axisPointer 也画不全。
      let running = prev
      const linkVals = Array(n).fill(prev)
      linkVals[0] = prev
      for (let i = 1; i < n - 1; i++) {
        running += deltaVals[i]
        linkVals[i] = running
      }
      linkVals[n - 1] = cur

      const totalData = Array.from({ length: n }, (_, i) => {
        if (i !== 0 && i !== n - 1) return null
        const v = i === 0 ? prev : cur
        return {
          value: v,
          itemStyle: { color: i === 0 ? theme.neutral : theme.accent, borderRadius: [5, 5, 0, 0] },
          label: { show: true, position: 'top', color: theme.text, fontSize: 11,
                   formatter: () => fmtNum(v) },
        }
      })
      // 增量柱悬浮在累计基线上（[min,max] 区间柱），连接线才真正贴着每根柱的边缘。
      const deltaData = Array.from({ length: n }, (_, i) => {
        if (i === 0 || i === n - 1) return null
        const d = deltaVals[i]
        const base = linkVals[i - 1]
        const end = base + d
        return {
          value: [Math.min(base, end), Math.max(base, end)],
          itemStyle: { color: d >= 0 ? theme.brand : theme.danger, borderRadius: [5, 5, 0, 0] },
          label: { show: true, position: d >= 0 ? 'top' : 'bottom', color: theme.text, fontSize: 11,
                   formatter: () => fmtSigned(d) },
        }
      })

      charts.waterfall = echarts.init(wEl)
      drawn.waterfall = true
      charts.waterfall.setOption({
        ...common,
        grid: { left: 8, right: 16, top: 34, bottom: 4, containLabel: true },
        tooltip: { trigger: 'axis', backgroundColor: theme.tooltipBg, borderColor: theme.tooltipBorder,
                   textStyle: { color: theme.text },
                   axisPointer: { type: 'line', snap: true,
                                  lineStyle: { color: theme.accent, width: 1, type: 'dashed' } },
                   formatter: (ps) => {
                     const p = (ps || []).find(x => x && x.dataIndex != null)
                     if (!p) return ''
                     const i = Math.max(0, Math.min(n - 1, p.dataIndex))
                     const isEnd = i === 0 || i === n - 1
                     const name = labels[i] || '—'
                     const val = deltaVals[i] || (i === 0 ? prev : cur)
                     return `${name}<br/>${isEnd ? fmtNum(val) : fmtSigned(val)}`
                   } },
        xAxis: { type: 'category', data: labels, axisLabel: { color: theme.muted, interval: 0,
                 fontSize: 10, rotate: labels.length > 5 ? 18 : 0 },
                 axisLine: { lineStyle: { color: theme.line } }, axisTick: { show: false } },
        yAxis: { type: 'value', splitLine: { lineStyle: { color: theme.line, type: 'dashed' } },
                 axisLabel: { color: theme.muted, fontSize: 10, formatter: v => fmtNum(v) } },
        series: [
          { name: '连接', type: 'line', data: linkVals, step: 'end', symbol: 'none', silent: true,
            lineStyle: { color: theme.muted, width: 1, type: 'dashed' }, z: 1 },
          { name: '上期/当期', type: 'bar', barWidth: '42%', data: totalData, z: 2 },
          { name: '主因增量', type: 'bar', barWidth: '42%', data: deltaData, z: 3 },
        ],
      })
    }
  }

  // ---- 辅视图一：主因贡献（按 |delta| 排序，Top1 标主因，带占比） ----
  const sEl = els.share.value
  if (sEl && c.share && (c.share.dims || []).length) {
    const pairs = (c.share.dims || []).map((d, i) => ({ dim: d, val: Number(c.share.values?.[i]) || 0 }))
      .sort((a, b) => Math.abs(b.val) - Math.abs(a.val))
    const totalAbs = pairs.reduce((a, p) => a + Math.abs(p.val), 0) || 1
    const data = pairs.map((p, i) => ({
      value: Math.abs(p.val),
      name: p.dim,
      itemStyle: { color: i === 0 ? (p.val >= 0 ? theme.brand : theme.danger)
                                : (p.val >= 0 ? theme.accent : theme.danger),
                   borderRadius: [0, 5, 5, 0], opacity: i === 0 ? 1 : 0.78 },
      label: { show: true, position: 'right', color: theme.text, fontSize: 10,
               formatter: () => `${fmtSigned(p.val)} · ${(Math.abs(p.val) / totalAbs * 100).toFixed(0)}%` },
    }))
    charts.share = echarts.init(sEl)
    drawn.share = true
    charts.share.setOption({
      ...common,
      grid: { left: 8, right: 92, top: 12, bottom: 8, containLabel: true },
      tooltip: { trigger: 'item', backgroundColor: theme.tooltipBg, borderColor: theme.tooltipBorder,
                 textStyle: { color: theme.text }, formatter: p => `${p.name}<br/>${fmtSigned(pairs[p.dataIndex]?.val || 0)}` },
      xAxis: { type: 'value', splitLine: { lineStyle: { color: theme.line, type: 'dashed' } },
               axisLabel: { show: false } },
      yAxis: { type: 'category', inverse: true, data: pairs.map(p => p.dim),
               axisLabel: { color: theme.text, fontSize: 10, width: 92, overflow: 'truncate' },
               axisLine: { show: false }, axisTick: { show: false } },
      series: [{ type: 'bar', barWidth: 12, data }],
    })
  }

  // ---- 辅视图二：因子拆解（补回后端已算的 interaction，环心写主因） ----
  const fEl = els.factors.value
  if (fEl && c.factors && (c.factors.labels || []).length) {
    const items = (c.factors.labels || []).map((l, i) => ({
      name: l, value: Number(c.factors.shares?.[i]) || 0,
      itemStyle: { color: palette[i % palette.length] },
    }))
    const inter = Number(c.factors.interaction) || 0
    if (inter > 0) items.push({ name: '交互项', value: inter, itemStyle: { color: theme.neutral } })
    const top = [...items].sort((a, b) => b.value - a.value)[0] || { name: '', value: 0 }
    charts.factors = echarts.init(fEl)
    drawn.factors = true
    charts.factors.setOption({
      ...common,
      tooltip: { trigger: 'item', backgroundColor: theme.tooltipBg, borderColor: theme.tooltipBorder,
                 textStyle: { color: theme.text }, formatter: '{b}: {c}%' },
      legend: { bottom: 0, itemWidth: 9, itemHeight: 9, textStyle: { color: theme.muted, fontSize: 10 } },
      graphic: [
        { type: 'text', left: 'center', top: '36%', silent: true,
          style: { text: top.name, fill: theme.text, fontSize: 12, textAlign: 'center' } },
        { type: 'text', left: 'center', top: '46%', silent: true,
          style: { text: `${top.value.toFixed(1)}%`, fill: theme.brand, fontSize: 18, textAlign: 'center' } },
      ],
      series: [{
        type: 'pie', radius: ['43%', '68%'], center: ['50%', '46%'],
        avoidLabelOverlap: true, data: items,
        label: { color: theme.muted, fontSize: 10, formatter: '{b} {c}%' },
        itemStyle: { borderColor: theme.pieBorder, borderWidth: 2, borderRadius: 4 },
      }],
    })
  }
}

function resizeAll() { for (const k in charts) charts[k]?.resize() }
function exportChart(key, name) {
  const c = charts[key]
  if (!c) return
  const url = c.getDataURL({ type: 'png', pixelRatio: 2,
                             backgroundColor: chartColors().dark ? '#15191d' : '#fbf9f4' })
  const a = document.createElement('a')
  a.href = url
  a.download = `metric-guard-${name}.png`
  a.click()
  showToast('图表 PNG 已导出')
}
onMounted(() => { render(); window.addEventListener('resize', resizeAll) })
onBeforeUnmount(() => { disposeAll(); window.removeEventListener('resize', resizeAll) })
watch(() => props.chart, () => nextTick(render))
watch(uiTheme, () => nextTick(render))
</script>

<template>
  <section v-if="chart" class="board">
    <div class="card main">
      <div class="card-head">
        <span class="num">01</span>
        <div class="head-text">
          <h3>归因瀑布</h3>
          <p>{{ metric_name || '指标' }} 从上期到当期的变化</p>
        </div>
        <span class="badge" :class="changeDown ? 'down' : ''">{{ changeText }}</span>
        <button class="dl" type="button" :disabled="!drawn.waterfall"
                title="导出当前图表 PNG" @click="exportChart('waterfall', 'waterfall')">PNG</button>
      </div>
      <div class="plot" :ref="el => (els.waterfall.value = el)"></div>
      <div v-if="!drawn.waterfall" class="ph">暂无可比的当期 / 上期数据</div>
      <div v-if="whatIfItems.length" class="whatif">
        <div class="whatif-head">
          <span class="kicker">Counterfactual / 线性敏感性推演</span>
          <button class="reset" @click="resetWhatIf">重置</button>
        </div>
        <p class="whatif-hint">若某主因的影响只按设定比例发生，指标会变成多少（非因果反事实）。</p>
        <div class="whatif-value">
          <span>模拟值 <b>{{ fmtNum(whatIfValue) }}</b></span>
          <span :class="whatIfDelta < 0 ? 'down' : 'up'">{{ fmtSigned(whatIfDelta) }}</span>
        </div>
        <div v-for="(it, i) in whatIfItems" :key="it.key + i" class="whatif-row">
          <span class="wi-label" :title="it.key">{{ it.dim }} · {{ it.label }}</span>
          <input v-model.number="whatIfFactors[i]" type="range" min="0" max="150" step="5" />
          <span class="wi-pct">{{ whatIfFactors[i] }}%</span>
        </div>
      </div>
    </div>

    <div class="card aux">
      <div class="card-head">
        <span class="num">02</span>
        <div class="head-text"><h3>主因贡献</h3><p>按影响绝对值排序 · Top1 高亮</p></div>
        <button class="dl" type="button" :disabled="!drawn.share"
                title="导出当前图表 PNG" @click="exportChart('share', 'share')">PNG</button>
      </div>
      <div class="plot" :ref="el => (els.share.value = el)"></div>
      <div v-if="!drawn.share" class="ph">本次无可拆解的维度主因</div>
    </div>

    <div class="card aux">
      <div class="card-head">
        <span class="num">03</span>
        <div class="head-text"><h3>因子拆解</h3><p>量价分解 · 含交互项</p></div>
        <button class="dl" type="button" :disabled="!drawn.factors"
                title="导出当前图表 PNG" @click="exportChart('factors', 'factors')">PNG</button>
      </div>
      <div class="plot" :ref="el => (els.factors.value = el)"></div>
      <div v-if="!drawn.factors" class="ph">本次未做量价分解（问「订单少了还是客单价低了」才会有）</div>
    </div>

    <div class="card crumb">
      <div class="card-head">
        <span class="num">04</span>
        <div class="head-text"><h3>下钻链</h3><p>沿路径逐层定位主因</p></div>
        <span class="state">{{ hasDrill ? '已下钻' : '未下钻' }}</span>
      </div>
      <div v-if="hasDrill" class="crumb-body">
        <div class="crumbs">
          <template v-for="(p, i) in drillPath" :key="'p' + i">
            <span v-if="i" class="sep">›</span><span class="chip">{{ p }}</span>
          </template>
        </div>
        <div class="leaves">
          <div v-for="(l, i) in drillLeaves" :key="'l' + i" class="leaf">
            <span class="leaf-label">{{ l.label }}</span>
            <span class="leaf-delta" :class="l.delta < 0 ? 'down' : 'up'">{{ fmtSigned(l.delta) }}</span>
          </div>
        </div>
      </div>
      <p v-else class="empty">本次未下钻；追问某个维度值后会出现在这里。</p>
    </div>
  </section>
</template>

<style scoped>
.board { display: grid; grid-template-columns: minmax(0, 1.35fr) minmax(0, 1fr); gap: 12px; }
.card { position: relative; min-width: 0; background: var(--surface); border: 1px solid var(--border);
        border-radius: 14px; padding: 15px 16px; box-shadow: var(--shadow); }
.card.main { grid-row: span 2; min-height: 424px; }
.card.aux { min-height: 206px; }
.card.crumb { grid-column: 1 / -1; min-height: 92px; }
.card-head { display: flex; align-items: flex-start; gap: 9px; margin-bottom: 6px; }
.num { font-family: var(--mono); font-size: 10.5px; color: var(--text-muted); padding-top: 3px; }
.head-text { min-width: 0; }
.head-text h3 { margin: 0; font-size: 14px; font-weight: 600; color: var(--text); }
.head-text p { margin: 2px 0 0; font-size: 11.5px; color: var(--text-muted); }
.badge, .state { margin-left: auto; flex: none; font-family: var(--mono); font-size: 11px;
                 padding: 3px 9px; border-radius: 999px; color: var(--brand-2); background: var(--brand-soft); }
.badge.down { color: var(--danger); background: var(--danger-soft); }
.dl { margin-left: 6px; flex: none; border: 1px solid var(--border); background: transparent;
      color: var(--text-muted); border-radius: 7px; padding: 3px 8px; font-family: var(--mono);
      font-size: 10px; letter-spacing: .04em; transition: .15s; }
.dl:hover:not(:disabled) { color: var(--brand-2); border-color: var(--brand); }
.dl:disabled { opacity: .4; cursor: not-allowed; }
.aux .dl { margin-left: auto; }
.state { color: var(--text-muted); background: var(--surface-muted); }
.whatif { margin-top: 10px; padding-top: 10px; border-top: 1px solid var(--border); }
.whatif-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.kicker { font-family: var(--mono); font-size: 10px; color: var(--text-muted); letter-spacing: .6px; }
.reset { border: 1px solid var(--border); background: transparent; color: var(--text-muted);
         border-radius: 6px; padding: 2px 8px; font-size: 11px; cursor: pointer; }
.reset:hover { color: var(--brand); border-color: var(--brand); }
.whatif-hint { margin: 4px 0 8px; font-size: 11px; color: var(--text-muted); }
.whatif-value { display: flex; align-items: baseline; gap: 12px; margin-bottom: 8px;
                font-size: 12px; color: var(--text-muted); }
.whatif-value b { font-family: var(--mono); font-size: 16px; color: var(--text); }
.whatif-value .down { color: var(--danger); font-family: var(--mono); }
.whatif-value .up { color: var(--brand); font-family: var(--mono); }
.whatif-row { display: grid; grid-template-columns: minmax(0, 1fr) 100px 38px; align-items: center;
              gap: 8px; margin-top: 5px; }
.wi-label { font-size: 11px; color: var(--text-muted); overflow: hidden;
            text-overflow: ellipsis; white-space: nowrap; }
.wi-pct { font-family: var(--mono); font-size: 10.5px; color: var(--text); text-align: right; }
input[type=range] { width: 100%; accent-color: var(--brand); height: 14px; }
.plot { width: 100%; height: 330px; }
.aux .plot { height: 152px; }
.ph { position: absolute; inset: 58px 14px 12px; display: flex; align-items: center; justify-content: center;
      text-align: center; padding: 12px; color: var(--text-muted); font-size: 12.5px;
      background: var(--surface-muted); border: 1px dashed var(--border); border-radius: 10px; }
.crumb-body { margin-top: 10px; }
.crumbs { display: flex; align-items: center; flex-wrap: wrap; gap: 7px; }
.chip { font-size: 12px; padding: 5px 10px; border-radius: 7px; background: var(--surface-2); color: var(--text); }
.sep { color: var(--text-muted); }
.leaves { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 8px; margin-top: 9px; }
.leaf { display: flex; align-items: baseline; justify-content: space-between; gap: 10px; min-width: 0;
        padding: 7px 10px; border-radius: 8px; background: var(--surface-muted); border: 1px solid var(--border); }
.leaf-label { font-size: 11.5px; color: var(--text); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.leaf-delta { flex: none; font-family: var(--mono); font-size: 11.5px; }
.leaf-delta.down { color: var(--danger); }
.leaf-delta.up { color: var(--brand); }
.empty { margin: 12px 0 0; color: var(--text-muted); font-size: 12.5px; }
@media (max-width: 820px) {
  .board { grid-template-columns: 1fr; }
  .card.main { grid-row: auto; }
  .card.crumb { grid-column: auto; }
}
</style>
