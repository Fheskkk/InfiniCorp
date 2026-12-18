<script setup lang="ts">
import { onMounted, onUnmounted, ref } from 'vue'
import { modelConfigApi, type ModelConfigData } from './api'
import TalentPoolView from './components/TalentPoolView.vue'
import ProjectsView from './components/ProjectsView.vue'
import ProjectWorkspace from './components/ProjectWorkspace.vue'
import ModelConfigView from './components/ModelConfigView.vue'
import ModelStatusBanner from './components/ModelStatusBanner.vue'
import ModelEmptyBanner from './components/ModelEmptyBanner.vue'
import {
  checkModelStatus,
  startModelStatusPolling,
  stopModelStatusPolling,
} from './composables/useModelStatus'

type View = 'talent' | 'projects' | 'workspace' | 'model-config'
const view = ref<View>('projects')
const workspaceProjectId = ref<string>('')
const modelConfigReady = ref(false)
const hasModels = ref(false)
const modelConfigError = ref('')

async function refreshModelConfig() {
  try {
    const data: ModelConfigData = await modelConfigApi.get()
    hasModels.value = data.channels.some(channel => channel.models.length > 0)
    modelConfigError.value = ''
  } catch (e) {
    hasModels.value = false
    modelConfigError.value = (e as Error).message
  } finally {
    modelConfigReady.value = true
  }
}

function openModelConfig() {
  view.value = 'model-config'
  refreshModelConfig()
}

function openWorkspace(projectId: string) {
  workspaceProjectId.value = projectId
  view.value = 'workspace'
}

function backToProjects() {
  view.value = 'projects'
  workspaceProjectId.value = ''
}

// 渠道、密钥或模型改动后，立刻按新配置检测一次模型是否可用
function onModelConfigChanged() {
  refreshModelConfig()
  checkModelStatus()
}

onMounted(() => {
  refreshModelConfig()
  startModelStatusPolling()
})
onUnmounted(stopModelStatusPolling)
</script>

<template>
  <div class="app">
    <!-- 顶部导航 -->
    <nav class="top-nav">
      <div class="brand">
        <div class="brand-logo">无</div>
        <div class="brand-text">
          <div class="brand-title">InfiniCorp</div>
          <div class="brand-sub">无限公司</div>
        </div>
      </div>
      <div class="nav-tabs">
        <button :class="{ active: view === 'projects' || view === 'workspace' }" @click="backToProjects">🏢 公司</button>
        <button :class="{ active: view === 'talent' }" @click="view = 'talent'">🧑‍💼 人才库</button>
        <button :class="{ active: view === 'model-config' }" @click="openModelConfig">🧩 智能体模型</button>
      </div>
    </nav>

    <!-- 项目工作区的顶栏是绝对定位、会盖住这里的提示条，工作区内部自己显示一份 -->
    <ModelEmptyBanner
      v-if="modelConfigReady && !hasModels && view !== 'workspace'"
      :error="modelConfigError"
      @open-config="openModelConfig"
    />
    <ModelStatusBanner v-if="view !== 'workspace'" @open-config="openModelConfig" />

    <!-- 视图区 -->
    <div class="view-area">
      <TalentPoolView v-if="view === 'talent'" />
      <ProjectsView
        v-else-if="view === 'projects'"
        :models-configured="hasModels"
        @open="openWorkspace"
      />
      <ProjectWorkspace
        v-else-if="view === 'workspace'"
        :projectId="workspaceProjectId"
        :models-missing="modelConfigReady && !hasModels"
        :model-config-error="modelConfigError"
        @back="backToProjects"
        @open-model-config="openModelConfig"
      />
      <ModelConfigView v-else-if="view === 'model-config'" @changed="onModelConfigChanged" />
    </div>
  </div>
</template>

<style scoped>
.app { display: flex; flex-direction: column; height: 100vh; width: 100vw; overflow: hidden; }
.top-nav {
  display: flex; align-items: center; justify-content: space-between;
  padding: 0 var(--space-xl); height: 52px; flex-shrink: 0;
  background: var(--bg-primary); border-bottom: 1px solid var(--border-subtle);
}
.brand { display: flex; align-items: center; gap: var(--space-md); }
.brand-logo {
  width: 32px; height: 32px; display: flex; align-items: center; justify-content: center;
  background: linear-gradient(135deg, var(--accent-blue), var(--accent-purple));
  color: #fff; font-size: 16px; font-weight: 700; border-radius: var(--radius-md);
}
.brand-title { font-size: var(--font-lg); font-weight: 700; color: var(--text-primary); line-height: 1.1; }
.brand-sub { font-size: var(--font-xs); color: var(--text-muted); }
.nav-tabs { display: flex; gap: var(--space-sm); }
.nav-tabs button {
  background: transparent; color: var(--text-secondary); padding: var(--space-sm) var(--space-lg);
  border-radius: var(--radius-md); font-size: var(--font-base);
}
.nav-tabs button:hover { background: var(--bg-hover); color: var(--text-primary); }
.nav-tabs button.active { background: var(--bg-active); color: var(--text-primary); }
.view-area { flex: 1; display: flex; overflow: hidden; min-height: 0; }
</style>
