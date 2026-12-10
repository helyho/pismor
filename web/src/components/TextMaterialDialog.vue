<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useQuery } from '@tanstack/vue-query'
import { ElMessage } from 'element-plus'
import 'element-plus/es/components/message/style/css'

import { ApiError, api, submitTextEvent } from '@/api/client'
import type { EntryFacets, TextEventPayload } from '@/api/types'
import { fetchEntryVersions, type EntryVersionMap } from '@/utils/ingest'

/** 传入即预填并锁定来源/用户（用户详情页场景）；记忆列表页不传则两者可填。 */
interface MaterialTarget {
  user_source?: string
  user_id?: string
}

const props = defineProps<{
  modelValue: boolean
  target?: MaterialTarget | null
}>()

const emit = defineEmits<{
  'update:modelValue': [value: boolean]
  /** 202 受理后交给父组件：payload 用于切换筛选，baseline 用于轮询新增条目。 */
  accepted: [payload: TextEventPayload, baseline: EntryVersionMap | null]
}>()

const MAX_CONTENT_CHARS = 8192
const MAX_TITLE_CHARS = 200
const MAX_ORIGIN_REF_CHARS = 512

const visible = computed({
  get: () => props.modelValue,
  set: (value: boolean) => emit('update:modelValue', value),
})

// 两个字段各自锁定：调用方可能只预填并锁定其中一个
const sourceLocked = computed(() => Boolean(props.target?.user_source))
const userIdLocked = computed(() => Boolean(props.target?.user_id))

/** 带本地时区偏移的 ISO 串：text 事件的 ts 必须带时区。 */
function localIsoNow(): string {
  const date = new Date()
  const pad = (value: number) => String(value).padStart(2, '0')
  const offsetMinutes = -date.getTimezoneOffset()
  const sign = offsetMinutes >= 0 ? '+' : '-'
  const abs = Math.abs(offsetMinutes)
  return (
    `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}` +
    `T${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}` +
    `${sign}${pad(Math.floor(abs / 60))}:${pad(abs % 60)}`
  )
}

function emptyForm() {
  return {
    source: props.target?.user_source ?? '',
    userId: props.target?.user_id ?? '',
    title: '',
    content: '',
    originRef: '',
    ts: localIsoNow(),
  }
}

const form = ref(emptyForm())
const saving = ref(false)
const errorMessage = ref('')

const facetsQuery = useQuery<EntryFacets>({
  queryKey: ['entry-facets'],
  queryFn: () => api<EntryFacets>('/entries/facets'),
  enabled: computed(() => props.modelValue),
})

const sourceOptions = computed(
  () => facetsQuery.data.value?.sources?.map((item) => item.value) ?? [],
)

watch(
  () => props.modelValue,
  (open) => {
    if (!open) return
    errorMessage.value = ''
    form.value = emptyForm()
  },
)

function describeSubmitError(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 410) {
      return '该用户的记忆已被删除，需要先在后台恢复用户后才能继续提交素材'
    }
    if (error.status === 413) {
      return '请求体过大，请把正文按章节拆分后分多条提交'
    }
    if (error.status === 422) {
      if (typeof error.detail === 'string') return error.detail
      const message = (error.detail as { message?: string } | null)?.message
      return message ?? '字段校验未通过，请检查来源、用户、正文和时间'
    }
    return error.message
  }
  return error instanceof Error ? error.message : String(error)
}

