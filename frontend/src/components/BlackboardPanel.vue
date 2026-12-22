<script setup lang="ts">
import { ref, computed } from 'vue'
import { blackboardApi } from '../api'

// 黑板视图：按 block 分组的条目流 { tasks: {id,title,icon,entries:[]}, ... }
const props = defineProps<{
  view: Record<string, any>
  projectId: string
}>()

// 八个 block 的固定顺序与标题/图标（与后端 BLOCKS 一致，作为兜底）
const BLOCK_ORDER = [
  { id: 'prompts', title: '提示词', icon: '📝' },
  { id: 'tasks', title: '任务', icon: '📌' },
  { id: 'outputs', title: '模型输出', icon: '💬' },
  { id: 'facts', title: '结论', icon: '🧠' },
  { id: 'artifacts', title: '产物', icon: '📦' },
  { id: 'failures', title: '失败', icon: '⚠️' },
  { id: 'claims', title: '认领', icon: '🙋' },
  { id: 'delivery', title: '交付', icon: '✅' },
]

// 每个 block 是否展开"历史版本"（superseded 条目）
const showHistory = ref<Record<string, boolean>>({})
// 已展开查看 detail 的条目 id 集合
const expanded = ref<Record<number, boolean>>({})
// 懒加载到的 detail 文本缓存
const detailCache = ref<Record<number, string>>({})
// 正在加载 detail 的条目
const loading = ref<Record<number, boolean>>({})

// 按固定顺序组装分组数据（结合后端返回的 title/icon）
const groups = computed(() =>
  BLOCK_ORDER.map(b => {
    const g = props.view?.[b.id]
    const entries: any[] = g?.entries || []
    return {
      id: b.id,
      title: g?.title || b.title,
      icon: g?.icon || b.icon,
      active: entries.filter(e => e.status !== 'superseded'),
      history: entries.filter(e => e.status === 'superseded'),
    }
  })
)

const totalEntries = computed(() =>
  groups.value.reduce((n, g) => n + g.active.length + g.history.length, 0)
)

function toggleHistory(blockId: string) {
  showHistory.value[blockId] = !showHistory.value[blockId]
}

async function toggleEntry(entry: any) {
  const id = entry.id
  expanded.value[id] = !expanded.value[id]
  // 展开且未缓存过 detail → 懒加载
  if (expanded.value[id] && detailCache.value[id] === undefined) {
    loading.value[id] = true
    try {
      const r = await blackboardApi.entryDetail(props.projectId, id)
      detailCache.value[id] = r.entry?.detail || ''
    } catch {
      detailCache.value[id] = ''
    } finally {
      loading.value[id] = false
    }
  }
}

function formatTime(ts: string) {
  if (!ts) return ''
  const d = new Date(ts)
  if (isNaN(d.getTime())) return ''
  const now = new Date()
  const diff = now.getTime() - d.getTime()
  if (diff < 60000) return '刚刚'
  if (diff < 3600000) return `${Math.floor(diff / 60000)} 分钟前`
  if (diff < 86400000) return `${Math.floor(diff / 3600000)} 小时前`
  return d.toLocaleDateString('zh-CN', { month: 'short', day: 'numeric' })
}

function shortSource(src: string) {
  if (!src) return '—'
  if (src === 'user') return '用户'
  if (src === 'system') return '系统'
  if (src === 'program') return '程序'
  if (src === 'model') return '模型'
  return src
}
</script>

