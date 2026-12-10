"""事务写入器：Action 列表 → entries + sources + embeddings 单事务落库（spec §6/§11/§12/§20）。

形状裁决（计划裁决 5/6 + 上游裁决 a/b/c）：
- 唯一键 (user_source,user_id,dimension,topic,variant,variant_seq)；normal 每键至多
  1 条 active 规范行，pending_review 候选按 seq 递增排队，
  conflict/trace/snapshot 按 variant_seq 递增共存：
  UPDATE = 原 normal 行覆盖写入新值（status 恢复 active），旧值复制为 trace 变体
  （superseded_by 指向原 id，sources 迁到 trace），审计与装配按 variant/status 过滤。
- CONFLICT 同 key 双存：新建 conflict 变体行并双向 conflict_with；
  对方是 taboo 时 taboo 恒胜（spec §11）：taboo 行只补 conflict_with（§13 装配
  "taboo 出全句、对方曾观察"依赖双向标记），不降置信不降状态；preference 侧直接 degraded。
- 行键为稳定 id（keys.new_id）：entries.id = sources.entry_id；topic/variant 仅业务字段；
  旧裸 id 由 init_schema 迁移，跨行关联标记同形。
- pending_review 不阻塞演进：同 key 新证据先把待复核行转为 snapshot 变体（仍在复核队列），
  再写入规范 active 行（spec §10/§14，I-2）。
- 引用完整性由本写入器事务保证：entries 与 sources 同事务写入。
- 向量在写事务外批量预先计算（网络 IO 不持有 WAL 写锁），库内向量按 L2 归一化后写入
  （装配侧余弦→L2 距离换算依赖该前提）；embed 抛 EmbedUnavailable/KeyError/
  JSONDecodeError（网关 200+异常体）、sqlite 写入错误（维度配置错等）或 embeddings
  表未启用 → 该条目跳过向量行，条目行照写，不抛出（spec §20）。
- 已落库动作口径：apply_actions 只返回真正写入的动作（无 quote/目标缺失等
  被跳过的候选不出现），供上层判断"澄清是否已被写入覆盖"。
"""
import json
import logging
import math
import sqlite3

from pismor.core import conflict_marks, review_reason as rr
from pismor.core.lifecycle import IllegalTransition, check_transition
from pismor.llm.embedder import EmbedUnavailable, l2_normalize
from pismor.pipeline import conflict
from pismor.core.keys import (
    VARIANT_CONFLICT, VARIANT_NORMAL, VARIANT_ORPHAN, VARIANT_SNAPSHOT, VARIANT_TRACE,
    new_id,
)

logger = logging.getLogger("mem.writer")

# 合法迁移边见 core/lifecycle.py（spec §6 状态机图）；
# INSERT 任意初始态、NOOP 同态强化不走迁移校验。

_ENTRY_COLS = ("user_source,user_id,dimension,topic,id,variant,variant_seq,"
               "confidence,status,body,summary,created_at,updated_at,last_reinforced_at,"
               "degraded_reason,superseded_by,topic_new,conflict_with,reinforcements,"
               "archived_at,last_seen_at,review_reason,review_reason_code")

# 会写入向量行的 op（与 _add/_update/_conflict 的 append 点一一对应）
_VECTOR_OPS = ("ADD", "UPDATE", "CONFLICT", "ORPHAN")

# degraded → active 的复活门槛默认值（spec §6：新强化证据 conf ≥ 0.85）。
# 只约束管线自动写入；管线按 settings.gate.auto_min 传入（与显式直通门槛联动），
# 人工复核 confirm / 澄清 revive 是裁决路径，不受此限。
REVIVE_MIN_CONFIDENCE = 0.85

# 嵌入降级口径（spec §20）：单条失败只丢该条向量
_EMBED_ERRORS = (EmbedUnavailable, KeyError, json.JSONDecodeError, IndexError, TypeError)


def _check_transition(old_status, new_status):
    check_transition("auto", old_status, new_status)


def apply_actions(conn, user_source, user_id, actions, embedder, origin_type, origin_ref, now,
                  *, revive_min_confidence: float = REVIVE_MIN_CONFIDENCE, llm=None,
                  preflight: bool = True):
    """单事务应用 Action 列表。

    返回真正落库的 action 列表。嵌入在事务开始前完成（批量一次，失败逐条重试）。
    revive_min_confidence 为 degraded → active 的复活门槛（管线传 gate.auto_min）。
    llm 用于同批 ADD 的语义互斥预判；None 时按退化规则（同 topic 恒胜、近似视为冲突）。
    preflight=False 供调用方已完成冲突判定时跳过重复 LLM 调用（admin 手工录入）。
    """
    # taboo 优先：同批双新增时 taboo 行先落库，preference 预判命中后可直接关联
    ordered = sorted(actions, key=lambda a: a.get("candidate", {}).get("dimension") != "taboo")
    precomputed = _precompute_vectors(conn, embedder, ordered)
    # 事务外做 LLM 预判：写事务内不发起网络 IO
    preflight_map = (
        conflict.preflight_actions(conn, user_source, user_id, ordered, llm)
        if preflight else {}
    )
    vectors: list[tuple[str, str]] = []  # (四元组合成键, 嵌入文本)
    applied = []
    with conn:
        for index, action in enumerate(ordered):
            c = action.get("candidate") or {}
            if "confidence" in c:
                _conf = float(c.get("confidence") or 0)
                # F6: 防御层——NaN 使复活门槛 `conf < min` 恒 False，超界值污染装配排序
                c["confidence"] = min(1.0, max(0.0, _conf)) if math.isfinite(_conf) else 0.0
            if _apply_one(conn, user_source, user_id, action, origin_type, origin_ref, now,
                          vectors, revive_min_confidence,
                          mutex_target=preflight_map.get(index)):
                applied.append(action)
        _write_vectors(conn, user_source, user_id, vectors, precomputed)
    return applied


