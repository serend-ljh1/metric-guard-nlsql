// toast.js 单测（node:test）：空消息忽略、自动清除、连续触发重置计时。
import test from 'node:test'
import assert from 'node:assert/strict'
import { showToast, toastMsg } from './toast.js'

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

test('空白消息被忽略', () => {
  toastMsg.value = 'keep'
  showToast('   ')
  assert.equal(toastMsg.value, 'keep')
  toastMsg.value = ''
})

test('showToast 显示文本并按时自动清除', async () => {
  showToast('SQL 已复制', 15)
  assert.equal(toastMsg.value, 'SQL 已复制')
  await sleep(35)
  assert.equal(toastMsg.value, '')
})

test('连续触发时后一条覆盖并重置计时器', async () => {
  showToast('first', 40)
  await sleep(5)
  showToast('second', 15)
  assert.equal(toastMsg.value, 'second')
  await sleep(25)
  assert.equal(toastMsg.value, '')
})
