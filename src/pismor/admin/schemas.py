from typing import Literal

from pydantic import BaseModel, Field, field_validator

from pismor.core.schemas import _KEY_UNSAFE_CHARS


class PrincipalOut(BaseModel):
    subject: str
    display_name: str
    roles: list[str]
    capabilities: list[str]


class StatusCount(BaseModel):
    status: str
    count: int


class DimensionCount(BaseModel):
    dimension: str
    count: int


class OverviewOut(BaseModel):
    users: int
    entries: int
    pending_review: int
    conflicts: int
    tombstones: int
    db_bytes: int
    wal_bytes: int
    by_status: list[StatusCount]
    by_dimension: list[DimensionCount]
    updated_at: str | None


class ReviewQueueItem(BaseModel):
    entry_id: str
    user_source: str
    user_id: str
    dimension: str
    topic: str
    variant: str
    summary: str
    confidence: float
    status: str
    entry_version: str
    note: str | None = None
    audit_note: str | None = None
    review_reason: str | None = None
    review_reason_code: str | None = None


class ReviewQueueOut(BaseModel):
    items: list[ReviewQueueItem]
    total: int
    page: int
    page_size: int


class ReviewFacetValue(BaseModel):
    value: str
    count: int


class ReviewFacetsOut(BaseModel):
    dimensions: list[ReviewFacetValue]
    sources: list[ReviewFacetValue]


class ReviewEntryOut(BaseModel):
    user_source: str
    user_id: str
    dimension: str
    topic: str
    variant: str
    variant_seq: int
    id: str
    confidence: float
    status: str
    body: str
    summary: str
    created_at: str
    updated_at: str
    last_reinforced_at: str
    degraded_reason: str | None = None
    superseded_by: str | None = None
    topic_new: str | None = None
    conflict_with: str | None = None
    conflict_marks: list[str] = Field(default_factory=list)
    reinforcements: int
    last_seen_at: str | None = None
    archived_at: str | None = None
    review_reason: str | None = None
    review_reason_code: str | None = None
    # None = 向量表未启用（embedding.enabled=false）；False = 缺失；True = 已建立
    has_vector: bool | None = None


class EntryVectorRebuildIn(BaseModel):
    user_source: str
    user_id: str
    entry_id: str


class EntryVectorRebuildOut(BaseModel):
    ok: bool = True
    id: str
    had_vector: bool | None = None
    body_chars: int = 0


class ReviewSourceOut(BaseModel):
    seq: int
    origin_type: str
    origin_ref: str
    quote: str
    kind: str


class ReviewHistoryOut(BaseModel):
    decision: str
    actor: str
    ts: str
    note: str | None = None
    entry_version: str


class ReviewClarificationOut(BaseModel):
    conflicting_ids: list[str]
    question: str
    issued_at: str
    ttl_days: int


class ReviewConflictOut(BaseModel):
    id: str
    dimension: str
    topic: str
    summary: str
    status: str


class ReviewSiblingOut(BaseModel):
    id: str
    dimension: str
    topic: str
    variant: str
    variant_seq: int
    status: str
    summary: str


class ReviewDetailOut(BaseModel):
    entry: ReviewEntryOut
    sources: list[ReviewSourceOut]
    history: list[ReviewHistoryOut]
    clarifications: list[ReviewClarificationOut]
    conflicts: list[ReviewConflictOut]
    allowed_topics: list[str] = Field(default_factory=list)  # confirm 时可归一的目标 topic
    multi: bool = False  # 同主题是否允许多条；确认时决定并存还是替换
    siblings: list[ReviewSiblingOut] = Field(default_factory=list)  # 同主题其他存活行，供合并选择


class ReviewDecisionIn(BaseModel):
    user_source: str
    user_id: str
    entry_id: str
    decision: Literal["confirm", "remove", "fix", "dismiss"]
    entry_version: str
    note: str | None = None
    body: str | None = None
    summary: str | None = None
    topic: str | None = None  # confirm 时归一目标 topic（必须在维度白名单内）
    target_id: str | None = None  # confirm 时合并到指定条目（同用户同维度）


class ReviewDecisionOut(BaseModel):
    noop: bool
    updated: int | None = None
    merged_into: str | None = None
    merged_into_id: str | None = None
    rekeyed_to: str | None = None
    invalid_topic: bool | None = None
    invalid_target: bool | None = None
    invalid: str | None = None


class UserListItem(BaseModel):
    user_source: str
    user_id: str
    entries: int
    pending_review: int
    conflicts: int
    updated_at: str | None = None


