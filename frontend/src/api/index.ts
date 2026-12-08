/** REST 端点封装（按 04.API设计.md 资源组分组）；业务实现阶段按需补全方法。 */

import { http } from './http'
import { eventsSocket } from './ws'
import type { SystemStatus } from '@/types/api'

export { eventsSocket, http }

export const systemApi = {
  status: () => http.get<SystemStatus>('/api/system/status'),
}

/** 品牌枚举（FR-RAG-13）：固定枚举 + 可停用，不做自由文本输入 */
export interface Brand {
  name: string
  sort: number
  enabled: number
}

export const configApi = {
  getAll: () => http.get<Record<string, any>>('/api/config'),
  /** 弹出本机「选择文件夹」对话框；cancelled=true 表示用户取消 */
  pickFolder: () => http.post<{ path: string; cancelled: boolean }>('/api/system/pick-folder', {}),
  save: (patch: Record<string, any>) => http.put<{ saved: string[] }>('/api/config', patch),
  brands: () => http.get<Brand[]>('/api/brands'),
  addBrand: (name: string) => http.post<Brand>('/api/brands', { name }),
  patchBrand: (name: string, body: { enabled?: boolean; sort?: number }) =>
    http.patch<Brand>(`/api/brands/${encodeURIComponent(name)}`, body),
  testLlm: (body: { base_url: string; api_key: string; model: string; temperature?: number }) =>
    http.post<{ ok: boolean; latency_ms?: number; model?: string; reply?: string; error?: string }>(
      '/api/config/test-llm',
      body,
    ),
  testEmbedding: (body: { base_url: string; api_key: string; model: string; mode?: string }) =>
    http.post<{
      ok: boolean
      latency_ms?: number
      model?: string
      dim?: number
      mode?: string
      base_url?: string
      local?: boolean
      error?: string
    }>('/api/config/test-embedding', body),
  /** 程序数据库文件（workbench.db）存放目录；与「数据库索引位置」无关，切换后需重启 */
  dbLocation: () =>
    http.get<{
      dir: string
      active_dir: string
      db_file: string
      default_dir: string
      restart_required: boolean
    }>('/api/system/db-location'),
  saveDbLocation: (dir: string) =>
    http.put<{
      ok: boolean
      dir: string
      active_dir: string
      db_file: string
      restart_required: boolean
    }>('/api/system/db-location', { dir }),
}

export const dashboardApi = {
  summary: () =>
    http.get<{
      active_count: number
      archived_count: number
      total_count: number
      follow_up_count: number
      month_new_count: number
      avg_handle_days: number | null
      customer_top: { customer: string; total: number; open: number; last_updated?: string }[]
      customer_all?: { customer: string; total: number; open: number; last_updated?: string }[]
      customer_count?: number
      follow_up_days: number
      scanned_at: string | null
    }>('/api/dashboard/summary'),
  trend: (range: 'month' | '30d' | '6m') =>
    http.get<{ range: string; series: { bucket: string; count: number }[]; total: number }>(
      `/api/dashboard/trend?range=${range}`,
    ),
  followUps: () =>
    http.get<
      { path: string; customer: string | null; project_name: string | null; updated_date: string; days: number }[]
    >('/api/dashboard/follow-ups'),
}

