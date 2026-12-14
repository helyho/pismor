<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRouter } from 'vue-router'
import { useQuery } from '@tanstack/vue-query'
import { ElMessage } from 'element-plus'

import { api, ApiError, rebuildEntryVector } from '@/api/client'
import type { ReviewDetail } from '@/api/types'
import { formatDateTime } from '@/utils/format'
import { VARIANT_LABELS } from '@/utils/labels'

const router = useRouter()

interface Target {
  user_source: string
  user_id: string
  entry_id: string
}

const props = defineProps<{
  modelValue: boolean
  target: Target | null
  editable?: boolean
}>()

const emit = defineEmits<{
  'update:modelValue': [value: boolean]
  edit: []
}>()

const visible = computed({
  get: () => props.modelValue,
  set: (value: boolean) => emit('update:modelValue', value),
})

const query = useQuery<ReviewDetail>({
  queryKey: computed(() => [
    'entry-detail',
    props.target?.user_source,
    props.target?.user_id,
    props.target?.entry_id,
  ]),
  queryFn: () => {
    if (!props.target) throw new Error('no target')
    const params = new URLSearchParams({
      user_source: props.target.user_source,
      user_id: props.target.user_id,
      entry_id: props.target.entry_id,
    })
    return api<ReviewDetail>(`/review/entry?${params.toString()}`)
  },
  enabled: computed(() => props.modelValue && props.target !== null),
})

const detail = computed(() => query.data.value)
const rebuilding = ref(false)

// has_vector: null = 向量未启用；false = 缺失；true = 已建立
const embeddingEnabled = computed(() => {
  const value = detail.value?.entry.has_vector
  return value === true || value === false
})
const vectorLabel = computed(() => {
  const value = detail.value?.entry.has_vector
  if (value === true) return '已建立'
  if (value === false) return '缺失'
  return '未启用'
})
const vectorTagType = computed(() => {
  const value = detail.value?.entry.has_vector
  if (value === true) return 'success' as const
  if (value === false) return 'warning' as const
  return 'info' as const
})

function errorText(value: unknown): string {
  if (value instanceof ApiError) {
    const info = value.detail as any
    if (typeof info === 'string') return info
    if (info?.message) return String(info.message)
  }
  return value instanceof Error ? value.message : String(value)
}

async function rebuildVector(): Promise<void> {
  if (!props.target || rebuilding.value) return
  rebuilding.value = true
  try {
    const result = await rebuildEntryVector({
      user_source: props.target.user_source,
      user_id: props.target.user_id,
      entry_id: props.target.entry_id,
    })
    ElMessage.success(result.had_vector ? '向量已重建' : '向量已补齐')
    await query.refetch()
  } catch (error) {
    ElMessage.error(`向量重建失败：${errorText(error)}`)
  } finally {
    rebuilding.value = false
  }
}

const statusLabels: Record<string, string> = {
  pending_review: '待复核',
  orphan_topic: '观察区',
  active: '启用',
  degraded: '降级',
  archived: '归档',
}

const historyLabels: Record<string, string> = {
  confirm: '确认保留',
  remove: '移除',
  fix: '修正',
  flagged: '标记',
  audit_pending: '审计待处理',
  expired: '过期',
  apply_failed: '应用失败',
}

function statusLabel(status: string): string {
  return statusLabels[status] ?? status
}

function historyLabel(decision: string): string {
  return historyLabels[decision] ?? decision
}

function goUser(): void {
  if (!detail.value) return
  router.push({
    name: 'user-detail',
    params: { source: detail.value.entry.user_source, user: detail.value.entry.user_id },
  })
  visible.value = false
}
</script>

