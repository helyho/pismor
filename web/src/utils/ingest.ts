import { api } from '@/api/client'
import type { EntryList } from '@/api/types'

/** 抽取结果轮询：提交素材后每 5 秒看一次该用户条目，最多看 30 秒。 */
const POLL_INTERVAL_MS = 5000
const POLL_MAX_TICKS = 6
const SNAPSHOT_PAGE_SIZE = 200

/** 条目 id → updated_at：新增 id 或版本变化都说明抽取写入了数据。 */
export type EntryVersionMap = Map<string, string>

export async function fetchEntryVersions(
  userSource: string,
  userId: string,
): Promise<EntryVersionMap> {
  const params = new URLSearchParams({
    user_source: userSource,
    user_id: userId,
    page: '1',
    page_size: String(SNAPSHOT_PAGE_SIZE),
    order: 'updated_desc',
  })
  const data = await api<EntryList>(`/entries?${params.toString()}`)
  return new Map(data.items.map((item) => [item.id, item.updated_at]))
}

export interface IngestDiff {
  added: number
  updated: number
}

export function diffEntryVersions(
  before: EntryVersionMap,
  after: EntryVersionMap,
): IngestDiff {
  let added = 0
  let updated = 0
  for (const [id, version] of after) {
    const previous = before.get(id)
    if (previous === undefined) added += 1
    else if (previous !== version) updated += 1
  }
  return { added, updated }
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

/**
 * 提交成功后的结果轮询。发现条目新增或版本变化立即返回；
 * 30 秒内无变化返回 null（抽取可能仍在后台进行）。
 */
export async function pollIngestResult(options: {
  userSource: string
  userId: string
  baseline: EntryVersionMap
  onTick?: () => void
  isCancelled?: () => boolean
}): Promise<IngestDiff | null> {
  const { userSource, userId, baseline, onTick, isCancelled } = options
  for (let tick = 0; tick < POLL_MAX_TICKS; tick += 1) {
    await sleep(POLL_INTERVAL_MS)
    if (isCancelled?.()) return null
    onTick?.()
    if (isCancelled?.()) return null
    const current = await fetchEntryVersions(userSource, userId)
    const diff = diffEntryVersions(baseline, current)
    if (diff.added > 0 || diff.updated > 0) return diff
  }
  return null
}
