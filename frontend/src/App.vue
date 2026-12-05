<script setup lang="ts">
/**
 * 应用外壳（对齐 prototype/index.html）：
 * 左侧个人信息卡 + 导航 + Vault 卡 → 顶栏（页面标题 / 终端 / 新建笔记）
 * → 主区（路由视图）+ 右侧 C1 RAG 常驻面板（Q-02：所有页面常驻）。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { eventsSocket } from '@/api/ws'
import { wallpaperApi, weeklyApi } from '@/api'
import { useConfigStore } from '@/stores/config'
import { useDraftsStore } from '@/stores/drafts'
import { useRagStore, type ScopeMode } from '@/stores/rag'
import { useShortcutsStore } from '@/stores/shortcuts'
import { useThemeStore } from '@/stores/theme'
import { useUiStore } from '@/stores/ui'
import { matchesCombo } from '@/utils/shortcuts'
import Icon from '@/components/Icon.vue'
import DraftsPanel from '@/components/DraftsPanel.vue'
import RagPanel from '@/rag/RagPanel.vue'
import ShortcutSettings from '@/components/ShortcutSettings.vue'
import { USER_NAME } from '@/utils/profile'

const route = useRoute()
const router = useRouter()
const configStore = useConfigStore()
const rag = useRagStore()
const drafts = useDraftsStore()
const shortcuts = useShortcutsStore()
const theme = useThemeStore()
const ui = useUiStore()
const shortcutOpen = ref(false)

const NAV_MAIN = [
  { to: '/', label: '首页', icon: 'home', name: 'home' },
  { to: '/notes', label: '售后笔记', icon: 'notes', name: 'notes' },
  { to: '/memos', label: '个人笔记', icon: 'memo', name: 'memos' },
  { to: '/kb', label: '知识库', icon: 'book', name: 'kb' },
  { to: '/terminal', label: '终端', icon: 'terminal', name: 'terminal' },
  { to: '/repos', label: '项目开发', icon: 'git', name: 'repos' },
  { to: '/settings', label: '设置', icon: 'settings', name: 'settings' },
]
const NAV_UTIL = [
  { to: '/cleanup', label: '存量整理', icon: 'scissors', name: 'cleanup' },
  { to: '/pdf', label: 'PDF 手册', icon: 'file', name: 'pdf' },
]
const PAGE_NAMES: Record<string, string> = {
  home: '首页台面',
  notes: '售后笔记',
  memos: '个人笔记',
  kb: '知识库',
  pdf: 'PDF 手册',
  terminal: '终端',
  repos: '项目开发',
  cleanup: '存量整理',
  settings: '系统设置',
}

const pageName = computed(() => PAGE_NAMES[String(route.name)] ?? '首页台面')
const configOk = computed(() => !!configStore.status?.config_complete)

/**
 * 背景壁纸：设置页选中哪张就贴哪张（config.ui.wallpaper），空值回落 main.css 里的 /bg.jpg。
 * 只改 background-image 一件事——位置（center top）与 cover 仍归 CSS 管，
 * 换图不会把「从上往下显示」的构图又改回居中对齐。
 */
const wallpaperStyle = computed(() => {
  const name = String(configStore.config?.ui?.wallpaper || '')
  const style: Record<string, string> = {}
  if (name) style.backgroundImage = `url("${wallpaperApi.url(name)}")`
  return style
})
// 首页/终端铺满到窗口底（与知识助手面板底边齐平），主区不保留底部内边距。
// 终端页必须铺满：.main 默认的 padding+overflow:auto 会压缩终端可视高度并叠加外层
// 滚动条，导致 xterm fit 出的 rows 偏小、提示符贴底、滚动条行为异常（与 xterm 内层
// 滚动条冲突）。终端铺满后 .term-page 精确填满可视高度，fit 才能算准。
const isHome = computed(() => route.name === 'home' || route.name === 'terminal')

