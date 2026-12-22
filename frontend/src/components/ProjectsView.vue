<script setup lang="ts">
import { computed, ref, nextTick, onMounted } from 'vue'
import { projectApi, runtimeApi } from '../api'
import { overlayClose } from '../composables/useOverlayClose'

interface ProjectRow {
  id: string
  name: string
  description?: string | null
  status: string
}

const props = defineProps<{ modelsConfigured?: boolean }>()
const emit = defineEmits<{ open: [projectId: string] }>()

const projects = ref<any[]>([])
const error = ref('')
const wizard = ref(false)
const wizardOverlay = overlayClose(() => { wizard.value = false })
const projName = ref('')
const projDesc = ref('')
const projTemplate = ref('asr_transcribe')
const busy = ref(false)
const renamingId = ref('')
const renameDraft = ref('')
const renameSaving = ref(false)
const renameError = ref('')

const TEMPLATE_OPTIONS = [
  {
    value: 'asr_transcribe',
    label: 'ASR 转写公司',
    hint: '上传音频 → 语音转写 → 校对质检 → 交付文稿',
    defaultName: 'ASR转写',
    descPlaceholder: '用户上传音频，公司完成语音转写与质检，并把转写文稿交付给用户。',
  },
  {
    value: 'custom',
    label: '自定义公司',
    hint: '自己描述公司业务范围，由公司按流程完成用户任务',
    defaultName: '',
    descPlaceholder: '说明公司做什么业务、接收什么输入、交付什么成果',
  },
]
const currentTemplate = computed(() =>
  TEMPLATE_OPTIONS.find(item => item.value === projTemplate.value) || TEMPLATE_OPTIONS[1])

function onTemplateChange() {
  const option = currentTemplate.value
  if (!projName.value.trim() && option.defaultName) projName.value = option.defaultName
}

async function loadProjects() {
  try {
    const data = await projectApi.list('all')
    projects.value = data.projects
  } catch (e) { error.value = (e as Error).message }
}

function statusLabel(p: any) {
  if (p.status === 'completed') return '已完成'
  if (p.status === 'archived') return '已归档'
  if (p.status === 'active') return '进行中'
  return p.status
}

async function openProject(p: any) {
  if (p.status === 'archived') {
    try {
      await runtimeApi.reopen(p.id)
      await loadProjects()
      emit('open', p.id)
    } catch (e) { error.value = (e as Error).message }
    return
  }
  emit('open', p.id)
}

async function deleteProject(p: any) {
  if (!confirm(`确定删除公司 "${p.name}"？`)) return
  try { await projectApi.remove(p.id); await loadProjects() }
  catch (e) { error.value = (e as Error).message }
}

function startRename(p: ProjectRow) {
  renamingId.value = p.id
  renameDraft.value = p.name
  renameError.value = ''
  nextTick(() => {
    const input = document.getElementById(`rename-input-${p.id}`) as HTMLInputElement | null
    input?.focus()
    input?.select()
  })
}

function cancelRename() {
  renamingId.value = ''
  renameDraft.value = ''
  renameError.value = ''
}

async function saveRename(p: ProjectRow) {
  if (renameSaving.value) return
  const name = renameDraft.value.trim()
  if (!name) {
    renameError.value = '公司名称不能为空'
    return
  }
  if (name === p.name) {
    cancelRename()
    return
  }
  renameSaving.value = true
  renameError.value = ''
  try {
    const data = await projectApi.update(p.id, { name })
    const index = projects.value.findIndex(item => item.id === p.id)
    if (index >= 0) projects.value[index] = { ...projects.value[index], ...data.project }
    cancelRename()
  } catch (e) {
    renameError.value = (e as Error).message || '改名失败'
  } finally {
    renameSaving.value = false
  }
}

function onRenameKeydown(e: KeyboardEvent, p: ProjectRow) {
  if (e.isComposing) return
  if (e.key === 'Enter') {
    e.preventDefault()
    saveRename(p)
  } else if (e.key === 'Escape') {
    e.preventDefault()
    cancelRename()
  }
}

