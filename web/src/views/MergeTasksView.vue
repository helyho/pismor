<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'

import { api, ApiError } from '@/api/client'
import type { MergeTask, MergeTaskList } from '@/api/types'
import { formatDateTime } from '@/utils/format'

const router = useRouter()
const tasks = ref<MergeTask[]>([])
const total = ref(0)
const status = ref<'open' | 'done' | 'dismissed' | ''>('open')
const loading = ref(false)
const error = ref('')

async function load(): Promise<void> {
  loading.value = true
  error.value = ''
  try {
    const query = `?status=${status.value || 'all'}&limit=200`
    const data = await api<MergeTaskList>(`/merge-tasks${query}`)
    tasks.value = data.items
    total.value = data.total
  } catch (e) {
    error.value = e instanceof ApiError ? e.message : String(e)
  } finally {
    loading.value = false
  }
}

function counts(task: any): Array<{ topic: string; count: number }> {
  try {
    const proposal = JSON.parse(task.proposal_json || '{}') as {
      topic_counts?: Record<string, number>
    }
    return Object.entries(proposal.topic_counts ?? {})
      .map(([topic, count]) => ({ topic, count }))
      .sort((a, b) => b.count - a.count)
  } catch {
    return []
  }
}

function openUser(task: any): void {
  router.push({
    name: 'user-detail',
    params: { source: task.user_source, user: task.user_id },
  })
}

async function resolve(task: any, next: 'done' | 'dismissed'): Promise<void> {
  try {
    const result = await ElMessageBox.prompt(
      '备注（可选）',
      next === 'done' ? '标记任务已完成' : '忽略该任务',
      { inputPlaceholder: '例如：已合并 format 下两条格式禁忌', confirmButtonText: '提交' },
    )
    await api(`/merge-tasks/${task.id}/resolve`, {
      method: 'POST',
      body: JSON.stringify({ status: next, note: result.value || null }),
    })
    ElMessage.success(next === 'done' ? '任务已完成' : '任务已忽略')
    await load()
  } catch (e) {
    if (e === 'cancel' || e === 'close') return
    ElMessage.error(e instanceof ApiError ? e.message : String(e))
  }
}

onMounted(load)
</script>

<template>
  <div class="merge-page">
    <div class="page-head">
      <div>
        <h2>归并任务</h2>
        <p class="page-subtitle">
          taboo 条目过多的用户会生成归并任务，按主题分布决定每条主题保留哪一条。
        </p>
      </div>
      <el-button :loading="loading" @click="load">刷新</el-button>
    </div>
    <div class="merge-toolbar">
      <el-select v-model="status" style="width: 160px" @change="load">
        <el-option label="待处理" value="open" />
        <el-option label="已完成" value="done" />
        <el-option label="已忽略" value="dismissed" />
        <el-option label="全部" value="" />
      </el-select>
      <span class="muted">共 {{ total }} 条</span>
    </div>

    <el-alert v-if="error" :title="error" type="error" show-icon :closable="false" />
    <el-empty v-else-if="!loading && !tasks.length" description="没有归并任务" />

    <el-table v-else v-loading="loading" :data="tasks" stripe>
      <el-table-column label="用户" min-width="220">
        <template #default="{ row }">
          <el-link type="primary" @click="openUser(row)">{{ row.user_id }}</el-link>
          <div class="muted">{{ row.user_source }}</div>
        </template>
      </el-table-column>
      <el-table-column prop="taboo_count" label="taboo 条数" width="110" />
      <el-table-column label="主题分布" min-width="260">
        <template #default="{ row }">
          <el-tag
            v-for="item in counts(row)"
            :key="item.topic"
            class="topic-tag"
            size="small"
            type="info"
          >
            {{ item.topic }} × {{ item.count }}
          </el-tag>
          <span v-if="!counts(row).length" class="muted">无明细</span>
        </template>
      </el-table-column>
      <el-table-column label="更新时间" width="170">
        <template #default="{ row }">{{ formatDateTime(row.updated_at) }}</template>
      </el-table-column>
      <el-table-column label="操作" width="200">
        <template #default="{ row }">
          <el-button size="small" @click="openUser(row)">查看记忆</el-button>
          <el-button v-if="row.status === 'open'" size="small" type="primary" @click="resolve(row, 'done')">
            完成
          </el-button>
          <el-button v-if="row.status === 'open'" size="small" @click="resolve(row, 'dismissed')">
            忽略
          </el-button>
        </template>
      </el-table-column>
    </el-table>
  </div>
</template>

<style scoped>
.merge-page {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.merge-toolbar {
  display: flex;
  align-items: center;
  gap: 10px;
}
.muted {
  color: var(--el-text-color-secondary);
  font-size: 12px;
}
.topic-tag {
  margin: 0 6px 4px 0;
}
</style>
