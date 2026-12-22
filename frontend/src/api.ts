// InfiniCorp 前端 API 封装 - 对接项目作用域后端

const API = '/api'

async function req(path: string, options: RequestInit = {}) {
  const res = await fetch(`${API}${path}`, {
    headers: { 'Content-Type': 'application/json' },
    ...options,
  })
  if (!res.ok) {
    let detail = res.statusText
    try {
      const body = await res.json()
      detail = body.detail || detail
    } catch { /* 忽略 */ }
    throw new Error(detail)
  }
  return res.json()
}

// ─── 人才库 ───────────────────────────────────────────────
export const talentApi = {
  list: () => req('/talent'),
  get: (idCard: string) => req(`/talent/${idCard}`),
  generate: (payload: any) => req('/talent', { method: 'POST', body: JSON.stringify(payload) }),
  update: (idCard: string, payload: any) =>
    req(`/talent/${idCard}`, { method: 'PUT', body: JSON.stringify(payload) }),
  clone: (idCard: string, payload: any = {}) =>
    req(`/talent/${idCard}/clone`, { method: 'POST', body: JSON.stringify(payload) }),
  remove: (idCard: string) => req(`/talent/${idCard}`, { method: 'DELETE' }),
}

// ─── 模型配置 ─────────────────────────────────────────────
export interface ModelEntryData {
  id: string
  name: string
  model: string
}

export interface ModelChannelData {
  id: string
  name: string
  base_url: string
  has_api_key: boolean
  models: ModelEntryData[]
}

export interface ModelConfigData {
  version: number
  default_model: string | null
  channels: ModelChannelData[]
}

export interface ModelChannelPayload {
  name: string
  base_url: string
  api_key?: string
  models: Array<{ id?: string; name: string; model: string }>
}

export const modelConfigApi = {
  get: (): Promise<ModelConfigData> => req('/model-config'),
  createChannel: (payload: ModelChannelPayload): Promise<ModelConfigData> =>
    req('/model-config/channels', { method: 'POST', body: JSON.stringify(payload) }),
  updateChannel: (channelId: string, payload: ModelChannelPayload): Promise<ModelConfigData> =>
    req(`/model-config/channels/${encodeURIComponent(channelId)}`, {
      method: 'PUT', body: JSON.stringify(payload),
    }),
  deleteChannel: (channelId: string): Promise<ModelConfigData> =>
    req(`/model-config/channels/${encodeURIComponent(channelId)}`, { method: 'DELETE' }),
  setDefaultModel: (modelId: string): Promise<ModelConfigData> =>
    req('/model-config/default-model', {
      method: 'PUT', body: JSON.stringify({ model_id: modelId }),
    }),
}

// ─── 模型可用性状态（页面顶部提示）─────────────────────────
export interface ModelStatus {
  status: 'ok' | 'failing' | 'unknown'
  visible: boolean
  severity: 'error' | 'warning' | null
  category: string | null
  title: string
  advice: string
  detail: string
  status_code: number | null
  model: string
  channel: string
  since: string | null
  last_error_at: string | null
  checked?: boolean
  error?: string
}

export const modelStatusApi = {
  get: (): Promise<ModelStatus> => req('/model-status'),
  check: (): Promise<ModelStatus> => req('/model-status/check', { method: 'POST' }),
}

// ─── 项目 ─────────────────────────────────────────────────
export const projectApi = {
  list: (status = 'working') => req(`/projects?status=${status}`),
  get: (id: string) => req(`/projects/${id}`),
  create: (name: string, description = '', template = 'custom') =>
    req('/projects', { method: 'POST', body: JSON.stringify({ name, description, template }) }),
  remove: (id: string) => req(`/projects/${id}`, { method: 'DELETE' }),
  state: (id: string) => req(`/projects/${id}/state`),
  start: (id: string) => req(`/projects/${id}/start`, { method: 'POST' }),
  stop: (id: string) => req(`/projects/${id}/sandbox/stop`, { method: 'POST' }),
}

// ─── 项目产品 ─────────────────────────────────────────────
export interface ProjectProduct {
  url: string
  status: string
  version: number
  updated_at: string | null
  error: string | null
}

// 产品对用户的完整访问地址由平台根据当前浏览器地址生成，不交给智能体转告。
export const productApi = {
  get: (projectId: string) =>
    req(`/projects/${projectId}/product`) as Promise<{ product: ProjectProduct }>,
}

// ─── 项目资源 ─────────────────────────────────────────────
export interface ProjectResourceRow {
  key: string
  value: string
  note: string
}

export const projectResourceApi = {
  list: (projectId: string) =>
    req(`/projects/${projectId}/resources`) as Promise<{ resources: ProjectResourceRow[] }>,
  save: (projectId: string, resources: ProjectResourceRow[]) =>
    req(`/projects/${projectId}/resources`, {
      method: 'PUT',
      body: JSON.stringify({ resources }),
    }) as Promise<{ resources: ProjectResourceRow[] }>,
}

