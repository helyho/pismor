import type {
  EntryCreatePayload,
  EntryCreateResult,
  EntryValidateResult,
  EntryVectorRebuildPayload,
  EntryVectorRebuildResult,
  TextEventPayload,
  TextEventResult,
  TopicMap,
  TopicDetailMap,
} from './types'

export class ApiError extends Error {
  status: number
  detail: unknown

  constructor(status: number, detail: unknown) {
    super(typeof detail === 'string' ? detail : `HTTP ${status}`)
    this.name = 'ApiError'
    this.status = status
    this.detail = detail
  }
}

const BASE = '/admin/api'

/** FastAPI/Pydantic 422 的 detail 是数组；转成后端同形状的字段错误，供 ConflictPanel 展示。 */
function normalizeErrorDetail(detail: unknown): unknown {
  if (!Array.isArray(detail)) return detail
  const errors = detail.map((item) => {
    const record = (item ?? {}) as Record<string, unknown>
    const loc = Array.isArray(record.loc)
      ? record.loc.filter((part) => part !== 'body' && part !== 'query')
      : []
    return {
      field: loc.map(String).join('.') || 'request',
      code: String(record.type ?? 'invalid'),
      message: String(record.msg ?? '参数校验失败'),
    }
  })
  return { errors, message: errors[0]?.message ?? '请求参数校验失败' }
}

async function readApiError(response: Response): Promise<never> {
  let detail: unknown = response.statusText
  const text = await response.text()
  if (text) {
    try {
      const parsed = JSON.parse(text)
      detail = normalizeErrorDetail(parsed.detail ?? parsed)
    } catch {
      detail = text
    }
  }
  throw new ApiError(response.status, detail)
}

export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers)
  if (!headers.has('Content-Type') && init.body !== undefined) {
    headers.set('Content-Type', 'application/json')
  }

  const response = await fetch(`${BASE}${path}`, { ...init, headers })
  if (!response.ok) return readApiError(response)

  if (response.status === 204) return undefined as T
  return (await response.json()) as T
}

/**
 * 提交文本素材：直接调用公开的 /events（不在 /admin/api 下），事件类型固定 text。
 * 服务端按 document 模式整段抽取，202 只代表已登记，结果由后台管线生成。
 */
export async function submitTextEvent(
  payload: TextEventPayload,
): Promise<TextEventResult> {
  const response = await fetch('/events', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
  if (!response.ok) return readApiError(response)
  return (await response.json()) as TextEventResult
}

export function validateCreateEntry(
  payload: EntryCreatePayload,
): Promise<EntryValidateResult> {
  return api('/entries/validate-create', {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

export function createEntry(payload: EntryCreatePayload): Promise<EntryCreateResult> {
  return api('/entries', {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

export function listEntryTopics(): Promise<TopicMap> {
  return api('/entries/topics')
}

export function listEntryTopicsDetailed(): Promise<TopicDetailMap> {
  return api('/entries/topics?detail=1')
}

export function rebuildEntryVector(
  payload: EntryVectorRebuildPayload,
): Promise<EntryVectorRebuildResult> {
  return api('/entries/vector/rebuild', {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}
