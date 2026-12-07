<script setup lang="ts">
/**
 * M8 系统设置（FR-CFG / NFR-SEC-03 / NFR-SEC-05 / OQ-09 / OQ-10）。
 *
 * 交互约定：
 * - 整页一份「未保存修改」状态：任一字段与上次落库快照不一致即算脏，顶部统一保存；
 * - 分节提交：只有脏的节才发 PUT /api/config，互不牵连；api_key 留空 = 不修改；
 * - 路径保存后触发后台补齐索引（索引范围由 5 类位置决定，不再单独维护白名单）；
 * - 测试连接不落库，Embedding 实测维度回填到表单（保存后生效，与索引维度不一致会提示）；
 * - 保存后热生效（config.updated 广播）。
 */
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'
import {
  configApi,
  kbApi,
  ollamaApi,
  reposApi,
  searchApi,
  wallpaperApi,
  type Brand,
  type KbStats,
  type OllamaModel,
  type WallpaperItem,
} from '@/api'
import { ApiError } from '@/api/http'
import { useConfigStore } from '@/stores/config'
import { useUiStore } from '@/stores/ui'
import Icon from '@/components/Icon.vue'

const configStore = useConfigStore()
const ui = useUiStore()

// ---- 常量 ------------------------------------------------------------------

/** 常见 OpenAI 兼容厂商：选择后自动填 base_url / model，仍可手改 */
const CUSTOM_PROVIDER = '自定义 / OpenAI 兼容'
const PRESETS: Record<string, { base_url: string; model: string }> = {
  '火山方舟（Agent Plan）': {
    base_url: 'https://ark.cn-beijing.volces.com/api/v3',
    model: 'doubao-seed-1.6-pro',
  },
  DeepSeek: { base_url: 'https://api.deepseek.com/v1', model: 'deepseek-chat' },
  阿里云百炼: {
    base_url: 'https://dashscope.aliyuncs.com/compatible-mode/v1',
    model: 'qwen-plus',
  },
  [CUSTOM_PROVIDER]: { base_url: '', model: '' },
}

// 看板范围等常量随「待跟进阈值 / 看板默认范围」那块一起撤掉了（见下方 dashboard 注释）

// ---- 表单状态 --------------------------------------------------------------

const llm = reactive({
  provider: CUSTOM_PROVIDER,
  base_url: '',
  api_key: '',
  model: '',
  temperature: 0.7,
  thinking: false,
})
const embedding = reactive({ mode: 'cloud', provider: '', api_key: '', model: '', dim: 0 })

/** 联网兜底（博查）：本地零命中时才用，按次计费——默认关闭，需自己填 Key 打开 */
const search = reactive({
  enabled: false,
  provider: 'bocha',
  api_key: '',
  count: 8,
  max_chars: 1200,
  freshness: 'noLimit',
  block_sites:
    'docin.com, book118.com, doc88.com, renrendoc.com, taodocs.com, wenku.baidu.com',
})
const showSearchKey = ref(false)

/** 云端 / 本地各一套「已保存」的 provider/model/dim/api_key，切换时据此恢复，互不覆盖 */
type EmbProfile = { provider: string; model: string; dim: number }
const embProfiles = reactive<Record<'cloud' | 'ollama', EmbProfile>>({
  cloud: { provider: '', model: '', dim: 0 },
  ollama: { provider: '', model: '', dim: 0 },
})

/* ---- 本地 Ollama：扫描本机模型（设置页「本地自托管」） ---- */
const ollamaModels = ref<OllamaModel[]>([])
const ollamaState = reactive({ loading: false, running: null as boolean | null, text: '' })

/** Ollama 的模型列表会给无 tag 的模型补 `:latest`，比较时忽略它，免得下拉里出现两个“当前” */
function sameModel(a: string, b: string) {
  const norm = (s: string) => s.trim().replace(/:latest$/, '')
  return norm(a) === norm(b)
}

const pickedOllama = computed(
  () => ollamaModels.value.find((m) => sameModel(m.name, embedding.model)) ?? null,
)
/** 选中的本机模型缺 pooling 元数据：Ollama 会拒绝 /api/embed，得先提示 */
const ollamaUnsupported = computed(
  () => embedding.mode === 'ollama' && !!pickedOllama.value && !pickedOllama.value.embedding,
)

async function loadOllamaModels(silent = false) {
  if (ollamaState.loading) return
  ollamaState.loading = true
  try {
    const r = await ollamaApi.models(embedding.provider.trim())
    ollamaState.running = r.running
    ollamaModels.value = r.models
    if (r.running) {
      const usable = r.models.filter((m) => m.embedding)
      ollamaState.text = `本机共 ${r.models.length} 个模型，其中 ${usable.length} 个可用于向量化`
      if (!embedding.provider.trim()) embedding.provider = r.base_url
      // 存量配置常写成不带 tag 的名字（qwen3-embed-8b），而列表里是 qwen3-embed-8b:latest，
      // 归一化到列表里的写法，下拉才不会显示成空白
      const hit = r.models.find((m) => sameModel(m.name, embedding.model))
      if (hit && hit.name !== embedding.model.trim()) embedding.model = hit.name
      // 修正结果同步进 ollama 缓存，切换回来时仍保持
      embProfiles.ollama.provider = embedding.provider.trim()
      embProfiles.ollama.model = embedding.model.trim()
    } else {
      ollamaState.text = r.error || '未检测到本机 Ollama'
    }
  } catch (e) {
    ollamaState.running = false
    ollamaState.text = (e as Error).message
    if (!silent) ui.toast('error', `扫描本机模型失败：${(e as Error).message}`)
  } finally {
    ollamaState.loading = false
  }
}

function setEmbMode(mode: 'cloud' | 'ollama') {
  if (mode === embedding.mode) return
  // 先把当前表单值存进当前 mode 的缓存，再切到目标 mode 并恢复其缓存
  embProfiles[embedding.mode as 'cloud' | 'ollama'] = {
    provider: embedding.provider.trim(),
    model: embedding.model.trim(),
    dim: Number(embedding.dim) || 0,
  }
  embedding.mode = mode
  const p = embProfiles[mode]
  embedding.provider = p.provider
  embedding.model = p.model
  embedding.dim = p.dim
  // 密钥只跟「云端」走；切到本地时清空表单里的 key 输入，切回云端不自动回填（留空=不修改已存密钥）
  embedding.api_key = ''
  if (mode === 'ollama') {
    if (!embedding.provider.trim()) embedding.provider = 'http://127.0.0.1:11434/v1'
    void loadOllamaModels(true)
  }
}

/** 选了本机模型：维度按模型元数据回填（仍可手改） */
function onPickOllamaModel() {
  const hit = pickedOllama.value
  if (hit?.dim) {
    embedding.dim = hit.dim
    embProfiles.ollama.dim = hit.dim
    embProfiles.ollama.model = embedding.model.trim()
  }
}
const paths = reactive({
  vault_root: '',
  notes_folder: '',
  pdf_root: '',
  code_roots: [] as string[],
  // 索引位置（售后/个人/PDF/数据库/项目开发各最多 3 个，第 1 个为主位置；草稿箱单目录）
  after_sales_roots: [] as string[],
  memo_roots: [] as string[],
  pdf_roots: [] as string[],
  db_roots: [] as string[],
  draft_roots: [] as string[],
})

/** 索引位置分组（设置页按这些组展示；草稿箱只允许 1 个目录） */
type RootGroupKey =
  | 'after_sales_roots'
  | 'memo_roots'
  | 'pdf_roots'
  | 'db_roots'
  | 'code_roots'
  | 'draft_roots'

const ROOT_GROUPS: {
  key: RootGroupKey
  label: string
  icon: string
  hint: string
  placeholder: string
  /** 允许的位置个数，默认 3（草稿箱是单目录） */
  max?: number
  /** 头部徽标文字，默认「最多 3 个」 */
  badge?: string
}[] = [
  {
    key: 'after_sales_roots',
    label: '售后笔记索引位置',
    icon: 'notes',
    hint: '新建售后笔记默认写第 1 个位置；全部位置参与扫描与索引。',
    placeholder: 'D:\\Notes\\客户售后问题',
  },
  {
    key: 'memo_roots',
    label: '个人笔记索引位置',
    icon: 'memo',
    hint: '新建个人笔记默认写第 1 个位置；全部位置参与扫描与索引。',
    placeholder: 'D:\\Notes\\个人笔记',
  },
  {
    key: 'pdf_roots',
    label: 'PDF 手册索引位置',
    icon: 'file',
    hint: '只供 PDF 手册界面浏览与预览，其中的 PDF 不会进知识库；要入库请把 PDF 放到「数据库索引位置」。',
    placeholder: 'D:\\Manuals',
  },
  {
    key: 'db_roots',
    label: '数据库索引位置',
    icon: 'database',
    hint: '知识库要解析的资料目录：其中的 Markdown 自动进索引；PDF 也只有在这些目录里才能入库（手册页可浏览全部 PDF）。',
    placeholder: 'D:\\KnowledgeBase',
  },
  {
    key: 'code_roots',
    label: '项目开发索引位置',
    icon: 'git',
    hint: '自动递归发现各根目录下的 .git 仓库。',
    placeholder: 'D:\\Code',
  },
  {
    key: 'draft_roots',
    label: '草稿箱索引位置',
    icon: 'edit',
    max: 1,
    badge: '单目录',
    hint: '右侧「草稿箱」面板的速记写在这里。留空 = 「个人笔记」第 1 个位置下的 草稿箱/ 子目录；速记不进笔记列表、也不进知识库索引。',
    placeholder: 'D:\\Notes\\草稿箱',
  },
]

function rootsOf(key: RootGroupKey): string[] {
  return paths[key]
}

function maxOf(key: RootGroupKey): number {
  return ROOT_GROUPS.find((g) => g.key === key)?.max ?? 3
}

/**
 * 调后端弹本机「选择文件夹」框。
 * - ok：拿到绝对路径
 * - cancel：用户取消 / 出错，调用方什么都不做
 * - manual：系统不支持原生对话框，退回手动输入
 */
type PickResult = { status: 'ok'; path: string } | { status: 'cancel' } | { status: 'manual' }

const picking = ref(false)

async function pickFolder(): Promise<PickResult> {
  if (picking.value) return { status: 'cancel' }
  picking.value = true
  try {
    const r = await configApi.pickFolder()
    if (r.cancelled || !r.path) return { status: 'cancel' }
    return { status: 'ok', path: r.path }
  } catch (e) {
    const err = e as ApiError
    if (err.code === 'picker_unavailable') {
      ui.toast('warn', err.message)
      return { status: 'manual' }
    }
    if (err.code === 'picker_busy') {
      ui.toast('info', '选择窗口已经打开了，请先完成它（若没看到，按 Alt+Tab 切换一下）')
      return { status: 'cancel' }
    }
    ui.toast('error', `打开选择框失败：${err.message}`)
    return { status: 'cancel' }
  } finally {
    picking.value = false
  }
}

async function addRoot(key: RootGroupKey) {
  const max = maxOf(key)
  if (paths[key].length >= max) {
    ui.toast('warn', max === 1 ? '该项只能配置 1 个位置' : `每类最多 ${max} 个索引位置`)
    return
  }
  const r = await pickFolder()
  if (r.status === 'cancel') return
  if (r.status === 'manual') {
    paths[key].push('') // 退回手动输入
    return
  }
  if (paths[key].some((x) => x.toLowerCase() === r.path.toLowerCase())) {
    ui.toast('info', '该目录已在这个列表里')
    return
  }
  paths[key].push(r.path)
}

/** 已有槽位重新选目录（点行内文件夹图标） */
async function repickRoot(key: RootGroupKey, index: number) {
  const r = await pickFolder()
  if (r.status === 'cancel') return
  if (r.status === 'manual') return
  paths[key][index] = r.path
}

/** 程序数据库文件位置：同样用系统选择框 */
async function pickDbFileDir() {
  const r = await pickFolder()
  if (r.status !== 'ok') return
  dbFileDir.value = r.path
}