export const notesApi = {
  list: (query = '') => http.get<Record<string, any>[]>(`/api/notes${query}`),
  get: (path: string) => http.get<Record<string, any>>(`/api/notes/${encodeURIComponent(path)}`),
  create: (body: { customer: string; project_name: string; start_date?: string; folder?: string }) =>
    http.post<Record<string, any>>('/api/notes', body),
  save: (
    path: string,
    body: { content: string; base_hash: string | null },
    opts: { force?: boolean; reload?: boolean } = {},
  ) => {
    const q: string[] = []
    if (opts.force) q.push('force=true')
    if (opts.reload) q.push('reload=true')
    const qs = q.length ? `?${q.join('&')}` : ''
    return http.put<Record<string, any>>(`/api/notes/${encodeURIComponent(path)}${qs}`, body)
  },
  saveAs: (path: string, content: string, suggested_path?: string) =>
    http.post<Record<string, any>>(`/api/notes/${encodeURIComponent(path)}/save-as`, {
      content,
      suggested_path,
    }),
  history: (path: string) =>
    http.get<Record<string, any>>(`/api/notes/${encodeURIComponent(path)}/history`),
  /** 头部字段更新（FR-NOTE-03/11）：只改 frontmatter，正文不动；冲突语义同 save。 */
  meta: (
    path: string,
    body: {
      customer?: string
      project_name?: string
      status?: 'active' | 'archived'
      start_date?: string
      base_hash?: string | null
      force?: boolean
    },
  ) => http.patch<Record<string, any>>(`/api/notes/${encodeURIComponent(path)}/meta`, body),
  reindex: (path: string) =>
    http.post<Record<string, any>>(`/api/notes/${encodeURIComponent(path)}/reindex`),
  /** 人工指定笔记品牌（v9）：source=manual，优先级高于路径/标签/正文自动打标。 */
  setBrands: (path: string, brands: string[]) =>
    http.post<{ path: string; manual: string[]; brands: string[] }>(
      `/api/notes/${encodeURIComponent(path)}/brands`,
      { brands },
    ),
  /** 删除笔记（FR-NOTE-12）：后端把文件移入 vault 的 .trash/，可还原。 */
  remove: (path: string) =>
    http.delete<{ deleted: boolean; path: string; trashed_to: string }>(
      `/api/notes/${encodeURIComponent(path)}`,
    ),
}

export const projectsApi = {
  list: (query = '') => http.get<Record<string, any>[]>(`/api/projects${query}`),
  patchStatus: (path: string, status: 'active' | 'archived') =>
    http.patch<Record<string, any>>(`/api/projects/${encodeURIComponent(path)}`, { status }),
}

/** ---------------- 个人笔记（「1」顶栏入口，M2 扩展） ---------------- */

export const memosApi = {
  list: (keyword = '') =>
    http.get<Record<string, any>[]>(`/api/memos${keyword ? `?keyword=${encodeURIComponent(keyword)}` : ''}`),
  create: (body: { title: string; body: string; folder: string }) =>
    http.post<Record<string, any>>('/api/memos', body),
}

/** ---------------- 草稿箱（右侧 dock 速记，自动保存） ---------------- */

export interface DraftItem {
  path: string
  /** 第一行非空内容（剥掉 Markdown 记号），空草稿回退文件名 */
  title: string
  /** 标题行后的第二行，用于历史列表的第二行说明 */
  preview: string
  updated_at: string
  size: number
  content?: string
}

/** 附件（图片）：内容寻址存储，md 里写 vault 相对路径 `_attachments/<年>/<name>` */
export interface AttachmentItem {
  name: string
  /** 同源直出地址（预览/调试用；正文里请用 md 字段） */
  url: string
  /** 可直接插进正文的 markdown：![原名](_attachments/2026/xxx.webp)，Obsidian 也认 */
  md: string
  mime: string
  size: number
  /** 同内容已存在（没重新写盘）：用于「这张图之前贴过」的轻提示 */
  deduped: boolean
}

export const attachmentsApi = {
  upload: (blob: Blob, filename = 'image.png') => {
    const fd = new FormData()
    fd.append('file', blob, filename)
    return http.upload<AttachmentItem>('/api/attachments', fd)
  },
  /** 附件地址（内容寻址 → 可长期缓存）；name 由后端返回，勿自行拼接 */
  url: (name: string) => `/api/attachments/${encodeURIComponent(name)}`,
}

/**
 * 背景图片（外观）：目录里的图片列出来 → 点一张即时切换。
 * 当前选择存 config.ui（wallpaper_dir + wallpaper），空文件名 = 内置 /bg.jpg。
 */
