"""事件管线编排：澄清回流 → 触发分级 → 抽取 → 置信闸门 → 决策 → 写入（spec §10，intake 在 API 层先行）。

编排层职责（计划裁决）：
- dialogue 事件开头查 pending_clarifications（clarifier.match_incoming 命中 →
  回答先经 extractor.extract_clarification 规范化，再按 UPDATE / 单侧降级收敛矛盾对；
  document 事件不参与澄清关联，直通抽取）。
- 触发分级（spec §10 成本控制）：dialogue 未命中变化检测 → 不调抽取 LLM，
  按话题词面命中 top-20 条目 reinforcements+1 / last_reinforced_at=now（M-7）。
- 置信闸门 review 档在本层落 pending_review 行进复核队列。
- 同 key 二次写入的 sqlite3.IntegrityError 与 IllegalTransition 在本层逐条隔离：
  单条失败不整批回滚，失败写 review_history 留痕后继续（I-2）。
- 澄清 pending 删除延后到写入成功之后（clarifier.consume）；写入失败/无候选保留 pending（I-17）。
- 任何异常只记日志不上抛：后台任务失败不得破坏 POST /events 的 202 语义；
  失败时撤销 intake 的 events_seen 标记并返回 False，调用方重发同一事件即可重放（审查 #1）。
"""
import logging
import sqlite3
from datetime import datetime, timedelta, timezone

from pismor.core import conflict_marks
from pismor.core.lifecycle import (
    IllegalTransition, check_transition, is_tombstoned, recallable_sql,
)
from pismor.pipeline import clarifier, extractor, gate, resolver, trigger, writer
from pismor.pipeline.normalize import normalize
from pismor.serving import assembler
from pismor.core import fts
from pismor.core.config import Settings
from pismor.llm.embedder import Embedder
from pismor.core.keys import display_key, new_id
from pismor.llm.client import LLMClient
from pismor.core.schemas import canonical_hash
from pismor.core.taxonomy import load_taxonomy

logger = logging.getLogger("mem.pipeline")

# 上报方时间戳只作事件时间：与服务器偏离过大时回落服务器时间。未来 ts 会让
# julianday(updated_at)/last_reinforced_at 永远大于 now，条目永不归档、永不衰减（审查 #3）。
_TS_MAX_FUTURE = timedelta(minutes=5)
_TS_MAX_PAST = timedelta(days=365)

_PENDING_COLS = ("user_source,user_id,dimension,topic,id,variant,variant_seq,confidence,"
                 "status,body,summary,created_at,updated_at,last_reinforced_at,degraded_reason,"
                 "superseded_by,topic_new,conflict_with,reinforcements,archived_at,"
                 "review_reason,review_reason_code")


class TombstonedSkip(Exception):
    """管线执行前发现用户已删除：撤销 seen 标记，恢复后可用同一 event_id 重放（审查 #2）。"""


def _safe_event_time(raw, now: datetime) -> str:
    """把上报 ts 钳制到 [now-365d, now+5min]；缺失/畸形/无时区/超范围一律用服务器时间。"""
    fallback = now.isoformat(timespec="microseconds")
    if not raw:
        return fallback
    try:
        parsed = datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return fallback
    if parsed.tzinfo is None:
        # 无时区无法与服务器时间比较：不猜 UTC，直接回落（与入口 schema 口径一致）
        logger.warning("event ts %r has no timezone; using server time", raw)
        return fallback
    if parsed > now + _TS_MAX_FUTURE or parsed < now - _TS_MAX_PAST:
        logger.warning("event ts %r out of range; clamped to server time", raw)
        return fallback
    return str(raw)


def run_pipeline(conn, settings: Settings, event: dict, *, taxonomy=None, llm=None,
                 embedder=None) -> bool:
    """后台执行完整管线；依赖缺省时按 settings 构造真实客户端（测试注入 fake）。

    返回是否成功：失败时撤销 intake 的 events_seen 标记（重发同一事件可重放），不冒泡。
    """
    try:
        taxonomy = taxonomy or load_taxonomy(settings.taxonomy_path)
        llm = llm or LLMClient(settings.llm)
        if embedder is None:
            embedder = Embedder(settings.embedding) if settings.embedding.enabled else None
        _run(conn, settings, event, taxonomy, llm, embedder)
    except TombstonedSkip as exc:
        # 刻意跳过与失败同等处理：撤销 seen，恢复用户后同一 event_id 可重放，
        # 否则事件被永久吞掉（审查 #2；docs/Integration.md 3.3）
        _forget_event(conn, event)
        logger.info("pipeline skip for deleted user: %s", exc)
        return False
    except Exception:  # 后台任务兜底：失败只留日志，不冒泡到上报方
        logger.exception("pipeline failed for event %s", event.get("event_id"))
        _forget_event(conn, event)
        return False
    return True