/**
 * 右侧 dock 只有一个槽位：知识助手与草稿箱互斥，开一个必须收另一个。
 * （互斥同时用 watch 兜底：全局提问 / 快捷键等任何来源打开知识助手，草稿箱都会让位。）
 */
function openDock(which: 'rag' | 'drafts') {
  if (which === 'rag') {
    drafts.panelOpen = false
    rag.panelOpen = true
  } else {
    rag.panelOpen = false
    drafts.panelOpen = true
  }
}
/**
 * 本周整理（侧栏工具项）：扫本周一到周日的日期小节 → 写 txt 进草稿箱 →
 * 直接把草稿箱面板切到这份文件上。没有记录也会生成，落一行「无记录」方便对照。
 */
const weeklyBusy = ref(false)

async function runWeeklyDigest() {
  if (weeklyBusy.value) return
  weeklyBusy.value = true
  try {
    const r = await weeklyApi.digest()
    await drafts.openDocument(r.path)
    ui.toast(
      'success',
      r.count
        ? `本周整理已生成：${r.count} 条记录 · ${r.customers.length} 位客户`
        : '本周还没有日期小节记录，已生成空白整理稿',
    )
  } catch (e) {
    ui.toast('error', (e as Error).message || '本周整理生成失败')
  } finally {
    weeklyBusy.value = false
  }
}

watch(
  () => rag.panelOpen,
  (open) => {
    if (open) drafts.panelOpen = false
  },
)
watch(
  () => drafts.panelOpen,
  (open) => {
    if (open) rag.panelOpen = false
  },
)

/**
 * 知识助手的检索范围：默认 Ctrl+K 依次循环 当前笔记 → 当前项目 → 全部。
 * 与面板上那三个分段按钮是同一份状态（rag.scopeMode），只是给了一个不用摸鼠标的入口。
 */
const SCOPE_CYCLE: readonly ScopeMode[] = ['current', 'project', 'all']

function cycleScope() {
  // scopeMode 若是列表外的档（brand），indexOf 为 -1，+1 后正好落回第一档
  const next = SCOPE_CYCLE[(SCOPE_CYCLE.indexOf(rag.scopeMode) + 1) % SCOPE_CYCLE.length]
  rag.scopeMode = next
  // 面板收着的时候切了也看不见，顺手展开
  if (!rag.panelOpen) openDock('rag')
  // 不弹 toast：面板顶部的分段高亮 + 下方范围提示已经是即时反馈，
  // 连按几次只会在左侧堆一列提示，反而挡住内容
}

/**
 * 打开终端（默认 Alt+3）：跳转到 /terminal。
 * 已经在终端页时不动——重推同一个路由没有意义，还可能打断正在跑的输出。
 */
function openTerminal() {
  if (route.name !== 'terminal') void router.push('/terminal')
}

/**
 * 右侧 dock 的键盘操作：
 *   切换（默认 Alt+1）：知识助手 ⇄ 草稿箱；两个都收起时打开知识助手（默认面板）。
 *   收起（默认 Alt+2）：不分当前是哪个，一律收起。
 * 具体键位来自 config.shortcuts，可在「快捷键」弹窗里改。
 */
function toggleDock() {
  openDock(rag.panelOpen ? 'drafts' : 'rag')
}

/** 草稿箱走 closePanel（先 flush 落盘再收起），别直接改 panelOpen——
 *  那会绕过"停笔 0.8s 自动保存"的补写，最后几秒敲的字可能没进文件。 */
function closeDock() {
  if (drafts.panelOpen) void drafts.closePanel()
  rag.panelOpen = false
}

