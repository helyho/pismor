"""复核原因：稳定 code、中文文案与历史记录推导。

写入方（闸门、审计、写入器、管理端）用 :func:`build` 生成文案并落库；
查询方对没有落库原因的历史行用 :func:`derive_reason` 按现有线索推导。
"""
from __future__ import annotations

from pismor.core import conflict_marks

GATE_FORCE = "gate_force"
GATE_INFERRED = "gate_inferred"
GATE_LOW_CONFIDENCE = "gate_low_confidence"
GATE_ORPHAN = "gate_orphan"
SUPERSEDED = "superseded"
CONFLICT = "conflict"
MANUAL = "manual"
UNKNOWN = "unknown"

AUDIT_PREFIX = "audit:"

AUDIT_RULE_LABELS = {
    "conflict_with_json": "冲突标记不是合法 JSON 数组",
    "taboo_negation": "taboo 条目证据不含否定词",
    "quote_required": "缺少证据原文",
    "inferred_cap": "推断类证据置信度超过上限",
    "unique_key": "同键重复",
    "status_consistency": "状态与变体不一致",
    "instruction_pattern": "正文包含指令模式",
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
        auto_min = float(ctx.get("auto_min") or 0.85)
        return code, (
            f"自动抽取：推断类证据，置信度 {confidence:.2f} 未达自动入档阈值 {auto_min:.2f}")
    if code == GATE_LOW_CONFIDENCE:
        confidence = float(ctx.get("confidence") or 0)
        auto_min = float(ctx.get("auto_min") or 0.85)
        return code, f"自动抽取：置信度 {confidence:.2f} 未达自动入档阈值 {auto_min:.2f}"
    if code == GATE_ORPHAN:
        return code, "自动抽取：词表外主题待确认归类"
    if code == SUPERSEDED:
        return code, "同主题出现新证据，本条作为旧版本快照等待复核"
    if code == CONFLICT:
        topic = ctx.get("topic")
        return code, (f"与「{topic}」内容冲突，等待澄清" if topic
                      else "与另一条记忆内容冲突，等待澄清")
    if code == MANUAL:
        return code, "人工转入待复核"
    return code, "历史记录未保留入队原因（可能为人工转入）"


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

    if _get(row, "dimension") == "orphan":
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
    confidence = float(_get(row, "confidence") or 0)
    if kind_row is not None and kind_row["kind"] == "inferred":
        return build(GATE_INFERRED, confidence=confidence, auto_min=auto_min,
                     inferred_cap=inferred_cap)
    if confidence < auto_min:
        return build(GATE_LOW_CONFIDENCE, confidence=confidence, auto_min=auto_min)
    return build(UNKNOWN)