class UserListOut(BaseModel):
    items: list[UserListItem]
    total: int
    page: int
    page_size: int


class TombstoneItem(BaseModel):
    user_source: str
    user_id: str
    deleted_at: str
    requested_by: str
    purged_at: str | None = None


class TombstoneListOut(BaseModel):
    items: list[TombstoneItem]
    total: int
    page: int
    page_size: int


class UserEntryOut(BaseModel):
    id: str
    dimension: str
    topic: str
    variant: str
    variant_seq: int
    status: str
    confidence: float
    summary: str
    body: str
    created_at: str
    updated_at: str
    last_reinforced_at: str
    degraded_reason: str | None = None
    superseded_by: str | None = None
    topic_new: str | None = None
    conflict_with: str | None = None
    reinforcements: int
    archived_at: str | None = None
    sources_count: int = 0


class TombstoneInfo(BaseModel):
    deleted_at: str
    requested_by: str
    purged_at: str | None = None


class UserDetailOut(BaseModel):
    user_source: str
    user_id: str
    entries: list[UserEntryOut]
    by_dimension: list[DimensionCount]
    by_status: list[StatusCount]
    clarifications: list[ReviewClarificationOut]
    tombstone: TombstoneInfo | None = None
    entries_count: int
    pending_review: int
    conflicts: int
    first_seen: str | None = None
    updated_at: str | None = None
    last_reinforced_at: str | None = None


class AssembleEntryOut(BaseModel):
    id: str
    text: str
    confidence: float
    status: str


class AssembleClarificationOut(BaseModel):
    conflicting_ids: list[str]
    question: str


class AssembleOut(BaseModel):
    entries: list[AssembleEntryOut]
    budget_used: int
    merge_task: bool
    clarification_needed: list[AssembleClarificationOut]
    rendered: str


class DeleteUserOut(BaseModel):
    deleted: bool
    mode: str = "soft"


class MergeTaskOut(BaseModel):
    id: int
    user_source: str
    user_id: str
    taboo_count: int
    status: Literal["open", "done", "dismissed"]
    proposal_json: str | None = None
    note: str | None = None
    created_at: str
    updated_at: str


class MergeTaskListOut(BaseModel):
    items: list[MergeTaskOut]
    total: int


class MergeTaskResolveIn(BaseModel):
    status: Literal["done", "dismissed"]
    note: str | None = None


class RestoreUserOut(BaseModel):
    restored: bool


class PurgeUserOut(BaseModel):
    purged: bool


class EntryListItem(BaseModel):
    id: str
    user_source: str
    user_id: str
    dimension: str
    topic: str
    variant: str
    variant_seq: int
    summary: str
    status: str
    confidence: float
    updated_at: str
    last_reinforced_at: str
    reinforcements: int
    conflict_with: str | None = None
    sources_count: int = 0


class EntryListOut(BaseModel):
    items: list[EntryListItem]
    total: int
    page: int
    page_size: int


class EntryFacetValue(BaseModel):
    value: str
    count: int


class EntryFacetsOut(BaseModel):
    dimensions: list[EntryFacetValue]
    statuses: list[EntryFacetValue]
    sources: list[EntryFacetValue]


class EntryEditIn(BaseModel):
    user_source: str
    user_id: str
    entry_id: str
    expected_version: str
    new_dimension: str
    new_topic: str
    confidence: float = Field(ge=0, le=1)
    status: Literal["pending_review", "orphan_topic", "active", "degraded", "archived"]
    summary: str
    body: str
    degraded_reason: str | None = None


class EntryEditConflict(BaseModel):
    id: str
    dimension: str
    topic: str
    status: str
    summary: str


class EntryEditCheckOut(BaseModel):
    ok: bool
    errors: list[str] = Field(default_factory=list)
    # 与 errors 一一对应的稳定错误码（审查 #7：前端按 code 定位字段）
    codes: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    conflicts: list[EntryEditConflict] = Field(default_factory=list)
    # 预检必须回传实际写入值：归一后的 canonical topic 与 cap 后置信度
    topic: str | None = None
    confidence: float | None = None
    predicted_status: str | None = None


class EntryEditOut(BaseModel):
    ok: bool
    id: str | None = None
    updated_at: str | None = None
    warnings: list[str] = Field(default_factory=list)


class EntryDeleteTarget(BaseModel):
    id: str
    dimension: str
    topic: str
    variant: str
    variant_seq: int
    status: str
    summary: str
    updated_at: str