function onShortcutKeydown(e: KeyboardEvent) {
  // 终端里 Alt/裸数字 会被 xterm 当作 ESC 序列送给 shell（bash 的 digit-argument 等），
  // 抢走会打乱用户正在敲的命令，故焦点在终端内时一律让路。
  const el = document.activeElement
  if (el instanceof Element && el.closest('.xterm')) return
  // 快捷键弹窗打开时它自己接管录制（捕获阶段已 stopPropagation），这里不再动作
  if (shortcutOpen.value) return
  const b = shortcuts.bindings
  if (matchesCombo(e, b.cycle_scope)) {
    e.preventDefault()
    cycleScope()
  } else if (matchesCombo(e, b.open_terminal)) {
    e.preventDefault()
    openTerminal()
  } else if (matchesCombo(e, b.toggle_dock)) {
    e.preventDefault()
    toggleDock()
  } else if (matchesCombo(e, b.close_dock)) {
    e.preventDefault()
    closeDock()
  }
}

/**
 * 设置页改了「草稿箱索引位置」：先把当前这张纸存回旧目录，再换成空白纸。
 * 否则面板还指着旧目录，之后每次写盘都会被后端按"路径越出草稿箱目录"拒掉。
 * （首次读到配置只记基线，不搬动纸面——那时面板正在决定显示哪张纸。）
 */
const draftRoot = computed(() => configStore.config?.paths?.draft_roots?.[0] ?? '')
let knownDraftRoot: string | null = null
watch(
  [() => configStore.loaded, draftRoot] as const,
  ([loaded, now]) => {
    if (!loaded) return
    if (knownDraftRoot === null) {
      knownDraftRoot = now
      return
    }
    if (knownDraftRoot !== now) {
      knownDraftRoot = now
      void drafts.relocate()
    }
  },
  { immediate: true },
)

onMounted(() => {
  eventsSocket.connect()
  // 重连后 REST 全量对账（api-rules 第 4 节：推送不作唯一数据来源）
  eventsSocket.onReconnected(() => configStore.load())
  configStore.load()
  // 刷新前停在草稿箱：知识助手默认展开的状态要让位（否则两个都算"打开"）
  if (drafts.panelOpen) rag.panelOpen = false
  // 用捕获阶段：抢在任何组件/输入框的 keydown 之前判定。
  // （快捷键弹窗的录制监听同样在捕获阶段，但它靠 shortcutOpen 判断让路，不会互相打架）
  window.addEventListener('keydown', onShortcutKeydown, true)
})

onBeforeUnmount(() => window.removeEventListener('keydown', onShortcutKeydown, true))

/**
 * 上下文随页面走：离开笔记页即清空（否则"当前笔记/客户"范围会静默沿用上一篇笔记，
 * 表现为"切了范围却查不到/查到的不是眼前的东西"）。
 */
watch(
  () => route.path,
  (p) => {
    if (
      !p.startsWith('/notes') &&
      (rag.context.notePath || rag.context.noteTitle || rag.context.customer || rag.context.project)
    ) {
      rag.clearContext()
    }
  },
)
</script>

