<script setup lang="ts">
/**
 * M6 代码仓库（FR-GIT-01~06 · 三期）：
 *
 * 只读展示本地 git 仓库状态：自动发现、置顶/隐藏、分支/未提交/领先落后/最近提交。
 * - 不提供 commit / push / pull / 切分支（FR-GIT-05）：写操作走「在此目录打开终端」；
 * - 状态由后端后台线程定期刷新（FR-GIT-03，每 30 分钟），本页也提供手动刷新；
 * - 仓库根目录在「设置」页配置（1~3 个，`paths.code_roots`）。
 */
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { eventsSocket, reposApi, type GitRepo } from '@/api'
import { ApiError } from '@/api/http'
import { useUiStore } from '@/stores/ui'
import Icon from '@/components/Icon.vue'

const ui = useUiStore()
const router = useRouter()

const repos = ref<GitRepo[]>([])
const hiddenRepos = ref<GitRepo[]>([])
const loading = ref(true)
const refreshing = ref(false)
const syncing = ref(false)
const showHidden = ref(true)
const loadError = ref('')
const roots = ref<string[]>([])

/* ---------------- 派生 ---------------- */

const visible = computed(() => repos.value)
const hiddenCount = computed(() => hiddenRepos.value.length)

const dirtyTotal = computed(() => repos.value.reduce((s, r) => s + (r.dirty ?? 0), 0))
const pinCount = computed(() => repos.value.filter((r) => r.display === 'pin').length)

/* ---------------- 数据加载 ---------------- */

async function load(silent = false) {
  if (!silent) loading.value = true
  loadError.value = ''
  try {
    const [list, hidden] = await Promise.all([
      reposApi.list(false),
      reposApi.list(true).then((all) => all.filter((r) => r.display === 'hidden')),
    ])
    repos.value = list
    hiddenRepos.value = hidden
  } catch (e) {
    loadError.value = (e as Error).message
  } finally {
    if (!silent) loading.value = false
  }
}

async function refresh() {
  if (refreshing.value) return
  refreshing.value = true
  try {
    const r = await reposApi.refresh()
    roots.value = r.roots
    await load(true)
    ui.toast('success', `已刷新，发现 ${r.total} 个仓库`)
  } catch (e) {
    ui.toast('error', `刷新失败：${(e as Error).message}`)
  } finally {
    refreshing.value = false
  }
}

/* 静默同步：重跑一次 git status 再拉列表，不弹 toast、不闪骨架屏。
   为什么需要它：后端的 watchdog 只监听 .git 内部的 HEAD/index/refs，**工作区里的源码改动
   （改 .vue/.css 但没 add/commit）根本不产生事件**，所以 `repo.changed` 不会触发——不主动同步的话，
   卡片会一直停在进页面那一刻的「工作区 0」，用户会以为改动丢了。 */
async function silentSync() {
  if (refreshing.value || syncing.value) return
  syncing.value = true
  try {
    await reposApi.refresh()
    await load(true)
  } catch {
    // 静默失败：保留上一次数据，不打扰用户；手动「刷新」仍会 toast 报错
  } finally {
    syncing.value = false
  }
}

/* ---------------- 操作 ---------------- */

async function setDisplay(repo: GitRepo, display: GitRepo['display']) {
  try {
    await reposApi.setDisplay(repo.path, display)
    await load()
  } catch (e) {
    ui.toast('error', `操作失败：${(e as Error).message}`)
  }
}

/* ---------------- 移除（删除） ---------------- */

// 待确认的仓库路径：点垃圾桶先进确认态，再点「移除」才真调接口——
// 移除是不可逆的（没有复原入口），别让手滑一次就没了
const pendingRemove = ref('')
const removing = ref('')

function askRemove(repo: GitRepo) {
  pendingRemove.value = pendingRemove.value === repo.path ? '' : repo.path
}