def embed_texts(conn, embedder, texts):
    """事务外批量嵌入：{正文: 向量}；批量一次，条数不符或失败时逐条重试保留单条隔离。

    供 apply_actions（ADD/UPDATE/CONFLICT/ORPHAN）与 runner._write_pending 共用：
    任何会落 entries 的候选都先在此拿到向量，写事务内不再发起网络 IO。
    """
    if embedder is None or not _has_embeddings_table(conn):
        return {}
    unique = []
    for text in texts:
        if text and text not in unique:
            unique.append(text)
    if not unique:
        return {}
    try:
        vecs = embedder.embed(unique)
        if len(vecs) == len(unique):
            return dict(zip(unique, vecs))
    except _EMBED_ERRORS:
        pass
    precomputed = {}
    for text in unique:
        try:
            precomputed[text] = embedder.embed([text])[0]
        except _EMBED_ERRORS:
            continue
    return precomputed


def _precompute_vectors(conn, embedder, actions):
    """事务外算向量：{正文: 向量}，口径同 embed_texts。"""
    texts = []
    for action in actions:
        c = action.get("candidate") or {}
        if action.get("op") not in _VECTOR_OPS or not c.get("quote"):
            continue
        if c.get("body"):
            texts.append(c["body"])
    return embed_texts(conn, embedder, texts)


def _apply_one(conn, us, uid, action, origin_type, origin_ref, now, vectors,
               revive_min_confidence=REVIVE_MIN_CONFIDENCE, *, mutex_target=None) -> bool:
    op, c = action["op"], action["candidate"]
    if op == "ADD":
        if mutex_target is not None:
            target = _resolve_mutex_target(conn, us, uid, mutex_target)
            if target is not None:
                return _conflict(conn, us, uid, c, target, now, origin_type, origin_ref, vectors)
        return _add(conn, us, uid, c, now, origin_type, origin_ref, vectors)
    if op == "UPDATE":
        return _update(conn, us, uid, c, action.get("target"), now, origin_type, origin_ref,
                       vectors, revive_min_confidence, target_id=action.get("target_id"))
    if op == "CONFLICT":
        # 跨维度互斥用 tuple 定位（目标可能不在同键），不改 id 路径
        return _conflict(conn, us, uid, c, action["target"], now, origin_type, origin_ref, vectors)
    if op == "NOOP":
        return _noop(conn, us, uid, action.get("target"), now,
                     target_id=action.get("target_id"))
    if op == "ORPHAN":
        return _orphan(conn, us, uid, c, now, origin_type, origin_ref, vectors)
    raise ValueError(f"unknown op: {op}")


def _fetch_row(conn, us, uid, key, *, variant=VARIANT_NORMAL):
    """按 (dimension,topic) 取指定形态行；默认规范行。"""
    d, t = key
    return conn.execute(
        "SELECT * FROM entries WHERE user_source=? AND user_id=? AND dimension=? AND topic=?"
        " AND variant=? ORDER BY variant_seq",
        (us, uid, d, t, variant)).fetchone()


def _fetch_by_id(conn, us, uid, entry_id):
    """按 entries.id 取行；查询限定同一用户，跨用户 id 不会命中。"""
    row = conn.execute(
        "SELECT * FROM entries WHERE user_source=? AND user_id=? AND id=?",
        (us, uid, entry_id)).fetchone()
    if row is not None:
        assert row["user_source"] == us and row["user_id"] == uid
    return row


def _find_taboo(conn, us, uid, c):
    """同 (user, topic) 的存活 taboo 规范行；taboo 候选自身不构成互斥。"""
    if c["dimension"] == "taboo":
        return None
    return conn.execute(
        "SELECT * FROM entries WHERE user_source=? AND user_id=?"
        " AND dimension='taboo' AND topic=? AND variant=? AND status IN ('active','degraded')",
        (us, uid, c["topic"], VARIANT_NORMAL)).fetchone()


def _resolve_mutex_target(conn, us, uid, target):
    """把互斥目标解析为 (dimension, topic)：同批候选按刚落库的规范行查 id。"""
    if not target.in_batch:
        return (target.dimension, target.topic)
    row = conn.execute(
        "SELECT dimension, topic FROM entries WHERE user_source=? AND user_id=?"
        " AND dimension=? AND topic=? AND variant=? AND status IN ('active','degraded')",
        (us, uid, target.dimension, target.topic, VARIANT_NORMAL)).fetchone()
    return (row["dimension"], row["topic"]) if row is not None else None


