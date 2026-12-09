export interface Principal {
  subject: string
  display_name: string
  roles: string[]
  capabilities: string[]
}

export interface StatusCount {
  status: string
  count: number
}

export interface DimensionCount {
  dimension: string
  count: number
}

export interface Overview {
  users: number
  entries: number
  pending_review: number
  conflicts: number
  tombstones: number
  db_bytes: number
  wal_bytes: number
  by_status: StatusCount[]
  by_dimension: DimensionCount[]
  updated_at: string | null
}

export interface ReviewQueueItem {
  entry_id: string
  user_source: string
  user_id: string
  dimension: string
  topic: string
  summary: string
  confidence: number
  status: string
  variant: string
  entry_version: string
  note: string | null
  audit_note: string | null
  review_reason: string | null
  review_reason_code: string | null
}

export interface ReviewQueue {
  items: ReviewQueueItem[]
  total: number
  page: number
  page_size: number
}

export interface ReviewFacetValue {
  value: string
  count: number
}

export interface ReviewFacets {
  dimensions: ReviewFacetValue[]
  sources: ReviewFacetValue[]
}

export interface ReviewEntry {
  user_source: string
  user_id: string
  dimension: string
  topic: string
  id: string
  variant: string
  variant_seq: number
  confidence: number
  status: string
  body: string
  summary: string
  created_at: string
  updated_at: string
  last_reinforced_at: string
  degraded_reason: string | null
  superseded_by: string | null
  topic_new: string | null
  conflict_with: string | null
  conflict_marks: string[]
  reinforcements: number
  last_seen_at?: string | null
  archived_at: string | null
  review_reason: string | null
  review_reason_code: string | null
  /** null = 向量未启用；false = 缺失；true = 已建立 */
  has_vector?: boolean | null
}

export interface EntryVectorRebuildPayload {
  user_source: string
  user_id: string
  entry_id: string
}

export interface EntryVectorRebuildResult {
  ok: boolean
  id: string
  had_vector: boolean | null
  body_chars: number
}

export interface ReviewSource {
  seq: number
  origin_type: string
  origin_ref: string
  quote: string
  kind: string
}

export interface ReviewHistoryItem {
  decision: string
  actor: string
  ts: string
  note: string | null
  entry_version: string
}

export interface ReviewClarification {
  conflicting_ids: string[]
  question: string
  issued_at: string
  ttl_days: number
}

export interface ReviewConflict {
  id: string
  dimension: string
  topic: string
  summary: string
  status: string
}

export interface ReviewSibling {
  id: string
  dimension: string
  topic: string
  variant: string
  variant_seq: number
  status: string
  summary: string
}

export interface ReviewDetail {
  entry: ReviewEntry
  sources: ReviewSource[]
  history: ReviewHistoryItem[]
  clarifications: ReviewClarification[]
  conflicts: ReviewConflict[]
  allowed_topics: string[]
  multi: boolean
  siblings: ReviewSibling[]
}

export type ReviewDecision = 'confirm' | 'remove' | 'fix' | 'dismiss'

export interface ReviewDecisionPayload {
  user_source: string
  user_id: string
  entry_id: string
  decision: ReviewDecision
  entry_version: string
  note?: string
  body?: string
  summary?: string
  topic?: string
  target_id?: string
}

export interface ReviewDecisionResult {
  noop: boolean
  updated?: number | null
  merged_into?: string | null
  merged_into_id?: string | null
  rekeyed_to?: string | null
  invalid_topic?: boolean | null
  invalid_target?: boolean | null
}

export type EntryStatus =
  | 'pending_review'
  | 'orphan_topic'
  | 'active'
  | 'degraded'
  | 'archived'

export interface EntryEditPayload {
  user_source: string
  user_id: string
  entry_id: string
  expected_version: string
  new_dimension: string
  new_topic: string
  confidence: number
  status: EntryStatus
  summary: string
  body: string
  degraded_reason: string
}

export interface EntryEditConflict {
  id: string
  dimension: string
  topic: string
  status: string
  summary: string
}

