<script setup lang="ts">
import { onMounted, ref, watch } from 'vue'
import { projectResourceApi, type ProjectResourceRow } from '../api'

const props = defineProps<{ projectId: string }>()

const rows = ref<ProjectResourceRow[]>([])
const loading = ref(false)
const saving = ref(false)
const error = ref('')
const notice = ref('')

function cloneRows(data: ProjectResourceRow[] | undefined): ProjectResourceRow[] {
  if (!Array.isArray(data)) return []
  return data.map(item => ({
    key: String(item?.key || ''),
    value: String(item?.value || ''),
    note: String(item?.note || ''),
  }))
}

async function load() {
  loading.value = true
  error.value = ''
  notice.value = ''
  try {
    const data = await projectResourceApi.list(props.projectId)
    rows.value = cloneRows(data.resources)
  } catch (e) {
    error.value = (e as Error).message
  } finally {
    loading.value = false
  }
}

function addRow() {
  rows.value.push({ key: '', value: '', note: '' })
  notice.value = ''
}

function removeRow(index: number) {
  rows.value.splice(index, 1)
  notice.value = ''
}

async function save() {
  saving.value = true
  error.value = ''
  notice.value = ''
  try {
    const data = await projectResourceApi.save(props.projectId, rows.value)
    rows.value = cloneRows(data.resources)
    notice.value = '已保存；下一次命令执行或产品重启后生效'
  } catch (e) {
    error.value = (e as Error).message
  } finally {
    saving.value = false
  }
}

onMounted(load)
watch(() => props.projectId, load)
</script>

<template>
  <div class="resources-panel">
    <p class="res-hint">
      每行一条资源：键（环境变量名）、值、备注。保存后键值会作为环境变量注入容器内命令和产品进程；
      模型执行时只能只读看到键和备注，看不到值。
    </p>

    <div v-if="error" class="res-error">{{ error }}</div>
    <div v-if="notice" class="res-notice">{{ notice }}</div>

    <div v-if="loading" class="res-empty">读取中...</div>
    <template v-else>
      <div v-for="(row, index) in rows" :key="index" class="res-row">
        <div class="res-row-head">
          <input
            v-model="row.key"
            class="res-key"
            placeholder="键，如 LLM_API_KEY"
            spellcheck="false"
          />
          <button class="res-del" @click="removeRow(index)">删除</button>
        </div>
        <textarea
          v-model="row.value"
          class="res-value"
          rows="2"
          placeholder="值"
          spellcheck="false"
        ></textarea>
        <input
          v-model="row.note"
          class="res-note"
          placeholder="备注（模型可见，说明这个变量的用途）"
        />
      </div>
      <div v-if="rows.length === 0" class="res-empty">暂无公司资源</div>
    </template>

    <div class="res-actions">
      <button class="res-add" @click="addRow">+ 新增资源</button>
      <button class="res-save" :disabled="saving" @click="save">
        {{ saving ? '保存中...' : '保存资源' }}
      </button>
    </div>
  </div>
</template>

<style scoped>
.resources-panel { padding: var(--space-md); display: flex; flex-direction: column; gap: var(--space-sm); }
.res-hint { font-size: var(--font-xs); color: var(--text-secondary); line-height: 1.5; }
.res-error { background: rgba(248,81,73,.15); color: var(--accent-red); padding: 6px 8px; border-radius: var(--radius-sm); font-size: var(--font-xs); }
.res-notice { background: rgba(63,185,80,.12); color: var(--accent-green); padding: 6px 8px; border-radius: var(--radius-sm); font-size: var(--font-xs); }
.res-empty { color: var(--text-muted); font-size: var(--font-xs); padding: var(--space-md); text-align: center; }
.res-row { background: var(--bg-tertiary); border: 1px solid var(--border-subtle); border-radius: var(--radius-md); padding: var(--space-sm); display: flex; flex-direction: column; gap: 6px; }
.res-row-head { display: flex; gap: 6px; align-items: center; }
.res-key { flex: 1; font-family: var(--font-mono); font-size: var(--font-xs); }
.res-del { background: transparent; color: var(--text-muted); font-size: var(--font-xs); padding: 2px 6px; }
.res-del:hover { color: var(--accent-red); }
.res-value { width: 100%; font-family: var(--font-mono); font-size: var(--font-xs); resize: vertical; }
.res-note { width: 100%; font-size: var(--font-xs); }
.res-actions { display: flex; justify-content: space-between; gap: var(--space-sm); margin-top: var(--space-xs); }
.res-add { background: var(--bg-tertiary); color: var(--text-secondary); font-size: var(--font-xs); padding: 4px 10px; border-radius: var(--radius-sm); }
.res-add:hover { color: var(--text-primary); }
.res-save { background: var(--accent-blue); color: #fff; font-size: var(--font-xs); padding: 4px 12px; border-radius: var(--radius-sm); }
.res-save:disabled { opacity: .6; }
</style>
