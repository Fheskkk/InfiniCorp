<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { activityApi, teamApi, refluxApi } from '../api'

const props = defineProps<{ projectId: string; agents: any[] }>()

const TYPE_LABELS: Record<string, string> = {
  user_message: '用户消息',
  leader_decision: 'Leader 决策',
  context_read: '读取上下文',
  leader_report: 'Leader 汇报',
  position_created: '岗位创建',
  position_deleted: '岗位删除',
  member_hired: '招聘',
  member_fired: '解雇',
  member_replaced: '替换',
  creator_request: '创造者请求',
  task_assigned: '任务派发',
  task_output: '成员产出',
  tool_call: '工具调用',
  budget_event: '预算事件',
  paused: '暂停',
  resumed: '恢复',
  stopped: '停止',
  heartbeat: '心跳',
  round_limit: '轮次上限',
  task_failure: '任务失败',
  project_completed: '项目完成',
  project_reopened: '重新开启',
  reflux: '回流',
  service_resumed: '服务重启恢复',
}
const RESULT_LABELS: Record<string, string> = {
  success: '成功', rejected: '拒绝', failed: '失败', info: '信息',
}

const items = ref<any[]>([])
const total = ref(0)
const positions = ref<any[]>([])
const loading = ref(false)
const error = ref('')
const filters = ref({
  start: '', end: '', type: '', position_id: '', agent_id: '',
})

const positionTitle = computed(() => {
  const map: Record<string, string> = {}
  for (const p of positions.value) map[p.id] = p.title
  return map
})
const agentName = computed(() => {
  const map: Record<string, string> = {}
  for (const a of props.agents) map[a.id_card] = a.name
  return map
})

async function loadPositions() {
  try {
    const data = await teamApi.list(props.projectId)
    positions.value = data.positions || []
  } catch { /* 岗位列表读不到不影响日志 */ }
}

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
  filters.value = { start: '', end: '', type: '', position_id: '', agent_id: '' }
  load()
}

function fmtTime(value: string) {
  return (value || '').replace('T', ' ').slice(0, 23)
}

async function onReflux(agent: any) {
  const ok = confirm('将在人才库创建一个新智能体，复制当前提示词、技能与记忆；原智能体不受影响')
  if (!ok) return
  try {
    await refluxApi.create(props.projectId, agent.id_card)
    await load()
  } catch (e) {
    error.value = (e as Error).message
  }
}

onMounted(async () => {
  await Promise.all([loadPositions(), load()])
})
</script>

<template>
  <div class="activity-panel">
    <div class="section-title">当前成员</div>
    <div class="member-list">
      <div v-for="a in agents" :key="a.id_card" class="member-row">
        <span class="member-name">{{ a.avatar }} {{ a.name }}</span>
        <span class="member-position">{{ a.position || '—' }}</span>
        <span class="member-tasks">执行中 {{ a.active_task_count || 0 }}</span>
        <span class="member-state">在职</span>
        <button
          v-if="a.position !== '项目 Leader'"
          class="reflux-btn"
          @click="onReflux(a)"
        >回流</button>
      </div>
      <div v-if="agents.length === 0" class="hint">暂无成员</div>
    </div>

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
      <label>岗位
        <select v-model="filters.position_id">
          <option value="">全部</option>
          <option v-for="p in positions" :key="p.id" :value="p.id">{{ p.title }}</option>
        </select>
      </label>
      <label>智能体
        <select v-model="filters.agent_id">
          <option value="">全部</option>
          <option v-for="a in agents" :key="a.id_card" :value="a.id_card">{{ a.name }}</option>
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
          <span v-if="row.position_id" class="log-meta">岗位：{{ positionTitle[row.position_id] || row.position_id }}</span>
          <span v-if="row.agent_id" class="log-meta">智能体：{{ agentName[row.agent_id] || row.agent_id }}</span>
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
.member-list { display: flex; flex-direction: column; gap: 4px; }
.member-row { display: flex; align-items: center; gap: 6px; padding: 4px 6px; background: var(--bg-tertiary); border-radius: var(--radius-sm); }
.member-name { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--text-primary); }
.member-position, .member-tasks, .member-state { font-size: 10px; color: var(--text-muted); }
.reflux-btn { font-size: 10px; padding: 2px 6px; border-radius: var(--radius-sm); background: var(--bg-secondary); color: var(--text-accent); }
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