export interface WallpaperItem {
  name: string
  /** 带 mtime 分片的直出地址，同名换内容也不会吃到旧图 */
  url: string
  size: number
  mtime: number
}

export interface WallpaperList {
  dir: string
  exists: boolean
  default_dir: string
  current: string
  items: WallpaperItem[]
}

export const wallpaperApi = {
  /** 传 dir 只看该目录（用于「选完目录先看一眼」），不落库 */
  list: (dir?: string) =>
    http.get<WallpaperList>(
      `/api/wallpaper${dir === undefined ? '' : `?dir=${encodeURIComponent(dir)}`}`,
    ),
  /** 存进当前背景目录（目录不存在会自动建），返回落盘文件名 */
  upload: (files: File[]) => {
    const fd = new FormData()
    // 字段名必须与后端签名一致（files: list[UploadFile] → 多文件走同一个字段名）
    for (const f of files) fd.append('files', f, f.name)
    return http.upload<{ saved: string[]; dir: string }>('/api/wallpaper/upload', fd)
  },
  /** 删除目录里的一张图；删的是当前在用的那张时后端会把 wallpaper 清空（cleared=true） */
  remove: (name: string) =>
    http.delete<{ deleted: string; cleared: boolean; dir: string }>(
      `/api/wallpaper?name=${encodeURIComponent(name)}`,
    ),
  /** 单个文件的直出地址：外壳按 config.ui.wallpaper 贴背景用（空名回落到内置 /bg.jpg） */
  url: (name: string) => `/api/wallpaper/file?name=${encodeURIComponent(name)}`,
}

export interface SearchTestResult {
  ok: boolean
  provider?: string
  count?: number
  elapsed_ms?: number
  first?: { title: string | null; url: string | null; site: string | null } | null
  error?: string
}

/**
 * 联网兜底（博查）：只在本地知识库零命中时由后端自动调用一次。
 * 前端只负责配置 + 连通性测试（可先测后存，Key 留空 = 用已保存的）。
 */
export const searchApi = {
  /** 当前状态（不触发任何外部调用） */
  status: () =>
    http.get<{
      enabled: boolean
      ready: boolean
      provider: string
      api_key_set: boolean
      count: number
      max_chars: number
      freshness: string
    }>('/api/search/status'),
  test: (body: { query?: string; api_key?: string; base_url?: string }) =>
    http.post<SearchTestResult>('/api/search/test', body),
}

export const draftsApi = {
  list: () => http.get<DraftItem[]>('/api/drafts'),
  read: (path: string) => http.get<DraftItem>(`/api/drafts/content?path=${encodeURIComponent(path)}`),
  create: (content = '') => http.post<DraftItem>('/api/drafts', { content }),
  save: (path: string, content: string) => http.put<DraftItem>('/api/drafts', { path, content }),
  remove: (path: string) =>
    http.delete<{ deleted: boolean; path: string }>(`/api/drafts?path=${encodeURIComponent(path)}`),
  /** 草稿转存为个人笔记；同名冲突返回 path_conflict（409），由弹窗提示改名 */
  promote: (body: { path: string; title: string; folder: string }) =>
    http.post<{ note: Record<string, any>; deleted: boolean; draft_path: string }>(
      '/api/drafts/promote',
      body,
    ),
}

export interface WeeklyDigest {
  /** 草稿箱里的 txt 绝对路径 */
  path: string
  content: string
  updated_at: string
  /** 本周日期小节条数 */
  count: number
  /** 涉及的客户（去重） */
  customers: string[]
  days: number
}

export const weeklyApi = {
  /** 只生成不落盘：口径排查用 */
  preview: () => http.get<WeeklyDigest>('/api/weekly/digest'),
  /** 生成并写入草稿箱（固定名「本周整理 YYYY-MM-DD.txt」，同日覆盖） */
  digest: () => http.post<WeeklyDigest>('/api/weekly/digest'),
}

