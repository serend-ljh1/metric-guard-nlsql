// shareCard.js 单测（node:test）：用假 Canvas/DOM 验证 1200×675 图卡绘制与下载触发。
import test from 'node:test'
import assert from 'node:assert/strict'
import { downloadShareCard } from './shareCard.js'

const docDesc = Object.getOwnPropertyDescriptor(globalThis, 'document')

function installFakeDom() {
  const calls = { fillText: [], fillRect: [], created: [] }
  const ctx = {
    measureText: (s) => ({ width: [...String(s)].length * 9 }),
    fillText: (text, x, y) => calls.fillText.push({ text, x, y }),
    fillRect: (...a) => calls.fillRect.push(a),
    strokeRect: () => {},
    beginPath: () => {},
    moveTo: () => {},
    lineTo: () => {},
    stroke: () => {},
  }
  const canvas = { width: 0, height: 0, getContext: () => ctx,
                   toDataURL: () => 'data:image/png;base64,FAKE' }
  const anchor = { download: '', href: '', clicked: false,
                   click() { this.clicked = true } }
  const fakeDocument = {
    createElement(tag) {
      calls.created.push(tag)
      if (tag === 'canvas') return canvas
      if (tag === 'a') return anchor
      throw new Error('unexpected element: ' + tag)
    },
  }
  Object.defineProperty(globalThis, 'document', { value: fakeDocument, configurable: true, writable: true })
  return { calls, canvas, anchor }
}

function restoreDoc() {
  if (docDesc) Object.defineProperty(globalThis, 'document', docDesc)
  else delete globalThis.document
}

test('downloadShareCard 绘制完整图卡并触发 PNG 下载', () => {
  const { calls, canvas, anchor } = installFakeDom()
  try {
    downloadShareCard({
      analysis_id: 'abc123def',
      question: '2018年6月 GMV 为什么比上月跌？请给出主要贡献维度并解释',
      metric_name: 'GMV',
      chart: { summary: { metric_name: 'GMV', change_pct: -0.2084,
                          current: 100000, previous: 126000 } },
      conclusion: '主要受 SP 州下滑影响，建议优先核查该州重点品类的促销与履约情况，并关注自然波动。',
      attribution: {
        top_contributors: [
          { dim_name: '州', key_label: 'SP', delta: -12345.6 },
          { dim_name: '品类', key_label: 'bed_bath_table', delta: -800.2 },
        ],
      },
    })
    assert.equal(canvas.width, 1200)
    assert.equal(canvas.height, 675)
    assert.ok(calls.fillRect.length >= 2)
    const texts = calls.fillText.map((x) => x.text)
    assert.ok(texts.some((t) => t.includes('METRIC GUARD')))
    assert.ok(texts.some((t) => t.includes('DIAGNOSIS / 诊断结论')))
    assert.ok(texts.some((t) => t.includes('TOP CONTRIBUTORS / 主因')))
    assert.ok(texts.includes('−20.8%'))
    assert.ok(texts.some((t) => t.includes('口径可追溯')))
    assert.equal(anchor.href, 'data:image/png;base64,FAKE')
    assert.equal(anchor.download, 'metric-guard-abc123def.png')
    assert.equal(anchor.clicked, true)
  } finally { restoreDoc() }
})

test('downloadShareCard 空载荷直接返回；字段缺失也不抛错', () => {
  const { calls, anchor } = installFakeDom()
  try {
    downloadShareCard(null)
    assert.deepEqual(calls.created, [])

    downloadShareCard({})
    assert.deepEqual(calls.created, ['canvas', 'a'])
    const texts = calls.fillText.map((x) => x.text)
    assert.ok(texts.includes('+0.0%'))
    assert.equal(anchor.download, 'metric-guard-card.png')
    assert.equal(anchor.clicked, true)
  } finally { restoreDoc() }
})
