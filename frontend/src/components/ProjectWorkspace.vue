<script setup lang="ts">
import { ref, onMounted, onBeforeUnmount, watch, computed } from 'vue'
import { useProjectSocket } from '../composables/useProjectSocket'
import { projectApi, leaderApi, productApi, type ProjectProduct } from '../api'
import ChatPanel from './ChatPanel.vue'
import BlackboardPanel from './BlackboardPanel.vue'
import ActivityLogPanel from './ActivityLogPanel.vue'
import ProjectResourcesPanel from './ProjectResourcesPanel.vue'
import ModelStatusBanner from './ModelStatusBanner.vue'
import ModelEmptyBanner from './ModelEmptyBanner.vue'

const props = defineProps<{ projectId: string; modelsMissing?: boolean; modelConfigError?: string }>()
const emit = defineEmits<{ back: []; 'open-model-config': [] }>()

const {
  connected, started, mode, agents, blackboard, chatHistory,
  connect, reset, sendGroupChat,
} = useProjectSocket()

const project = ref<any>(null)
const rightPanel = ref<'blackboard' | 'activity' | 'resources'>('blackboard')
// 项目资源表单打开过一次就一直保留，切到别的标签再切回来不会丢掉还没保存的内容
const resourcesOpened = ref(false)
watch(rightPanel, (panel) => { if (panel === 'resources') resourcesOpened.value = true })
const leaderInfo = ref<any>(null)
const leaderError = ref('')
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
const leaderState = computed(() => leaderInfo.value?.state || 'working')
const stateLabel = computed(() => STATE_LABELS[leaderState.value] || leaderState.value)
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
  try {
    leaderInfo.value = await leaderApi.get(props.projectId)
    leaderError.value = ''
  } catch (e: any) {
    leaderError.value = e?.message || '读取 Leader 状态失败'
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
    leaderError.value = ''
    await action()
    await Promise.all([loadProject(), loadLeader()])
  } catch (e: any) {
    leaderError.value = e?.message || '操作失败'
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
    leaderError.value = '新上限必须是大于等于 1 的整数'
    return
  }
  await act(() => leaderApi.raiseBudget(props.projectId, limit))
  newLimit.value = null
}

function onSend(content: string, attachments: any[] = []) {
  sendGroupChat(content, attachments)
}

function startPolling() {
  stopPolling()
  pollTimer = window.setInterval(() => { loadLeader(); loadProduct() }, 5000)
}
function stopPolling() {
  if (pollTimer !== undefined) { window.clearInterval(pollTimer); pollTimer = undefined }
}

onMounted(() => {
  reset(); connect(props.projectId); loadProject(); loadLeader(); loadProduct(); startPolling()
})
onBeforeUnmount(stopPolling)

watch(() => props.projectId, (id) => {
  reset(); connect(id); loadProject(); loadLeader(); loadProduct(); startPolling()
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
        <span v-if="budgetLabel" class="budget">{{ budgetLabel }}</span>
        <button v-if="canPause" class="ctl-btn" @click="onPause">暂停</button>
        <button v-if="canResume" class="ctl-btn" @click="onResume">继续</button>
        <button v-if="canStop" class="ctl-btn danger" @click="onStop">停止</button>
        <template v-if="canRaise">
          <input v-model.number="newLimit" class="limit-input" type="number" min="1" placeholder="新上限" />
          <button class="ctl-btn" @click="onRaise">提高上限</button>
        </template>
        <span v-if="leaderError" class="ctl-error">{{ leaderError }}</span>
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
          @send="onSend"
          @directSend="() => {}"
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