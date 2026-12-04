/**
 * Obsidian wiki 链接 `[[目标]]` 的落地跳转。
 *
 * 渲染在 rag/md.ts：`[[目标]]` / `[[目标|别名]]` / `[[目标#小节]]` 输出一个
 * 只带 `data-wiki` / `data-wiki-anchor` 的 `<a class="md-wiki">`（没有 href——
 * 渲染是纯函数，不知道这条链接指向哪篇笔记）。真正解析放到点击时：
 *
 * - 索引来自现成接口（售后笔记 `notesApi.list` + 随手笔记 `memosApi.list`），
 *   缓存 30 秒，翻笔记列表时不会每点一次就拉一遍；
 * - 匹配按 Obsidian 的口径分四级：完整相对路径 → 路径后缀 → 文件名（去 .md）
 *   → note_title。同一级命中多篇时取路径最短的那条（通常是主目录那篇）；
 * - 售后笔记进 `/notes?path=`，随手笔记进 `/memos?path=`，都复用页面现有的
 *   query 定位逻辑，不需要各页面再加参数；
 * - `[[笔记#小节]]` 跳过去之后再按标题文字滚到那一节（标题是渲染态里的
 *   h1~h6，等页面切完才出现，所以带一小段轮询）；
 * - 找不到就 toast 提示，不改地址栏，别把用户弹到一个空页面。
 */

import router from '@/router'
import { memosApi, notesApi } from '@/api'
import { useUiStore } from '@/stores/ui'

interface LinkTarget {
  path: string
  /** 文件名（去目录、去 .md），wiki 链接最常写这个 */
  name: string
  title: string
  memo: boolean
}

let cache: { at: number; rows: LinkTarget[] } | null = null
const CACHE_TTL = 30_000

/** 统一斜杠、去掉 `.md` 与开头的 `./`，再比路径 */
function normPath(p: string): string {
  return p.replace(/\\/g, '/').replace(/^\.\//, '').replace(/\.md$/i, '').trim()
}

function baseName(p: string): string {
  const s = normPath(p)
  return s.slice(s.lastIndexOf('/') + 1)
}

async function loadIndex(): Promise<LinkTarget[]> {
  if (cache && Date.now() - cache.at < CACHE_TTL) return cache.rows
  // 两个接口都可能失败（比如随手笔记目录没配）：各取各的，谁挂了就跳过谁
  const [notes, memos] = await Promise.all([
    notesApi.list().catch(() => [] as Record<string, any>[]),
    memosApi.list().catch(() => [] as Record<string, any>[]),
  ])
  const rows: LinkTarget[] = []
  for (const n of notes) {
    const path = String(n.path ?? '')
    if (!path) continue
    rows.push({ path, name: baseName(path), title: String(n.note_title ?? ''), memo: false })
  }
  for (const m of memos) {
    const path = String(m.path ?? '')
    if (!path) continue
    rows.push({ path, name: baseName(path), title: String(m.note_title ?? ''), memo: true })
  }
  cache = { at: Date.now(), rows }
  return rows
}

/** 失效缓存：新建/改名/删除笔记后调用，免得刚改完点链接还是旧路径 */
export function invalidateWikiIndex() {
  cache = null
}

function pick(rows: LinkTarget[]): LinkTarget | null {
  if (!rows.length) return null
  // 同分时取路径最短的：多目录同名文件里，主目录那篇更像用户想指的
  return rows.reduce((a, b) => (b.path.length < a.path.length ? b : a))
}

async function resolve(target: string): Promise<LinkTarget | null> {
  const t = normPath(target)
  if (!t) return null
  const rows = await loadIndex()
  const lower = t.toLowerCase()
  const same = (v: string) => v.toLowerCase() === lower

  // 1) 完整相对路径
  const byPath = rows.filter((r) => same(normPath(r.path)))
  if (byPath.length) return pick(byPath)
  // 2) 路径后缀（`[[售后卡片/聚康-3D打印]]` 里的目录可能没写全）
  const bySuffix = rows.filter((r) => normPath(r.path).toLowerCase().endsWith('/' + lower))
  if (bySuffix.length) return pick(bySuffix)
  // 3) 文件名
  const byName = rows.filter((r) => same(r.name))
  if (byName.length) return pick(byName)
  // 4) 正文标题
  const byTitle = rows.filter((r) => r.title && same(r.title))
  if (byTitle.length) return pick(byTitle)
  return null
}

/** 跳过去之后滚到 `## 小节`：标题文本对上就滚，最多等 2.5 秒（页面可能是懒加载） */
async function scrollToAnchor(anchor: string) {
  const want = anchor.trim()
  if (!want) return
  const deadline = Date.now() + 2500
  // 先让路由与列表渲染跑完，再开始找
  await new Promise((r) => window.setTimeout(r, 150))
  while (Date.now() < deadline) {
    const hit = Array.from(document.querySelectorAll('h1, h2, h3, h4, h5, h6')).find(
      (el) => (el.textContent ?? '').trim() === want,
    )
    if (hit) {
      hit.scrollIntoView({ block: 'start', behavior: 'smooth' })
      return
    }
    await new Promise((r) => window.setTimeout(r, 150))
  }
}

/** 打开一条 wiki 链接；找不到时提示，不动地址栏 */
export async function openWiki(target: string, anchor = '') {
  const ui = useUiStore()
  const name = target.trim()
  if (!name) {
    // `[[#小节]]`：只指向本文档的小节，滚动即可
    if (anchor.trim()) await scrollToAnchor(anchor)
    return
  }

  let hit: LinkTarget | null = null
  try {
    hit = await resolve(name)
  } catch {
    hit = null
  }

  if (!hit) {
    ui.toast('warn', `没找到笔记「${name}」`)
    return
  }

  const route = hit.memo ? '/memos' : '/notes'
  const at = router.currentRoute.value
  if (at.path === route && at.query.path === hit.path) {
    // 已经在这篇笔记上：只滚到小节，不必重进
    await scrollToAnchor(anchor)
    return
  }
  await router.push({ path: route, query: { path: hit.path } })
  await scrollToAnchor(anchor)
}

/**
 * 统一的点击入口：命中 `.md-wiki` 就拦下并跳转，返回是否处理过。
 * LiveMarkdown 纸面、RAG 回答区各自在自己的 click 里调一次。
 */
export function handleWikiClick(ev: MouseEvent): boolean {
  const el = (ev.target as HTMLElement | null)?.closest?.('a.md-wiki') as HTMLElement | null
  if (!el) return false
  ev.preventDefault()
  void openWiki(el.dataset.wiki ?? '', el.dataset.wikiAnchor ?? '')
  return true
}
