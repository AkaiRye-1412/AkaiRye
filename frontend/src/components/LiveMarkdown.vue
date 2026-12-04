<script setup lang="ts">
/**
 * 单栏「即时渲染」Markdown 编辑区（草稿箱纸面用）。
 *
 * 交互对齐 Obsidian 的 Live Preview：整张纸就是一份文档，没有分屏。
 * - 按空行切块（代码围栏内的空行不切），**非编辑中的块直接显示渲染结果**；
 * - 光标落在哪一块，那一块就临时显示 Markdown 原文（带底色的"源码态"），
 *   光标离开或按回车另起一段，立刻排版回渲染结果；
 * - 回车＝另起一段（列表/引用/代码块内仍是换行），退格在块首可合并到上一段。
 *
 * 渲染复用 rag/md 的 marked + DOMPurify + KaTeX 管线，和笔记预览同一套口径。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { renderMarkdown, toggleTaskLine } from '@/rag/md'
import { useShortcutsStore } from '@/stores/shortcuts'
import { useUiStore } from '@/stores/ui'
import { copyText } from '@/utils/clipboard'
import { imageFilesFrom, uploadImages } from '@/utils/image'
import { applyTabIndent, insideFence } from '@/utils/indent'
import { matchesCombo } from '@/utils/shortcuts'
import { handleWikiClick } from '@/utils/wikilink'

const props = defineProps<{
  modelValue: string
  placeholder?: string
}>()

const emit = defineEmits<{
  'update:modelValue': [string]
  save: []
}>()

const shortcuts = useShortcutsStore()
const ui = useUiStore()

interface Block {
  id: number
  text: string
  /** 与上一块之间原本是否有空行：保存时按原样拼回，不擅自往别人的 .md 里塞空行 */
  gap: boolean
}

let seq = 0
const blocks = ref<Block[]>([])
const editingId = ref<number | null>(null)
const wrapEl = ref<HTMLElement | null>(null)

/** 最近一次向父组件发出的串，用来区分「自己发的」和「外部换纸」 */
let lastEmitted = ''
/** 进入某块编辑时光标应落在的位置 */
let pendingCaret = -1
/** 进块后要顺手选中的字数（外部按文本定位时用，0 = 只放光标） */
let pendingSelect = 0

/** 渲染结果按原文缓存：改一段只重算那一段，长草稿也不卡 */
const htmlCache = new Map<string, string>()
function htmlOf(text: string): string {
  if (!text) return ''
  const hit = htmlCache.get(text)
  if (hit !== undefined) return hit
  const html = renderMarkdown(text)
  if (htmlCache.size > 400) htmlCache.clear()
  htmlCache.set(text, html)
  return html
}

const rendered = computed(() =>
  blocks.value.map((b) => (b.id === editingId.value ? '' : htmlOf(b.text))),
)
const isEmpty = computed(() => !blocks.value.some((b) => b.text.trim()))

/**
 * 切块：空行断块；``` / ~~~ 围栏内的空行不切，保证代码块完整。
 * 另外**标题行也断块**——售后笔记经常「## 小节」紧跟着上一段、中间不留空行，
 * 只按空行切会把整篇正文并成一大块，点进去就是一大片源码，等于没做即时渲染。
 * gap 记录断点原本有没有空行，写回时才能保持原文件的排版习惯。
 */
