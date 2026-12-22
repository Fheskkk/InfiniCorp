<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import type { ExecutionSnapshot } from '../composables/useProjectSocket'

const props = defineProps<{
  executions: ExecutionSnapshot[]
}>()

const MAX_ITEMS = 3
const now = ref(Date.now())
let timer: ReturnType<typeof setInterval> | null = null

function stopTimer() {
  if (timer !== null) {
    clearInterval(timer)
    timer = null
  }
}

function syncTimer(hasActive: boolean) {
  if (hasActive && timer === null) {
    now.value = Date.now()
    timer = setInterval(() => { now.value = Date.now() }, 1000)
  } else if (!hasActive) {
    stopTimer()
  }
}

watch(() => props.executions.length > 0, syncTimer, { immediate: true })
onBeforeUnmount(stopTimer)

const visibleExecutions = computed(() => props.executions.slice(0, MAX_ITEMS))

function formatDuration(ms: number): string {
  const totalSeconds = Math.max(0, Math.floor(ms / 1000))
  if (totalSeconds < 60) return `${totalSeconds} 秒`
  const minutes = Math.floor(totalSeconds / 60)
  const seconds = totalSeconds % 60
  return `${minutes} 分 ${seconds} 秒`
}

function elapsedText(exec: ExecutionSnapshot): string {
  const raw = exec.started_at || exec.created_at
  if (!raw) return '0 秒'
  const start = new Date(raw).getTime()
  if (Number.isNaN(start)) return '0 秒'
  const endRaw = exec.finished_at
  const parsedEnd = endRaw ? new Date(endRaw).getTime() : now.value
  const end = Number.isNaN(parsedEnd) ? now.value : parsedEnd
  return formatDuration(end - start)
}
</script>

<template>
  <div v-if="executions.length" class="activity-strip" role="status">
    <span class="activity-prefix">
      <span class="pulse-dots" aria-hidden="true"><span></span><span></span><span></span></span>
      正在处理：
    </span>
    <span v-for="(exec, index) in visibleExecutions" :key="exec.execution_id" class="activity-item">
      <span class="activity-label">{{ exec.title || (exec.kind === 'task' ? '任务执行' : '公司处理') }}</span>
      <span class="activity-stage">{{ exec.stage_text || '处理中' }}</span>
      <span class="activity-time" aria-hidden="true">已用时 {{ elapsedText(exec) }}</span>
      <span v-if="index < visibleExecutions.length - 1" class="activity-sep">·</span>
    </span>
    <span v-if="executions.length > MAX_ITEMS" class="activity-more">等 {{ executions.length }} 项</span>
  </div>
</template>

<style scoped>
.activity-strip {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 5px var(--space-lg);
  border-bottom: 1px solid var(--border-subtle);
  background: var(--bg-secondary);
  color: var(--text-secondary);
  font-size: var(--font-xs);
  flex-shrink: 0;
  overflow-x: auto;
  white-space: nowrap;
}

.activity-prefix {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: var(--text-secondary);
  flex-shrink: 0;
}

.pulse-dots {
  display: inline-flex;
  gap: 2px;
}

.pulse-dots span {
  width: 4px;
  height: 4px;
  border-radius: 50%;
  background: var(--accent-blue);
  animation: activity-pulse 1.2s ease-in-out infinite;
}

.pulse-dots span:nth-child(2) { animation-delay: 0.2s; }
.pulse-dots span:nth-child(3) { animation-delay: 0.4s; }

.activity-item {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  flex-shrink: 0;
}

.activity-label {
  color: var(--text-primary);
  font-weight: 600;
}

.activity-time {
  color: var(--text-secondary);
}

.activity-sep {
  color: var(--text-secondary);
  margin-left: 2px;
}

.activity-more {
  color: var(--text-secondary);
  flex-shrink: 0;
}

@keyframes activity-pulse {
  0%, 80%, 100% {
    opacity: 0.25;
    transform: scale(0.8);
  }
  40% {
    opacity: 1;
    transform: scale(1);
  }
}
</style>