/**
 * 笔记根目录（vault_root）：附件服务的基准路径。
 * 单独给一个入口是因为它长期没有 UI——空值时笔记里的图片会全部 404
 * （attachments.attach_root() 主动抛 KeyError，不会落到程序目录），
 * 而用户此前只能在「售后笔记索引位置」里加目录，那字段附件根本不读。
 */
async function pickVaultRoot() {
  const r = await pickFolder()
  if (r.status !== 'ok') return
  paths.vault_root = r.path
}

function removeRoot(key: RootGroupKey, index: number) {
  paths[key].splice(index, 1)
}

/**
 * 看板两个参数（待跟进阈值 / 默认范围）：2026-12-05 起不再在设置页露出——
 * 那块位置让给了「背景图片」。表单与 payload 保留，是为了 snapshot/保存链路不断，
 * 真要改这两个值（后端默认 7 天 / 本周）时把控件加回来即可。
 */
const dashboard = reactive({ follow_up_days: 7, default_range: 'month' })

// ---- 背景图片（config.ui） -------------------------------------------------

const wallpaper = reactive({
  dir: '',
  defaultDir: '',
  /** 上次读到的目录（落库值或默认值）；用来判断「用户到底改没改」，别把默认路径顺手写进配置 */
  savedDir: '',
  current: '',
  exists: true,
  loading: false,
  items: [] as WallpaperItem[],
})
/** 目录表单是自由编辑的，保存前先清掉尾部分隔符，免得 `E:\a\` 与 `E:\a` 反复判脏 */
function normDir(v: string) {
  return v.trim().replace(/[\\/]+$/, '')
}

async function loadWallpapers(previewDir?: string) {
  wallpaper.loading = true
  try {
    const r = await wallpaperApi.list(previewDir)
    wallpaper.dir = r.dir
    wallpaper.savedDir = r.dir
    wallpaper.defaultDir = r.default_dir
    wallpaper.current = r.current
    wallpaper.exists = r.exists
    wallpaper.items = r.items
  } catch (e) {
    ui.toast('error', (e as Error).message || '读取背景图目录失败')
  } finally {
    wallpaper.loading = false
  }
}

async function pickWallpaperDir() {
  const r = await pickFolder()
  if (r.status !== 'ok') return
  wallpaper.dir = r.path
  await commitWallpaperDir()
}

/** 目录改了才落库；落库后按新目录重新列一遍（顺手验证目录里有没有图） */
async function commitWallpaperDir() {
  const dir = normDir(wallpaper.dir)
  // 和「上次读到的目录」比，而不是和 config 比：默认目录时 config 是空串、表单是完整路径，
  // 那样一失焦就会把默认路径写进配置，看着像用户改过
  if (dir === normDir(wallpaper.savedDir)) return
  try {
    await configStore.save({ ui: { wallpaper_dir: dir } })
    await loadWallpapers()
    ui.toast('info', dir ? `背景图目录：${dir}` : '已回到默认背景图目录')
  } catch (e) {
    ui.toast('error', (e as Error).message || '保存背景图目录失败')
  }
}

/** 点一张就用一张：文件名写进 config.ui.wallpaper（空串 = 内置 /bg.jpg），外壳即时换图 */
async function applyWallpaper(name: string) {
  if (name === String(cfg.value.ui?.wallpaper ?? '')) return
  try {
    await configStore.save({ ui: { wallpaper: name } })
    wallpaper.current = name
    ui.toast('info', name ? `背景已切换：${name}` : '背景已换回默认壁纸')
  } catch (e) {
    ui.toast('error', (e as Error).message || '切换背景失败')
  }
}

/** 从本机挑图存进当前目录（不用先去资源管理器里拷） */
async function addWallpaperFiles(ev: Event) {
  const input = ev.target as HTMLInputElement
  const files = Array.from(input.files ?? [])
  input.value = '' // 清掉，选同一张图也能再触发一次 change
  if (!files.length) return
  // 目录表单可能刚改还没失焦，先落库再上传，否则图会存进旧目录
  await commitWallpaperDir()
  try {
    const r = await wallpaperApi.upload(files)
    await loadWallpapers()
    ui.toast('info', `已加入 ${r.saved.length} 张：${r.saved.join('、')}`)
  } catch (e) {
    ui.toast('error', (e as Error).message || '添加背景图失败')
  }
}

/**
 * 删除背景图：缩略图左上角的垃圾桶先只「待确认」，确认条出现后再真删。
 * 不用 window.confirm——内嵌 webview 里弹窗可能被拦，也挡不住误点的下一步。
 * 删的是当前在用的那张时，后端会顺手清空 config.ui → 这里同步刷一遍 config，
 * 外壳（App.vue）才会立刻回到内置壁纸。
 */
const pendingDelete = ref('')
const deleting = ref(false)

function askDeleteWallpaper(name: string) {
  pendingDelete.value = pendingDelete.value === name ? '' : name
}

async function confirmDeleteWallpaper() {
  const name = pendingDelete.value
  if (!name || deleting.value) return
  deleting.value = true
  try {
    const r = await wallpaperApi.remove(name)
    pendingDelete.value = ''
    if (r.cleared) await configStore.load()
    await loadWallpapers()
    ui.toast('success', r.cleared ? `已删除：${name}（已回落到默认壁纸）` : `已删除：${name}`)
  } catch (e) {
    // 老后端没有 DELETE 路由会回 405（文案是 FastAPI 原生的 Method Not Allowed）：
    // 这不是用户操作错了，直接把该做的事说清楚，免得以为按钮坏了
    const stale = e instanceof ApiError && e.status === 405
    ui.toast(
      'error',
      stale ? '后端还是旧版本：关掉窗口重开 start-kb.vbs 后再删' : (e as Error).message || '删除背景图失败',
      7000,
    )
  } finally {
    deleting.value = false
  }
}


/**
 * 检索与切分参数（config.retrieval）
 * 默认值与后端 DEFAULT_CONFIG["retrieval"] 一致；越界值在 payload 里先钳一次，
 * 免得存完服务端钳过的值和表单里的大数对不上，永远显示"未保存"。
 */
const RETRIEVAL_DEFAULTS = {
  top_k: 8,
  min_similarity: 0,
  chunk_size: 1200,
  pdf_chunk_size: 900,
  chunk_overlap: 0,
  history_turns: 10,
  embed_max_chars: 700,
  rerank_enabled: false,
  rerank_model_path: '',
  rerank_top_n: 30,
  rerank_keep: 8,
  // 跨语言扩展（2026-12-02）：中文提问 → 英文术语，让「回零方式」能命中 Homing Methods
  cross_lingual_expand: true,
  expand_llm_fallback: true,
  // 目录映射（2026-12-02）：LLM 从手册章节标题里挑最相关的，专治「位置触发 / 飞拍」这类黑话
  catalog_expand: true,
  catalog_llm: true,
}
const retrieval = reactive({ ...RETRIEVAL_DEFAULTS })

const showLlmKey = ref(false)
const showEmbKey = ref(false)

// ---- 页面数据 --------------------------------------------------------------

const brands = ref<Brand[]>([])
const kbStats = ref<KbStats | null>(null)
const dbLoc = ref<{
  dir: string
  active_dir: string
  db_file: string
  default_dir: string
  restart_required: boolean
} | null>(null)
/** 程序数据库文件（workbench.db）目录：与「数据库索引位置」无关，切换需重启 */
const dbFileDir = ref('')

const loading = ref(true)
const saving = ref(false)
const loadError = ref('')

const newBrand = ref('')
const addingBrand = ref(false)
const indexing = ref(false)

let indexTimer: number | null = null

const status = computed(() => configStore.status)
const cfg = computed(() => configStore.config)
const configComplete = computed(() => !!status.value?.config_complete)

const missingText = computed(() => {
  const map: Record<string, string> = { llm: 'LLM', embedding: 'Embedding', vault_root: '笔记根目录' }
  return (status.value?.missing_config_keys ?? []).map((k) => map[k] ?? k).join('、')
})

const embReady = computed(() =>
  embedding.mode === 'ollama'
    ? !!embedding.model.trim()
    : !!cfg.value?.embedding?.api_key_set,
)

const embDimMismatch = computed(() => {
  const actual = kbStats.value?.vector_model?.dim
  const configured = Number(embedding.dim) || 0
  return !!actual && !!configured && actual !== configured
})

// ---- 快照 / 脏检查 ---------------------------------------------------------

function llmPayload() {
  const temp = Number(llm.temperature)
  const p: Record<string, any> = {
    // 「自定义」不落厂商名，避免下次打开时被当成未知预设
    provider: llm.provider === CUSTOM_PROVIDER ? '' : llm.provider,
    base_url: llm.base_url.trim(),
    model: llm.model.trim(),
    temperature: Number.isFinite(temp) ? Math.min(2, Math.max(0, temp)) : 0.7,
    thinking: llm.thinking === true,
  }
  // 空 = 不修改：把空串发给后端会被当成"清空"，这里直接不带该字段
  if (llm.api_key.trim()) p.api_key = llm.api_key.trim()
  return p
}

function embeddingPayload() {
  // 维度可手填：留空按 0（未知）处理，越界钳制，避免写进脏数据
  const dim = Math.round(Number(embedding.dim) || 0)
  const p: Record<string, any> = {
    mode: embedding.mode,
    provider: embedding.provider.trim(),
    model: embedding.model.trim(),
    dim: Math.min(8192, Math.max(0, dim)),
    // 同步当前 mode 的缓存（含另一套不变），后端据此持久化双套配置
    cloud: { ...embProfiles.cloud },
    ollama: { ...embProfiles.ollama },
  }
  if (embedding.api_key.trim()) p.api_key = embedding.api_key.trim()
  return p
}

function normRoots(list: string[], max = 3): string[] {
  const out: string[] = []
  for (const x of list) {
    const s = (x ?? '').trim()
    if (s && !out.includes(s)) out.push(s)
  }
  return out.slice(0, max)
}

function pathsPayload() {
  return {
    vault_root: paths.vault_root.trim(),
    notes_folder: paths.notes_folder.trim(),
    pdf_root: paths.pdf_root.trim(),
    code_roots: normRoots(paths.code_roots),
    after_sales_roots: normRoots(paths.after_sales_roots),
    memo_roots: normRoots(paths.memo_roots),
    pdf_roots: normRoots(paths.pdf_roots),
    db_roots: normRoots(paths.db_roots),
    // 草稿箱单目录：只保留第 1 个（后端也只认第 1 个）
    draft_roots: normRoots(paths.draft_roots, 1),
  }
}

function dashboardPayload() {
  return {
    follow_up_days: Math.min(90, Math.max(1, Number(dashboard.follow_up_days) || 7)),
    default_range: dashboard.default_range,
  }
}

function retrievalPayload() {
  const clamp = (v: unknown, lo: number, hi: number, def: number) => {
    const n = Number(v)
    return Math.min(hi, Math.max(lo, Number.isFinite(n) ? n : def))
  }
  const chunk = Math.round(clamp(retrieval.chunk_size, 200, 4000, 1200))
  const pdfChunk = Math.round(clamp(retrieval.pdf_chunk_size, 300, 4000, 900))
  // 重叠不能超过小块的一半，否则每块都在重复上一块、切不出新内容（与后端同一口径）
  const overlapCap = Math.min(500, Math.floor(Math.min(chunk, pdfChunk) / 2))
  const sim = clamp(retrieval.min_similarity, 0, 1, 0)
  return {
    top_k: Math.round(clamp(retrieval.top_k, 1, 30, 8)),
    min_similarity: Math.round(sim * 100) / 100,
    chunk_size: chunk,
    pdf_chunk_size: pdfChunk,
    chunk_overlap: Math.round(clamp(retrieval.chunk_overlap, 0, overlapCap, 0)),
    history_turns: Math.round(clamp(retrieval.history_turns, 0, 50, 10)),
    embed_max_chars: Math.round(clamp(retrieval.embed_max_chars, 100, 8000, 700)),
    rerank_enabled: !!retrieval.rerank_enabled,
    rerank_model_path: retrieval.rerank_model_path.trim(),
    rerank_top_n: Math.round(clamp(retrieval.rerank_top_n, 5, 100, 30)),
    rerank_keep: Math.round(clamp(retrieval.rerank_keep, 1, 30, 8)),
    cross_lingual_expand: !!retrieval.cross_lingual_expand,
    expand_llm_fallback: !!retrieval.expand_llm_fallback,
    catalog_expand: !!retrieval.catalog_expand,
    catalog_llm: !!retrieval.catalog_llm,
  }
}

