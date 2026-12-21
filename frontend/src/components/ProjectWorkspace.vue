<script setup lang="ts">
import { ref, onMounted, onBeforeUnmount, watch, computed } from 'vue'
import { useProjectSocket, type ExecutionSnapshot } from '../composables/useProjectSocket'
import { projectApi, leaderApi, productApi, type ProjectProduct } from '../api'
import ChatPanel from './ChatPanel.vue'
import BlackboardPanel from './BlackboardPanel.vue'
import ActivityLogPanel from './ActivityLogPanel.vue'
import ProjectResourcesPanel from './ProjectResourcesPanel.vue'
import ModelStatusBanner from './ModelStatusBanner.vue'
import ModelEmptyBanner from './ModelEmptyBanner.vue'

const props = defineProps<{ projectId: string; modelsMissing?: boolean; modelConfigError?: string }>()
const emit = defineEmits<{ back: []; 'open-model-config': [] }>()

const NOTIFY_STORAGE_KEY = 'infinicorp.notifyOnDone'

const leaderError = ref('')
const actionError = ref('')
const notifySupported = ref(typeof Notification !== 'undefined')
const notificationsEnabled = ref(false)

function readNotifyPreference(): boolean {
  try {
    return localStorage.getItem(NOTIFY_STORAGE_KEY) === '1' && Notification.permission === 'granted'
  } catch {
    return false
  }
}

function writeNotifyPreference(value: '0' | '1') {
  try {
    localStorage.setItem(NOTIFY_STORAGE_KEY, value)
  } catch { /* 隐私模式等场景下不可用，忽略 */ }
}

if (notifySupported.value) {
  notificationsEnabled.value = readNotifyPreference()
}

function handleExecutionFinished(exec: ExecutionSnapshot) {
  if (!notificationsEnabled.value) return
  if (exec.trigger_type !== 'user_message') return
  if (exec.status !== 'succeeded' && exec.status !== 'failed') return
  if (typeof Notification === 'undefined' || Notification.permission !== 'granted') return
  if (!document.hidden) return
  let title: string
  let body: string
  if (exec.status === 'succeeded') {
    title = 'Leader 已回复'
    body = (exec.content || '点击查看回复').slice(0, 80)
  } else {
    title = '这次处理没有完成'
    body = exec.error ? `处理失败：${exec.error}` : '点击查看详情'
  }
  try {
    new Notification(title, { body })
  } catch { /* 发送通知失败时静默忽略 */ }
}

const {
  connected, started, mode, agents, blackboard, chatHistory,
  executions, leaderState: socketLeaderState, productInfo, resendLocalMessage,
  connect, reset, sendGroupChat, sendDirectChat,
} = useProjectSocket({ onExecutionFinished: handleExecutionFinished })

// 记录最近一次 socket 状态更新时间，轮询晚于它返回时才用轮询结果兜底
let socketStateUpdatedAt = 0
watch(socketLeaderState, () => { socketStateUpdatedAt = Date.now() })
watch(connected, (isConnected) => {
  if (!isConnected) socketLeaderState.value = ''
})

const project = ref<any>(null)
const rightPanel = ref<'blackboard' | 'activity' | 'resources'>('blackboard')
// 项目资源表单打开过一次就一直保留，切到别的标签再切回来不会丢掉还没保存的内容
const resourcesOpened = ref(false)
watch(rightPanel, (panel) => { if (panel === 'resources') resourcesOpened.value = true })
const leaderInfo = ref<any>(null)
const product = ref<ProjectProduct | null>(null)
const newLimit = ref<number | null>(null)
let pollTimer: number | undefined

const modeLabel = computed(() =>
  ({ sandbox: '🐳 Docker 沙箱', local: '📁 本地文件模式', none: '未启动' }[mode.value] || mode.value))
const leader = computed(() => agents.value[0] || null)

const STATE_LABELS: Record<string, string> = {
  working: '工作中',
  waiting_user: '等待用户',
  paused: '已暂停',
  stopped: '已停止',
  completed: '已完成',
  budget_exhausted: '预算到顶',
}
const leaderState = computed(() => socketLeaderState.value || leaderInfo.value?.state || 'working')
const stateLabel = computed(() => STATE_LABELS[leaderState.value] || leaderState.value)
const activeExecutions = computed(() =>
  Object.values(executions.value).filter(e => e.status === 'queued' || e.status === 'running'))
