// clipboard.js 单测（node:test）：Clipboard API 优先，失败/不可用时回退 textarea+execCommand。
import test from 'node:test'
import assert from 'node:assert/strict'
import { copyToClipboard } from './clipboard.js'

const navDesc = Object.getOwnPropertyDescriptor(globalThis, 'navigator')
const docDesc = Object.getOwnPropertyDescriptor(globalThis, 'document')

function setNavigator(v) {
  Object.defineProperty(globalThis, 'navigator', { value: v, configurable: true, writable: true })
}
function setDocument(v) {
  Object.defineProperty(globalThis, 'document', { value: v, configurable: true, writable: true })
}
function restoreEnv() {
  if (navDesc) Object.defineProperty(globalThis, 'navigator', navDesc)
  else delete globalThis.navigator
  if (docDesc) Object.defineProperty(globalThis, 'document', docDesc)
  else delete globalThis.document
}

test('空文本直接返回 false，不触碰剪贴板', async () => {
  let touched = false
  setNavigator({ clipboard: { writeText: async () => { touched = true } } })
  try {
    assert.equal(await copyToClipboard(''), false)
    assert.equal(touched, false)
  } finally { restoreEnv() }
})

test('Clipboard API 可用时写入文本并返回 true', async () => {
  let written = ''
  setNavigator({ clipboard: { writeText: async (s) => { written = s } } })
  try {
    assert.equal(await copyToClipboard('SELECT 1'), true)
    assert.equal(written, 'SELECT 1')
  } finally { restoreEnv() }
})

test('Clipboard API 拒绝时回退 textarea + execCommand', async () => {
  let ta = null
  let copiedCmd = ''
  setNavigator({
    clipboard: { writeText: async () => { throw new Error('denied') } },
  })
  setDocument({
    createElement(tag) {
      assert.equal(tag, 'textarea')
      ta = {
        value: '', style: {}, attrs: {}, selected: false, removed: false,
        setAttribute(k, v) { this.attrs[k] = v },
        select() { this.selected = true },
        setSelectionRange() {},
        remove() { this.removed = true },
      }
      return ta
    },
    body: { appendChild(el) { assert.equal(el, ta) } },
    execCommand(cmd) { copiedCmd = cmd; return true },
  })
  try {
    assert.equal(await copyToClipboard('SELECT 42'), true)
    assert.equal(ta.value, 'SELECT 42')
    assert.equal(ta.attrs.readonly, '')
    assert.equal(ta.selected, true)
    assert.equal(copiedCmd, 'copy')
    assert.equal(ta.removed, true)
  } finally { restoreEnv() }
})

test('回退命令返回 false 或环境缺失时返回 false', async () => {
  setNavigator({})
  setDocument({
    createElement() { return { style: {}, setAttribute() {}, select() {}, setSelectionRange() {}, remove() {} } },
    body: { appendChild() {} },
    execCommand() { return false },
  })
  try {
    assert.equal(await copyToClipboard('abc'), false)
    // document 不可用（如 SSR/worker）→ 安全返回 false
    Object.defineProperty(globalThis, 'document', { value: undefined, configurable: true, writable: true })
    assert.equal(await copyToClipboard('abc'), false)
  } finally { restoreEnv() }
})