/** 联网兜底表单 → 落库值（与后端 search_params 同一套钳制口径） */
function searchPayload() {
  const clamp = (v: unknown, lo: number, hi: number, def: number) => {
    const n = Number(v)
    return Math.min(hi, Math.max(lo, Number.isFinite(n) ? n : def))
  }
  return {
    enabled: !!search.enabled,
    provider: search.provider || 'bocha',
    api_key: search.api_key.trim(),
    count: Math.round(clamp(search.count, 1, 20, 8)),
    max_chars: Math.round(clamp(search.max_chars, 200, 4000, 1200)),
    freshness: search.freshness,
    block_sites: search.block_sites.trim(),
  }
}

/** 恢复默认值（仅改表单，仍需顶部保存才落库） */
function resetRetrieval() {
  Object.assign(retrieval, { ...RETRIEVAL_DEFAULTS })
}

/** 嵌入上限比分块小会让尾部进不了向量，提示一下（不阻塞保存） */
const retrievalHints = computed(() => {
  const p = retrievalPayload()
  const out: string[] = []
  if (p.embed_max_chars < p.chunk_size) {
    out.push(`嵌入上限 ${p.embed_max_chars} 小于笔记分块 ${p.chunk_size}，超出的尾部不进向量`)
  }
  if (p.chunk_overlap > 0) {
    out.push(`重叠 ${p.chunk_overlap} 字会按比例增加块数，重建索引会变慢`)
  }
  if (p.rerank_enabled && !p.rerank_model_path) {
    out.push('已启用重排但未填模型路径，精排不会生效')
  }
  if (p.rerank_enabled && p.rerank_top_n < p.rerank_keep) {
    out.push(`精排候选数 ${p.rerank_top_n} 小于保留数 ${p.rerank_keep}，保留数按候选数封顶`)
  }
  return out
})

function snapshot() {
  return {
    llm: JSON.stringify(llmPayload()),
    embedding: JSON.stringify(embeddingPayload()),
    paths: JSON.stringify(pathsPayload()),
    dbFile: dbFileDir.value.trim(),
    dashboard: JSON.stringify(dashboardPayload()),
    retrieval: JSON.stringify(retrievalPayload()),
    search: JSON.stringify(searchPayload()),
  }
}

type SectionKey = keyof ReturnType<typeof snapshot>
const applied = ref<Record<SectionKey, string>>({
  llm: '',
  embedding: '',
  paths: '',
  dbFile: '',
  dashboard: '',
  retrieval: '',
  search: '',
})

const dirty = computed(() => {
  const now = snapshot()
  return {
    llm: now.llm !== applied.value.llm,
    embedding: now.embedding !== applied.value.embedding,
    paths: now.paths !== applied.value.paths,
    dbFile: now.dbFile !== applied.value.dbFile,
    dashboard: now.dashboard !== applied.value.dashboard,
    retrieval: now.retrieval !== applied.value.retrieval,
    search: now.search !== applied.value.search,
  }
})

const dirtyCount = computed(() => Object.values(dirty.value).filter(Boolean).length)
const anyDirty = computed(() => dirtyCount.value > 0)

// ---- 读配置 ----------------------------------------------------------------

function syncFromStore() {
  const c = cfg.value
  Object.assign(llm, {
    provider: c.llm?.provider || CUSTOM_PROVIDER,
    base_url: c.llm?.base_url ?? '',
    api_key: '',
    model: c.llm?.model ?? '',
    temperature: c.llm?.temperature ?? 0.7,
    thinking: c.llm?.thinking === true,
  })
  Object.assign(embedding, {
    mode: c.embedding?.mode ?? 'cloud',
    provider: c.embedding?.provider ?? '',
    api_key: '',
    model: c.embedding?.model ?? '',
    dim: c.embedding?.dim ?? 0,
  })
  // 云端 / 本地双套缓存：优先取子对象，缺则回落顶层当前值（兼容旧配置）
  const top = { provider: c.embedding?.provider ?? '', model: c.embedding?.model ?? '', dim: c.embedding?.dim ?? 0 }
  for (const mode of ['cloud', 'ollama'] as const) {
    const sub = c.embedding?.[mode] ?? {}
    embProfiles[mode] = {
      provider: sub.provider ?? top.provider,
      model: sub.model ?? top.model,
      dim: Number(sub.dim ?? top.dim) || 0,
    }
  }
  Object.assign(paths, buildPathsForm(c))
  dbFileDir.value = dbLoc.value?.dir ?? ''
  Object.assign(dashboard, {
    follow_up_days: c.dashboard?.follow_up_days ?? 7,
    default_range: c.dashboard?.default_range ?? 'month',
  })
  Object.assign(retrieval, {
    top_k: c.retrieval?.top_k ?? RETRIEVAL_DEFAULTS.top_k,
    min_similarity: c.retrieval?.min_similarity ?? RETRIEVAL_DEFAULTS.min_similarity,
    chunk_size: c.retrieval?.chunk_size ?? RETRIEVAL_DEFAULTS.chunk_size,
    pdf_chunk_size: c.retrieval?.pdf_chunk_size ?? RETRIEVAL_DEFAULTS.pdf_chunk_size,
    chunk_overlap: c.retrieval?.chunk_overlap ?? RETRIEVAL_DEFAULTS.chunk_overlap,
    history_turns: c.retrieval?.history_turns ?? RETRIEVAL_DEFAULTS.history_turns,
    embed_max_chars: c.retrieval?.embed_max_chars ?? RETRIEVAL_DEFAULTS.embed_max_chars,
    rerank_enabled: c.retrieval?.rerank_enabled ?? RETRIEVAL_DEFAULTS.rerank_enabled,
    rerank_model_path: c.retrieval?.rerank_model_path ?? RETRIEVAL_DEFAULTS.rerank_model_path,
    rerank_top_n: c.retrieval?.rerank_top_n ?? RETRIEVAL_DEFAULTS.rerank_top_n,
    rerank_keep: c.retrieval?.rerank_keep ?? RETRIEVAL_DEFAULTS.rerank_keep,
    cross_lingual_expand: c.retrieval?.cross_lingual_expand ?? RETRIEVAL_DEFAULTS.cross_lingual_expand,
    expand_llm_fallback: c.retrieval?.expand_llm_fallback ?? RETRIEVAL_DEFAULTS.expand_llm_fallback,
    catalog_expand: c.retrieval?.catalog_expand ?? RETRIEVAL_DEFAULTS.catalog_expand,
    catalog_llm: c.retrieval?.catalog_llm ?? RETRIEVAL_DEFAULTS.catalog_llm,
  })
  Object.assign(search, {
    enabled: c.search?.enabled === true,
    provider: c.search?.provider || 'bocha',
    api_key: '',
    count: c.search?.count ?? 8,
    max_chars: c.search?.max_chars ?? 1200,
    freshness: c.search?.freshness ?? 'noLimit',
    block_sites: c.search?.block_sites ?? '',
  })
  applied.value = snapshot()
  showLlmKey.value = false
  showEmbKey.value = false
  showSearchKey.value = false
}

/** 路径表单：新多位置字段优先；为空时用旧单值字段推导出「当前生效位置」预填，避免界面空白 */
function buildPathsForm(c: Record<string, any>) {
  const raw = (c.paths ?? {}) as Record<string, any>
  const vr = String(raw.vault_root ?? '').trim()
  const nf = String(raw.notes_folder ?? '').trim() || '客户售后问题'
  const legacyAfterSales = vr ? `${vr.replace(/[\\/]+$/, '')}\\${nf}` : ''
  const afterSales: string[] = Array.isArray(raw.after_sales_roots)
    ? [...raw.after_sales_roots]
    : legacyAfterSales
      ? [legacyAfterSales]
      : []
  const pdfRoots: string[] = Array.isArray(raw.pdf_roots)
    ? [...raw.pdf_roots]
    : raw.pdf_root
      ? [String(raw.pdf_root)]
      : []
  return {
    vault_root: vr,
    notes_folder: String(raw.notes_folder ?? ''),
    pdf_root: String(raw.pdf_root ?? ''),
    code_roots: [...(raw.code_roots ?? [])],
    after_sales_roots: afterSales,
    memo_roots: [...(raw.memo_roots ?? [])],
    pdf_roots: pdfRoots,
    db_roots: [...(raw.db_roots ?? [])],
    // 草稿箱：只取第 1 个（旧配置可能残留多条）
    draft_roots: [...(raw.draft_roots ?? [])].slice(0, 1),
  }
}

async function loadPage() {
  loading.value = true
  loadError.value = ''
  try {
    await configStore.load()
    await Promise.all([refreshDbLocation(), refreshBrands(), loadWallpapers()])
    syncFromStore()
    if (embedding.mode === 'ollama') void loadOllamaModels(true)
    await refreshSide()
  } catch (e) {
    loadError.value = (e as Error).message
  } finally {
    loading.value = false
  }
}

async function refreshDbLocation() {
  try {
    dbLoc.value = await configApi.dbLocation()
  } catch {
    dbLoc.value = null
  }
}

async function refreshSide() {
  const s = await Promise.allSettled([kbApi.stats()])
  if (s[0].status === 'fulfilled') kbStats.value = s[0].value
}

async function refreshBrands() {
  try {
    brands.value = await configApi.brands()
  } catch {
    brands.value = []
  }
}

onMounted(loadPage)

// ---- 保存 ------------------------------------------------------------------

/**
 * 整页保存：按节提交，任何一节失败立即停止并保留表单内容（不清快照），
 * 避免"部分写入却显示已保存"。已成功的节重复提交是幂等的。
 */
async function saveAll() {
  if (!anyDirty.value || saving.value) return
  saving.value = true
  const done: string[] = []
  let saveNote = ''

  const step = async (label: string, run: () => Promise<void>) => {
    await run()
    done.push(label)
  }

  try {
    if (dirty.value.llm) {
      await step('LLM', async () => {
        await configStore.save({ llm: llmPayload() })
        llm.api_key = ''
      })
    }
    if (dirty.value.embedding) {
      await step('Embedding', async () => {
        await configStore.save({ embedding: embeddingPayload() })
        embedding.api_key = ''
      })
    }
    if (dirty.value.paths) {
      await step('索引位置', async () => {
        const prev = JSON.parse(applied.value.paths || '{}') as Record<string, any>
        const next = pathsPayload()
        await configStore.save({ paths: next })
        const vaultChanged =
          prev.vault_root !== next.vault_root || prev.notes_folder !== next.notes_folder
        const rootsChanged =
          JSON.stringify(prev.after_sales_roots ?? []) !== JSON.stringify(next.after_sales_roots) ||
          JSON.stringify(prev.memo_roots ?? []) !== JSON.stringify(next.memo_roots) ||
          JSON.stringify(prev.db_roots ?? []) !== JSON.stringify(next.db_roots)
        if (vaultChanged || rootsChanged) {
          const r = await kbApi.autofill()
          if (r.started) saveNote = `已排入 ${r.pending} 篇待索引`
        }
        // 代码根目录变化 → 触发仓库后台扫描，让代码仓库页即时发现
        if (JSON.stringify(prev.code_roots ?? []) !== JSON.stringify(next.code_roots)) {
          try {
            await reposApi.refresh()
          } catch {
            /* 扫描失败不阻断保存 */
          }
        }
      })
    }
    if (dirty.value.dbFile) {
      await step('数据库文件位置', async () => {
        const dir = dbFileDir.value.trim()
        if (!dir) throw new Error('「程序数据库文件位置」不能为空')
        const r = await configApi.saveDbLocation(dir)
        if (r.restart_required) saveNote = '数据库文件位置已切换，重启后端后生效'
      })
    }
    if (dirty.value.dashboard) {
      await step('看板', async () => {
        await configStore.save({ dashboard: dashboardPayload() })
      })
    }
    if (dirty.value.retrieval) {
      await step('检索与切分', async () => {
        await configStore.save({ retrieval: retrievalPayload() })
        saveNote = '检索参数已热生效；切分参数只对之后的索引/重建生效'
      })
    }
    if (dirty.value.search) {
      await step('联网搜索', async () => {
        await configStore.save({ search: searchPayload() })
        search.api_key = ''
      })
    }

    // 以服务端返回为准重建表单（掩码密钥会被清掉，维度等读回）
    await configStore.load()
    await Promise.all([refreshDbLocation(), refreshBrands()])
    syncFromStore()
    await refreshSide()

    const tail = saveNote ? `；${saveNote}` : ''
    ui.toast(
      'success',
      done.length ? `已保存 ${done.join(' / ')}（热生效）${tail}` : '配置已保存',
    )
  } catch (e) {
    ui.toast('error', `保存失败：${(e as Error).message}`)
  } finally {
    saving.value = false
  }
}

