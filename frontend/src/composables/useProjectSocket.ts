import { ref, onUnmounted } from 'vue'

export interface WSMessage {
  type: string
  data: any
}

export interface ExecutionStep {
  id: number
  kind: 'thinking' | 'tool' | 'respond'
  name: string | null
  label: string
  status: 'running' | 'done' | 'failed' | 'cancelled'
  started_at: string
  finished_at: string | null
  duration_ms: number | null
  summary: string
  detail: string | null
  success: boolean | null
}

export type ExecutionStatus = 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled'

export interface ExecutionSnapshot {
  execution_id: string
  agent_id: string
  agent_name: string
  agent_avatar: string | null
  trigger_type: string
  message_id: string | null
  client_message_id: string | null
  task_id: string | null
  status: ExecutionStatus
  stage: string
  stage_text: string
  current_tool: string | null
  steps: ExecutionStep[]
  draft: string
  content: string
  error: string | null
  retryable: boolean
  created_at: string
  started_at: string | null
  finished_at: string | null
}

export interface ProductDesk {
  url: string
  status: string
  version: number
  updated_at: string | null
  error: string | null
}

export interface ChatMessageItem {
  id: string
  role: string
  content: string
  agent_id?: string | null
  agent_name?: string | null
  avatar?: string | null
  chat_type?: string
  meta?: Record<string, unknown> | null
  attachments?: unknown[]
  timestamp?: string
  _local?: boolean
  _status?: 'sending' | 'failed'
  _error?: string
  _agent_id?: string
}

export interface UseProjectSocketOptions {
  onExecutionFinished?: (exec: ExecutionSnapshot) => void
}

const MAX_EXECUTIONS = 200

function isTerminalStatus(status: string): boolean {
  return status === 'succeeded' || status === 'failed' || status === 'cancelled'
}

function executionTime(exec: ExecutionSnapshot): number {
  const raw = exec.finished_at || exec.created_at
  if (!raw) return 0
  const parsed = new Date(raw).getTime()
  return Number.isNaN(parsed) ? 0 : parsed
}

function metaString(meta: Record<string, unknown> | null | undefined, key: string): string {
  if (!meta || typeof meta !== 'object') return ''
  const value = meta[key]
  return typeof value === 'string' ? value : ''
}

function messageClientId(msg: ChatMessageItem): string {
  return metaString(msg.meta, 'client_message_id')
}

function generateClientMessageId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    try {
      return crypto.randomUUID()
    } catch { /* 退化到时间戳加随机串 */ }
  }
  return `${Date.now()}-${Math.random().toString(36).slice(2, 10)}`
}

/**
 * 项目级 WebSocket。连接 /ws/{projectId}，只接收该项目的实时更新。
 * 切换项目时先 disconnect 再以新 projectId connect，实现真正的项目重载。
 */