export interface EntryEditCheck {
  ok: boolean
  errors: string[]
  codes?: string[]
  warnings: string[]
  conflicts: EntryEditConflict[]
  topic?: string | null
  confidence?: number | null
  predicted_status?: string | null
}

export interface EntryEditResult {
  ok: boolean
  id?: string | null
  updated_at?: string | null
  warnings: string[]
}

export interface EntryDeleteTarget {
  id: string
  dimension: string
  topic: string
  variant: string
  variant_seq: number
  status: string
  summary: string
  updated_at: string
}

export interface EntryDeleteCascaded {
  id: string
  variant: string
  variant_seq: number
  status: string
  summary: string
  updated_at: string
}

export interface EntryDeleteRecall {
  id: string
  dimension: string
  topic: string
  status: string
  summary: string
}

export interface EntryDeleteImpacts {
  entries: number
  sources: number
  review_history: number
  embeddings: number
  pending_clarifications: number
}

export interface EntryDeletePreview {
  target: EntryDeleteTarget
  cascaded: EntryDeleteCascaded[]
  total: number
  warnings: string[]
  recall_unlocked: EntryDeleteRecall[]
  impacts: EntryDeleteImpacts
  user_deleted: boolean
}

export interface EntryDeleteResult {
  deleted: string[]
}

export interface FieldError {
  field: string
  code: string
  message: string
}

export interface EntryConflictRow {
  id: string
  dimension: string
  topic: string
  status: string
  summary: string
  confidence?: number
  updated_at?: string
}

export interface EntryCreatePayload {
  user_source: string
  user_id: string
  dimension: string
  topic: string
  summary: string
  body: string
  quote: string
  confidence: number
  origin_ref?: string | null
}

export interface EntryCreateResult {
  ok: boolean
  id?: string | null
  dimension: string
  topic: string
  status?: string | null
  confidence?: number | null
  warnings: string[]
  conflicts: EntryConflictRow[]
}

export interface EntryValidateResult {
  ok: boolean
  normalized_topic: string
  errors: FieldError[]
  warnings: string[]
  conflicts: EntryConflictRow[]
  predicted_status?: string | null
  confidence?: number | null
}

/** 公开 /events 接口的 text 事件：整段素材按 document 模式直通抽取。 */
export interface TextEventPayload {
  source: string
  user_ref: string
  event_type: 'text'
  content: string
  ts: string
  title?: string
  origin_ref?: string
}

export interface TextEventAccepted {
  event_id: string
}

export interface TextEventDeduplicated {
  deduplicated: true
}

export type TextEventResult = TextEventAccepted | TextEventDeduplicated

export type TopicMap = Record<string, string[]>

/** 创建/校验失败时 ApiError.detail 的形状（400/409/422/503 各子集，字段均可选） */
export interface EntryWriteErrorDetail {
  ok?: boolean
  code?: string
  message?: string
  errors?: Array<FieldError | string>
  warnings?: string[]
  existing?: EntryConflictRow
}

export interface UserListItem {
  user_source: string
  user_id: string
  entries: number
  pending_review: number
  conflicts: number
  updated_at: string | null
}

export interface UserList {
  items: UserListItem[]
  total: number
  page: number
  page_size: number
}

export interface TombstoneItem {
  user_source: string
  user_id: string
  deleted_at: string
  requested_by: string
  purged_at: string | null
}

export interface TombstoneList {
  items: TombstoneItem[]
  total: number
  page: number
  page_size: number
}

export interface UserEntry {
  id: string
  dimension: string
  topic: string
  status: string
  confidence: number
  summary: string
  body: string
  created_at: string
  updated_at: string
  last_reinforced_at: string
  degraded_reason: string | null
  superseded_by: string | null
  topic_new: string | null
  conflict_with: string | null
  variant: string
  variant_seq: number
  reinforcements: number
  archived_at: string | null
  sources_count: number
}

export interface TombstoneInfo {
  deleted_at: string
  requested_by: string
  purged_at: string | null
}