def _forget_event(conn, event):
    """撤销"已见"标记：LLM/嵌入等瞬时故障后可重放（审查 #1）。"""
    event_id, source = event.get("event_id"), event.get("source")
    try:
        conn.rollback()
        conn.execute("DELETE FROM events_seen WHERE source=? AND event_id=?", (source, event_id))
        conn.commit()
    except sqlite3.Error:  # 撤销失败只留日志，避免二次故障冒泡
        logger.exception("failed to clear seen marker for event %s", event_id)


def _run(conn, settings: Settings, event, taxonomy, llm, embedder) -> None:
    us = str(event["source"]).strip()
    uid = str(event["user_ref"]).strip()
    # 管线被直接调用（非 api）时也保持与 intake 同口径
    event["source"], event["user_ref"] = us, uid
    if is_tombstoned(conn, us, uid):
        # 删除权（spec §16#4）：tombstone 为永久口径——删除后不再收集新记忆条目，也不调 LLM
        raise TombstonedSkip(f"{us}/{uid}")
    now = _safe_event_time(event.get("ts"), datetime.now(timezone.utc))
    ev = normalize(event)
    origin_type = ev.event_type
    origin_ref = event.get("origin_ref") or event.get("event_id") or canonical_hash(event)
    # 重放幂等：同一事件已产出存活条目时跳过，避免重复 trace/强化。
    # 只在 origin_ref 回落到 event_id 时检查：显式 origin_ref（如文档 ID）可能
    # 被多个事件复用，按它判断会误跳过。
    # 只看 active/degraded：只有 pending_review 说明自动档还没应用，重放应继续。
    if event.get("event_id") and origin_ref == event["event_id"]:
        already = conn.execute(
            "SELECT 1 FROM sources s JOIN entries e ON e.id = s.entry_id"
            " WHERE s.user_source=? AND s.user_id=? AND s.origin_ref=?"
            " AND e.status IN ('active','degraded') LIMIT 1",
            (us, uid, origin_ref),
        ).fetchone()
        if already is not None:
            logger.info("event %s already applied; skip replay", event.get("event_id"))
            return
    known_ids = [display_key(r["dimension"], r["topic"], r["variant"], r["variant_seq"])
                 for r in conn.execute(
                     "SELECT DISTINCT dimension, topic, variant, variant_seq FROM entries"
                     f" WHERE user_source=? AND user_id=?"
                     f" AND {recallable_sql(conflict_mode='all')} LIMIT ?",
                     (us, uid, settings.pipeline.known_ids_limit)).fetchall()]

    if ev.is_dialogue:
        # 澄清回流仅作用于 dialogue（spec §10/§11），先于触发分级
        text = ev.last_user_text
        if text:
            hit = clarifier.match_incoming(conn, us, uid, text, llm)
            if hit:
                _apply_clarification(conn, us, uid, hit, taxonomy, llm, embedder,
                                     origin_type, origin_ref, now,
                                     max_body=settings.pipeline.max_body_chars)
                return
        do_extract, reason = trigger.should_extract(
            ev, has_history=bool(known_ids),
            long_message=settings.pipeline.trigger_long_message,
            explicit_re=trigger.build_explicit_re(
                settings.pipeline.trigger_explicit_keywords))
        if not do_extract:
            # spec §10：无变化轮次按话题词面命中累加强化，不调 LLM（M-7）
            n = _reinforce(conn, us, uid, text, now,
                           top_k=settings.pipeline.reinforce_top_k)
            logger.info("pipeline skip extraction for event %s: %s (reinforced %d)",
                        event.get("event_id"), reason, n)
            return

    candidates = extractor.extract(ev, taxonomy, llm, known_ids,
                                   max_body=settings.pipeline.max_body_chars)
    auto, review, dropped = gate.gate(candidates, **_gate_kwargs(settings))
    _record_drops(conn, us, uid, dropped, origin_type, origin_ref, now)
    _write_pending(conn, us, uid, review, origin_type, origin_ref, now,
                   embedder=embedder)
    actions = resolver.resolve(conn, us, uid, auto, llm, taxonomy)
    # 复活门槛与显式直通门槛联动：auto_min 调低时，同一置信度的新证据也能复活 degraded
    _apply(conn, us, uid, actions, embedder, origin_type, origin_ref, now,
           revive_min_confidence=settings.gate.auto_min, llm=llm)


