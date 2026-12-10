"""复核判定的事务逻辑（公开 API 与管理 API 共用）。

调用方负责开启事务：本模块只做判定、版本推进与矛盾收尾，不 commit。
`entry_version` 是 `entries.updated_at` 的乐观锁标记；版本失配返回 noop。
"""
from datetime import datetime, timezone

from pismor.core import conflict_marks
from pismor.core.lifecycle import IllegalTransition, check_transition
from pismor.pipeline import writer


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _pending_alias(row, topic, taxonomy) -> dict | None:
    """归一成功时给调用方的别名补写意图；只描述不落盘，由调用方在事务外处理。"""
    if taxonomy is None or not topic:
        return None
    return {"dim": row["dimension"], "alias": row["topic"], "canonical": topic}


def apply_review_decision(
    conn,
    *,
    user_source: str,
    user_id: str,
    entry_id: str,
    decision: str,
    entry_version: str,
    note: str | None = None,
    body: str | None = None,
    summary: str | None = None,
    actor: str = "reviewer",
    topic: str | None = None,
    target_id: str | None = None,
    taxonomy=None,
    vector: list[float] | None = None,
    vector_requested: bool = False,
    taboo_merge_threshold: int | None = None,
) -> dict:
    """执行 confirm / remove / fix；先到者生效，后到者版本失配返回 noop。

    topic: confirm 时把条目归一到该维度白名单内的 topic（taboo 碎片治理）。
      - 目标 topic 已有存活行 → 合并进目标行（证据迁移、源行删除），返回 merged_into；
      - 目标不存在 → re-key 到新 topic，返回 rekeyed_to；
      - 不在白名单 → {"noop": False, "invalid_topic": True}，不改任何数据。
    """
    row = conn.execute(
        "SELECT * FROM entries WHERE user_source=? AND user_id=? AND id=?"
        " AND updated_at=? AND variant<>'trace'"
        " AND status IN ('pending_review','orphan_topic','active','degraded')",
        (user_source, user_id, entry_id, entry_version)).fetchone()
    if row is None:
        return {"noop": True}

    now = utcnow()
    if decision == "dismiss":
        # 只消解审计待办，不改条目状态；仅观察区行可用，避免普通复核项被跳过。
        if row["status"] != "orphan_topic":
            return {"noop": True}
        conn.execute(
            "INSERT INTO review_history (entry_id, user_source, user_id, decision,"
            " actor, ts, note, entry_version) VALUES (?, ?, ?, 'audit_dismissed', ?, ?, ?, ?)",
            (entry_id, user_source, user_id, actor, now, note, entry_version))
        return {"noop": False, "updated": 1}
    if decision == "fix":
        # 修正只改内容，不改变状态、不清冲突、不做快照转正，也不自动确认保留。
        cur = conn.execute(
            "UPDATE entries SET body=COALESCE(?, body), summary=COALESCE(?, summary),"
            " updated_at=?"
            " WHERE user_source=? AND user_id=? AND id=? AND updated_at=?",
            (body, summary, now, user_source, user_id, entry_id, entry_version))
        if cur.rowcount == 0:
            return {"noop": True}
        writer.sync_entry_vector(
            conn, user_source=user_source, user_id=user_id, entry_id=row["id"],
            old_body=row["body"], new_body=body if body is not None else row["body"],
            vector=vector, vector_requested=vector_requested,
        )
        conn.execute(
            "INSERT INTO review_history (entry_id, user_source, user_id, decision,"
            " actor, ts, note, entry_version) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (entry_id, user_source, user_id, decision, actor, now, note, entry_version))
        return {"noop": False, "updated": 1}

    if decision == "remove":
        # 复核台 remove 不连带 conflict；保留 updated_at CAS 与原有准入条件。
        from pismor.serving.purge import purge_entry

        deleted = purge_entry(
            conn,
            user_source=user_source,
            user_id=user_id,
            entry_id=entry_id,
            cascade_conflicts=False,
            expected_version=entry_version,
            require_statuses=("pending_review", "orphan_topic", "active", "degraded"),
            forbid_variants=("trace",),
            taboo_merge_threshold=taboo_merge_threshold,
        )
        if not deleted:
            return {"noop": True}
        return {"noop": False, "updated": 1}
    else:
        if target_id and target_id != entry_id:
            target = conn.execute(
                "SELECT * FROM entries WHERE user_source=? AND user_id=? AND id=?"
                " AND variant<>'trace'"
                " AND status IN ('pending_review','orphan_topic','active','degraded')",
                (user_source, user_id, target_id)).fetchone()
            if target is None:
                return {"noop": True}
            if target["dimension"] != row["dimension"]:
                return {"noop": False, "invalid_target": True}
            merged = writer.merge_entries(
                conn, user_source, user_id,
                src_id=row["id"], dst_id=target["id"], now=now)
            if not merged["merged"]:
                return {"noop": True}
            conn.execute(
                "INSERT INTO review_history (entry_id, user_source, user_id, decision,"
                " actor, ts, note, entry_version) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (entry_id, user_source, user_id, "merge", actor, now,
                 note or f"merged_into_id:{target['id']}", entry_version))
            return {"noop": False, "updated": 1,
                    "merged_into": target["topic"], "merged_into_id": target["id"]}
        # 观察区行 confirm 只确认保留（转正走条目编辑）；orphan 候选 confirm →
        # 观察区（spec §8.2 启用链入口），其余 → active。
        if row["status"] == "orphan_topic" or row["variant"] == writer.VARIANT_ORPHAN:
            new_status = "orphan_topic"
        else:
            new_status = "active"
        try:
            check_transition("manual", row["status"], new_status)
        except IllegalTransition:
            return {"noop": True}
        # taboo 恒胜：与存活 taboo 互标的行不能靠 confirm 洗成普通 active
        taboo_partners = set(conflict_marks.decode_or_empty(row["conflict_with"]))
        if taboo_partners:
            placeholders = ",".join("?" * len(taboo_partners))
            hit = conn.execute(
                "SELECT 1 FROM entries WHERE user_source=? AND user_id=?"
                " AND dimension='taboo' AND status IN ('active','degraded')"
                f" AND id IN ({placeholders}) LIMIT 1",
                (user_source, user_id, *taboo_partners)).fetchone()
            if hit is not None:
                return {"noop": False, "invalid": "taboo_conflict"}
        # 人工归一：把自由 topic 收敛到白名单（taboo 禁止运行期扩充的唯一入口）
        if topic is not None and topic != row["topic"]:
            dim = taxonomy.dimensions.get(row["dimension"]) if taxonomy else None
            allowed = set(getattr(dim, "topics", None) or []) if dim else set()
            if topic not in allowed:
                return {"noop": False, "invalid_topic": True}
            existing = conn.execute(
                "SELECT id FROM entries WHERE user_source=? AND user_id=?"
                " AND dimension=? AND topic=? AND variant='normal' AND id<>?"
                " AND status IN ('active','degraded','pending_review')",
                (user_source, user_id, row["dimension"], topic, row["id"])).fetchone()
            if existing is not None:
                merged = writer.merge_entries(
                    conn, user_source, user_id,
                    src_id=row["id"], dst_id=existing["id"], now=now)
                if not merged["merged"]:
                    return {"noop": True}
                conn.execute(
                    "INSERT INTO review_history (entry_id, user_source, user_id, decision,"
                    " actor, ts, note, entry_version) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (entry_id, user_source, user_id, "merge", actor, now,
                     note or f"merged_into:{topic}", entry_version))
                result = {"noop": False, "updated": 1, "merged_into": topic}
                pending = _pending_alias(row, topic, taxonomy)
                if pending is not None:
                    result["_pending_alias"] = pending
                return result
            # 改键：id 稳定，同 topic 的全部 variant 级联到新 topic
            new_seq = row["variant_seq"]
            new_variant = row["variant"]
            if row["variant"] == writer.VARIANT_ORPHAN:
                dim_obj = taxonomy.dimensions.get(row["dimension"]) if taxonomy else None
                if dim_obj is not None and topic in (dim_obj.topics or []):
                    # 人工把观察区主题归一进词表：直接转正，不再留在观察区
                    new_status = "active"
                    new_variant = writer.VARIANT_NORMAL
                    new_seq = 0
            if row["variant"] not in (writer.VARIANT_NORMAL, writer.VARIANT_ORPHAN):
                # 目标键可能已有同形态同序号：主行按目标 MAX+1 重排
                new_seq = writer._next_variant_seq(
                    conn, user_source, user_id, row["dimension"], topic,
                    row["variant"])
            cur = conn.execute(
                "UPDATE entries SET status=?, variant=?, topic=?, variant_seq=?,"
                " topic_new=NULL,"
                " degraded_reason=NULL, conflict_with=NULL,"
                " review_reason=NULL, review_reason_code=NULL, updated_at=?"
                " WHERE user_source=? AND user_id=? AND id=? AND updated_at=?",
                (new_status, new_variant, topic, new_seq, now, user_source, user_id,
                 row["id"], entry_version))
            if cur.rowcount == 0:
                return {"noop": True}
            writer.rekey_topic(
                conn, user_source, user_id, row["dimension"], row["topic"],
                row["dimension"], topic, now, exclude_id=row["id"])
            partners = set(conflict_marks.decode_or_empty(row["conflict_with"]))
            writer.resolve_conflicts(conn, user_source, user_id, entry_id, now,
                                     revive=True, clear_pending=True,
                                     only_ids={row["id"], *partners},
                                     archive_orphans=True)
            conn.execute(
                "INSERT INTO review_history (entry_id, user_source, user_id, decision,"
                " actor, ts, note, entry_version) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (entry_id, user_source, user_id, "rekey", actor, now,
                 note or f"rekeyed_to:{topic}", entry_version))
            result = {"noop": False, "updated": 1, "rekeyed_to": topic}
            pending = _pending_alias(row, topic, taxonomy)
            if pending is not None:
                result["_pending_alias"] = pending
            return result
        multi_topic = False
        if taxonomy is not None:
            dim_obj = taxonomy.dimensions.get(row["dimension"])
            multi_topic = bool(
                dim_obj is not None and row["topic"] in (dim_obj.topics or [])
                and dim_obj.is_multi(row["topic"]))
        seq_override = None
        if row["variant"] == writer.VARIANT_NORMAL and row["status"] == "pending_review":
            # 同键 normal 全部纳入：multi 用来避开已占序号，单值要把它们一起收敛
            others = conn.execute(
                "SELECT * FROM entries WHERE user_source=? AND user_id=?"
                " AND dimension=? AND topic=? AND variant='normal' AND id<>?",
                (user_source, user_id, row["dimension"], row["topic"], row["id"])).fetchall()
            if multi_topic:
                # 多值主题：确认后与已有行并存；seq 冲突时顺延到下一个空位
                used = {old["variant_seq"] for old in others}
                seq_override = row["variant_seq"]
                if seq_override == 0 or seq_override in used:
                    seq_override = writer._next_normal_seq(
                        conn, user_source, user_id, row["dimension"], row["topic"])
            else:
                # 单值主题：确认新值即替换旧值，其余 normal（含待复核候选）转 trace 留痕
                for old in others:
                    writer.archive_as_trace(conn, old, now, path="manual")
                seq_override = 0
        snapshot = row["variant"] == "snapshot"
        if snapshot:
            # 待复核快照 confirm：规范槽已被新证据占用 → 快照归档（不复活旧猜测）
            occupied = conn.execute(
                "SELECT id FROM entries WHERE user_source=? AND user_id=?"
                " AND dimension=? AND topic=? AND variant='normal' AND id<>?",
                (user_source, user_id, row["dimension"], row["topic"],
                 row["id"])).fetchone()
            if occupied:
                trace_seq = conn.execute(
                    "SELECT COALESCE(MAX(variant_seq),0)+1 FROM entries"
                    " WHERE user_source=? AND user_id=? AND dimension=? AND topic=?"
                    " AND variant='trace'",
                    (user_source, user_id, row["dimension"], row["topic"])).fetchone()[0]
                try:
                    check_transition("manual", row["status"], "archived")
                except IllegalTransition:
                    return {"noop": True}
                cur = conn.execute(
                    "UPDATE entries SET variant='trace', variant_seq=?, status='archived',"
                    " archived_at=?, superseded_by=?, conflict_with=NULL,"
                    " degraded_reason='superseded', review_reason=NULL,"
                    " review_reason_code=NULL, updated_at=?"
                    " WHERE user_source=? AND user_id=? AND id=? AND updated_at=?",
                    (trace_seq, now, occupied["id"], now, user_source, user_id,
                     row["id"], entry_version))
                if cur.rowcount == 0:
                    return {"noop": True}
                conn.execute(
                    "INSERT INTO review_history (entry_id, user_source, user_id,"
                    " decision, actor, ts, note, entry_version)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (entry_id, user_source, user_id, decision, actor, now,
                     note or "superseded_by_evolution", entry_version))
                return {"noop": False, "updated": 1}
        sets = ["status=?", "degraded_reason=NULL", "conflict_with=NULL",
                "review_reason=NULL", "review_reason_code=NULL", "updated_at=?"]
        args = [new_status, now]
        if snapshot:
            # 同一条 UPDATE 同时改 variant/seq/status，满足表级约束触发器
            sets += ["variant='normal'", "variant_seq=0"]
        elif seq_override is not None:
            sets += ["variant_seq=?"]
            args.append(seq_override)
        cur = conn.execute(
            "UPDATE entries SET {} WHERE user_source=? AND user_id=? AND id=?"
            " AND updated_at=?".format(", ".join(sets)),
            (*args, user_source, user_id, row["id"], entry_version))
        if cur.rowcount == 0:  # 并发：先到者已改版本 → 本判定作废
            return {"noop": True}
        writer.sync_entry_vector(
            conn, user_source=user_source, user_id=user_id, entry_id=row["id"],
            old_body=row["body"],
            new_body=row["body"],
            vector=vector, vector_requested=vector_requested,
        )
        partners = set(conflict_marks.decode_or_empty(row["conflict_with"]))
        writer.resolve_conflicts(conn, user_source, user_id,
                                 entry_id, now,
                                 revive=True, clear_pending=True,
                                 only_ids={row["id"], *partners},
                                 archive_orphans=True)
    conn.execute(
        "INSERT INTO review_history (entry_id, user_source, user_id, decision,"
        " actor, ts, note, entry_version) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (entry_id, user_source, user_id, decision, actor, now,
         note, entry_version))
    return {"noop": False, "updated": 1}
