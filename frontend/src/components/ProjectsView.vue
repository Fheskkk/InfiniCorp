<script setup lang="ts">
import { ref, onMounted } from 'vue'
import { projectApi, leaderApi } from '../api'
import { overlayClose } from '../composables/useOverlayClose'

const props = defineProps<{ modelsConfigured?: boolean }>()
const emit = defineEmits<{ open: [projectId: string] }>()

const projects = ref<any[]>([])
const error = ref('')
const wizard = ref(false)
const wizardOverlay = overlayClose(() => { wizard.value = false })
const projName = ref('')
const projDesc = ref('')
const busy = ref(false)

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
      await leaderApi.reopen(p.id)
      await loadProjects()
      emit('open', p.id)
    } catch (e) { error.value = (e as Error).message }
    return
  }
  emit('open', p.id)
}

async function deleteProject(p: any) {
  if (!confirm(`确定删除项目 "${p.name}"？`)) return
  try { await projectApi.remove(p.id); await loadProjects() }
  catch (e) { error.value = (e as Error).message }
}

function startWizard() {
  if (props.modelsConfigured === false) {
    error.value = '请先前往「智能体模型」添加模型渠道，并至少添加一个模型'
    return
  }
  wizard.value = true
  projName.value = ''
  projDesc.value = ''
  error.value = ''
}

async function createProject() {
  if (props.modelsConfigured === false) {
    error.value = '请先前往「智能体模型」添加模型渠道，并至少添加一个模型'
    return
  }
  if (!projName.value.trim()) { error.value = '项目名称不能为空'; return }
  busy.value = true
  error.value = ''
  try {
    const data = await projectApi.create(projName.value, projDesc.value)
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
        <h2>🏢 项目</h2>
        <p class="subtitle">新建项目后自动生成 Leader，由 Leader 接手目标、分工与推进</p>
      </div>
      <button class="primary-btn" @click="startWizard">+ 新建项目</button>
    </div>

    <div v-if="error && !wizard" class="error-banner">{{ error }}</div>

    <div class="project-grid">
      <div v-for="p in projects" :key="p.id" class="project-card" @click="openProject(p)">
        <div class="proj-top">
          <div class="proj-name">{{ p.name }}</div>
          <span class="status-badge" :class="p.status">{{ statusLabel(p) }}</span>
        </div>
        <div class="proj-desc">{{ p.description || '暂无描述' }}</div>
        <div class="proj-foot">
          <span class="proj-hint">
            {{ p.status === 'archived' ? '点击重新开启' : p.status === 'completed' ? '点击继续与 Leader 对话' : '点击进入 Leader 对话' }}
          </span>
          <button class="mini-del" @click.stop="deleteProject(p)">删除</button>
        </div>
      </div>
      <div v-if="projects.length === 0" class="empty">暂无项目，点击"新建项目"开始</div>
    </div>

    <div v-if="wizard" class="modal-overlay" v-bind="wizardOverlay">
      <div class="modal wizard">
        <h3>新建项目</h3>
        <p class="subtitle">只填写项目名与描述，创建后直接进入 Leader 对话</p>
        <div v-if="error" class="error-banner">{{ error }}</div>
        <div class="form-group"><label>项目名称 *</label><input v-model="projName" placeholder="如：官网改版" /></div>
        <div class="form-group"><label>项目描述</label><textarea v-model="projDesc" rows="4" placeholder="想做什么、期望结果是什么"></textarea></div>
        <div class="modal-actions">
          <button class="ghost-btn" @click="wizard = false">取消</button>
          <button class="primary-btn" @click="createProject" :disabled="busy">
            {{ busy ? '创建中...' : '创建并进入 Leader 对话' }}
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
.mini-del { background: transparent; color: var(--text-muted); font-size: var(--font-xs); padding: 2px 6px; }
.mini-del:hover { color: var(--accent-red); }
.empty { grid-column: 1/-1; text-align: center; padding: var(--space-2xl); color: var(--text-muted); }

.modal-overlay { position: fixed; inset: 0; background: rgba(0,0,0,.6); display: flex; align-items: center; justify-content: center; z-index: 1000; }
.modal { background: var(--bg-primary); border: 1px solid var(--border-primary); border-radius: var(--radius-xl); padding: var(--space-2xl); width: 560px; max-width: 92vw; max-height: 88vh; overflow-y: auto; }
.modal h3 { font-size: var(--font-xl); color: var(--text-primary); margin-bottom: var(--space-xs); }
.form-group { margin-bottom: var(--space-md); }
.form-group label { display: block; font-size: var(--font-xs); color: var(--text-secondary); margin-bottom: 4px; }
.form-group input, .form-group textarea { width: 100%; }
.modal-actions { display: flex; justify-content: flex-end; gap: var(--space-sm); margin-top: var(--space-lg); }
</style>