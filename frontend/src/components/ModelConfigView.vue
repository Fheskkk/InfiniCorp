<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import {
  modelConfigApi,
  type ModelChannelData,
  type ModelConfigData,
  type ModelChannelPayload,
} from '../api'
import { overlayClose } from '../composables/useOverlayClose'

const emit = defineEmits<{ changed: [] }>()

interface ModelRow {
  id?: string
  name: string
  model: string
}

const config = ref<ModelConfigData>({ version: 1, default_model: null, channels: [] })
const loading = ref(true)
const saving = ref(false)
const pageError = ref('')
const notice = ref('')

const showModal = ref(false)
const channelOverlay = overlayClose(() => { showModal.value = false })
const editingChannelId = ref<string | null>(null)
const editingHasKey = ref(false)
const formError = ref('')
const channelName = ref('')
const channelBaseUrl = ref('')
const channelApiKey = ref('')
const modelRows = ref<ModelRow[]>([])

const totalModels = computed(() =>
  config.value.channels.reduce((sum, channel) => sum + channel.models.length, 0),
)

const allModels = computed(() =>
  config.value.channels.flatMap(channel =>
    channel.models.map(model => ({
      ...model,
      channel_name: channel.name,
    })),
  ),
)

const defaultModelLabel = computed(() => {
  if (!config.value.default_model) return '未选择'
  const found = allModels.value.find(model => model.id === config.value.default_model)
  return found ? `${found.channel_name} / ${found.name}` : '未选择'
})

function modelName(modelId: string): string {
  const found = allModels.value.find(model => model.id === modelId)
  return found ? `${found.channel_name} / ${found.name}` : modelId
}

async function loadConfig() {
  loading.value = true
  pageError.value = ''
  try {
    config.value = await modelConfigApi.get()
  } catch (e) {
    pageError.value = (e as Error).message
  } finally {
    loading.value = false
  }
}

function openCreate() {
  editingChannelId.value = null
  editingHasKey.value = false
  channelName.value = ''
  channelBaseUrl.value = ''
  channelApiKey.value = ''
  modelRows.value = [{ name: '', model: '' }]
  formError.value = ''
  showModal.value = true
}

function openEdit(channel: ModelChannelData) {
  editingChannelId.value = channel.id
  editingHasKey.value = channel.has_api_key
  channelName.value = channel.name
  channelBaseUrl.value = channel.base_url
  channelApiKey.value = ''
  modelRows.value = channel.models.map(model => ({
    id: model.id,
    name: model.name,
    model: model.model,
  }))
  formError.value = ''
  showModal.value = true
}

function addModelRow() {
  modelRows.value.push({ name: '', model: '' })
}

function removeModelRow(index: number) {
  modelRows.value.splice(index, 1)
}

async function saveChannel() {
  const name = channelName.value.trim()
  const baseUrl = channelBaseUrl.value.trim()
  if (!name) {
    formError.value = '渠道名称不能为空'
    return
  }
  if (!baseUrl) {
    formError.value = '接口地址不能为空'
    return
  }
  const rows = modelRows.value
    .map(row => ({
      id: row.id,
      name: row.name.trim(),
      model: row.model.trim(),
    }))
    .filter(row => row.name || row.model)
  if (rows.length === 0) {
    formError.value = '请至少添加一个模型'
    return
  }
  if (rows.some(row => !row.name || !row.model)) {
    formError.value = '每个模型的显示名称和上游模型标识都不能为空'
    return
  }
  const payload: ModelChannelPayload = {
    name,
    base_url: baseUrl,
    models: rows.map(row => ({ id: row.id, name: row.name, model: row.model })),
  }
  const apiKey = channelApiKey.value.trim()
  if (apiKey) payload.api_key = apiKey

  saving.value = true
  formError.value = ''
  try {
    if (editingChannelId.value) {
      config.value = await modelConfigApi.updateChannel(editingChannelId.value, payload)
      notice.value = `已更新渠道“${name}”`
    } else {
      config.value = await modelConfigApi.createChannel(payload)
      notice.value = `已添加渠道“${name}”`
    }
    showModal.value = false
    emit('changed')
  } catch (e) {
    formError.value = (e as Error).message
  } finally {
    saving.value = false
  }
}

