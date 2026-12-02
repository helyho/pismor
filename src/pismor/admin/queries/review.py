"""复核工作台的只读查询：队列、筛选面、条目详情与证据链。"""
import sqlite3

from pismor.core import conflict_marks, review_reason
from pismor.admin.queries.common import like_any, like_pattern
from pismor.core.lifecycle import alive_sql, queue_condition


BASE_QUEUE_CONDITION = queue_condition("entries")

# 审计待办第三分支：orphan_topic 行上"最新一条 audit_pending，且其后没有消解记录"。
# 不按 entry_version 匹配：编辑正文不应消解待办，旧版本记录由最新一条覆盖。
AUDIT_QUEUE_CONDITION = """
(entries.status='orphan_topic' AND EXISTS (
  SELECT 1 FROM review_history h
  WHERE h.entry_id=entries.id
    AND h.user_source=entries.user_source
    AND h.user_id=entries.user_id
    AND h.actor='audit' AND h.decision='audit_pending'
    AND h.rowid = (
      SELECT MAX(h2.rowid) FROM review_history h2
      WHERE h2.entry_id=h.entry_id AND h2.user_source=h.user_source
        AND h2.user_id=h.user_id AND h2.actor='audit'
        AND h2.decision='audit_pending'
    )
    AND NOT EXISTS (
      SELECT 1 FROM review_history r
      WHERE r.entry_id=h.entry_id AND r.user_source=h.user_source
        AND r.user_id=h.user_id AND r.rowid > h.rowid
        AND r.decision IN ('confirm','remove','merge','rekey','audit_dismissed')
    )
))
"""

QUEUE_CONDITION = f"(({BASE_QUEUE_CONDITION}) OR ({AUDIT_QUEUE_CONDITION}))"

# 队列行展示用：该条目最新一条 audit_pending 的 note（非 orphan 行通常为空）。
_LATEST_AUDIT_NOTE_SQL = (
    "(SELECT h.note FROM review_history h"
    " WHERE h.entry_id=entries.id AND h.user_source=entries.user_source"
    " AND h.user_id=entries.user_id AND h.actor='audit'"
    " AND h.decision='audit_pending' ORDER BY h.rowid DESC LIMIT 1)"
)

_RESOLVED_DECISIONS = ("confirm", "remove", "merge", "rekey", "audit_dismissed")


def _latest_audit_pending(conn, entry_id: str, user_source: str, user_id: str):
    return conn.execute(
        "SELECT note, rowid AS audit_rowid FROM review_history"
        " WHERE entry_id=? AND user_source=? AND user_id=?"
        " AND actor='audit' AND decision='audit_pending'"
        " ORDER BY rowid DESC LIMIT 1",
        (entry_id, user_source, user_id)).fetchone()


def _audit_pending_active(conn, entry, entry_id: str,
                          user_source: str, user_id: str) -> str | None:
    """orphan 行是否有未消解的审计待办；返回最新 note，否则 None。"""
    if entry["status"] != "orphan_topic":
        return None
    hit = _latest_audit_pending(conn, entry_id, user_source, user_id)
    if hit is None:
        return None
    placeholders = ",".join("?" * len(_RESOLVED_DECISIONS))
    resolved = conn.execute(
        "SELECT 1 FROM review_history WHERE entry_id=? AND user_source=? AND user_id=?"
        f" AND rowid>? AND decision IN ({placeholders}) LIMIT 1",
        (entry_id, user_source, user_id, hit["audit_rowid"], *_RESOLVED_DECISIONS),
    ).fetchone()
    return None if resolved is not None else hit["note"]


def queue_where(
    *,
    dimension: str | None = None,
    user_source: str | None = None,
    user_id: str | None = None,
    entry_id: str | None = None,
    q: str | None = None,
) -> tuple[str, tuple]:
    # QUEUE_CONDITION 内部是 OR，追加 AND 前必须整体加括号。
    where = f"({QUEUE_CONDITION})"
    params: list[str] = []
    if dimension:
        where += " AND dimension=?"
        params.append(dimension)
    if user_source:
        where += " AND user_source=?"
        params.append(user_source)
    if user_id:
        where += " AND user_id=?"
        params.append(user_id)
    if entry_id:
        where += " AND id=?"
        params.append(entry_id)
    if q:
        like = like_pattern(q)
        where += f" AND ({like_any('summary', 'body', 'topic', 'user_id')})"
        params.extend([like, like, like, like])
    return where, tuple(params)