const budgetLabel = computed(() => {
  const budget = leaderInfo.value?.budget
  if (!budget) return ''
  return `今日调用 ${budget.used}/${budget.limit} 次`
})
const productRunning = computed(() => product.value?.status === 'running')
const productUrl = computed(() => {
  const path = product.value?.url
  if (!path) return ''
  try { return new URL(path, window.location.origin).href }
  catch { return path }
})
watch(productInfo, (p) => {
  if (!p) return
  product.value = {
    url: p.url,
    status: p.status,
    version: p.version,
    updated_at: p.updated_at ?? null,
    error: p.error ?? null,
  }
})
const canPause = computed(() =>
  project.value?.status === 'active' && !['paused', 'stopped', 'completed'].includes(leaderState.value))
const canResume = computed(() => leaderState.value === 'paused')
const canStop = computed(() => project.value?.status === 'active')
const canRaise = computed(() => leaderState.value === 'budget_exhausted')

async function loadProject() {
  try { const d = await projectApi.get(props.projectId); project.value = d.project }
  catch { /* 忽略 */ }
}

async function loadLeader() {
  const startedAt = Date.now()
  try {
    const data = await leaderApi.get(props.projectId)
    leaderInfo.value = data
    if (startedAt >= socketStateUpdatedAt && typeof data?.state === 'string') {
      // 没有更新的实时推送时，用轮询结果纠正可能过期的顶部状态
      socketLeaderState.value = data.state
    }
    leaderError.value = ''
  } catch (e: unknown) {
    const err = e as { message?: string } | null
    leaderError.value = err?.message || '读取 Leader 状态失败'
  }
}

async function loadProduct() {
  try {
    product.value = (await productApi.get(props.projectId)).product
  } catch {
    product.value = null
  }
}

async function act(action: () => Promise<any>) {
  try {
    actionError.value = ''
    await action()
    await Promise.all([loadProject(), loadLeader()])
  } catch (e: unknown) {
    const err = e as { message?: string } | null
    actionError.value = err?.message || '操作失败'
  }
}

function onPause() { act(() => leaderApi.pause(props.projectId)) }
function onResume() { act(() => leaderApi.resume(props.projectId)) }
function onStop() {
  act(async () => {
    await leaderApi.stop(props.projectId)
    emit('back')
  })
}
async function onRaise() {
  const limit = Number(newLimit.value)
  if (!Number.isInteger(limit) || limit < 1) {
    actionError.value = '新上限必须是大于等于 1 的整数'
    return
  }
  await act(() => leaderApi.raiseBudget(props.projectId, limit))
  newLimit.value = null
}

const retryingIds = ref<string[]>([])

async function onRetry(executionId: string) {
  if (!executionId || retryingIds.value.includes(executionId)) return
  retryingIds.value = [...retryingIds.value, executionId]
  actionError.value = ''
  try {
    await leaderApi.retryExecution(props.projectId, executionId)
    await loadLeader()
  } catch (e: unknown) {
    const err = e as { message?: string } | null
    actionError.value = err?.message || '重试失败'
  } finally {
    retryingIds.value = retryingIds.value.filter(id => id !== executionId)
  }
}

function onResend(msg: Parameters<typeof resendLocalMessage>[0]) {
  resendLocalMessage(msg)
}

async function toggleNotifications() {
  if (!notifySupported.value) return
  if (notificationsEnabled.value) {
    notificationsEnabled.value = false
    writeNotifyPreference('0')
    return
  }
  try {
    let permission = Notification.permission
    if (permission === 'default') {
      permission = await Notification.requestPermission()
    }
    if (permission === 'granted') {
      notificationsEnabled.value = true
      writeNotifyPreference('1')
      actionError.value = ''
    } else {
      notificationsEnabled.value = false
      actionError.value = '浏览器未允许通知，请在浏览器设置中开启'
    }
  } catch {
    notificationsEnabled.value = false
    actionError.value = '浏览器未允许通知，请在浏览器设置中开启'
  }
}

function onSend(content: string, attachments: any[] = []) {
  sendGroupChat(content, attachments)
}

