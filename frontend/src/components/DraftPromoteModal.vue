<script setup lang="ts">
/**
 * 草稿转存弹窗：把草稿箱当前这张纸存成个人笔记（note_type=memo），成功后删原草稿。
 *
 * 为什么要弹窗而不是一键直存：个人笔记散落在多个目录（设置页「个人笔记索引位置」），
 * 同一篇草稿可能该进「会议」也可能该进「售后」，所以目录必须每次确认；标题预填草稿的
 * 一级标题（去掉文件名里的日期尾巴），用户可改。
 * 同名冲突不自动加序号——后端返回 409，这里就地提示改名。
 */
import { computed, ref, watch } from 'vue'
import { configApi, draftsApi } from '@/api'
import { useUiStore } from '@/stores/ui'
import Icon from '@/components/Icon.vue'

const props = defineProps<{
  open: boolean
  draftPath: string | null
  draftTitle: string
  /** 个人笔记主位置（设置页第 1 个），拿不到时留空由后端兜底 */
  defaultFolder: string
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'done', note: Record<string, any>): void
}>()

const FOLDER_KEY = 'drafts.promote.folder'

const ui = useUiStore()
const title = ref('')
const folder = ref('')
const saving = ref(false)
const error = ref('')
const picking = ref(false)

const canSubmit = computed(() => !!title.value.trim() && !!folder.value.trim() && !saving.value)

watch(
  () => props.open,
  (open) => {
    if (!open) return
    title.value = props.draftTitle
    error.value = ''
    const remembered = typeof localStorage !== 'undefined' ? localStorage.getItem(FOLDER_KEY) : null
    // 上次用过的目录优先；第一次用则填个人笔记主位置
    folder.value = remembered || props.defaultFolder
  },
)

async function pickFolder() {
  if (picking.value) return
  picking.value = true
  try {
    const r = await configApi.pickFolder()
    if (!r.cancelled && r.path) folder.value = r.path
  } catch (e) {
    const err = e as { code?: string; message?: string }
    ui.toast(err.code === 'picker_unavailable' ? 'warn' : 'error', err.message || '无法打开选择框')
  } finally {
    picking.value = false
  }
}

function close() {
  if (saving.value) return
  emit('close')
}

async function submit() {
  const t = title.value.trim()
  const f = folder.value.trim()
  if (!t) {
    error.value = '请填写笔记标题'
    return
  }
  if (!f) {
    error.value = '请填写存放目录'
    return
  }
  if (!props.draftPath) {
    error.value = '草稿还没落盘，请稍候再试'
    return
  }
  saving.value = true
  error.value = ''
  try {
    const r = await draftsApi.promote({ path: props.draftPath, title: t, folder: f })
    if (typeof localStorage !== 'undefined') localStorage.setItem(FOLDER_KEY, f)
    emit('done', r.note)
  } catch (e) {
    const err = e as { code?: string; message?: string; detail?: any }
    if (err.code === 'path_conflict') {
      error.value = '同名笔记已存在，请改个标题或换目录'
    } else {
      error.value = err.message || '转存失败'
    }
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <div v-if="open" class="modal-mask" @click.self="close">
    <div class="modal">
      <h3>移到个人笔记</h3>
      <p class="modal-sub">
        存成正式的个人笔记，存入后草稿箱里这篇会自动删除。
      </p>

      <label class="modal-field">
        <span>标题</span>
        <input
          v-model="title"
          class="input"
          placeholder="笔记标题（也是文件名）"
          autofocus
          @keydown.enter="submit"
        />
      </label>

      <label class="modal-field" style="margin-top: 11px">
        <span>存放目录</span>
        <div class="dir-row">
          <input
            v-model="folder"
            class="input mono"
            placeholder="个人笔记目录的完整路径"
            spellcheck="false"
            autocomplete="off"
            @keydown.enter="submit"
          />
          <button class="btn ghost sm" type="button" :disabled="picking" @click="pickFolder">
            <Icon name="folder" :size="13" />选择…
          </button>
        </div>
      </label>

      <p v-if="error" class="err">{{ error }}</p>

      <div class="modal-actions">
        <button class="btn ghost" :disabled="saving" @click="close">取消</button>
        <button class="btn primary" :disabled="!canSubmit" @click="submit">
          {{ saving ? '转存中…' : '转存并删除草稿' }}
        </button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.modal-mask {
  position: fixed;
  inset: 0;
  background: rgba(var(--shadow-color), 0.32);
  display: flex;
  align-items: center;
  justify-content: center;
  z-index: 130;
  padding: 20px;
}
.modal {
  background: var(--card);
  border-radius: 14px;
  box-shadow: var(--shadow-pop);
  padding: 20px 22px;
  width: 460px;
  max-height: 88vh;
  overflow: auto;
}
.modal h3 { margin: 0 0 6px; font-size: 15.5px; font-weight: 650; }
.modal-sub { margin: 0 0 14px; font-size: 11.5px; color: var(--muted); line-height: 1.7; }
.modal-field { display: flex; flex-direction: column; gap: 5px; }
.modal-field > span { font-size: 10.5px; color: var(--muted); }
.modal-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 18px; }
.err { margin: 10px 0 0; font-size: 11.5px; color: var(--red); }

.input {
  height: 34px;
  width: 100%;
  padding: 0 10px;
  border: 1px solid var(--line);
  border-radius: 8px;
  background: var(--card);
  font-size: 12.5px;
  color: var(--ink);
  font-family: inherit;
}
.input:focus { outline: none; border-color: var(--blue-line); box-shadow: 0 0 0 3px rgba(42, 120, 214, 0.1); }
.input.mono { font-family: var(--mono); font-size: 11.5px; letter-spacing: -0.1px; }
.dir-row { display: flex; gap: 6px; align-items: center; }
.dir-row .input { flex: 1; min-width: 0; }
.dir-row .btn { flex: none; }
</style>