def _add(conn, us, uid, c, now, origin_type, origin_ref, vectors) -> bool:
    if not c.get("quote"):
        return False  # 硬约束（spec §5）：无 quote 的条目拒绝入库
    # 冲突预判已在 apply_actions 事务外完成；ADD 就是纯 ADD，不再按同 topic 自动降级。
    entry_id = _insert_entry(conn, us, uid, c, status="active", now=now,
                             origin_type=origin_type, origin_ref=origin_ref,
                             confidence=c["confidence"], degraded_reason=None,
                             conflict_with=None,
                             variant=VARIANT_NORMAL,
                             variant_seq=_next_normal_seq(conn, us, uid,
                                                          c["dimension"], c["topic"]))
    if entry_id:
        vectors.append((entry_id, c["body"]))
    return bool(entry_id)


def _update(conn, us, uid, c, target, now, origin_type, origin_ref, vectors,
            revive_min_confidence=REVIVE_MIN_CONFIDENCE, *, target_id=None) -> bool:
    if not c.get("quote"):
        return False
    if target_id is not None:
        old = _fetch_by_id(conn, us, uid, target_id)
        if old is None:
            raise IllegalTransition(f"UPDATE target id not found: {target_id}")
        d, t = old["dimension"], old["topic"]
    else:
        if target is None:
            raise IllegalTransition("UPDATE requires target")
        d, t = target
        old = _fetch_row(conn, us, uid, target)
        if old is None:
            raise IllegalTransition(f"UPDATE target not found: {target}")
    if old["variant"] != VARIANT_NORMAL:
        raise IllegalTransition(f"UPDATE target not normal: {old['id']}")
    if old["status"] == "pending_review":
        # 待复核行不阻塞演进：转为 snapshot 变体继续留在队列，规范键写入新 active 行
        _release_pending(conn, us, uid, old, now)
        entry_id = _insert_entry(conn, us, uid, c, status="active", now=now,
                                 origin_type=origin_type, origin_ref=origin_ref)
        if entry_id:
            vectors.append((entry_id, c["body"]))
        return bool(entry_id)
    _check_transition(old["status"], "archived")  # 旧行归档轨迹；archived 再 UPDATE 拒绝
    new_confidence = float(c.get("confidence") or 0.0)
    if old["status"] == "degraded":
        conf = new_confidence
        if conf < revive_min_confidence:
            # 低置信证据不足以复活：只计强化，不覆盖正文、不产生轨迹行（spec §6）
            logger.warning("revive rejected: %s/%s conf=%.2f < %.2f",
                           d, t, conf, revive_min_confidence)
            conn.execute(
                "INSERT INTO review_history (entry_id,user_source,user_id,decision,actor,"
                "ts,note,entry_version) VALUES (?,?,?,'revive_rejected','pipeline',?,?,?)",
                (old["id"], us, uid, now,
                 f"confidence={conf:.2f} < {revive_min_confidence}", old["updated_at"]))
            return _noop(conn, us, uid, target, now)
        _check_transition("degraded", "active")  # 新证据演进恢复 active（spec §6）
        # F7: 复活恢复置信——降级无历史快照可考，取 max(降级残值, 新证据)，
        # 避免 0.8ⁿ 循环衰减使复活条目永远排不进装配预算
        new_confidence = max(float(old["confidence"] or 0.0), new_confidence)
    trace_seq = _superseded_identity(conn, us, uid, d, t, now)
    trace_id = new_id()
    # 轨迹行：旧行完整内容原样存档，variant='trace' + seq 与规范行共存；
    # sources 仍指向规范行 id，轨迹行只做历史快照。
    conn.execute(
        f"INSERT INTO entries ({_ENTRY_COLS}) "
        "SELECT user_source,user_id,dimension,topic,?,?,?,confidence,'archived',body,summary,"
        "created_at,?,last_reinforced_at,'superseded',?,topic_new,conflict_with,reinforcements,?,"
        "last_seen_at,NULL,NULL "
        "FROM entries WHERE user_source=? AND user_id=? AND id=? AND variant=?",
        (trace_id, VARIANT_TRACE, trace_seq, now, old["id"], now,
         us, uid, old["id"], VARIANT_NORMAL))
    # 轨迹行 body 与旧版本一致：复制旧向量（本地嵌入免费也不该重算，且避免
    # 归档行无向量导致取消归档后只能走 BM25）。旧行向量稍后由 _write_vectors 覆盖。
    if _has_embeddings_table(conn):
        conn.execute(
            "INSERT INTO embeddings (entry_id, user_source, user_id, embedding)"
            " SELECT ?, user_source, user_id, embedding FROM embeddings WHERE entry_id=?",
            (trace_id, old["id"]))
    # 旧行证据链转移给轨迹行（spec §12：archived 条目保留全部字段与证据链）。
    conn.execute(
        "UPDATE sources SET entry_id=? WHERE user_source=? AND user_id=? AND entry_id=?",
        (trace_id, us, uid, old["id"]))
    # 规范行原地覆盖新值；id/topic/variant 不变，引用无需迁移
    conn.execute(
        "UPDATE entries SET body=?,summary=?,confidence=?,status='active',degraded_reason=NULL,"
        "superseded_by=NULL,topic_new=NULL,conflict_with=NULL,"
        "review_reason=NULL,review_reason_code=NULL,updated_at=?,last_reinforced_at=? "
        "WHERE user_source=? AND user_id=? AND id=? AND variant=?",
        (c["body"], c["summary"], new_confidence, now, now, us, uid, old["id"],
         VARIANT_NORMAL))
    if old["conflict_with"]:
        # M-1：普通演进只清标记，不复活矛盾对方；仅澄清（kind=clarification）可复活。
        # 澄清路径的 pending 删除延后到管线写入成功后（I-17）。
        is_clarification = c.get("kind") == "clarification"
        partners = set(conflict_marks.decode_or_empty(old["conflict_with"]))
        resolve_conflicts(conn, us, uid, old["id"], now,
                          revive=is_clarification, clear_pending=not is_clarification,
                          only_ids={old["id"], *partners},
                          archive_orphans=is_clarification)
    conn.execute(
        "INSERT INTO sources (entry_id,user_source,user_id,origin_type,origin_ref,quote,kind)"
        " VALUES (?,?,?,?,?,?,?)",
        (old["id"], us, uid, origin_type, origin_ref, c["quote"],
         c.get("kind") or "explicit"))
    vectors.append((old["id"], c["body"]))
    return True