// ─── 项目 Leader ───────────────────────────────────────────
export interface RetryExecutionResult {
  success: boolean
  execution_id: string
  queued: boolean
  already_active?: boolean
}

export const leaderApi = {
  get: (projectId: string) => req(`/projects/${projectId}/leader`),
  reopen: (projectId: string) =>
    req(`/projects/${projectId}/leader/reopen`, { method: 'POST' }),
  tasks: (projectId: string) => req(`/projects/${projectId}/leader/tasks`),
  pause: (projectId: string) =>
    req(`/projects/${projectId}/leader/pause`, { method: 'POST' }),
  resume: (projectId: string) =>
    req(`/projects/${projectId}/leader/resume`, { method: 'POST' }),
  stop: (projectId: string) =>
    req(`/projects/${projectId}/leader/stop`, { method: 'POST' }),
  raiseBudget: (projectId: string, dailyLimit: number) =>
    req(`/projects/${projectId}/leader/budget`, {
      method: 'PUT', body: JSON.stringify({ daily_limit: dailyLimit }),
    }),
  retryExecution: (projectId: string, executionId: string): Promise<RetryExecutionResult> =>
    req(`/projects/${projectId}/executions/${executionId}/retry`, { method: 'POST' }),
}

// ─── 岗位安排（界面不再使用；保留给服务端与后续能力）──────────
export const teamApi = {
  list: (projectId: string) => req(`/projects/${projectId}/team`),
  addPosition: (projectId: string, title: string) =>
    req(`/projects/${projectId}/team/positions`, { method: 'POST', body: JSON.stringify({ title }) }),
  renamePosition: (projectId: string, posId: string, title: string) =>
    req(`/projects/${projectId}/team/positions/${posId}`, { method: 'PUT', body: JSON.stringify({ title }) }),
  removePosition: (projectId: string, posId: string) =>
    req(`/projects/${projectId}/team/positions/${posId}`, { method: 'DELETE' }),
  assign: (projectId: string, posId: string, idCard: string | null) =>
    req(`/projects/${projectId}/team/positions/${posId}/assign`, {
      method: 'POST', body: JSON.stringify({ id_card: idCard }),
    }),
  confirm: (projectId: string) =>
    req(`/projects/${projectId}/team/confirm`, { method: 'POST' }),
  cloneOut: (projectId: string, idCard: string, newName?: string) =>
    req(`/projects/${projectId}/team/clone-out`, {
      method: 'POST', body: JSON.stringify({ id_card: idCard, new_name: newName }),
    }),
}

// ─── 活动日志 ─────────────────────────────────────────────
export const activityApi = {
  list: (projectId: string, filters: Record<string, string> = {}) => {
    const params = new URLSearchParams()
    for (const [key, value] of Object.entries(filters)) {
      if (value) params.set(key, value)
    }
    const query = params.toString()
    return req(`/projects/${projectId}/activity${query ? `?${query}` : ''}`)
  },
}

// ─── 回流 ──────────────────────────────────────────────────
export const refluxApi = {
  create: (projectId: string, idCard: string) =>
    req(`/projects/${projectId}/agents/${idCard}/reflux`, { method: 'POST' }),
}

// ─── 黑板 ─────────────────────────────────────────────────
export const blackboardApi = {
  // 完整视图（按 block 分组的条目流）
  view: (projectId: string) => req(`/projects/${projectId}/blackboard`),
  // 单条条目全文（detail 懒加载）
  entryDetail: (projectId: string, entryId: number) =>
    req(`/projects/${projectId}/blackboard/entry/${entryId}`),
}

// ─── 项目文件 ──────────────────────────────────────────────
export const fileApi = {
  upload: async (projectId: string, file: File) => {
    const res = await fetch(`${API}/projects/${projectId}/files`, {
      method: 'POST',
      headers: { 'X-Filename': encodeURIComponent(file.name) },
      body: file,
    })
    if (!res.ok) {
      let detail = res.statusText
      try {
        const body = await res.json()
        detail = body.detail || detail
      } catch { /* 忽略 */ }
      throw new Error(detail)
    }
    return res.json()
  },
}

export function fileUrl(projectId: string, path: string) {
  return `${API}/projects/${projectId}/files?path=${encodeURIComponent(path)}`
}

// ─── 会话（非流式 REST 兜底，主要走 WebSocket）────────────
export const chatApi = {
  group: (projectId: string, content: string) =>
    req(`/projects/${projectId}/chat`, { method: 'POST', body: JSON.stringify({ content }) }),
  direct: (projectId: string, idCard: string, content: string) =>
    req(`/projects/${projectId}/agents/${idCard}/chat`, {
      method: 'POST', body: JSON.stringify({ content }),
    }),
}
