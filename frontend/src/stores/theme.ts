/**
 * 主题（浅色 / 深色）：只做一件事——把 `data-theme` 挂到 <html> 上，
 * 具体配色全部交给 styles/main.css 里的令牌（:root[data-theme="dark"] 覆盖）。
 *
 * 两个约定：
 * - 首屏不闪白：index.html 里有段内联脚本，在 CSS 之前就把 data-theme 写好；
 *   这里再 apply 一次是幂等的，负责把「没有内联脚本」的场景（比如单测）也兜住；
 * - 选择存 localStorage（'akai.theme'），下次打开沿用，不跟随后端配置——
 *   深色偏好看设备/环境，不适合塞进 config.json 让整台机器共用。
 */

import { defineStore } from 'pinia'
import { ref, watch } from 'vue'

export type ThemeMode = 'light' | 'dark'

const KEY = 'akai.theme'
/** ECharts / xterm 这类不吃 CSS 变量的绘制层，靠它感知主题变化后重绘 */
export const themeTick = ref(0)

function read(): ThemeMode {
  // ?theme=dark|light 优先级最高：方便截图/分享固定配色，且只影响本次打开，不写回偏好
  try {
    const q = new URLSearchParams(location.search).get('theme')
    if (q === 'dark' || q === 'light') return q
  } catch {
    /* 非浏览器环境（单测）没有 location，走下面 */
  }
  try {
    return localStorage.getItem(KEY) === 'dark' ? 'dark' : 'light'
  } catch {
    return 'light'
  }
}

/** URL 指定的主题是一次性的，别被 watch 写进 localStorage 顶掉用户的偏好 */
const pinned = (() => {
  try {
    const q = new URLSearchParams(location.search).get('theme')
    return q === 'dark' || q === 'light'
  } catch {
    return false
  }
})()

function apply(mode: ThemeMode) {
  const root = document.documentElement
  root.dataset.theme = mode
  // 让浏览器把滚动条、输入框、下拉的原生控件一起换皮
  root.style.colorScheme = mode
  themeTick.value += 1
}

export const useThemeStore = defineStore('theme', () => {
  const mode = ref<ThemeMode>(read())
  apply(mode.value)

  watch(mode, (m) => {
    apply(m)
    if (pinned) return
    try {
      localStorage.setItem(KEY, m)
    } catch {
      /* 隐私模式下写不了，忽略：只是下次打开回到默认色 */
    }
  })

  function toggle() {
    mode.value = mode.value === 'dark' ? 'light' : 'dark'
  }

  function set(m: ThemeMode) {
    mode.value = m
  }

  return { mode, toggle, set }
})
