<script setup lang="ts">
import { ref, nextTick, watch, computed } from 'vue'
import { fileApi, fileUrl } from '../api'
import type { ExecutionSnapshot } from '../composables/useProjectSocket'
import {
  failureHint,
  groupFailuresByMessage,
  summarizeMessageFailures,
  type MessageFailureSummary,
} from '../composables/messageFailures'
import LeaderRunCard from './LeaderRunCard.vue'
import LiveActivityStrip from './LiveActivityStrip.vue'
import MessageFailurePanel from './MessageFailurePanel.vue'

const props = withDefaults(defineProps<{
  messages: any[]
  connected: boolean
  chatMode: 'group' | 'direct'
  activeAgent: string
  agents: any[]
  projectId: string
  executions: Record<string, ExecutionSnapshot>
  retrying?: string[]
}>(), {
  retrying: () => [],
})

const emit = defineEmits<{
  send: [content: string, attachments: any[]]
  directSend: [agentId: string, content: string, attachments: any[]]
  retry: [executionId: string]
  resend: [msg: any]
}>()

const MAX_FILE_BYTES = 100 * 1024 * 1024

const inputText = ref('')
const messagesContainer = ref<HTMLElement | null>(null)
const isComposing = ref(false)
const fileInput = ref<HTMLInputElement | null>(null)
const dragActive = ref(false)
const uploading = ref(false)
const uploadError = ref('')
let dragDepth = 0

const agentColors: Record<string, string> = {
  product_manager: '#d2a8ff',
  planner: '#7ee787',
  architect: '#79c0ff',
  designer: '#ffa657',
  developer: '#a5d6ff',
  reviewer: '#ffa198',
}

const currentTitle = computed(() => {
  if (props.chatMode === 'group') {
    const leader = props.agents[0]
    return leader ? `${leader.avatar || '🧑‍💼'} ${leader.name}` : '项目 Leader'
  }
  const agent = props.agents.find(a => a.id === props.activeAgent)
  return agent ? `${agent.avatar} ${agent.name}` : '对话'
})

function scrollToBottom() {
  nextTick(() => {
    if (messagesContainer.value) {
      messagesContainer.value.scrollTop = messagesContainer.value.scrollHeight
    }
  })
}

watch(() => props.messages.length, scrollToBottom)

function timeValue(value: string | null | undefined): number {
  if (!value) return 0
  const parsed = new Date(value).getTime()
  return Number.isNaN(parsed) ? 0 : parsed
}

const backgroundActive = computed(() =>
  Object.values(props.executions)
    .filter(e => (e.status === 'queued' || e.status === 'running') && !e.message_id)
    .sort((a, b) => timeValue(a.created_at) - timeValue(b.created_at)),
)

const executionsByMessage = computed<Record<string, ExecutionSnapshot[]>>(() => {
  const map: Record<string, ExecutionSnapshot[]> = {}
  for (const exec of Object.values(props.executions)) {
    if (!exec.message_id) continue
    if (exec.status === 'failed' || exec.status === 'cancelled') continue
    const list = map[exec.message_id] || (map[exec.message_id] = [])
    list.push(exec)
  }
  for (const list of Object.values(map)) {
    list.sort((a, b) => timeValue(a.created_at) - timeValue(b.created_at))
  }
  return map
})

function executionsForMessage(messageId: string): ExecutionSnapshot[] {
  return executionsByMessage.value[messageId] || []
}

const activeSignature = computed(() =>
  Object.values(props.executions)
    .filter(e => e.status === 'queued' || e.status === 'running')
    .map(e => `${e.execution_id}:${e.status}:${e.stage}:${e.steps.length}:${e.draft.length}`)
    .join('|'),
)

watch(activeSignature, () => {
  const el = messagesContainer.value
  if (!el) return
  const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 80
  if (nearBottom) scrollToBottom()
})

function isRetrying(executionId: string): boolean {
  return Boolean(executionId) && props.retrying.includes(executionId)
}