class EntryDeleteCascaded(BaseModel):
    id: str
    variant: str
    variant_seq: int
    status: str
    summary: str
    updated_at: str


class EntryDeleteRecall(BaseModel):
    """删除冲突副本后会被解除锁定并进入召回的存活行（审查 #14）。"""
    id: str
    dimension: str
    topic: str
    status: str
    summary: str


class EntryDeleteImpacts(BaseModel):
    """删除的连带影响计数（审查 #15）。"""
    entries: int = 0
    sources: int = 0
    review_history: int = 0
    embeddings: int = 0
    pending_clarifications: int = 0


class EntryDeletePreviewOut(BaseModel):
    target: EntryDeleteTarget
    cascaded: list[EntryDeleteCascaded] = Field(default_factory=list)
    total: int
    warnings: list[str] = Field(default_factory=list)
    recall_unlocked: list[EntryDeleteRecall] = Field(default_factory=list)
    impacts: EntryDeleteImpacts = Field(default_factory=EntryDeleteImpacts)
    user_deleted: bool = False


class EntryDeleteOut(BaseModel):
    deleted: list[str] = Field(default_factory=list)


class FieldErrorOut(BaseModel):
    """字段级校验错误（entry_service.FieldError 的出参形状）。"""
    field: str
    code: str
    message: str


class EntryCreateIn(BaseModel):
    # confidence 无 pydantic 约束：越界走 check_content 的 out_of_range
    # FieldError → 400（业务校验单一出口），pydantic 拦截会变成 422；缺省 1.0
    user_source: str
    user_id: str
    dimension: str
    topic: str
    summary: str
    body: str
    quote: str
    confidence: float = 1.0
    # 与 /events 的 TextEvent.origin_ref 同口径：证据链展示字段，限长且禁控制字符
    origin_ref: str | None = Field(default=None, max_length=512)

    @field_validator("origin_ref")
    @classmethod
    def _validate_origin_ref(cls, value: str | None) -> str | None:
        if value is not None and _KEY_UNSAFE_CHARS.search(value):
            raise ValueError("origin_ref must not contain control characters")
        return value


class EntryConflictRow(BaseModel):
    id: str
    dimension: str
    topic: str
    status: str
    summary: str
    confidence: float
    updated_at: str


class EntryCreateOut(BaseModel):
    ok: bool
    id: str | None = None
    dimension: str
    topic: str
    status: str | None = None
    confidence: float | None = None
    warnings: list[str] = Field(default_factory=list)
    conflicts: list[EntryConflictRow] = Field(default_factory=list)


class EntryValidateOut(BaseModel):
    ok: bool
    normalized_topic: str
    errors: list[FieldErrorOut] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    conflicts: list[EntryConflictRow] = Field(default_factory=list)
    # 预检与创建同口径（审查 #5）：预计落库状态与 cap 后的置信度
    predicted_status: str | None = None
    confidence: float | None = None


class ConfigWriteIn(BaseModel):
    expected_version: str
    yaml: str | None = None
    data: dict | None = None


class ConfigValidateIn(BaseModel):
    yaml: str | None = None
    data: dict | None = None


class ConfigBackupOut(BaseModel):
    id: str
    name: str
    size: int
    updated_at: str
    version: str
    kind: str


class ConfigWriteOut(BaseModel):
    ok: bool
    version: str
    applied: list[str] = []
    restart_required: list[str] = []
    warnings: list[str] = []
    backup: str | None = None


class SystemHealthOut(BaseModel):
    db_ok: bool
    integrity: str
    error: str | None = None
    db_bytes: int = 0
    wal_bytes: int = 0
    journal_mode: str | None = None
    sqlite_version: str | None = None
    entries: int = 0
    users: int = 0
    pending_review: int = 0
    tombstones: int = 0
    updated_at: str | None = None


class JobRunOut(BaseModel):
    id: int
    job: str
    started_at: str
    finished_at: str | None = None
    ok: bool | None = None
    stats: dict | None = None
    error: str | None = None


class SystemStatsOut(BaseModel):
    by_status: list[dict]
    by_dimension: list[dict]
    by_source: list[dict]
    top_topics: list[dict]
    review_trend: list[dict]
    pending_backlog: list[dict]


class AdminAuditOut(BaseModel):
    id: int
    actor: str
    action: str
    target: str
    ts: str
    detail: str | None = None


class AdminAuditListOut(BaseModel):
    items: list[AdminAuditOut]
    total: int
    limit: int
    offset: int


class AdminAuditFacetsOut(BaseModel):
    actions: list[str]
    actors: list[str]