async function removeChannel(channel: ModelChannelData) {
  if (!confirm(`确定删除渠道“${channel.name}”及其下的全部模型？`)) return
  pageError.value = ''
  try {
    config.value = await modelConfigApi.deleteChannel(channel.id)
    notice.value = `已删除渠道“${channel.name}”`
    emit('changed')
  } catch (e) {
    pageError.value = (e as Error).message
  }
}

async function changeDefaultModel(event: Event) {
  const value = (event.target as HTMLSelectElement).value
  if (!value || value === config.value.default_model) return
  pageError.value = ''
  try {
    config.value = await modelConfigApi.setDefaultModel(value)
    notice.value = `默认模型已切换为 ${modelName(value)}`
    emit('changed')
  } catch (e) {
    pageError.value = (e as Error).message
    await loadConfig()
  }
}

onMounted(loadConfig)
</script>

<template>
  <div class="model-config-view">
    <div class="view-header">
      <div>
        <h2>🧩 模型配置</h2>
        <p class="subtitle">配置平台调用模型所用的渠道与默认模型（LLM 作为共享资源）；公司业务要调用的 ASR、搜索或 SSH 等资源，请在项目工作区的「公司资源」中填写。API 密钥保存在本机用户配置中，不会回传到页面</p>
      </div>
      <button class="primary-btn" @click="openCreate">+ 添加渠道</button>
    </div>

    <div v-if="pageError" class="error-banner">{{ pageError }}</div>
    <div v-if="notice" class="notice-banner">{{ notice }}</div>
    <div v-if="loading" class="hint">加载中...</div>

    <template v-else>
      <div v-if="totalModels === 0" class="empty-state">
        <div class="empty-title">尚未配置模型</div>
        <p>请先添加一个模型渠道，并至少添加一个模型。</p>
        <button class="primary-btn" @click="openCreate">添加第一个渠道</button>
      </div>

      <div v-if="totalModels > 0" class="default-bar">
        <label for="default-model-select">默认模型</label>
        <select
          id="default-model-select"
          :value="config.default_model || ''"
          @change="changeDefaultModel"
        >
          <option v-if="!config.default_model" value="" disabled>请选择默认模型</option>
          <optgroup
            v-for="channel in config.channels"
            :key="channel.id"
            :label="channel.name"
          >
            <option
              v-for="model in channel.models"
              :key="model.id"
              :value="model.id"
            >
              {{ model.name }}（{{ model.model }}）
            </option>
          </optgroup>
        </select>
        <span class="default-hint">当前：{{ defaultModelLabel }}</span>
      </div>

      <div v-if="config.channels.length > 0" class="channel-list">
        <div v-for="channel in config.channels" :key="channel.id" class="channel-card">
          <div class="channel-head">
            <div>
              <div class="channel-name">{{ channel.name }}</div>
              <div class="channel-url">{{ channel.base_url }}</div>
            </div>
            <div class="channel-actions">
              <span class="key-badge" :class="{ set: channel.has_api_key }">
                {{ channel.has_api_key ? 'API Key 已保存' : '未设置 API Key' }}
              </span>
              <button class="ghost-btn" @click="openEdit(channel)">编辑</button>
              <button class="danger-btn" @click="removeChannel(channel)">删除</button>
            </div>
          </div>

          <div v-if="channel.models.length === 0" class="no-models">该渠道还没有模型</div>
          <div v-else class="model-list">
            <div v-for="model in channel.models" :key="model.id" class="model-row">
              <span class="model-name">{{ model.name }}</span>
              <span class="model-upstream">{{ model.model }}</span>
              <span v-if="config.default_model === model.id" class="default-badge">默认</span>
            </div>
          </div>
        </div>
      </div>
    </template>

    <div v-if="showModal" class="modal-overlay" v-bind="channelOverlay">
      <div class="modal">
        <h3>{{ editingChannelId ? '编辑渠道' : '添加渠道' }}</h3>
        <p class="subtitle">渠道名称支持中文，仅用于界面显示；内部使用独立标识</p>
        <div v-if="formError" class="error-banner">{{ formError }}</div>

        <div class="form-group">
          <label>渠道名称 *</label>
          <input v-model="channelName" placeholder="如：硅基流动" />
        </div>
        <div class="form-group">
          <label>接口地址（OpenAI 兼容，通常以 /v1 结尾）*</label>
          <input v-model="channelBaseUrl" placeholder="如：https://api.siliconflow.cn/v1" />
        </div>
        <div class="form-group">
          <label>API Key</label>
          <input
            v-model="channelApiKey"
            type="password"
            autocomplete="off"
            :placeholder="editingHasKey ? '已保存，留空保持不变' : '请输入 API Key（本地服务可留空）'"
          />
        </div>

        <div class="models-section">
          <div class="models-head">
            <label>模型列表（至少一个）</label>
            <button type="button" class="mini-add" @click="addModelRow">+ 添加模型</button>
          </div>
          <div v-if="modelRows.length === 0" class="no-models">请至少添加一个模型</div>
          <div v-for="(row, index) in modelRows" :key="index" class="model-form-row">
            <input v-model="row.name" placeholder="显示名称，如 DeepSeek V3" />
            <input v-model="row.model" placeholder="上游模型标识，如 deepseek-ai/DeepSeek-V3" />
            <button type="button" class="mini-del" @click="removeModelRow(index)">移除</button>
          </div>
        </div>

        <div class="modal-actions">
          <button class="ghost-btn" @click="showModal = false">取消</button>
          <button class="primary-btn" :disabled="saving" @click="saveChannel">
            {{ saving ? '保存中...' : '保存' }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.model-config-view { flex: 1; overflow-y: auto; padding: var(--space-2xl); }
.view-header { display: flex; justify-content: space-between; align-items: flex-start; margin-bottom: var(--space-xl); }
.view-header h2 { font-size: var(--font-2xl); color: var(--text-primary); }
.subtitle { font-size: var(--font-sm); color: var(--text-secondary); margin-top: 2px; }
.primary-btn { background: var(--accent-blue); color: #fff; padding: var(--space-sm) var(--space-lg); border-radius: var(--radius-md); }
.view-header .primary-btn { flex-shrink: 0; white-space: nowrap; margin-left: var(--space-lg); }
.primary-btn:hover:not(:disabled) { background: #4d9bff; }
.ghost-btn { background: var(--bg-tertiary); color: var(--text-primary); padding: var(--space-sm) var(--space-lg); border-radius: var(--radius-md); }
.danger-btn { background: rgba(248,81,73,.15); color: var(--accent-red); padding: var(--space-sm) var(--space-lg); border-radius: var(--radius-md); }
.error-banner { background: rgba(248,81,73,.15); color: var(--accent-red); padding: var(--space-sm) var(--space-md); border-radius: var(--radius-md); margin-bottom: var(--space-md); font-size: var(--font-sm); }
.notice-banner { background: rgba(63,185,80,.15); color: var(--accent-green); padding: var(--space-sm) var(--space-md); border-radius: var(--radius-md); margin-bottom: var(--space-md); font-size: var(--font-sm); }
.hint { color: var(--text-secondary); padding: var(--space-lg); }

.empty-state { background: var(--bg-secondary); border: 1px dashed var(--border-secondary); border-radius: var(--radius-lg); padding: var(--space-2xl); text-align: center; color: var(--text-secondary); }
.empty-state .empty-title { font-size: var(--font-xl); color: var(--text-primary); margin-bottom: var(--space-sm); }
.empty-state p { margin-bottom: var(--space-lg); font-size: var(--font-sm); }

.default-bar { display: flex; align-items: center; gap: var(--space-md); background: var(--bg-secondary); border: 1px solid var(--border-subtle); border-radius: var(--radius-lg); padding: var(--space-md) var(--space-lg); margin-bottom: var(--space-lg); }
.default-bar label { font-size: var(--font-sm); color: var(--text-secondary); flex-shrink: 0; }
.default-bar select { min-width: 260px; background: var(--bg-input); color: var(--text-primary); border: 1px solid var(--border-primary); border-radius: var(--radius-md); padding: var(--space-sm) var(--space-md); font-size: var(--font-base); }
.default-hint { font-size: var(--font-xs); color: var(--text-muted); }

.channel-list { display: flex; flex-direction: column; gap: var(--space-lg); }
.channel-card { background: var(--bg-secondary); border: 1px solid var(--border-subtle); border-radius: var(--radius-lg); padding: var(--space-lg); }
.channel-head { display: flex; justify-content: space-between; align-items: flex-start; gap: var(--space-md); margin-bottom: var(--space-md); }
.channel-name { font-size: var(--font-lg); font-weight: 600; color: var(--text-primary); }
.channel-url { font-family: var(--font-mono); font-size: var(--font-xs); color: var(--text-muted); margin-top: 3px; word-break: break-all; }
.channel-actions { display: flex; align-items: center; gap: var(--space-sm); flex-shrink: 0; }
.key-badge { font-size: 10px; padding: 2px 8px; border-radius: 10px; background: var(--bg-tertiary); color: var(--text-muted); white-space: nowrap; }
.key-badge.set { background: rgba(63,185,80,.15); color: var(--accent-green); }
.model-list { display: flex; flex-direction: column; gap: var(--space-xs); }
.model-row { display: flex; align-items: center; gap: var(--space-md); padding: var(--space-sm) var(--space-md); background: var(--bg-tertiary); border-radius: var(--radius-md); }
.model-name { color: var(--text-primary); font-size: var(--font-sm); }
.model-upstream { color: var(--text-muted); font-size: var(--font-xs); font-family: var(--font-mono); word-break: break-all; }
.default-badge { margin-left: auto; font-size: 10px; padding: 1px 7px; border-radius: 8px; background: rgba(56,139,253,.2); color: var(--accent-blue); white-space: nowrap; }
.no-models { font-size: var(--font-sm); color: var(--text-muted); padding: var(--space-sm) 0; }

.modal-overlay { position: fixed; inset: 0; background: rgba(0,0,0,.6); display: flex; align-items: center; justify-content: center; z-index: 1000; }
.modal { background: var(--bg-primary); border: 1px solid var(--border-primary); border-radius: var(--radius-xl); padding: var(--space-2xl); width: 640px; max-width: 92vw; max-height: 88vh; overflow-y: auto; }
.modal h3 { font-size: var(--font-xl); color: var(--text-primary); margin-bottom: var(--space-xs); }
.form-group { margin-bottom: var(--space-md); }
.form-group label { display: block; font-size: var(--font-xs); color: var(--text-secondary); margin-bottom: 4px; }
.form-group input { width: 100%; }
.models-section { margin-top: var(--space-lg); border-top: 1px solid var(--border-subtle); padding-top: var(--space-md); }
.models-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: var(--space-sm); }
.models-head label { font-size: var(--font-xs); color: var(--text-secondary); }
.mini-add { background: var(--bg-tertiary); color: var(--text-primary); padding: 3px 10px; font-size: var(--font-xs); border-radius: var(--radius-md); }
.mini-del { background: transparent; color: var(--text-muted); font-size: var(--font-xs); padding: 2px 6px; white-space: nowrap; }
.mini-del:hover { color: var(--accent-red); }
.model-form-row { display: grid; grid-template-columns: 1fr 1.3fr auto; gap: var(--space-sm); margin-bottom: var(--space-sm); }
.model-form-row input { min-width: 0; }
.modal-actions { display: flex; justify-content: flex-end; gap: var(--space-sm); margin-top: var(--space-lg); }
</style>