def _gate_kwargs(settings: Settings) -> dict:
    g = settings.gate
    return {"auto_min": g.auto_min, "review_min": g.review_min,
            "inferred_cap": g.inferred_cap}


def _reinforce(conn, us, uid, text, now, *, top_k: int = 20) -> int:
    """无变化轮次强化：话题 BM25 top-k 规范条目 +1，刷新 last_reinforced_at（M-7）。

    词面命中由 mem_fts MATCH（显式 OR，任一 token 命中即候选）召回，按 BM25
    相关度排序截断——替代旧 LIKE OR 的表扫描+无序截断：高频通用词被 IDF 降权，
    长文本偏置被长度归一化抵消，reinforcements 累积为真实相关度信号。
    mem_fts 未建表（旧库未升级）时 sqlite3.OperationalError 由编排层捕获降级。
    """
    toks = assembler.tokens(text)
    if not toks:
        return 0
    rows = conn.execute(
        "SELECT e.id FROM entries e JOIN mem_fts f"
        " ON f.rowid = e.rowid WHERE mem_fts MATCH ?"
        " AND e.user_source=? AND e.user_id=? AND e.status IN ('active','degraded')"
        " AND e.variant='normal'"
        " ORDER BY bm25(mem_fts) LIMIT ?",
        [fts.match_expr(toks), us, uid, top_k]).fetchall()
    if not rows:
        return 0
    with conn:
        for r in rows:
            conn.execute(
                "UPDATE entries SET reinforcements=reinforcements+1, last_reinforced_at=?"
                " WHERE id=?", (now, r["id"]))
    return len(rows)


def _clarify_pair_rows(conn, us, uid, conflicting_ids) -> list:
    """解析 pending 的矛盾对为存活行（标记即 entries.id）。"""
    rows, seen = [], set()
    for value in conflicting_ids:
        # 标记直接按 entries.id 匹配
        found = conn.execute(
            "SELECT * FROM entries WHERE user_source=? AND user_id=? AND id=?"
            " AND status IN ('active','degraded')", (us, uid, str(value))).fetchall()
        for r in found:
            if r["id"] not in seen:
                seen.add(r["id"])
                rows.append(r)
    # 扩展对端：行上的 conflict_with 标记（精确解析）指向的存活行
    for r in list(rows):
        for m in conflict_marks.decode_or_empty(r["conflict_with"]):
            other = conn.execute(
                "SELECT * FROM entries WHERE user_source=? AND user_id=? AND id=?"
                " AND status IN ('active','degraded')", (us, uid, str(m))).fetchone()
            if other is not None and other["id"] not in seen:
                seen.add(other["id"])
                rows.append(other)
    return rows


def _apply_clarification(conn, us, uid, hit, taxonomy, llm, embedder,
                         origin_type, origin_ref, now, *, max_body: int = 200) -> None:
    """澄清回答闭环（C-2）：抽取/规范化 → UPDATE / 单侧降级。

    原文祈使句不入库；body/summary 来自 LLM 抽取。写入成功后才删 pending；
    无候选或全部写入失败时保留 pending（I-17）。
    """
    pair_rows = _clarify_pair_rows(conn, us, uid, hit["conflicting_ids"])
    answer = hit["answer"]
    candidates = extractor.extract_clarification(answer, taxonomy, llm, pair_rows,
                                                 max_body=max_body)
    actions = []
    for c in candidates:
        existing = conn.execute(
            "SELECT status FROM entries WHERE user_source=? AND user_id=? AND dimension=?"
            " AND topic=? AND variant='normal'",
            (us, uid, c["dimension"], c["topic"])).fetchone()
        if existing is None:
            actions.append({"op": "ADD", "candidate": c})
        elif existing["status"] in ("active", "degraded", "pending_review"):
            actions.append({"op": "UPDATE", "candidate": c,
                            "target": (c["dimension"], c["topic"])})
        # archived 同键不可复活（spec §6 非法迁移）：跳过该候选
    # 澄清是用户本人的裁决路径，复活不设置信门槛（不受 auto_min 影响）
    applied = _apply(conn, us, uid, actions, embedder, origin_type, origin_ref, now,
                     revive_min_confidence=0.0, llm=llm) if actions else []
    if not applied:
        logger.info("clarification produced no writable candidates; pending kept")
        return
    applied_keys = {(a["candidate"]["dimension"], a["candidate"]["topic"])
                    for a in applied}
    _settle_pair(conn, us, uid, pair_rows, applied_keys, now)
    clarifier.consume(conn, us, uid, hit["conflicting_ids"])