export interface RagCitation {
  seq: number
  /** web = 联网兜底（博查）来的网页来源，与本地手册/笔记引用同一套角标编号 */
  source_type: 'note' | 'manual' | 'web'
  source_name: string
  chapter: string | null
  page: number | null
  snippet: string
  note_path: string | null
  manual_id: number | null
  chunk_valid: boolean
  /** 仅 source_type='web'：原文地址（点角标跳浏览器） */
  url?: string | null
  /** 仅 source_type='web'：发布时间 YYYY-MM-DD，可能为空 */
  published?: string | null
}

export interface RagMessage {
  id: number
  session_id: number
  role: 'user' | 'assistant'
  content: string
  scope: Record<string, any> | null
  context: Record<string, any> | null
  model_id: string | null
  created_at: string
  citations?: RagCitation[]
  /** 检索诊断：用户对这条回答的评价（null / 未评价时不返回） */
  feedback?: 'up' | 'down' | null
}

export interface RagSession {
  id: number
  title: string
  created_at: string
  updated_at: string
}

/** 检索轨迹（后端 trace v1 的宽松视图：字段随版本增加，前端只读要展示的那几个）。 */
export interface RagTrace {
  message_id?: number
  elapsed_ms?: number | null
  trace?: {
    total_ms?: number | null
    elapsed_total_ms?: number | null
    scope?: Record<string, any>
    query?: Record<string, any>
    routes?: { name: string; candidates: number; in_scope: number; ms: number | null }[]
    locate?: Record<string, any>
    gates?: Record<string, boolean>
    web?: { enabled?: boolean; query?: string | null; triggered?: boolean; count?: number }
    selected?: { local?: number; web?: number }
    no_hit_reason?: string | null
    brand_fallback?: any
    timings_ms?: Record<string, number | null>
  } | null
  [k: string]: any
}

export const ragApi = {
  sessions: () => http.get<RagSession[]>('/api/rag/sessions'),
  createSession: (title?: string) =>
    http.post<RagSession>('/api/rag/sessions', { title }),
  renameSession: (id: number, title: string) =>
    http.patch<RagSession>(`/api/rag/sessions/${id}`, { title }),
  deleteSession: (id: number) => http.delete<{ deleted: boolean }>(`/api/rag/sessions/${id}`),
  clearSessions: () => http.delete<{ cleared: number }>('/api/rag/sessions'),
  messages: (sessionId: number) => http.get<RagMessage[]>(`/api/rag/sessions/${sessionId}/messages`),
  clearSessionMessages: (id: number) =>
    http.delete<{ cleared: number; session_id: number }>(`/api/rag/sessions/${id}/messages`),
  ask: (body: { session_id: number; question: string; scope: Record<string, any> }) =>
    // title：后端首次提问时自动命名的会话标题（未改动则 null）
    http.post<{ message_id: number; title?: string | null }>('/api/rag/ask', body),
  message: (id: number) => http.get<RagMessage>(`/api/rag/messages/${id}`),
  citations: (id: number) => http.get<RagCitation[]>(`/api/rag/citations/${id}`),
  /** 单条回答的检索轨迹（trace v1）：回答「为什么这么答 / 为什么去联网」。 */
  trace: (id: number) => http.get<RagTrace>(`/api/rag/traces/${id}`),
  /** 回答打标（检索诊断用）：feedback = 'up' | 'down' | null（null 取消）。 */
  feedback: (id: number, feedback: 'up' | 'down' | null) =>
    http.post<{ message_id: number; feedback: string | null; logged: boolean }>(
      `/api/rag/messages/${id}/feedback`,
      { feedback },
    ),
}

export interface TranslateSense {
  pos: string
  meaning: string
  tag: string
  scene: string
  examples: { src: string; dst: string }[]
}

