<script setup lang="ts">
import { ref, watch } from 'vue'

type JsonObject = Record<string, unknown>

const props = defineProps<{ modelValue: JsonObject | null | undefined }>()
const emit = defineEmits<{
  'update:modelValue': [value: JsonObject]
  validity: [ok: boolean]
}>()

const text = ref(format(props.modelValue))
const invalid = ref('')

function format(value: JsonObject | null | undefined): string {
  return JSON.stringify(value ?? {}, null, 2)
}

function parse(value: string): JsonObject | null {
  try {
    const parsed = JSON.parse(value || '{}')
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed)
      ? (parsed as JsonObject)
      : null
  } catch {
    return null
  }
}

watch(
  () => props.modelValue,
  (value) => {
    if (JSON.stringify(parse(text.value)) !== JSON.stringify(value ?? {})) {
      text.value = format(value)
      invalid.value = ''
      emit('validity', true)
    }
  },
  { deep: true },
)

function onInput(value: string): void {
  text.value = value
  if (value.trim() === '') {
    invalid.value = ''
    emit('update:modelValue', {})
    emit('validity', true)
    return
  }
  const parsed = parse(value)
  if (parsed === null) {
    invalid.value = '必须是合法的 JSON 对象，例如 {"temperature": 0}'
    emit('validity', false)
    return
  }
  invalid.value = ''
  emit('update:modelValue', parsed)
  emit('validity', true)
}
</script>

<template>
  <div class="json-object-editor">
    <el-input
      :model-value="text"
      type="textarea"
      :rows="5"
      spellcheck="false"
      @update:model-value="onInput"
    />
    <div v-if="invalid" class="json-object-editor__error">{{ invalid }}</div>
  </div>
</template>

<style scoped>
.json-object-editor :deep(textarea) {
  font-family: var(--el-font-family-mono, monospace);
  font-size: 12px;
  line-height: 1.5;
}
.json-object-editor__error {
  margin-top: 4px;
  color: var(--el-color-danger);
  font-size: 12px;
  line-height: 1.5;
}
</style>