async function removeRepo(repo: GitRepo) {
  if (removing.value) return
  removing.value = repo.path
  try {
    await reposApi.remove(repo.path)
    pendingRemove.value = ''
    await load()
    ui.toast(
      'success',
      `已从列表移除：${repo.name}（磁盘文件未动，之后的扫描也不会再把它加回来）`,
    )
  } catch (e) {
    // 老后端没有 DELETE /api/repos 路由时会回 405：别让用户以为按钮坏了
    const stale = e instanceof ApiError && e.status === 405
    ui.toast(
      'error',
      stale ? '后端还是旧版本：关掉窗口重开 start-kb.vbs 后再删' : `移除失败：${(e as Error).message}`,
      7000,
    )
  } finally {
    removing.value = ''
  }
}

function openTerminal(repo: GitRepo) {
  // FR-TERM-06 / FR-GIT：在仓库目录打开终端（终端页读 ?cwd= 新建标签）
  router.push({ path: '/terminal', query: { cwd: repo.path } })
}

function openSettings() {
  router.push('/settings')
}

/* ---------------- 展示辅助 ---------------- */

function shortPath(p: string): string {
  return p.replace(/[\\/]+$/, '')
}

function fmtRemoteUrl(url?: string | null): string {
  if (!url) return ''
  // 去掉 git 用户名前缀（如 https://user@github.com/... 或 git@github.com:owner/repo.git）
  let u = url.trim()
  u = u.replace(/^git@([^:]+):/, 'https://$1/')
  u = u.replace(/^https?:\/\/[^@/]+@/, (m) => m.replace(/[^@/]+@/, ''))
  // 去掉末尾 .git
  u = u.replace(/\.git$/, '')
  return u
}

function commitCountText(r: GitRepo): string {
  if (r.commit_count == null) return '—'
  return `${r.commit_count} 次`
}

function fmtCommitTime(s?: string | null): string {
  if (!s) return '—'
  const d = new Date(s)
  if (Number.isNaN(d.getTime())) return s
  const now = Date.now()
  const diff = now - d.getTime()
  const m = 60 * 1000
  const h = 60 * m
  const day = 24 * h
  if (diff < m) return '刚刚'
  if (diff < h) return `${Math.floor(diff / m)} 分钟前`
  if (diff < day) return `${Math.floor(diff / h)} 小时前`
  if (diff < 30 * day) return `${Math.floor(diff / day)} 天前`
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
}

function fmtRefreshTime(s?: string | null): string {
  if (!s) return '尚未刷新'
  const d = new Date(s)
  if (Number.isNaN(d.getTime())) return s
  const p = (n: number) => String(n).padStart(2, '0')
  return `${p(d.getHours())}:${p(d.getMinutes())}`
}

function repoStateText(r: GitRepo): string {
  if (!r.exists) return '目录缺失'
  if (r.error) return '读取失败'
  if (r.dirty) return `${r.dirty} 处未提交`
  return '干净'
}

function repoStateKind(r: GitRepo): 'ok' | 'warn' | 'err' | 'missing' {
  if (!r.exists) return 'missing'
  if (r.error) return 'err'
  if (r.dirty) return 'warn'
  return 'ok'
}

/* ---- 四段提交流程的计数（用户 2026-12-07 指定口径）----
 * 工作区 = 未暂存修改 + 未跟踪新文件（新文件也要 add 才算进暂存区）
 * 暂存区 = 已 git add 待提交
 * 提交   = 已 commit 但还没 push 的（= 领先远端的提交数）
 * 上传   = 已推到 GitHub 的提交数 = 本地提交总数 − 待推送数
 * 无法读到字段时（旧库未刷新 / 读取失败）统一回 0，避免出现 NaN。
 */
function workCount(r: GitRepo): number {
  return (r.unstaged ?? 0) + (r.untracked ?? 0)
}
function workTip(r: GitRepo): string {
  const mod = r.unstaged ?? 0
  const unt = r.untracked ?? 0
  return `未暂存修改 ${mod} 处 · 未跟踪新文件 ${unt} 个（都要 git add 才会进暂存区）`
}
function stagedCount(r: GitRepo): number {
  return r.staged ?? 0
}
function pushedCount(r: GitRepo): number {
  return Math.max(0, (r.commit_count ?? 0) - (r.ahead ?? 0))
}
function pushedTip(r: GitRepo): string {
  const behind = r.behind ?? 0
  const base = `已推送到远端的提交 ${pushedCount(r)} 笔`
  return behind > 0 ? `${base} · 远端还有 ${behind} 笔待拉取` : base
}