function metaText(meta: Record<string, unknown> | null | undefined, key: string): string {
  if (!meta) return ''
  const value = meta[key]
  return typeof value === 'string' ? value : ''
}

function executionsForFailure(meta: Record<string, unknown> | null | undefined): ExecutionSnapshot[] {
  if (!meta) return []
  const messageId = metaText(meta, 'message_id')
  const clientMessageId = metaText(meta, 'client_message_id')
  return Object.values(props.executions).filter(exec =>
    (messageId && exec.message_id === messageId)
    || (clientMessageId && exec.client_message_id === clientMessageId))
}

function failureRetrying(meta: Record<string, unknown> | null | undefined): boolean {
  if (!meta) return false
  if (isRetrying(metaText(meta, 'execution_id'))) return true
  return executionsForFailure(meta).some(e => e.status === 'queued' || e.status === 'running')
}

function failureResolved(meta: Record<string, unknown> | null | undefined): boolean {
  if (meta && meta.resolved === true) return true
  return executionsForFailure(meta).some(e => e.status === 'succeeded')
}

function onRetryClick(meta: Record<string, unknown> | null | undefined) {
  const executionId = metaText(meta, 'execution_id')
  if (!executionId || failureRetrying(meta) || failureResolved(meta)) return
  emit('retry', executionId)
}

const failureGrouping = computed(() => groupFailuresByMessage(props.messages))

const failureSummaries = computed<Record<string, MessageFailureSummary>>(() => {
  const result: Record<string, MessageFailureSummary> = {}
  for (const msg of props.messages) {
    if (msg.role !== 'user' || !msg.id) continue
    const summary = summarizeMessageFailures(
      msg,
      failureGrouping.value.byMessage[msg.id],
      props.executions,
      props.retrying,
    )
    if (summary) result[msg.id] = summary
  }
  return result
})

function isAttachedFailure(msg: { id?: string } | null | undefined): boolean {
  if (!msg?.id) return false
  return failureGrouping.value.attachedIds.has(String(msg.id))
}

function orphanFailureHint(meta: Record<string, unknown> | null | undefined): string {
  if (!meta) return ''
  return failureHint(metaText(meta, 'error'), metaText(meta, 'hint'))
}

function onSummaryRetry(messageId: string) {
  const summary = failureSummaries.value[messageId]
  if (!summary || !summary.canRetry || summary.retrying) return
  emit('retry', summary.retryExecutionId)
}

function handleSend() {
  const content = inputText.value.trim()
  if (!content || !props.connected) return

  if (props.chatMode === 'direct') {
    emit('directSend', props.activeAgent, content, [])
  } else {
    emit('send', content, [])
  }
  inputText.value = ''
}

async function uploadFiles(files: FileList | File[]) {
  const list = Array.from(files)
  if (!list.length || !props.connected) return
  uploadError.value = ''
  const accepted: any[] = []
  uploading.value = true
  try {
    for (const file of list) {
      if (file.size > MAX_FILE_BYTES) {
        uploadError.value = `单个文件不能超过 100MB：${file.name}`
        continue
      }
      try {
        const result = await fileApi.upload(props.projectId, file)
        accepted.push(result.file)
      } catch (e: any) {
        uploadError.value = e?.message || `上传失败：${file.name}`
      }
    }
  } finally {
    uploading.value = false
  }
  if (accepted.length) {
    const caption = inputText.value.trim()
    if (props.chatMode === 'direct') {
      emit('directSend', props.activeAgent, caption, accepted)
    } else {
      emit('send', caption, accepted)
    }
    inputText.value = ''
  }
}

function triggerFilePick() {
  fileInput.value?.click()
}

async function onFilePick(e: Event) {
  const input = e.target as HTMLInputElement
  if (input.files?.length) await uploadFiles(input.files)
  input.value = ''
}

function onDragEnter(e: DragEvent) {
  e.preventDefault()
  dragDepth += 1
  dragActive.value = true
}