export interface TranslateResult {
  translation: string
  /** word = 单词/短语（按场景列义项）；sentence = 句子/段落（分点讲解） */
  mode: 'word' | 'sentence'
  senses: TranslateSense[]
  points: { label: string; text: string }[]
  tips: string
  /** 结构化讲解压成的 Markdown，便于复制/兜底展示 */
  explanation: string
  direction: 'en-zh' | 'zh-en'
  model: string
}

export const translateApi = {
  run: (body: { text: string; direction: 'auto' | 'en-zh' | 'zh-en' }) =>
    http.post<TranslateResult>('/api/translate', body),
}

export const backupApi = {
  list: () => http.get<Record<string, any>[]>('/api/backups'),
  create: () => http.post<Record<string, any>>('/api/backups'),
}

/** ---------------- 存量整理（M7 / FR-CLEAN） ---------------- */

export interface CleanupItem {
  id: number
  path: string
  file_name: string
  customer: string
  project_name: string
  status: 'active' | 'archived'
  start_date: string
  /** 缺失的原始 frontmatter 键（name/project/status/start_date/updated） */
  missing: string[]
  /** 各字段识别来源，如 { project: '文件名' } */
  sources: Record<string, string>
  /** 本次将写入的键（按磁盘现状计算，执行时会重算） */
  changes: string[]
  skip: boolean
  applied: boolean
  rolled_back: boolean
  error: string | null
}

export interface CleanupBatch {
  id: number
  status: 'draft' | 'done' | 'rolled_back' | 'failed'
  scope: 'missing' | 'all'
  total: number
  applied: number
  skipped: number
  failed: number
  /** 已按快照还原的篇数（rolled_back 状态用来显示「已还原 N 篇」） */
  restored: number
  backup_path: string | null
  note: string | null
  created_at: string
  executed_at: string | null
  rolled_back_at: string | null
  items?: CleanupItem[]
}

export interface CleanupSummary {
  notes_total: number
  head_missing: number
  customers: string[]
  last_batch: CleanupBatch | null
  notes_folder: string
}

/** 预览表提交的字段子集（id/识别来源等只读字段不必回传） */
export type CleanupItemInput = Pick<
  CleanupItem,
  'path' | 'customer' | 'project_name' | 'status' | 'start_date' | 'skip'
>

export interface CleanupExecResult {
  batch: CleanupBatch
  errors: { path: string; error: string }[]
}

export interface CleanupRollbackResult {
  batch: CleanupBatch
  restored: number
  skipped: { path: string; reason: string }[]
  errors: { path: string; error: string }[]
  partial: boolean
}

export const cleanupApi = {
  /** 头部数字：总篇数 / 待整理数 / 已知客户（补全时作 datalist） */
  summary: () => http.get<CleanupSummary>('/api/cleanup/summary'),
  batches: () => http.get<CleanupBatch[]>('/api/cleanup/batches'),
  /** 扫描并生成草稿批次（会丢弃未执行的旧草稿） */
  create: (scope: 'missing' | 'all' = 'missing') =>
    http.post<CleanupBatch>('/api/cleanup/batches', { scope }),
  get: (id: number) => http.get<CleanupBatch>(`/api/cleanup/batches/${id}`),
  saveItems: (id: number, items: CleanupItemInput[]) =>
    http.put<CleanupBatch>(`/api/cleanup/batches/${id}/items`, { items }),
  /** 执行：先打包备份，再逐篇只写 frontmatter；items 为预览表最终值 */
  execute: (id: number, items: CleanupItemInput[]) =>
    http.post<CleanupExecResult>(`/api/cleanup/batches/${id}/execute`, { items }),
  /** 回滚：默认跳过整理后被外部编辑过的笔记，force 才强写 */
  rollback: (id: number, force = false) =>
    http.post<CleanupRollbackResult>(`/api/cleanup/batches/${id}/rollback`, { force }),
  /** 删除整理记录：草稿直接删；已执行 / 已回滚需 force（前端二次确认后传） */
  remove: (id: number, force = false) =>
    http.delete<{ deleted: boolean; batch_id: number; status: string }>(
      `/api/cleanup/batches/${id}${force ? '?force=true' : ''}`,
    ),
  /** 清空整理记录，默认保留正在编辑的草稿 */
  clearHistory: (keepDraft = true) =>
    http.delete<{ deleted: number }>(
      `/api/cleanup/batches${keepDraft ? '?keep_draft=true' : '?keep_draft=false'}`,
    ),
}

