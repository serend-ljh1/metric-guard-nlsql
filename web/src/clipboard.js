/**
 * 文本复制：优先 Clipboard API（安全上下文且授权时），失败自动回退到隐藏 textarea + execCommand。
 * 返回 boolean，不抛异常；调用方据结果给 toast / 按钮状态。
 */
export async function copyToClipboard(text) {
  const s = String(text || '')
  if (!s) return false
  try {
    if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(s)
      return true
    }
  } catch { /* 非安全上下文 / 权限被拒 / headless → 走回退 */ }
  try {
    if (typeof document === 'undefined') return false
    const ta = document.createElement('textarea')
    ta.value = s
    ta.setAttribute('readonly', '')
    ta.style.position = 'fixed'
    ta.style.top = '-1000px'
    ta.style.opacity = '0'
    document.body.appendChild(ta)
    ta.select()
    ta.setSelectionRange(0, s.length)
    const ok = document.execCommand('copy')
    ta.remove()
    return !!ok
  } catch { return false }
}
