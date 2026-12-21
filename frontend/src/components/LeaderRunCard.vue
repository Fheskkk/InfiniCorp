<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { ExecutionSnapshot } from '../composables/useProjectSocket'

const props = defineProps<{
  execution: ExecutionSnapshot
}>()

const now = ref(Date.now())
let timer: ReturnType<typeof setInterval> | null = null

const isActive = computed(() =>
  props.execution.status === 'queued' || props.execution.status === 'running')

const expanded = ref(isActive.value)

function stopTimer() {
  if (timer !== null) {
    clearInterval(timer)
    timer = null
  }
}

function syncTimer(active: boolean) {
  if (active && timer === null) {
    now.value = Date.now()
    timer = setInterval(() => { now.value = Date.now() }, 1000)
  } else if (!active) {
    stopTimer()
  }
}

watch(() => props.execution.status, (status) => {
  if (status === 'queued' || status === 'running') {
    expanded.value = true
  } else if (status === 'succeeded' || status === 'failed' || status === 'cancelled') {
    expanded.value = false
  }
})

watch(isActive, (active) => syncTimer(active), { immediate: false })

onMounted(() => {
  if (isActive.value) syncTimer(true)
})

onBeforeUnmount(stopTimer)

const steps = computed(() =>
  Array.isArray(props.execution.steps) ? props.execution.steps : [])

const stepCount = computed(() => steps.value.length)

function parseTime(value: string | null | undefined): number | null {
  if (!value) return null
  const parsed = new Date(value).getTime()
  return Number.isNaN(parsed) ? null : parsed
}

function formatDuration(ms: number): string {
  const totalSeconds = Math.max(0, Math.floor(ms / 1000))
  if (totalSeconds < 60) return `${totalSeconds} 秒`
  const minutes = Math.floor(totalSeconds / 60)
  const seconds = totalSeconds % 60
  return `${minutes} 分 ${seconds} 秒`
}

function formatStepDuration(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return ''
  if (ms < 60000) {
    const seconds = Math.max(0, ms) / 1000
    if (seconds < 10) return `${seconds.toFixed(1)} 秒`
    return `${Math.round(seconds)} 秒`
  }
  return formatDuration(ms)
}

const elapsedMs = computed(() => {
  const exec = props.execution
  const start = parseTime(exec.started_at || exec.created_at)
  if (start === null) return 0
  if (isActive.value) return Math.max(0, now.value - start)
  const end = parseTime(exec.finished_at)
  return Math.max(0, (end ?? Date.now()) - start)
})

const elapsedText = computed(() => formatDuration(elapsedMs.value))
</script>

<template>
  <div class="run-card" :class="execution.status">
    <!-- 排队 / 进行中：默认展开实时进度 -->
    <div v-if="isActive" class="run-header">
      <span class="run-spinner" aria-hidden="true"></span>
      <span class="run-title">{{ execution.agent_name || 'Leader' }}</span>
      <span class="run-stage">{{ execution.stage_text || '处理中' }}</span>
      <span class="run-time">已用时 {{ elapsedText }}</span>
      <button type="button" class="toggle-btn" :aria-expanded="expanded" @click="expanded = !expanded">
        {{ expanded ? '收起' : '展开' }}
      </button>
    </div>

    <!-- 已完成：默认收起，可展开查看处理过程 -->
    <div v-else-if="execution.status === 'succeeded'" class="run-header">
      <span class="run-done-icon" aria-hidden="true">✓</span>
      <span class="run-summary">处理过程 · {{ stepCount }} 步 · 用时 {{ elapsedText }}</span>
      <button type="button" class="toggle-btn" :aria-expanded="expanded" @click="expanded = !expanded">
        {{ expanded ? '收起' : '展开' }}
      </button>
    </div>

    <!-- 失败 / 取消：父组件通常会隐藏，自身也保持可读 -->
    <div v-else class="run-header">
      <span class="run-state-icon" :class="execution.status" aria-hidden="true">
        {{ execution.status === 'failed' ? '✗' : '–' }}
      </span>
      <span class="run-title">{{ execution.agent_name || 'Leader' }}</span>
      <span class="run-stage">{{ execution.stage_text || (execution.status === 'failed' ? '处理失败' : '已取消') }}</span>
      <span class="run-time">{{ elapsedText }}</span>
      <button type="button" class="toggle-btn" :aria-expanded="expanded" @click="expanded = !expanded">
        {{ expanded ? '收起' : '展开' }}
      </button>
    </div>

    <div v-if="expanded" class="run-body">
      <div v-if="steps.length === 0" class="run-empty">
        {{ isActive ? '等待处理步骤…' : '没有处理步骤' }}
      </div>
      <ol v-else class="step-list">
        <li v-for="step in steps" :key="step.id" class="step-item" :class="step.status">
          <span class="step-icon" :class="step.status" aria-hidden="true">
            <span v-if="step.status === 'running'" class="step-spinner"></span>
            <span v-else-if="step.status === 'done'">✓</span>
            <span v-else-if="step.status === 'failed'">✗</span>
            <span v-else>–</span>
          </span>
          <div class="step-main">
            <div class="step-line">
              <span class="step-label">{{ step.label }}</span>
              <span v-if="step.kind === 'tool' && step.name" class="step-tool">{{ step.name }}</span>
              <span v-if="formatStepDuration(step.duration_ms)" class="step-duration">
                {{ formatStepDuration(step.duration_ms) }}
              </span>
            </div>
            <div v-if="step.summary" class="step-summary">{{ step.summary }}</div>
            <details v-if="step.detail" class="step-detail">
              <summary>查看详情</summary>
              <pre>{{ step.detail }}</pre>
            </details>
          </div>
        </li>
      </ol>
      <div v-if="execution.error && !isActive" class="run-error">{{ execution.error }}</div>
      <div v-if="isActive && execution.draft" class="draft-box">
        <div class="draft-title">正在生成回复</div>
        <pre class="draft-text">{{ execution.draft }}</pre>
      </div>
    </div>
  </div>
