<script setup lang="ts">
import { computed, ref, onMounted } from 'vue'
import { talentApi, modelConfigApi, type ModelConfigData } from '../api'
import { overlayClose } from '../composables/useOverlayClose'

// 人才库列表（名片正面摘要）
const agents = ref<any[]>([])
const loading = ref(false)
const error = ref('')
const modelConfig = ref<ModelConfigData>({ version: 1, default_model: null, channels: [] })
const availableModels = computed(() =>
  modelConfig.value.channels.flatMap(channel =>
    channel.models.map(model => ({
      id: model.id,
      name: model.name,
      channel_name: channel.name,
    })),
  ),
)

function modelLabel(modelId: string): string {
  if (!modelId) return '默认'
  const found = availableModels.value.find(model => model.id === modelId)
  return found ? `${found.channel_name} / ${found.name}` : modelId
}

async function loadModels() {
  try {
    modelConfig.value = await modelConfigApi.get()
  } catch { /* 模型列表加载失败不阻塞人才库 */ }
}

// 详情弹窗
const detail = ref<any | null>(null)
const detailLoading = ref(false)

// 生成弹窗
const showGenerate = ref(false)
const detailOverlay = overlayClose(() => { detail.value = null; detailLoading.value = false })
const generateOverlay = overlayClose(() => { showGenerate.value = false })
const genForm = ref({ name: '', system_prompt: '', abilities: '', title: '', summary: '', recommended_model: '', notes: '' })
const generating = ref(false)

async function load() {
  loading.value = true
  try {
    const data = await talentApi.list()
    agents.value = data.agents
  } catch (e) {
    error.value = (e as Error).message
  } finally {
    loading.value = false
  }
}

let detailRequest = 0
async function openDetail(idCard: string) {
  const request = ++detailRequest
  detailLoading.value = true
  detail.value = null
  try {
    const data = await talentApi.get(idCard)
    // 加载过程中弹窗已被关掉（或点了别的卡片），迟到的结果不能再把弹窗弹出来
    if (request === detailRequest && detailLoading.value) detail.value = data
  } catch (e) {
    if (request === detailRequest) error.value = (e as Error).message
  } finally {
    if (request === detailRequest) detailLoading.value = false
  }
}

async function doGenerate() {
  if (!genForm.value.system_prompt.trim()) {
    error.value = '系统提示词不能为空'
    return
  }
  generating.value = true
  error.value = ''
  try {
    const payload: any = {
      system_prompt: genForm.value.system_prompt,
      name: genForm.value.name || null,
      recommended_model: genForm.value.recommended_model,
      abilities: genForm.value.abilities ? genForm.value.abilities.split(/[,，]/).map(s => s.trim()).filter(Boolean) : [],
      card_front: { title: genForm.value.title, summary: genForm.value.summary, tags: [] },
      card_back: { notes: genForm.value.notes, recommended_model: genForm.value.recommended_model },
    }
    await talentApi.generate(payload)
    showGenerate.value = false
    genForm.value = { name: '', system_prompt: '', abilities: '', title: '', summary: '', recommended_model: '', notes: '' }
    await load()
  } catch (e) {
    error.value = (e as Error).message
  } finally {
    generating.value = false
  }
}

async function doClone(idCard: string) {
  try {
    await talentApi.clone(idCard, {})
    await load()
  } catch (e) {
    error.value = (e as Error).message
  }
}

async function doDelete(idCard: string) {
  if (!confirm('确定删除该智能体？其基线技能/记忆也会被清理。')) return
  try {
    await talentApi.remove(idCard)
    detail.value = null
    await load()
  } catch (e) {
    error.value = (e as Error).message
  }
}

onMounted(() => {
  load()
  loadModels()
})
</script>

