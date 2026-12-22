<script setup lang="ts">
import { ref, nextTick, watch, computed } from 'vue'
import { fileApi, fileUrl } from '../api'
import type { ExecutionSnapshot } from '../composables/useProjectSocket'
import {
  groupFailuresByMessage,
  summarizeMessageFailures,
  type MessageFailureSummary,
} from '../composables/messageFailures'
import RunCard from './RunCard.vue'
import LiveActivityStrip from './LiveActivityStrip.vue'
import MessageFailurePanel from './MessageFailurePanel.vue'

const props = withDefaults(defineProps<{
  messages: any[]
  connected: boolean
  title?: string
  projectId: string
  executions: Record<string, ExecutionSnapshot>
  retrying?: string[]
}>(), {
  title: '公司',
  retrying: () => [],
})

const emit = defineEmits<{
  send: [content: string, attachments: any[]]
  retry: [executionId: string]
  resend: [msg: any]
}>()

const MAX_FILE_BYTES = 100 * 1024 * 1024

interface UploadedFile {
  name: string
  size: number
  path: string
  mime?: string
}

interface PendingFile {
  id: number
  name: string
  size: number
  uploading: boolean
  error: string
  file: UploadedFile | null
}

const inputText = ref('')
const messagesContainer = ref<HTMLElement | null>(null)
const isComposing = ref(false)
const fileInput = ref<HTMLInputElement | null>(null)
const dragActive = ref(false)
const pendingFiles = ref<PendingFile[]>([])
const uploadError = ref('')
let dragDepth = 0
let pendingSeq = 0

const uploading = computed(() => pendingFiles.value.some(item => item.uploading))
const readyFiles = computed(() =>
  pendingFiles.value.filter(item => !item.uploading && !item.error && item.file))
const canSend = computed(() =>
  props.connected
  && !uploading.value
  && (inputText.value.trim().length > 0 || readyFiles.value.length > 0))

const currentTitle = computed(() => props.title || '公司')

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

function onSummaryRetry(messageId: string) {
  const summary = failureSummaries.value[messageId]
  if (!summary || !summary.canRetry || summary.retrying) return
  emit('retry', summary.retryExecutionId)
}

function handleSend() {
  if (!canSend.value) return
  const content = inputText.value.trim()
  const files = readyFiles.value.map(item => item.file).filter(Boolean)
  if (!content && !files.length) return

  emit('send', content, files)
  inputText.value = ''
  pendingFiles.value = []
  uploadError.value = ''
}

function patchPending(id: number, patch: Partial<PendingFile>) {
  pendingFiles.value = pendingFiles.value.map(item =>
    item.id === id ? { ...item, ...patch } : item)
}

function removePending(id: number) {
  pendingFiles.value = pendingFiles.value.filter(item => item.id !== id)
}