/** 丢弃未保存修改：以服务端配置重建表单 */
function discardChanges() {
  syncFromStore()
  ui.toast('info', '已放弃未保存的修改')
}

// ---- LLM / Embedding -------------------------------------------------------

function onProviderChange() {
  const preset = PRESETS[llm.provider]
  if (!preset || (!preset.base_url && !preset.model)) return
  llm.base_url = preset.base_url
  llm.model = preset.model
  ui.toast('info', `已填入 ${llm.provider} 的默认接口与模型`)
}

const llmTest = reactive({ running: false, ok: null as boolean | null, text: '' })
const embTest = reactive({ running: false, ok: null as boolean | null, text: '' })
const searchTest = reactive({ running: false, ok: null as boolean | null, text: '' })

/** 联网搜索测试：不保存也能测（表单里的 Key 直接带过去），成功回一条真实命中 */
async function testSearch() {
  searchTest.running = true
  searchTest.ok = null
  searchTest.text = ''
  try {
    const r = await searchApi.test({
      query: 'ACS 伺服驱动器 报警代码',
      api_key: search.api_key.trim(),
    })
    if (r.ok) {
      searchTest.ok = true
      const first = r.first ? ` · 首条「${r.first.site || r.first.title}」` : ''
      searchTest.text = `连通正常 · ${r.elapsed_ms} ms · 命中 ${r.count} 条${first}`
    } else {
      searchTest.ok = false
      searchTest.text = r.error || '连通失败'
    }
  } catch (e) {
    searchTest.ok = false
    searchTest.text = (e as Error).message
  } finally {
    searchTest.running = false
  }
}

async function testLlm() {
  llmTest.running = true
  llmTest.ok = null
  llmTest.text = ''
  try {
    const r = await configApi.testLlm({
      base_url: llm.base_url.trim(),
      api_key: llm.api_key.trim(),
      model: llm.model.trim(),
      temperature: Number(llm.temperature),
    })
    if (r.ok) {
      llmTest.ok = true
      llmTest.text = `连通正常 · ${r.latency_ms} ms · ${r.model}`
    } else {
      llmTest.ok = false
      llmTest.text = r.error || '连通失败'
    }
  } catch (e) {
    llmTest.ok = false
    llmTest.text = (e as Error).message
  } finally {
    llmTest.running = false
  }
}

async function testEmbedding() {
  embTest.running = true
  embTest.ok = null
  embTest.text = ''
  try {
    const r = await configApi.testEmbedding({
      base_url: embedding.provider.trim(),
      api_key: embedding.api_key.trim(),
      model: embedding.model.trim(),
      mode: embedding.mode,
    })
    if (r.ok) {
      embTest.ok = true
      const before = Number(embedding.dim) || 0
      if (r.dim) embedding.dim = r.dim
      // 实测维度同步进当前 mode 缓存，切换后仍能记住
      embProfiles[embedding.mode as 'cloud' | 'ollama'].dim = r.dim || before
      const how = r.local ? '本地 Ollama 正常' : '连通正常'
      embTest.text = `${how} · ${r.latency_ms} ms · dim=${r.dim}`
      if (r.dim && before && before !== r.dim) {
        ui.toast('warn', `实测维度 ${r.dim} 与已存 ${before} 不一致，保存后需重建全部索引`)
      }
    } else {
      embTest.ok = false
      embTest.text = r.error || '连通失败'
    }
  } catch (e) {
    embTest.ok = false
    embTest.text = (e as Error).message
  } finally {
    embTest.running = false
  }
}

// ---- 路径 / 索引 ----------------------------------------------------------

async function reindexAll() {
  indexing.value = true
  try {
    const r = await kbApi.reindexAll({ force: true, background: true })
    if (!r.started) {
      ui.toast('info', r.reason || '已有索引任务进行中')
    } else {
      ui.toast('info', `已开始全量重建，共 ${r.total ?? 0} 篇（后台执行）`)
      await refreshSide()
      startIndexPolling()
    }
  } catch (e) {
    ui.toast('error', `全量重建失败：${(e as Error).message}`)
  } finally {
    indexing.value = false
  }
}

function startIndexPolling() {
  stopIndexPolling()
  indexTimer = window.setInterval(async () => {
    await refreshSide()
    if (!kbStats.value?.indexing?.running) stopIndexPolling()
  }, 2000)
}

function stopIndexPolling() {
  if (indexTimer !== null) {
    window.clearInterval(indexTimer)
    indexTimer = null
  }
}

onUnmounted(stopIndexPolling)

// ---- 品牌 ------------------------------------------------------------------

async function addBrand() {
  const v = newBrand.value.trim()
  if (!v) return
  if (brands.value.some((b) => b.name === v)) {
    ui.toast('warn', '品牌已存在')
    return
  }
  try {
    await configApi.addBrand(v)
    newBrand.value = ''
    addingBrand.value = false
    await refreshBrands()
    ui.toast('success', `已新增品牌「${v}」`)
  } catch (e) {
    ui.toast('error', `新增失败：${(e as Error).message}`)
  }
}

async function toggleBrand(b: Brand) {
  const next = !b.enabled
  try {
    await configApi.patchBrand(b.name, { enabled: next })
    await refreshBrands()
    ui.toast(
      'success',
      next ? `已启用「${b.name}」` : `已停用「${b.name}」（手册上的品牌标记仍保留）`,
    )
  } catch (e) {
    ui.toast('error', `操作失败：${(e as Error).message}`)
  }
}

// ---- 索引统计 --------------------------------------------------------------

const readyNotes = computed(() => kbStats.value?.notes_by_status?.ready ?? 0)
const totalNotes = computed(() => kbStats.value?.notes ?? 0)
const chunkCount = computed(() => kbStats.value?.chunks ?? 0)
const vectorDim = computed(() => kbStats.value?.vector_model?.dim ?? 0)
const indexRunning = computed(() => !!kbStats.value?.indexing?.running)
const indexPct = computed(() => {
  const p = kbStats.value?.indexing
  if (!p?.total) return indexRunning.value ? 8 : 0
  return Math.min(100, Math.round((p.done / p.total) * 100))
})
</script>