function onDirectSend(agentId: string, content: string, attachments: unknown[] = []) {
  sendDirectChat(agentId, content, attachments)
}

function startPolling() {
  stopPolling()
  pollTimer = window.setInterval(() => { loadLeader(); loadProduct() }, 5000)
}
function stopPolling() {
  if (pollTimer !== undefined) { window.clearInterval(pollTimer); pollTimer = undefined }
}

onMounted(() => {
  reset(); actionError.value = ''; connect(props.projectId); loadProject(); loadLeader(); loadProduct(); startPolling()
})
onBeforeUnmount(stopPolling)

watch(() => props.projectId, (id) => {
  reset(); actionError.value = ''; connect(id); loadProject(); loadLeader(); loadProduct(); startPolling()
})
</script>

<template>
  <div class="workspace">
    <div class="ws-head">
      <button class="back-btn" @click="emit('back')">← 项目</button>
      <div class="proj-meta">
        <div class="proj-name">{{ project?.name || projectId }}</div>
        <div class="proj-mode">{{ modeLabel }}<span v-if="leader"> · {{ leader.name }}</span></div>
      </div>
      <span class="conn-dot" :class="{ on: connected }"></span>

      <div class="leader-bar">
        <span class="state-chip" :class="leaderState">{{ stateLabel }}</span>
        <span v-if="activeExecutions.length" class="active-hint">
          <span class="mini-spinner" aria-hidden="true"></span>处理中 {{ activeExecutions.length }} 项
        </span>
        <span v-if="budgetLabel" class="budget">{{ budgetLabel }}</span>
        <button
          v-if="notifySupported"
          type="button"
          class="ctl-btn"
          title="你发的消息处理完成或失败时，如果页面在后台，用浏览器通知提醒你"
          :aria-pressed="notificationsEnabled"
          @click="toggleNotifications"
        >{{ notificationsEnabled ? '🔔 完成提醒：开' : '🔕 完成提醒：关' }}</button>
        <button v-if="canPause" class="ctl-btn" @click="onPause">暂停</button>
        <button v-if="canResume" class="ctl-btn" @click="onResume">继续</button>
        <button v-if="canStop" class="ctl-btn danger" @click="onStop">停止</button>
        <template v-if="canRaise">
          <input v-model.number="newLimit" class="limit-input" type="number" min="1" placeholder="新上限" />
          <button class="ctl-btn" @click="onRaise">提高上限</button>
        </template>
        <span v-if="actionError || leaderError" class="ctl-error">{{ actionError || leaderError }}</span>
      </div>
    </div>

    <div class="ws-main">
      <ModelEmptyBanner v-if="modelsMissing" :error="modelConfigError || ''" @open-config="emit('open-model-config')" />
      <ModelStatusBanner @open-config="emit('open-model-config')" />
      <div v-if="productRunning && productUrl" class="product-bar">
        <span class="product-bar-label">产品已上线，可直接打开：</span>
        <a class="product-bar-link" :href="productUrl" target="_blank" rel="noopener">{{ productUrl }}</a>
      </div>
      <div class="chat-slot">
        <ChatPanel
          :messages="chatHistory"
          :connected="connected && started"
          chatMode="group"
          activeAgent="group"
          :agents="agents.map(a => ({ ...a, id: a.id_card }))"
          :projectId="props.projectId"
          :executions="executions"
          :retrying="retryingIds"
          @send="onSend"
          @directSend="onDirectSend"
          @retry="onRetry"
          @resend="onResend"
        />
      </div>
    </div>

    <div class="ws-right" :class="{ resources: rightPanel === 'resources' }">
      <div class="right-tabs">
        <button :class="{ active: rightPanel === 'blackboard' }" @click="rightPanel = 'blackboard'">黑板</button>
        <button :class="{ active: rightPanel === 'activity' }" @click="rightPanel = 'activity'">活动日志</button>
        <button :class="{ active: rightPanel === 'resources' }" @click="rightPanel = 'resources'">项目资源</button>
      </div>
      <BlackboardPanel v-if="rightPanel === 'blackboard'" :view="blackboard" :projectId="props.projectId" />
      <ActivityLogPanel v-else-if="rightPanel === 'activity'" :projectId="props.projectId" :agents="agents" />
      <ProjectResourcesPanel v-if="resourcesOpened" v-show="rightPanel === 'resources'" :projectId="props.projectId" />
    </div>
  </div>