<template>
  <div class="app">
    <!-- 背景壁纸：底层图片虚化，上层蒙层压住亮度以保证浅色主题可读性（样式见 main.css） -->
    <div class="app-bg" aria-hidden="true" :style="wallpaperStyle" />
    <div class="app-scrim" aria-hidden="true" />

    <!-- 左侧：个人信息 / 导航 / Vault 状态 -->
    <aside class="sidebar">
      <div class="profile-card">
        <div class="profile-head">
          <span class="profile-title">个人信息</span>
          <span class="profile-status" :class="{ warn: !configOk }">
            <span class="dot" :class="configOk ? 'ok' : 'warn'" />{{ configOk ? '本机' : '待配置' }}
          </span>
        </div>
        <div class="profile-body">
          <div class="profile-avatar">
            <span class="avatar-fallback">售</span>
            <img
              src="/avatar.jpg"
              alt="个人头像"
              @error="(e) => ((e.target as HTMLImageElement).style.display = 'none')"
            />
          </div>
          <div class="profile-detail">
            <div class="profile-name-line">
              <strong>{{ USER_NAME }}</strong>
              <span>售后工作台 · 本地</span>
            </div>
          </div>
        </div>
      </div>

      <nav class="nav">
        <router-link v-for="item in NAV_MAIN" :key="item.name" class="nav-item" :to="item.to">
          <span class="nav-ic"><Icon :name="item.icon" :size="17" /></span>
          <span class="nav-label">{{ item.label }}</span>
        </router-link>
        <div class="nav-sep" />
        <router-link
          v-for="item in NAV_UTIL"
          :key="item.name"
          class="nav-item nav-util"
          :to="item.to"
        >
          <span class="nav-ic"><Icon :name="item.icon" :size="16" /></span>
          <span class="nav-label">{{ item.label }}</span>
        </router-link>
        <!-- 本周整理：不是页面，点一下直接生成 txt 并展开草稿箱 -->
        <button
          class="nav-item nav-util nav-action"
          :class="{ 'nav-busy': weeklyBusy }"
          :disabled="weeklyBusy"
          title="检索本周售后笔记，生成 txt 整理稿并在草稿箱打开"
          @click="runWeeklyDigest"
        >
          <span class="nav-ic"><Icon name="sparkle" :size="16" /></span>
          <span class="nav-label">{{ weeklyBusy ? '整理中…' : '本周整理' }}</span>
        </button>
      </nav>

      <div class="sidebar-foot">
        <div class="side-links">
          <button
            class="side-link side-theme"
            :title="theme.mode === 'dark' ? '切回浅色主题' : '切换到深色主题'"
            @click="theme.toggle()"
          >
            <Icon :name="theme.mode === 'dark' ? 'sun' : 'moon'" :size="13" />
            <span>{{ theme.mode === 'dark' ? '浅色' : '深色' }}</span>
          </button>
          <button class="side-link" @click="shortcutOpen = true">快捷键</button>
        </div>
      </div>
    </aside>

    <!-- 右侧：顶栏 + 主区 + RAG 常驻面板 -->
    <div class="shell">
      <header class="topbar">
        <div class="topbar-title">
          <span class="crumb">售后工作台</span>
          <span class="page-name">{{ pageName }}</span>
        </div>

        <div class="topbar-actions">
        </div>
      </header>

      <div class="workspace">
        <!-- 首页铺满到窗口底（与知识助手面板底边齐平），故首页不保留主区底部内边距 -->
        <main class="main" :class="{ 'main-flush': isHome }">
          <router-view />
        </main>
        <aside class="rag-dock" :class="{ collapsed: !rag.panelOpen && !drafts.panelOpen }">
          <RagPanel v-if="rag.panelOpen" />
          <DraftsPanel v-else-if="drafts.panelOpen" />
          <div v-else class="dock-rail">
            <button
              class="rag-rail"
              :title="`展开知识助手（${shortcuts.bindings.toggle_dock || '未绑定'} 切换草稿箱）`"
              @click="openDock('rag')"
            >
              <Icon name="sparkle" :size="17" />
              <span class="rail-label">知识助手</span>
            </button>
            <button
              class="rag-rail"
              :title="`展开草稿箱（${shortcuts.bindings.toggle_dock || '未绑定'} 切换知识助手）`"
              @click="openDock('drafts')"
            >
              <Icon name="memo" :size="17" />
              <span class="rail-label">草稿箱</span>
            </button>
          </div>
        </aside>
      </div>
    </div>

    <!-- 快捷键设置（左下角「快捷键」入口） -->
    <ShortcutSettings :open="shortcutOpen" @close="shortcutOpen = false" />

    <!-- 全局轻提示：ui.toast() 的渲染宿主（此前只写状态、无处渲染，导致提示静默丢失） -->
    <div v-if="ui.toasts.length" class="toast-host" aria-live="polite">
      <div v-for="t in ui.toasts" :key="t.id" class="toast" :class="t.kind">
        <span class="toast-dot" />{{ t.message }}
      </div>
    </div>
  </div>
</template>

<style scoped>
.btn-label { font-size: 13px; }
</style>