export function useProjectSocket(options: UseProjectSocketOptions = {}) {
  const connected = ref(false)
  const started = ref(false)
  const mode = ref('none')
  const agents = ref<any[]>([])
  // 黑板：按 block 分组的条目流视图 { tasks: {id,title,icon,entries:[]}, ... }
  const blackboard = ref<Record<string, any>>({})
  const chatHistory = ref<ChatMessageItem[]>([])
  const toolCalls = ref<any[]>([])
  const executions = ref<Record<string, ExecutionSnapshot>>({})
  const leaderState = ref('')
  const productInfo = ref<ProductDesk | null>(null)
  const finishedNotified = new Set<string>()

  let ws: WebSocket | null = null
  let reconnectTimer: ReturnType<typeof setTimeout> | null = null
  let currentProjectId: string | null = null

  function notifyFinishedIfNeeded(exec: ExecutionSnapshot) {
    if (!isTerminalStatus(exec.status)) return
    if (finishedNotified.has(exec.execution_id)) return
    finishedNotified.add(exec.execution_id)
    if (!options.onExecutionFinished) return
    try {
      options.onExecutionFinished(exec)
    } catch (e) {
      console.error('[WS] 执行完成回调错误:', e)
    }
  }

  function pruneExecutions() {
    const ids = Object.keys(executions.value)
    if (ids.length <= MAX_EXECUTIONS) return
    const removable = ids
      .filter(id => isTerminalStatus(executions.value[id].status))
      .sort((a, b) => executionTime(executions.value[a]) - executionTime(executions.value[b]))
    if (!removable.length) return
    const next = { ...executions.value }
    let count = ids.length
    for (const id of removable) {
      if (count <= MAX_EXECUTIONS) break
      delete next[id]
      finishedNotified.delete(id)
      count -= 1
    }
    executions.value = next
  }

  function handleChatMessage(incoming: ChatMessageItem) {
    const meta = incoming.meta
    const kind = metaString(meta, 'kind')
    const incomingClientId = metaString(meta, 'client_message_id')
    if (incoming.role === 'system' && kind === 'send_failed') {
      if (incomingClientId) {
        const target = chatHistory.value.find(item =>
          Boolean(item._local) && messageClientId(item) === incomingClientId)
        if (target) {
          target._status = 'failed'
          target._error = incoming.content || ''
          return
        }
      }
      // 找不到对应本地消息时按普通系统消息展示
    }
    if (chatHistory.value.some(item => item.id === incoming.id)) return
    if (incoming.role === 'user' && incomingClientId) {
      const index = chatHistory.value.findIndex(item =>
        Boolean(item._local) && messageClientId(item) === incomingClientId)
      if (index >= 0) {
        // 原位替换本地乐观消息，保持数组顺序
        chatHistory.value.splice(index, 1, incoming)
        return
      }
    }
    chatHistory.value.push(incoming)
  }

  function connect(projectId: string) {
    disconnect()
    currentProjectId = projectId
    const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:'
    ws = new WebSocket(`${protocol}//${location.host}/ws/${projectId}`)

    ws.onopen = () => { connected.value = true }
    ws.onclose = () => {
      connected.value = false
      // 断线时把还没确认送达的本地消息标为失败，避免重连后无提示地丢失
      for (const item of chatHistory.value) {
        if (item._local && item._status === 'sending') {
          item._status = 'failed'
          item._error = '连接中断，消息可能未送达'
        }
      }
      // 断线后让轮询得到的 Leader 状态立即接管顶部状态
      leaderState.value = ''
      // 仅在仍是当前项目时重连
      if (currentProjectId === projectId) {
        reconnectTimer = setTimeout(() => connect(projectId), 3000)
      }
    }
    ws.onerror = (e) => console.error('[WS] 错误:', e)
    ws.onmessage = (event) => {
      try {
        const msg: WSMessage = JSON.parse(event.data)
        switch (msg.type) {
          case 'init': {
            const data = msg.data || {}
            started.value = Boolean(data.started)
            mode.value = typeof data.mode === 'string' ? data.mode : 'none'
            agents.value = data.agents || []
            blackboard.value = data.blackboard || {}
            const serverMessages: ChatMessageItem[] = Array.isArray(data.chat_history)
              ? data.chat_history as ChatMessageItem[]
              : []
            const serverClientIds = new Set(
              serverMessages.map(messageClientId).filter(Boolean),
            )
            // 重连时保留服务端尚未回显的本地未送达消息，已确认的交给服务端历史
            const localMessages = chatHistory.value.filter(item =>
              Boolean(item._local)
              && (!messageClientId(item) || !serverClientIds.has(messageClientId(item))),
            )
            chatHistory.value = [...serverMessages, ...localMessages]
            leaderState.value = typeof data.leader_state === 'string' ? data.leader_state : ''
            const nextExecutions: Record<string, ExecutionSnapshot> = {}
            // 保留当前会话里已经完成的过程卡片，避免重连后“处理过程”突然消失
            for (const [id, exec] of Object.entries(executions.value)) {
              if (isTerminalStatus(exec.status)) nextExecutions[id] = exec
            }
            if (Array.isArray(data.executions)) {
              for (const item of data.executions as ExecutionSnapshot[]) {
                if (!item || typeof item.execution_id !== 'string' || !item.execution_id) continue
                nextExecutions[item.execution_id] = item
                if (isTerminalStatus(item.status)) finishedNotified.add(item.execution_id)
              }
            }
            executions.value = nextExecutions
            pruneExecutions()
            break
          }
          case 'chat': {
            const incoming = msg.data as ChatMessageItem | null
            if (incoming && incoming.id) handleChatMessage(incoming)
            break
          }
          case 'blackboard_update':
            // 全量刷新（会同步 superseded 折叠状态）
            blackboard.value = msg.data || {}
            break
          case 'bb_entry': {
            // 增量：新条目插到对应 block 组的最前面（去重）
            const entry = msg.data
            const group = entry && blackboard.value[entry.block]
            if (group && !group.entries.some((e: any) => e.id === entry.id)) {
              group.entries.unshift(entry)
            }
            break
          }
          case 'agent_status':
            agents.value = msg.data
            break
          case 'tool_call_start':
            toolCalls.value.push({ ...msg.data, status: 'running' })
            break
          case 'tool_call_done':
            toolCalls.value.push({ ...msg.data, status: 'done' })
            break
          case 'execution_update': {
            const snapshot = msg.data as ExecutionSnapshot | null
            if (!snapshot || !snapshot.execution_id) break
            const existing = executions.value[snapshot.execution_id]
            const merged: ExecutionSnapshot = existing
              ? {
                  ...existing,
                  ...snapshot,
                  steps: Array.isArray(snapshot.steps) ? snapshot.steps : existing.steps,
                }
              : {
                  ...snapshot,
                  steps: Array.isArray(snapshot.steps) ? snapshot.steps : [],
                }
            executions.value = { ...executions.value, [snapshot.execution_id]: merged }
            notifyFinishedIfNeeded(merged)
            pruneExecutions()
            break
          }
          case 'execution_delta': {
            const data = msg.data as { execution_id?: unknown; draft?: unknown } | null
            if (!data || typeof data.execution_id !== 'string') break
            const executionId = data.execution_id
            const existing = executions.value[executionId]
            if (!existing) break
            const draft = typeof data.draft === 'string' ? data.draft : ''
            executions.value = {
              ...executions.value,
              [executionId]: { ...existing, draft },
            }
            break
          }
          case 'leader_status': {
            const data = msg.data as { state?: unknown } | null
            leaderState.value = data && typeof data.state === 'string' ? data.state : ''
            break
          }
          case 'product_update': {
            const data = msg.data as Record<string, unknown> | null
            if (!data || typeof data !== 'object' || Array.isArray(data)) break
            productInfo.value = {
              url: typeof data.url === 'string' ? data.url : '',
              status: typeof data.status === 'string' ? data.status : '',
              version: typeof data.version === 'number' ? data.version : Number(data.version) || 0,
              updated_at: typeof data.updated_at === 'string' ? data.updated_at : null,
              error: typeof data.error === 'string' ? data.error : null,
            }
            break
          }
          default:
            break
        }
      } catch (e) {
        console.error('[WS] 解析错误:', e)
      }
    }
  }

  function send(data: any) {
    if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(data))
  }

  function sendGroupChat(content: string, attachments: any[] = []): string | null {
    if (!ws || ws.readyState !== WebSocket.OPEN) return null
    const clientMessageId = generateClientMessageId()
    const localMsg: ChatMessageItem = {
      id: 'local-' + clientMessageId,
      role: 'user',
      content,
      chat_type: 'group',
      attachments,
      meta: { client_message_id: clientMessageId },
      timestamp: new Date().toISOString(),
      _local: true,
      _status: 'sending',
      _error: '',
    }
    chatHistory.value.push(localMsg)
    send({ type: 'chat', content, attachments, client_message_id: clientMessageId })
    return clientMessageId
  }

  function resendLocalMessage(msg: ChatMessageItem): string | null {
    if (!msg || !msg._local || msg._status !== 'failed') return null
    if (!ws || ws.readyState !== WebSocket.OPEN) return null
    const clientMessageId = generateClientMessageId()
    const attachments = Array.isArray(msg.attachments) ? msg.attachments : []
    msg.meta = { client_message_id: clientMessageId }
    msg._status = 'sending'
    msg._error = ''
    if (msg._agent_id) {
      send({
        type: 'direct_chat', id_card: msg._agent_id, content: msg.content || '',
        attachments, client_message_id: clientMessageId,
      })
    } else {
      send({
        type: 'chat', content: msg.content || '', attachments,
        client_message_id: clientMessageId,
      })
    }
    return clientMessageId
  }

  function sendDirectChat(idCard: string, content: string, attachments: any[] = []): string | null {
    if (!ws || ws.readyState !== WebSocket.OPEN) return null
    const clientMessageId = generateClientMessageId()
    const localMsg: ChatMessageItem = {
      id: 'local-' + clientMessageId,
      role: 'user',
      content,
      chat_type: 'direct',
      attachments,
      meta: { client_message_id: clientMessageId },
      timestamp: new Date().toISOString(),
      _local: true,
      _status: 'sending',
      _error: '',
      _agent_id: idCard,
    }
    chatHistory.value.push(localMsg)
    send({
      type: 'direct_chat', id_card: idCard, content, attachments,
      client_message_id: clientMessageId,
    })
    return clientMessageId
  }

  function disconnect() {
    currentProjectId = null
    if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null }
    if (ws) { ws.onclose = null; ws.close(); ws = null }
    connected.value = false
  }

  function reset() {
    agents.value = []
    blackboard.value = {}
    chatHistory.value = []
    toolCalls.value = []
    started.value = false
    mode.value = 'none'
    executions.value = {}
    leaderState.value = ''
    productInfo.value = null
    finishedNotified.clear()
  }

  onUnmounted(disconnect)

  return {
    connected, started, mode, agents, blackboard, chatHistory, toolCalls,
    executions, leaderState, productInfo,
    connect, disconnect, reset, sendGroupChat, sendDirectChat, resendLocalMessage,
  }
}