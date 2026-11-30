"""条目级物理删除：预览、级联清理与 taboo 归并任务刷新。

调用方负责事务边界：本模块只执行 SQL，不 commit。删除不可恢复，级联范围
与 preview 使用同一条件（user_source + user_id + dimension + topic）。
"""
from __future__ import annotations

from datetime import datetime, timezone

from pismor.core import conflict_marks
from pismor.core.lifecycle import is_tombstoned
from pismor.serving.merge_task import taboo_count


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _related_counts(conn, user_source: str, user_id: str, entry_ids: list[str]) -> dict:
    """预览：连带删除的附属数据行数（审查 #15：total 只算 entries 会低估影响）。"""
    if not entry_ids:
        return {"entries": 0, "sources": 0, "review_history": 0,
                "embeddings": 0, "pending_clarifications": 0}
    placeholders = ",".join("?" * len(entry_ids))

    def count(table: str) -> int:
        return conn.execute(
            f"SELECT COUNT(*) AS n FROM {table}"
            f" WHERE user_source=? AND user_id=? AND entry_id IN ({placeholders})",
            (user_source, user_id, *entry_ids),
        ).fetchone()["n"]

    embeddings = 0
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='embeddings'"
    ).fetchone():
        embeddings = conn.execute(
            f"SELECT COUNT(*) AS n FROM embeddings WHERE entry_id IN ({placeholders})",
            tuple(entry_ids),
        ).fetchone()["n"]

    deleted = {str(i) for i in entry_ids}
    clarifications = 0
    for row in conn.execute(
        "SELECT conflicting_ids FROM pending_clarifications"
        " WHERE user_source=? AND user_id=?",
        (user_source, user_id),
    ):
        ids = conflict_marks.decode_or_empty(row["conflicting_ids"])
        if any(str(i) in deleted for i in ids):
            clarifications += 1

    return {
        "entries": len(entry_ids),
        "sources": count("sources"),
        "review_history": count("review_history"),
        "embeddings": embeddings,
        "pending_clarifications": clarifications,
    }


def _recall_unlocked(conn, user_source: str, user_id: str,
                     entry_ids: list[str]) -> list[dict]:
    """删除后 conflict_with 变空且仍存活的行：会立刻进入召回（审查 #14）。

    settled 口径（status active/degraded + conflict_with 为空）在删除冲突副本的
    瞬间成立，预览/确认框必须提前说明这一后果。
    """
    deleted = {str(i) for i in entry_ids}
    out = []
    for row in conn.execute(
        "SELECT id, dimension, topic, status, summary, conflict_with FROM entries"
        " WHERE user_source=? AND user_id=? AND conflict_with IS NOT NULL",
        (user_source, user_id),
    ):
        if row["id"] in deleted:
            continue
        remaining = conflict_marks.remove(row["conflict_with"], deleted)
        if remaining == row["conflict_with"]:
            continue
        if not conflict_marks.decode(remaining) and row["status"] in ("active", "degraded"):
            out.append({
                "id": row["id"],
                "dimension": row["dimension"],
                "topic": row["topic"],
                "status": row["status"],
                "summary": row["summary"],
            })
    return out


