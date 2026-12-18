<script setup lang="ts">
import { computed } from 'vue'
import { checkModelStatus, modelStatusState } from '../composables/useModelStatus'

const emit = defineEmits<{ 'open-config': [] }>()

const status = computed(() => modelStatusState.status)
const show = computed(() => !!status.value && status.value.visible)

function clock(iso: string | null | undefined): string {
  if (!iso) return ''
  const date = new Date(iso)
  return Number.isNaN(date.getTime()) ? '' : date.toLocaleTimeString('zh-CN', { hour12: false })
}
</script>

<template>
  <div v-if="show && status" class="model-status-banner" :class="status.severity" role="alert">
    <div class="msb-body">
      <div class="msb-title">{{ status.severity === 'error' ? '⛔' : '⚠️' }} {{ status.title }}</div>
      <div class="msb-advice">{{ status.advice }}</div>
      <div class="msb-meta">
        <span v-if="status.channel || status.model">渠道「{{ status.channel }}」· 模型 {{ status.model }}</span>
        <span v-if="status.last_error_at"> · 最近一次失败 {{ clock(status.last_error_at) }}</span>
        <span v-if="status.severity === 'error'">
          · 智能体暂时无法工作；恢复后 Leader 会在下一次心跳（最长 10 分钟）或收到你的消息时继续。
        </span>
      </div>
      <div v-if="status.detail" class="msb-detail" :title="status.detail">详情：{{ status.detail }}</div>
      <div v-if="modelStatusState.checkError" class="msb-note">检测失败：{{ modelStatusState.checkError }}</div>
      <div v-else-if="modelStatusState.lastCheckedAt" class="msb-note">{{ modelStatusState.lastCheckedAt }} 已重新检测，仍不可用</div>
    </div>
    <div class="msb-actions">
      <button @click="emit('open-config')">前往智能体模型</button>
      <button :disabled="modelStatusState.checking" @click="checkModelStatus()">
        {{ modelStatusState.checking ? '检测中…' : '重新检测' }}
      </button>
    </div>
  </div>
</template>

<style scoped>
.model-status-banner {
  display: flex; flex-wrap: wrap; align-items: flex-start; justify-content: space-between; gap: var(--space-sm) var(--space-lg);
  padding: var(--space-md) var(--space-xl); flex-shrink: 0; border-bottom: 1px solid;
  font-size: var(--font-sm); color: var(--text-primary);
}
.model-status-banner.error { background: rgba(248,81,73,.14); border-color: rgba(248,81,73,.5); }
.model-status-banner.warning { background: rgba(210,153,34,.12); border-color: rgba(210,153,34,.4); }
.msb-body { flex: 1 1 280px; min-width: 0; }
.msb-title { font-size: var(--font-base); font-weight: 700; }
.model-status-banner.error .msb-title { color: var(--accent-red); }
.msb-advice { margin-top: 2px; }
.msb-meta, .msb-detail, .msb-note { margin-top: 2px; font-size: var(--font-xs); color: var(--text-secondary); }
.msb-detail {
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical;
  overflow: hidden; word-break: break-all;
}
.msb-actions { display: flex; flex-wrap: wrap; gap: var(--space-sm); flex-shrink: 0; }
.msb-actions button {
  background: var(--bg-tertiary); color: var(--text-primary);
  padding: 4px 12px; border-radius: var(--radius-md); font-size: var(--font-xs); white-space: nowrap;
}
.msb-actions button:hover:not(:disabled) { background: var(--bg-hover); }
.msb-actions button:disabled { opacity: .6; cursor: default; }
</style>
