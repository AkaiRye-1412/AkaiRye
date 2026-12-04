/**
 * Markdown 渲染（C1 RAG 回答区 + M2 笔记预览共用）：
 * - marked 解析 + DOMPurify 消毒（回答内容来自 LLM、正文来自 vault，必须防注入）；
 * - 流式过程中半截 markdown 直接渲染，收尾帧后 REST 补拉完整内容自然修正；
 * - 代码块统一包一层 .code-wrap 并附右上角「复制」按钮（点击由面板事件委托处理，
 *   v-html 里拿不到 Vue 事件，故按钮只带 class，不做行内 onclick）；
 * - 数学公式（$$…$$ / \[…\] / $…$ / \(…\)）走 KaTeX：先抽成占位符，
 *   消毒完成后再把「本地生成的」数学 HTML 填回去 —— KaTeX 的内联样式与 MathML
 *   会被 DOMPurify 削掉，所以不能直接把公式丢给消毒器。
 */

import { marked } from 'marked'
import DOMPurify from 'dompurify'
import katex from 'katex'
import 'katex/dist/katex.min.css'

marked.setOptions({
  gfm: true, // 表格/删除线等 GFM 扩展
  breaks: true, // 单换行即 <br>，贴近聊天习惯
})

const COPY_ICON =
  '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V5a2 2 0 0 1 2-2h8"/></svg>'

let sandbox: HTMLDivElement | null = null

/** 给每个 <pre> 包一层定位容器 + 右上角复制按钮。 */
function decorateCodeBlocks(html: string): string {
  if (!html.includes('<pre')) return html
  if (!sandbox) sandbox = document.createElement('div')
  sandbox.innerHTML = html

  sandbox.querySelectorAll('pre').forEach((pre) => {
    const parent = pre.parentElement
    // 幂等：已经是包装结构就跳过（消毒后重入时不会重复套壳）
    if (parent?.classList.contains('code-wrap')) return

    const wrap = document.createElement('div')
    wrap.className = 'code-wrap'
    pre.replaceWith(wrap)

    const btn = document.createElement('button')
    btn.type = 'button'
    btn.className = 'code-copy'
    btn.title = '复制代码'
    btn.setAttribute('aria-label', '复制代码')
    btn.innerHTML = `${COPY_ICON}<span>复制</span>`

    wrap.appendChild(btn)
    wrap.appendChild(pre)
  })

  const out = sandbox.innerHTML
  sandbox.innerHTML = '' // 释放引用，不让旧节点挂在模块变量上
  return out
}

/* ---------------- 数学公式（KaTeX）---------------- */

/** 占位符：纯大写字母 + 数字，marked / DOMPurify 都不会改写它。 */
const MATH_TOKEN = (i: number) => `KATEXSTASH${i}END`
const MATH_TOKEN_RE = /KATEXSTASH(\d+)END/g

/** 代码块与行内代码：里面的 $ 是字面量，不参与公式提取。 */
const CODE_SEGMENT_RE = /(```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]*`)/g

/**
 * $$…$$ / \[…\] → 行间公式；\(…\) / $…$ → 行内公式。
 * $ 要求首尾都非空白，避免把「价格 $5 到手 $10」这类文本吃成公式。
 */
const MATH_RE = /\$\$([\s\S]+?)\$\$|\\\[([\s\S]+?)\\\]|\\\(([\s\S]+?)\\\)|\$(\S(?:[^$\n]*?\S)?)\$/g

/** 把一段（非代码）文本里的公式替换成占位符，成功渲染的 HTML 存进 store。 */
function stashMathIn(text: string, store: string[]): string {
  return text.replace(MATH_RE, (m, b1, b2, i1, i2) => {
    const tex = String(b1 ?? b2 ?? i1 ?? i2 ?? '').trim()
    if (!tex) return m
    const displayMode = b1 !== undefined || b2 !== undefined
    try {
      const html = katex.renderToString(tex, {
        displayMode,
        throwOnError: true, // 语法错了就保留原文，而不是渲染成红色报错
        strict: 'ignore', // 允许中文 \text、兼容写法，不刷控制台警告
        trust: false, // 禁 \href 等可执行/外链指令
      })
      store.push(html)
      return MATH_TOKEN(store.length - 1)
    } catch {
      return m
    }
  })
}

function extractMath(text: string): { text: string; math: string[] } {
  const math: string[] = []
  let out = ''
  let last = 0
  for (const seg of text.matchAll(CODE_SEGMENT_RE)) {
    const start = seg.index ?? 0
    out += stashMathIn(text.slice(last, start), math) + seg[0]
    last = start + seg[0].length
  }
  out += stashMathIn(text.slice(last), math)
  return { text: out, math }
}

