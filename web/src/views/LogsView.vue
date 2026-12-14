<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { Refresh, Search } from '@element-plus/icons-vue'

import { api } from '@/api/client'
import type { AdminAudit, AdminAuditFacets, AdminAuditList } from '@/api/types'
import { formatDateTime } from '@/utils/format'

const page = ref(1)
const pageSize = ref(20)
const action = ref('')
const actor = ref('')
const target = ref('')
const since = ref<Date | null>(null)
const until = ref<Date | null>(null)

const items = ref<AdminAudit[]>([])
const total = ref(0)
const facets = ref<AdminAuditFacets>({ actions: [], actors: [] })
const loading = ref(false)
const error = ref('')

function query(): string {
  const params = new URLSearchParams({
    limit: String(pageSize.value),
    offset: String((page.value - 1) * pageSize.value),
  })
  if (action.value) params.set('action', action.value)
  if (actor.value.trim()) params.set('actor', actor.value.trim())
  if (target.value.trim()) params.set('target', target.value.trim())
  if (since.value) params.set('since', since.value.toISOString())
  if (until.value) params.set('until', until.value.toISOString())
  return params.toString()
}

async function load(): Promise<void> {
  loading.value = true
  error.value = ''
  try {
    const [list, f] = await Promise.all([
      api<AdminAuditList>(`/system/audit?${query()}`),
      api<AdminAuditFacets>('/system/audit/facets'),
    ])
    items.value = list.items
    total.value = list.total
    facets.value = f
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e)
  } finally {
    loading.value = false
  }
}

function search(): void {
  page.value = 1
  void load()
}

function reset(): void {
  action.value = ''
  actor.value = ''
  target.value = ''
  since.value = null
  until.value = null
  search()
}

function onPage(next: number): void {
  page.value = next
  void load()
}

function onSize(next: number): void {
  pageSize.value = next
  page.value = 1
  void load()
}

function formatDetail(detail: string | null): string {
  if (!detail) return ''
  try {
    return JSON.stringify(JSON.parse(detail), null, 2)
  } catch {
    return detail
  }
}

onMounted(load)
</script>

<template>
  <div class="logs-view">
    <div class="logs-head">
      <div>
        <h2>操作日志</h2>
        <p class="muted">best-effort 记录，允许缺失；用于排障与操作回看，不作为合规凭据。</p>
      </div>
      <el-button :icon="Refresh" :loading="loading" @click="load">刷新</el-button>
    </div>

    <el-card shadow="never" class="gap">
      <el-form label-position="top" class="filter-form" @submit.prevent>
        <div class="filters">
          <el-form-item label="动作">
            <el-select v-model="action" clearable placeholder="全部动作" class="filter-action" @change="search">
              <el-option v-for="a in facets.actions" :key="a" :label="a" :value="a" />
            </el-select>
          </el-form-item>
          <el-form-item label="操作者">
            <el-input v-model="actor" clearable placeholder="如 admin / api" class="filter-text" @keyup.enter="search" />
          </el-form-item>
          <el-form-item label="对象前缀">
            <el-input v-model="target" clearable placeholder="如 entry:" class="filter-text" @keyup.enter="search" />
          </el-form-item>
          <el-form-item label="起始时间">
            <el-date-picker v-model="since" type="datetime" placeholder="不限" class="filter-date" />
          </el-form-item>
          <el-form-item label="结束时间">
            <el-date-picker v-model="until" type="datetime" placeholder="不限" class="filter-date" />
          </el-form-item>
        </div>
        <div class="filter-actions">
          <span class="muted">共 {{ total }} 条</span>
          <div class="filter-buttons">
            <el-button @click="reset">重置</el-button>
            <el-button type="primary" :icon="Search" @click="search">查询</el-button>
          </div>
        </div>
      </el-form>
    </el-card>

    <el-alert v-if="error" :title="error" type="error" show-icon :closable="false" class="gap" />

    <el-card shadow="never" class="gap">
      <el-table v-loading="loading" :data="items" stripe>
        <el-table-column type="expand">
          <template #default="{ row }">
            <pre class="detail">{{ formatDetail(row.detail) || '（无详情）' }}</pre>
          </template>
        </el-table-column>
        <el-table-column label="时间" width="190">
          <template #default="{ row }">{{ formatDateTime(row.ts) }}</template>
        </el-table-column>
        <el-table-column label="操作者" width="130" prop="actor" />
        <el-table-column label="动作" width="200" prop="action" show-overflow-tooltip />
        <el-table-column label="对象" min-width="240" prop="target" show-overflow-tooltip />
        <template #empty>
          <span class="muted">没有匹配的日志。</span>
        </template>
      </el-table>
      <div class="pager">
        <el-pagination
          :current-page="page"
          :page-size="pageSize"
          :page-sizes="[20, 50, 100]"
          :total="total"
          layout="total, sizes, prev, pager, next"
          @current-change="onPage"
          @size-change="onSize"
        />
      </div>
    </el-card>
  </div>
</template>

<style scoped>
.logs-view {
  max-width: 1120px;
}
.logs-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 16px;
  margin-bottom: 12px;
}
.logs-head h2 {
  margin: 0 0 4px;
}
.gap {
  margin-top: 12px;
}
.filters {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
  gap: 12px 14px;
}
.filters :deep(.el-form-item) {
  margin: 0;
}
.filter-form :deep(.el-form-item__label) {
  color: var(--app-muted);
  font-size: 12px;
  font-weight: 600;
}
.filter-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  margin-top: 14px;
  padding-top: 14px;
  border-top: 1px solid var(--app-border);
}
.filter-buttons {
  display: flex;
  align-items: center;
  gap: 8px;
}
.filter-action {
  width: 100%;
}
.filter-text {
  width: 100%;
}
.filter-date {
  width: 100%;
}
.detail {
  margin: 0;
  padding: 8px 12px;
  white-space: pre-wrap;
  word-break: break-all;
  font-size: 12px;
  color: var(--el-text-color-regular);
  background: var(--el-fill-color-lighter);
  border-radius: 6px;
}
.pager {
  display: flex;
  justify-content: flex-end;
  margin-top: 12px;
}
</style>
