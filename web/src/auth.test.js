// auth.js 的单元测试（node:test，零额外依赖）：鉴权头合并 / 登出所有设备。
import test from 'node:test'
import assert from 'node:assert/strict'
import { authToken, authHeaders, setToken, listSessions, logoutAll } from './auth.js'

test('authHeaders：无 token 不带头，有 token 带 X-API-Token 且保留额外头', () => {
  setToken('', null)
  assert.deepEqual(authHeaders({ 'Content-Type': 'application/json' }),
                   { 'Content-Type': 'application/json' })
  setToken('tok-123', null)
  assert.equal(authToken.value, 'tok-123')
  const h = authHeaders({ Accept: 'application/json' })
  assert.equal(h['X-API-Token'], 'tok-123')
  assert.equal(h.Accept, 'application/json')
  setToken('', null)
})

test('logoutAll：DELETE /api/auth/sessions、携带当前 token，成功后清本地 token', async () => {
  const calls = []
  const orig = globalThis.fetch
  globalThis.fetch = async (url, opts = {}) => {
    calls.push({ url, method: opts.method || 'GET', headers: opts.headers || {} })
    return { ok: true, status: 200, json: async () => ({ ok: true, revoked: 2 }) }
  }
  try {
    setToken('tok-abc', { username: 'u', role: 'analyst', source: 'session' })
    const res = await logoutAll()
    assert.equal(res.revoked, 2)
    assert.equal(calls[0].url, '/api/auth/sessions')
    assert.equal(calls[0].method, 'DELETE')
    assert.equal(calls[0].headers['X-API-Token'], 'tok-abc')
    assert.equal(authToken.value, '')
  } finally {
    globalThis.fetch = orig
    setToken('', null)
  }
})

test('listSessions：GET /api/auth/sessions 返回会话列表；失败时抛出后端 detail', async () => {
  const orig = globalThis.fetch
  try {
    globalThis.fetch = async () => ({
      ok: true, status: 200,
      json: async () => ({ count: 1, items: [{ id: 'abcd1234', current: true }] }),
    })
    const res = await listSessions()
    assert.equal(res.count, 1)
    assert.equal(res.items[0].current, true)

    globalThis.fetch = async () => ({
      ok: false, status: 401, json: async () => ({ detail: '未登录' }),
    })
    await assert.rejects(() => listSessions(), /未登录/)
  } finally {
    globalThis.fetch = orig
  }
})
