<script setup lang="ts">
import type { MessageFailureSummary } from '../composables/messageFailures'

const props = defineProps<{
  summary: MessageFailureSummary
}>()

const emit = defineEmits<{
  retry: []
}>()

function onRetry() {
  if (!props.summary.canRetry || props.summary.retrying) return
  emit('retry')
}
</script>

<template>
  <div
    class="message-failure"
    :class="`tone-${summary.tone}`"
    :role="summary.tone === 'failed' ? 'alert' : 'status'"
  >
    <div class="failure-head">
      <span class="failure-icon" aria-hidden="true">
        {{ summary.tone === 'resolved' ? '✅' : summary.tone === 'active' ? '⏳' : '⚠️' }}
      </span>
      <span class="failure-headline">{{ summary.headline }}</span>
      <button
        v-if="summary.canRetry"
        type="button"
        class="retry-btn"
        :disabled="summary.retrying"
        @click="onRetry"
      >{{ summary.retrying ? '重试中…' : '重试' }}</button>
    </div>
    <template v-if="summary.tone === 'failed'">
      <div class="failure-reason">原因：{{ summary.reason }}</div>
      <div class="failure-hint">{{ summary.hint }}</div>
    </template>
    <details v-if="summary.attempts.length" class="failure-attempts">
      <summary>查看尝试记录（{{ summary.attempts.length }} 次失败）</summary>
      <ol>
        <li v-for="attempt in summary.attempts" :key="attempt.key">
          <span class="attempt-label">{{ attempt.label }}</span>
          <span v-if="attempt.time" class="attempt-time">{{ attempt.time }}</span>
          <span class="attempt-reason">{{ attempt.reason }}</span>
        </li>
      </ol>
    </details>
  </div>
</template>

<style scoped>
.message-failure {
  display: flex;
  flex-direction: column;
  gap: 6px;
  align-self: flex-end;
  margin-right: 48px;
  width: 100%;
  max-width: min(560px, 78%);
  padding: 10px 12px;
  border-radius: var(--radius-lg);
  border: 1px solid transparent;
  color: var(--text-primary);
  font-size: var(--font-sm);
}

.message-failure.tone-failed {
  background: rgba(248, 81, 73, 0.1);
  border-color: rgba(248, 81, 73, 0.35);
}

.message-failure.tone-active {
  background: rgba(210, 153, 34, 0.08);
  border-color: rgba(210, 153, 34, 0.35);
}

.message-failure.tone-resolved {
  background: rgba(63, 185, 80, 0.08);
  border-color: rgba(63, 185, 80, 0.3);
}

.failure-head {
  display: flex;
  align-items: center;
  gap: 8px;
}

.failure-icon {
  flex-shrink: 0;
}

.failure-headline {
  flex: 1;
  min-width: 0;
  font-weight: 600;
  line-height: 1.5;
  word-break: break-word;
}

.failure-reason,
.failure-hint {
  line-height: 1.5;
  word-break: break-word;
}

.failure-hint {
  color: #c9d1d9;
}

.retry-btn {
  flex-shrink: 0;
  background: #9f2f2f;
  color: #fff;
  font-size: var(--font-xs);
  padding: 3px 10px;
  border-radius: var(--radius-sm);
}

.retry-btn:hover:not(:disabled) {
  background: #b53232;
}

.retry-btn:disabled {
  opacity: 0.65;
  cursor: default;
}

.failure-attempts {
  font-size: var(--font-xs);
  color: var(--text-secondary);
}

.failure-attempts summary {
  cursor: pointer;
  color: #c9d1d9;
}

.failure-attempts ol {
  margin: 6px 0 0 18px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.failure-attempts li {
  line-height: 1.5;
  word-break: break-word;
}

.attempt-label {
  color: var(--text-primary);
  margin-right: 6px;
}

.attempt-time {
  color: var(--text-secondary);
  margin-right: 6px;
}

.attempt-reason {
  color: var(--text-primary);
}
</style>