<template>
  <div class="talent-view">
    <div class="view-header">
      <div>
        <h2>🧑‍💼 人才库</h2>
        <p class="subtitle">{{ agents.length }} 位智能体 · 每位都是拥有独立身份的数字员工</p>
      </div>
      <button class="primary-btn" @click="showGenerate = true">+ 生成智能体</button>
    </div>

    <div v-if="error" class="error-banner">{{ error }}</div>
    <div v-if="loading" class="hint">加载中...</div>

    <!-- 名片网格 -->
    <div class="card-grid">
      <div v-for="a in agents" :key="a.id_card" class="agent-card" @click="openDetail(a.id_card)">
        <div class="card-top">
          <div class="avatar">{{ a.avatar }}</div>
          <div class="card-title">
            <div class="name">{{ a.name }}</div>
            <div class="title">{{ a.title || '—' }}</div>
          </div>
        </div>
        <div class="summary">{{ a.summary || '暂无简介' }}</div>
        <div class="tags">
          <span v-for="t in a.tags" :key="t" class="tag">{{ t }}</span>
        </div>
        <div class="card-foot">
          <span class="id-card">🪪 {{ a.id_card }}</span>
          <span class="badges">
            <span v-if="a.is_leader" class="badge-leader">Leader</span>
            <span v-if="a.is_creator" class="badge-creator">创造者</span>
            <span v-if="a.is_creator_generated" class="badge-generated">创造者生成</span>
            <span v-if="a.origin && a.origin.startsWith('cloned')" class="badge-clone">复制体</span>
          </span>
        </div>
      </div>
      <div v-if="!loading && agents.length === 0" class="empty">人才库为空，点击"生成智能体"创建第一位</div>
    </div>

    <!-- 详情弹窗 -->
    <div v-if="detail || detailLoading" class="modal-overlay" v-bind="detailOverlay">
      <div class="modal detail-modal">
        <div v-if="detailLoading" class="hint">加载中...</div>
        <template v-else-if="detail">
          <div class="detail-head">
            <div class="avatar big">{{ detail.avatar }}</div>
            <div>
              <h3>{{ detail.name }}
                <span v-if="detail.is_leader" class="badge-leader">Leader</span>
                <span v-if="detail.is_creator" class="badge-creator">创造者</span>
                <span v-if="detail.is_creator_generated" class="badge-generated">创造者生成</span>
              </h3>
              <div class="title">{{ detail.card_front.title }}</div>
              <div class="id-card">🪪 {{ detail.id_card }}</div>
            </div>
          </div>

          <div class="detail-section">
            <h4>📇 名片</h4>
            <p>{{ detail.card_front.summary || '暂无简介' }}</p>
            <div class="tags">
              <span v-for="t in detail.card_front.tags" :key="t" class="tag">{{ t }}</span>
            </div>
          </div>

          <div class="detail-section">
            <h4>📄 简历</h4>
            <div class="resume-row"><span class="k">创建时间</span><span>{{ detail.resume.created_at?.slice(0,10) }}</span></div>
            <div class="resume-row"><span class="k">能力</span><span>{{ detail.resume.abilities.join('、') || '—' }}</span></div>
            <div class="resume-row"><span class="k">项目经历</span>
              <span v-if="detail.resume.experiences.length === 0">暂无</span>
              <ul v-else class="exp-list">
                <li v-for="(e,i) in detail.resume.experiences" :key="i">
                  {{ e.project_name }} · {{ e.role }}<span v-if="e.skills_gained.length"> （习得：{{ e.skills_gained.join('、') }}）</span>
                </li>
              </ul>
            </div>
          </div>

          <div class="detail-section back-side">
            <h4>🔒 名片背面（仅你可见，智能体看不到）</h4>
            <p v-if="detail.card_back.notes">{{ detail.card_back.notes }}</p>
            <div class="resume-row"><span class="k">推荐模型</span><span>{{ modelLabel(detail.card_back.recommended_model) }}</span></div>
            <div class="resume-row"><span class="k">需视觉能力</span><span>{{ detail.card_back.requires_vision ? '是（建议多模态）' : '否' }}</span></div>
          </div>

          <div class="detail-section">
            <h4>💬 系统提示词</h4>
            <pre class="prompt-box">{{ detail.system_prompt }}</pre>
          </div>

          <div class="modal-actions">
            <button class="ghost-btn" @click="doClone(detail.id_card)">📋 复制一份</button>
            <button v-if="!detail.is_creator" class="danger-btn" @click="doDelete(detail.id_card)">删除</button>
            <button class="primary-btn" @click="detail = null">关闭</button>
          </div>
        </template>
      </div>
    </div>

    <!-- 生成弹窗 -->
    <div v-if="showGenerate" class="modal-overlay" v-bind="generateOverlay">
      <div class="modal">
        <h3>生成新智能体</h3>
        <p class="subtitle">姓名/身份证号会自动生成（姓名可自定义）</p>
        <div class="form-group"><label>姓名（留空则随机中/英文）</label><input v-model="genForm.name" placeholder="留空自动生成" /></div>
        <div class="form-group"><label>头衔</label><input v-model="genForm.title" placeholder="如：资深后端开发" /></div>
        <div class="form-group"><label>简介（名片正面）</label><input v-model="genForm.summary" placeholder="一句话介绍" /></div>
        <div class="form-group"><label>能力标签（逗号分隔）</label><input v-model="genForm.abilities" placeholder="如：编码, 调试, 架构" /></div>
        <div class="form-group">
          <label>推荐模型（名片背面）</label>
          <select v-model="genForm.recommended_model">
            <option value="">使用默认模型</option>
            <option v-for="model in availableModels" :key="model.id" :value="model.id">
              {{ model.channel_name }} / {{ model.name }}
            </option>
          </select>
          <div v-if="availableModels.length === 0" class="field-hint">尚未配置智能体模型，请先前往「智能体模型」添加</div>
        </div>
        <div class="form-group"><label>使用建议（名片背面，智能体不可见）</label><input v-model="genForm.notes" placeholder="如：需视觉能力，建议多模态" /></div>
        <div class="form-group"><label>系统提示词 *</label><textarea v-model="genForm.system_prompt" rows="5" placeholder="定义该智能体的专业领域和行为方式"></textarea></div>
        <div class="modal-actions">
          <button class="ghost-btn" @click="showGenerate = false">取消</button>
          <button class="primary-btn" @click="doGenerate" :disabled="generating">{{ generating ? '生成中...' : '生成' }}</button>
        </div>
      </div>
    </div>
  </div>
