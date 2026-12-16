/**
 * 归因分享卡片：把一次分析的核心结论画成 1200×675 PNG 供论文/答辩直接引用。
 * 纯 Canvas 2D，零新增依赖；不上传、不联网，全部在浏览器本地完成。
 * 视觉与前端 v2 一致：暖纸底 + 墨黑字 + 黄铜金点缀（学术简报感）。
 */
function wrapText(ctx, text, maxWidth, maxLines) {
  const out = []
  let line = ''
  for (const ch of String(text || '')) {
    if (ctx.measureText(line + ch).width > maxWidth && line) {
      out.push(line)
      line = ch
      if (out.length >= maxLines) break
    } else line += ch
  }
  if (line && out.length < maxLines) out.push(line)
  if (out.length >= maxLines && out[maxLines - 1]) out[maxLines - 1] = out[maxLines - 1].slice(0, -1) + '…'
  return out
}

function fmt(v) {
  const n = Number(v) || 0
  const a = Math.abs(n)
  if (a >= 1e8) return (n / 1e8).toFixed(2) + '亿'
  if (a >= 1e4) return (n / 1e4).toFixed(a >= 1e5 ? 0 : 1) + '万'
  return n.toFixed(2)
}
function signed(v) {
  const n = Number(v) || 0
  return (n > 0 ? '+' : n < 0 ? '−' : '') + fmt(Math.abs(n))
}

export function downloadShareCard(final) {
  if (!final) return
  const W = 1200, H = 675
  const canvas = document.createElement('canvas')
  canvas.width = W; canvas.height = H
  const ctx = canvas.getContext('2d')
  const SANS = '"Inter", "Segoe UI", "Microsoft YaHei", sans-serif'
  const SERIF = '"Noto Serif SC", "Songti SC", "SimSun", Georgia, serif'
  const MONO = 'Consolas, "Courier New", monospace'
  const paper = '#f1ede4', surface = '#fbf9f4', ink = '#1b1d20', muted = '#6d675c'
  const line = '#e2dccd', bronze = '#8f6128', accent = '#2c5861', red = '#b03a2e'

  // 纸底 + 内框（细边框，不再画工程网格）
  ctx.fillStyle = paper; ctx.fillRect(0, 0, W, H)
  ctx.fillStyle = surface; ctx.fillRect(24, 24, W - 48, H - 48)
  ctx.strokeStyle = line; ctx.lineWidth = 1; ctx.strokeRect(24.5, 24.5, W - 49, H - 49)

  // 页眉：黄铜竖条 + 等宽 kicker
  ctx.fillStyle = bronze; ctx.fillRect(64, 68, 5, 34)
  ctx.fillStyle = muted; ctx.font = `500 13px ${MONO}`
  ctx.fillText('METRIC GUARD  /  ATTRIBUTION CARD', 84, 84)
  ctx.fillStyle = accent; ctx.font = `500 13px ${MONO}`
  ctx.fillText((final.analysis_id || '').slice(0, 28), W - 330, 84)
  ctx.strokeStyle = line; ctx.beginPath(); ctx.moveTo(64, 118); ctx.lineTo(W - 64, 118); ctx.stroke()

  // 问题（衬线标题）
  ctx.fillStyle = ink; ctx.font = `600 31px ${SERIF}`
  wrapText(ctx, final.question || '', W - 150, 2).forEach((l, i) => ctx.fillText(l, 64, 164 + i * 42))

  // 核心指标：大号百分比 + 当期/上期
  const s = final.chart?.summary || {}
  const pct = Number(s.change_pct || 0) * 100
  ctx.fillStyle = muted; ctx.font = `13px ${SANS}`
  ctx.fillText(s.metric_name || final.metric_name || '指标', 64, 272)
  ctx.fillStyle = pct < 0 ? red : accent; ctx.font = `600 52px ${SERIF}`
  ctx.fillText(`${pct >= 0 ? '+' : '−'}${Math.abs(pct).toFixed(1)}%`, 64, 330)
  ctx.fillStyle = muted; ctx.font = `13px ${MONO}`
  ctx.fillText(`当期 ${fmt(s.current)}    上期 ${fmt(s.previous)}`, 64, 358)

  // 竖分隔线 + 结论（右侧文案栏）
  ctx.strokeStyle = line; ctx.beginPath(); ctx.moveTo(400, 252); ctx.lineTo(400, 430); ctx.stroke()
  ctx.fillStyle = muted; ctx.font = `11px ${MONO}`
  ctx.fillText('DIAGNOSIS / 诊断结论', 428, 272)
  ctx.fillStyle = ink; ctx.font = `16px ${SANS}`
  wrapText(ctx, final.conclusion || '', W - 492, 5).forEach((l, i) => ctx.fillText(l, 428, 304 + i * 28))

  // 底部 Top3 主因
  ctx.strokeStyle = line; ctx.beginPath(); ctx.moveTo(64, 462); ctx.lineTo(W - 64, 462); ctx.stroke()
  ctx.fillStyle = muted; ctx.font = `11px ${MONO}`
  ctx.fillText('TOP CONTRIBUTORS / 主因', 64, 486)
  const tops = (final.attribution?.top_contributors || []).slice(0, 3)
  let x = 64
  const colW = (W - 128) / 3
  tops.forEach((c) => {
    const d = Number(c.delta) || 0
    const label = `${c.dim_name || c.dim || ''} · ${c.key_label || c.key || ''}`
    ctx.fillStyle = muted; ctx.font = `12.5px ${SANS}`
    ctx.fillText(label.length > 18 ? label.slice(0, 17) + '…' : label, x, 518)
    ctx.fillStyle = d < 0 ? red : bronze; ctx.font = `600 19px ${MONO}`
    ctx.fillText(signed(d), x, 548)
    x += colW
  })

  // 页脚
  ctx.strokeStyle = line; ctx.beginPath(); ctx.moveTo(64, H - 78); ctx.lineTo(W - 64, H - 78); ctx.stroke()
  ctx.fillStyle = muted; ctx.font = `11px ${MONO}`
  ctx.fillText('确定性编译 · 六 Agent 编排 · 口径可追溯', 64, H - 48)
  ctx.fillText(new Date().toLocaleDateString('zh-CN'), W - 190, H - 48)

  const a = document.createElement('a')
  a.download = `metric-guard-${(final.analysis_id || 'card').slice(0, 18)}.png`
  a.href = canvas.toDataURL('image/png')
  a.click()
}