export const manualsApi = {
  list: (query = '') => http.get<Record<string, any>[]>(`/api/manuals${query}`),
  pdfUrl: (manualId: number) => `/api/reader/pdf/${manualId}`,
  meta: (manualId: number) => http.get<Record<string, any>>(`/api/reader/meta/${manualId}`),
}

/** ---------------- 代码仓库（M6 / FR-GIT） ---------------- */

/** pin/normal/hidden 是用户可设的三态；removed 是「删除」留下的墓碑态，列表不会返回 */
export type RepoDisplay = 'pin' | 'normal' | 'hidden' | 'removed'

export interface GitRepo {
  path: string
  name: string
  display: RepoDisplay
  exists: boolean
  branch: string | null
  ahead: number | null
  behind: number | null
  dirty: number | null
  /** 已暂存（git add 过、待 commit）的条目数 */
  staged: number | null
  /** 已跟踪文件在工作区的修改/删除数（不含未跟踪新文件） */
  unstaged: number | null
  /** 未跟踪的新文件数（还没 git add） */
  untracked: number | null
  last_commit: string | null
  last_commit_at: string | null
  remote_url: string | null
  commit_count: number | null
  error: string | null
  refreshed_at: string | null
}

export const reposApi = {
  list: (includeHidden = false) =>
    http.get<GitRepo[]>(`/api/repos${includeHidden ? '?include_hidden=true' : ''}`),
  refresh: () => http.post<{ total: number; roots: string[] }>('/api/repos/refresh'),
  setDisplay: (path: string, display: RepoDisplay) =>
    http.patch<GitRepo>(`/api/repos?path=${encodeURIComponent(path)}`, { display }),
  /** 从列表移除：后端只改 display='removed'（软删），磁盘文件不动，之后刷新也不会再加回来 */
  remove: (path: string) => http.delete<GitRepo>(`/api/repos?path=${encodeURIComponent(path)}`),
}

/** ---------------- 终端（M5 / FR-TERM） ---------------- */

export interface TerminalTab {
  tab_id: string
  cwd: string
  title: string
  sort: number
  alive: boolean
  created_at: string
}

export const terminalApi = {
  list: () => http.get<TerminalTab[]>('/api/terminal/tabs'),
  create: (body: { cwd?: string; title?: string } = {}) =>
    http.post<TerminalTab>('/api/terminal/tabs', body),
  get: (tabId: string) => http.get<TerminalTab>(`/api/terminal/tabs/${tabId}`),
  rename: (tabId: string, title: string) =>
    http.patch<TerminalTab>(`/api/terminal/tabs/${tabId}`, { title }),
  /** 关闭标签：force=true 表示已二次确认（终止运行中的进程） */
  close: (tabId: string, force = false) =>
    http.delete<{ closed: boolean }>(`/api/terminal/tabs/${tabId}?force=${force}`),
}

/** ---------------- PDF 手册（M9 / M3 手册侧） ---------------- */

export type PdfStatus =
  | 'discovered'
  | 'queue'
  | 'parsing'
  | 'rebuilding'
  | 'ready'
  | 'failed'
  | 'update'
  | 'invalid'

