import { reactive } from 'vue'
import { modelStatusApi, type ModelStatus } from '../api'

/**
 * 模型可用性状态（页面顶部提示用）。
 * 全局只有一份：定时读取后端记录的最近一次模型调用结果，也可以手动「重新检测」。
 */
const POLL_MS = 15000

export const modelStatusState = reactive<{
  status: ModelStatus | null
  checking: boolean
  lastCheckedAt: string
  checkError: string
}>({ status: null, checking: false, lastCheckedAt: '', checkError: '' })

let timer: ReturnType<typeof setInterval> | null = null
let recheckQueued = false
let refreshSeq = 0

function applyStatus(next: ModelStatus) {
  const wasVisible = !!modelStatusState.status?.visible
  modelStatusState.status = next
  if (!next.visible) {
    // 已恢复：之前的检测说明不再有意义，避免下次出问题时又冒出来
    modelStatusState.lastCheckedAt = ''
    modelStatusState.checkError = ''
  } else if (!wasVisible) {
    modelStatusState.checkError = ''
  }
}

export async function refreshModelStatus() {
  const seq = ++refreshSeq
  try {
    const next = await modelStatusApi.get()
    // 检测进行中，或已有更新的读取返回时，丢弃这次较旧的结果
    if (modelStatusState.checking || seq !== refreshSeq) return
    applyStatus(next)
    // 能读到状态说明服务是通的，之前“检测请求没成功”的说明不再有意义
    modelStatusState.checkError = ''
  } catch {
    // 状态接口暂时读不到时保留上一次结果，不额外打扰用户
  }
}

export async function checkModelStatus() {
  if (modelStatusState.checking) {
    // 例如检测过程中用户改好了配置并保存：等这次结束后，按新配置再检测一次
    recheckQueued = true
    return
  }
  modelStatusState.checking = true
  modelStatusState.checkError = ''
  try {
    const next = await modelStatusApi.check()
    refreshSeq++
    applyStatus(next)
    if (next.checked === false) {
      // 没有可检测的模型：什么都没检测，不能说“已重新检测”
      modelStatusState.checkError = next.error || '没有可检测的模型'
      modelStatusState.lastCheckedAt = ''
    } else if (next.visible) {
      modelStatusState.lastCheckedAt = new Date().toLocaleTimeString('zh-CN', { hour12: false })
    }
  } catch (e) {
    modelStatusState.checkError = (e as Error).message
  } finally {
    modelStatusState.checking = false
  }
  if (recheckQueued) {
    recheckQueued = false
    await checkModelStatus()
  }
}

function onVisibilityChange() {
  if (document.visibilityState === 'visible') refreshModelStatus()
}

export function startModelStatusPolling() {
  if (timer !== null) return
  refreshModelStatus()
  timer = setInterval(() => {
    if (document.visibilityState === 'visible') refreshModelStatus()
  }, POLL_MS)
  document.addEventListener('visibilitychange', onVisibilityChange)
}

export function stopModelStatusPolling() {
  if (timer !== null) {
    clearInterval(timer)
    timer = null
  }
  document.removeEventListener('visibilitychange', onVisibilityChange)
}