<template>
  <div class="page page-settings">
    <header class="settings-top">
      <div class="settings-title">
        <h2>设置</h2>
        <p>单机配置 · 密钥只存本机数据库，保存后热生效</p>
      </div>
      <div class="settings-top-actions">
        <span class="save-status" :class="{ dirty: anyDirty }">
          <span class="dot" :class="anyDirty ? 'warn' : 'ok'" />
          {{ anyDirty ? `${dirtyCount} 处未保存` : '配置已保存' }}
        </span>
        <button v-if="anyDirty" class="btn ghost" :disabled="saving" @click="discardChanges">
          放弃修改
        </button>
        <button class="btn primary" :disabled="!anyDirty || saving" @click="saveAll">
          <Icon name="save" :size="14" />
          <span>{{ saving ? '保存中…' : '保存设置' }}</span>
        </button>
      </div>
    </header>

    <div v-if="loadError" class="load-error">
      <Icon name="alert" :size="15" />
      <span>读取配置失败：{{ loadError }}</span>
      <button class="link-btn" @click="loadPage">重试</button>
    </div>

    <div class="settings-grid">
      <!-- ==================== 回答模型 ==================== -->
      <section class="card cfg-card">
        <header class="cfg-head">
          <div class="cfg-ic blue"><Icon name="sparkle" :size="17" /></div>
          <div class="cfg-head-text">
            <h3>回答模型</h3>
            <span>RAG 回答生成 · 可切换任意 OpenAI 兼容厂商</span>
          </div>
          <span class="badge" :class="cfg.llm?.api_key_set ? 'ok-soft' : 'warn'">
            {{ cfg.llm?.api_key_set ? '已配置' : '待配置' }}
          </span>
        </header>
        <div class="cfg-body">
          <label class="field">
            <span class="field-label">厂商</span>
            <select v-model="llm.provider" class="input" @change="onProviderChange">
              <option v-for="(_, name) in PRESETS" :key="name" :value="name">{{ name }}</option>
            </select>
          </label>

          <label class="field">
            <span class="field-label">接口地址 · Base URL</span>
            <input
              v-model="llm.base_url"
              class="input mono"
              placeholder="https://ark.cn-beijing.volces.com/api/v3"
              spellcheck="false"
            />
          </label>

          <label class="field">
            <span class="field-label">
              API Key
              <em class="field-badge">仅本机保存</em>
            </span>
            <div class="input-wrap">
              <input
                v-model="llm.api_key"
                class="input mono"
                :type="showLlmKey ? 'text' : 'password'"
                :placeholder="
                  cfg.llm?.api_key_set
                    ? `已设置（${cfg.llm?.api_key_masked}）· 留空不修改`
                    : '尚未设置'
                "
                autocomplete="new-password"
                spellcheck="false"
              />
              <button
                class="icon-btn inner"
                type="button"
                :title="showLlmKey ? '隐藏' : '显示'"
                @click="showLlmKey = !showLlmKey"
              >
                <Icon :name="showLlmKey ? 'eyeOff' : 'eye'" :size="15" />
              </button>
            </div>
          </label>

          <div class="cfg-row">
            <label class="field">
              <span class="field-label">模型名</span>
              <input
                v-model="llm.model"
                class="input mono"
                placeholder="deepseek-chat / doubao-…"
                spellcheck="false"
              />
            </label>
            <label class="field narrow">
              <span class="field-label">Temperature</span>
              <input
                v-model.number="llm.temperature"
                class="input mono"
                type="number"
                step="0.1"
                min="0"
                max="2"
              />
            </label>
          </div>

          <label class="field rerank-toggle">
            <span class="field-label">深度思考</span>
            <div class="toggle-row">
              <button
                class="seg-btn"
                type="button"
                :class="{ active: llm.thinking }"
                @click="llm.thinking = !llm.thinking"
              >
                {{ llm.thinking ? '已启用' : '已关闭' }}
              </button>
              <span class="cfg-hint">
                思考型模型会先推理 30~100 秒才出正文；关闭后 1~3 秒开始回答。
                只有需要多步推断的复杂问题时再临时打开。
              </span>
            </div>
          </label>

          <div class="cfg-actions">
            <button class="btn ghost sm" :disabled="llmTest.running" @click="testLlm">
              <Icon name="zap" :size="13" />
              <span>{{ llmTest.running ? '测试中…' : '测试连接' }}</span>
            </button>
            <span v-if="llmTest.ok !== null" class="test-result" :class="llmTest.ok ? 'ok' : 'bad'">
              <span class="dot" :class="llmTest.ok ? 'ok' : 'err'" />{{ llmTest.text }}
            </span>
            <span v-else class="cfg-hint">
              <Icon name="shield" :size="12" />Key 不写入日志、不出后端
            </span>
          </div>
        </div>
      </section>

      <!-- ==================== 向量化模型 ==================== -->
      <section class="card cfg-card">
        <header class="cfg-head">
          <div class="cfg-ic violet"><Icon name="layers" :size="17" /></div>
          <div class="cfg-head-text">
            <h3>向量化模型</h3>
            <span>笔记与 PDF 切块的索引来源</span>
          </div>
          <span class="badge" :class="embReady ? 'ok-soft' : 'warn'">
            {{ embReady ? '已配置' : '待配置' }}
          </span>
        </header>
        <div class="cfg-body">
          <div class="field">
            <span class="field-label">运行方式</span>
            <div class="seg sm">
              <button
                class="seg-btn"
                :class="{ active: embedding.mode === 'cloud' }"
                @click="setEmbMode('cloud')"
              >
                云端
              </button>
              <button
                class="seg-btn"
                :class="{ active: embedding.mode === 'ollama' }"
                @click="setEmbMode('ollama')"
              >
                本地 Ollama
              </button>
            </div>
          </div>

          <label class="field">
            <span class="field-label">
              服务地址 · Base URL
              <em v-if="embedding.mode === 'ollama'" class="field-badge">本机免 Key</em>
            </span>
            <div class="input-wrap">
              <input
                v-model="embedding.provider"
                class="input mono"
                :placeholder="
                  embedding.mode === 'ollama'
                    ? 'http://127.0.0.1:11434/v1'
                    : 'https://ark.cn-beijing.volces.com/api/v3'
                "
                spellcheck="false"
              />
              <button
                v-if="embedding.mode === 'ollama'"
                class="icon-btn inner"
                type="button"
                :disabled="ollamaState.loading"
                title="扫描本机 Ollama 模型"
                @click="loadOllamaModels()"
              >
                <Icon name="refresh" :size="15" />
              </button>
            </div>
            <span
              v-if="embedding.mode === 'ollama' && ollamaState.text"
              class="cfg-hint"
              :class="{ bad: ollamaState.running === false }"
            >
              {{ ollamaState.text }}
            </span>
          </label>

          <label v-if="embedding.mode === 'cloud'" class="field">
            <span class="field-label">
              API Key
              <em class="field-badge">仅本机保存</em>
            </span>
            <div class="input-wrap">
              <input
                v-model="embedding.api_key"
                class="input mono"
                :type="showEmbKey ? 'text' : 'password'"
                :placeholder="
                  cfg.embedding?.api_key_set
                    ? `已设置（${cfg.embedding?.api_key_masked}）· 留空不修改`
                    : '尚未设置'
                "
                autocomplete="new-password"
                spellcheck="false"
              />
              <button
                class="icon-btn inner"
                type="button"
                :title="showEmbKey ? '隐藏' : '显示'"
                @click="showEmbKey = !showEmbKey"
              >
                <Icon :name="showEmbKey ? 'eyeOff' : 'eye'" :size="15" />
              </button>
            </div>
          </label>

          <div class="cfg-row">
            <label class="field">
              <span class="field-label">模型名</span>
              <select
                v-if="embedding.mode === 'ollama' && ollamaModels.length"
                v-model="embedding.model"
                class="input mono"
                @change="onPickOllamaModel"
              >
                <option value="">选择本机模型…</option>
                <!-- 手填的名字（如 qwen3-embed-4b 未带 :latest）不在列表里时，仍要显示为当前值 -->
                <option
                  v-if="
                    embedding.model.trim() &&
                    !ollamaModels.some((m) => sameModel(m.name, embedding.model))
                  "
                  :value="embedding.model.trim()"
                >
                  {{ embedding.model.trim() }}（当前）
                </option>
                <option
                  v-for="m in ollamaModels"
                  :key="m.name"
                  :value="m.name"
                  :disabled="!m.embedding"
                >
                  {{ m.name }}{{ m.embedding ? (m.dim ? ` · ${m.dim} 维` : '') : ' · 不支持向量化' }}
                </option>
              </select>
              <input
                v-else
                v-model="embedding.model"
                class="input mono"
                :placeholder="embedding.mode === 'ollama' ? 'qwen3-embedding:4b' : 'doubao-embedding-…'"
                spellcheck="false"
              />
            </label>
            <label class="field narrow">
              <span class="field-label">向量维度</span>
              <input
                v-model.number="embedding.dim"
                class="input mono"
                type="number"
                min="1"
                max="8192"
                step="1"
                inputmode="numeric"
                placeholder="如 2048"
                title="「测试连接」可实测回填；手动填写须与模型实际输出维度一致"
              />
            </label>
          </div>

          <div class="cfg-actions">
            <button class="btn ghost sm" :disabled="embTest.running" @click="testEmbedding">
              <Icon name="zap" :size="13" />
              <span>{{ embTest.running ? '测试中…' : '测试连接' }}</span>
            </button>
            <span v-if="embTest.ok !== null" class="test-result" :class="embTest.ok ? 'ok' : 'bad'">
              <span class="dot" :class="embTest.ok ? 'ok' : 'err'" />{{ embTest.text }}
            </span>
            <span v-else class="cfg-hint">
              {{ embedding.mode === 'ollama' ? '本机模式无需密钥，直接测即可' : '留空则用已存密钥测试' }}
            </span>
          </div>

          <p v-if="ollamaUnsupported" class="cfg-note warn">
            <Icon name="alert" :size="13" />
            这个本机模型缺少 pooling 元数据，Ollama 会把它当对话模型、拒绝向量化请求
            （"does not support embeddings"）。请换带 embedding 能力的模型，或先补
            <code>qwen3.pooling_type</code> 再 <code>ollama create</code>。
          </p>
          <p v-if="embDimMismatch" class="cfg-note warn">
            <Icon name="alert" :size="13" />
            配置维度 {{ embedding.dim }} 与索引向量维度 {{ vectorDim }} 不一致：换模型后请重建全部索引。
          </p>
        </div>
      </section>

      <!-- ==================== 检索与切分参数 ==================== -->
      <section class="card cfg-card">
        <header class="cfg-head">
          <div class="cfg-ic blue"><Icon name="scissors" :size="17" /></div>
          <div class="cfg-head-text">
            <h3>检索与切分参数</h3>
            <span>问什么、给多少、切成多大一块</span>
          </div>
          <span class="badge" :class="dirty.retrieval ? 'warn' : 'ok-soft'">
            {{ dirty.retrieval ? '待保存' : '已生效' }}
          </span>
        </header>
        <div class="cfg-body">
          <div class="cfg-row">
            <label class="field">
              <span class="field-label">
                检索条数 TOP_K
                <em class="field-badge">1–30</em>
              </span>
              <div class="input-suffix">
                <input
                  v-model.number="retrieval.top_k"
                  class="input mono"
                  type="number"
                  min="1"
                  max="30"
                  step="1"
                  inputmode="numeric"
                />
                <em>条</em>
              </div>
            </label>
            <label class="field">
              <span class="field-label">
                相似度阈值
                <em class="field-badge">0 = 不限</em>
              </span>
              <input
                v-model.number="retrieval.min_similarity"
                class="input mono"
                type="number"
                min="0"
                max="1"
                step="0.05"
                inputmode="decimal"
                title="余弦相似度下限，低于它的向量候选不参与融合"
              />
            </label>
          </div>

          <div class="cfg-row">
            <label class="field">
              <span class="field-label">
                笔记分块大小
                <em class="field-badge">200–4000 字</em>
              </span>
              <div class="input-suffix">
                <input
                  v-model.number="retrieval.chunk_size"
                  class="input mono"
                  type="number"
                  min="200"
                  max="4000"
                  step="50"
                  inputmode="numeric"
                />
                <em>字</em>
              </div>
            </label>
            <label class="field">
              <span class="field-label">
                手册分块大小
                <em class="field-badge">300–4000 字</em>
              </span>
              <div class="input-suffix">
                <input
                  v-model.number="retrieval.pdf_chunk_size"
                  class="input mono"
                  type="number"
                  min="300"
                  max="4000"
                  step="50"
                  inputmode="numeric"
                />
                <em>字</em>
              </div>
            </label>
          </div>

          <div class="cfg-row">
            <label class="field">
              <span class="field-label">分块重叠</span>
              <div class="input-suffix">
                <input
                  v-model.number="retrieval.chunk_overlap"
                  class="input mono"
                  type="number"
                  min="0"
                  max="500"
                  step="10"
                  inputmode="numeric"
                  title="相邻块共享的尾部字数，避免一句话被切在边界上；超过小块一半会被自动压低"
                />
                <em>字</em>
              </div>
            </label>
            <label class="field">
              <span class="field-label">
                上下文历史消息数
                <em class="field-badge">0 = 不记忆</em>
              </span>
              <div class="input-suffix">
                <input
                  v-model.number="retrieval.history_turns"
                  class="input mono"
                  type="number"
                  min="0"
                  max="50"
                  step="2"
                  inputmode="numeric"
                  title="追问时随问题带给模型的历史消息条数（2 条 ≈ 1 轮问答）"
                />
                <em>条</em>
              </div>
            </label>
          </div>

          <label class="field">
            <span class="field-label">
              嵌入输入上限
              <em class="field-badge">100–8000 字</em>
            </span>
            <div class="input-suffix">
              <input
                v-model.number="retrieval.embed_max_chars"
                class="input mono"
                type="number"
                min="100"
                max="8000"
                step="50"
                inputmode="numeric"
                title="送进向量模型的正文长度，超出的尾部不参与向量（仍可被关键词搜到）"
              />
              <em>字</em>
            </div>
          </label>

          <div class="rerank-sep"></div>

          <label class="field rerank-toggle">
            <span class="field-label">重排序（本地 reranker）</span>
            <div class="toggle-row">
              <button
                class="seg-btn"
                type="button"
                :class="{ active: retrieval.rerank_enabled }"
                @click="retrieval.rerank_enabled = !retrieval.rerank_enabled"
              >
                {{ retrieval.rerank_enabled ? '已启用' : '未启用' }}
              </button>
              <span class="cfg-hint">先召回一批候选，再用 BGE reranker 精排取最相关的前几条</span>
            </div>
          </label>

          <template v-if="retrieval.rerank_enabled">
            <label class="field">
              <span class="field-label">
                reranker 权重目录
                <em class="field-badge">FlagEmbedding · 本地路径</em>
              </span>
              <input
                v-model="retrieval.rerank_model_path"
                class="input mono"
                spellcheck="false"
                placeholder="D:/models/bge-reranker-v2-m3"
              />
            </label>

            <div class="cfg-row">
              <label class="field">
                <span class="field-label">
                  精排候选数
                  <em class="field-badge">5–100</em>
                </span>
                <div class="input-suffix">
                  <input
                    v-model.number="retrieval.rerank_top_n"
                    class="input mono"
                    type="number"
                    min="5"
                    max="100"
                    step="5"
                    inputmode="numeric"
                    title="交给 reranker 打分的候选条数，越多越慢（CPU 推理）"
                  />
                  <em>条</em>
                </div>
              </label>
              <label class="field">
                <span class="field-label">
                  精排后保留
                  <em class="field-badge">1–30</em>
                </span>
                <div class="input-suffix">
                  <input
                    v-model.number="retrieval.rerank_keep"
                    class="input mono"
                    type="number"
                    min="1"
                    max="30"
                    step="1"
                    inputmode="numeric"
                    title="精排后保留进 prompt 的条数，通常等于检索条数 TOP_K"
                  />
                  <em>条</em>
                </div>
              </label>
            </div>
          </template>

          <div class="rerank-sep"></div>

          <label class="field rerank-toggle">
            <span class="field-label">跨语言扩展（中文提问 → 英文手册）</span>
            <div class="toggle-row">
              <button
                class="seg-btn"
                type="button"
                :class="{ active: retrieval.cross_lingual_expand }"
                @click="retrieval.cross_lingual_expand = !retrieval.cross_lingual_expand"
              >
                {{ retrieval.cross_lingual_expand ? '已启用' : '未启用' }}
              </button>
              <span class="cfg-hint">
                把「回零方式 / 反馈类型」这类中文概念映射成手册里的英文术语（homing / E_TYPE），
                再各走一路召回；关掉后中文提问搜不到英文词条
              </span>
            </div>
          </label>

          <template v-if="retrieval.cross_lingual_expand">
            <label class="field rerank-toggle">
              <span class="field-label">术语表未命中时用 LLM 兜底</span>
              <div class="toggle-row">
                <button
                  class="seg-btn"
                  type="button"
                  :class="{ active: retrieval.expand_llm_fallback }"
                  @click="retrieval.expand_llm_fallback = !retrieval.expand_llm_fallback"
                >
                  {{ retrieval.expand_llm_fallback ? '已启用' : '未启用' }}
                </button>
                <span class="cfg-hint">
                  内置术语表没覆盖的概念，让 LLM 翻成英文检索词（同一问题只翻一次，结果缓存 30 分钟）；
                  关掉则只认内置术语表，零延迟但覆盖有限
                </span>
              </div>
            </label>
          </template>

          <label class="field rerank-toggle">
            <span class="field-label">目录映射（中文黑话 → 手册章节）</span>
            <div class="toggle-row">
              <button
                class="seg-btn"
                type="button"
                :class="{ active: retrieval.catalog_expand }"
                @click="retrieval.catalog_expand = !retrieval.catalog_expand"
              >
                {{ retrieval.catalog_expand ? '已启用' : '未启用' }}
              </button>
              <span class="cfg-hint">
                把手册目录摊给模型，让它按功能挑章节——「位置触发 / 飞拍」这类手册里叫
                Position Event Generation 的说法，术语表永远收不全；
                术语表已认出的概念不会再走这条路，所以不额外耗时
              </span>
            </div>
          </label>

          <template v-if="retrieval.catalog_expand">
            <label class="field rerank-toggle">
              <span class="field-label">目录映射调用 LLM</span>
              <div class="toggle-row">
                <button
                  class="seg-btn"
                  type="button"
                  :class="{ active: retrieval.catalog_llm }"
                  @click="retrieval.catalog_llm = !retrieval.catalog_llm"
                >
                  {{ retrieval.catalog_llm ? '已启用' : '未启用' }}
                </button>
                <span class="cfg-hint">
                  每次多 2~4s（同一问题缓存）。关掉后这一路不再召回，等于只用术语表——
                  覆盖率会明显下降，一般不建议关
                </span>
              </div>
            </label>
          </template>

          <div class="cfg-actions">
            <button class="btn ghost sm" type="button" @click="resetRetrieval">
              <Icon name="eraser" :size="13" />
              <span>恢复默认</span>
            </button>
            <span class="cfg-hint">默认 8 条 / 相似度 0 / 笔记 1200 / 手册 900 / 无重叠 / 历史 10 条 / 嵌入 700</span>
          </div>

          <p class="field-help">
            检索参数保存后立即对新提问生效；<b>切分参数只影响之后的索引</b>——已入库的内容要按新粒度重切，
            需到上方「索引位置」执行一次「重建全部索引」（手册需重新解析入库）。
            reranker 首次提问时才加载权重（CPU 上需数秒），后续常驻内存。
          </p>
          <p v-for="h in retrievalHints" :key="h" class="cfg-hint ret-hint">
            <Icon name="info" :size="12" />{{ h }}
          </p>
        </div>
      </section>

      <!-- ==================== 联网搜索 ==================== -->
      <section class="card cfg-card">
        <header class="cfg-head">
          <div class="cfg-ic green"><Icon name="search" :size="17" /></div>
          <div class="cfg-head-text">
            <h3>联网搜索</h3>
            <span>本地知识库零命中时兜底 · 博查 Web Search</span>
          </div>
          <span
            class="badge"
            :class="search.enabled && cfg.search?.api_key_set ? 'ok-soft' : 'warn'"
          >
            {{ search.enabled ? (cfg.search?.api_key_set ? '已启用' : '缺 Key') : '已关闭' }}
          </span>
        </header>
        <div class="cfg-body">
          <label class="field rerank-toggle">
            <span class="field-label">零命中时联网</span>
            <div class="toggle-row">
              <button
                class="seg-btn"
                type="button"
                :class="{ active: search.enabled }"
                @click="search.enabled = !search.enabled"
              >
                {{ search.enabled ? '已启用' : '已关闭' }}
              </button>
              <span class="cfg-hint">
                只有本地一条都没检索到时才调用一次；按次计费（约 ¥0.036/次）。
                关闭后完全不联网
              </span>
            </div>
          </label>

          <div class="cfg-row">
            <label class="field">
              <span class="field-label">服务商</span>
              <select v-model="search.provider" class="input">
                <option value="bocha">博查 Web Search</option>
              </select>
            </label>
            <label class="field narrow">
              <span class="field-label">返回条数</span>
              <input
                v-model.number="search.count"
                class="input mono"
                type="number"
                min="1"
                max="20"
                step="1"
                inputmode="numeric"
              />
            </label>
          </div>

          <label class="field">
            <span class="field-label">
              API Key
              <em class="field-badge">仅本机保存</em>
            </span>
            <div class="input-wrap">
              <input
                v-model="search.api_key"
                class="input mono"
                :type="showSearchKey ? 'text' : 'password'"
                :placeholder="
                  cfg.search?.api_key_set
                    ? `已设置（${cfg.search?.api_key_masked}）· 留空不修改`
                    : '尚未设置'
                "
                autocomplete="new-password"
                spellcheck="false"
              />
              <button
                class="icon-btn inner"
                type="button"
                :title="showSearchKey ? '隐藏' : '显示'"
                @click="showSearchKey = !showSearchKey"
              >
                <Icon :name="showSearchKey ? 'eyeOff' : 'eye'" :size="15" />
              </button>
            </div>
          </label>

          <div class="cfg-row">
            <label class="field">
              <span class="field-label">时间范围</span>
              <select v-model="search.freshness" class="input">
                <option value="noLimit">不限</option>
                <option value="oneYear">一年内</option>
                <option value="oneMonth">一个月内</option>
                <option value="oneWeek">一周内</option>
              </select>
            </label>
            <label class="field">
              <span class="field-label">
                单条正文截断
                <em class="field-badge">200–4000 字</em>
              </span>
              <div class="input-suffix">
                <input
                  v-model.number="search.max_chars"
                  class="input mono"
                  type="number"
                  min="200"
                  max="4000"
                  step="100"
                  inputmode="numeric"
                  title="每条网页摘要最多带多少字进 prompt；太长会挤掉本地资料"
                />
                <em>字</em>
              </div>
            </label>
          </div>

          <label class="field">
            <span class="field-label">
              屏蔽站点
              <em class="field-badge">逗号分隔 · 可留空</em>
            </span>
            <input
              v-model="search.block_sites"
              class="input mono"
              placeholder="docin.com, book118.com"
              spellcheck="false"
              title="文档分享站只有试读片段，正文抓不全还会挤掉有用结果；按域名后缀匹配"
            />
          </label>

          <div class="cfg-actions">
            <button class="btn ghost sm" :disabled="searchTest.running" @click="testSearch">
              <Icon name="zap" :size="13" />
              <span>{{ searchTest.running ? '测试中…' : '测试连接' }}</span>
            </button>
            <span
              v-if="searchTest.ok !== null"
              class="test-result"
              :class="searchTest.ok ? 'ok' : 'bad'"
            >
              <span class="dot" :class="searchTest.ok ? 'ok' : 'err'" />{{ searchTest.text }}
            </span>
            <span v-else class="cfg-hint">
              <Icon name="info" :size="12" />网页来源单独分组，不影响手册角标
            </span>
          </div>

          <p class="field-help">
            本地优先：手册/笔记命中时<strong>绝不联网</strong>；兜底时角标顺序仍是「本地片段在前、网页在后」，
            回答里会点明网站名。网页内容只作补充，与手册冲突以手册为准。
          </p>
        </div>
      </section>

      <!-- ==================== 索引位置 ==================== -->
      <section class="card cfg-card span2">
        <header class="cfg-head">
          <div class="cfg-ic amber"><Icon name="folder" :size="17" /></div>
          <div class="cfg-head-text">
            <h3>索引位置</h3>
            <span>笔记根目录为附件的基准路径；6 类索引位置各自可自定义（前 5 类最多 3 个，第 1 个为主位置；草稿箱为单目录）</span>
          </div>
        </header>

        <div class="cfg-body">
          <!-- 笔记根目录（vault_root）：附件与草稿箱的基准路径。
               2026-12-07 从「隐藏字段」提到界面：它为空时笔记图片全 404，
               而设置页此前没有任何入口，用户只能去改数据库。 -->
          <div class="vault-root-field">
            <label class="field">
              <span class="field-label">
                笔记根目录
                <em class="field-badge">附件基准路径 · 必须填仓库根</em>
              </span>
              <div class="db-dir-row">
                <input
                  v-model="paths.vault_root"
                  class="input mono"
                  placeholder="D:\Notes"
                  spellcheck="false"
                />
                <button class="btn ghost sm" type="button" :disabled="picking" @click="pickVaultRoot">
                  <Icon name="folder" :size="13" />选择…
                </button>
              </div>
              <span class="field-help">
                填 Obsidian 仓库的<b>根目录</b>（如 D:\Notes），不要填某个子文件夹。
                笔记里的图片写成「_attachments/2026/xxx.png」这类相对路径，附件服务按「根目录 + 相对路径」定位文件；
                留空会导致所有笔记图片裂图（接口返回 404）。
              </span>
            </label>
          </div>

          <div class="loc-grid">
            <div v-for="g in ROOT_GROUPS" :key="g.key" class="loc-group">
              <div class="loc-head">
                <Icon :name="g.icon" :size="13" />
                <b>{{ g.label }}</b>
                <em class="field-badge">{{ g.badge ?? '最多 3 个' }}</em>
              </div>
              <div class="loc-slots">
                <div v-for="(_, i) in rootsOf(g.key)" :key="i" class="loc-slot">
                  <span class="loc-tag" :class="{ main: i === 0 }">{{ i === 0 ? '主' : i + 1 }}</span>
                  <input
                    v-model="paths[g.key][i]"
                    class="input mono"
                    :placeholder="g.placeholder"
                    spellcheck="false"
                  />
                  <button
                    class="loc-pick"
                    type="button"
                    title="从文件夹中选择"
                    :disabled="picking"
                    @click="repickRoot(g.key, i)"
                  >
                    <Icon name="folder" :size="12" />
                  </button>
                  <button class="loc-del" type="button" title="移除该位置" @click="removeRoot(g.key, i)">
                    <Icon name="x" :size="11" />
                  </button>
                </div>
                <span v-if="!rootsOf(g.key).length" class="chips-empty">
                  {{ g.key === 'after_sales_roots' || g.key === 'memo_roots' || g.key === 'draft_roots'
                    ? '未配置（使用默认位置）'
                    : '未配置' }}
                </span>
                <button
                  v-if="rootsOf(g.key).length < maxOf(g.key)"
                  class="chip add"
                  type="button"
                  :disabled="picking"
                  title="打开文件夹选择框"
                  @click="addRoot(g.key)"
                >
                  <Icon name="plus" :size="11" />{{ picking ? '等待选择…' : '添加位置' }}
                </button>
              </div>
              <span class="field-help">{{ g.hint }}</span>
            </div>
          </div>

          <div class="db-file-field">
            <label class="field">
              <span class="field-label">
                程序数据库文件位置
                <em class="field-badge">workbench.db · 切换需重启</em>
              </span>
              <div class="db-dir-row">
                <input
                  v-model="dbFileDir"
                  class="input mono"
                  placeholder="D:\AkaiRyeData"
                  spellcheck="false"
                />
                <button class="btn ghost sm" type="button" :disabled="picking" @click="pickDbFileDir">
                  <Icon name="folder" :size="13" />选择…
                </button>
              </div>
              <span class="field-help">
                知识库自身的索引数据库（切块 + 向量）存放目录，与上面的「数据库索引位置」资料目录无关；
                切换时自动复制现有库，重启后端后生效。当前：{{ dbLoc?.db_file || '—' }}
              </span>
            </label>
          </div>

          <!-- 索引维护：只剩一行统计 + 重建入口（原「待跟进阈值 / 看板默认范围」那块
               占了两行，2026-12-05 按用户要求把空间让给下面的「背景图片」）。
               重建按钮是全站唯一入口，别删：换向量模型 / 改切分粒度后都要靠它。 -->
          <div class="index-line">
            <span class="il-item">
              <b>{{ readyNotes }}<em>/{{ totalNotes }}</em></b>
              笔记已索引
            </span>
            <span class="il-item"><b>{{ chunkCount.toLocaleString() }}</b>切块</span>
            <span class="il-item"><b>{{ vectorDim || '—' }}</b>向量维度</span>
            <button
              class="btn ghost sm il-btn"
              type="button"
              :disabled="indexing || indexRunning"
              @click="reindexAll"
            >
              <Icon name="refresh" :size="13" />
              <span>{{ indexRunning ? '索引中…' : '重建全部索引' }}</span>
            </button>
          </div>

          <div v-if="indexRunning" class="index-progress">
            <div class="ip-head">
              <span>{{ kbStats?.indexing?.current || '正在建立索引' }}</span>
              <em>{{ indexPct }}%</em>
            </div>
            <div class="ip-bar"><i :style="{ width: indexPct + '%' }" /></div>
          </div>
        </div>
      </section>

      <!-- ==================== 背景图片 ==================== -->
      <section class="card cfg-card span2">
        <header class="cfg-head">
          <div class="cfg-ic"><Icon name="sun" :size="17" /></div>
          <div class="cfg-head-text">
            <h3>背景图片</h3>
            <span>图片放在本机目录里，点缩略图即可切换整个工作台的壁纸</span>
          </div>
          <span class="badge muted">{{ wallpaper.items.length }} 张可选</span>
        </header>

        <div class="cfg-body">
          <label class="field">
            <span class="field-label">
              背景图片存放位置
              <em class="field-badge">jpg / png / webp / gif</em>
            </span>
            <div class="db-dir-row">
              <input
                v-model="wallpaper.dir"
                class="input mono"
                :placeholder="wallpaper.defaultDir || '选择一个存放背景图的文件夹'"
                spellcheck="false"
                @blur="commitWallpaperDir"
                @keyup.enter="commitWallpaperDir"
              />
              <button class="btn ghost sm" type="button" @click="pickWallpaperDir">
                <Icon name="folder" :size="13" />选择…
              </button>
              <button
                class="btn ghost sm"
                type="button"
                :disabled="wallpaper.loading"
                @click="loadWallpapers()"
              >
                <Icon name="refresh" :size="13" />刷新
              </button>
            </div>
            <span class="field-help">
              换壁纸不用重启：选中记进 config.ui，下次打开还是这张。留空则用默认目录
              {{ wallpaper.defaultDir || '（data/backgrounds）' }}。
            </span>
            <span v-if="!wallpaper.exists" class="field-help warn-line">
              目录还不存在——点「添加图片」会自动建好，也可以先在磁盘上建好再点「刷新」。
            </span>
          </label>

          <div class="wp-strip">
            <button
              class="wp-item default"
              type="button"
              :class="{ active: !wallpaper.current }"
              title="使用程序内置壁纸"
              @click="applyWallpaper('')"
            >
              <span class="wp-holder"><Icon name="sun" :size="18" /></span>
              <em>默认</em>
            </button>
            <!-- 每张图外面套一层：删除按钮不能放进 .wp-item 里（button 套 button 是非法结构，
                 Vue 会告警、点击也容易串） -->
            <div v-for="it in wallpaper.items" :key="it.name" class="wp-cell">
              <button
                class="wp-item"
                type="button"
                :class="{ active: it.name === wallpaper.current }"
                :title="it.name"
                @click="applyWallpaper(it.name)"
              >
                <img :src="it.url" :alt="it.name" loading="lazy" />
                <em>{{ it.name }}</em>
              </button>
              <button
                class="wp-del"
                type="button"
                title="删除这张背景图"
                @click.stop="askDeleteWallpaper(it.name)"
              >
                <Icon name="trash" :size="10" />
              </button>
            </div>
            <label class="wp-add" :title="`把图片加入 ${wallpaper.dir || '默认目录'}`">
              <Icon name="plus" :size="15" />
              <span>添加图片</span>
              <input type="file" accept="image/*" multiple hidden @change="addWallpaperFiles" />
            </label>
          </div>

          <!-- 删除确认：只是一张图的取舍，不值得打断流程开弹窗，就地确认即可 -->
          <div v-if="pendingDelete" class="wp-confirm">
            <Icon name="trash" :size="12" />
            <span>从磁盘删除「<b>{{ pendingDelete }}</b>」？</span>
            <span class="wp-confirm-tip">文件会从该目录移除，之后可用「添加图片」再放回来</span>
            <span class="wp-confirm-actions">
              <button class="btn ghost sm" type="button" :disabled="deleting" @click="pendingDelete = ''">
                取消
              </button>
              <button class="btn danger sm" type="button" :disabled="deleting" @click="confirmDeleteWallpaper">
                {{ deleting ? '删除中…' : '删除' }}
              </button>
            </span>
          </div>

          <p class="field-help">
            缩略图按文件名排序；同名图片不会被覆盖（自动加 -1 / -2）。悬停缩略图，点左上角的垃圾桶可删除这张图。
            建议先把图压到 2560px 宽以内再放进来——背景图太大只会拖慢每次打开的速度。
          </p>
        </div>
      </section>

      <!-- ==================== 品牌枚举 ==================== -->
      <section class="card cfg-card">
        <header class="cfg-head">
          <div class="cfg-ic green"><Icon name="book" :size="17" /></div>
          <div class="cfg-head-text">
            <h3>品牌枚举</h3>
            <span>手册筛选与对比使用的固定品牌</span>
          </div>
          <span class="badge muted">{{ brands.filter((b) => b.enabled).length }} 个启用</span>
        </header>
        <div class="cfg-body">
          <div class="chips">
            <button
              v-for="b in brands"
              :key="b.name"
              class="chip brand"
              :class="{ off: !b.enabled }"
              type="button"
              :title="b.enabled ? '点击停用（筛选器中隐藏）' : '点击启用'"
              @click="toggleBrand(b)"
            >
              <span class="chip-text">{{ b.name }}</span>
              <span class="chip-state">{{ b.enabled ? '启用' : '停用' }}</span>
            </button>
            <span v-if="!brands.length && !addingBrand" class="chips-empty">
              暂无品牌 · 从 PDF 手册解析时自动积累
            </span>
            <button
              v-if="!addingBrand"
              class="chip add"
              type="button"
              @click="addingBrand = true"
            >
              <Icon name="plus" :size="11" />新增品牌
            </button>
            <span v-else class="chip-input">
              <input
                v-model="newBrand"
                class="input"
                placeholder="品牌名称"
                @keyup.enter="addBrand"
                @keyup.esc="addingBrand = false"
              />
              <button class="btn primary sm" type="button" @click="addBrand">新增</button>
            </span>
          </div>
          <p class="field-help">
            使用固定枚举而非自由输入，避免「高创 / ADVANCED / 高创科技」这类命名分裂；新增与停用即时生效，停用不会清除已有手册的品牌标记。
          </p>
        </div>
      </section>

    </div>

    <footer class="settings-foot">
      <Icon name="info" :size="13" />
      <span>
        配置保存后热生效，无需重启；当前状态：{{ configComplete ? '必备项已配置完成' : `待配置 ${missingText || '必要项'}` }}。
        索引范围修改后，相关页面会在下一次刷新时同步；背景图片是点一下即时生效。
      </span>
    </footer>

    <div v-if="loading" class="page-loading">
      <span class="dot ok" />正在读取配置…
    </div>
  </div>