</template>

<style scoped>
.run-card {
  width: 100%;
  border: 1px solid var(--border-subtle);
  background: var(--bg-secondary);
  border-radius: var(--radius-lg);
  overflow: hidden;
  font-size: var(--font-sm);
  color: var(--text-secondary);
}

.run-header {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 10px;
  min-height: 32px;
}

.run-spinner {
  width: 12px;
  height: 12px;
  border: 2px solid var(--border-primary);
  border-top-color: var(--accent-blue);
  border-radius: 50%;
  animation: run-spin 0.8s linear infinite;
  flex-shrink: 0;
}

.run-done-icon {
  color: var(--accent-green);
  flex-shrink: 0;
}

.run-state-icon {
  flex-shrink: 0;
}

.run-state-icon.failed {
  color: var(--status-error);
}

.run-state-icon.cancelled {
  color: var(--text-muted);
}

.run-title {
  color: var(--text-primary);
  font-weight: 600;
  flex-shrink: 0;
}

.run-stage {
  flex: 1;
  min-width: 0;
  color: var(--text-secondary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.run-summary {
  flex: 1;
  min-width: 0;
  color: var(--text-secondary);
  font-size: var(--font-xs);
}

.run-time {
  color: var(--text-secondary);
  font-size: var(--font-xs);
  flex-shrink: 0;
  white-space: nowrap;
}

.toggle-btn {
  background: var(--bg-tertiary);
  color: var(--text-secondary);
  font-size: var(--font-xs);
  padding: 2px 8px;
  border-radius: var(--radius-sm);
  flex-shrink: 0;
}

.toggle-btn:hover {
  color: var(--text-primary);
  background: var(--bg-elevated);
}

.run-body {
  border-top: 1px solid var(--border-subtle);
  padding: 8px 10px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.run-empty {
  font-size: var(--font-xs);
  color: var(--text-secondary);
}

.step-list {
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.step-item {
  display: flex;
  align-items: flex-start;
  gap: 8px;
}

.step-icon {
  width: 14px;
  height: 16px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  font-size: 11px;
  line-height: 1;
}

.step-icon.running { color: var(--accent-blue); }
.step-icon.done { color: var(--accent-green); }
.step-icon.failed { color: var(--status-error); }
.step-icon.cancelled { color: var(--text-muted); }

.step-spinner {
  width: 9px;
  height: 9px;
  border: 1.5px solid var(--border-primary);
  border-top-color: var(--accent-blue);
  border-radius: 50%;
  animation: run-spin 0.8s linear infinite;
}

.step-main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.step-line {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 6px;
}

.step-label {
  color: var(--text-primary);
}

.step-tool {
  color: var(--text-secondary);
  font-size: 10px;
  font-family: var(--font-mono);
}

.step-duration {
  color: var(--text-secondary);
  font-size: var(--font-xs);
  margin-left: auto;
  white-space: nowrap;
}

.step-summary {
  color: var(--text-secondary);
  font-size: var(--font-xs);
  word-break: break-word;
  overflow-wrap: anywhere;
}

.step-detail summary {
  cursor: pointer;
  color: var(--text-accent);
  font-size: var(--font-xs);
  user-select: none;
}

.step-detail pre {
  margin-top: 4px;
  padding: 6px 8px;
  background: var(--bg-base);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  color: var(--text-secondary);
  font-family: var(--font-mono);
  font-size: var(--font-xs);
  white-space: pre-wrap;
  word-break: break-word;
  max-height: 180px;
  overflow: auto;
}

.run-error {
  color: var(--status-error);
  font-size: var(--font-xs);
  word-break: break-word;
}

.draft-box {
  border-top: 1px dashed var(--border-subtle);
  padding-top: 6px;
}

.draft-title {
  font-size: var(--font-xs);
  color: var(--text-secondary);
  margin-bottom: 3px;
}

.draft-text {
  margin: 0;
  white-space: pre-wrap;
  word-break: break-word;
  font-family: var(--font-sans);
  font-size: var(--font-sm);
  color: var(--text-primary);
  max-height: 160px;
  overflow-y: auto;
}

@keyframes run-spin {
  to { transform: rotate(360deg); }
}
</style>