function onDragLeave(e: DragEvent) {
  e.preventDefault()
  dragDepth = Math.max(0, dragDepth - 1)
  if (dragDepth === 0) dragActive.value = false
}

function onDragOver(e: DragEvent) {
  e.preventDefault()
}

async function onDrop(e: DragEvent) {
  e.preventDefault()
  dragDepth = 0
  dragActive.value = false
  if (e.dataTransfer?.files?.length) await uploadFiles(e.dataTransfer.files)
}

function formatSize(size: number) {
  if (!size) return '0 B'
  if (size < 1024) return `${size} B`
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`
  return `${(size / 1024 / 1024).toFixed(1)} MB`
}

function attachmentUrl(file: any) {
  return fileUrl(props.projectId, file.path)
}

function handleKeydown(e: KeyboardEvent) {
  if (e.key === 'Enter' && !e.shiftKey && !isComposing.value) {
    e.preventDefault()
    handleSend()
  }
}

function formatTime(ts: string) {
  if (!ts) return ''
  const d = new Date(ts)
  return `${d.getHours().toString().padStart(2, '0')}:${d.getMinutes().toString().padStart(2, '0')}`
}

function getColor(agentId: string) {
  return agentColors[agentId] || '#58a6ff'
}

function renderMarkdown(text: string) {
  // 简单的 markdown 渲染
  let html = text
    // 代码块
    .replace(/```(\w*)\n([\s\S]*?)```/g, '<pre class="code-block"><code>$2</code></pre>')
    // 行内代码
    .replace(/`([^`]+)`/g, '<code class="inline-code">$1</code>')
    // 标题
    .replace(/^### (.+)$/gm, '<h4>$1</h4>')
    .replace(/^## (.+)$/gm, '<h3>$1</h3>')
    .replace(/^# (.+)$/gm, '<h2>$1</h2>')
    // 粗体
    .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
    // 列表
    .replace(/^- (.+)$/gm, '<li>$1</li>')
    .replace(/^(\d+)\. (.+)$/gm, '<li>$2</li>')
    // 表格行
    .replace(/^\|(.+)\|$/gm, (_match, content) => {
      if (content.match(/^[\s\-|]+$/)) return ''
      const cells = content.split('|').map((c: string) => c.trim())
      return '<tr>' + cells.map((c: string) => `<td>${c}</td>`).join('') + '</tr>'
    })
    // 换行
    .replace(/\n\n/g, '</p><p>')
    .replace(/\n/g, '<br>')

  return `<p>${html}</p>`
}
</script>

<template>
  <div
    class="chat-panel"
    :class="{ dragging: dragActive }"
    @dragenter="onDragEnter"
    @dragleave="onDragLeave"
    @dragover="onDragOver"
    @drop="onDrop"
  >
    <div v-if="dragActive" class="drop-overlay">松开以上传文件（单个文件不超过 100MB）</div>
    <!-- 头部 -->
    <div class="chat-header">
      <div class="header-left">
        <span class="header-title">{{ currentTitle }}</span>
        <span v-if="chatMode === 'group'" class="header-badge">Leader</span>
      </div>
      <div class="header-right">
        <span class="connection-status" :class="{ online: connected }">
          <span class="dot"></span>
          {{ connected ? '已连接' : '未连接' }}
        </span>
      </div>
    </div>

    <!-- 后台活跃执行活动条 -->
    <LiveActivityStrip :executions="backgroundActive" />

    <!-- 消息列表 -->
    <div class="messages" ref="messagesContainer">
      <div v-if="messages.length === 0" class="empty-state">
        <div class="empty-icon">💬</div>
        <div class="empty-title">{{ chatMode === 'group' ? '与 Leader 对话' : '开始对话' }}</div>
        <div class="empty-desc">
          {{ chatMode === 'group'
            ? '说明项目目标，Leader 会拆解任务、组织成员并汇报进展'
            : `与${currentTitle}直接沟通`
          }}
        </div>
      </div>

      <template v-for="(msg, idx) in messages" :key="msg.id">
        <!-- 时间分割线 -->
        <div v-if="idx === 0 || (msg.timestamp && messages[idx-1].timestamp && new Date(msg.timestamp).toDateString() !== new Date(messages[idx-1].timestamp).toDateString())" class="time-divider">
          <span>{{ new Date(msg.timestamp).toLocaleDateString('zh-CN', { month: 'long', day: 'numeric' }) }}</span>
        </div>

        <!-- 系统消息 -->
        <template v-if="msg.role === 'system'">
          <template v-if="msg.meta?.kind === 'execution_failure'">
            <!-- 已归属到用户消息的失败提示在消息下方统一展示；这里只兜底旧数据或找不到原消息的情况 -->
            <div v-if="!isAttachedFailure(msg)" class="failure-card" role="alert">
              <div class="failure-body">
                <span class="failure-icon" aria-hidden="true">⚠️</span>
                <div class="failure-content">
                  <span class="failure-text">{{ msg.content }}</span>
                  <span v-if="orphanFailureHint(msg.meta)" class="failure-hint">{{ orphanFailureHint(msg.meta) }}</span>
                </div>
              </div>
              <button
                v-if="msg.meta.retryable && !failureResolved(msg.meta)"
                type="button"
                class="retry-btn"
                :disabled="failureRetrying(msg.meta)"
                @click="onRetryClick(msg.meta)"
              >{{ failureRetrying(msg.meta) ? '重试中…' : '重试' }}</button>
              <span v-else-if="failureResolved(msg.meta)" class="retry-done">已重新处理</span>
            </div>
          </template>
          <div v-else class="system-msg">
            <span class="system-text">{{ msg.content }}</span>
          </div>
        </template>

        <!-- 用户消息 -->
        <template v-else-if="msg.role === 'user'">
          <div class="message user-msg">
            <div class="msg-avatar user-avatar">
              <span>你</span>
            </div>
            <div class="msg-body">
              <div class="msg-meta">
                <span class="msg-sender">你</span>
                <span class="msg-time">{{ formatTime(msg.timestamp) }}</span>
              </div>
              <div class="msg-bubble user-bubble">
                <div v-if="msg.content" class="msg-text">{{ msg.content }}</div>
                <div v-if="msg.attachments?.length" class="msg-files">
                  <a
                    v-for="file in msg.attachments"
                    :key="file.path"
                    class="file-card"
                    :href="attachmentUrl(file)"
                    download
                  >
                    <span class="file-icon">📎</span>
                    <span class="file-name">{{ file.name }}</span>
                    <span class="file-size">{{ formatSize(file.size) }}</span>
                  </a>
                </div>
              </div>
              <div v-if="msg._local && msg._status === 'sending'" class="local-status">发送中…</div>
              <div v-else-if="msg._local && msg._status === 'failed'" class="local-status failed">
                <span :title="msg._error || ''">未送达</span>
                <button type="button" class="resend-btn" @click="emit('resend', msg)">重新发送</button>
              </div>
            </div>
          </div>
          <div v-if="executionsForMessage(msg.id).length" class="run-cards">
            <LeaderRunCard
              v-for="exec in executionsForMessage(msg.id)"
              :key="exec.execution_id"
              :execution="exec"
            />
          </div>
          <MessageFailurePanel
            v-if="failureSummaries[msg.id]"
            :summary="failureSummaries[msg.id]"
            @retry="onSummaryRetry(msg.id)"
          />
        </template>

        <!-- 智能体消息 -->
        <div v-else class="message agent-msg">
          <div class="msg-avatar" :style="{ background: getColor(msg.agent_id) + '20', color: getColor(msg.agent_id) }">
            {{ msg.avatar || '👤' }}
          </div>
          <div class="msg-body">
            <div class="msg-meta">
              <span class="msg-sender" :style="{ color: getColor(msg.agent_id) }">{{ msg.agent_name || msg.agent_id }}</span>
              <span v-if="msg.chat_type === 'group'" class="msg-badge">群聊</span>
              <span class="msg-time">{{ formatTime(msg.timestamp) }}</span>
            </div>
            <div class="msg-bubble agent-bubble">
              <div v-if="msg.content" class="msg-text" v-html="renderMarkdown(msg.content)"></div>
              <div v-if="msg.attachments?.length" class="msg-files">
                <a
                  v-for="file in msg.attachments"
                  :key="file.path"
                  class="file-card"
                  :href="attachmentUrl(file)"
                  download
                >
                  <span class="file-icon">📎</span>
                  <span class="file-name">{{ file.name }}</span>
                  <span class="file-size">{{ formatSize(file.size) }}</span>
                </a>
              </div>
            </div>
          </div>
        </div>
      </template>
    </div>

    <!-- 输入区域 -->
    <div class="input-area">
      <div v-if="uploading || uploadError" class="upload-status">
        <span v-if="uploading">正在上传…</span>
        <span v-if="uploadError" class="upload-error">{{ uploadError }}</span>
      </div>
      <div class="input-row">
        <button
          class="attach-btn"
          title="上传文件（可拖入，单个不超过 100MB）"
          @click="triggerFilePick"
          :disabled="!connected || uploading"
        >📎</button>
        <input ref="fileInput" type="file" multiple class="file-input" @change="onFilePick" />
        <textarea
          v-model="inputText"
          :placeholder="chatMode === 'group' ? '输入项目需求，或拖入文件...' : `对${currentTitle}说...`"
          rows="1"
          @keydown="handleKeydown"
          @compositionstart="isComposing = true"
          @compositionend="isComposing = false"
          :disabled="!connected"
        ></textarea>
        <button class="send-btn" @click="handleSend" :disabled="!connected || !inputText.trim() || uploading">
          <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <path d="M22 2L11 13M22 2L15 22L11 13M22 2L2 9L11 13"/>
          </svg>
        </button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.chat-panel {
  display: flex;
  flex-direction: column;
  height: 100%;
  background: var(--bg-base);
}

/* 头部 */
.chat-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: var(--space-md) var(--space-xl);
  border-bottom: 1px solid var(--border-subtle);
  background: var(--bg-primary);
  min-height: 48px;
}

.header-left {
  display: flex;
  align-items: center;
  gap: var(--space-sm);
}

.header-title {
  font-size: var(--font-lg);
  font-weight: 600;
  color: var(--text-primary);
}

.header-badge {
  font-size: var(--font-xs);
  padding: 1px 6px;
  background: var(--bg-tertiary);
  color: var(--text-secondary);
  border-radius: 10px;
}

.connection-status {
  display: flex;
  align-items: center;
  gap: 4px;
  font-size: var(--font-xs);
  color: var(--text-muted);
}

.connection-status .dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--status-error);
}

.connection-status.online .dot {
  background: var(--accent-green);
}

/* 消息列表 */
.messages {
  flex: 1;
  overflow-y: auto;
  padding: var(--space-lg);
  display: flex;
  flex-direction: column;
  gap: var(--space-md);
}

.empty-state {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  height: 100%;
  color: var(--text-muted);
  gap: var(--space-sm);
}

.empty-icon { font-size: 48px; opacity: 0.5; }
.empty-title { font-size: var(--font-xl); color: var(--text-secondary); }
.empty-desc { font-size: var(--font-sm); }

.time-divider {
  display: flex;
  align-items: center;
  gap: var(--space-md);
  color: var(--text-muted);
  font-size: var(--font-xs);
  margin: var(--space-sm) 0;
}

.time-divider::before,
.time-divider::after {
  content: '';
  flex: 1;
  height: 1px;
  background: var(--border-subtle);
}

.system-msg {
  text-align: center;
  padding: var(--space-sm) 0;
}

.system-text {
  font-size: var(--font-sm);
  color: var(--text-muted);
  background: var(--bg-tertiary);
  padding: 2px 12px;
  border-radius: 10px;
}

/* 消息样式 */
.message {
  display: flex;
  gap: var(--space-md);
  max-width: 85%;
}

.user-msg {
  flex-direction: row-reverse;
  align-self: flex-end;
}

.agent-msg {
  align-self: flex-start;
}

.msg-avatar {
  width: 36px;
  height: 36px;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 16px;
  border-radius: var(--radius-lg);
  flex-shrink: 0;
  background: var(--bg-tertiary);
}

.user-avatar {
  background: var(--accent-blue) !important;
  color: #fff !important;
  font-size: var(--font-sm);
  font-weight: 600;
}

.msg-body {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.msg-meta {
  display: flex;
  align-items: center;
  gap: var(--space-sm);
  font-size: var(--font-xs);
}

.msg-sender {
  font-weight: 600;
  color: var(--text-secondary);
}

.msg-badge {
  font-size: 10px;
  padding: 0 4px;
  background: var(--bg-tertiary);
  color: var(--text-muted);
  border-radius: 3px;
}

.msg-time {
  color: var(--text-muted);
}

.msg-bubble {
  padding: var(--space-sm) var(--space-md);
  border-radius: var(--radius-lg);
  line-height: 1.6;
  word-break: break-word;
}

.user-bubble {
  background: var(--accent-blue);
  color: #fff;
  border-bottom-right-radius: var(--radius-sm);
}

.agent-bubble {
  background: var(--bg-secondary);
  border: 1px solid var(--border-subtle);
  border-bottom-left-radius: var(--radius-sm);
}

.msg-text {
  font-size: var(--font-base);
}

.msg-text :deep(h2) {
  font-size: var(--font-xl);
  margin: var(--space-sm) 0;
  color: var(--text-primary);
}

.msg-text :deep(h3) {
  font-size: var(--font-lg);
  margin: var(--space-sm) 0;
  color: var(--text-primary);
}

.msg-text :deep(h4) {
  font-size: var(--font-base);
  margin: var(--space-xs) 0;
  color: var(--text-primary);
}

.msg-text :deep(strong) {
  color: var(--text-primary);
  font-weight: 600;
}

.msg-text :deep(li) {
  margin-left: var(--space-lg);
  margin-bottom: 2px;
}

.msg-text :deep(.code-block) {
  background: var(--bg-base);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  padding: var(--space-md);
  margin: var(--space-sm) 0;
  overflow-x: auto;
  font-family: var(--font-mono);
  font-size: var(--font-sm);
}

.msg-text :deep(.inline-code) {
  background: var(--bg-base);
  padding: 1px 4px;
  border-radius: 3px;
  font-family: var(--font-mono);
  font-size: 0.9em;
}

.msg-text :deep(td) {
  padding: 2px 8px;
  border-bottom: 1px solid var(--border-subtle);
}

.msg-text :deep(tr:first-child td) {
  font-weight: 600;
  color: var(--text-primary);
}

/* 执行失败卡片 */
.failure-card {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--space-md);
  align-self: center;
  max-width: 85%;
  padding: 10px 12px;
  border-radius: var(--radius-lg);
  background: rgba(248, 81, 73, 0.1);
  border: 1px solid rgba(248, 81, 73, 0.35);
  color: var(--text-primary);
  font-size: var(--font-sm);
}

.failure-body {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  min-width: 0;
}

.failure-icon {
  flex-shrink: 0;
}

.failure-content {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}

.failure-text {
  line-height: 1.5;
  word-break: break-word;
}

.failure-hint {
  line-height: 1.5;
  color: #f0d0ce;
  word-break: break-word;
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

.retry-done {
  flex-shrink: 0;
  color: var(--text-secondary);
  font-size: var(--font-xs);
}

/* 用户消息下方的执行过程卡片 */
.run-cards {
  display: flex;
  flex-direction: column;
  gap: 6px;
  align-self: flex-end;
  margin-right: 48px;
  width: 100%;
  max-width: min(560px, 78%);
}

/* 本地乐观消息状态 */
.local-status {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 6px;
  font-size: var(--font-xs);
  color: var(--text-secondary);
  margin-top: 2px;
}

.local-status.failed {
  color: var(--status-error);
}

.resend-btn {
  background: var(--bg-tertiary);
  color: var(--text-accent);
  font-size: var(--font-xs);
  padding: 2px 8px;
  border-radius: var(--radius-sm);
}

.resend-btn:hover {
  background: var(--bg-elevated);
}

/* 输入区域 */
.input-area {
  border-top: 1px solid var(--border-subtle);
  background: var(--bg-primary);
}

.input-toolbar {
  display: flex;
  gap: var(--space-sm);
  padding: var(--space-sm) var(--space-lg) 0;
}

.toolbar-btn {
  font-size: var(--font-xs);
  padding: 3px 10px;
  background: var(--bg-tertiary);
  color: var(--text-secondary);
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-primary);
}

.toolbar-btn:hover:not(:disabled) {
  background: var(--bg-elevated);
  color: var(--text-primary);
}

.input-row {
  display: flex;
  gap: var(--space-sm);
  padding: var(--space-md) var(--space-lg);
  align-items: flex-end;
}

.input-row textarea {
  flex: 1;
  resize: none;
  background: var(--bg-input);
  border: 1px solid var(--border-primary);
  border-radius: var(--radius-lg);
  padding: var(--space-sm) var(--space-md);
  font-size: var(--font-base);
  color: var(--text-primary);
  line-height: 1.4;
  min-height: 36px;
  max-height: 120px;
}

.input-row textarea:focus {
  border-color: var(--border-accent);
  box-shadow: 0 0 0 2px rgba(56, 139, 253, 0.15);
}

.send-btn {
  width: 36px;
  height: 36px;
  display: flex;
  align-items: center;
  justify-content: center;
  background: var(--accent-blue);
  color: #fff;
  border-radius: var(--radius-lg);
  padding: 0;
  flex-shrink: 0;
  transition: all var(--transition-fast);
}

.send-btn:hover:not(:disabled) {
  background: #4d9bff;
  transform: scale(1.05);
}

.send-btn:disabled {
  background: var(--bg-tertiary);
  color: var(--text-muted);
}

/* 拖入上传与文件卡片 */
.chat-panel {
  position: relative;
}

.drop-overlay {
  position: absolute;
  inset: 0;
  z-index: 20;
  display: flex;
  align-items: center;
  justify-content: center;
  background: rgba(56, 139, 253, 0.12);
  border: 2px dashed var(--accent-blue);
  border-radius: var(--radius-lg);
  color: var(--accent-blue);
  font-size: var(--font-lg);
  pointer-events: none;
}

.upload-status {
  display: flex;
  gap: var(--space-md);
  padding: var(--space-sm) var(--space-lg) 0;
  font-size: var(--font-xs);
  color: var(--text-muted);
}

.upload-error {
  color: var(--status-error);
}

.attach-btn {
  width: 36px;
  height: 36px;
  flex-shrink: 0;
  background: var(--bg-tertiary);
  border-radius: var(--radius-lg);
  font-size: 16px;
}

.attach-btn:hover:not(:disabled) {
  background: var(--bg-elevated);
}

.attach-btn:disabled {
  opacity: 0.5;
}

.file-input {
  display: none;
}

.msg-files {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-top: var(--space-sm);
}

.file-card {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 10px;
  border-radius: var(--radius-md);
  background: var(--bg-base);
  border: 1px solid var(--border-subtle);
  color: var(--text-primary);
  text-decoration: none;
  font-size: var(--font-sm);
}

.file-card:hover {
  border-color: var(--border-accent);
}

.user-bubble .file-card {
  background: rgba(255, 255, 255, 0.16);
  border-color: rgba(255, 255, 255, 0.25);
  color: #fff;
}

.file-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 220px;
}

.file-size {
  color: var(--text-muted);
  font-size: var(--font-xs);
  flex-shrink: 0;
}

.user-bubble .file-size {
  color: rgba(255, 255, 255, 0.75);
}
</style>