function startWizard() {
  if (props.modelsConfigured === false) {
    error.value = '请先前往「模型配置」添加模型渠道，并至少添加一个模型'
    return
  }
  wizard.value = true
  projTemplate.value = 'asr_transcribe'
  projName.value = 'ASR转写'
  projDesc.value = ''
  error.value = ''
}

async function createProject() {
  if (props.modelsConfigured === false) {
    error.value = '请先前往「模型配置」添加模型渠道，并至少添加一个模型'
    return
  }
  if (!projName.value.trim()) { error.value = '公司名称不能为空'; return }
  busy.value = true
  error.value = ''
  try {
    const data = await projectApi.create(projName.value, projDesc.value, projTemplate.value)
    wizard.value = false
    await loadProjects()
    emit('open', data.project.id)
  } catch (e) { error.value = (e as Error).message }
  finally { busy.value = false }
}

onMounted(loadProjects)
</script>

<template>
  <div class="projects-view">
    <div class="view-header">
      <div>
        <h2>🏢 公司</h2>
        <p class="subtitle">新建公司并说明业务范围；用户提交任务或文件，公司按流程完成并交付成果</p>
      </div>
      <button class="primary-btn" @click="startWizard">+ 新建公司</button>
    </div>

    <div v-if="error && !wizard" class="error-banner">{{ error }}</div>

    <div class="project-grid">
      <div v-for="p in projects" :key="p.id" class="project-card" @click="openProject(p)">
        <div class="proj-top">
          <div v-if="renamingId === p.id" class="rename-editor" @click.stop>
            <input
              :id="`rename-input-${p.id}`"
              v-model="renameDraft"
              class="rename-input"
              maxlength="120"
              placeholder="公司名称"
              :disabled="renameSaving"
              @keydown="onRenameKeydown($event, p)"
            />
            <button type="button" class="mini-action" :disabled="renameSaving" @click="saveRename(p)">
              {{ renameSaving ? '保存中…' : '保存' }}
            </button>
            <button type="button" class="mini-action" :disabled="renameSaving" @click="cancelRename">取消</button>
          </div>
          <template v-else>
            <div class="proj-name">{{ p.name }}</div>
            <span class="status-badge" :class="p.status">{{ statusLabel(p) }}</span>
          </template>
        </div>
        <div v-if="renamingId === p.id && renameError" class="rename-error">{{ renameError }}</div>
        <div class="proj-desc">{{ p.description || '暂无描述' }}</div>
        <div class="proj-foot">
          <span class="proj-hint">
            {{ p.status === 'archived' ? '点击重新开启' : '点击进入公司对话' }}
          </span>
          <div class="card-actions">
            <button class="mini-action" @click.stop="startRename(p)">重命名</button>
            <button class="mini-del" @click.stop="deleteProject(p)">删除</button>
          </div>
        </div>
      </div>
      <div v-if="projects.length === 0" class="empty">暂无公司，点击“新建公司”开始</div>
    </div>

    <div v-if="wizard" class="modal-overlay" v-bind="wizardOverlay">
      <div class="modal wizard">
        <h3>新建公司</h3>
        <p class="subtitle">选择公司类型并填写业务说明，创建后直接进入公司对话</p>
        <div v-if="error" class="error-banner">{{ error }}</div>
        <div class="form-group">
          <label>公司类型</label>
          <select v-model="projTemplate" @change="onTemplateChange">
            <option v-for="option in TEMPLATE_OPTIONS" :key="option.value" :value="option.value">
              {{ option.label }} —— {{ option.hint }}
            </option>
          </select>
        </div>
        <div class="form-group"><label>公司名称 *</label><input v-model="projName" placeholder="如：ASR转写" /></div>
        <div class="form-group">
          <label>公司业务</label>
          <textarea v-model="projDesc" rows="4" :placeholder="currentTemplate.descPlaceholder"></textarea>
        </div>
        <div class="modal-actions">
          <button class="ghost-btn" @click="wizard = false">取消</button>
          <button class="primary-btn" @click="createProject" :disabled="busy">
            {{ busy ? '创建中...' : '创建并进入公司' }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.projects-view { flex: 1; overflow-y: auto; padding: var(--space-2xl); }
.view-header { display: flex; justify-content: space-between; align-items: flex-start; margin-bottom: var(--space-xl); }
.view-header h2 { font-size: var(--font-2xl); color: var(--text-primary); }
.subtitle { font-size: var(--font-sm); color: var(--text-secondary); margin-top: 2px; }
.primary-btn { background: var(--accent-blue); color: #fff; padding: var(--space-sm) var(--space-lg); border-radius: var(--radius-md); }
.primary-btn:hover:not(:disabled) { background: #4d9bff; }
.ghost-btn { background: var(--bg-tertiary); color: var(--text-primary); padding: var(--space-sm) var(--space-lg); border-radius: var(--radius-md); }
.error-banner { background: rgba(248,81,73,.15); color: var(--accent-red); padding: var(--space-sm) var(--space-md); border-radius: var(--radius-md); margin-bottom: var(--space-md); font-size: var(--font-sm); }

.project-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: var(--space-lg); }
.project-card { background: var(--bg-secondary); border: 1px solid var(--border-subtle); border-radius: var(--radius-lg); padding: var(--space-lg); cursor: pointer; transition: all var(--transition-fast); }
.project-card:hover { border-color: var(--border-accent); transform: translateY(-2px); box-shadow: var(--shadow-md); }
.proj-top { display: flex; justify-content: space-between; align-items: center; margin-bottom: var(--space-sm); }
.proj-name { font-size: var(--font-lg); font-weight: 600; color: var(--text-primary); }
.status-badge { font-size: 10px; padding: 2px 8px; border-radius: 10px; }
.status-badge.active { background: rgba(63,185,80,.2); color: var(--accent-green); }
.status-badge.completed { background: rgba(56,139,253,.18); color: var(--accent-blue); }
.status-badge.archived { background: var(--bg-tertiary); color: var(--text-muted); }
.proj-desc { font-size: var(--font-sm); color: var(--text-secondary); line-height: 1.5; min-height: 34px; }
.proj-foot { display: flex; justify-content: space-between; align-items: center; margin-top: var(--space-md); }
.proj-hint { font-size: var(--font-xs); color: var(--text-accent); }
.card-actions { display: flex; align-items: center; gap: 4px; }
.mini-action { background: transparent; color: var(--text-muted); font-size: var(--font-xs); padding: 2px 6px; }
.mini-action:hover:not(:disabled) { color: var(--text-accent); }
.mini-action:disabled { opacity: 0.5; }
.mini-del { background: transparent; color: var(--text-muted); font-size: var(--font-xs); padding: 2px 6px; }
.mini-del:hover { color: var(--accent-red); }
.rename-editor { display: flex; align-items: center; gap: 4px; flex: 1; min-width: 0; }
.rename-input { flex: 1; min-width: 0; font-size: var(--font-sm); padding: 4px 8px; }
.rename-error { color: var(--status-error); font-size: var(--font-xs); margin-bottom: var(--space-xs); }
.empty { grid-column: 1/-1; text-align: center; padding: var(--space-2xl); color: var(--text-muted); }

.modal-overlay { position: fixed; inset: 0; background: rgba(0,0,0,.6); display: flex; align-items: center; justify-content: center; z-index: 1000; }
.modal { background: var(--bg-primary); border: 1px solid var(--border-primary); border-radius: var(--radius-xl); padding: var(--space-2xl); width: 560px; max-width: 92vw; max-height: 88vh; overflow-y: auto; }
.modal h3 { font-size: var(--font-xl); color: var(--text-primary); margin-bottom: var(--space-xs); }
.form-group { margin-bottom: var(--space-md); }
.form-group label { display: block; font-size: var(--font-xs); color: var(--text-secondary); margin-bottom: 4px; }
.form-group input, .form-group textarea, .form-group select { width: 100%; }
.modal-actions { display: flex; justify-content: flex-end; gap: var(--space-sm); margin-top: var(--space-lg); }
</style>