function splitBlocks(src: string): { text: string; gap: boolean }[] {
  if (!src.trim()) return [{ text: '', gap: false }]
  const out: { text: string; gap: boolean }[] = []
  let cur: string[] = []
  let fence: string | null = null
  /** 当前块开头原本是否带空行 */
  let gap = false
  /** 上一行是不是空行（用来判断「空行断块」） */
  let afterBlank = false

  const flush = () => {
    if (!cur.length) return
    out.push({ text: cur.join('\n'), gap })
    cur = []
    gap = false
  }

  for (const line of src.split('\n')) {
    const m = line.match(/^\s*(```+|~~~+)/)
    if (fence) {
      cur.push(line)
      if (m && line.trim().startsWith(fence)) fence = null
      afterBlank = false
      continue
    }
    if (m) {
      fence = m[1]
      cur.push(line)
      afterBlank = false
      continue
    }
    if (line.trim() === '') {
      flush()
      afterBlank = true
      continue
    }
    // 标题断块：紧贴上一段时也另起，便于单独点开这一节
    if (cur.length && !afterBlank && /^#{1,6}\s/.test(line)) flush()
    if (!cur.length) gap = afterBlank
    cur.push(line)
    afterBlank = false
  }
  flush()
  return out.length ? out : [{ text: '', gap: false }]
}

function parse(src: string) {
  const list = splitBlocks(src)
  blocks.value = list.map((b) => ({ id: ++seq, text: b.text, gap: b.gap }))
}

/** 落盘串：空块不入盘，块之间按原本的空行情况拼接。 */
function serialize(): string {
  let out = ''
  for (const b of blocks.value) {
    const t = b.text.replace(/\s+$/, '')
    if (!t.trim()) continue
    if (out) out += b.gap ? '\n\n' : '\n'
    out += t
  }
  return out
}

function emitValue() {
  const next = serialize()
  if (next === lastEmitted) return
  lastEmitted = next
  emit('update:modelValue', next)
}

onMounted(() => {
  lastEmitted = props.modelValue
  parse(props.modelValue)
  document.addEventListener('keydown', onDocKeydown)
})

onBeforeUnmount(() => {
  document.removeEventListener('keydown', onDocKeydown)
})

// 外部换纸 / 重新载入：整篇替换，退出编辑态（光标交给父组件的 focus()）
watch(
  () => props.modelValue,
  (v) => {
    if (v === lastEmitted) return
    lastEmitted = v
    editingId.value = null
    parse(v)
  },
)

/* ---------------- 选区：跨块选中、复制、删除 ---------------- */

/**
 * 纸面是「渲染态一堆 div + 编辑态一个 textarea」，浏览器原生选区只认 DOM。
 * 拖选跨过好几段时，松手会触发 click → enterEdit，整块 DOM 被换成 textarea，
 * 选区当场消失（于是只能按住左键时才按得了 Ctrl+C）；而渲染态本身又不可编辑，
 * 选中几段按退格毫无反应。这一段就补这两件事：
 *
 * 1. 有选区时一律不切编辑器 → 松手后选区还在，Ctrl+C / 右键复制照常；
 * 2. 选区端点按「渲染文本 → 源码偏移」映射回 Markdown 原文，
 *    Delete / Backspace 能真正删掉（含一次跨多段、多块）；
 * 3. Ctrl+A 只选纸面内容，不把左边的侧栏、标题栏一起圈进去。
 */

/** 渲染文本（已经丢掉 ** # > 这些记号）与源码做 LCS 对齐，得到「渲染第 i 字 → 源码下标」 */
function buildMap(source: string, plain: string): Int32Array {
  const n = plain.length
  const m = source.length
  const map = new Int32Array(n).fill(-1)
  if (!n || !m) return map
  // 超长块退化按比例估算（正常段落远达不到这个规模，纯粹防卡死）
  if (n * m > 900_000) {
    for (let i = 0; i < n; i++) map[i] = Math.min(m - 1, Math.floor(((i + 1) * m) / n))
    return map
  }
  const w = m + 1
  const dp = new Int32Array((n + 1) * w)
  for (let i = 1; i <= n; i++) {
    const code = plain.charCodeAt(i - 1)
    const row = i * w
    const prev = row - w
    for (let j = 1; j <= m; j++) {
      dp[row + j] =
        code === source.charCodeAt(j - 1)
          ? dp[prev + j - 1] + 1
          : Math.max(dp[prev + j], dp[row + j - 1])
    }
  }
  let i = n
  let j = m
  while (i > 0 && j > 0) {
    if (plain.charCodeAt(i - 1) === source.charCodeAt(j - 1)) {
      map[i - 1] = j - 1
      i -= 1
      j -= 1
    } else if (dp[(i - 1) * w + j] >= dp[i * w + j - 1]) i -= 1
    else j -= 1
  }
  // 没对上号的（图片、被渲染器吞掉的符号）顺延到前一个匹配位，保证单调
  let last = 0
  for (let k = 0; k < n; k++) {
    if (map[k] >= 0) last = map[k]
    else map[k] = last
  }
  return map
}

/** 按块原文缓存映射：同一段文本的渲染结果是确定的 */
const mapCache = new Map<string, Int32Array>()

function mapFor(text: string, renderEl: HTMLElement): Int32Array {
  const hit = mapCache.get(text)
  if (hit) return hit
  const map = buildMap(text, plainOf(renderEl))
  if (mapCache.size > 300) mapCache.clear()
  mapCache.set(text, map)
  return map
}

/** 渲染块里的纯文本（去掉复制按钮、KaTeX 的隐藏 MathML 副本，免得和正文对不上） */
function plainOf(el: HTMLElement): string {
  const clone = el.cloneNode(true) as HTMLElement
  clone.querySelectorAll('.code-copy, .katex-mathml').forEach((n) => n.remove())
  return clone.textContent || ''
}

/** 纸面上的块元素，顺序与 blocks 一致 */
function blockEls(): HTMLElement[] {
  const wrap = wrapEl.value
  if (!wrap) return []
  return Array.from(wrap.children).filter(
    (el): el is HTMLElement => el instanceof HTMLElement && el.classList.contains('blk'),
  )
}

/** 选区端点 → 块内「渲染文本偏移」 */
function renderedOffset(renderEl: HTMLElement, node: Node, offset: number): number | null {
  if (node !== renderEl && !renderEl.contains(node)) return null
  const r = document.createRange()
  try {
    r.selectNodeContents(renderEl)
    r.setEnd(node, offset)
  } catch {
    return null
  }
  const holder = document.createElement('div')
  holder.appendChild(r.cloneContents())
  holder.querySelectorAll('.code-copy, .katex-mathml').forEach((n) => n.remove())
  return (holder.textContent || '').length
}

interface Boundary {
  /** 第几块 */
  i: number
  /** 块内源码偏移 */
  off: number
}

/**
 * 选区端点 → (块号, 源码偏移)；落在编辑区/纸面以外返回 null。
 *
 * start=true 表示这是选区起点：要落到「下一个被选中的字符」在源码里的位置，
 * 否则起点会停在 **粗体** 的开头、把两个 * 一起删掉（终点反过来，取上一个字符 +1）。
 * 这就是为什么不传坐标而传 start/end。
 */
function boundaryOf(node: Node | null, offset: number, start: boolean): Boundary | null {
  const wrap = wrapEl.value
  if (!wrap || !node) return null
  const kids = blockEls()
  if (!kids.length) return null

  let blk: HTMLElement | null = null
  /** 块内渲染文本偏移，Infinity 表示「到这一块末尾」 */
  let at = 0

  if (node === wrap) {
    // Ctrl+A 全选纸面时，端点是纸面本身，按子节点序号落到首/尾块
    if (offset <= 0) {
      blk = kids[0]
      at = 0
    } else if (start) {
      blk = kids[Math.min(offset, kids.length - 1)]
      at = 0
    } else {
      blk = kids[Math.min(offset, kids.length) - 1]
      at = Number.POSITIVE_INFINITY
    }
  } else {
    if (!wrap.contains(node)) return null
    const el = node.nodeType === 1 ? (node as HTMLElement) : node.parentElement
    blk = (el?.closest('.blk') as HTMLElement | null) ?? null
    if (!blk || !wrap.contains(blk)) return null
    const renderEl = blk.querySelector('.blk-render') as HTMLElement | null
    if (!renderEl) {
      at = 0
    } else {
      const got = renderedOffset(renderEl, node, offset)
      if (got === null) return null
      at = got
    }
  }

  const i = kids.indexOf(blk as HTMLElement)
  if (i < 0) return null
  const text = blocks.value[i]?.text ?? ''
  if (!text) return { i, off: 0 }
  if (!Number.isFinite(at)) return { i, off: start ? 0 : text.length }
  if (at <= 0) return { i, off: 0 }

  const renderEl = blk!.querySelector('.blk-render') as HTMLElement | null
  if (!renderEl) return { i, off: 0 }
  const map = mapFor(text, renderEl)
  if (at >= map.length) return { i, off: text.length }
  const src = start ? map[at] : map[at - 1] + 1
  return { i, off: Math.min(text.length, src) }
}

/** 当前纸面是不是有正在选中的文字（拖选 / 双击选词 / Ctrl+A 之后都算） */
function hasPaperSelection(): boolean {
  const sel = window.getSelection()
  const wrap = wrapEl.value
  if (!sel || !wrap || sel.isCollapsed || !sel.rangeCount) return false
  if (!wrap.contains(sel.anchorNode) || !wrap.contains(sel.focusNode)) return false
  return !!sel.toString().trim()
}

function keepSelection(ev: MouseEvent): boolean {
  if (!hasPaperSelection()) return false
  ev.preventDefault()
  return true
}

/** 把当前块拼成一整篇（与 serialize 同口径），并记下每块在全文里的起止 */
function flatten(): { text: string; starts: number[]; lens: number[] } {
  let text = ''
  const starts: number[] = []
  const lens: number[] = []
  for (const b of blocks.value) {
    const t = b.text.replace(/\s+$/, '')
    if (!t.trim()) {
      starts.push(-1)
      lens.push(0)
      continue
    }
    if (text) text += b.gap ? '\n\n' : '\n'
    starts.push(text.length)
    lens.push(t.length)
    text += t
  }
  return { text, starts, lens }
}

function absOf(flat: ReturnType<typeof flatten>, p: Boundary): number {
  const st = flat.starts[p.i]
  if (st < 0) {
    // 空块已被 serialize 丢掉：落到它后面最近的一段开头
    for (let k = p.i + 1; k < flat.starts.length; k++) {
      if (flat.starts[k] >= 0) return flat.starts[k]
    }
    return flat.text.length
  }
  return st + Math.min(p.off, flat.lens[p.i])
}

/** 删掉选区对应的原文（可跨块），返回是否真的删了 */
function deleteSelection(range: Range): boolean {
  const a = boundaryOf(range.startContainer, range.startOffset, true)
  const b = boundaryOf(range.endContainer, range.endOffset, false)
  if (!a || !b) return false
  const flat = flatten()
  let s = absOf(flat, a)
  let e = absOf(flat, b)
  if (s > e) [s, e] = [e, s]
  if (e <= s) return false
  const next = flat.text.slice(0, s) + flat.text.slice(e)
  editingId.value = null
  parse(next)
  emitValue()
  window.getSelection()?.removeAllRanges()
  return true
}

function isField(el: EventTarget | null): boolean {
  const e = el as HTMLElement | null
  if (!e || !e.tagName) return false
  const tag = e.tagName
  return tag === 'TEXTAREA' || tag === 'INPUT' || tag === 'SELECT' || e.isContentEditable === true
}

/**
 * 纸面不在编辑态时，键盘事件落在 body 上，只能挂在 document 上接。
 * 正在 textarea 里打字时一律放行原生行为（单块内的选区本来就归浏览器管）。
 */
function onDocKeydown(ev: KeyboardEvent) {
  const wrap = wrapEl.value
  if (!wrap) return
  const mod = ev.ctrlKey || ev.metaKey

  // Ctrl+A：只圈纸面，别把侧栏和标题栏一起选进来
  if (mod && !ev.altKey && !ev.shiftKey && ev.key.toLowerCase() === 'a') {
    if (isField(document.activeElement)) return
    const sel = window.getSelection()
    if (!sel?.anchorNode || !wrap.contains(sel.anchorNode)) return
    ev.preventDefault()
    const r = document.createRange()
    r.selectNodeContents(wrap)
    sel.removeAllRanges()
    sel.addRange(r)
    return
  }

  if (ev.key !== 'Backspace' && ev.key !== 'Delete') return
  if (mod || ev.altKey) return
  if (isField(ev.target)) return

  const sel = window.getSelection()
  if (!sel || sel.isCollapsed || !sel.rangeCount) return
  const range = sel.getRangeAt(0)
  if (!wrap.contains(range.startContainer) || !wrap.contains(range.endContainer)) return
  if (!sel.toString().trim()) return
  if (deleteSelection(range)) ev.preventDefault()
}

/* ---------------- 编辑态 ---------------- */

function autosize(el: HTMLTextAreaElement) {
  el.style.height = 'auto'
  el.style.height = `${el.scrollHeight}px`
}

function focusInput() {
  const ta = wrapEl.value?.querySelector<HTMLTextAreaElement>('textarea.blk-input')
  if (!ta) return
  ta.focus()
  const pos = pendingCaret < 0 ? ta.value.length : Math.min(pendingCaret, ta.value.length)
  const end = pendingSelect > 0 ? Math.min(pos + pendingSelect, ta.value.length) : pos
  ta.setSelectionRange(pos, end)
  pendingCaret = -1
  pendingSelect = 0
  autosize(ta)
  ta.scrollIntoView({ block: 'nearest' })
}

async function enterEdit(i: number, caret = -1) {
  const block = blocks.value[i]
  if (!block) return
  editingId.value = block.id
  pendingCaret = caret
  await nextTick()
  focusInput()
}

/** 空块点击：拖选收尾时别抢焦点（否则选区被 textarea 顶掉） */
function onEmptyClick(ev: MouseEvent, i: number) {
  if (keepSelection(ev)) return
  void enterEdit(i, 0)
}

/** 把点击位置换算成源码里的光标位置（渲染后标记符号消失，只能按文本片段对位）。 */
function caretByPoint(block: Block, el: HTMLElement, x: number, y: number): number {
  const doc = document as Document & {
    caretRangeFromPoint?: (x: number, y: number) => Range | null
    caretPositionFromPoint?: (x: number, y: number) => { offsetNode: Node; offset: number } | null
  }
  let node: Node | null = null
  let offset = 0
  const range = doc.caretRangeFromPoint?.(x, y)
  if (range) {
    node = range.startContainer
    offset = range.startOffset
  } else {
    const pos = doc.caretPositionFromPoint?.(x, y)
    if (pos) {
      node = pos.offsetNode
      offset = pos.offset
    }
  }
  if (!node || !el.contains(node)) return -1

  // 元素起点到点击处的纯文本
  const pre = document.createRange()
  pre.selectNodeContents(el)
  pre.setEnd(node, offset)
  const before = pre.toString()
  if (!before) return 0

  // 用递增的文本片段在原文里定位（渲染时去掉了 ** # > 等标记，片段越长越稳）
  for (let n = Math.min(before.length, 10); n >= 2; n--) {
    const frag = before.slice(before.length - n)
    const at = block.text.lastIndexOf(frag)
    if (at >= 0) return at + n
  }
  return -1
}

async function onRenderClick(ev: MouseEvent, i: number) {
  const target = ev.target as HTMLElement

  // 拖选 / 双击选词之后松手也会触发 click：这时千万别切进源码态，
  // 整块 DOM 一换，选区当场消失（松手后连 Ctrl+C 都复制不到东西）。
  if (keepSelection(ev)) return

  // wiki 链接 [[笔记]]：站内跳转，别落进编辑态（它没有 href，走不了下面那条分支）
  if (handleWikiClick(ev)) return

  // 任务清单：点整行就地勾选/取消（复选框本身 pointer-events:none，见 main.css）
  const taskItem = target.closest('li.task-item') as HTMLElement | null
  if (taskItem) {
    const el = ev.currentTarget as HTMLElement
    const idx = Array.from(el.querySelectorAll('li.task-item')).indexOf(taskItem)
    const next = idx >= 0 ? toggleTaskLine(blocks.value[i].text, idx) : null
    if (next !== null) {
      blocks.value[i].text = next
      emitValue()
      return
    }
  }

  // 代码块「复制」按钮
  const copyBtn = target.closest('.code-copy') as HTMLElement | null
  if (copyBtn) {
    const code = copyBtn.closest('.code-wrap')?.querySelector('pre')?.textContent ?? ''
    const ok = await copyText(code.replace(/\n$/, ''))
    copyBtn.classList.toggle('done', ok)
    const label = copyBtn.querySelector('span')
    if (label) {
      const old = label.textContent
      label.textContent = ok ? '已复制' : '复制失败'
      window.setTimeout(() => {
        copyBtn.classList.remove('done')
        label.textContent = old || '复制'
      }, 1600)
    }
    return
  }

  // 链接照常打开，不进入编辑
  const link = target.closest('a') as HTMLAnchorElement | null
  const href = link?.getAttribute('href')
  if (href) {
    ev.preventDefault()
    window.open(href, '_blank', 'noopener')
    return
  }

  const el = ev.currentTarget as HTMLElement
  await enterEdit(i, caretByPoint(blocks.value[i], el, ev.clientX, ev.clientY))
}

function onInput(ev: Event, i: number) {
  const ta = ev.target as HTMLTextAreaElement
  blocks.value[i].text = ta.value
  autosize(ta)
  emitValue()
}

/** Tab / Shift+Tab：在光标处缩进（execCommand 触发的 input 会走 onInput 同步状态） */
function applyIndent(ta: HTMLTextAreaElement, i: number, outdent: boolean) {
  if (!applyTabIndent(ta, outdent)) return
  blocks.value[i].text = ta.value
  autosize(ta)
  emitValue()
}

/**
 * 失焦后延迟一帧再判断：回车另起一段时会先把旧 textarea 卸载、再聚焦新块，
 * 那次"假失焦"必须忽略，否则刚开的新块立刻又被关掉（焦点丢失、后续打字无响应）。
 */
function onBlur() {
  window.setTimeout(() => {
    const active = document.activeElement
    if (active && wrapEl.value?.contains(active)) return
    if (editingId.value === null) return
    editingId.value = null
    emitValue()
  }, 0)
}

async function insertAfter(i: number, text: string) {
  const nb: Block = { id: ++seq, text, gap: true }
  blocks.value.splice(i + 1, 0, nb)
  editingId.value = nb.id
  pendingCaret = 0
  emitValue()
  await nextTick()
  focusInput()
}

/**
 * 当前行是不是列表/引用：回车要自动续上同样的标记（和 Obsidian 一致）。
 * 有序列表下一个序号 +1；任务清单续一个未勾选的新项。
 */
function listContext(line: string): { indent: string; prefix: string; rest: string } | null {
  let m = line.match(/^(\s*)([-*+])(\s+\[[ xX]\])?(\s+)(.*)$/)
  if (m) {
    return { indent: m[1], prefix: `${m[2]} ${m[3] ? '[ ] ' : ''}`, rest: m[5] }
  }
  m = line.match(/^(\s*)(\d+)([.)])(\s+)(.*)$/)
  if (m) return { indent: m[1], prefix: `${Number(m[2]) + 1}${m[3]} `, rest: m[5] }
  m = line.match(/^(\s*)>\s?(.*)$/)
  if (m) return { indent: m[1], prefix: '> ', rest: m[2] }
  // 表格：回车只在同一块里换行（不补管道符，避免和用户输入的「|」重复），
  // 否则三行被拆成三个块，表格永远拼不起来。空行再回车才另起一段。
  m = line.match(/^(\s*)\|(.*)$/)
  if (m) return { indent: m[1], prefix: '', rest: line.trim() }
  return null
}

function onKeydown(ev: KeyboardEvent, i: number) {
  // 保存键（默认 Ctrl+S，可在「快捷键」里改）：立刻落盘（保存仍由 store 防抖负责）
  if (matchesCombo(ev, shortcuts.bindings.save_note)) {
    ev.preventDefault()
    emit('save')
    return
  }

  const ta = ev.currentTarget as HTMLTextAreaElement
  const start = ta.selectionStart
  const end = ta.selectionEnd
  const text = ta.value

  // Tab / Shift+Tab：在光标处插入/回退一级缩进（textarea 默认把 Tab 当切焦点，按了没反应）
  if (ev.key === 'Tab') {
    ev.preventDefault()
    applyIndent(ta, i, ev.shiftKey)
    return
  }

  // 回车＝另起一段；列表/引用内续行并自动接标记，代码块内换行
  if (ev.key === 'Enter' && !ev.shiftKey && !ev.ctrlKey && !ev.metaKey && !ev.altKey) {
    if (insideFence(text, start)) return
    const before = text.slice(0, start)
    const lineStart = before.lastIndexOf('\n') + 1
    const line = before.slice(lineStart)
    const ctx = listContext(line)

    if (ctx) {
      ev.preventDefault()
      if (ctx.rest.trim() === '') {
        // 空的列表项 → 结束列表，另起一段
        blocks.value[i].text = before.slice(0, lineStart).replace(/\n+$/, '')
        emitValue()
        void insertAfter(i, '')
        return
      }
      const insert = `\n${ctx.indent}${ctx.prefix}`
      const next = before + insert + text.slice(start)
      ta.value = next
      blocks.value[i].text = next
      const pos = start + insert.length
      ta.setSelectionRange(pos, pos)
      autosize(ta)
      emitValue()
      return
    }

    ev.preventDefault()
    blocks.value[i].text = before.replace(/[ \t]+$/, '')
    const right = text.slice(start).replace(/^[ \t]+/, '')
    emitValue()
    void insertAfter(i, right)
    return
  }

  // 块首退格 → 并入上一段
  if (ev.key === 'Backspace' && start === 0 && end === 0 && i > 0) {
    ev.preventDefault()
    const prev = blocks.value[i - 1]
    const caret = prev.text.length
    prev.text = prev.text.replace(/\s+$/, '') + text
    blocks.value.splice(i, 1)
    editingId.value = prev.id
    pendingCaret = caret
    emitValue()
    void nextTick().then(focusInput)
    return
  }

  // 上下箭头跨块移动
  if (ev.key === 'ArrowUp' && start === 0 && i > 0) {
    ev.preventDefault()
    void enterEdit(i - 1, blocks.value[i - 1].text.length)
    return
  }
  if (ev.key === 'ArrowDown' && start === text.length && i < blocks.value.length - 1) {
    ev.preventDefault()
    void enterEdit(i + 1, 0)
  }
}

/** 点纸面空白处（最后一块下方）：落到最后一段继续写 */
function onWrapClick(ev: MouseEvent) {
  if (ev.target !== wrapEl.value) return
  if (keepSelection(ev)) return
  const last = blocks.value.length - 1
  if (last < 0) return
  const target = blocks.value[last]
  if (editingId.value === target.id) {
    // 正在这一段里写：留白处的点击会先把 textarea 弄失焦，这里把焦点还回去，
    // 不然得再点一次才能继续打字（留白加高后这种误触会变常见）。
    focusInput()
    return
  }
  void enterEdit(last, target.text.length)
}

/* ---------------- 图片：粘贴 / 拖入 ---------------- */

const uploading = ref(false)
const dragOver = ref(false)
/** dragenter/dragleave 会在子元素间反复触发，用计数避免提示闪个不停 */
let dragDepth = 0

/** 在块内 pos 处插入文本，返回插入后光标应在的位置 */
function insertText(block: Block, pos: number, text: string): number {
  const before = block.text.slice(0, pos)
  const after = block.text.slice(pos)
  // 图片紧贴文字会被挤在同一行，补个换行让它单独成段
  const lead = before && !before.endsWith('\n') ? '\n' : ''
  const tail = after && !after.startsWith('\n') ? '\n' : ''
  block.text = before + lead + text + tail + after
  emitValue()
  return before.length + lead.length + text.length
}

/** 上传后把 md 塞进目标块；blockId=null 表示拖到纸面空白处（接在末尾） */
async function attachImages(blockId: number | null, files: File[], pos: number) {
  uploading.value = true
  try {
    const mds = await uploadImages(files)
    const text = mds.join('\n\n')
    let block = blockId === null ? null : (blocks.value.find((b) => b.id === blockId) ?? null)
    let caret = pos
    if (!block) {
      const last = blocks.value[blocks.value.length - 1]
      if (last && !last.text.trim()) {
        block = last
      } else {
        block = { id: ++seq, text: '', gap: true }
        blocks.value.push(block)
      }
      caret = 0
    }
    caret = insertText(block, caret, text)

    await nextTick()
    const ta = wrapEl.value?.querySelector<HTMLTextAreaElement>('textarea.blk-input')
    if (ta && editingId.value === block.id) {
      ta.value = block.text
      ta.focus()
      ta.setSelectionRange(caret, caret)
      autosize(ta)
    }
    ui.toast('success', files.length > 1 ? `已插入 ${files.length} 张图片` : '图片已插入')
  } catch (e) {
    ui.toast('error', `图片插入失败：${(e as Error).message}`)
  } finally {
    uploading.value = false
  }
}

function onPaste(ev: ClipboardEvent, i: number) {
  const files = imageFilesFrom(ev.clipboardData)
  if (!files.length) return // 普通文本：交回浏览器默认行为
  ev.preventDefault()
  const ta = ev.target as HTMLTextAreaElement
  const block = blocks.value[i]
  const start = ta.selectionStart
  const end = ta.selectionEnd
  if (end > start) block.text = block.text.slice(0, start) + block.text.slice(end)
  void attachImages(block.id, files, start)
}

function onDragEnter(ev: DragEvent) {
  if (!ev.dataTransfer?.types.includes('Files')) return
  dragDepth += 1
  dragOver.value = true
}

function onDragLeave() {
  dragDepth = Math.max(0, dragDepth - 1)
  if (dragDepth === 0) dragOver.value = false
}

function onDrop(ev: DragEvent) {
  dragDepth = 0
  dragOver.value = false
  const files = imageFilesFrom(ev.dataTransfer)
  if (!files.length) return
  ev.preventDefault()
  const editing = blocks.value.find((b) => b.id === editingId.value)
  if (editing) {
    const ta = wrapEl.value?.querySelector<HTMLTextAreaElement>('textarea.blk-input')
    void attachImages(editing.id, files, ta?.selectionStart ?? editing.text.length)
  } else {
    void attachImages(null, files, 0)
  }
}

/** 供父组件调用：聚焦纸面（面板展开、换纸、切草稿之后） */
function focus() {
  if (!blocks.value.length) parse('')
  const last = blocks.value.length - 1
  const tail = blocks.value[last]
  // 末尾已是空行：直接在那写；否则补一个空块，让整篇保持渲染态（只把这一行留作输入位）
  if (tail.text.trim() === '') {
    void enterEdit(last, tail.text.length)
    return
  }
  void insertAfter(last, '')
}

/**
 * 供父组件调用：把光标落到包含 needle 的那一块，并选中 needle 本身。
 * 用于「插入模板后直接改标题」这类场景——纸面没有行号概念，只能按文本找。
 * 返回是否找到（找不到时调用方可以自己兜底，比如滚到底部）。
 */
function focusText(needle: string): boolean {
  if (!needle) return false
  const i = blocks.value.findIndex((b) => b.text.includes(needle))
  if (i < 0) return false
  const at = blocks.value[i].text.indexOf(needle)
  pendingSelect = needle.length
  void enterEdit(i, at)
  return true
}

defineExpose({ focus, focusText })
</script>

<template>
  <div
    ref="wrapEl"
    class="live-md"
    :class="{ 'drag-in': dragOver }"
    @click="onWrapClick"
    @dragenter.prevent="onDragEnter"
    @dragover.prevent
    @dragleave="onDragLeave"
    @drop.prevent="onDrop"
  >
    <div v-for="(b, i) in blocks" :key="b.id" class="blk">
      <textarea
        v-if="editingId === b.id"
        class="blk-input"
        rows="1"
        spellcheck="false"
        :placeholder="isEmpty ? placeholder : ''"
        :value="b.text"
        @input="onInput($event, i)"
        @keydown="onKeydown($event, i)"
        @paste="onPaste($event, i)"
        @blur="onBlur"
      />
      <div
        v-else-if="b.text.trim()"
        class="blk-render md"
        @click="onRenderClick($event, i)"
        v-html="rendered[i]"
      />
      <div
        v-else
        class="blk-empty"
        @click="onEmptyClick($event, i)"
      >
        <span v-if="isEmpty" class="blk-hint">{{ placeholder }}</span>
      </div>
    </div>

    <div v-if="dragOver" class="lm-drop">松开即插入图片</div>
    <div v-if="uploading" class="lm-busy">图片上传中…</div>
  </div>
</template>

<style scoped>
.live-md {
  flex: 1;
  min-height: 0;
  overflow: auto;
  width: 100%;
  position: relative;
  border: 1px solid var(--glass-3);
  border-radius: 10px;
  /* 与知识助手气泡同款：--glass-strong = var(--glass-3) + 背景模糊，
     壁纸透一点上来，纸面不再是一块实心白 */
  background: var(--glass-strong, var(--glass-3));
  backdrop-filter: var(--glass-blur, blur(22px));
  /* 底部留白：纸面最后一行不该被钉在边框上。这块高度进入滚动区（不占可视区），
     写到最后一行时仍可继续往下滚，让光标离开底边；点这块空白落到最后一段继续写。 */
  padding: 14px 16px max(22px, 45vh);
  font-family: var(--font);
  font-size: 13.5px;
  line-height: 1.85;
  color: var(--ink);
  transition: border-color 0.14s, box-shadow 0.14s;
}
.live-md:focus-within {
  border-color: var(--blue-line);
  box-shadow: 0 0 0 3px rgba(42, 120, 214, 0.09);
}
/* 拖图片进来时整张纸描边，避免"松手没反应"的错觉 */
.live-md.drag-in {
  border-color: var(--blue);
  border-style: dashed;
  background: var(--blue-soft);
}

/* ---- 图片粘贴/拖入的临时提示 ---- */
.lm-drop,
.lm-busy {
  position: sticky;
  bottom: 0;
  left: 0;
  margin: 8px auto 0;
  width: fit-content;
  padding: 4px 12px;
  border-radius: 999px;
  font-size: 12px;
  pointer-events: none;
}
.lm-drop {
  background: var(--blue-soft, var(--blue-soft));
  color: var(--blue-ink, #1d5fa8);
  border: 1px dashed var(--blue-line);
}
.lm-busy {
  background: var(--glass-5);
  color: var(--muted);
  border: 1px solid var(--line-soft);
}

.blk + .blk {
  margin-top: 7px;
}

/* ---- 编辑态：只有这一块露出 Markdown 原文 ---- */
.blk-input {
  display: block;
  width: 100%;
  min-height: 0;
  resize: none;
  overflow: hidden;
  box-sizing: border-box;
  border: 0;
  outline: none;
  border-radius: 6px;
  background: var(--card);
  box-shadow: inset 2px 0 0 rgba(42, 120, 214, 0.35);
  padding: 2px 7px 2px 9px;
  margin: 0 -7px;
  font-family: var(--font);
  font-size: 13.5px;
  line-height: 1.85;
  color: var(--ink);
  caret-color: var(--blue);
}
.blk-input::placeholder {
  color: var(--muted-2);
}

/* ---- 空块：留一条可点击的线 ---- */
.blk-empty {
  min-height: 26px;
  border-radius: 7px;
  cursor: text;
  display: flex;
  align-items: center;
}
.blk-empty:hover {
  background: var(--glass-4);
}
.blk-hint {
  color: var(--muted-2);
  white-space: pre-line;
  font-size: 13px;
  line-height: 1.9;
  pointer-events: none;
}

/* ---- 渲染态（v-html，需要 :deep） ---- */
.blk-render {
  cursor: text;
  word-break: break-word;
}
.blk-render :deep(h1) {
  font-size: 18px;
  margin: 6px 0 10px;
  line-height: 1.5;
}
.blk-render :deep(h2) {
  font-size: 15.5px;
  margin: 12px 0 6px;
  padding-bottom: 4px;
  border-bottom: 1px solid var(--line-soft);
}
.blk-render :deep(h3) {
  font-size: 13.5px;
  margin: 11px 0 5px;
}
.blk-render :deep(h4),
.blk-render :deep(h5),
.blk-render :deep(h6) {
  font-size: 13px;
  margin: 9px 0 4px;
}
.blk-render :deep(p) {
  margin: 0 0 6px;
  line-height: 1.85;
  color: var(--ink-2);
}
.blk-render :deep(p:last-child) {
  margin-bottom: 0;
}
/* 浅色下正文加黑（用户 2026-12-05 两轮要求）：
 * 浅色全透明后正文直接压在壁纸上，--ink-2（#3e3c37）和同一块里的小标题并排时明显发灰，
 * 读着像「次要信息」。先提到 --ink（#17181a），草稿箱仍嫌淡，再往纯黑走一档。
 * text-shadow 0.3px 是「增粗」不是发光：中文在 13.5px / 常规字重下笔画偏细，
 * 靠这一点点点描让笔画实一点，比直接加 font-weight（雅黑只有 Regular/Bold，会突然变粗）稳。
 * 深色不动：深色下 --ink 更亮，正文过亮会抢标题层次。 */
:root[data-theme='light'] .blk-render :deep(p),
:root[data-theme='light'] .blk-render :deep(ul),
:root[data-theme='light'] .blk-render :deep(ol) {
  color: #0a0b0d;
  text-shadow: 0 0 0.3px currentColor;
}
/* 图片：Obsidian 老图（![[...]]）也走这里，别撑破纸面；width 属性（![[图|400]]）交给 max-width 收口 */
.blk-render :deep(img) {
  max-width: 100%;
  height: auto;
  border-radius: 8px;
  vertical-align: bottom;
}
.blk-render :deep(ul),
.blk-render :deep(ol) {
  margin: 4px 0;
  padding-left: 20px;
  line-height: 1.85;
  color: var(--ink-2);
}
.blk-render :deep(li) {
  margin: 1px 0;
}
.blk-render :deep(li > input[type='checkbox']) {
  width: 13px;
  height: 13px;
  margin: 0 6px 0 0;
  vertical-align: -1.5px;
  accent-color: var(--blue);
  cursor: default;
}
/* 点整行就能勾上/取消（不用先落到源码态） */
.blk-render :deep(li.task-item) {
  cursor: pointer;
}
.blk-render :deep(strong) {
  color: var(--ink);
  font-weight: 600;
}
.blk-render :deep(em) {
  color: var(--ink);
}
/* ==高亮==：浏览器默认那层亮黄在深色纸面上刺眼，统一走令牌 */
.blk-render :deep(mark) {
  background: var(--mark-bg);
  color: var(--mark-ink);
  border-radius: 3px;
  padding: 0 2px;
  /* 高亮跨行折断时每一行都保留圆角与底色，而不是只在首尾画 */
  -webkit-box-decoration-break: clone;
  box-decoration-break: clone;
}
.blk-render :deep(a) {
  color: var(--blue-ink);
}
.blk-render :deep(del) {
  color: var(--muted);
}
.blk-render :deep(blockquote) {
  margin: 4px 0;
  padding: 2px 0 2px 10px;
  border-left: 2px solid var(--line);
  color: var(--muted);
}
.blk-render :deep(blockquote p) {
  margin: 2px 0;
  color: var(--muted);
}
.blk-render :deep(code) {
  font-family: var(--mono, ui-monospace, SFMono-Regular, Consolas, monospace);
  font-size: 12px;
  padding: 1px 4px;
  border-radius: 4px;
  background: var(--surface);
  color: var(--amber-ink);
}
.blk-render :deep(table) {
  border-collapse: collapse;
  margin: 6px 0;
  font-size: 12px;
  width: 100%;
}
.blk-render :deep(th),
.blk-render :deep(td) {
  border: 1px solid var(--line-soft);
  padding: 5px 8px;
  text-align: left;
}
.blk-render :deep(th) {
  background: var(--surface);
  font-weight: 600;
}
.blk-render :deep(img) {
  max-width: 100%;
  border-radius: 8px;
}
.blk-render :deep(hr) {
  border: 0;
  border-top: 1px solid var(--line-soft);
  margin: 12px 0;
}
.blk-render :deep(.katex) {
  font-size: 1.04em;
}
.blk-render :deep(.katex-display) {
  margin: 8px 0;
  padding: 2px 0;
  overflow-x: auto;
  overflow-y: hidden;
}
.blk-render :deep(.code-wrap) {
  position: relative;
  margin: 6px 0;
}
.blk-render :deep(pre) {
  margin: 0;
  padding: 10px 12px;
  border-radius: 8px;
  background: var(--surface);
  border: 1px solid var(--line-soft);
  overflow: auto;
  font-size: 12px;
  line-height: 1.7;
}
.blk-render :deep(pre code) {
  background: none;
  padding: 0;
  color: var(--ink-2);
}
.blk-render :deep(.code-copy) {
  position: absolute;
  top: 6px;
  right: 6px;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 20px;
  padding: 0 7px;
  border: 1px solid var(--line-soft);
  border-radius: 6px;
  background: var(--card);
  color: var(--muted);
  font-size: 10.5px;
  opacity: 0;
  transition: opacity 0.12s;
}
.blk-render :deep(.code-wrap:hover .code-copy) {
  opacity: 1;
}
.blk-render :deep(.code-copy svg) {
  width: 11px;
  height: 11px;
}
.blk-render :deep(.code-copy.done) {
  color: var(--green-ink);
  border-color: var(--green-line);
  background: var(--green-soft);
}
</style>
