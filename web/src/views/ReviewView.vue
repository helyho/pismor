<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useMutation, useQuery, useQueryClient } from '@tanstack/vue-query'
import { ElMessage, ElMessageBox } from 'element-plus'
import 'element-plus/es/components/message/style/css'
import 'element-plus/es/components/message-box/style/css'
import { Check, Close, Delete, Edit, EditPen, Refresh, Search } from '@element-plus/icons-vue'

import { api, ApiError } from '@/api/client'
import type {
  ReviewConflict,
  ReviewDecision,
  ReviewDecisionPayload,
  ReviewDecisionResult,
  ReviewDetail,
  ReviewFacets,
  ReviewQueue,
  ReviewQueueItem,
} from '@/api/types'
import { useAuthStore } from '@/auth'
import EntryDetailDrawer from '@/components/EntryDetailDrawer.vue'
import EntryEditDialog from '@/components/EntryEditDialog.vue'
import { formatDateTime } from '@/utils/format'
import { VARIANT_LABELS } from '@/utils/labels'

const auth = useAuthStore()
// 编辑要先读条目详情（memory.read）再保存（memory.write），两个能力都要求
const canEdit = computed(() => auth.can('memory.read') && auth.can('memory.write'))
const queryClient = useQueryClient()
const router = useRouter()
const route = useRoute()

const page = ref(1)
const pageSize = ref(20)
const dimension = ref('')
const source = ref('')
const userId = ref('')
const qInput = ref('')
const q = ref('')
const order = ref<'oldest' | 'newest'>('oldest')
const selectedKey = ref<string | null>(null)
const pendingIndex = ref(0)
const note = ref('')
const targetTopic = ref('')
const targetEntryId = ref('')
const fixVisible = ref(false)
const fixSummary = ref('')
const fixBody = ref('')
const locatingEntryId = ref('')

// 从用户详情页「待确认问题」跳转进来：套用来源/用户筛选并锁定目标记录。
function applyRouteTarget(): void {
  const query = route.query
  if (typeof query.user_source === 'string') source.value = query.user_source
  if (typeof query.user_id === 'string') userId.value = query.user_id
  locatingEntryId.value = typeof query.entry_id === 'string' ? query.entry_id : ''
  page.value = 1
}

applyRouteTarget()

watch(
  () => route.query,
  () => applyRouteTarget(),
)

function clearTargetQuery(): void {
  locatingEntryId.value = ''
  page.value = 1
  if (Object.keys(route.query).length) {
    void router.replace({ name: 'review', query: {} })
  }
}

// 退出定位：保留来源/用户筛选，只放开 entry_id。
function showUserQueue(): void {
  locatingEntryId.value = ''
  page.value = 1
  const query = { ...route.query }
  delete query.entry_id
  void router.replace({ name: 'review', query })
}

const queueQuery = useQuery<ReviewQueue>({
  queryKey: computed(() => [
    'review-queue',
    page.value,
    pageSize.value,
    dimension.value,
    source.value,
    userId.value,
    locatingEntryId.value,
    q.value,
    order.value,
  ]),
  queryFn: () => {
    const params = new URLSearchParams({
      page: String(page.value),
      page_size: String(pageSize.value),
      order: order.value,
    })
    if (dimension.value) params.set('dimension', dimension.value)
    if (source.value) params.set('user_source', source.value)
    if (userId.value) params.set('user_id', userId.value)
    if (locatingEntryId.value) params.set('entry_id', locatingEntryId.value)
    if (q.value) params.set('q', q.value)
    return api<ReviewQueue>(`/review/queue?${params.toString()}`)
  },
})

const {
  data: queueData,
  isLoading: queueLoading,
  isError: queueIsError,
  error: queueError,
  refetch: refetchQueue,
} = queueQuery

const facetsQuery = useQuery<ReviewFacets>({
  queryKey: ['review-facets'],
  queryFn: () => api<ReviewFacets>('/review/facets'),
})