<template>
  <div class="blackboard-panel">
    <!-- 头部 -->
    <div class="bb-header">
      <span class="bb-icon">📋</span>
      <span class="bb-title">黑板</span>
      <span class="bb-subtitle">{{ totalEntries }} 条</span>
    </div>

    <!-- 条目流：8 个 block 分组 -->
    <div class="bb-body">
      <div v-for="g in groups" :key="g.id" class="bb-group">
        <div class="group-head">
          <span class="group-icon">{{ g.icon }}</span>
          <span class="group-title">{{ g.title }}</span>
          <span class="group-count">{{ g.active.length }}</span>
          <button
            v-if="g.history.length"
            class="history-toggle"
            @click="toggleHistory(g.id)"
          >{{ showHistory[g.id] ? '隐藏历史' : `历史 ${g.history.length}` }}</button>
        </div>

        <!-- active 条目（时间倒序，后端已排好） -->
        <div v-if="g.active.length || (showHistory[g.id] && g.history.length)" class="entry-list">
          <div
            v-for="e in g.active"
            :key="e.id"
            class="entry-card"
            @click="toggleEntry(e)"
          >
            <div class="entry-top">
              <span class="entry-key">{{ e.key }}</span>
              <span class="entry-time">{{ formatTime(e.created_at) }}</span>
            </div>
            <div class="entry-summary">{{ e.summary }}</div>
            <div class="entry-meta">
              <span class="entry-source">✍ {{ shortSource(e.source) }}</span>
              <span class="entry-id">#{{ e.id }}</span>
            </div>
            <div v-if="expanded[e.id]" class="entry-detail">
              <span v-if="loading[e.id]" class="detail-loading">加载中…</span>
              <template v-else>
                <pre v-if="detailCache[e.id]" class="detail-text">{{ detailCache[e.id] }}</pre>
                <span v-else class="detail-empty">（无更多细节）</span>
              </template>
            </div>
          </div>

          <!-- superseded 历史条目（置灰） -->
          <template v-if="showHistory[g.id]">
            <div
              v-for="e in g.history"
              :key="'h-' + e.id"
              class="entry-card superseded"
              @click="toggleEntry(e)"
            >
              <div class="entry-top">
                <span class="entry-key">{{ e.key }}</span>
                <span class="entry-time">{{ formatTime(e.created_at) }}</span>
              </div>
              <div class="entry-summary">{{ e.summary }}</div>
              <div class="entry-meta">
                <span class="entry-source">✍ {{ shortSource(e.source) }}</span>
                <span class="superseded-tag">已被 #{{ e.superseded_by }} 取代</span>
              </div>
              <div v-if="expanded[e.id]" class="entry-detail">
                <span v-if="loading[e.id]" class="detail-loading">加载中…</span>
                <template v-else>
                  <pre v-if="detailCache[e.id]" class="detail-text">{{ detailCache[e.id] }}</pre>
                  <span v-else class="detail-empty">（无更多细节）</span>
                </template>
              </div>
            </div>
          </template>
        </div>

        <div v-else class="group-empty">暂无条目</div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.blackboard-panel {
  display: flex;
  flex-direction: column;
  height: 100%;
  background: var(--bg-primary);
  border-left: 1px solid var(--border-subtle);
}

.bb-header {
  display: flex;
  align-items: center;
  gap: var(--space-sm);
  padding: var(--space-md) var(--space-lg);
  border-bottom: 1px solid var(--border-subtle);
  min-height: 48px;
}
.bb-icon { font-size: 16px; }
.bb-title { font-size: var(--font-lg); font-weight: 600; color: var(--text-primary); }
.bb-subtitle { font-size: var(--font-xs); color: var(--text-muted); margin-left: auto; }

/* 条目流主体 */
.bb-body {
  flex: 1;
  overflow-y: auto;
  padding: var(--space-sm) var(--space-md);
}

.bb-group { margin-bottom: var(--space-lg); }

.group-head {
  display: flex;
  align-items: center;
  gap: var(--space-xs);
  padding: var(--space-xs) 0;
  position: sticky;
  top: 0;
  background: var(--bg-primary);
  z-index: 1;
}
.group-icon { font-size: 14px; }
.group-title { font-size: var(--font-base); font-weight: 600; color: var(--text-primary); }
.group-count {
  font-size: 10px;
  color: var(--text-muted);
  background: var(--bg-tertiary);
  border-radius: 10px;
  padding: 0 6px;
  min-width: 16px;
  text-align: center;
}
.history-toggle {
  margin-left: auto;
  font-size: 10px;
  color: var(--text-muted);
  background: transparent;
  padding: 2px 6px;
  border-radius: var(--radius-sm);
}
.history-toggle:hover { color: var(--text-primary); background: var(--bg-hover); }

.entry-list { display: flex; flex-direction: column; gap: var(--space-xs); }

.entry-card {
  background: var(--bg-secondary);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  padding: var(--space-sm) var(--space-md);
  cursor: pointer;
  transition: border-color .15s;
}
.entry-card:hover { border-color: var(--border-default, var(--text-muted)); }
.entry-card.superseded { opacity: .5; }

.entry-top { display: flex; align-items: center; gap: var(--space-sm); }
.entry-key {
  font-size: var(--font-sm);
  font-weight: 600;
  color: var(--text-accent, var(--text-primary));
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.entry-time { font-size: 10px; color: var(--text-muted); margin-left: auto; flex-shrink: 0; }

.entry-summary {
  font-size: var(--font-sm);
  line-height: 1.5;
  color: var(--text-primary);
  margin: 3px 0;
}

.entry-meta {
  display: flex;
  align-items: center;
  gap: var(--space-sm);
  font-size: 10px;
  color: var(--text-muted);
}
.entry-id { margin-left: auto; }
.superseded-tag { margin-left: auto; color: var(--status-warning, var(--text-muted)); }

.entry-detail {
  margin-top: var(--space-sm);
  padding-top: var(--space-sm);
  border-top: 1px dashed var(--border-subtle);
}
.detail-text {
  font-family: var(--font-mono);
  font-size: var(--font-xs);
  white-space: pre-wrap;
  word-break: break-word;
  color: var(--text-secondary);
  margin: 0;
}
.detail-loading, .detail-empty { font-size: var(--font-xs); color: var(--text-muted); }

.group-empty {
  font-size: var(--font-xs);
  color: var(--text-muted);
  padding: var(--space-xs) 0 var(--space-sm);
}
</style>