def preview_entry_delete(
    conn,
    *,
    user_source: str,
    user_id: str,
    entry_id: str,
    cascade: bool = True,
) -> dict | None:
    """返回删除确认所需的目标与级联清单；条目不存在 → None。"""
    row = conn.execute(
        "SELECT id, dimension, topic, variant, variant_seq, status, summary, updated_at"
        " FROM entries WHERE user_source=? AND user_id=? AND id=?",
        (user_source, user_id, entry_id),
    ).fetchone()
    if row is None:
        return None

    cascaded = []
    if cascade and row["variant"] == "normal":
        cascaded = [dict(r) for r in conn.execute(
            "SELECT id, variant, variant_seq, status, summary, updated_at"
            " FROM entries WHERE user_source=? AND user_id=? AND dimension=? AND topic=?"
            " AND variant='conflict' ORDER BY variant_seq",
            (user_source, user_id, row["dimension"], row["topic"]),
        ).fetchall()]

    warnings = []
    if row["dimension"] == "taboo":
        warnings.append("该条属于 taboo（禁忌）维度，删除后该用户的必带约束立即失效。")
    elif row["dimension"] == "identity":
        warnings.append("该条属于 identity（身份）维度，删除后该用户的必带约束立即失效。")

    preview_ids = [row["id"], *[c["id"] for c in cascaded]]
    recall_unlocked = _recall_unlocked(conn, user_source, user_id, preview_ids)
    if recall_unlocked:
        warnings.append(
            f"删除后 {len(recall_unlocked)} 条条目的冲突标记将解除，这些条目会立即进入召回。")
    impacts = _related_counts(conn, user_source, user_id, preview_ids)
    user_deleted = is_tombstoned(conn, user_source, user_id)

    return {
        "target": {
            "id": row["id"],
            "dimension": row["dimension"],
            "topic": row["topic"],
            "variant": row["variant"],
            "variant_seq": row["variant_seq"],
            "status": row["status"],
            "summary": row["summary"],
            "updated_at": row["updated_at"],
        },
        "cascaded": cascaded,
        "total": 1 + len(cascaded),
        "warnings": warnings,
        "recall_unlocked": recall_unlocked,
        "impacts": impacts,
        "user_deleted": user_deleted,
    }


def purge_entry(
    conn,
    *,
    user_source: str,
    user_id: str,
    entry_id: str,
    cascade_conflicts: bool = True,
    expected_version: str | None = None,
    require_statuses: tuple[str, ...] | None = None,
    forbid_variants: tuple[str, ...] = (),
    taboo_merge_threshold: int | None = None,
    expected_cascaded: frozenset[str] | None = None,
) -> list[str]:
    """物理删除条目及其附属数据；返回实际删除的 entry id 列表。

    - expected_version：目标行 updated_at 的 CAS；失配返回 []，不碰任何附属表。
    - require_statuses / forbid_variants：复核台 remove 的原有准入条件。
    - cascade_conflicts：仅目标为 normal 时生效，连带同维度同主题全部 conflict。
    - expected_cascaded：管理端预览时展示的级联 id 集合；与当前集合不一致返回 []，
      由路由提示“条目已变化，请重新预览”。
    """
    row = conn.execute(
        "SELECT id, dimension, topic, variant, status, updated_at"
        " FROM entries WHERE user_source=? AND user_id=? AND id=?",
        (user_source, user_id, entry_id),
    ).fetchone()
    if row is None:
        return []
    if expected_version is not None and row["updated_at"] != expected_version:
        return []
    if require_statuses is not None and row["status"] not in require_statuses:
        return []
    if row["variant"] in forbid_variants:
        return []

    cascaded = []
    if cascade_conflicts and row["variant"] == "normal":
        cascaded = conn.execute(
            "SELECT id, dimension, status FROM entries"
            " WHERE user_source=? AND user_id=? AND dimension=? AND topic=?"
            " AND variant='conflict'",
            (user_source, user_id, row["dimension"], row["topic"]),
        ).fetchall()
    if expected_cascaded is not None and frozenset(
            r["id"] for r in cascaded) != expected_cascaded:
        return []

    if expected_version is not None:
        cur = conn.execute(
            "DELETE FROM entries WHERE user_source=? AND user_id=? AND id=?"
            " AND updated_at=?",
            (user_source, user_id, entry_id, expected_version),
        )
        if cur.rowcount == 0:
            return []
    else:
        conn.execute(
            "DELETE FROM entries WHERE user_source=? AND user_id=? AND id=?",
            (user_source, user_id, entry_id),
        )

    cascaded_ids = [r["id"] for r in cascaded]
    for cascaded_id in cascaded_ids:
        conn.execute(
            "DELETE FROM entries WHERE user_source=? AND user_id=? AND id=?",
            (user_source, user_id, cascaded_id),
        )
    deleted_ids = [entry_id, *cascaded_ids]

    now = _utcnow()
    for deleted_id in deleted_ids:
        conn.execute(
            "DELETE FROM sources WHERE user_source=? AND user_id=? AND entry_id=?",
            (user_source, user_id, deleted_id),
        )
        conn.execute(
            "DELETE FROM review_history WHERE user_source=? AND user_id=? AND entry_id=?",
            (user_source, user_id, deleted_id),
        )
        # bump updated_at：引用被清掉的行虽然内容变了，版本号必须跟着变（审查 #17）
        conn.execute(
            "UPDATE entries SET superseded_by=NULL, updated_at=?"
            " WHERE user_source=? AND user_id=? AND superseded_by=?",
            (now, user_source, user_id, deleted_id),
        )
    if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='embeddings'"
    ).fetchone():
        for deleted_id in deleted_ids:
            conn.execute("DELETE FROM embeddings WHERE entry_id=?", (deleted_id,))

    _drop_clarifications(conn, user_source, user_id, deleted_ids)
    _clear_conflict_marks(conn, user_source, user_id, deleted_ids)

    touched_alive_taboo = any(
        r["dimension"] == "taboo" and r["status"] in ("active", "degraded")
        for r in [row, *cascaded]
    )
    if touched_alive_taboo:
        _refresh_merge_task(conn, user_source, user_id, taboo_merge_threshold)

    return deleted_ids