<template>
  <el-drawer v-model="visible" title="记忆详情" size="760px">
    <el-skeleton v-if="query.isLoading.value" :rows="10" animated />
    <el-alert
      v-else-if="query.isError.value"
      type="error"
      show-icon
      :closable="false"
      :title="`加载记忆失败：${String(query.error.value)}`"
    />
    <template v-else-if="detail">
      <div class="drawer-summary">{{ detail.entry.summary }}</div>

      <el-alert
        v-if="detail.entry.conflict_with"
        class="drawer-alert"
        :type="detail.entry.status === 'archived' ? 'info' : 'warning'"
        show-icon
        :closable="false"
        :title="
          detail.entry.status === 'archived'
            ? '历史冲突记录（记忆已归档，仅留痕）'
            : '存在未消解的冲突'
        "
      >
        <div v-for="conflict in detail.conflicts" :key="conflict.id" class="conflict-row">
          <el-tag size="small" type="warning">{{ statusLabel(conflict.status) }}</el-tag>
          <span>{{ conflict.summary }}</span>
          <span class="muted">{{ conflict.id }}</span>
        </div>
      </el-alert>

      <div class="meta-grid">
        <div class="meta-item">
          <span class="meta-label">来源</span>
          <span class="meta-value">{{ detail.entry.user_source }}</span>
        </div>
        <div class="meta-item">
          <span class="meta-label">用户 ID</span>
          <el-button link type="primary" class="user-link user-id" @click="goUser">
            {{ detail.entry.user_id }}
          </el-button>
        </div>
        <div class="meta-item">
          <span class="meta-label">维度</span>
          <span class="meta-value">{{ detail.entry.dimension }}</span>
        </div>
        <div class="meta-item">
          <span class="meta-label">主题</span>
          <span class="meta-value">{{ detail.entry.topic }}</span>
        </div>
        <div class="meta-item">
          <span class="meta-label">形态</span>
          <span class="meta-value">{{ VARIANT_LABELS[detail.entry.variant] ?? detail.entry.variant }}</span>
        </div>
        <div class="meta-item">
          <span class="meta-label">形态序号</span>
          <span class="meta-value">{{ detail.entry.variant_seq }}</span>
        </div>
        <div class="meta-item">
          <span class="meta-label">状态</span>
          <span class="meta-value">{{ statusLabel(detail.entry.status) }}</span>
        </div>
        <div class="meta-item">
          <span class="meta-label">向量</span>
          <el-tag size="small" :type="vectorTagType">{{ vectorLabel }}</el-tag>
        </div>
        <div class="meta-item">
          <span class="meta-label">置信度</span>
          <span class="meta-value confidence-value">
            <span class="confidence-track">
              <span
                class="confidence-fill"
                :class="{ low: detail.entry.confidence < 0.85 }"
                :style="{ width: `${Math.round(detail.entry.confidence * 100)}%` }"
              />
            </span>
            <span class="confidence-num">{{ detail.entry.confidence.toFixed(2) }}</span>
          </span>
        </div>
        <div class="meta-item">
          <span class="meta-label">强化次数</span>
          <span class="meta-value">{{ detail.entry.reinforcements }} 次</span>
        </div>
        <div class="meta-item">
          <span class="meta-label">最近强化</span>
          <span class="meta-value muted-value">{{ formatDateTime(detail.entry.last_reinforced_at) }}</span>
        </div>
        <div class="meta-item">
          <span class="meta-label">更新时间</span>
          <span class="meta-value muted-value">{{ formatDateTime(detail.entry.updated_at) }}</span>
        </div>
        <div v-if="detail.entry.degraded_reason" class="meta-item span-2">
          <span class="meta-label">降级原因</span>
          <span class="meta-value">{{ detail.entry.degraded_reason }}</span>
        </div>
      </div>

      <section class="drawer-section">
        <h4>内容</h4>
        <pre class="body-text">{{ detail.entry.body }}</pre>
      </section>

      <section class="drawer-section">
        <h4>证据链 <span class="muted">{{ detail.sources.length }}</span></h4>
        <el-table :data="detail.sources" size="small" empty-text="暂无证据">
          <el-table-column prop="kind" label="类型" width="90" />
          <el-table-column prop="origin_type" label="来源" width="100" />
          <el-table-column prop="origin_ref" label="引用" min-width="150" show-overflow-tooltip />
          <el-table-column prop="quote" label="原文" min-width="220" show-overflow-tooltip />
        </el-table>
      </section>

      <section v-if="detail.entry.review_reason" class="drawer-section">
        <h4>复核原因</h4>
        <div class="reason-text">{{ detail.entry.review_reason }}</div>
      </section>

      <section class="drawer-section">
        <h4>处理历史</h4>
        <el-table :data="detail.history" size="small" empty-text="暂无处理历史">
          <el-table-column label="处理结果" width="110">
            <template #default="{ row }">{{ historyLabel(row.decision) }}</template>
          </el-table-column>
          <el-table-column prop="actor" label="操作者" width="100" />
          <el-table-column label="时间" width="190">
            <template #default="{ row }">{{ formatDateTime(row.ts) }}</template>
          </el-table-column>
          <el-table-column prop="note" label="备注" min-width="160" show-overflow-tooltip />
        </el-table>
      </section>

      <section v-if="detail.clarifications.length" class="drawer-section">
        <h4>待确认问题</h4>
        <el-alert
          v-for="clarification in detail.clarifications"
          :key="`${clarification.issued_at}-${clarification.question}`"
          type="info"
          :closable="false"
          :title="clarification.question"
          :description="`涉及：${clarification.conflicting_ids.join('、')}；有效期 ${clarification.ttl_days} 天`"
        />
      </section>

      <div v-if="editable" class="drawer-actions">
        <el-button type="primary" @click="emit('edit')">编辑记忆</el-button>
        <el-button
          :loading="rebuilding"
          :disabled="!embeddingEnabled"
          :title="embeddingEnabled ? '' : '嵌入服务未启用'"
          @click="rebuildVector"
        >
          重建向量
        </el-button>
      </div>
    </template>
  </el-drawer>