</template>

<style scoped>
.page-settings {
  container-type: inline-size;
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding-bottom: 4px;
}

/* ---------------- 页头 ---------------- */
.settings-top {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 14px;
  flex-wrap: wrap;
  padding: 2px 2px 0;
}
.settings-title h2 {
  margin: 0 0 2px;
  font-size: 20px;
  font-weight: 650;
  letter-spacing: -0.3px;
}
.settings-title p { margin: 0; font-size: 11.5px; color: var(--ink-2); }
.settings-top-actions { display: flex; align-items: center; gap: 9px; flex-wrap: wrap; }
.save-status {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 11.5px;
  color: #5c5951;
  white-space: nowrap;
  background: var(--glass-4);
  border: 1px solid var(--hairline);
  border-radius: 999px;
  padding: 3px 9px;
}
.save-status.dirty { color: var(--amber-ink); }

.load-error {
  display: flex;
  align-items: center;
  gap: 7px;
  padding: 9px 12px;
  border: 1px solid var(--red-line);
  background: var(--red-soft);
  color: var(--red);
  border-radius: 10px;
  font-size: 12px;
}
.load-error .link-btn { margin-left: auto; color: var(--red); }

/* ---------------- 卡片网格 ---------------- */
.settings-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
  align-items: start;
}
.cfg-card { overflow: hidden; }
.cfg-card.span2 { grid-column: 1 / -1; }