def _release_pending(conn, us, uid, old, now):
    """把 pending_review 行改成 snapshot 变体（仍在复核队列），腾出 normal 槽位。

    id 不变，sources/conflict_with 无需迁移；规范槽位由后续新行占用。
    """
    seq = _next_variant_seq(conn, us, uid, old["dimension"], old["topic"],
                            VARIANT_SNAPSHOT)
    code, text = rr.build(rr.SUPERSEDED)
    conn.execute(
        "UPDATE entries SET variant=?, variant_seq=?, updated_at=?,"
        " review_reason=?, review_reason_code=?"
        " WHERE id=? AND status='pending_review'",
        (VARIANT_SNAPSHOT, seq, now, text, code, old["id"]))


def _rekey_conflict_marks(conn, us, uid, old_id, new_id):
    rows = conn.execute(
        "SELECT id, conflict_with FROM entries"
        " WHERE user_source=? AND user_id=? AND conflict_with IS NOT NULL",
        (us, uid)).fetchall()
    for row in rows:
        raw = row["conflict_with"]
        if not conflict_marks.contains(raw, old_id):
            continue
        conn.execute(
            "UPDATE entries SET conflict_with=? WHERE id=?",
            (conflict_marks.rekey(raw, old_id, new_id), row["id"]))


def resolve_conflicts(conn, us, uid, entry_id, now, *, revive=False, clear_pending=True,
                      only_ids=None, archive_orphans=False):
    """矛盾收尾（spec §11 闭环）：按 id 精确清除对方行的 conflict_with 标记。

    - 仅存活行（active/degraded）参与，archived 轨迹行原样保留（M-2）；
    - 标记在 Python 侧精确解析（JSON 数组逐项比较），不做 LIKE 子串匹配（M-3）；
    - only_ids 限定本次裁决的 pair：pair 外的行即使标记含 entry_id 也不处理，
      避免“裁决 A/B 顺手复活 C 的对手”；
    - revive=True（澄清/人工判定）才把 conflict_lost 的 conflict 变体恢复 active，
      并刷新 last_reinforced_at（复活等于重新确认）；普通演进只把冲突原因改为
      stale，不复活对手（M-1）；
    - archive_orphans=True 时，清空标记后已无对手的 conflict 变体归档，不再永久
      停在 degraded。
    须在调用方事务内执行。
    """
    rows = conn.execute(
        "SELECT id, variant, status, degraded_reason, conflict_with"
        " FROM entries WHERE user_source=? AND user_id=?"
        " AND status IN ('active','degraded') AND conflict_with IS NOT NULL",
        (us, uid)).fetchall()
    for o in rows:
        if only_ids is not None and o["id"] not in only_ids:
            continue
        raw = o["conflict_with"]
        if not conflict_marks.contains(raw, entry_id):
            continue
        new_conflict = conflict_marks.remove(raw, [entry_id])
        is_conflict = o["variant"] == VARIANT_CONFLICT
        is_lost = o["status"] == "degraded" and o["degraded_reason"] == "conflict_lost"
        if archive_orphans and is_conflict and is_lost and new_conflict is None:
            conn.execute(
                "UPDATE entries SET conflict_with=NULL, status='archived',"
                " archived_at=?, updated_at=?, review_reason=NULL,"
                " review_reason_code=NULL WHERE id=?",
                (now, now, o["id"]))
        elif revive and is_conflict and is_lost:
            conn.execute(
                "UPDATE entries SET conflict_with=?, status='active', degraded_reason=NULL,"
                " last_reinforced_at=?, updated_at=?,"
                " review_reason=CASE WHEN ? IS NULL THEN NULL ELSE review_reason END,"
                " review_reason_code=CASE WHEN ? IS NULL THEN NULL ELSE review_reason_code END"
                " WHERE id=?",
                (new_conflict, now, now, new_conflict, new_conflict, o["id"]))
        elif not revive and is_conflict and is_lost:
            conn.execute(
                "UPDATE entries SET conflict_with=?, degraded_reason='stale',"
                " review_reason=CASE WHEN ? IS NULL THEN NULL ELSE review_reason END,"
                " review_reason_code=CASE WHEN ? IS NULL THEN NULL ELSE review_reason_code END"
                " WHERE id=?",
                (new_conflict, new_conflict, new_conflict, o["id"]))
        else:
            conn.execute(
                "UPDATE entries SET conflict_with=?,"
                " review_reason=CASE WHEN ? IS NULL THEN NULL ELSE review_reason END,"
                " review_reason_code=CASE WHEN ? IS NULL THEN NULL ELSE review_reason_code END"
                " WHERE id=?",
                (new_conflict, new_conflict, new_conflict, o["id"]))
    if clear_pending:
        _clear_pending_for(conn, us, uid, entry_id)


