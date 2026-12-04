/**
 * Markdown 编辑器里的 Tab：**在光标处插入缩进**（不是整行缩进）。
 *
 * 缩进单位按上下文挑，尽量不破坏 Markdown 语义：
 * - 代码围栏内 → 4 个半角空格（代码要真空格）；
 * - 列表行 → 2 个半角空格（只有半角才算嵌套，全角会被当成正文内容）；
 * - 其余正文 → 3 个全角空格（半角缩进渲染后会被吃掉、视觉上看不出来，
 *   而本项目周报/整理的续行惯例就是 3 个全角空格）。
 *
 * 只返回「该插什么 / 该退几个字符」，真正改 DOM 由调用方用 execCommand 做，
 * 这样 Ctrl+Z 还能退回（直接给 textarea.value 赋值会把浏览器撤销栈冲掉）。
 */

const FULL = '\u3000'
const FULL_UNIT = FULL + FULL + FULL

/** 光标之前是否还在未闭合的代码围栏里 */
export function insideFence(text: string, pos: number): boolean {
  const head = text.slice(0, pos)
  const n = (head.match(/^\s*(```+|~~~+)/gm) || []).length
  return n % 2 === 1
}

/** 光标所在行 */
export function lineAt(text: string, pos: number): string {
  const ls = text.lastIndexOf('\n', pos - 1) + 1
  const nl = text.indexOf('\n', pos)
  return text.slice(ls, nl < 0 ? text.length : nl)
}

/** 这一下该插入什么缩进 */
export function indentUnit(line: string, inFence: boolean): string {
  if (inFence) return '    '
  // 已缩进的列表行（含全角缩进）也要认出来，避免越缩越歪
  if (/^\s*(?:[-*+]|\d+[.)])\s/.test(line)) return '  '
  return FULL_UNIT
}

/**
 * 光标前紧邻着一个缩进单位时返回它的长度，否则 0。
 * 从大到小试，保证 Shift+Tab 一次退回一级。
 */
export function trailingIndent(text: string, pos: number): number {
  const before = text.slice(0, pos)
  if (before.endsWith('\t')) return 1
  if (before.endsWith(FULL_UNIT)) return FULL_UNIT.length
  if (before.endsWith(FULL)) return 1
  if (before.endsWith('    ')) return 4
  if (before.endsWith('  ')) return 2
  if (before.endsWith(' ')) return 1
  return 0
}

/**
 * 在 textarea 里执行一次 Tab / Shift+Tab：只动光标这一处，不碰其它行。
 * 优先走 execCommand，保住浏览器原生撤销栈（Ctrl+Z 能退回去）；
 * 不支持时退回手工拼接。返回是否真的改了内容。
 */
export function applyTabIndent(ta: HTMLTextAreaElement, outdent: boolean): boolean {
  const text = ta.value
  const s = ta.selectionStart
  const e = ta.selectionEnd

  if (outdent) {
    const n = trailingIndent(text, s)
    if (!n) return false
    const from = s - n
    ta.setSelectionRange(from, Math.max(e, s))
    if (!document.execCommand('delete')) {
      ta.value = text.slice(0, from) + text.slice(Math.max(e, s))
    }
    ta.setSelectionRange(from, from)
    return true
  }

  const unit = indentUnit(lineAt(text, s), insideFence(text, s))
  ta.setSelectionRange(s, e)
  if (!document.execCommand('insertText', false, unit)) {
    ta.value = text.slice(0, s) + unit + text.slice(e)
    ta.setSelectionRange(s + unit.length, s + unit.length)
  }
  return true
}