</template>

<!-- __STYLE_PLACEHOLDER__ -->

<style scoped>
.talent-view { flex: 1; overflow-y: auto; padding: var(--space-2xl); }
.view-header { display: flex; justify-content: space-between; align-items: flex-start; margin-bottom: var(--space-xl); }
.view-header h2 { font-size: var(--font-2xl); color: var(--text-primary); }
.subtitle { font-size: var(--font-sm); color: var(--text-secondary); margin-top: 2px; }
.primary-btn { background: var(--accent-blue); color: #fff; padding: var(--space-sm) var(--space-lg); border-radius: var(--radius-md); }
.primary-btn:hover:not(:disabled) { background: #4d9bff; }
.ghost-btn { background: var(--bg-tertiary); color: var(--text-primary); padding: var(--space-sm) var(--space-lg); border-radius: var(--radius-md); }
.danger-btn { background: var(--accent-red); color: #fff; padding: var(--space-sm) var(--space-lg); border-radius: var(--radius-md); }
.error-banner { background: rgba(248,81,73,.15); color: var(--accent-red); padding: var(--space-sm) var(--space-md); border-radius: var(--radius-md); margin-bottom: var(--space-md); font-size: var(--font-sm); }
.hint { color: var(--text-secondary); padding: var(--space-lg); }

.card-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(260px, 1fr)); gap: var(--space-lg); }
.agent-card { background: var(--bg-secondary); border: 1px solid var(--border-subtle); border-radius: var(--radius-lg); padding: var(--space-lg); cursor: pointer; transition: all var(--transition-fast); }
.agent-card:hover { border-color: var(--border-accent); transform: translateY(-2px); box-shadow: var(--shadow-md); }
.card-top { display: flex; gap: var(--space-md); align-items: center; margin-bottom: var(--space-md); }
.avatar { width: 44px; height: 44px; display: flex; align-items: center; justify-content: center; font-size: 22px; background: var(--bg-tertiary); border-radius: var(--radius-lg); flex-shrink: 0; }
.avatar.big { width: 60px; height: 60px; font-size: 30px; }
.card-title .name { font-size: var(--font-lg); font-weight: 600; color: var(--text-primary); }
.card-title .title { font-size: var(--font-xs); color: var(--text-accent); }
.summary { font-size: var(--font-sm); color: var(--text-secondary); line-height: 1.5; min-height: 36px; }
.tags { display: flex; flex-wrap: wrap; gap: 4px; margin: var(--space-sm) 0; }
.tag { font-size: 10px; padding: 2px 8px; background: var(--bg-tertiary); color: var(--text-secondary); border-radius: 10px; }
.card-foot { display: flex; justify-content: space-between; align-items: center; margin-top: var(--space-sm); }
.id-card { font-size: 10px; color: var(--text-muted); font-family: var(--font-mono); }
.badges { display: inline-flex; gap: 4px; align-items: center; }
.badge-clone { font-size: 10px; padding: 1px 6px; background: rgba(163,113,247,.2); color: var(--accent-purple); border-radius: 8px; }
.badge-leader { font-size: 10px; padding: 1px 6px; background: rgba(56,139,253,.2); color: var(--accent-blue); border-radius: 8px; }
.badge-creator { font-size: 10px; padding: 1px 6px; background: rgba(210,153,34,.2); color: var(--accent-yellow, #d29922); border-radius: 8px; }
.badge-generated { font-size: 10px; padding: 1px 6px; background: rgba(63,185,80,.2); color: var(--accent-green); border-radius: 8px; }
.empty { grid-column: 1/-1; text-align: center; padding: var(--space-2xl); color: var(--text-muted); }

.modal-overlay { position: fixed; inset: 0; background: rgba(0,0,0,.6); display: flex; align-items: center; justify-content: center; z-index: 1000; }
.modal { background: var(--bg-primary); border: 1px solid var(--border-primary); border-radius: var(--radius-xl); padding: var(--space-2xl); width: 520px; max-width: 92vw; max-height: 88vh; overflow-y: auto; }
.modal h3 { font-size: var(--font-2xl); color: var(--text-primary); margin-bottom: var(--space-xs); }
.detail-head { display: flex; gap: var(--space-lg); align-items: center; margin-bottom: var(--space-lg); }
.detail-head h3 { margin: 0; }
.detail-head .title { color: var(--text-accent); font-size: var(--font-sm); }
.detail-section { border-top: 1px solid var(--border-subtle); padding: var(--space-md) 0; }
.detail-section h4 { font-size: var(--font-sm); color: var(--text-secondary); margin-bottom: var(--space-sm); }
.detail-section p { font-size: var(--font-base); color: var(--text-primary); line-height: 1.6; }
.back-side { background: rgba(210,153,34,.06); border-radius: var(--radius-md); padding: var(--space-md); }
.resume-row { display: flex; gap: var(--space-md); font-size: var(--font-sm); margin: 4px 0; }
.resume-row .k { color: var(--text-secondary); min-width: 72px; flex-shrink: 0; }
.exp-list { margin: 0; padding-left: var(--space-lg); color: var(--text-primary); }
.prompt-box { background: var(--bg-base); border: 1px solid var(--border-subtle); border-radius: var(--radius-md); padding: var(--space-md); font-family: var(--font-mono); font-size: var(--font-xs); white-space: pre-wrap; max-height: 160px; overflow-y: auto; color: var(--text-secondary); }
.modal-actions { display: flex; justify-content: flex-end; gap: var(--space-sm); margin-top: var(--space-lg); }
.form-group { margin-bottom: var(--space-md); }
.form-group label { display: block; font-size: var(--font-xs); color: var(--text-secondary); margin-bottom: 4px; }
.form-group input, .form-group textarea, .form-group select { width: 100%; }
.form-group select { background: var(--bg-input); color: var(--text-primary); border: 1px solid var(--border-primary); border-radius: var(--radius-md); padding: var(--space-sm) var(--space-md); font-size: var(--font-base); }
.field-hint { font-size: var(--font-xs); color: var(--accent-yellow); margin-top: 4px; }
</style>