def _settle_pair(conn, us, uid, pair_rows, applied_keys, now) -> None:
    """矛盾对收敛：败方归档（保留指针）；胜出方清标记保持 active；未覆盖规范行单侧降级。"""
    pair_ids = {old["id"] for old in pair_rows}
    with conn:
        for old in pair_rows:
            row = conn.execute(
                "SELECT id, dimension, topic, variant, status, degraded_reason FROM entries"
                " WHERE user_source=? AND user_id=? AND id=?",
                (us, uid, old["id"])).fetchone()
            if row is None:
                continue
            key = (row["dimension"], row["topic"])
            if (row["variant"] == "conflict" and row["status"] in ("active", "degraded")
                    and not (row["dimension"] == "taboo" and row["status"] == "active")):
                # 冲突副本：裁决后归档（保留 conflict_with 供审计）；taboo 胜出方保留
                try:
                    check_transition("auto", row["status"], "archived")
                except IllegalTransition:
                    logger.warning(
                        "skip illegal transition %s -> archived for %s", row["status"], row["id"])
                    continue
                conn.execute(
                    "UPDATE entries SET status='archived', archived_at=?, updated_at=?"
                    " WHERE id=?", (now, now, row["id"]))
            elif (row["variant"] == "normal" and row["status"] == "active"
                  and row["dimension"] != "taboo" and key not in applied_keys):
                # 单侧降级：回答揭示该条目不再成立；taboo 恒胜，不因澄清被降级
                try:
                    check_transition("auto", row["status"], "degraded")
                except IllegalTransition:
                    logger.warning(
                        "skip illegal transition %s -> degraded for %s", row["status"], row["id"])
                    continue
                conn.execute(
                    "UPDATE entries SET conflict_with=NULL, review_reason=NULL,"
                    " review_reason_code=NULL, updated_at=?,"
                    " status='degraded', degraded_reason='conflict_lost'"
                    " WHERE id=?", (now, row["id"]))
            else:
                # 胜出方/被回答覆盖/taboo 侧：清残留互标，保持 active
                conn.execute(
                    "UPDATE entries SET conflict_with=NULL, review_reason=NULL,"
                    " review_reason_code=NULL, updated_at=?"
                    " WHERE id=? AND conflict_with IS NOT NULL", (now, row["id"]))
            writer.resolve_conflicts(conn, us, uid, row["id"], now,
                                     revive=True, clear_pending=False,
                                     only_ids=pair_ids, archive_orphans=True)


def _record_drops(conn, us, uid, dropped, origin_type, origin_ref, now) -> int:
    """记录被丢弃的候选（维度未覆盖/低置信），只存摘要级信息供未决维度聚合。"""
    rows = []
    for c in dropped:
        if c.get("_drop"):
            rows.append((now, us, uid, c.get("dimension_raw") or "",
                         c.get("topic_raw") or "", c.get("summary") or "",
                         c.get("reason") or "dimension_uncovered",
                         origin_type, origin_ref))
        else:
            rows.append((now, us, uid, str(c.get("dimension") or ""),
                         str(c.get("topic") or ""), str(c.get("summary") or "")[:20],
                         "low_confidence", origin_type, origin_ref))
    if not rows:
        return 0
    with conn:
        conn.executemany(
            "INSERT INTO extraction_drops(ts,user_source,user_id,dimension_raw,"
            "topic_raw,summary,reason,origin_type,origin_ref)"
            " VALUES(?,?,?,?,?,?,?,?,?)", rows)
    return len(rows)