export interface PdfManual {
  id: number
  path: string
  rel_path: string
  folder: string
  name: string
  brand: string | null
  pages: number | null
  size: number | null
  status: PdfStatus
  /** kb=在「数据库索引位置」内可入库；manual=仅手册页浏览 */
  scope: 'kb' | 'manual'
  progress: number | null
  chunks: number
  error: string | null
  model_id: string | null
  dim: number | null
  last_parsed_at: string | null
  updated_at: string
  /** 非空 = 已归档（下架，不参与任何范围的问答）。与 status 正交：ready 的手册也能被归档 */
  archived_at?: string | null
}

export interface PdfTree {
  root: string
  roots: string[]
  groups: { name: string; items: PdfManual[] }[]
  total: number
  brands: string[]
  counts: Record<string, number>
  scope: 'all' | 'kb'
  scan: { added: number; updated: number; invalid: number; removed: number; total: number }
}

/** 入库进度（WS ingest.progress / GET /api/ingest/state） */
export interface IngestState {
  running: boolean
  manual_id: number | null
  name: string
  stage: 'queued' | 'parsing' | 'chunking' | 'embedding' | 'writing' | ''
  progress: number
  started_at: string | null
  finished_at: string | null
  error: string
}

export interface IngestTask {
  id: number
  manual_id: number
  manual_name: string | null
  action: 'ingest' | 'rebuild' | 'relocate' | 'remove'
  status: 'queued' | 'running' | 'done' | 'failed' | 'canceled'
  progress: number | null
  error: string | null
  created_at: string
  started_at: string | null
  finished_at: string | null
}

export const pdfApi = {
  /** 目录树（后端顺带做一次增量同步）；scope='kb' 只返回知识库资料目录内的 PDF */
  tree: (scope?: 'kb') =>
    http.get<PdfTree>(`/api/pdf/tree${scope ? `?scope=${scope}` : ''}`),
  rescan: (scope?: 'kb') =>
    http.post<{ added: number; updated: number; invalid: number; removed: number; total: number }>(
      `/api/pdf/rescan${scope ? `?scope=${scope}` : ''}`,
    ),
  search: (query = '') => http.get<PdfManual[]>(`/api/pdf/search${query}`),
  ingest: (manualIds?: number[], action: 'ingest' | 'rebuild' = 'ingest') =>
    http.post<{
      started: boolean
      queued: number[]
      skipped: number[]
      skipped_outside?: number[]
      pending: number
      reason?: string
    }>('/api/manuals/ingest', { manual_ids: manualIds, action }),
  rebuild: (manualId: number) =>
    http.post<{ started: boolean; queued: number[] }>(`/api/manuals/${manualId}/rebuild`),
  remove: (manualId: number) =>
    http.delete<{ manual_id: number; deleted_chunks: number }>(`/api/manuals/${manualId}`),
  ignoreUpdate: (manualId: number) =>
    http.post<{ status: string }>(`/api/manuals/${manualId}/ignore-update`),
  tasks: (query = '') => http.get<IngestTask[]>(`/api/ingest/tasks${query}`),
  state: () => http.get<IngestState>('/api/ingest/state'),
  meta: (manualId: number) =>
    http.get<{
      id: number
      name: string
      brand: string | null
      pages: number | null
      status: PdfStatus
      chapters: { title_path: string; page: number; chunks: number }[]
    }>(`/api/reader/meta/${manualId}`),
  /**
   * PDF 文件流地址。fragment 里 Chrome 只认 page（跳页）与 navpanes：
   * - page=N 跳页（RAG 引用定位）
   * - navpanes=0 尝试收起书签侧栏（几百条书签的厂商手册会占掉半屏）
   * 注意 view=Fit / zoom=page-fit 实测被 Chrome 忽略，缩放默认按宽度铺满，
   * 纵向滚动条无法通过 URL 关掉，只能接受（遮罩方案会遮掉正文，已放弃）。
   */
  fileUrl: (manualId: number, page?: number) => {
    const frag = ['navpanes=0']
    if (page) frag.unshift(`page=${page}`)
    return `/api/reader/pdf/${manualId}#${frag.join('&')}`
  },
}