/* 轮询：只覆盖「工作区未提交改动」这个 watchdog 看不见的场景（见 silentSync 注释）。
   标签页隐藏时跳过，回到前台立即补一次，避免后台空跑 git status。 */
const SYNC_INTERVAL_MS = 60_000
let syncTimer: ReturnType<typeof setInterval> | null = null

function onVisibilityChange() {
  if (document.visibilityState === 'visible') void silentSync()
}

onMounted(() => {
  // 先等第一次渲染有数据（骨架屏），再静默同步——否则首屏会多等一次 git status
  void load().then(() => silentSync())
  // .git 内部变更（add/commit/push）→ 后端 watchdog 广播 repo.changed → 立即重拉
  offRepoChanged = eventsSocket.on('repo.changed', () => {
    void load(true)
  })
  syncTimer = setInterval(() => {
    if (document.visibilityState === 'visible') void silentSync()
  }, SYNC_INTERVAL_MS)
  document.addEventListener('visibilitychange', onVisibilityChange)
})

let offRepoChanged: (() => void) | null = null
onBeforeUnmount(() => {
  offRepoChanged?.()
  if (syncTimer !== null) {
    clearInterval(syncTimer)
    syncTimer = null
  }
  document.removeEventListener('visibilitychange', onVisibilityChange)
})
</script>

