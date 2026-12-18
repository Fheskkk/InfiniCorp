import { ref, onUnmounted } from 'vue'

export interface WSMessage {
  type: string
  data: any
}

/**
 * 项目级 WebSocket。连接 /ws/{projectId}，只接收该项目的实时更新。
 * 切换项目时先 disconnect 再以新 projectId connect，实现真正的项目重载。
 */
export function useProjectSocket() {
  const connected = ref(false)
  const started = ref(false)
  const mode = ref('none')
  const agents = ref<any[]>([])
  // 黑板：按 block 分组的条目流视图 { tasks: {id,title,icon,entries:[]}, ... }
  const blackboard = ref<Record<string, any>>({})
  const chatHistory = ref<any[]>([])
  const toolCalls = ref<any[]>([])

  let ws: WebSocket | null = null
  let reconnectTimer: ReturnType<typeof setTimeout> | null = null
  let currentProjectId: string | null = null

  function connect(projectId: string) {
    disconnect()
    currentProjectId = projectId
    const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:'
    ws = new WebSocket(`${protocol}//${location.host}/ws/${projectId}`)

    ws.onopen = () => { connected.value = true }
    ws.onclose = () => {
      connected.value = false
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
          case 'init':
            started.value = msg.data.started
            mode.value = msg.data.mode
            agents.value = msg.data.agents || []
            blackboard.value = msg.data.blackboard || {}
            chatHistory.value = msg.data.chat_history || []
            break
          case 'chat':
            chatHistory.value.push(msg.data)
            break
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
        }
      } catch (e) {
        console.error('[WS] 解析错误:', e)
      }
    }
  }

  function send(data: any) {
    if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(data))
  }

  function sendGroupChat(content: string, attachments: any[] = []) {
    send({ type: 'chat', content, attachments })
  }

  function sendDirectChat(idCard: string, content: string, attachments: any[] = []) {
    send({ type: 'direct_chat', id_card: idCard, content, attachments })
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
  }

  onUnmounted(disconnect)

  return {
    connected, started, mode, agents, blackboard, chatHistory, toolCalls,
    connect, disconnect, reset, sendGroupChat, sendDirectChat,
  }
}