/** 索引任务进度（M3）：后端进程内状态，running=false 时展示上一次的结果。 */
export interface IndexProgress {
  running: boolean
  mode: '' | 'autofill' | 'full'
  total: number
  done: number
  failed: number
  current: string
  started_at: string | null
  finished_at: string | null
}

export interface KbStats {
  notes: number
  notes_by_status: { ready: number; pending: number; failed: number; excluded: number; unindexed: number }
  manuals: number
  /** 未归档且在索引根内的手册总数（= manuals_by_status 各项之和） */
  manuals_total: number
  /** 按解析状态分组，不含已归档；键是后端状态名，前端须按可能出现的键兜底 */
  manuals_by_status: Record<string, number>
  /** 品牌未识别的手册数（按文件夹规则应能自动打上，非 0 说明文件不在索引根子目录里） */
  manuals_unclassified: number
  /** 同名重复「多出来的行数」（可直接清掉的台账条数） */
  manuals_duplicate: number
  /** 已归档手册数（下架，不参与任何范围的问答） */
  manuals_archived: number
  chunks: number
  vector_model: { model_id: string | null; dim: number | null }
  indexing: IndexProgress
  last_indexed_at: string | null
}

export interface KbNote {
  path: string
  display_name: string
  group: string
  customer: string | null
  project_name: string | null
  note_title: string | null
  summary: string | null
  updated_date: string | null
  head_ok: number
  indexed_status: 'ready' | 'pending' | 'failed' | 'excluded' | null
  last_error: string | null
  chunks: number
}

/** 本机 Ollama 探测（设置页「本地自托管」用）：列出已下载模型与向量维度 */
export interface OllamaModel {
  name: string
  size: number
  family: string
  parameters: string
  quantization: string
  /** 是否可用于向量化（GGUF 缺 pooling 元数据的第三方模型会被 Ollama 拒绝） */
  embedding: boolean
  dim: number
}

export const ollamaApi = {
  models: (base_url = '') =>
    http.get<{ running: boolean; base_url: string; error: string; models: OllamaModel[] }>(
      `/api/ollama/models${base_url ? `?base_url=${encodeURIComponent(base_url)}` : ''}`,
    ),
}

export const kbApi = {
  stats: () => http.get<KbStats>('/api/kb/stats'),
  notes: (query = '') => http.get<KbNote[]>(`/api/kb/notes${query}`),
  whitelist: () =>
    http.get<{ folders: string[]; invalid: string[]; excluded: string[]; notes_folder: string | null }>(
      '/api/kb/whitelist',
    ),
  saveWhitelist: (folders: string[]) =>
    http.put<{
      folders: string[]
      invalid: string[]
      indexed: number
      excluded: number
      pending: number
      indexing: boolean
    }>('/api/kb/whitelist', { folders }),
  /** 全量重建：后台执行（embedding 有节流，同步会超时），进度看 stats.indexing。 */
  reindexAll: (body: { force?: boolean; background?: boolean } = { background: true }) =>
    http.post<{ started: boolean; total?: number; reason?: string; done?: number; failed?: number }>(
      '/api/kb/reindex',
      body,
    ),
  /** 补齐缺失索引（FR-RAG-01）：把未索引/缺块/失败的笔记排进后台队列。 */
  autofill: () =>
    http.post<{ started: boolean; pending: number; reason?: string }>('/api/kb/autofill'),
  reindexNote: (path: string) =>
    http.post<{ status: string; chunks: number }>('/api/kb/notes/reindex', { path }),
  /**
   * 单篇移出 / 恢复知识库（不动磁盘文件）。
   * 移出后该篇保持可见（状态「已移出」），不会被自动补齐拉回；恢复会立即重建索引。
   */
  excludeNote: (path: string, excluded: boolean) =>
    http.post<{
      path: string
      excluded: boolean
      status: string
      chunks: number
      in_whitelist: boolean
      reason: string
    }>('/api/kb/notes/exclude', { path, excluded }),
}