<template>
  <div class="page page-repos">
    <!-- ==================== 页头 ==================== -->
    <section class="card rp-hero">
      <header class="rp-hero-head">
        <div class="rp-hero-title">
          <span class="rp-hero-ic"><Icon name="git" :size="17" /></span>
          <div class="rp-hero-text">
            <h1>项目开发</h1>
            <p>只读展示本地 Git 仓库状态 · 写操作走终端</p>
          </div>
        </div>
        <div class="rp-hero-meta">
          <span class="rp-meta"><b>{{ repos.length }}</b> 个仓库</span>
          <span class="sep-dot" />
          <span class="rp-meta" :class="{ warn: dirtyTotal > 0 }">
            <b>{{ dirtyTotal }}</b> 处未提交
          </span>
          <button class="btn ghost sm" :disabled="refreshing" @click="refresh">
            <Icon name="refresh" :size="13" :class="{ spin: refreshing }" />
            <span>{{ refreshing ? '刷新中…' : '刷新' }}</span>
          </button>
        </div>
      </header>
    </section>

    <!-- 配置未就绪 -->
    <section v-if="loadError" class="card rp-empty">
      <div class="empty-block">
        <span class="empty-ic"><Icon name="alert" :size="24" /></span>
        <p>项目开发暂时不可用</p>
        <span class="empty-sub">{{ loadError }}</span>
        <div class="rp-empty-actions">
          <button class="btn ghost sm" @click="load()">重试</button>
          <button class="btn ghost sm" @click="openSettings">去设置项目开发索引位置</button>
        </div>
      </div>
    </section>

    <!-- 加载中 -->
    <section v-else-if="loading" class="card rp-empty">
      <div class="empty-block">
        <span class="empty-ic"><Icon name="refresh" :size="22" class="spin" /></span>
        <p>加载中…</p>
      </div>
    </section>

    <!-- 无仓库（真一个都没发现；若还有隐藏仓库则仍进列表区，保证能恢复） -->
    <section v-else-if="!repos.length && !hiddenCount" class="card rp-empty">
      <div class="empty-block">
        <span class="empty-ic"><Icon name="git" :size="24" /></span>
        <p>还没有发现项目</p>
        <span class="empty-sub">
          在「设置 → 项目开发索引位置」里添加 1~3 个目录，这里会自动发现其中的 Git 仓库
        </span>
        <div class="rp-empty-actions">
          <button class="btn ghost sm" :disabled="refreshing" @click="refresh">
            <Icon name="refresh" :size="13" />重新扫描
          </button>
          <button class="btn primary sm" @click="openSettings">
            <Icon name="settings" :size="13" />去设置根目录
          </button>
        </div>
      </div>
    </section>

    <!-- ==================== 仓库列表 ==================== -->
    <template v-else>
      <div class="rp-list">
        <article
          v-for="r in visible"
          :key="r.path"
          class="card rp-card"
          :class="[`st-${repoStateKind(r)}`, { pinned: r.display === 'pin', missing: !r.exists }]"
        >
          <header class="rp-card-head">
            <div class="rp-card-title">
              <span v-if="r.display === 'pin'" class="rp-pin-ic" title="已置顶">
                <Icon name="zap" :size="11" />
              </span>
              <Icon name="folder" :size="15" class="rp-folder-ic" />
              <span class="rp-name">{{ r.name }}</span>
              <span class="rp-branch">
                <Icon name="git" :size="11" />
                <code>{{ r.branch || '—' }}</code>
              </span>
            </div>

            <div class="rp-head-right">
              <div class="rp-state" :class="repoStateKind(r)">
                <span class="rp-state-dot" />
                <span>{{ repoStateText(r) }}</span>
              </div>
              <div class="rp-actions">
                <button class="btn ghost sm" title="在此目录打开终端" @click="openTerminal(r)">
                  <Icon name="terminal" :size="13" />
                  <span>打开终端</span>
                </button>
                <button
                  v-if="r.display !== 'pin'"
                  class="btn ghost sm"
                  title="置顶常用仓库"
                  @click="setDisplay(r, 'pin')"
                >
                  <Icon name="zap" :size="13" /><span>置顶</span>
                </button>
                <button
                  v-else
                  class="btn ghost sm"
                  title="取消置顶"
                  @click="setDisplay(r, 'normal')"
                >
                  <Icon name="minusCircle" :size="13" /><span>取消置顶</span>
                </button>
                <button
                  class="rp-hide"
                  title="隐藏该仓库（不影响磁盘文件）"
                  @click="setDisplay(r, 'hidden')"
                >
                  <Icon name="eyeOff" :size="13" />
                </button>
              </div>
            </div>
          </header>

          <div class="rp-path" :title="r.path">
            <code>{{ shortPath(r.path) }}</code>
          </div>

          <!-- 远端仓库地址（无远端则显示本地仓库提示） -->
          <div v-if="r.remote_url" class="rp-remote">
            <Icon name="external" :size="12" />
            <a
              class="rp-remote-link"
              :href="fmtRemoteUrl(r.remote_url)"
              :title="r.remote_url"
              target="_blank"
              rel="noopener noreferrer"
              @click.stop
            >{{ fmtRemoteUrl(r.remote_url) }}</a>
          </div>

          <!-- 状态摘要（FR-GIT-04）：工作区 → 暂存区 → 提交 → 上传，四段流水 -->
          <div class="rp-metrics">
            <div class="rp-metric" :class="{ warn: workCount(r) > 0 }" :title="workTip(r)">
              <span class="rp-metric-label">工作区</span>
              <b>{{ workCount(r) }}</b>
            </div>
            <div class="rp-metric" :class="{ ahead: stagedCount(r) > 0 }" :title="`已 git add、等待 commit 的改动 ${stagedCount(r)} 处`">
              <span class="rp-metric-label">暂存区</span>
              <b>{{ stagedCount(r) }}</b>
            </div>
            <div class="rp-metric" :class="{ ahead: (r.ahead ?? 0) > 0 }" :title="`已 commit、还没 push 的提交 ${r.ahead ?? 0} 笔`">
              <span class="rp-metric-label">提交</span>
              <b>{{ r.ahead ?? 0 }}</b>
            </div>
            <div class="rp-metric" :class="{ behind: (r.behind ?? 0) > 0 }" :title="pushedTip(r)">
              <span class="rp-metric-label">上传GitHub</span>
              <b>{{ pushedCount(r) }}</b>
            </div>
            <div class="rp-metric" title="当前分支的提交总数">
              <span class="rp-metric-label">提交次数</span>
              <b>{{ r.commit_count ?? '—' }}</b>
            </div>
            <div class="rp-metric rp-last">
              <span class="rp-metric-label">最近提交</span>
              <span class="rp-commit">
                <code v-if="r.last_commit">{{ r.last_commit }}</code>
                <span v-else class="rp-none">无</span>
                <em v-if="r.last_commit_at">{{ fmtCommitTime(r.last_commit_at) }}</em>
              </span>
            </div>
          </div>

          <footer class="rp-card-foot">
            <span class="rp-refresh" :title="r.refreshed_at || ''">
              刷新于 {{ fmtRefreshTime(r.refreshed_at) }}
            </span>
          </footer>
        </article>
      </div>

      <!-- 全部隐藏时的引导提示 -->
      <p v-if="!repos.length && hiddenCount" class="rp-all-hidden-tip">
        <Icon name="eyeOff" :size="13" />
        所有仓库都已隐藏，下面是隐藏的仓库，可点「恢复显示」重新放回列表。
      </p>

      <!-- 隐藏的仓库 -->
      <section v-if="hiddenCount" class="card rp-hidden">
        <button class="rp-hidden-toggle" @click="showHidden = !showHidden">
          <Icon :name="showHidden ? 'chevronDown' : 'chevronRight'" :size="13" />
          <span>已隐藏的仓库（{{ hiddenCount }}）</span>
        </button>

        <div v-if="showHidden" class="rp-hidden-rows">
          <div
            v-for="r in hiddenRepos"
            :key="r.path"
            class="rp-hidden-row"
            :class="{ 'asking': pendingRemove === r.path }"
          >
            <Icon :name="pendingRemove === r.path ? 'trash' : 'folder'" :size="13" class="rp-folder-ic" />
            <span class="rp-name">{{ r.name }}</span>
            <template v-if="pendingRemove === r.path">
              <span class="rp-remove-ask">从列表移除？磁盘文件不动，之后扫描也不会再加回来</span>
              <button class="rp-mini" type="button" :disabled="!!removing" @click="pendingRemove = ''">
                取消
              </button>
              <button
                class="rp-mini danger"
                type="button"
                :disabled="!!removing"
                @click="removeRepo(r)"
              >
                {{ removing === r.path ? '移除中…' : '移除' }}
              </button>
            </template>
            <template v-else>
              <code class="rp-hidden-path" :title="r.path">{{ r.path }}</code>
              <button
                class="rp-hide rp-restore"
                title="恢复显示"
                @click="setDisplay(r, 'normal')"
              >
                <Icon name="eye" :size="13" />
              </button>
              <button class="rp-hide rp-remove" title="从列表移除（不删磁盘文件）" @click="askRemove(r)">
                <Icon name="trash" :size="13" />
              </button>
            </template>
          </div>
        </div>
      </section>
    </template>
  </div>
