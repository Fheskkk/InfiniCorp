<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { activityApi } from '../api'

const props = defineProps<{ projectId: string }>()

const TYPE_LABELS: Record<string, string> = {
  user_message: '用户消息',
  program_decision: '程序决策',
  context_read: '读取上下文',
  program_report: '程序汇报',
  tool_call: '工具调用',
  task_output: '任务产出',
  task_failure: '任务失败',
  budget_event: '预算事件',
  paused: '暂停',
  resumed: '恢复',
  stopped: '停止',
  heartbeat: '心跳',
  round_limit: '轮次上限',
  project_completed: '项目完成',
  project_reopened: '重新开启',
  prompt_updated: '提示词更新',
  service_resumed: '服务重启恢复',
}
const RESULT_LABELS: Record<string, string> = {
  success: '成功', rejected: '拒绝', failed: '失败', info: '信息',
}
const ACTOR_LABELS: Record<string, string> = {
  user: '用户', program: '程序', model: '模型', system: '系统',
}

const items = ref<any[]>([])
const total = ref(0)
const loading = ref(false)
const error = ref('')
const filters = ref({ start: '', end: '', type: '', actor: '' })

async function load() {
  loading.value = true
  error.value = ''
  try {
    const data = await activityApi.list(props.projectId, filters.value)
    items.value = data.items || []
    total.value = data.total || 0
  } catch (e) {
    error.value = (e as Error).message
  } finally {
    loading.value = false
  }
}

function resetFilters() {
  filters.value = { start: '', end: '', type: '', actor: '' }
  load()
}

function fmtTime(value: string) {
  return (value || '').replace('T', ' ').slice(0, 23)
}

onMounted(load)
</script>

<template>
  <div class="activity-panel">
    <div class="section-title">活动日志 <span class="total">共 {{ total }} 条</span></div>
    <div class="filters">
      <label>时间从 <input v-model="filters.start" type="datetime-local" /></label>
      <label>到 <input v-model="filters.end" type="datetime-local" /></label>
      <label>类型
        <select v-model="filters.type">
          <option value="">全部</option>
          <option v-for="(label, key) in TYPE_LABELS" :key="key" :value="key">{{ label }}</option>
        </select>
      </label>
      <label>执行者
        <select v-model="filters.actor">
          <option value="">全部</option>
          <option v-for="(label, key) in ACTOR_LABELS" :key="key" :value="key">{{ label }}</option>
        </select>
      </label>
      <button class="apply-btn" @click="load">查询</button>
      <button class="ghost-btn" @click="resetFilters">重置</button>
    </div>

    <div v-if="error" class="error-banner">{{ error }}</div>
    <div v-if="loading" class="hint">加载中...</div>
    <div class="log-list">
      <div v-for="row in items" :key="row.id" class="log-row" :class="row.result">
        <div class="log-head">
          <span class="log-time">{{ fmtTime(row.occurred_at) }}</span>
          <span class="log-type">{{ TYPE_LABELS[row.type] || row.type }}</span>
          <span class="log-result">{{ RESULT_LABELS[row.result] || row.result }}</span>
        </div>
        <div class="log-body">
          <span class="log-action">{{ row.action }}</span>
          <span v-if="row.actor" class="log-meta">执行者：{{ ACTOR_LABELS[row.actor] || row.actor }}</span>
          <span v-if="row.task_id" class="log-meta">任务：{{ row.task_id }}</span>
        </div>
      </div>
      <div v-if="!loading && items.length === 0" class="hint">没有符合条件的记录</div>
    </div>
  </div>
</template>

<style scoped>
.activity-panel { padding: var(--space-md); font-size: var(--font-sm); }
.section-title { font-size: var(--font-sm); font-weight: 600; color: var(--text-primary); margin: var(--space-md) 0 var(--space-sm); }
.section-title .total { font-weight: 400; color: var(--text-muted); font-size: var(--font-xs); }
.filters { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: var(--space-sm); }
.filters label { display: flex; flex-direction: column; font-size: 10px; color: var(--text-muted); gap: 2px; }
.filters input, .filters select { font-size: 11px; padding: 2px 4px; background: var(--bg-secondary); color: var(--text-primary); border: 1px solid var(--border-subtle); border-radius: var(--radius-sm); }
.apply-btn, .ghost-btn { align-self: flex-end; font-size: 11px; padding: 3px 8px; border-radius: var(--radius-sm); background: var(--bg-tertiary); color: var(--text-secondary); }
.apply-btn { background: var(--accent-blue); color: #fff; }
.log-list { display: flex; flex-direction: column; gap: 4px; }
.log-row { padding: 6px 8px; border-radius: var(--radius-sm); background: var(--bg-secondary); border-left: 3px solid var(--border-subtle); }
.log-row.success { border-left-color: var(--accent-green); }
.log-row.rejected, .log-row.failed { border-left-color: var(--accent-red); }
.log-head { display: flex; gap: 6px; align-items: center; }
.log-time { font-size: 10px; color: var(--text-muted); font-family: var(--font-mono); }
.log-type { font-size: 11px; color: var(--text-accent); }
.log-result { margin-left: auto; font-size: 10px; color: var(--text-muted); }
.log-body { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 3px; }
.log-action { color: var(--text-primary); font-size: 11px; }
.log-meta { font-size: 10px; color: var(--text-muted); }
.hint { color: var(--text-muted); font-size: var(--font-xs); padding: var(--space-sm); }
.error-banner { background: rgba(248,81,73,.15); color: var(--accent-red); padding: var(--space-sm); border-radius: var(--radius-sm); margin-bottom: var(--space-sm); font-size: var(--font-xs); }
</style>