def _write_pending(conn, us, uid, candidates, origin_type, origin_ref, now,
                   embedder=None) -> int:
    """review 档候选落 pending_review 行（复核队列入口）。

    normal 候选按 _next_normal_seq 排队：同键已有 active 规范行时落 seq=1，
    复核候选不被唯一键吞掉；非 normal 形态（orphan）仍按原键去重跳过。

    观察区候选（status='orphan_topic'）按 candidate.variant 落成 'orphan'，
    复核 confirm 只转 orphan_topic，不直接 active（spec §8.2）。

    入队即写向量：pending → active（复核 confirm）与 orphan → active（日批启用）都是
    状态迁移路径，若等到转正再嵌，装配当天就少一批条目。嵌入在事务外批量完成，
    写库用 SAVEPOINT 逐条隔离（同 key 重复候选跳过，不拖垮整批）。
    """
    rows = [c for c in candidates if c.get("quote")]  # 硬约束（spec §5）：无 quote 不落库
    if not rows:
        return 0
    precomputed = writer.embed_texts(conn, embedder, [c["body"] for c in rows])
    n = 0
    if conn.in_transaction:
        conn.commit()  # 契约：进入前不持有挂起事务，整批由本函数提交
    conn.execute("BEGIN IMMEDIATE")  # 一批一次提交（legacy isolation 下 with conn 不覆盖 DDL）
    try:
        for c in rows:
            conn.execute("SAVEPOINT pending_row")
            try:
                entry_id = new_id()
                variant = c.get("variant", "normal")
                seq = (writer._next_normal_seq(conn, us, uid, c["dimension"], c["topic"])
                       if variant == "normal" else 0)
                conn.execute(
                    f"INSERT INTO entries ({_PENDING_COLS})"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (us, uid, c["dimension"], c["topic"], entry_id,
                     variant, seq, c["confidence"], "pending_review", c["body"],
                     c["summary"] or "", now, now, now, None, None,
                     c.get("topic_new"), None, 0, None,
                     c.get("review_reason"), c.get("review_reason_code")))
                conn.execute(
                    "INSERT INTO sources (entry_id,user_source,user_id,origin_type,origin_ref,"
                    " quote,kind) VALUES (?,?,?,?,?,?,?)",
                    (entry_id, us, uid, origin_type, origin_ref,
                     c["quote"], c.get("kind") or "explicit"))
                writer.write_vector_rows(conn, us, uid, [(entry_id, c["body"])], precomputed)
                n += 1
            except sqlite3.Error:
                # 约束冲突/锁/IO 都只丢该条：后续候选继续，不整批回滚
                conn.execute("ROLLBACK TO pending_row")
            finally:
                conn.execute("RELEASE pending_row")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return n


def _apply(conn, us, uid, actions, embedder, origin_type, origin_ref, now,
           revive_min_confidence=writer.REVIVE_MIN_CONFIDENCE, llm=None) -> list[dict]:
    """整批写入；唯一约束/非法迁移 → 回滚后逐条重放，失败条留痕跳过。

    返回真正落库的动作（由 writer 判定）：无 quote 等被跳过的候选不计入
    "已应用"，避免上层误判澄清已被覆盖（审查 #17）。
    revive_min_confidence 透传 writer：degraded → active 的复活门槛。
    llm 透传 writer：同批 ADD 的语义互斥预判。
    """
    if not actions:
        return []
    try:
        return writer.apply_actions(conn, us, uid, actions, embedder, origin_type, origin_ref, now,
                                    revive_min_confidence=revive_min_confidence, llm=llm)
    except (sqlite3.IntegrityError, writer.IllegalTransition) as exc:
        logger.warning("batch write failed (%s); replaying per action", exc)
        conn.rollback()
    applied = []
    for action in actions:
        try:
            if writer.apply_actions(conn, us, uid, [action], embedder,
                                    origin_type, origin_ref, now,
                                    revive_min_confidence=revive_min_confidence,
                                    llm=llm):
                applied.append(action)
        except (sqlite3.IntegrityError, writer.IllegalTransition) as exc:
            conn.rollback()  # 该候选隔离：不拖垮其余候选
            _record_apply_failure(conn, us, uid, action, exc, now)
    return applied


def _record_apply_failure(conn, us, uid, action, exc, now) -> None:
    c = action.get("candidate") or {}
    # entries.id 未知（ADD 未落库）：display_key 只进 note，不能写进引用字段
    display = f"{c.get('dimension')}_{c.get('topic')}"
    try:
        with conn:
            conn.execute(
                "INSERT INTO review_history (entry_id, user_source, user_id, decision, actor,"
                " ts, note, entry_version) VALUES (?, ?, ?, 'apply_failed', 'pipeline', ?, ?, ?)",
                (None, us, uid, now, f"{display}: {exc}"[:500], ""))
    except sqlite3.Error:  # 留痕失败不得再冒泡
        logger.exception("failed to record apply failure")
