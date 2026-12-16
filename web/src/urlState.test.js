// urlState.js 的纯函数单测（node:test）：hash 生成/解析可逆，非法值降级。
import test from 'node:test'
import assert from 'node:assert/strict'
import { parseHash, buildHash, VIEW_KEYS } from './urlState.js'

test('buildHash → parseHash 可逆（含中文、空格与 & ? # 特殊字符）', () => {
  for (const v of VIEW_KEYS) {
    for (const q of ['', '2018年6月 GMV 为什么比上月跌？', 'a&b=c?d#e / 100%']) {
      const h = buildHash(v, q)
      const p = parseHash(h)
      assert.equal(p.view, v)
      assert.equal(p.question, q)
    }
  }
})

test('parseHash 容错：空串、旧格式、未知视图、无 hash 前缀', () => {
  assert.deepEqual(parseHash(''), { view: null, question: '' })
  assert.deepEqual(parseHash('#'), { view: null, question: '' })
  assert.equal(parseHash('#/unknown?q=hi').view, null)
  assert.equal(parseHash('#/unknown?q=hi').question, 'hi')
  assert.equal(parseHash('governance?q=x').view, 'governance')
  assert.equal(parseHash('governance?q=x').question, 'x')
})

test('buildHash 对非法 view 回退 analyze；parseHash 截断超长问题', () => {
  assert.equal(buildHash('nope', ''), '#/analyze')
  assert.equal(buildHash('metrics', ''), '#/metrics')
  const long = 'x'.repeat(500)
  assert.equal(parseHash(buildHash('analyze', long)).question.length, 200)
})