const items = computed(() => queueData.value?.items ?? [])
const total = computed(() => queueData.value?.total ?? 0)
const dimensionOptions = computed(() => facetsQuery.data.value?.dimensions ?? [])
const sourceOptions = computed(() => facetsQuery.data.value?.sources ?? [])

function keyOf(item: ReviewQueueItem): string {
  return [item.user_source, item.user_id, item.entry_id].join('\u0000')
}

const selected = computed(
  () => items.value.find((item) => keyOf(item) === selectedKey.value) ?? null,
)

watch(
  items,
  (list) => {
    if (!list.length) {
      selectedKey.value = null
      return
    }
    if (!list.some((item) => keyOf(item) === selectedKey.value)) {
      selectedKey.value = keyOf(list[0])
    }
  },
  { immediate: true },
)

const detailQuery = useQuery<ReviewDetail>({
  queryKey: computed(() => ['review-detail', selectedKey.value]),
  queryFn: () => {
    const item = selected.value
    if (!item) throw new Error('no selection')
    const params = new URLSearchParams({
      user_source: item.user_source,
      user_id: item.user_id,
      entry_id: item.entry_id,
    })
    return api<ReviewDetail>(`/review/entry?${params.toString()}`)
  },
  enabled: computed(() => selected.value !== null),
})

const {
  data: detailData,
  isLoading: detailLoading,
  isError: detailIsError,
  error: detailError,
  refetch: refetchDetail,
} = detailQuery

const detail = computed(() => detailData.value)

watch(selectedKey, () => {
  note.value = ''
})

const statusLabels: Record<string, string> = {
  pending_review: '待复核',
  orphan_topic: '观察区',
  active: '启用',
  degraded: '降级',
  archived: '归档',
}

const variantLabels: Record<string, string> = VARIANT_LABELS

const decisionLabels: Record<ReviewDecision, string> = {
  confirm: '确认保留',
  remove: '移除',
  fix: '修正',
  dismiss: '忽略',
}

const historyLabels: Record<string, string> = {
  confirm: '确认保留',
  remove: '移除',
  fix: '修正',
  flagged: '标记',
  audit_pending: '审计待处理',
  audit_dismissed: '已忽略',
  expired: '过期',
  apply_failed: '应用失败',
}

function statusLabel(status: string): string {
  return statusLabels[status] ?? status
}

function historyLabel(decision: string): string {
  return historyLabels[decision] ?? decision
}

const conflictDrawerVisible = ref(false)
const conflictTarget = ref<{
  user_source: string
  user_id: string
  entry_id: string
} | null>(null)

function openConflict(row: unknown): void {
  const entry = detailData.value?.entry
  if (!entry) return
  const conflict = row as ReviewConflict
  conflictTarget.value = {
    user_source: entry.user_source,
    user_id: entry.user_id,
    entry_id: conflict.id,
  }
  conflictDrawerVisible.value = true
}

// 编辑抽屉被详情抽屉和主详情卡片共用，target 指向当前要改的那一条
const editVisible = ref(false)
const editTarget = ref<{
  user_source: string
  user_id: string
  entry_id: string
} | null>(null)

function openEditCurrent(): void {
  const entry = detailData.value?.entry
  if (!entry) return
  editTarget.value = {
    user_source: entry.user_source,
    user_id: entry.user_id,
    entry_id: entry.id,
  }
  editVisible.value = true
}

function editConflict(): void {
  if (!conflictTarget.value) return
  editTarget.value = conflictTarget.value
  editVisible.value = true
  conflictDrawerVisible.value = false
}

// 保存或删除后刷新队列与详情；条目被移出队列时，队列监听会自动选中下一条
async function onEditSaved(): Promise<void> {
  conflictDrawerVisible.value = false
  await refresh()
}

function openUser(): void {
  const entry = detailData.value?.entry
  if (!entry) return
  router.push({
    name: 'user-detail',
    params: { source: entry.user_source, user: entry.user_id },
    query: locatingEntryId.value ? { tab: 'clarifications' } : {},
  })
}

function search(): void {
  q.value = qInput.value.trim()
  page.value = 1
  clearTargetQuery()
}