</template>

<style scoped>
.user-link {
  padding: 0;
  font-weight: 400;
}

.drawer-summary {
  font-size: 18px;
  font-weight: 600;
  line-height: 1.5;
  margin-bottom: 12px;
}

.drawer-alert {
  margin-bottom: 12px;
}

.conflict-row {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 6px;
}

.meta-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px 28px;
  padding-bottom: 18px;
  margin-bottom: 4px;
  border-bottom: 1px solid var(--app-border);
}

.meta-item {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
}

.meta-item.span-2 {
  grid-column: 1 / -1;
}

.meta-label {
  color: var(--app-muted);
  font-size: 12px;
}

.meta-value {
  font-size: 14px;
  line-height: 1.5;
  color: var(--app-text);
  word-break: break-word;
}

.meta-value.muted-value {
  color: var(--app-muted);
  font-size: 13px;
}

.meta-item :deep(.el-button) {
  align-self: flex-start;
  padding: 0;
}

.meta-item :deep(.el-tag) {
  align-self: flex-start;
}

.meta-item .topic-select {
  width: 100%;
}

.confidence-value {
  display: flex;
  align-items: center;
  gap: 8px;
}

.confidence-track {
  flex: 1;
  max-width: 120px;
  height: 4px;
  border-radius: 999px;
  background: #e8edf4;
  overflow: hidden;
}

.confidence-fill {
  display: block;
  height: 100%;
  border-radius: inherit;
  background: var(--app-primary);
}

.confidence-fill.low {
  background: var(--app-warning);
}

.confidence-num {
  font-size: 13px;
  color: var(--app-muted);
  font-variant-numeric: tabular-nums;
}

.drawer-section {
  margin-top: 20px;
}

.drawer-actions {
  margin-top: 24px;
  padding-top: 16px;
  border-top: 1px solid var(--el-border-color-lighter);
}

.drawer-section h4 {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 0 0 10px;
  font-size: 14px;
  font-weight: 600;
}

.drawer-section h4::before {
  content: "";
  width: 3px;
  height: 14px;
  border-radius: 2px;
  background: var(--app-primary);
}

.body-text {
  margin: 0;
  padding: 14px 16px;
  white-space: pre-wrap;
  word-break: break-word;
  background: #f8fafc;
  border: 1px solid #eef2f7;
  border-radius: 12px;
  font-family: inherit;
  line-height: 1.7;
}

.drawer-section :deep(.el-table) {
  --el-table-border-color: var(--app-border);
  --el-table-header-bg-color: var(--app-surface-soft);
  --el-table-row-hover-bg-color: #f6f8fd;
}

.drawer-section :deep(.el-table th.el-table__cell) {
  color: var(--app-muted);
  font-weight: 600;
}
.reason-text {
  line-height: 1.6;
  white-space: pre-wrap;
  word-break: break-word;
}
</style>
