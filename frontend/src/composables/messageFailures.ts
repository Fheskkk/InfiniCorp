import type { ChatMessageItem, ExecutionSnapshot } from './useProjectSocket'

export interface MessageFailureItem {
  key: string
  messageId: string
  error: string
  hint: string
  executionId: string
  retryable: boolean
  timestamp: string
  resolved: boolean
}

export interface MessageFailureAttempt {
  key: string
  label: string
  time: string
  reason: string
}

export interface MessageFailureSummary {
  tone: 'active' | 'resolved' | 'failed'
  headline: string
  reason: string
  hint: string
  attempts: MessageFailureAttempt[]
  canRetry: boolean
  retrying: boolean
  retryExecutionId: string
}

export interface FailureGrouping {
  byMessage: Record<string, MessageFailureItem[]>
  attachedIds: Set<string>
}

function metaString(
  meta: Record<string, unknown> | null | undefined,
  key: string,
): string {
  if (!meta || typeof meta !== 'object') return ''
  const value = meta[key]
  return typeof value === 'string' ? value : ''
}

function metaResolved(meta: Record<string, unknown> | null | undefined): boolean {
  return Boolean(meta && meta.resolved === true)
}

function timeValue(value: string): number {
  if (!value) return 0
  const parsed = new Date(value).getTime()
  return Number.isNaN(parsed) ? 0 : parsed
}

export function formatFailureTime(timestamp?: string): string {
  if (!timestamp) return ''
  const date = new Date(timestamp)
  if (Number.isNaN(date.getTime())) return ''
  const hh = String(date.getHours()).padStart(2, '0')
  const mm = String(date.getMinutes()).padStart(2, '0')
  const now = new Date()
  if (
    date.getFullYear() === now.getFullYear()
    && date.getMonth() === now.getMonth()
    && date.getDate() === now.getDate()
  ) {
    return `${hh}:${mm}`
  }
  return `${date.getMonth() + 1}月${date.getDate()}日 ${hh}:${mm}`
}

export function failureReason(error: string): string {
  const text = (error || '').trim()
  if (!text) return '未知原因'
  if (text === '模型本次没有返回内容') return '模型没有返回内容'
  if (text.includes('输出达到上限被截断') || text.includes('输出被截断')) {
    return '模型思考内容过长，输出被截断'
  }
  return text.length > 120 ? `${text.slice(0, 120)}…` : text
}

export function failureHint(error: string, hint: string): string {
  const given = (hint || '').trim()
  if (given) return given
  const text = (error || '').trim()
  if (text.includes('输出达到上限') || text.includes('输出被截断')) {
    return '模型这次思考内容太长，把输出额度用完了。可以把需求拆小一些再发送，或者切换到其他模型后重试。'
  }
  if (text === '模型本次没有返回内容') {
    return '可能是模型服务暂时不稳定。可以先点击重试；连续失败时稍后再试，或切换模型。'
  }
  if (/timeout|timed out|超时/i.test(text)) {
    return '模型服务响应超时，稍微等一下再点击重试。'
  }
  return '可以点击重试；如果多次失败，请稍后再试，或切换模型。'
}

export function groupFailuresByMessage(messages: ChatMessageItem[]): FailureGrouping {
  const userIds = new Set<string>()
  const clientToId: Record<string, string> = {}
  for (const msg of messages) {
    if (msg.role !== 'user') continue
    if (msg.id) userIds.add(msg.id)
    const clientId = metaString(msg.meta, 'client_message_id')
    if (clientId && msg.id) clientToId[clientId] = msg.id
  }
  const byMessage: Record<string, MessageFailureItem[]> = {}
  const attachedIds = new Set<string>()
  for (const msg of messages) {
    if (msg.role !== 'system' || !msg.meta || msg.meta.kind !== 'execution_failure') continue
    const meta = msg.meta
    const messageId = metaString(meta, 'message_id')
    const clientId = metaString(meta, 'client_message_id')
    const target = (messageId && userIds.has(messageId))
      ? messageId
      : (clientId && clientToId[clientId]) || ''
    if (!target) continue
    if (msg.id) attachedIds.add(msg.id)
    const item: MessageFailureItem = {
      key: msg.id || `${target}:${metaString(meta, 'execution_id')}`,
      messageId: target,
      error: metaString(meta, 'error'),
      hint: metaString(meta, 'hint'),
      executionId: metaString(meta, 'execution_id'),
      retryable: meta.retryable !== false,
      timestamp: msg.timestamp || '',
      resolved: metaResolved(meta),
    }
    const list = byMessage[target] || (byMessage[target] = [])
    list.push(item)
  }
  for (const list of Object.values(byMessage)) {
    list.sort((a, b) => timeValue(a.timestamp) - timeValue(b.timestamp))
  }
  return { byMessage, attachedIds }
}

export function summarizeMessageFailures(
  message: ChatMessageItem,
  failures: MessageFailureItem[] | undefined,
  executions: Record<string, ExecutionSnapshot>,
  retrying: string[] = [],
): MessageFailureSummary | null {
  const items = failures || []
  if (!items.length) return null
  const messageId = message.id || ''
  const clientId = metaString(message.meta, 'client_message_id')
  const related = Object.values(executions).filter(exec => (
    (Boolean(messageId) && exec.message_id === messageId)
    || (Boolean(clientId) && exec.client_message_id === clientId)
  ))
  const active = related.some(exec => exec.status === 'queued' || exec.status === 'running')
  const succeeded = related.some(exec => exec.status === 'succeeded')
  const resolved = succeeded || items.some(item => item.resolved)
  const attempts: MessageFailureAttempt[] = items.map((item, index) => ({
    key: item.key,
    label: index === 0 ? '第 1 次尝试' : `第 ${index + 1} 次尝试（重试）`,
    time: formatFailureTime(item.timestamp),
    reason: failureReason(item.error),
  }))
  const latest = items[items.length - 1]
  if (active) {
    return {
      tone: 'active',
      headline: `前面已失败 ${items.length} 次，正在重试（第 ${items.length + 1} 次尝试）…`,
      reason: '',
      hint: '',
      attempts,
      canRetry: false,
      retrying: true,
      retryExecutionId: latest.executionId,
    }
  }
  if (resolved) {
    return {
      tone: 'resolved',
      headline: `重试后已成功（前面失败 ${items.length} 次）`,
      reason: '',
      hint: '',
      attempts,
      canRetry: false,
      retrying: false,
      retryExecutionId: latest.executionId,
    }
  }
  const retryingNow = Boolean(latest.executionId) && retrying.includes(latest.executionId)
  return {
    tone: 'failed',
    headline: `处理失败（已尝试 ${items.length} 次）`,
    reason: failureReason(latest.error),
    hint: failureHint(latest.error, latest.hint),
    attempts,
    canRetry: latest.retryable && Boolean(latest.executionId),
    retrying: retryingNow,
    retryExecutionId: latest.executionId,
  }
}