/**
 * 轻量全局提示：复制/导出成功后给一次可见反馈，避免"点了没反应"。
 * 单例状态 + 自动消失定时器；不引入任何 UI 依赖。
 */
import { ref } from 'vue'

export const toastMsg = ref('')
let timer = null

export function showToast(msg, ms = 2000) {
  const text = String(msg || '').trim()
  if (!text) return
  toastMsg.value = text
  if (timer) clearTimeout(timer)
  timer = setTimeout(() => {
    toastMsg.value = ''
    timer = null
  }, ms)
}