.cfg-head {
  display: flex;
  align-items: center;
  gap: 9px;
  padding: 13px 15px 12px;
  border-bottom: 1px solid var(--line-soft);
}
.cfg-head-text { min-width: 0; display: flex; flex-direction: column; gap: 1px; }
.cfg-head h3 { margin: 0; font-size: 13.5px; font-weight: 640; letter-spacing: 0.1px; }
.cfg-head-text > span { font-size: 11.5px; color: #5f5c54; line-height: 1.45; }
.cfg-head > .badge { margin-left: auto; flex: none; }
.cfg-head-right { margin-left: auto; flex: none; }

.cfg-ic {
  width: 32px;
  height: 32px;
  flex: none;
  border-radius: 9px;
  display: grid;
  place-items: center;
  background: var(--blue-soft);
  color: var(--blue-ink);
}
.cfg-ic.violet { background: var(--violet-soft); color: var(--violet); }
.cfg-ic.green { background: var(--green-soft); color: var(--green-ink); }
.cfg-ic.amber { background: var(--amber-soft); color: var(--amber-ink); }
.cfg-ic.blue { background: var(--blue-soft); color: var(--blue-ink); }

.cfg-body {
  padding: 14px 15px 15px;
  display: flex;
  flex-direction: column;
  gap: 11px;
}
.cfg-grid-2 {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px 22px;
}
.cfg-col { display: flex; flex-direction: column; gap: 11px; min-width: 0; }
.cfg-row { display: flex; gap: 9px; align-items: flex-start; }
.cfg-row .field { flex: 1; min-width: 0; }
.cfg-row .field.narrow { flex: 0 0 118px; }

/* ---------------- 索引位置 ---------------- */
.loc-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px 22px;
  margin: 4px 0 6px;
}
.loc-group {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
  padding: 10px 12px;
  border: 1px solid var(--line-soft);
  border-radius: 9px;
  background: var(--surface);
}
.loc-head {
  display: flex;
  align-items: center;
  gap: 5px;
  color: var(--ink-2);
}
.loc-head b { font-size: 11.5px; font-weight: 600; }
.loc-head .field-badge { margin-left: auto; }
.loc-slots { display: flex; flex-direction: column; gap: 5px; }
.loc-slot { display: flex; align-items: center; gap: 6px; }
.loc-slot .input { flex: 1; min-width: 0; }
.loc-tag {
  flex: none;
  width: 20px;
  height: 20px;
  border-radius: 6px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 9.5px;
  font-weight: 600;
  color: var(--muted);
  background: var(--surface);
  border: 1px solid var(--line-soft);
}
.loc-tag.main { color: var(--blue-ink); background: var(--blue-soft); border-color: var(--blue-line); }
.loc-del {
  flex: none;
  width: 20px;
  height: 20px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border: 1px solid transparent;
  border-radius: 6px;
  background: transparent;
  color: var(--muted);
  cursor: pointer;
}
.loc-del:hover { color: var(--red-ink, #b3261e); border-color: var(--line-soft); background: var(--card); }
/* 行内「从文件夹中选择」：与删除按钮同尺寸，不抢输入框宽度 */
.loc-pick {
  flex: none;
  width: 20px;
  height: 20px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border: 1px solid transparent;
  border-radius: 6px;
  background: transparent;
  color: var(--muted);
  cursor: pointer;
}
.loc-pick:hover:not(:disabled) { color: var(--blue-ink); border-color: var(--line-soft); background: var(--card); }
.loc-pick:disabled { opacity: 0.4; cursor: default; }
/* 程序数据库文件位置：输入框 + 选择按钮同行 */
.db-dir-row { display: flex; gap: 6px; align-items: center; }
.db-dir-row .input { flex: 1; min-width: 0; }
.db-dir-row .btn { flex: none; }
.db-file-field { margin-top: 4px; padding-top: 11px; border-top: 1px dashed var(--line-soft); }
/* 笔记根目录：放在 6 类索引位置之前，用下虚线把它和下面的列表分开——
   它是附件的「基准」而不是并列的一组位置，视觉上要能看出层级。 */
.vault-root-field { padding-bottom: 12px; margin-bottom: 2px; border-bottom: 1px dashed var(--line-soft); }
.vault-root-field .field-help b { font-weight: 600; color: var(--ink-2); }
@media (max-width: 1080px) {
  .loc-grid { grid-template-columns: minmax(0, 1fr); }
}

/* ---------------- 表单 ---------------- */
.field { display: flex; flex-direction: column; gap: 5px; min-width: 0; }
.field-label {
  display: flex;
  align-items: center;
  gap: 5px;
  font-size: 11.5px;
  font-weight: 500;
  color: var(--ink-2);
  line-height: 1.4;
}
.field-badge {
  font-style: normal;
  font-size: 9.5px;
  font-weight: 500;
  color: var(--muted);
  background: var(--hairline-soft);
  border-radius: 4px;
  padding: 1px 4px;
}
.field-help { margin: 0; font-size: 10.5px; color: var(--ink-3); line-height: 1.65; }
.status-inline { font-size: 9.5px; margin-left: auto; color: var(--muted); }
.status-inline.ok { color: var(--green-ink); }
.status-inline.bad { color: var(--amber-ink); }

.input {
  width: 100%;
  height: 32px;
  border: 1px solid var(--hairline);
  border-radius: 8px;
  background: var(--glass-4);
  padding: 0 9px;
  font-size: 12.5px;
  color: var(--ink);
  transition: border-color 0.14s, box-shadow 0.14s, background 0.14s;
}
.input::placeholder { color: var(--muted-2); }
.input:focus {
  outline: none;
  border-color: var(--blue);
  background: var(--card);
  box-shadow: 0 0 0 3px rgba(42, 120, 214, 0.12);
}
.input.mono { font-family: var(--mono); font-size: 11.5px; letter-spacing: -0.1px; }
.input[readonly] { background: var(--glass-4); color: var(--ink-2); }
select.input { padding-right: 26px; cursor: pointer; }

.input-wrap { position: relative; }
.input-wrap .input { padding-right: 34px; }
.icon-btn.inner { position: absolute; right: 2px; top: 1px; width: 30px; height: 30px; }

.input-suffix { position: relative; }
.input-suffix .input { padding-right: 30px; }
.input-suffix em {
  position: absolute;
  right: 9px;
  top: 50%;
  transform: translateY(-50%);
  font-style: normal;
  font-size: 10.5px;
  color: var(--muted);
  pointer-events: none;
}

/* ---------------- 分段 / 动作 ---------------- */
.seg-btn:disabled { opacity: 0.45; cursor: not-allowed; }
.cfg-actions { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin-top: 1px; }
.cfg-hint {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 10.5px;
  color: var(--ink-3);
  line-height: 1.5;
}
/* 参数提示用 <p> 排版：需要按块换行，且长句要能自然折行 */
p.cfg-hint { margin: 0; }
/* reranker 配置区：与上方切分参数用一条虚线隔开 */
.rerank-sep { margin-top: 4px; padding-top: 12px; border-top: 1px dashed var(--line-soft); }
.rerank-toggle .toggle-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.rerank-toggle .seg-btn { flex: none; }
.test-result {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 11px;
  line-height: 1.5;
  max-width: 100%;
  word-break: break-word;
}
.test-result.ok { color: var(--green-ink); }
.test-result.bad { color: var(--red); }

.cfg-note {
  display: flex;
  align-items: flex-start;
  gap: 5px;
  margin: 0;
  padding: 7px 9px;
  border-radius: 7px;
  background: var(--glass-4);
  font-size: 10.5px;
  color: var(--ink-2);
  line-height: 1.6;
}
.cfg-note.warn { background: var(--amber-soft); color: var(--amber-ink); }
.cfg-note .ic { margin-top: 1px; flex: none; }

/* ---------------- chips ---------------- */
.chips { display: flex; flex-wrap: wrap; gap: 5px; align-items: center; }
.chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 26px;
  max-width: 100%;
  padding: 0 8px;
  border: 1px solid var(--line);
  border-radius: 7px;
  background: var(--glass-4);
  color: var(--ink-2);
  font-size: 11.5px;
  line-height: 1;
}
.chip-text { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 260px; }
.chip button {
  border: 0;
  background: none;
  padding: 0;
  display: grid;
  place-items: center;
  color: var(--muted);
  border-radius: 3px;
}
.chip button:hover { color: var(--red); }
.chip.add {
  border-style: dashed;
  border-color: var(--blue-line);
  background: rgba(234, 242, 253, 0.55);
  color: var(--blue-ink);
  cursor: pointer;
}
.chip.add:hover { background: var(--blue-soft); }
.chip.brand { cursor: pointer; font-family: inherit; }
.chip.brand:hover { border-color: var(--blue-line); }
.chip.brand .chip-state {
  font-size: 9.5px;
  color: var(--green-ink);
  background: var(--green-soft);
  border-radius: 3px;
  padding: 1px 3px;
}
.chip.brand.off { opacity: 0.55; border-style: dashed; }
.chip.brand.off .chip-state { color: var(--muted); background: var(--hairline-soft); }
.chips-empty { font-size: 10.5px; color: var(--muted); }

.chip-input { display: inline-flex; align-items: center; gap: 5px; flex: 1 1 220px; min-width: 180px; }
.chip-input .input { height: 28px; font-size: 11.5px; }
.chip-input .btn { height: 28px; }

/* ---------------- 索引统计（一行版） ----------------
 * 原来是两组上下叠的「大数字 + 小标签」，占两行；现在压成一行小字，
 * 把省下的高度让给「背景图片」。数字仍用 tabular-nums，扫一眼就能对上。 */
.index-line {
  display: flex;
  align-items: center;
  gap: 16px;
  padding-top: 10px;
  border-top: 1px solid var(--line-soft);
  flex-wrap: wrap;
  font-size: 10.5px;
  color: var(--ink-3);
}
.index-line .il-item { display: inline-flex; align-items: baseline; gap: 4px; }
.index-line b {
  font-size: 13px;
  font-weight: 620;
  color: var(--ink);
  font-variant-numeric: tabular-nums;
}
.index-line b em { font-style: normal; font-size: 10px; font-weight: 500; color: var(--muted); }
.index-line .il-btn { margin-left: auto; height: 26px; }

/* ---------------- 背景图片 ---------------- */
.wp-strip {
  display: flex;
  align-items: stretch;
  gap: 8px;
  flex-wrap: wrap;
}
.wp-item {
  width: 104px;
  padding: 0;
  border: 1px solid var(--line);
  border-radius: 8px;
  overflow: hidden;
  background: var(--glass-4);
  cursor: pointer;
  display: flex;
  flex-direction: column;
  position: relative;
  transition: border-color 0.15s ease, transform 0.15s ease;
}
.wp-item:hover { border-color: var(--blue-line); transform: translateY(-1px); }
/* 选中：描边变蓝 + 左上角一个小勾，不铺底色（和全站「不加蒙版」一致） */
.wp-item.active { border-color: var(--blue); box-shadow: inset 0 0 0 1px var(--blue); }
.wp-item.active::after {
  content: '';
  position: absolute;
  top: 4px;
  right: 4px;
  width: 13px;
  height: 13px;
  border-radius: 50%;
  background: var(--blue) url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='white' stroke-width='3.4' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='m5 12.5 4.2 4.2L19 6.8'/%3E%3C/svg%3E")
    center / 10px no-repeat;
}
.wp-item img { display: block; width: 100%; height: 58px; object-fit: cover; }
.wp-item .wp-holder {
  height: 58px;
  display: grid;
  place-items: center;
  color: var(--ink-3);
  background: var(--glass-3);
}
.wp-item em {
  font-style: normal;
  font-size: 10px;
  line-height: 1.5;
  padding: 2px 5px 3px;
  color: var(--ink-3);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  text-align: left;
}
.wp-item.active em { color: var(--ink-2); }
/* 缩略图外层：删除按钮的定位容器（不能塞进 .wp-item，button 里不能再套 button） */
.wp-cell { position: relative; }
/* 反相令牌配色：浅色主题下是深灰圆 + 白图标，深色主题下是浅灰圆 + 深图标，
   压在任意亮度的缩略图上都看得见（不要用 glass 那种近白底，亮图上会消失） */
.wp-del {
  position: absolute;
  top: 4px;
  left: 4px;
  width: 17px;
  height: 17px;
  padding: 0;
  border: 0;
  border-radius: 50%;
  display: grid;
  place-items: center;
  background: var(--ink-3);
  color: var(--paper);
  cursor: pointer;
  opacity: 1;
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.35);
  transition: transform 0.15s ease, background 0.15s ease, color 0.15s ease;
}
.wp-cell:hover .wp-del { background: var(--ink-2); }
.wp-del:hover { background: var(--red); color: #fff; }
.wp-del:active { transform: scale(0.92); }
/* 删除确认条：就地确认，不弹窗 */
.wp-confirm {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-top: 8px;
  padding: 6px 10px;
  border: 1px solid var(--red-line);
  border-radius: 8px;
  background: var(--red-soft);
  font-size: 11.5px;
  color: var(--ink-2);
}
.wp-confirm b { font-weight: 620; color: var(--ink); word-break: break-all; }
.wp-confirm-tip { color: var(--ink-3); font-size: 10.5px; }
.wp-confirm-actions { display: inline-flex; gap: 6px; margin-left: auto; }
.wp-confirm .btn.danger { background: var(--red); border-color: var(--red); color: #fff; }
.wp-confirm .btn.danger:hover { background: var(--red); filter: brightness(0.94); }
.wp-add {
  width: 104px;
  min-height: 78px;
  border: 1px dashed var(--blue-line);
  border-radius: 8px;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 3px;
  font-size: 10px;
  color: var(--blue-ink);
  background: rgba(234, 242, 253, 0.35);
  cursor: pointer;
}
.wp-add:hover { background: var(--blue-soft); }
.wp-add input { display: none; }
.warn-line { color: var(--amber-ink); }

.index-progress { display: flex; flex-direction: column; gap: 5px; }
.ip-head {
  display: flex;
  justify-content: space-between;
  gap: 10px;
  font-size: 10.5px;
  color: var(--blue-ink);
}
.ip-head span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ip-head em { font-style: normal; color: var(--ink-2); font-variant-numeric: tabular-nums; }
.ip-bar { height: 5px; border-radius: 99px; background: var(--line-strong); overflow: hidden; }
.ip-bar i {
  display: block;
  height: 100%;
  border-radius: 99px;
  background: linear-gradient(90deg, var(--blue), #5aa0ee);
  transition: width 0.4s ease;
}

/* ---------------- 页脚 / loading ---------------- */
.settings-foot {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  padding: 8px 11px;
  margin: 0 2px 8px;
  border-radius: 9px;
  background: var(--glass-2);
  backdrop-filter: var(--glass-blur);
  border: 1px solid var(--hairline);
  font-size: 11px;
  color: var(--ink-2);
  line-height: 1.7;
}
.settings-foot .ic { flex: none; margin-top: 1px; }

.page-loading {
  position: fixed;
  right: 22px;
  bottom: 18px;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 7px 12px;
  border-radius: 999px;
  background: var(--glass-5);
  border: 1px solid var(--line);
  box-shadow: var(--shadow-sm);
  font-size: 11.5px;
  color: var(--ink-2);
  z-index: 20;
}

/* ---------------- 窄容器（知识助手展开时主区会变窄） ---------------- */
@container (max-width: 860px) {
  .settings-grid { grid-template-columns: minmax(0, 1fr); }
  .cfg-card.span2 { grid-column: auto; }
  .cfg-grid-2 { grid-template-columns: minmax(0, 1fr); }
}
@container (max-width: 560px) {
  .cfg-row { flex-wrap: wrap; }
  .cfg-row .field.narrow { flex: 1 1 100%; }
  .settings-top { align-items: flex-start; }
}
</style>