def _clear_pending_for(conn, us, uid, entry_id):
    for row in conn.execute(
            "SELECT conflicting_ids FROM pending_clarifications"
            " WHERE user_source=? AND user_id=?", (us, uid)).fetchall():
        if entry_id in conflict_marks.decode_or_empty(row["conflicting_ids"]):
            conn.execute(
                "DELETE FROM pending_clarifications"
                " WHERE user_source=? AND user_id=? AND conflicting_ids=?",
                (us, uid, row["conflicting_ids"]))


def _next_variant_seq(conn, us, uid, d, t, variant):
    """同 (用户,维度,主题,形态) 的下一个序号；MAX+1 避免删行后复用。"""
    row = conn.execute(
        "SELECT COALESCE(MAX(variant_seq), 0) + 1 FROM entries"
        " WHERE user_source=? AND user_id=? AND dimension=? AND topic=? AND variant=?",
        (us, uid, d, t, variant)).fetchone()
    return int(row[0])


def _next_normal_seq(conn, us, uid, dimension, topic):
    """同键 normal 的下一个序号；空集返回 0，首条 normal 仍占 seq 0。

    normal 多行靠唯一键 (user,user_id,dimension,topic,variant,variant_seq) 防重：
    MAX+1 与「同键已有 active 规范行」共存，供 pending_review 候选排队。
    """
    row = conn.execute(
        "SELECT COALESCE(MAX(variant_seq), -1) + 1 FROM entries"
        " WHERE user_source=? AND user_id=? AND dimension=? AND topic=? AND variant=?",
        (us, uid, dimension, topic, VARIANT_NORMAL)).fetchone()
    return int(row[0])


def _superseded_identity(conn, us, uid, d, t, now):
    """轨迹行序号：同 (dim,topic,trace) 取 MAX+1；时间由 archived_at 表达。"""
    return _next_variant_seq(conn, us, uid, d, t, VARIANT_TRACE)


def archive_as_trace(conn, row, now, *, path="auto"):
    """整行原地转 trace 归档：让出 normal 唯一槽位，id/sources/引用一律保持不变。

    与 _update 的“复制到新 trace 行”不同：这里原行不再承载规范值，所以直接改
    variant 即可——同键后续 ADD 能重新占用 normal，证据链与 conflict_with 引用
    也不会悬空。轨迹行只表达“被替代”，归档前的降级原因另记 review_history。
    """
    check_transition(path, row["status"], "archived")
    if row["degraded_reason"] and row["degraded_reason"] != "superseded":
        conn.execute(
            "INSERT INTO review_history (entry_id,user_source,user_id,decision,actor,"
            "ts,note,entry_version) VALUES (?,?,?,'archived','audit',?,?,?)",
            (row["id"], row["user_source"], row["user_id"], now,
             f"reason={row['degraded_reason']}", row["updated_at"]))
    d, t = row["dimension"], row["topic"]
    seq = _next_variant_seq(conn, row["user_source"], row["user_id"], d, t, VARIANT_TRACE)
    conn.execute(
        "UPDATE entries SET variant=?, variant_seq=?, status='archived', archived_at=?,"
        " degraded_reason='superseded', superseded_by=NULL,"
        " review_reason=NULL, review_reason_code=NULL WHERE id=?",
        (VARIANT_TRACE, seq, now, row["id"]))
    # 清掉其他行对本行的 conflict_with 引用：否则标记悬空，settled 召回永远不命中，
    # normal 对手行又不在复核队列，用户完全看不到。与 purge 的清理口径一致。
    resolve_conflicts(conn, row["user_source"], row["user_id"], row["id"], now,
                      revive=False, clear_pending=True, archive_orphans=True)


def _conflict(conn, us, uid, c, target, now, origin_type, origin_ref, vectors) -> bool:
    if not c.get("quote"):
        return False
    if target is None:
        raise IllegalTransition("CONFLICT requires target")
    old = _fetch_row(conn, us, uid, target)
    if old is None:
        raise IllegalTransition(f"CONFLICT target not found: {target}")
    taboo = _find_taboo(conn, us, uid, c)
    # 同 key 主键唯一 → 矛盾双存行以 conflict 变体落库（复核/澄清任务按 conflict_with 关联）
    conflict_ids = [old["id"]]
    if taboo:
        conflict_ids.append(taboo["id"])
    is_taboo_side = c["dimension"] == "taboo"
    if is_taboo_side or taboo:
        # taboo 恒胜：taboo 侧新行不降；与 taboo 互斥的 preference 新行直接 degraded
        status, reason, confidence = ("active", None, c["confidence"]) if is_taboo_side \
            else ("degraded", "conflict_lost", c["confidence"] * 0.8)
    else:
        # 普通矛盾双存：双方 degraded(conflict_lost)、各降置信（对称性裁决）
        status, reason, confidence = "degraded", "conflict_lost", c["confidence"] * 0.8
    reason_code, reason_text = rr.build(rr.CONFLICT, topic=old["topic"])
    old_reason_code, old_reason_text = rr.build(rr.CONFLICT, topic=c["topic"])
    conflict_seq = _next_variant_seq(conn, us, uid, c["dimension"], c["topic"],
                                     VARIANT_CONFLICT)
    entry_id = _insert_entry(conn, us, uid, c,
                             status=status, now=now, origin_type=origin_type,
                             origin_ref=origin_ref, confidence=confidence,
                             degraded_reason=reason, conflict_with=conflict_ids,
                             variant=VARIANT_CONFLICT, variant_seq=conflict_seq,
                             review_reason=reason_text,
                             review_reason_code=reason_code)
    if entry_id:
        vectors.append((entry_id, c["body"]))
    new_mark = entry_id
    if old["dimension"] == "taboo":
        # 旧行是 taboo：只互标 conflict_with，不降置信不降状态
        conn.execute(
            "UPDATE entries SET conflict_with=?,updated_at=?,"
            "review_reason=?,review_reason_code=? WHERE id=?",
            (conflict_marks.merge(old["conflict_with"], new_mark),
             now, old_reason_text, old_reason_code, old["id"]))
    else:
        if old["status"] != "degraded":
            _check_transition(old["status"], "degraded")  # active→degraded；已 degraded 重复落败仅刷字段
        conn.execute(
            "UPDATE entries SET conflict_with=?,confidence=confidence*0.8,status='degraded',"
            "degraded_reason='conflict_lost',updated_at=?,last_reinforced_at=?,"
            "review_reason=?,review_reason_code=? WHERE id=?",
            (conflict_marks.merge(old["conflict_with"], new_mark),
             now, now, old_reason_text, old_reason_code, old["id"]))
    if taboo:
        _append_conflict_mark(conn, taboo, new_mark)
    return bool(entry_id)