async function uploadFiles(files: FileList | File[]) {
  const list = Array.from(files)
  if (!list.length || !props.connected) return
  uploadError.value = ''
  const jobs: Promise<void>[] = []
  for (const file of list) {
    if (file.size > MAX_FILE_BYTES) {
      uploadError.value = `单个文件不能超过 100MB：${file.name}`
      continue
    }
    const id = ++pendingSeq
    pendingFiles.value.push({
      id, name: file.name, size: file.size, uploading: true, error: '', file: null,
    })
    jobs.push((async () => {
      try {
        const result = await fileApi.upload(props.projectId, file)
        patchPending(id, { uploading: false, file: result.file })
      } catch (e: any) {
        patchPending(id, { uploading: false, error: e?.message || '上传失败' })
        uploadError.value = `上传失败：${file.name}`
      }
    })())
  }
  await Promise.all(jobs)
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
    <div v-if="dragActive" class="drop-overlay">松开以添加文件（单个文件不超过 100MB）</div>
    <!-- 头部 -->
    <div class="chat-header">
      <div class="header-left">
        <span class="header-title">{{ currentTitle }}</span>
        <span class="header-badge">公司</span>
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
        <div class="empty-title">向公司提交工作</div>
        <div class="empty-desc">上传音频等文件或说明工作需求，公司会按流程处理并交付结果</div>
      </div>

      <template v-for="(msg, idx) in messages" :key="msg.id">
        <!-- 时间分割线 -->
        <div v-if="idx === 0 || (msg.timestamp && messages[idx-1].timestamp && new Date(msg.timestamp).toDateString() !== new Date(messages[idx-1].timestamp).toDateString())" class="time-divider">
          <span>{{ new Date(msg.timestamp).toLocaleDateString('zh-CN', { month: 'long', day: 'numeric' }) }}</span>
        </div>

        <!-- 系统消息：失败提示统一显示在所属用户消息下方，不单独渲染 -->
        <template v-if="msg.role === 'system'">
          <div v-if="msg.meta?.kind !== 'execution_failure'" class="system-msg">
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
            <RunCard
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

        <!-- 公司回复 -->
        <div v-else class="message company-msg">
          <div class="msg-avatar company-avatar">🏢</div>
          <div class="msg-body">
            <div class="msg-meta">
              <span class="msg-sender">{{ currentTitle }}</span>
              <span class="msg-time">{{ formatTime(msg.timestamp) }}</span>
            </div>
            <div class="msg-bubble company-bubble">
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
      <div v-if="pendingFiles.length" class="pending-files">
        <div
          v-for="file in pendingFiles"
          :key="file.id"
          class="pending-file"
          :class="{ error: !!file.error }"
        >
          <span class="file-icon">📎</span>
          <span class="pending-name">{{ file.name }}</span>
          <span class="pending-size">{{ formatSize(file.size) }}</span>
          <span v-if="file.uploading" class="pending-state">上传中…</span>
          <span v-else-if="file.error" class="pending-state error" :title="file.error">上传失败</span>
          <button
            type="button"
            class="pending-remove"
            title="移除文件"
            aria-label="移除文件"
            :disabled="file.uploading"
            @click="removePending(file.id)"
          >×</button>
        </div>
      </div>
      <div v-if="uploadError" class="upload-status">
        <span class="upload-error">{{ uploadError }}</span>
      </div>
      <div class="input-row">
        <button
          class="attach-btn"
          title="添加文件（可拖入，单个不超过 100MB）"
          @click="triggerFilePick"
          :disabled="!connected"
        >📎</button>
        <input ref="fileInput" type="file" multiple class="file-input" @change="onFilePick" />
        <textarea
          v-model="inputText"
          :placeholder="pendingFiles.length ? '补充说明后点击发送...' : '添加音频等文件，或说明工作需求...'"
          rows="1"
          @keydown="handleKeydown"
          @compositionstart="isComposing = true"
          @compositionend="isComposing = false"
          :disabled="!connected"
        ></textarea>
        <button class="send-btn" @click="handleSend" :disabled="!canSend">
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

.company-msg {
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

.company-avatar {
  background: #1f6feb33;
  color: var(--accent-blue);
}

.company-bubble {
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

.pending-files {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-sm);
  padding: var(--space-sm) var(--space-lg) 0;
}

.pending-file {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 4px 8px;
  border-radius: var(--radius-md);
  background: var(--bg-tertiary);
  border: 1px solid var(--border-subtle);
  font-size: var(--font-xs);
  color: var(--text-primary);
}

.pending-file.error {
  border-color: rgba(248, 81, 73, 0.5);
}

.pending-name {
  max-width: 180px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.pending-size {
  color: var(--text-muted);
}

.pending-state {
  color: var(--text-muted);
}

.pending-state.error {
  color: var(--status-error);
}

.pending-remove {
  background: transparent;
  color: var(--text-muted);
  padding: 0 2px;
  font-size: 14px;
  line-height: 1;
}

.pending-remove:hover:not(:disabled) {
  color: var(--text-primary);
}

.pending-remove:disabled {
  opacity: 0.4;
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
