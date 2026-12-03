"""复核原因：稳定 code、中文文案与历史记录推导。

写入方（闸门、审计、写入器、管理端）用 :func:`build` 生成文案并落库；
查询方对没有落库原因的历史行用 :func:`derive_reason` 按现有线索推导。
"""
from __future__ import annotations

from pismor.core import conflict_marks

GATE_FORCE = "gate_force"
GATE_INFERRED = "gate_inferred"
GATE_LOW_CONFIDENCE = "gate_low_confidence"
GATE_EVIDENCE_KIND = "gate_evidence_kind"
GATE_ORPHAN = "gate_orphan"
GATE_ORPHAN_SLUG = "gate_orphan_slug"
SUPERSEDED = "superseded"
CONFLICT = "conflict"
MANUAL = "manual"
UNKNOWN = "unknown"

AUDIT_PREFIX = "audit:"
# 观察区审计待办：review_history(actor='audit', decision='audit_pending') 的 note。
AUDIT_PENDING_PREFIX = "audit_pending:"

AUDIT_RULE_LABELS = {
    "conflict_with_json": "冲突标记不是合法 JSON 数组",
    "taboo_negation": "taboo 条目证据不含否定词",
    "quote_required": "缺少证据原文",
    "inferred_cap": "推断类证据置信度超过上限",
    "unique_key": "同键重复",
    "status_consistency": "状态与变体不一致",
    "instruction_pattern": "正文包含指令模式",
}

# 日批 _queue_audit 写入的 note 前缀 → 中文说明；冒号后的 detail 原样附在括号里。
AUDIT_PENDING_LABELS = {
    "taboo_orphan": "taboo 词表外候选，禁止自动建桶",
    "taboo_orphan_expired": "taboo 观察区超期，保留待人工",
    "merge_key_conflict": "晋级目标键已被占用",
    "illegal_transition": "观察区行非法迁移",
    "invalid_decision": "归并判定不合法",
    "disabled_topic": "目标主题已停用",
    "merge_target_not_in_taxonomy": "归并目标不在词表",
    "sensitive_topic": "目标主题敏感",
    "taboo_new_topic_queued": "新主题声称 taboo，禁止运行期扩充",
    "new_topic_queued": "新主题未开启自动激活",
}


def build(code: str, **ctx) -> tuple[str, str]:
    """返回 ``(code, 中文文案)``；未知 code 归入历史原因兜底文案。"""
    if code.startswith(AUDIT_PREFIX):
        rule = code[len(AUDIT_PREFIX):]
        return code, f"审计命中：{AUDIT_RULE_LABELS.get(rule, rule)}"
    if code == GATE_FORCE:
        return code, "自动抽取：强制人工复核（taboo 词表外候选，禁止自动建桶）"
    if code == GATE_INFERRED:
        confidence = float(ctx.get("confidence") or 0)
        cap = float(ctx.get("inferred_cap") or 0.8)
        return code, (
            f"自动抽取：推断类证据不自动入库，置信度 {confidence:.2f}（上限 {cap:.2f}）")
    if code == GATE_LOW_CONFIDENCE:
        confidence = float(ctx.get("confidence") or 0)
        auto_min = float(ctx.get("auto_min") or 0.85)
        return code, f"自动抽取：置信度 {confidence:.2f} 未达自动入档阈值 {auto_min:.2f}"
    if code == GATE_EVIDENCE_KIND:
        return code, (f"自动抽取：证据类型 {ctx.get('kind')} 非 explicit，"
                      "不自动入档，转人工复核")
    if code == GATE_ORPHAN:
        return code, "自动抽取：词表外主题待确认归类"
    if code == GATE_ORPHAN_SLUG:
        return code, "自动抽取：观察区主题键不是英文 slug，需人工归一后归档"
    if code == SUPERSEDED:
        return code, "同主题出现新证据，本条作为旧版本快照等待复核"
    if code == CONFLICT:
        topic = ctx.get("topic")
        return code, (f"与「{topic}」内容冲突，等待澄清" if topic
                      else "与另一条记忆内容冲突，等待澄清")
    if code == MANUAL:
        return code, "人工转入待复核"
    return code, "历史记录未保留入队原因（可能为人工转入）"