def _noop(conn, us, uid, target, now, *, target_id=None) -> bool:
    if target_id is not None:
        old = _fetch_by_id(conn, us, uid, target_id)
        where = target_id
    else:
        old = _fetch_row(conn, us, uid, target) if target is not None else None
        where = target
    if old is None:
        # 目标可能在同批前序操作中消失；跳过而非抛异常，避免整批回滚重放
        logger.warning("noop skipped: target not found (%s)", where)
        return False
    if old["status"] not in ("active", "degraded"):
        # 归档/待复核行不参与强化：静默 +1 是“假成功”（永不装配），跳过并留痕
        logger.warning("noop skipped on %s: %s", old["status"], target)
        return False
    conn.execute(
        "UPDATE entries SET reinforcements=reinforcements+1, last_reinforced_at=?"
        " WHERE id=?",
        (now, old["id"]))
    return True


def _orphan(conn, us, uid, c, now, origin_type, origin_ref, vectors) -> bool:
    # 观察区键 = (dimension, topic)：同用户同维度同裸主题复用一行做 reinforce；
    # 维度保证在词表内，主题为词表外英文 slug。
    dimension = str(c.get("dimension") or "").strip()
    topic = str(c.get("topic") or c.get("topic_new") or "").strip()
    if not dimension or not topic:
        logger.warning("drop orphan candidate without dimension/topic: %s", c.get("body"))
        return False
    key = (dimension, topic)
    old = _fetch_row(conn, us, uid, key, variant=VARIANT_ORPHAN)
    if old is not None:
        # 同主题 orphan 复现：计数 +1、刷新最近命中（30 天窗口依据）。
        # 同键 pending_review（复核档）只累加，不改状态；其他状态处保守处理，避免撞唯一键。
        conn.execute(
            "UPDATE entries SET reinforcements=reinforcements+1,"
            " last_reinforced_at=?, last_seen_at=? WHERE id=?",
            (now, now, old["id"]))
        return True
    entry_id = _insert_entry(conn, us, uid, c,
                             status="orphan_topic", now=now,
                             origin_type=origin_type, origin_ref=origin_ref,
                             variant=VARIANT_ORPHAN, variant_seq=0,
                             last_seen_at=now)
    if entry_id:
        # 观察区转正（日批/人工）后要能被向量召回；先写向量，转正时无需重嵌
        vectors.append((entry_id, c["body"]))
    return bool(entry_id)


def _insert_entry(conn, us, uid, c, *, status, now, origin_type, origin_ref,
                  confidence=None, degraded_reason=None, conflict_with=None,
                  variant=VARIANT_NORMAL, variant_seq=0, archived_at=None,
                  last_seen_at=None, review_reason=None, review_reason_code=None):
    quote = c.get("quote")
    if not quote:
        return None  # 硬约束（spec §5）：无 quote 的条目拒绝入库
    if confidence is None:
        confidence = c["confidence"]
    entry_id = new_id()
    conn.execute(
        f"INSERT INTO entries ({_ENTRY_COLS})"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (us, uid, c["dimension"], c["topic"], entry_id, variant, variant_seq,
         confidence, status, c["body"], c["summary"] or "", now, now, now,
         degraded_reason, None, c.get("topic_new"),
         conflict_marks.encode(conflict_with), 0, archived_at, last_seen_at,
         review_reason, review_reason_code))
    conn.execute(
        "INSERT INTO sources (entry_id,user_source,user_id,origin_type,origin_ref,quote,kind)"
        " VALUES (?,?,?,?,?,?,?)",
        (entry_id, us, uid, origin_type, origin_ref, quote,
         c.get("kind") or "explicit"))
    return entry_id


def _append_conflict_mark(conn, taboo_row, other_mark):
    """taboo 恒胜：taboo 行只补 conflict_with，不降置信不降状态。"""
    conn.execute(
        "UPDATE entries SET conflict_with=? WHERE id=?",
        (conflict_marks.merge(taboo_row["conflict_with"], other_mark),
         taboo_row["id"]))