function restoreMath(html: string, math: string[]): string {
  if (!math.length) return html
  return html.replace(MATH_TOKEN_RE, (m, i) => math[Number(i)] ?? m)
}

/* ---------------- 任务清单复选框 ---------------- */

/**
 * GFM 任务清单（`- [ ]` / `- [x]`）由 marked 渲染成
 * `<input type="checkbox" disabled [checked]>`。
 *
 * 但 `<input>` 原先列在 FORBID_TAGS 里（防止 LLM 输出/笔记正文里混进钓鱼表单），
 * 结果整个标签被消毒器削掉，只剩后半截文字，清单看起来"根本不起作用"。
 *
 * 这里只放行「禁用的复选框」：其余 input 一律删掉；属性全部清空后按白名单重建，
 * 避免 value / formaction / autofocus / name 之类的属性跟着混进来。
 * 一次性注册，页面切来切去不会重复挂 hook。
 */
let checkboxHookBound = false
function bindCheckboxHook() {
  if (checkboxHookBound) return
  checkboxHookBound = true

  DOMPurify.addHook('uponSanitizeElement', (node, data) => {
    if (data.tagName !== 'input') return
    const el = node as Element
    const type = (el.getAttribute('type') ?? '').toLowerCase()
    // 不是复选框的 input（text/password/file/image...）直接摘掉，防止伪表单
    if (type !== 'checkbox') el.parentNode?.removeChild(el)
  })

  DOMPurify.addHook('afterSanitizeAttributes', (node) => {
    // 任务项所在的 <li> 打个标：去掉原生圆点（有复选框就不该再有个 bullet），
    // 同时给视图层一个稳定的点击目标（预览里点整行即可切换勾选）
    if (node.nodeName === 'LI') {
      const first = node.firstElementChild
      if (first?.nodeName === 'INPUT' && (first as HTMLInputElement).type === 'checkbox') {
        node.classList.add('task-item')
      }
      return
    }
    if (node.nodeName !== 'INPUT') return
    const el = node as HTMLInputElement
    const checked = el.hasAttribute('checked')
    for (const attr of Array.from(el.attributes)) el.removeAttribute(attr.name)
    el.setAttribute('type', 'checkbox')
    // 不用 disabled：Chrome 会把 disabled 的勾选框画成灰色，看着像「点不了」。
    // 改成不进入 Tab 序列 + CSS pointer-events:none（见 main.css），
    // 点击由所在的 li 接管、回写原文，视觉状态始终和正文一致。
    el.setAttribute('tabindex', '-1')
    if (checked) el.setAttribute('checked', '')
  })
}

const ATTACH_NAME_RE = /^[0-9a-f]{16}\.(?:png|jpg|webp|gif)$/i

/**
 * 任务行：`- [ ]` / `* [x]` / `1. [X]`，缩进、引用前缀（`> - [x]`）和任意列表符都认。
 * 分组：[1] 到方括号为止的前缀、[2] 方括号里的字符、[3] 右括号。
 */
const TASK_LINE_RE = /^([ \t]*(?:>[ \t]*)*[ \t]*(?:[-*+]|\d+[.)])[ \t]+\[)([ xX])(\])/

/**
 * 把第 index 个任务行的 `[ ]` / `[x]` 翻个个儿，返回新文本（找不到返回 null）。
 *
 * 渲染时 `[x]` 标记会被 marked 吃掉，从 DOM 反推不出源码位置，只能按「出现顺序」对位：
 * 页面上第 N 个复选框 = 源码里第 N 个任务行。扫的时候跳过代码围栏，
 * 免得 ```` ``` ```` 里的示例行被误当成任务项、把后面全部顶错位。
 */