async function submit(): Promise<void> {
  errorMessage.value = ''
  const source = form.value.source.trim()
  const userId = form.value.userId.trim()
  const content = form.value.content
  if (!source || !userId) {
    errorMessage.value = '来源和用户 ID 必填'
    return
  }
  if (!content.trim()) {
    errorMessage.value = '正文必填'
    return
  }
  if (content.length > MAX_CONTENT_CHARS) {
    errorMessage.value = `正文最多 ${MAX_CONTENT_CHARS} 字符，请拆分后分多条提交`
    return
  }

  const payload: TextEventPayload = {
    source,
    user_ref: userId,
    event_type: 'text',
    content,
    ts: form.value.ts,
  }
  const title = form.value.title.trim()
  if (title) payload.title = title
  const originRef = form.value.originRef.trim()
  if (originRef) payload.origin_ref = originRef

  saving.value = true
  try {
    // 基线必须早于提交：管线写入会产生新条目或改动 updated_at。
    // 基线拉取失败不阻塞提交，只是放弃本次结果轮询。
    let baseline: EntryVersionMap | null = null
    try {
      baseline = await fetchEntryVersions(source, userId)
    } catch {
      baseline = null
    }
    const result = await submitTextEvent(payload)
    if ('deduplicated' in result) {
      ElMessage.warning('这份素材之前已提交过，未重复抽取')
    } else {
      ElMessage.success('素材已提交，抽取在后台进行')
      emit('accepted', payload, baseline)
    }
    visible.value = false
  } catch (error) {
    errorMessage.value = describeSubmitError(error)
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <el-drawer
    v-model="visible"
    :with-header="false"
    size="680px"
    class="text-material-drawer"
    :close-on-click-modal="false"
  >
    <div class="create-shell">
      <header class="create-head">
        <div>
          <h3>文本素材抽取</h3>
          <p class="create-subtitle">
            提交一段文本，由抽取管线自动生成记忆；不是直接写入条目。
          </p>
        </div>
        <el-button text :disabled="saving" @click="visible = false">关闭</el-button>
      </header>

      <div class="create-body">
        <el-alert
          v-if="errorMessage"
          :title="errorMessage"
          type="error"
          :closable="false"
          show-icon
          class="create-alert"
        />
        <el-alert
          title="整段内容默认视为该用户本人的陈述。粘贴工单或邮件时，请先剔除他人的转述。"
          type="info"
          :closable="false"
          show-icon
          class="create-alert"
        />
        <el-alert
          title="抽取结果可能直接生效，也可能进入待复核或观察区。提交后会自动切换到该用户并刷新最多 30 秒。"
          type="warning"
          :closable="false"
          show-icon
          class="create-alert"
        />

        <el-form label-position="top" class="create-form" @submit.prevent>
          <div class="form-grid">
            <el-form-item label="来源">
              <el-select
                v-model="form.source"
                filterable
                allow-create
                default-first-option
                clearable
                :disabled="sourceLocked"
                placeholder="如 webchat，可直接输入新来源"
                style="width: 100%"
              >
                <el-option
                  v-for="item in sourceOptions"
                  :key="item"
                  :label="item"
                  :value="item"
                />
              </el-select>
            </el-form-item>
            <el-form-item label="用户 ID">
              <el-input
                v-model="form.userId"
                :disabled="userIdLocked"
                maxlength="128"
                class="mono"
                placeholder="用户标识"
              />
            </el-form-item>
          </div>

          <el-form-item label="素材标题">
            <el-input
              v-model="form.title"
              :maxlength="MAX_TITLE_CHARS"
              show-word-limit
              placeholder="可选，如：项目周报 2026-11"
            />
          </el-form-item>

          <el-form-item label="正文">
            <el-input
              v-model="form.content"
              type="textarea"
              :rows="12"
              :maxlength="MAX_CONTENT_CHARS"
              show-word-limit
              placeholder="粘贴笔记、周报、工单等整段素材；超过 8192 字符请拆分"
            />
          </el-form-item>

          <div class="form-grid">
            <el-form-item label="素材时间">
              <el-date-picker
                v-model="form.ts"
                type="datetime"
                :clearable="false"
                value-format="YYYY-MM-DDTHH:mm:ssZ"
                style="width: 100%"
              />
            </el-form-item>
            <el-form-item label="外部定位符 origin_ref">
              <el-input
                v-model="form.originRef"
                :maxlength="MAX_ORIGIN_REF_CHARS"
                placeholder="可选，如文档 ID 或工单号"
              />
            </el-form-item>
          </div>
        </el-form>
      </div>

      <footer class="create-footer">
        <span class="muted">抽取结果进入记忆列表，异步生成</span>
        <div class="create-footer-actions">
          <el-button :disabled="saving" @click="visible = false">取消</el-button>
          <el-button type="primary" :loading="saving" @click="submit">提交素材</el-button>
        </div>
      </footer>
    </div>
  </el-drawer>
</template>

<style scoped>
.create-shell {
  display: flex;
  flex-direction: column;
  height: 100%;
}

.create-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
  padding: 20px 24px 16px;
  border-bottom: 1px solid var(--app-border);
}

.create-head h3 {
  margin: 0;
  font-size: 20px;
  letter-spacing: -0.02em;
}

.create-subtitle {
  margin: 5px 0 0;
  color: var(--app-muted);
  font-size: 12px;
}

.create-body {
  flex: 1;
  overflow-y: auto;
  padding: 20px 24px;
}

.create-alert {
  margin-bottom: 12px;
}

.create-form {
  margin-top: 4px;
}

.form-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 0 16px;
}

.create-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 14px 24px;
  border-top: 1px solid var(--app-border);
  background: rgba(255, 255, 255, 0.96);
  backdrop-filter: blur(8px);
}

.create-footer-actions {
  display: flex;
  gap: 8px;
}

@media (max-width: 640px) {
  .form-grid {
    grid-template-columns: 1fr;
  }

  .create-footer {
    align-items: flex-end;
    flex-direction: column;
  }
}
</style>