def _drop_clarifications(conn, user_source: str, user_id: str,
                         deleted_ids: list[str]) -> None:
    """引用任一被删 id 的待澄清整行删除：question 摘要可能已泄露，不能保留。"""
    deleted = {str(i) for i in deleted_ids}
    rows = conn.execute(
        "SELECT conflicting_ids FROM pending_clarifications"
        " WHERE user_source=? AND user_id=?",
        (user_source, user_id),
    ).fetchall()
    for row in rows:
        ids = conflict_marks.decode_or_empty(row["conflicting_ids"])
        if any(str(i) in deleted for i in ids):
            conn.execute(
                "DELETE FROM pending_clarifications"
                " WHERE user_source=? AND user_id=? AND conflicting_ids=?",
                (user_source, user_id, row["conflicting_ids"]),
            )


def _clear_conflict_marks(conn, user_source: str, user_id: str,
                          deleted_ids: list[str]) -> None:
    """清掉其他行 conflict_with 中指向被删 id 的标记；同步 bump updated_at（审查 #17）。"""
    now = _utcnow()
    deleted = {str(i) for i in deleted_ids}
    rows = conn.execute(
        "SELECT id, conflict_with FROM entries"
        " WHERE user_source=? AND user_id=? AND conflict_with IS NOT NULL",
        (user_source, user_id),
    ).fetchall()
    for row in rows:
        raw = row["conflict_with"]
        if conflict_marks.decode(raw) is None:
            continue
        kept = conflict_marks.remove(raw, deleted)
        if kept == raw:
            continue
        conn.execute(
            "UPDATE entries SET conflict_with=?, updated_at=?,"
            " review_reason=CASE WHEN ? IS NULL THEN NULL ELSE review_reason END,"
            " review_reason_code=CASE WHEN ? IS NULL THEN NULL ELSE review_reason_code END"
            " WHERE id=?",
            (kept, now, kept, kept, row["id"]),
        )


def _refresh_merge_task(conn, user_source: str, user_id: str,
                        threshold: int | None) -> None:
    """taboo 存活条数变化后刷新 open 任务：不新建，清空旧提案。"""
    count = taboo_count(conn, user_source, user_id)
    now = _utcnow()
    conn.execute(
        "UPDATE merge_tasks SET taboo_count=?, proposal_json=NULL, updated_at=?"
        " WHERE user_source=? AND user_id=? AND status='open'",
        (count, now, user_source, user_id),
    )
    if threshold is not None and count < threshold:
        conn.execute(
            "UPDATE merge_tasks SET status='dismissed',"
            " note=COALESCE(note, 'auto_dismissed_after_delete'), updated_at=?"
            " WHERE user_source=? AND user_id=? AND status='open'",
            (now, user_source, user_id),
        )