export function toggleTaskLine(text: string, index: number): string | null {
  const lines = text.split('\n')
  let fence: string | null = null
  let n = 0

  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i]
    const f = line.match(/^\s*(```+|~~~+)/)
    if (fence) {
      if (f && line.trim().startsWith(fence)) fence = null
      continue
    }
    if (f) {
      fence = f[1]
      continue
    }
    const m = line.match(TASK_LINE_RE)
    if (!m) continue
    if (n === index) {
      const flipped = m[2] === ' ' ? 'x' : ' '
      lines[i] = line.slice(0, m[1].length) + flipped + line.slice(m[1].length + 1)
      return lines.join('\n')
    }
    n += 1
  }
  return null
}

/**
 * 把正文里的本地图片地址换成同源接口地址。
 *
 * 三种都要认：
 * - `_attachments/2026/<sha>.webp`（本站上传的写法）：vault 相对路径，Obsidian 原生可解析，
 *   本站按文件名换成 `/api/attachments/<sha>.webp`。只取 basename 是因为文件名内容寻址、
 *   全局唯一，所以不需要知道它落在哪一年。
 * - `attachment://<sha>.webp`（早期写法）：老笔记/老草稿里还有，保留兼容。
 * - **任意相对路径**（Obsidian 里粘的老图）：`00 Attachment/Pasted image 2026.png`
 *   这类没有固定目录、文件名也不唯一的引用，交给 `/api/attachments/ref?ref=`
 *   按「vault 相对路径 → 全库文件名」解析（后端 attachments.resolve_ref）。
 *
 * marked 会把 src 做百分号编码（空格 → %20），这里先解回来再整体编码进 ref 参数，
 * 否则会变成 %2520，后端拿到的文件名就多了一个字面 `%20`。
 *
 * 必须在 DOMPurify **之前**做：消毒器只放行 http/https/mailto/tel 与相对地址，
 * 未知协议会被整条剥掉，图就静默消失了。
 */
function rewriteLocalImages(html: string): string {
  const out = html.replace(/(src|href)="attachment:\/\//g, '$1="/api/attachments/')
  const withHex = out.replace(
    /(src|href)="((?:\.{1,2}\/)*_attachments\/[^"]*)"/g,
    (whole, attr: string, p: string) => {
      const name = p.split('/').pop() ?? ''
      return ATTACH_NAME_RE.test(name) ? `${attr}="/api/attachments/${name}"` : whole
    },
  )
  // 剩下的相对地址（无协议、不以 / 开头）都是 vault 内的文件
  return withHex.replace(/src="([^"]+)"/g, (whole, src: string) => {
    if (!src || /^(?:[a-z][a-z0-9+.-]*:|\/\/|\/|#)/i.test(src)) return whole
    let plain = src
    try {
      plain = decodeURIComponent(src)
    } catch {
      /* 非法转义就按原样送过去，后端按文件名兜底 */
    }
    return `src="/api/attachments/ref?ref=${encodeURIComponent(plain)}"`
  })
}

/* ---------------- Obsidian 的图片写法 ---------------- */

/**
 * Obsidian 粘图默认写成 `![[Pasted image 20260606151551.png]]`（wiki 嵌入），
 * 这不是标准 markdown，marked 会原样吐成一段文字 —— 于是老笔记里的图全变成
 * 「![[Pasted image ....png]]」这种字样。这里在送进 marked 之前翻译成真正的 `<img>`。
 *
 * 规则按 Obsidian 来：
 * - `![[图.png]]`         → 整幅宽度；
 * - `![[图.png|300]]`     → 宽 300（纯数字当宽度）；
 * - `![[图.png|说明]]`    → 说明当 alt；
 * - `![[笔记]]` / `![[笔记#小节]]` → 不是图片，原样留着（转置是另一回事，不在这里做）。
 *
 * 代码块里的 `![[...]]` 是示例，不能动（mapOutsideCode 跳过围栏与行内代码）。
 */
const IMAGE_EXT_RE = /\.(?:png|jpe?g|webp|gif|bmp|avif)$/i
const WIKI_EMBED_RE = /!\[\[([^\]\n]{1,300})\]\]/g
/** `![](带 空格 的路径)`：marked 认不出，得给目标套上尖括号才当链接解析。 */
const MD_IMG_SPACE_RE = /!\[([^\]\n]*)\]\((?!\s*<)([^)\n]*\s[^)\n]*)\)/g

function attrEscape(s: string): string {
  return s.replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
}

function imageTag(ref: string, alt: string, width?: string): string {
  const w = width ? ` width="${width}"` : ''
  return `<img src="/api/attachments/ref?ref=${encodeURIComponent(ref)}" alt="${attrEscape(alt)}"${w}>`
}

/** 只对「非代码」的文本段做替换：围栏块与行内代码原样保留。 */
function mapOutsideCode(text: string, fn: (seg: string) => string): string {
  let out = ''
  let last = 0
  for (const seg of text.matchAll(CODE_SEGMENT_RE)) {
    const start = seg.index ?? 0
    out += fn(text.slice(last, start)) + seg[0]
    last = start + seg[0].length
  }
  return out + fn(text.slice(last))
}