def list_queue(
    conn: sqlite3.Connection,
    *,
    page: int,
    page_size: int,
    dimension: str | None = None,
    user_source: str | None = None,
    user_id: str | None = None,
    entry_id: str | None = None,
    q: str | None = None,
    order: str = "oldest",
    auto_min: float = 0.85,
    inferred_cap: float = 0.8,
) -> dict:
    where, params = queue_where(
        dimension=dimension,
        user_source=user_source,
        user_id=user_id,
        entry_id=entry_id,
        q=q,
    )
    total = conn.execute(
        f"SELECT COUNT(*) FROM entries WHERE {where}", params
    ).fetchone()[0]
    sort = "DESC" if order == "newest" else "ASC"
    rows = conn.execute(
        "SELECT id AS entry_id, user_source, user_id, dimension, topic, summary,"
        " confidence, status, variant, updated_at AS entry_version,"
        " degraded_reason AS note, updated_at, review_reason, review_reason_code,"
        f" conflict_with, {_LATEST_AUDIT_NOTE_SQL} AS audit_note"
        f" FROM entries WHERE {where}"
        f" ORDER BY updated_at {sort}, rowid {sort} LIMIT ? OFFSET ?",
        (*params, page_size, (page - 1) * page_size),
    ).fetchall()
    items = []
    for row in rows:
        item = dict(row)
        audit_note = item.get("audit_note")
        if audit_note and item["status"] == "orphan_topic":
            code, text = review_reason.build_audit_pending(audit_note)
        else:
            code, text = review_reason.derive_reason(
                conn, item, auto_min=auto_min, inferred_cap=inferred_cap)
        item["review_reason"] = text
        item["review_reason_code"] = code
        items.append(item)
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
    }


def get_facets(conn: sqlite3.Connection) -> dict:
    where, params = queue_where()
    dimensions = [
        {"value": row["value"], "count": row["count"]}
        for row in conn.execute(
            f"SELECT dimension AS value, COUNT(*) AS count FROM entries WHERE {where}"
            " GROUP BY dimension ORDER BY dimension",
            params,
        )
    ]
    sources = [
        {"value": row["value"], "count": row["count"]}
        for row in conn.execute(
            f"SELECT user_source AS value, COUNT(*) AS count FROM entries WHERE {where}"
            " GROUP BY user_source ORDER BY user_source",
            params,
        )
    ]
    return {"dimensions": dimensions, "sources": sources}


def get_entry_detail(
    conn: sqlite3.Connection,
    *,
    user_source: str,
    user_id: str,
    entry_id: str,
    auto_min: float = 0.85,
    inferred_cap: float = 0.8,
) -> dict | None:
    row = conn.execute(
        "SELECT * FROM entries WHERE user_source=? AND user_id=? AND id=?"
        f" AND {alive_sql('entries')}",
        (user_source, user_id, entry_id),
    ).fetchone()
    if row is None:
        return None
    entry = dict(row)
    audit_note = _audit_pending_active(conn, entry, entry_id, user_source, user_id)
    in_queue = (
        entry["status"] == "pending_review"
        or (entry["variant"] == "conflict"
            and entry["status"] in ("active", "degraded")
            and bool(entry["conflict_with"]))
        or audit_note is not None)
    if in_queue:
        if audit_note is not None and entry["status"] == "orphan_topic":
            code, text = review_reason.build_audit_pending(audit_note)
        else:
            code, text = review_reason.derive_reason(
                conn, entry, auto_min=auto_min, inferred_cap=inferred_cap)
        entry["review_reason"] = text
        entry["review_reason_code"] = code
    else:
        entry["review_reason"] = None
        entry["review_reason_code"] = None
    marks = conflict_marks.decode_or_empty(row["conflict_with"])
    entry["conflict_marks"] = marks
    # None = 向量表未启用，False = 缺失，True = 已建立；供详情抽屉展示与重建入口判断
    from pismor.pipeline.writer import entry_has_vector
    entry["has_vector"] = entry_has_vector(conn, entry_id)

    sources = [
        dict(source)
        for source in conn.execute(
            "SELECT seq, origin_type, origin_ref, quote, kind FROM sources"
            " WHERE user_source=? AND user_id=? AND entry_id=? ORDER BY seq",
            (user_source, user_id, entry_id),
        )
    ]
    history = [
        dict(item)
        for item in conn.execute(
            "SELECT decision, actor, ts, note, entry_version FROM review_history"
            " WHERE entry_id=? AND user_source=? AND user_id=?"
            " ORDER BY ts DESC, rowid DESC",
            (entry_id, user_source, user_id),
        )
    ]
    clarifications = []
    for item in conn.execute(
        "SELECT conflicting_ids, question, issued_at, ttl_days FROM pending_clarifications"
        " WHERE user_source=? AND user_id=? ORDER BY issued_at DESC",
        (user_source, user_id),
    ):
        try:
            ids = conflict_marks.decode_or_empty(item["conflicting_ids"])
        except (TypeError, ValueError):
            ids = []
        clarifications.append({
            "conflicting_ids": [str(v) for v in ids] if isinstance(ids, list) else [],
            "question": item["question"],
            "issued_at": item["issued_at"],
            "ttl_days": item["ttl_days"],
        })
    conflicts = []
    for mark in marks:
        if mark == row["id"]:
            continue
        other = conn.execute(
            "SELECT id, dimension, topic, summary, status FROM entries"
            " WHERE user_source=? AND user_id=? AND id=?",
            (user_source, user_id, mark),
        ).fetchone()
        if other is not None:
            conflicts.append(dict(other))
    return {
        "entry": entry,
        "sources": sources,
        "history": history,
        "clarifications": clarifications,
        "conflicts": conflicts,
    }