def build_audit_pending(note: str | None) -> tuple[str, str]:
    """把 audit_pending 的 note 映射成复核队列原因。

    note 形如 ``taboo_orphan: <topic_new>``、``merge_key_conflict: <dim>_<topic>``；
    前缀做稳定 code，冒号后的 detail 附在文案里。
    """
    reason, _, detail = (note or "").partition(":")
    reason = reason.strip()
    code = AUDIT_PENDING_PREFIX + reason
    label = AUDIT_PENDING_LABELS.get(reason, reason or "审计待办")
    detail = detail.strip()
    text = f"审计待办：{label}" + (f"（{detail}）" if detail else "")
    return code, text


def _get(row, key, default=None):
    """兼容 dict 与 sqlite3.Row：后者没有 .get。"""
    try:
        keys = row.keys()
    except AttributeError:
        keys = ()
    return row[key] if key in keys else default


def _opponent_topic(conn, row, conflict_with) -> str | None:
    ids = conflict_marks.decode_or_empty(conflict_with)
    if not ids:
        return None
    placeholders = ",".join("?" * len(ids))
    hit = conn.execute(
        "SELECT topic FROM entries WHERE user_source=? AND user_id=?"
        f" AND id IN ({placeholders}) LIMIT 1",
        (_get(row, "user_source"), _get(row, "user_id"), *ids)).fetchone()
    return hit["topic"] if hit is not None else None


def derive_reason(
    conn,
    row,
    *,
    auto_min: float = 0.85,
    inferred_cap: float = 0.8,
) -> tuple[str, str]:
    """推导一条队列记录进入复核的原因；落库值优先。"""
    stored = _get(row, "review_reason")
    if stored:
        return _get(row, "review_reason_code") or UNKNOWN, stored

    variant = _get(row, "variant") or "normal"
    if variant == "snapshot":
        return build(SUPERSEDED)

    conflict_with = _get(row, "conflict_with")
    if variant == "conflict" and conflict_with:
        return build(CONFLICT, topic=_opponent_topic(conn, row, conflict_with))

    if _get(row, "variant") == "orphan" or _get(row, "dimension") == "orphan":
        return build(GATE_ORPHAN)

    entry_id = _get(row, "id") or _get(row, "entry_id")
    user_source = _get(row, "user_source")
    user_id = _get(row, "user_id")
    hit = conn.execute(
        "SELECT note FROM review_history WHERE entry_id=? AND user_source=?"
        " AND user_id=? AND actor='audit' AND decision='flagged'"
        " AND entry_version=? ORDER BY ts DESC, rowid DESC LIMIT 1",
        (entry_id, user_source, user_id, _get(row, "updated_at"))).fetchone()
    if hit is not None and hit["note"]:
        return build(AUDIT_PREFIX + hit["note"])

    kind_row = conn.execute(
        "SELECT kind FROM sources WHERE user_source=? AND user_id=?"
        " AND entry_id=? ORDER BY seq DESC LIMIT 1",
        (user_source, user_id, entry_id)).fetchone()
    kind = kind_row["kind"] if kind_row is not None else None
    confidence = float(_get(row, "confidence") or 0)
    if kind == "inferred":
        return build(GATE_INFERRED, confidence=confidence,
                     inferred_cap=inferred_cap)
    if confidence < auto_min:
        return build(GATE_LOW_CONFIDENCE, confidence=confidence, auto_min=auto_min)
    if kind and kind not in ("explicit", "inferred"):
        return build(GATE_EVIDENCE_KIND, kind=kind)
    return build(UNKNOWN)