</template>

<style scoped>
.workspace { display: flex; flex: 1; height: 100%; overflow: hidden; }
.ws-head { position: absolute; top: 0; left: 0; right: 0; z-index: 5; display: flex; flex-wrap: wrap; align-items: center; gap: var(--space-sm); padding: var(--space-md) var(--space-lg); border-bottom: 1px solid var(--border-subtle); background: var(--bg-primary); }
.back-btn { background: var(--bg-tertiary); color: var(--text-secondary); font-size: var(--font-xs); padding: 4px 8px; border-radius: var(--radius-sm); }
.back-btn:hover { color: var(--text-primary); }
.proj-meta { flex: 1; min-width: 0; }
.proj-name { font-size: var(--font-base); font-weight: 600; color: var(--text-primary); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.proj-mode { font-size: 10px; color: var(--text-muted); }
.conn-dot { width: 8px; height: 8px; border-radius: 50%; background: var(--status-error); flex-shrink: 0; }
.conn-dot.on { background: var(--accent-green); box-shadow: 0 0 6px rgba(63,185,80,.5); }
.leader-bar { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; width: 100%; padding-top: 6px; border-top: 1px solid var(--border-subtle); }
.state-chip { font-size: 11px; padding: 2px 8px; border-radius: 999px; background: var(--bg-tertiary); color: var(--text-secondary); }
.state-chip.working { color: var(--accent-green); }
.state-chip.paused, .state-chip.waiting_user { color: var(--accent-yellow, #d29922); }
.state-chip.budget_exhausted, .state-chip.stopped { color: var(--status-error); }
.state-chip.completed { color: var(--accent-blue, #58a6ff); }
.budget { font-size: 11px; color: var(--text-muted); }
.active-hint { display: inline-flex; align-items: center; gap: 5px; font-size: 11px; color: var(--text-accent); }
.mini-spinner { width: 10px; height: 10px; border: 1.5px solid var(--border-primary); border-top-color: var(--accent-blue); border-radius: 50%; animation: leader-spin 0.8s linear infinite; flex-shrink: 0; }
@keyframes leader-spin { to { transform: rotate(360deg); } }
.ctl-btn { background: var(--bg-tertiary); color: var(--text-secondary); font-size: 11px; padding: 3px 9px; border-radius: var(--radius-sm); }
.ctl-btn:hover { color: var(--text-primary); }
.ctl-btn.danger:hover { color: var(--status-error); }
.limit-input { width: 90px; font-size: 11px; padding: 3px 6px; border: 1px solid var(--border-subtle); border-radius: var(--radius-sm); background: var(--bg-secondary); color: var(--text-primary); }
.ctl-error { font-size: 11px; color: var(--status-error); }
.ws-main { flex: 1; display: flex; flex-direction: column; min-width: 0; padding-top: 84px; }
.product-bar { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; padding: 6px var(--space-lg); flex-shrink: 0; background: var(--bg-secondary); border-bottom: 1px solid var(--border-subtle); font-size: var(--font-xs); color: var(--text-secondary); }
.product-bar-link { color: var(--accent-blue); text-decoration: none; word-break: break-all; }
.product-bar-link:hover { text-decoration: underline; }
/* 顶部提示条出现时，聊天区只占剩下的高度，输入框不会被挤出窗口 */
.chat-slot { flex: 1; min-height: 0; display: flex; flex-direction: column; }
.ws-right { width: 340px; min-width: 340px; background: var(--bg-secondary); border-left: 1px solid var(--border-subtle); overflow-y: auto; padding-top: 84px; }
.ws-right.resources { width: 440px; min-width: 440px; }
.right-tabs { position: sticky; top: 0; z-index: 2; display: flex; gap: 4px; padding: 6px var(--space-sm); background: var(--bg-secondary); border-bottom: 1px solid var(--border-subtle); }
.right-tabs button { font-size: 11px; padding: 3px 10px; border-radius: var(--radius-sm); background: var(--bg-tertiary); color: var(--text-secondary); }
.right-tabs button.active { background: var(--accent-blue); color: #fff; }
</style>