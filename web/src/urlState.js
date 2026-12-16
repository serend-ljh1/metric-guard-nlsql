/**
 * URL hash 状态：页签 + 当前问题。
 * 形如 `#/governance?q=...`，刷新/分享链接时不丢当前视图与问题；
 * 解析与生成保持纯函数，便于在 node:test 下单测。
 */
export const VIEW_KEYS = ['analyze', 'governance', 'metrics', 'workspace', 'admin']

export function parseHash(hash) {
  const raw = String(hash || '').replace(/^#\/?/, '')
  const [pathPart, queryPart = ''] = raw.split('?')
  const view = VIEW_KEYS.includes(pathPart) ? pathPart : null
  let question = ''
  try {
    question = new URLSearchParams(queryPart).get('q') || ''
  } catch { question = '' }
  return { view, question: question.slice(0, 200) }
}

export function buildHash(view, question) {
  const v = VIEW_KEYS.includes(view) ? view : 'analyze'
  const q = String(question || '')
  return q ? `#/${v}?q=${encodeURIComponent(q)}` : `#/${v}`
}