def _has_embeddings_table(conn):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='embeddings'").fetchone() is not None


def compute_vector(embedder, text: str) -> list[float] | None:
    """编辑路径的向量预计算：网络 IO 在写事务外完成，失败返回 None 由调用方降级。"""
    if embedder is None or not (text or "").strip():
        return None
    try:
        return l2_normalize(embedder.embed([text])[0])
    except _EMBED_ERRORS:
        logger.warning("vector recompute failed; edited entry will drop its vector")
        return None


def sync_entry_vector(conn, *, user_source: str, user_id: str, entry_id: str,
                      old_body: str, new_body: str, vector: list[float] | None = None,
                      vector_requested: bool = False) -> str:
    """编辑后的向量对齐：id 稳定，改键不搬向量；正文变化重嵌或删除。

    vector 由 compute_vector 在事务外预先算好；vector_requested 表示本次编辑
    本应重嵌（嵌入服务已启用），vector 为 None 即嵌入失败，按删除降级。
    返回 kept/absent/replaced/dropped/disabled，供调用方拼装提示。
    """
    if not _has_embeddings_table(conn):
        return "disabled"
    body_changed = (new_body or "").strip() != (old_body or "").strip()
    had_old = conn.execute(
        "SELECT 1 FROM embeddings WHERE entry_id=?", (entry_id,)).fetchone() is not None
    if not body_changed:
        return "kept" if had_old else "absent"
    # 正文变化：旧向量可能已不代表条目内容，先删再决定能否重建，
    # 嵌入失败或无嵌入服务时宁可不召回也不返回脏语义。
    conn.execute("DELETE FROM embeddings WHERE entry_id=?", (entry_id,))
    if not vector_requested or vector is None:
        return "dropped" if had_old else "absent"
    try:
        conn.execute(
            "INSERT INTO embeddings (entry_id,user_source,user_id,embedding) VALUES (?,?,?,?)",
            (entry_id, user_source, user_id, json.dumps(l2_normalize(vector))))
    except sqlite3.Error:  # 维度配置错等：条目行保留，仅跳过向量（spec §20）
        logger.exception("vector write failed for edited entry %s", entry_id)
        return "dropped"
    return "replaced"


def _move_pending_clarifications(conn, us, uid, src_id, dst_id):
    """合并时把澄清对里的 src 换成 dst；只剩一个 id 的对已无询问意义，整条删除。"""
    src, dst = str(src_id), str(dst_id)
    rows = conn.execute(
        "SELECT conflicting_ids, question, issued_at, ttl_days FROM pending_clarifications"
        " WHERE user_source=? AND user_id=?",
        (us, uid)).fetchall()
    for r in rows:
        ids = conflict_marks.decode(r["conflicting_ids"])
        if ids is None:  # 坏 JSON 无法安全改写，保留原样，交给审计处理
            continue
        if src not in ids:
            continue
        new_ids = list(dict.fromkeys(dst if i == src else i for i in ids))
        conn.execute(
            "DELETE FROM pending_clarifications"
            " WHERE user_source=? AND user_id=? AND conflicting_ids=?",
            (us, uid, r["conflicting_ids"]))
        if len(new_ids) > 1:
            conn.execute(
                "INSERT INTO pending_clarifications"
                " (user_source,user_id,conflicting_ids,question,issued_at,ttl_days)"
                " VALUES (?,?,?,?,?,?)",
                (us, uid, conflict_marks.encode(new_ids), r["question"], r["issued_at"],
                 r["ttl_days"]))


def merge_entries(conn, us, uid, *, src_id, dst_id, now) -> dict:
    """把 src 行并入 dst 行（人工确认的 topic 归一/去重）。

    正文与摘要保留 dst（规范条目优先），置信取二者最大、强化次数累加；
    src 的证据链（sources）迁移到 dst，conflict_with 中的 src 标记重定向，
    pending 澄清对里的 src 引用改指 dst（只剩单元素则整条删除），
    最后删除 src 行与其向量。dst 若在待复核队列，合并即视为人工确认并置 active。
    调用方负责事务；返回 {"merged": bool}。
    """
    src = conn.execute(
        "SELECT dimension, topic, confidence, reinforcements FROM entries"
        " WHERE user_source=? AND user_id=? AND id=?",
        (us, uid, src_id)).fetchone()
    dst = conn.execute(
        "SELECT dimension, topic, status, variant, updated_at FROM entries"
        " WHERE user_source=? AND user_id=? AND id=?",
        (us, uid, dst_id)).fetchone()
    if src is None or dst is None:
        return {"merged": False}
    conn.execute(
        "UPDATE sources SET entry_id=? WHERE user_source=? AND user_id=? AND entry_id=?",
        (dst_id, us, uid, src_id))
    _rekey_conflict_marks(conn, us, uid, src_id, dst_id)
    conn.execute("UPDATE entries SET superseded_by=? WHERE superseded_by=?",
                 (dst_id, src_id))
    _move_pending_clarifications(conn, us, uid, src_id, dst_id)
    activate = dst["status"] == "pending_review" and dst["variant"] == VARIANT_NORMAL
    if activate:
        conn.execute(
            "UPDATE entries SET confidence=MAX(confidence, ?),"
            " reinforcements=reinforcements+?, status='active',"
            " degraded_reason=NULL, conflict_with=NULL,"
            " review_reason=NULL, review_reason_code=NULL, updated_at=?"
            " WHERE user_source=? AND user_id=? AND id=?",
            (src["confidence"], src["reinforcements"], now, us, uid, dst_id))
        conn.execute(
            "INSERT INTO review_history (entry_id,user_source,user_id,decision,actor,"
            " ts,note,entry_version) VALUES (?,?,?,'merge','review',?,'dst_activated',?)",
            (dst_id, us, uid, now, dst["updated_at"]))
    else:
        conn.execute(
            "UPDATE entries SET confidence=MAX(confidence, ?),"
            " reinforcements=reinforcements+?, updated_at=?"
            " WHERE user_source=? AND user_id=? AND id=?",
            (src["confidence"], src["reinforcements"], now, us, uid, dst_id))
    # src 主题的轨迹/冲突/快照跟随规范行并入 dst 主题，避免变体孤儿
    _move_topic_variants(conn, us, uid, src["dimension"], src["topic"],
                         dst["dimension"], dst["topic"], now)
    conn.execute(
        "DELETE FROM entries WHERE user_source=? AND user_id=? AND id=?",
        (us, uid, src_id))
    if _has_embeddings_table(conn):
        conn.execute("DELETE FROM embeddings WHERE entry_id=?", (src_id,))
    return {"merged": True}