</template>

<style scoped>
.page-repos {
  display: flex;
  flex-direction: column;
  gap: 11px;
  container-type: inline-size;
  container-name: repospage;
}

/* ---------------- 页头 ---------------- */
.rp-hero { padding: 15px 18px 13px; }
.rp-hero-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px 18px;
  flex-wrap: wrap;
}
.rp-hero-title { display: flex; align-items: center; gap: 9px; min-width: 0; }
.rp-hero-ic {
  width: 30px;
  height: 30px;
  border-radius: 9px;
  background: var(--violet-soft);
  color: var(--violet);
  display: grid;
  place-items: center;
  flex: none;
}
.rp-hero-text { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.rp-hero-text h1 { margin: 0; font-size: 15px; font-weight: 650; letter-spacing: -0.1px; }
.rp-hero-text p { margin: 0; font-size: 10.5px; color: var(--ink-3); line-height: 1.45; }
.rp-hero-meta { display: flex; align-items: center; gap: 9px; flex-wrap: wrap; }
.rp-meta { font-size: 10.5px; color: var(--ink-3); white-space: nowrap; }
.rp-meta b {
  font-size: 13px;
  font-weight: 650;
  color: var(--ink);
  font-variant-numeric: tabular-nums;
  margin-right: 2px;
}
.rp-meta.warn b { color: var(--amber-ink); }

/* ---------------- 空状态 ---------------- */
.rp-empty { padding: 8px; }
.rp-empty-actions { display: flex; gap: 6px; margin-top: 8px; }

/* ---------------- 列表 ---------------- */
.rp-list { display: flex; flex-direction: column; gap: 10px; }

.rp-card { padding: 14px 16px 10px; transition: border-color 0.14s, box-shadow 0.14s; }
.rp-card.pinned { border-color: rgba(98, 80, 214, 0.34); }
.rp-card.missing { opacity: 0.62; }

.rp-card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px 14px;
  flex-wrap: wrap;
}
.rp-card-title { display: flex; align-items: center; gap: 7px; min-width: 0; }
/* 头部右侧：状态文字 + 操作按钮组（打开终端/置顶/隐藏） */
.rp-head-right {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-left: auto;
  flex-wrap: wrap;
}
.rp-pin-ic {
  width: 18px;
  height: 18px;
  border-radius: 5px;
  background: var(--violet-soft);
  color: var(--violet);
  display: grid;
  place-items: center;
  flex: none;
}
.rp-folder-ic { color: var(--muted-2); flex: none; }
.rp-name {
  font-size: 14px;
  font-weight: 650;
  letter-spacing: -0.1px;
  color: var(--ink);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.rp-branch {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 11px;
  color: var(--ink-2);
  background: var(--surface);
  border-radius: 6px;
  padding: 2px 7px;
  white-space: nowrap;
  flex: none;
}
.rp-branch svg { color: var(--muted); }
.rp-branch code { font-family: var(--mono); font-size: 11px; }

.rp-state {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 11px;
  font-weight: 500;
  white-space: nowrap;
}
.rp-state-dot { width: 7px; height: 7px; border-radius: 50%; flex: none; }
.rp-state.ok { color: var(--green-ink); }
.rp-state.ok .rp-state-dot { background: var(--green); }
.rp-state.warn { color: var(--amber-ink); }
.rp-state.warn .rp-state-dot { background: var(--amber); }
.rp-state.err { color: var(--red); }
.rp-state.err .rp-state-dot { background: var(--red); }
.rp-state.missing { color: var(--muted); }
.rp-state.missing .rp-state-dot { background: var(--muted); }

.rp-path { margin-top: 7px; }
.rp-path code {
  font-family: var(--mono);
  font-size: 11px;
  color: var(--muted);
  display: block;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* 远端仓库地址 */
.rp-remote {
  display: flex;
  align-items: center;
  gap: 5px;
  margin-top: 5px;
  min-width: 0;
}
.rp-remote svg { color: var(--muted-2); flex: none; }
.rp-remote-link {
  font-family: var(--mono);
  font-size: 11px;
  color: var(--blue-ink);
  text-decoration: none;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.rp-remote-link:hover { text-decoration: underline; }

/* 状态摘要 */
.rp-metrics {
  display: flex;
  gap: 6px;
  margin-top: 11px;
  padding-top: 10px;
  border-top: 1px solid var(--line-soft);
}
.rp-metric {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
  padding: 6px 8px;
  border-radius: 8px;
  background: var(--hover);
}
/* 六格挤在一行：「上传GitHub」比其它标签长，标签单行省略，数字本身不换行 */
.rp-metric-label {
  font-size: 9.5px;
  color: var(--muted);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.rp-metric b {
  font-size: 15px;
  font-weight: 650;
  font-variant-numeric: tabular-nums;
  color: var(--ink-2);
}
.rp-metric.warn b { color: var(--amber-ink); }
.rp-metric.ahead b { color: var(--blue-ink); }
.rp-metric.behind b { color: var(--red); }
.rp-metric.rp-last { flex: 2.2; }
.rp-commit {
  display: flex;
  align-items: baseline;
  gap: 6px;
  min-width: 0;
}
.rp-commit code { font-family: var(--mono); font-size: 12px; color: var(--ink-2); }
.rp-commit em { font-style: normal; font-size: 10px; color: var(--muted); white-space: nowrap; }
.rp-none { font-size: 11px; color: var(--muted); }

/* 卡片脚 */
.rp-card-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-top: 10px;
  padding-top: 8px;
  border-top: 1px solid var(--hairline-soft);
  flex-wrap: wrap;
}
.rp-refresh { font-size: 10px; color: var(--muted); }
.rp-actions { display: flex; align-items: center; gap: 5px; }
/* 仓库卡片操作按钮：把全局 .btn.ghost 的纯白底改成半透明玻璃，与毛玻璃卡片协调、不刺眼 */
.rp-actions .btn.ghost,
.rp-hero-meta .btn.ghost {
  background: var(--glass-2);
  border-color: var(--hairline);
  color: var(--ink-2);
}
.rp-actions .btn.ghost:hover,
.rp-hero-meta .btn.ghost:hover {
  background: var(--glass-4);
  border-color: var(--line-strong);
  color: var(--ink);
}
.rp-hide {
  width: 29px;
  height: 29px;
  border: 1px solid var(--hairline);
  border-radius: 8px;
  background: var(--glass-2);
  color: var(--ink-2);
  display: inline-grid;
  place-items: center;
  cursor: pointer;
  transition: color 0.12s, background 0.12s, border-color 0.12s;
}
.rp-hide:hover { color: var(--ink); background: var(--glass-4); border-color: var(--line-strong); }

/* ---------------- 隐藏仓库 ---------------- */
.rp-hidden { overflow: hidden; }
.rp-all-hidden-tip {
  display: flex;
  align-items: center;
  gap: 6px;
  margin: 0;
  padding: 9px 13px;
  border-radius: 8px;
  background: var(--amber-soft);
  border: 1px solid var(--amber-line);
  font-size: 11.5px;
  color: var(--amber-ink);
  line-height: 1.5;
}
.rp-all-hidden-tip svg { flex: none; }
.rp-hidden-toggle {
  width: 100%;
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 11px 16px;
  border: 0;
  background: transparent;
  font-size: 12px;
  color: var(--muted);
  cursor: pointer;
}
.rp-hidden-toggle:hover { color: var(--ink-2); background: var(--hover); }
.rp-hidden-rows { border-top: 1px solid var(--line-soft); }
.rp-hidden-row {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 16px;
  border-bottom: 1px solid var(--hairline-soft);
}
.rp-hidden-row:last-child { border-bottom: 0; }
.rp-hidden-path {
  flex: 1;
  min-width: 0;
  font-family: var(--mono);
  font-size: 10.5px;
  color: var(--muted);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.rp-hidden-row .rp-name { font-size: 12.5px; font-weight: 600; }
/* 移除确认态：整行淡红底，一眼能看出「这一行正等着你决定」 */
.rp-hidden-row.asking { background: var(--red-soft); }
.rp-remove:hover { color: var(--red); background: var(--red-soft); border-color: var(--red-line); }
/* 提示文字用正文色：深色下 --red 压在 16% 红底上只有 3:1 出头，小字读不清；
   危险感由整行红底 + 红色按钮 + 红色垃圾桶图标承担 */
.rp-hidden-row.asking .rp-folder-ic { color: var(--red); }
.rp-remove-ask {
  flex: 1;
  min-width: 0;
  font-size: 11.5px;
  color: var(--ink-2);
  line-height: 1.45;
}
.rp-mini {
  flex: none;
  height: 26px;
  padding: 0 9px;
  border: 1px solid var(--line);
  border-radius: 7px;
  background: var(--glass-2);
  color: var(--ink-2);
  font-size: 11.5px;
  cursor: pointer;
  transition: color 0.12s, background 0.12s, border-color 0.12s;
}
.rp-mini:hover { color: var(--ink); background: var(--glass-4); border-color: var(--line-strong); }
.rp-mini:disabled { opacity: 0.55; cursor: not-allowed; }
.rp-mini.danger { background: var(--red); border-color: var(--red); color: #fff; }
.rp-mini.danger:hover { background: var(--red); filter: brightness(0.94); color: #fff; }

/* 隐藏列表里的「恢复显示」眼睛图标：与卡片上的隐藏按钮同款，仅颜色语义不同（恢复=绿色系） */
.rp-restore {
  flex: none;
  margin-left: auto;
  color: var(--green-ink);
  border: 1px solid rgba(98, 176, 118, 0.28);
  background: var(--green-soft);
}
.rp-restore:hover {
  color: #fff;
  background: var(--green);
  border-color: var(--green);
}

.spin { animation: rp-spin 1s linear infinite; }
@keyframes rp-spin {
  to { transform: rotate(360deg); }
}

/* ---------------- 窄容器 ---------------- */
@container repospage (max-width: 560px) {
  .rp-metrics { flex-wrap: wrap; }
  .rp-metric { flex: 1 1 40%; }
  .rp-metric.rp-last { flex: 1 1 100%; }
}
</style>