function expandObsidianImages(text: string): string {
  if (!text.includes('![[') && !text.includes('](')) return text
  return mapOutsideCode(text, (seg) => {
    const withEmbeds = seg.replace(WIKI_EMBED_RE, (whole, raw: string) => {
      const [head, ...rest] = raw.split('|')
      const target = head.trim()
      const path = target.split('#')[0].trim()
      if (!path || !IMAGE_EXT_RE.test(path)) return whole // 非图片嵌入：不动
      const hint = (rest[0] ?? '').trim()
      const width = /^\d{1,4}$/.test(hint) ? hint : undefined
      const name = path.split('/').pop() ?? '图片'
      return imageTag(target, width ? name : hint || name, width)
    })
    // 带空格且没套尖括号的 markdown 图片：补上尖括号，否则 marked 整条不认
    return withEmbeds.replace(MD_IMG_SPACE_RE, (whole, alt: string, dest: string) => {
      if (dest.includes('"')) return whole // `![](a.png "标题")` 这种带 title 的，别乱动
      return `![${alt}](<${dest}>)`
    })
  })
}

/* ---------------- Obsidian 高亮 ==文字== ---------------- */

/**
 * `==文字==` → `<mark>文字</mark>`（Obsidian / 少数编辑器的高亮写法，标准 markdown 没有）。
 *
 * 规则（每条都是踩过的边界，别随手放宽）：
 * - 内容首尾必须是**非空白**：`x == y == z` 是普通比较，不该染色；
 * - 内容里**不许有 `=`**：否则 `=====` 会被吃成 `<mark>=</mark>`；
 * - 左侧 `=` 前一个字符不能是 `=`：否则 `===` 的尾巴参与匹配（用 `[^=]` 兜，不依赖 lookbehind）；
 * - 不许换行：高亮不跨段；
 * - **不进代码块/行内代码**：`` `==x==` `` 是字面量，靠 mapOutsideCode 跳过；
 * - 放在 extractMath **之后**：`$a==b$` 这类公式已被抽成占位符，不会被当高亮拆坏。
 *
 * 换出的 `<mark>` 交给 marked 继续解析，所以 `==**粗体**==` 能同时加粗（与 Obsidian 一致）。
 */
const HIGHLIGHT_RE = /(^|[^=])==([^\s=](?:[^\n=]*[^\s=])?)==(?!=)/g

function expandHighlight(text: string): string {
  if (!text.includes('==')) return text
  return mapOutsideCode(text, (seg) =>
    seg.replace(HIGHLIGHT_RE, (_whole, pre: string, body: string) => `${pre}<mark>${body}</mark>`),
  )
}

/* ---------------- Obsidian wiki 链接 [[目标]] ---------------- */

/**
 * `[[目标]]` / `[[目标|别名]]` / `[[目标#小节]]` → `<a class="md-wiki" data-wiki=…>`。
 *
 * 只出标签不带 href：渲染是纯函数，不知道这条链接指向哪篇笔记，解析与跳转
 * 放在 `utils/wikilink.ts`（点击时用现成的笔记列表接口匹配路径）。
 *
 * - `(?<!!)` 排除 `![[…]]`：那是嵌入，图片版已由 expandObsidianImages 转成 `<img>`，
 *   非图片的嵌入暂原样保留，不在这里改成链接；
 * - 用 lookbehind 而不是 `(^|[^!])` 消费前缀：否则 `[[a]][[b]]` 挨着写时第二个匹配不上；
 * - 内容不许换行、长度上限 300，防止一个漏写的 `[[` 把后面整篇吞掉。
 */
const WIKI_LINK_RE = /(?<!!)\[\[([^[\]\n]{1,300})\]\]/g

function expandWikiLinks(text: string): string {
  if (!text.includes('[[')) return text
  return mapOutsideCode(text, (seg) =>
    seg.replace(WIKI_LINK_RE, (whole, raw: string) => {
      const [head, ...aliasParts] = raw.split('|')
      const alias = aliasParts.join('|').trim()
      const [targetRaw, ...anchorParts] = head.split('#')
      const target = targetRaw.trim()
      const anchor = anchorParts.join('#').trim()
      if (!target && !anchor) return whole // `[[|]]` 这种空壳：留着字面量
      // 有别名用别名；否则 `目标 › 小节`，与观察到的 Obsidian 显示一致
      const label = alias || (target && anchor ? `${target} › ${anchor}` : target || anchor)
      const anchorAttr = anchor ? ` data-wiki-anchor="${attrEscape(anchor)}"` : ''
      return `<a class="md-wiki" data-wiki="${attrEscape(target)}"${anchorAttr}>${attrEscape(label)}</a>`
    }),
  )
}

