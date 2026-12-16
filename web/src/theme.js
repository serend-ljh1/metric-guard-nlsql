/**
 * 主题状态：纸墨（浅色，默认）与曜石（深色）。
 * 只做三件事：读本地偏好 → 写 <html data-theme> → 给 ECharts 提供同一套配色。
 * 不引入额外依赖，也不改变任何数据契约。
 */
import { ref, watch } from 'vue'

const STORAGE_KEY = 'sqlpa.theme'
const MODES = ['light', 'dark']

function loadInitial() {
  try {
    const saved = localStorage.getItem(STORAGE_KEY)
    if (MODES.includes(saved)) return saved
  } catch { /* 隐私模式/无 localStorage：忽略，走默认浅色 */ }
  return 'light'
}

export const theme = ref(loadInitial())

export function applyTheme() {
  if (typeof document !== 'undefined') {
    document.documentElement.dataset.theme = theme.value
    const meta = document.querySelector('meta[name="theme-color"]')
    if (meta) meta.setAttribute('content', theme.value === 'dark' ? '#0b0d0f' : '#f1ede4')
  }
  try { localStorage.setItem(STORAGE_KEY, theme.value) } catch { /* ignore */ }
}

applyTheme()
watch(theme, applyTheme)

export function initTheme() {
  applyTheme()
}

export function toggleTheme() {
  theme.value = theme.value === 'dark' ? 'light' : 'dark'
}

/**
 * ECharts 配色（与 CSS 变量同一套语义，绘图区透明以透出卡片底色）。
 * 每次 render 时调用，主题切换会触发图表重绘。
 */
export function chartColors() {
  if (theme.value === 'dark') {
    return {
      dark: true,
      text: '#eee8dc', muted: '#a49d90', brand: '#d2a25e', accent: '#8ab3b8',
      ok: '#63bf94', danger: '#e07a68', warn: '#e2b55f',
      line: '#252b31', neutral: '#4a535b',
      tooltipBg: '#1a1f24', tooltipBorder: '#3b444c', pieBorder: '#0b0d0f',
      palette: ['#d2a25e', '#8ab3b8', '#b9a98e', '#c98a72', '#5c6670'],
    }
  }
  return {
    dark: false,
    text: '#1b1d20', muted: '#6d675c', brand: '#8f6128', accent: '#2c5861',
    ok: '#2f6b4f', danger: '#b03a2e', warn: '#946400',
    line: '#e2dccd', neutral: '#b7ab95',
    tooltipBg: '#fbf9f4', tooltipBorder: '#d5cdbc', pieBorder: '#f1ede4',
    palette: ['#8f6128', '#2c5861', '#8c7a5c', '#8a4e3c', '#c2b39a'],
  }
}