function resetFilters(): void {
  dimension.value = ''
  source.value = ''
  userId.value = ''
  qInput.value = ''
  q.value = ''
  order.value = 'oldest'
  page.value = 1
  clearTargetQuery()
}

function onPageChange(value: number): void {
  page.value = value
}

watch(
  () => detailData.value?.entry.id,
  () => {
    targetTopic.value = detailData.value?.entry.topic ?? ''
    targetEntryId.value = ''
  },
  { immediate: true },
)

async function refresh(): Promise<void> {
  await refetchQueue()
  if (selected.value) await refetchDetail()
}

function payloadFor(
  decision: ReviewDecision,
  extra: { body?: string; summary?: string; topic?: string; target_id?: string } = {},
): ReviewDecisionPayload | null {
  const item = selected.value
  if (!item) return null
  return {
    user_source: item.user_source,
    user_id: item.user_id,
    entry_id: item.entry_id,
    decision,
    entry_version: detailData.value?.entry.updated_at ?? item.entry_version,
    note: note.value.trim() || undefined,
    ...extra,
  }
}

const decisionMutation = useMutation<ReviewDecisionResult, Error, ReviewDecisionPayload>({
  mutationFn: (payload) =>
    api<ReviewDecisionResult>('/review/decision', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  onSuccess: async (result, payload) => {
    if (result.noop) {
      ElMessage.warning('记忆已被其他人更新，本次判定作废，已刷新')
    } else if (result.invalid_topic) {
      ElMessage.warning('目标主题不在该维度白名单内')
    } else if (result.invalid_target) {
      ElMessage.warning('目标条目不在同一维度，无法合并')
    } else if (result.merged_into) {
      ElMessage.success(`已合并到 ${result.merged_into}`)
    } else if (result.rekeyed_to) {
      ElMessage.success(`已归一为 ${result.rekeyed_to}`)
    } else if (payload.decision === 'fix') {
      ElMessage.success('内容已修正，记忆仍需确认')
    } else if (payload.decision === 'dismiss') {
      ElMessage.success('已忽略该审计待办，条目仍保留在观察区')
    } else {
      ElMessage.success(`${decisionLabels[payload.decision]}已生效`)
    }
    note.value = ''
    await Promise.all([refetchQueue(), refetchDetail()])
    if (!result.noop && payload.decision !== 'fix') {
      const list = items.value
      if (list.length) {
        selectedKey.value = keyOf(list[Math.min(pendingIndex.value, list.length - 1)])
      }
    }
    queryClient.invalidateQueries({ queryKey: ['overview'] })
  },
  onError: (error) => {
    ElMessage.error(error instanceof ApiError ? error.message : String(error))
  },
})

const deciding = computed(() => decisionMutation.isPending.value)

function mutateDecision(payload: ReviewDecisionPayload): void {
  pendingIndex.value = Math.max(
    items.value.findIndex((item) => keyOf(item) === selectedKey.value),
    0,
  )
  decisionMutation.mutate(payload)
}

function confirmSelected(): void {
  if (!selected.value) return
  const current = detailData.value?.entry.topic
  const extra: { topic?: string; target_id?: string } = {}
  if (targetTopic.value && targetTopic.value !== current) {
    extra.topic = targetTopic.value
  }
  if (targetEntryId.value) {
    extra.target_id = targetEntryId.value
  }
  const payload = payloadFor('confirm', extra)
  if (payload) mutateDecision(payload)
}

async function removeSelected(): Promise<void> {
  const item = selected.value
  if (!item) return
  try {
    await ElMessageBox.confirm(
      `确认移除「${item.summary}」？记忆与证据链会一起删除，且不可恢复。`,
      '移除记忆',
      {
        type: 'warning',
        confirmButtonText: '移除',
        cancelButtonText: '取消',
      },
    )
  } catch {
    return
  }
  const payload = payloadFor('remove')
  if (payload) mutateDecision(payload)
}

function dismissSelected(): void {
  const payload = payloadFor('dismiss')
  if (payload) mutateDecision(payload)
}

function openFix(): void {
  if (!detailData.value) return
  fixSummary.value = detailData.value.entry.summary
  fixBody.value = detailData.value.entry.body
  fixVisible.value = true
}

function submitFix(): void {
  if (!fixSummary.value.trim() && !fixBody.value.trim()) {
    ElMessage.warning('摘要和正文至少填写一项')
    return
  }
  const payload = payloadFor('fix', {
    summary: fixSummary.value.trim() || undefined,
    body: fixBody.value.trim() || undefined,
  })
  if (payload) {
    fixVisible.value = false
    mutateDecision(payload)
  }
}

function move(delta: number): void {
  const list = items.value
  if (!list.length) return
  const index = list.findIndex((item) => keyOf(item) === selectedKey.value)
  const next = Math.min(Math.max(index + delta, 0), list.length - 1)
  selectedKey.value = keyOf(list[next])
}

function isTyping(event: KeyboardEvent): boolean {
  const target = event.target as HTMLElement | null
  if (!target) return false
  return (
    target.tagName === 'INPUT' ||
    target.tagName === 'TEXTAREA' ||
    target.isContentEditable ||
    Boolean(target.closest('.el-select'))
  )
}

function onKeydown(event: KeyboardEvent): void {
  if (event.defaultPrevented || event.metaKey || event.ctrlKey || event.altKey) return
  if (isTyping(event)) return
  // 弹窗、抽屉或确认框打开时，单键快捷键一律不响应，避免误触高危动作
  if (document.querySelector('.el-overlay')) return
  switch (event.key.toLowerCase()) {
    case 'j':
      move(1)
      break
    case 'k':
      move(-1)
      break
    case 'a':
      if (detail.value?.entry.status === 'orphan_topic') break
      confirmSelected()
      break
    case 'd':
      void removeSelected()
      break
    case 'f':
      if (detail.value?.entry.status === 'orphan_topic') break
      openFix()
      break
    case 'x':
      if (detail.value?.entry.status === 'orphan_topic') dismissSelected()
      break
    default:
      return
  }
  event.preventDefault()
}

onMounted(() => window.addEventListener('keydown', onKeydown))
onUnmounted(() => window.removeEventListener('keydown', onKeydown))
</script>

<template>
  <div class="page review-page">
    <div class="page-head">
      <div>
        <h2>复核</h2>
        <p class="page-subtitle">按条处理待复核内容，处理完自动进入下一条。</p>
      </div>
      <div class="head-actions">
        <span class="muted">J/K 切换 · A 确认 · D 移除 · F 修正</span>
        <el-button :icon="Refresh" :loading="queueLoading" @click="refresh">刷新</el-button>
      </div>
    </div>

    <el-card shadow="never" class="filter-card">
      <el-form label-position="top" class="filter-form" @submit.prevent>
        <div class="entry-filter-grid">
          <el-form-item label="来源">
            <el-select v-model="source" clearable placeholder="全部来源" @change="search">
              <el-option
                v-for="option in sourceOptions"
                :key="option.value"
                :label="`${option.value} (${option.count})`"
                :value="option.value"
              />
            </el-select>
          </el-form-item>
          <el-form-item label="用户 ID">
            <el-input
              v-model="userId"
              clearable
              placeholder="精确匹配"
              @keyup.enter="search"
              @clear="search"
            />
          </el-form-item>
          <el-form-item label="维度">
            <el-select v-model="dimension" clearable placeholder="全部维度" @change="search">
              <el-option
                v-for="option in dimensionOptions"
                :key="option.value"
                :label="`${option.value} (${option.count})`"
                :value="option.value"
              />
            </el-select>
          </el-form-item>
          <el-form-item label="关键词">
            <el-input
              v-model="qInput"
              clearable
              placeholder="摘要 / 正文 / 用户"
              @keyup.enter="search"
              @clear="search"
            >
              <template #prefix><el-icon><Search /></el-icon></template>
            </el-input>
          </el-form-item>
          <el-form-item label="排序">
            <el-select v-model="order" @change="search">
              <el-option label="最早优先" value="oldest" />
              <el-option label="最新优先" value="newest" />
            </el-select>
          </el-form-item>
        </div>
        <div class="entry-filter-actions">
          <span class="muted">共 {{ total }} 条待处理记忆</span>
          <div class="entry-filter-buttons">
            <el-button type="primary" :icon="Search" @click="search">查询</el-button>
            <el-button @click="resetFilters">重置</el-button>
          </div>
        </div>
      </el-form>
    </el-card>

    <el-alert
      v-if="locatingEntryId"
      class="locate-alert"
      type="info"
      show-icon
      :closable="false"
      title="已定位到指定待复核记录"
    >
      <el-button link type="primary" @click="showUserQueue">查看该用户全部待复核</el-button>
    </el-alert>

    <div class="review-layout">
      <el-card shadow="never" class="queue-card">
        <div class="queue-head">
          <span>待处理</span>
          <el-tag size="small" type="info">{{ total }}</el-tag>
        </div>
        <el-skeleton v-if="queueLoading" :rows="8" animated />
        <el-alert
          v-else-if="queueIsError"
          type="error"
          show-icon
          :closable="false"
          :title="`加载队列失败：${String(queueError)}`"
        />
        <div v-else-if="!items.length" class="queue-empty">
          <el-empty
            :description="locatingEntryId
              ? '该记录已不在复核队列（可能已处理）'
              : '没有待处理记忆'"
          />
          <el-button
            v-if="locatingEntryId"
            type="primary"
            plain
            size="small"
            @click="showUserQueue"
          >
            查看该用户全部待复核
          </el-button>
        </div>
        <div v-else class="queue-list">
          <div
            v-for="item in items"
            :key="keyOf(item)"
            class="queue-item"
            :class="{ active: keyOf(item) === selectedKey }"
            @click="selectedKey = keyOf(item)"
          >
            <div class="queue-item-head">
              <el-tag size="small">{{ item.dimension }}</el-tag>
              <el-tag size="small" type="info">{{ variantLabels[item.variant] ?? item.variant }}</el-tag>
            </div>
            <div class="user-cell queue-user-cell">
              <span class="source">{{ item.user_source }}</span>
              <span class="uid">{{ item.user_id }}</span>
            </div>
            <div class="queue-summary">{{ item.summary }}</div>
            <div class="queue-meta">
              <span>置信 {{ item.confidence.toFixed(2) }}</span>
              <span>{{ formatDateTime(item.entry_version) }}</span>
            </div>
            <div v-if="item.review_reason" class="queue-reason">
              <span class="queue-reason-label">复核原因</span>{{ item.review_reason }}
            </div>
            <div v-else-if="item.note" class="queue-note">{{ item.note }}</div>
          </div>
        </div>
        <el-pagination
          v-if="total > pageSize"
          class="queue-pager"
          layout="prev, pager, next"
          :total="total"
          :page-size="pageSize"
          :current-page="page"
          small
          background
          @current-change="onPageChange"
        />
      </el-card>

      <el-card shadow="never" class="detail-card">
        <template #header>
          <div class="detail-head">
            <span>记忆详情</span>
            <el-tag v-if="detail" size="small" :type="detail.entry.status === 'active' ? 'success' : 'warning'">
              {{ statusLabel(detail.entry.status) }}
            </el-tag>
          </div>
        </template>

        <el-empty v-if="!selected" description="选择一条待处理记忆" />
        <el-skeleton v-else-if="detailLoading" :rows="10" animated />
        <el-alert
          v-else-if="detailIsError"
          type="error"
          show-icon
          :closable="false"
          :title="`加载记忆失败：${String(detailError)}`"
        />
        <template v-else-if="detail">
          <div class="detail-summary">{{ detail.entry.summary }}</div>

          <el-alert
            v-if="detail.entry.conflict_with"
            class="conflict-alert"
            :type="detail.entry.status === 'archived' ? 'info' : 'warning'"
            show-icon
            :closable="false"
            :title="
              detail.entry.status === 'archived'
                ? '历史冲突记录（记忆已归档，仅留痕）'
                : '存在未消解的冲突'
            "
          >
            <el-table
              v-if="detail.conflicts.length"
              :data="detail.conflicts"
              size="small"
              border
              class="conflict-table"
              @row-click="openConflict"
            >
              <el-table-column label="状态" width="80">
                <template #default="{ row }">
                  <el-tag size="small" type="warning">{{ statusLabel(row.status) }}</el-tag>
                </template>
              </el-table-column>
              <el-table-column prop="dimension" label="维度" width="110" />
              <el-table-column prop="topic" label="主题" min-width="110" show-overflow-tooltip />
              <el-table-column prop="summary" label="摘要" min-width="180" show-overflow-tooltip />
              <el-table-column label="记忆 ID" min-width="190">
                <template #default="{ row }">
                  <span class="conflict-link" @click.stop="openConflict(row)">{{ row.id }}</span>
                </template>
              </el-table-column>
            </el-table>
            <div v-else class="muted">冲突条目已不存在</div>
          </el-alert>

          <div class="meta-grid">
            <div class="meta-item">
              <span class="meta-label">来源</span>
              <span class="meta-value">{{ detail.entry.user_source }}</span>
            </div>
            <div class="meta-item">
              <span class="meta-label">用户 ID</span>
              <el-button link type="primary" class="user-link user-id" @click="openUser">
                {{ detail.entry.user_id }}
              </el-button>
            </div>
            <div class="meta-item">
              <span class="meta-label">维度</span>
              <span class="meta-value">{{ detail.entry.dimension }}</span>
            </div>
            <div class="meta-item">
              <span class="meta-label">形态</span>
              <span class="meta-value">{{ variantLabels[detail.entry.variant] ?? detail.entry.variant }}</span>
            </div>
            <div class="meta-item">
              <span class="meta-label">形态序号</span>
              <span class="meta-value">{{ detail.entry.variant_seq }}</span>
            </div>
            <div v-if="detail.entry.variant === 'orphan'" class="meta-item">
              <span class="meta-label">命中次数</span>
              <span class="meta-value">{{ (detail.entry.reinforcements ?? 0) + 1 }}</span>
            </div>
            <div v-if="detail.entry.variant === 'orphan'" class="meta-item">
              <span class="meta-label">最近命中</span>
              <span class="meta-value">
                {{ detail.entry.last_seen_at ? formatDateTime(detail.entry.last_seen_at) : '—' }}
              </span>
            </div>
            <div class="meta-item">
              <span class="meta-label">主题</span>
              <el-select
                v-if="detail.allowed_topics.length"
                v-model="targetTopic"
                size="small"
                filterable
                class="topic-select"
              >
                <el-option
                  v-for="t in detail.allowed_topics"
                  :key="t"
                  :label="t"
                  :value="t"
                />
                <el-option :label="detail.entry.topic" :value="detail.entry.topic" />
              </el-select>
              <span v-else class="meta-value">{{ detail.entry.topic }}</span>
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

          <section class="detail-section">
            <h4>内容</h4>
            <pre class="body-text">{{ detail.entry.body }}</pre>
          </section>

          <section v-if="detail.siblings.length" class="detail-section">
            <h4>同主题条目 <span class="muted">{{ detail.siblings.length }}</span></h4>
            <el-radio-group v-model="targetEntryId" class="sibling-list">
              <el-radio value="">
                保留本条{{ detail.multi ? '（确认后与已有条目并存）' : '（确认后替换旧值）' }}
              </el-radio>
              <el-radio v-for="sib in detail.siblings" :key="sib.id" :value="sib.id">
                #{{ sib.variant_seq }} {{ sib.summary }}
                <span class="muted">（{{ statusLabel(sib.status) }}）</span>
              </el-radio>
            </el-radio-group>
            <div class="muted sibling-hint">
              选择另一条会把本条的证据链合并过去，本条删除；不选则按主题类型处理。
            </div>
          </section>

          <section class="detail-section">
            <h4>证据链 <span class="muted">{{ detail.sources.length }}</span></h4>
            <el-table :data="detail.sources" size="small" empty-text="暂无证据">
              <el-table-column prop="kind" label="类型" width="90" />
              <el-table-column prop="origin_type" label="来源" width="100" />
              <el-table-column prop="origin_ref" label="引用" min-width="150" show-overflow-tooltip />
              <el-table-column prop="quote" label="原文" min-width="220" show-overflow-tooltip />
            </el-table>
          </section>

          <section v-if="detail.entry.review_reason" class="detail-section">
            <h4>复核原因</h4>
            <div class="reason-text">{{ detail.entry.review_reason }}</div>
          </section>

          <section class="detail-section">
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

          <section v-if="detail.clarifications.length" class="detail-section">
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

          <div v-if="detail" class="confirm-hint muted">
            {{ detail.multi ? '同主题允许多条：确认后与已有条目并存' : '同主题单值：确认后用本条替换旧值' }}
          </div>
          <div class="review-actions">
            <el-input v-model="note" clearable placeholder="处理备注（可选）" />
            <el-button
              v-if="detail && detail.entry.status !== 'orphan_topic'"
              type="primary"
              :icon="Check"
              :loading="deciding"
              @click="confirmSelected"
            >
              确认保留 <kbd>A</kbd>
            </el-button>
            <el-button
              v-if="detail && detail.entry.status !== 'orphan_topic'"
              type="warning"
              :icon="Edit"
              @click="openFix"
            >
              修正 <kbd>F</kbd>
            </el-button>
            <el-button v-if="canEdit" :icon="EditPen" @click="openEditCurrent">
              编辑
            </el-button>
            <el-button
              v-if="detail && detail.entry.status === 'orphan_topic'"
              :icon="Close"
              :loading="deciding"
              @click="dismissSelected"
            >
              忽略 <kbd>X</kbd>
            </el-button>
            <el-button type="danger" :icon="Delete" :loading="deciding" @click="removeSelected">
              移除 <kbd>D</kbd>
            </el-button>
          </div>
        </template>
      </el-card>
    </div>

    <el-dialog v-model="fixVisible" title="修正内容" width="620px">
      <el-form label-position="top">
        <el-form-item label="摘要">
          <el-input v-model="fixSummary" type="textarea" :rows="3" />
        </el-form-item>
        <el-form-item label="正文">
          <el-input v-model="fixBody" type="textarea" :rows="8" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="fixVisible = false">取消</el-button>
        <el-button type="primary" :loading="deciding" @click="submitFix">保存修正</el-button>
      </template>
    </el-dialog>

    <EntryDetailDrawer
      v-model="conflictDrawerVisible"
      :target="conflictTarget"
      :editable="canEdit"
      @edit="editConflict"
    />
    <EntryEditDialog
      v-model="editVisible"
      :target="editTarget"
      @saved="onEditSaved"
      @deleted="onEditSaved"
    />
  </div>
</template>

<style scoped>
.review-page {
  max-width: none;
}

.head-actions {
  display: flex;
  align-items: center;
  gap: 12px;
}

.locate-alert {
  margin-bottom: 16px;
}

.filter-card {
  margin-bottom: 16px;
}

.queue-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
}

