<script setup lang="ts">
import { computed } from 'vue'

type TopicSpec = {
  aliases?: string[]
  multi?: boolean
  sensitive?: boolean | 'partial'
  note?: string
  disable?: boolean
}

const props = defineProps<{
  modelValue: Record<string, TopicSpec> | string[] | null | undefined
  dimensionMulti: boolean
  dimensionSensitive: boolean | string
}>()

const emit = defineEmits<{
  'update:modelValue': [value: Record<string, TopicSpec>]
}>()

function normalize(value: Record<string, TopicSpec> | string[] | null | undefined) {
  if (Array.isArray(value)) {
    return Object.fromEntries(value.map((name) => [name, {}])) as Record<string, TopicSpec>
  }
  return { ...(value ?? {}) } as Record<string, TopicSpec>
}

const topics = computed(() => normalize(props.modelValue))
const rows = computed(() =>
  Object.entries(topics.value).map(([name, spec]) => ({ name, spec: spec ?? {} })),
)

function commit(next: Record<string, TopicSpec>): void {
  emit('update:modelValue', next)
}

function patchSpec(name: string, key: keyof TopicSpec, value: unknown): void {
  const next = { ...topics.value }
  const spec = { ...(next[name] ?? {}) }
  if (value === '' || value === undefined || value === null) {
    delete (spec as Record<string, unknown>)[key]
  } else {
    ;(spec as Record<string, unknown>)[key] = value
  }
  next[name] = spec
  commit(next)
}

function renameTopic(index: number, raw: string): void {
  const name = raw.trim()
  if (!name) return
  const entries = Object.entries(topics.value)
  const old = entries[index]?.[0]
  if (old === undefined || name === old) return
  if (entries.some(([key], i) => i !== index && key === name)) return
  const next: Record<string, TopicSpec> = {}
  entries.forEach(([key, spec], i) => {
    next[i === index ? name : key] = spec
  })
  commit(next)
}

function addTopic(): void {
  const next = { ...topics.value }
  let name = 'new_topic'
  let suffix = 2
  while (name in next) {
    name = `new_topic_${suffix}`
    suffix += 1
  }
  next[name] = {}
  commit(next)
}

function removeTopic(index: number): void {
  const entries = Object.entries(topics.value)
  const next: Record<string, TopicSpec> = {}
  entries.forEach(([key, spec], i) => {
    if (i !== index) next[key] = spec
  })
  commit(next)
}

function specValue(name: string, key: keyof TopicSpec): unknown {
  return (topics.value[name] ?? {})[key]
}

function multiValue(name: string): string {
  const value = specValue(name, 'multi')
  if (value === true) return 'true'
  if (value === false) return 'false'
  return ''
}

function sensitiveValue(name: string): string {
  const value = specValue(name, 'sensitive')
  if (value === true) return 'true'
  if (value === 'partial') return 'partial'
  if (value === false) return 'false'
  return ''
}

function inheritedMulti(): string {
  return props.dimensionMulti ? '多值' : '单值'
}

function inheritedSensitive(): string {
  return String(props.dimensionSensitive ?? false)
}
</script>

<template>
  <div class="topics-editor">
    <div class="topics-head">
      <span class="muted">
        维度默认：{{ inheritedMulti() }}、敏感 {{ inheritedSensitive() }}。
        主题行留空表示继承维度默认值。
      </span>
      <el-button size="small" type="primary" plain @click="addTopic">新增主题</el-button>
    </div>

    <el-empty v-if="!rows.length" description="还没有主题，点击「新增主题」开始" :image-size="60" />

    <div v-for="(row, index) in rows" :key="row.name" class="topic-row">
      <div class="topic-row__main">
        <el-input
          class="topic-name"
          :model-value="row.name"
          placeholder="主题名，如 format"
          @update:model-value="(value: string) => renameTopic(index, value)"
        />
        <el-select
          class="topic-aliases"
          :model-value="(specValue(row.name, 'aliases') as string[]) ?? []"
          multiple
          filterable
          allow-create
          default-first-option
          placeholder="别名，可输入后回车新增"
          @update:model-value="(value: string[]) => patchSpec(row.name, 'aliases', value.length ? value : '')"
        >
          <el-option v-for="alias in (specValue(row.name, 'aliases') as string[]) ?? []" :key="alias" :label="alias" :value="alias" />
        </el-select>
        <el-select
          class="topic-multi"
          :model-value="multiValue(row.name)"
          @update:model-value="(value: string) => patchSpec(row.name, 'multi', value === '' ? '' : value === 'true')"
        >
          <el-option :label="`继承（${inheritedMulti()}）`" value="" />
          <el-option label="多值（同主题允许多条）" value="true" />
          <el-option label="单值（同主题只留一条）" value="false" />
        </el-select>
        <el-select
          class="topic-sensitive"
          :model-value="sensitiveValue(row.name)"
          @update:model-value="(value: string) => patchSpec(row.name, 'sensitive', value === '' ? '' : value === 'true' ? true : value === 'false' ? false : 'partial')"
        >
          <el-option :label="`继承（${inheritedSensitive()}）`" value="" />
          <el-option label="sensitive" value="true" />
          <el-option label="partial" value="partial" />
          <el-option label="false" value="false" />
        </el-select>
        <el-switch
          class="topic-disable"
          :model-value="Boolean(specValue(row.name, 'disable'))"
          inline-prompt
          active-text="停用"
          inactive-text="启用"
          @update:model-value="(value: string | number | boolean) => patchSpec(row.name, 'disable', value ? true : '')"
        />
        <el-button text type="danger" @click="removeTopic(index)">删除</el-button>
      </div>
      <el-input
        class="topic-note"
        :model-value="(specValue(row.name, 'note') as string) ?? ''"
        placeholder="备注（可选），如：精确位置需脱敏到城市级"
        @update:model-value="(value: string) => patchSpec(row.name, 'note', value)"
      />
    </div>
  </div>
</template>

<style scoped>
.topics-editor {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.topics-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.muted {
  color: var(--el-text-color-secondary);
  font-size: 12px;
}
.topic-row {
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
  padding: 10px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.topic-row__main {
  display: grid;
  grid-template-columns: 1.1fr 2fr 1.4fr 1.4fr auto auto;
  gap: 8px;
  align-items: center;
}
.topic-name {
  min-width: 120px;
}
.topic-aliases {
  min-width: 180px;
}
.topic-note {
  width: 100%;
}
@media (max-width: 960px) {
  .topic-row__main {
    grid-template-columns: 1fr 1fr;
  }
}
</style>