/* ---------------- Obsidian 上下标 H~2~O / X^2^ ---------------- */

/**
 * `H~2~O` → `<sub>2</sub>`、`X^2^` → `<sup>2</sup>`（Obsidian 扩展语法，标准 markdown 没有）。
 *
 * 两条最容易踩的边界：
 * - `~` 不能吃掉 GFM 删除线 `~~文字~~`：要求前一个字符不是 `~`、闭 `~` 后面也不能跟 `~`，
 *   于是 `~~x~~` 在这条规则上两边都不成立；
 * - `^` 在公式里是幂运算符，但 `$…$` 在此前已抽成占位符，`$x^2$` 不会被当上标；
 *   而 `2^32` 这种没有配对 `^` 的写法天然不匹配。
 *
 * 其余：内容首尾必须非空白（`a ^ b ^ c` 是普通文本）、不许换行、不许再含同类符号；
 * 代码块与行内代码由 mapOutsideCode 跳过（`a~b~c` 在代码里是字面量）。
 *
 * 换出的 `<sub>`/`<sup>` 交给 marked 继续解析，所以 `H~**2**~O` 能同时加粗。
 */
const SUB_RE = /(^|[^~])~([^\s~](?:[^~\n]*[^\s~])?)~(?!~)/g
const SUP_RE = /(^|[^^])\^([^\s^](?:[^^\n]*[^\s^])?)\^(?!\^)/g

function expandSubSup(text: string): string {
  if (!text.includes('~') && !text.includes('^')) return text
  return mapOutsideCode(text, (seg) =>
    seg
      .replace(SUB_RE, (_whole, pre: string, body: string) => `${pre}<sub>${body}</sub>`)
      .replace(SUP_RE, (_whole, pre: string, body: string) => `${pre}<sup>${body}</sup>`),
  )
}

/* ---------------- Obsidian 标签 #标签 ---------------- */

/**
 * `#标签` → `<span class="md-tag">#标签</span>`。
 *
 * 判定条件（宽一点就会误伤，逐条卡住）：
 * - 前面必须是**行首或空白/括号/引用符**：排除 `a#b`、URL 里的 `/#/path`、`&#39;`；
 * - `#` 后**紧跟**内容（不许有空格）：`# 标题`、`## 二级标题` 天然被排除；
 * - 内容**不能是纯数字**：`#1`、`#2 号线` 是编号；`#3D打印` 这种带字母的照收；
 * - 只含字母（含中文）、数字、`_`、`-`、`/`，遇到中文标点、逗号、括号即停；
 * - 代码里的 `#include`、`#fff` 由 mapOutsideCode 跳过。
 *
 * 同时把带 `m` 标志打开：`^` 要能匹配**每一行**行首，否则行首标签全漏。
 */
const TAG_RE = /(^|[\s\u3000(（[【>])#([\p{L}\p{N}_/-]*[\p{L}_/-][\p{L}\p{N}_/-]*)/gmu

function expandTags(text: string): string {
  if (!text.includes('#')) return text
  return mapOutsideCode(text, (seg) =>
    seg.replace(TAG_RE, (_whole, pre: string, name: string) => `${pre}<span class="md-tag">#${name}</span>`),
  )
}

export function renderMarkdown(text: string): string {
  if (!text) return ''
  bindCheckboxHook()
  const expanded = expandObsidianImages(text)
  const { text: stashed, math } = extractMath(expanded)
  // 顺序有讲究：标签放最后，否则 `==看这个 #标签==` 里 span 的 class= 会把高亮内容
  // 判定成「含 = 的普通文本」而不染色
  const withLinks = expandTags(expandHighlight(expandSubSup(expandWikiLinks(stashed))))
  const html = marked.parse(withLinks, { async: false })
  const safe = DOMPurify.sanitize(rewriteLocalImages(html), {
    // 注意：input 不能整类禁掉，否则任务清单复选框会被削成空白（见 bindCheckboxHook）
    FORBID_TAGS: ['style', 'script', 'iframe', 'form'],
    ADD_ATTR: ['target', 'checked', 'disabled'],
  })
  // 消毒之后再拼按钮与公式：这两块结构都由本地代码生成，不经过第三方内容
  return decorateCodeBlocks(restoreMath(safe, math))
}