.filter-form :deep(.el-form-item) {
  margin-bottom: 0;
}

.review-layout {
  display: grid;
  grid-template-columns: 320px minmax(0, 1fr);
  gap: 18px;
  align-items: start;
}

.queue-card {
  position: sticky;
  top: 18px;
}

.queue-head,
.detail-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-weight: 650;
}

.queue-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  max-height: calc(100vh - 320px);
  overflow-y: auto;
  padding-right: 4px;
}

.queue-item {
  border: 1px solid transparent;
  border-radius: 11px;
  padding: 12px 13px;
  cursor: pointer;
  background: #f8fafc;
  transition: background 0.15s ease, border-color 0.15s ease, transform 0.15s ease;
}

.queue-item:hover {
  background: #f1f5ff;
  border-color: #dfe5f5;
}

.queue-item.active {
  border-color: var(--app-primary);
  background: var(--app-primary-soft);
  box-shadow: 0 8px 20px -18px rgba(79, 70, 229, 0.8);
}

.queue-item-head {
  display: flex;
  align-items: center;
  gap: 6px;
}

.queue-user-cell {
  margin-top: 8px;
}

.queue-summary {
  margin-top: 7px;
  font-size: 14px;
  line-height: 1.45;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.queue-meta {
  display: flex;
  gap: 10px;
  margin-top: 7px;
  color: #94a3b8;
  font-size: 11px;
}

.queue-note {
  margin-top: 4px;
  color: #b45309;
  font-size: 12px;
}

.queue-reason {
  margin-top: 6px;
  color: #b45309;
  font-size: 12px;
  line-height: 1.5;
}

.queue-reason-label {
  display: inline-block;
  margin-right: 6px;
  padding: 0 5px;
  border-radius: 4px;
  background: #fef3c7;
  font-weight: 600;
}

.queue-pager {
  margin-top: 12px;
  justify-content: center;
}

.detail-card {
  min-height: 420px;
}

.detail-summary {
  font-size: 18px;
  font-weight: 600;
  line-height: 1.5;
  margin-bottom: 12px;
}

.conflict-alert {
  margin-bottom: 12px;
}

/* el-alert 的 content 默认按内容撑开，放表格时需要显式占满剩余宽度 */
.conflict-alert :deep(.el-alert__content) {
  flex: 1;
  min-width: 0;
}

.conflict-table {
  margin-top: 4px;
}

.conflict-link {
  color: var(--app-primary);
  cursor: pointer;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 12px;
  word-break: break-all;
}

.conflict-link:hover {
  text-decoration: underline;
}

.user-link {
  padding: 0;
  font-weight: 400;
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

.detail-section {
  margin-top: 20px;
}

.detail-section h4 {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 0 0 10px;
  font-size: 14px;
  font-weight: 600;
}

.detail-section h4::before {
  content: "";
  width: 3px;
  height: 14px;
  border-radius: 2px;
  background: var(--app-primary);
}

.body-text {
  margin: 0;
  padding: 14px 16px;
  background: #f8fafc;
  border: 1px solid #eef2f7;
  border-radius: 12px;
  white-space: pre-wrap;
  word-break: break-word;
  font-family: inherit;
  line-height: 1.7;
}

.detail-section :deep(.el-table) {
  --el-table-border-color: var(--app-border);
  --el-table-header-bg-color: var(--app-surface-soft);
  --el-table-row-hover-bg-color: #f6f8fd;
}

.detail-section :deep(.el-table th.el-table__cell) {
  color: var(--app-muted);
  font-weight: 600;
}

.review-actions {
  position: sticky;
  bottom: -20px;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin: 22px -20px -20px;
  padding: 14px 20px;
  border-top: 1px solid var(--app-border);
  background: rgba(255, 255, 255, 0.96);
  backdrop-filter: blur(8px);
}

.review-actions .el-input {
  max-width: 280px;
}

.review-actions kbd {
  margin-left: 4px;
  padding: 0 4px;
  border: 1px solid rgba(255, 255, 255, 0.5);
  border-radius: 3px;
  font-size: 11px;
}

.mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
}

@media (max-width: 1023px) {
  .review-layout {
    grid-template-columns: 1fr;
  }

  .queue-card {
    position: static;
  }

  .queue-list {
    max-height: 360px;
  }

  .review-actions {
    flex-wrap: wrap;
  }
}
.reason-text {
  line-height: 1.6;
  white-space: pre-wrap;
  word-break: break-word;
}
</style>

<style scoped>
.sibling-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  align-items: flex-start;
}
.sibling-hint {
  margin-top: 6px;
  font-size: 12px;
}
.confirm-hint {
  font-size: 12px;
  margin: 6px 0;
}
</style>
