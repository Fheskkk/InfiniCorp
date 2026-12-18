<script setup lang="ts">
defineProps<{ error: string }>()
const emit = defineEmits<{ 'open-config': [] }>()
</script>

<template>
  <div class="model-empty-banner">
    <span v-if="error">智能体模型配置读取失败：{{ error }}</span>
    <span v-else>尚未配置智能体模型：请先添加一个模型渠道，并至少添加一个模型。</span>
    <button @click="emit('open-config')">前往智能体模型</button>
  </div>
</template>

<style scoped>
.model-empty-banner {
  display: flex; align-items: center; justify-content: space-between; gap: var(--space-md);
  padding: var(--space-sm) var(--space-xl); flex-shrink: 0;
  background: rgba(210,153,34,.12); border-bottom: 1px solid rgba(210,153,34,.35);
  color: var(--text-primary); font-size: var(--font-sm);
}
.model-empty-banner button {
  background: var(--bg-tertiary); color: var(--text-primary);
  padding: 3px 12px; border-radius: var(--radius-md); font-size: var(--font-xs);
  white-space: nowrap;
}
.model-empty-banner button:hover { background: var(--bg-hover); }
</style>