export interface UserDetail {
  user_source: string
  user_id: string
  entries: UserEntry[]
  by_dimension: DimensionCount[]
  by_status: StatusCount[]
  clarifications: ReviewClarification[]
  tombstone: TombstoneInfo | null
  entries_count: number
  pending_review: number
  conflicts: number
  first_seen: string | null
  updated_at: string | null
  last_reinforced_at: string | null
}

export interface AssembleEntry {
  id: string
  text: string
  confidence: number
  status: string
}

export interface AssembleClarification {
  conflicting_ids: string[]
  question: string
}

export interface AssembleResult {
  entries: AssembleEntry[]
  budget_used: number
  merge_task: boolean
  clarification_needed: AssembleClarification[]
  rendered: string
}

export interface EntryListItem {
  id: string
  user_source: string
  user_id: string
  dimension: string
  topic: string
  variant: string
  variant_seq: number
  summary: string
  status: string
  confidence: number
  updated_at: string
  last_reinforced_at: string
  reinforcements: number
  conflict_with: string | null
  sources_count: number
}

export interface EntryList {
  items: EntryListItem[]
  total: number
  page: number
  page_size: number
}

export interface EntryFacetValue {
  value: string
  count: number
}

export interface EntryFacets {
  dimensions: EntryFacetValue[]
  statuses: EntryFacetValue[]
  sources: EntryFacetValue[]
}

export interface ConfigDoc {
  version: string
  path: string
  yaml: string
  data: Record<string, unknown>
  comments: Record<string, string>
  settings?: Record<string, unknown>
}

export interface ConfigChange {
  path: string
  old: unknown
  new: unknown
}

export interface ConfigImpact {
  dimension: string
  topic: string
  status: string
  count: number
  removed: boolean
  dimension_removed: boolean
}

export interface ConfigValidation {
  ok: boolean
  errors: string[]
  warnings: string[]
  changes?: ConfigChange[]
  restart_required?: string[]
  applied?: string[]
  impact?: ConfigImpact[]
}

export interface ConfigBackup {
  id: string
  name: string
  size: number
  updated_at: string
  version: string
  kind: 'settings' | 'taxonomy'
}

export interface ConfigWriteResult {
  ok: boolean
  version: string
  applied: string[]
  restart_required: string[]
  warnings: string[]
  backup: string | null
}

export interface SystemHealth {
  db_ok: boolean
  integrity: string
  error: string | null
  db_bytes: number
  wal_bytes: number
  journal_mode: string | null
  sqlite_version: string | null
  entries: number
  users: number
  pending_review: number
  tombstones: number
  updated_at: string | null
}

export interface JobRun {
  id: number
  job: string
  started_at: string
  finished_at: string | null
  ok: boolean | null
  stats: Record<string, unknown> | null
  error: string | null
}

export interface CountByName {
  [key: string]: string | number
  count: number
}

export interface SystemStats {
  by_status: Array<{ status: string; count: number }>
  by_dimension: Array<{ dimension: string; count: number }>
  by_source: Array<{ source: string; count: number }>
  top_topics: Array<{ dimension: string; topic: string; count: number }>
  review_trend: Array<{ date: string; count: number }>
  pending_backlog: Array<{ bucket: string; count: number }>
}

export interface AdminAudit {
  id: number
  actor: string
  action: string
  target: string
  ts: string
  detail: string | null
}


export interface AdminAuditList {
  items: AdminAudit[]
  total: number
  limit: number
  offset: number
}

export interface AdminAuditFacets {
  actions: string[]
  actors: string[]
}

export interface TopicDetail {
  multi: boolean
  sensitive: boolean
  aliases: string[]
}

export type TopicDetailMap = Record<string, Record<string, TopicDetail>>

export interface MergeTask {
  id: number
  user_source: string
  user_id: string
  taboo_count: number
  status: 'open' | 'done' | 'dismissed'
  proposal_json: string | null
  note: string | null
  created_at: string
  updated_at: string
}

export interface MergeTaskList {
  items: MergeTask[]
  total: number
}