def _move_topic_variants(conn, us, uid, src_dim, src_topic, dst_dim, dst_topic, now):
    """把 src 主题下的非 normal 形态迁到 dst 主题，seq 按目标 MAX+1 重排。"""
    if (src_dim, src_topic) == (dst_dim, dst_topic):
        return
    rows = conn.execute(
        "SELECT id, variant FROM entries WHERE user_source=? AND user_id=?"
        " AND dimension=? AND topic=? AND variant<>?",
        (us, uid, src_dim, src_topic, VARIANT_NORMAL)).fetchall()
    for row in rows:
        seq = _next_variant_seq(conn, us, uid, dst_dim, dst_topic, row["variant"])
        conn.execute(
            "UPDATE entries SET dimension=?, topic=?, variant_seq=?, updated_at=?"
            " WHERE id=?",
            (dst_dim, dst_topic, seq, now, row["id"]))


def rekey_topic(conn, us, uid, src_dim, src_topic, dst_dim, dst_topic, now,
                *, exclude_id: str | None = None) -> None:
    """把 src 键下其余行整体迁到 dst 键，seq 按目标 MAX+1 重排。

    与 _move_topic_variants（merge 用，只迁非 normal）不同，这里包含 normal：
    管理端编辑与复核归一都是整键搬迁。``exclude_id`` 是已被调用方单独改键的主行。
    trace 归档行不跟随：历史证据保留原键，避免改写已归档版本的主题。
    """
    if (src_dim, src_topic) == (dst_dim, dst_topic):
        return
    rows = conn.execute(
        "SELECT id, variant FROM entries WHERE user_source=? AND user_id=?"
        " AND dimension=? AND topic=? AND id<>? AND variant<>?",
        (us, uid, src_dim, src_topic, exclude_id or "", VARIANT_TRACE)).fetchall()
    for row in rows:
        if row["variant"] == VARIANT_NORMAL:
            # 目标键可能已有多条 normal：按当前最大序号顺延，避免逐行搬迁撞唯一键
            seq = _next_normal_seq(conn, us, uid, dst_dim, dst_topic)
        else:
            seq = _next_variant_seq(conn, us, uid, dst_dim, dst_topic, row["variant"])
        conn.execute(
            "UPDATE entries SET dimension=?, topic=?, variant_seq=?, updated_at=?"
            " WHERE id=?",
            (dst_dim, dst_topic, seq, now, row["id"]))


def _write_vectors(conn, us, uid, vectors, precomputed):
    if not vectors or not _has_embeddings_table(conn):
        return  # embeddings 表未启用（配置降级）：整体跳过向量行
    for key, text in vectors:
        vec = precomputed.get(text)
        if vec is None:
            continue  # 预计算阶段已降级：该条目跳过向量行
        try:
            conn.execute("DELETE FROM embeddings WHERE entry_id=?", (key,))
            conn.execute(
                "INSERT INTO embeddings (entry_id,user_source,user_id,embedding) VALUES (?,?,?,?)",
                (key, us, uid, json.dumps(l2_normalize(vec))))
        except (json.JSONDecodeError, TypeError, sqlite3.Error):
            # 降级（spec §20）：该条目跳过向量行，条目行保留；维度配错等 sqlite 错误同样不阻断
            continue


def write_vector_rows(conn, user_source, user_id, pairs, precomputed) -> None:
    """在调用方事务内写向量行；pairs 为 (entry_id, body)，与 _write_vectors 同口径。"""
    _write_vectors(conn, user_source, user_id, pairs, precomputed)


def entry_has_vector(conn, entry_id: str) -> bool | None:
    """条目是否有向量行；embeddings.entry_id 直接存 entries.id。

    返回 True/False 仅在 embeddings 表存在时有意义：False = 表存在但该条目
    无向量行（如嵌入失败被降级跳过）。表未启用 → None，调用方据此整体跳过
    向量化告警（"未启用"不是故障，不该提示用户修复）。
    """
    if not _has_embeddings_table(conn):
        return None
    return conn.execute(
        "SELECT 1 FROM embeddings WHERE entry_id=?", (entry_id,)
    ).fetchone() is not None
