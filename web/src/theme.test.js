// theme.js 的纯逻辑单测（node:test）：双主题切换时状态与 ECharts 配色必须同步变化。
import test from 'node:test'
import assert from 'node:assert/strict'
import { theme, toggleTheme, chartColors } from './theme.js'

test('默认纸墨浅色；toggle 到曜石深色并同步图表色板，再切回', () => {
  theme.value = 'light'
  const light = chartColors()
  assert.equal(light.dark, false)
  assert.equal(light.text, '#1b1d20')

  toggleTheme()
  assert.equal(theme.value, 'dark')
  const dark = chartColors()
  assert.equal(dark.dark, true)
  assert.notEqual(dark.brand, light.brand)
  assert.notEqual(dark.text, light.text)
  assert.notDeepEqual(dark.palette, light.palette)

  toggleTheme()
  assert.equal(theme.value, 'light')
  assert.deepEqual(chartColors(), light)
})

test('两套色板的结构一致（下游图表键名不缺失）', () => {
  const keys = Object.keys(chartColors())
  theme.value = 'dark'
  assert.deepEqual(Object.keys(chartColors()).sort(), keys.sort())
  theme.value = 'light'
  assert.deepEqual(Object.keys(chartColors()).sort(), keys.sort())
  for (const c of [chartColors()]) {
    assert.ok(Array.isArray(c.palette) && c.palette.length >= 4)
    for (const k of ['text', 'muted', 'brand', 'accent', 'ok', 'danger', 'line', 'neutral']) {
      assert.match(String(c[k]), /^#[0-9a-f]{6}$/i, k)
    }
  }
})
