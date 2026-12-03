"""每日聚合（spec §8.2/§10/§12/§11）：orphan 观察区启用/废弃、衰减、归档、复核超期、澄清过期。

实现要点（上游裁决）：
- 所有扫描 WHERE 按 status/variant 语义自然排除 trace 行：轨迹行恒 archived，任一扫描条件
  （orphan_topic/active/degraded/pending_review）都不命中；conflict 行按 status 参与。
- 时间统一以注入 now 参数与 SQLite julianday 混算：julianday 对带时区后缀（+08:00）与
  纯日期的 ISO 字符串均归一到 UTC，混算安全——tests/test_aggregator.py 边界用例钉死。
- orphan 聚合（按用户隔离，修复轮 3）：GROUP BY user_source,user_id,topic_new；
  命中数 = 每行 1 + reinforcements（同键复现会合并成一行，不能按行数算），累计 >=3
  且最近 30 天有命中 → 归并判定；最近 30 天零命中 → 整组物理删除（taboo 组除外，
  只进人工队列）；其余保留等复现。
- 归并判定 LLM 输出 {action: merge_to|new_topic, dimension, topic}；merge_to 直接 re-key 转
  active（dimension/topic 按 LLM 指定、清 topic_new、id 与 sources.entry_id 同步跟随）；
  new_topic 且 auto_activate → 追加 taxonomy.yaml topics + 自动生成回归样例（round-trip
  写回，保留注释与键顺序）再转正；auto_activate=False 或 taboo/sensitive
  → 逐行写 review_history(actor='audit') 不转正。
"""
import json
import logging
import re

from pismor.core.lifecycle import IllegalTransition, alive_sql, check_transition
from pismor.core.config import DEFAULT_TABOO_MERGE_THRESHOLD
from pismor.core.taxonomy_edit import (
    clean_alias_candidates,
    flush_taxonomy_edits,
    plan_topic_alias,
    revert_taxonomy_edits,
)
from pismor.core.keys import VARIANT_CONFLICT, VARIANT_NORMAL
from pismor.pipeline.writer import archive_as_trace
from pismor.serving.purge import purge_entry

from pismor.llm.prompts import (
    EXPAND_ALIAS_SYSTEM,
    EXPAND_ALIAS_USER,
    ORPHAN_MERGE_SYSTEM,
    ORPHAN_MERGE_USER,
)

logger = logging.getLogger("mem.aggregator")

_ALIVE = alive_sql("entries")

_MERGE_SCHEMA = {
    "name": "orphan_merge_decision",
    "schema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["merge_to", "new_topic"]},
            "dimension": {"type": "string"},
            "topic": {"type": "string"},
        },
        "required": ["action", "dimension", "topic"],
    },
}

_ALIAS_SCHEMA = {
    "name": "topic_alias_expansion",
    "schema": {
        "type": "object",
        "properties": {"aliases": {"type": "array", "items": {"type": "string"}}},
        "required": ["aliases"],
    },
}


def run_daily(conn, taxonomy, llm, auto_activate: bool, now: str, *,
              degrade_days: int = 90, degrade_confidence: float = 0.7,
              taxonomy_backup_root=None, taxonomy_backup_keep: int = 30,
              taboo_merge_threshold: int = DEFAULT_TABOO_MERGE_THRESHOLD,
              expand_topic_aliases: bool = True,
              on_taxonomy_updated=None) -> dict:
    """跑全部日批扫描，返回统计计数。衰减阈值可由 settings.aggregator 配置。

    三段式（F17）：阶段1 只读收集孤儿处置计划、阶段2 无锁调 LLM 归并判定——两者都
    不持有写事务，LLM 慢/超时不再阻塞 serving 写路径；LLM 失败直接冒泡，本轮零写入。
    阶段3 单写事务完成全部落库（含澄清过期，故 expire 传 commit=False）；taxonomy
    追加先改内存（同轮后续组需要看到新 topic），yaml 落盘推迟到提交成功之后——
    事务回滚时文件与内存都不留痕。组行以阶段1 快照参与判定：应用时行已被并发
    删除/改键，则按主键 WHERE 自然落空。
    """
    stats = {"activated": 0, "merged": 0, "decayed": 0, "archived": 0,
             "dropped_review": 0, "expired_clarifications": 0, "dropped_orphan": 0,
             "merge_tasks": 0, "aliases_added": 0,
             "orphan_backlog": 0, "drops_total": 0, "drops_by_dimension": {},
             "drops_purged": 0}
    appends: list[dict] = []
    plans, drop_plans = _collect_orphan_plans(conn, taxonomy, now)
    _judge_orphan_plans(llm, taxonomy, plans, auto_activate=auto_activate,
                        expand_aliases=expand_topic_aliases)  # 阶段2：无锁 LLM 判定，异常冒泡=零写入
    try:
        with conn:
            _apply_orphan_plans(conn, taxonomy, auto_activate, now, stats, appends,
                                plans, drop_plans)
            stats["merge_tasks"] = _open_merge_tasks(
                conn, taxonomy, now, taboo_merge_threshold)
            stats["decayed"] = _decay(conn, now, degrade_days, degrade_confidence)
            stats["archived"] = _archive(conn, now)
            stats["dropped_review"] = _drop_expired_reviews(conn, now)
            from pismor.pipeline.clarifier import expire
            stats["expired_clarifications"] = expire(conn, now, commit=False)
            stats["drops_purged"] = conn.execute(
                "DELETE FROM extraction_drops WHERE julianday(ts) < julianday(?) - 30",
                (now,)).rowcount
    except Exception:
        revert_taxonomy_edits(taxonomy, appends)
        raise
    stats["orphan_backlog"] = conn.execute(
        f"SELECT COUNT(*) c FROM entries WHERE {_ALIVE}"
        " AND status='orphan_topic' AND variant='orphan'").fetchone()["c"]
    drops = conn.execute(
        "SELECT dimension_raw, COUNT(*) c FROM extraction_drops"
        " WHERE replayed_at IS NULL AND reason='dimension_uncovered'"
        " AND julianday(ts) >= julianday(?) - 30"
        " GROUP BY dimension_raw", (now,)).fetchall()
    stats["drops_by_dimension"] = {r["dimension_raw"] or "": r["c"] for r in drops}
    stats["drops_total"] = sum(stats["drops_by_dimension"].values())
    new_taxonomy = flush_taxonomy_edits(
        taxonomy,
        appends,
        backup_root=taxonomy_backup_root,
        keep=taxonomy_backup_keep,
    )
    if new_taxonomy is not None and on_taxonomy_updated is not None:
        on_taxonomy_updated(new_taxonomy)
    return stats


def _fetch_groups(conn, now):
    """观察区分组（按用户+维度+主题隔离）：累计命中 >=3 且最近 30 天有命中 → 启用判定；
    最近 30 天零命中 → 该用户整组废弃；其余保留等复现。

    命中数按 1 + reinforcements 累计：同主题复现被 _orphan 合并进同一行，行数恒为 1，
    按行数计永远达不到门槛。
    """
    rows = conn.execute(
        "SELECT user_source, user_id, dimension, topic,"
        " SUM(1 + reinforcements) AS hits,"
        " MAX(CASE WHEN julianday(COALESCE(last_seen_at, created_at))"
        "          >= julianday(?) - 30 THEN 1 ELSE 0 END) AS recent"
        f" FROM entries WHERE {_ALIVE} AND status='orphan_topic' AND variant='orphan'"
        " GROUP BY user_source, user_id, dimension, topic", (now,)).fetchall()
    activate = [(r["user_source"], r["user_id"], r["dimension"], r["topic"])
                for r in rows if r["hits"] >= 3 and r["recent"] == 1]
    drop = [(r["user_source"], r["user_id"], r["dimension"], r["topic"])
            for r in rows if r["recent"] == 0]
    return activate, drop


def _group_rows(conn, user_source, user_id, dimension, topic):
    return conn.execute(
        f"SELECT * FROM entries WHERE {_ALIVE} AND status='orphan_topic'"
        " AND variant='orphan' AND user_source=? AND user_id=? AND dimension=? AND topic=?",
        (user_source, user_id, dimension, topic)).fetchall()


def _dimension_block(taxonomy, extra_new: dict[str, set[str]] | None = None) -> str:
    """词表块文本；extra_new 把本轮已判定的 new_topic 并入展示（同轮后续组可见，保原语义）。"""
    lines = []
    for d in taxonomy.dimensions.values():
        disabled = getattr(d, "disabled_topics", None) or []
        topics = [t for t in d.topics if t not in disabled]
        if extra_new:
            for t in sorted(extra_new.get(d.key, ())):
                if t not in topics:
                    topics.append(t)
        lines.append(f"- {d.key}({d.name}): " + ", ".join(topics))
    return "\n".join(lines)


def _collect_orphan_plans(conn, taxonomy, now):
    """阶段1（只读）：观察区分组收集处置计划，不写库不调 LLM。

    返回 (plans, drop_plans)。plans 每项 {"dimension", "topic", "rows", ...} 进 LLM 判定
    （taboo 组标 taboo_queue，直接进人工队列不判定）；drop_plans 是窗口零复现组。
    """
    activate_groups, drop_groups = _fetch_groups(conn, now)
    drop_plans = []
    for user_source, user_id, dimension, topic in drop_groups:
        rows = _group_rows(conn, user_source, user_id, dimension, topic)
        drop_plans.append({"dimension": dimension, "topic": topic, "rows": rows,
                           "taboo": any(r["dimension"] == "taboo" for r in rows)})
    plans = []
    for user_source, user_id, dimension, topic in activate_groups:
        rows = _group_rows(conn, user_source, user_id, dimension, topic)
        if any(r["dimension"] == "taboo" for r in rows):
            plans.append({"dimension": dimension, "topic": topic, "rows": rows,
                          "taboo_queue": True})
            continue
        if _already_queued(conn, rows):
            continue  # 条目状态没变且已进人工队列：不重复判定、不重复堆审计行
        plans.append({"dimension": dimension, "topic": topic, "rows": rows,
                      "summaries": "；".join(f"{r['summary']}" for r in rows[:5])})
    return plans, drop_plans


def _judge_orphan_plans(llm, taxonomy, plans, *, auto_activate=False,
                        expand_aliases=True):
    """阶段2（无锁）：逐组调 LLM 归并判定，decision 写回 plan；异常冒泡=本轮零写入。

    new_topic 且确会新建桶时，再独立调一次 LLM 扩写别名（plan["aliases"]）；
    扩写失败只告警，不影响晋升本身。
    """
    seen_new: dict[str, set[str]] = {}
    seen_aliases: dict[str, dict[str, str]] = {}
    for p in plans:
        if p.get("taboo_queue"):
            continue
        p["decision"] = llm.chat_json(
            ORPHAN_MERGE_SYSTEM,
            ORPHAN_MERGE_USER.format(topic_new=p["topic"], summaries=p["summaries"],
                                     dimension_block=_dimension_block(taxonomy, seen_new)),
            _MERGE_SCHEMA)
        decision = p["decision"]
        if (decision.get("action") == "new_topic" and decision.get("dimension")
                and decision.get("topic")):
            dim_key, topic = decision["dimension"], decision["topic"]
            already = topic in seen_new.get(dim_key, ())
            seen_new.setdefault(dim_key, set()).add(topic)
            if (expand_aliases and auto_activate and not already
                    and _alias_expandable(taxonomy, dim_key, topic)):
                p["aliases"] = _expand_aliases(
                    llm, taxonomy, p, dim_key, topic, seen_new, seen_aliases)
                if p["aliases"]:
                    seen_aliases.setdefault(dim_key, {}).update(
                        {alias: topic for alias in p["aliases"]})


def _alias_expandable(taxonomy, dim_key: str, topic: str) -> bool:
    """只有真正新建桶、且非 taboo/停用/敏感时才值得多调一次 LLM。"""
    dim = taxonomy.dimensions.get(dim_key)
    if dim is None or dim_key == "taboo":
        return False
    disabled = dim.disabled_topics or []
    if topic in dim.topics or topic in disabled:
        return False
    return not _topic_is_sensitive(dim, topic)


def _expand_aliases(llm, taxonomy, plan, dim_key, topic, seen_new, seen_aliases):
    """独立扩写调用：失败降级为空列表，晋升照常只写裸别名。"""
    dim = taxonomy.dimensions[dim_key]
    guidance = re.sub(r"\s+", " ", dim.guidance or "").strip()
    if len(guidance) > 200:
        guidance = guidance[:200] + "…"
    aliases_now = dict(dim.topic_aliases or {})
    aliases_now.update(seen_aliases.get(dim_key) or {})
    try:
        raw = llm.chat_json(
            EXPAND_ALIAS_SYSTEM,
            EXPAND_ALIAS_USER.format(
                dimension=dim_key, name=dim.name, guidance=guidance,
                topic=topic,
                topic_new=plan["topic"],
                summaries=plan.get("summaries") or "",
                topics=", ".join(dim.topics or []),
                aliases=", ".join(f"{a}→{c}" for a, c in sorted(aliases_now.items())),
                new_topics=", ".join(sorted(seen_new.get(dim_key, set()) - {topic}))),
            _ALIAS_SCHEMA)
    except Exception as exc:
        logger.warning("topic alias expansion failed: %s/%s: %r", dim_key, topic, exc)
        return []
    aliases = clean_alias_candidates(raw.get("aliases"))
    for alias in aliases:
        logger.info("topic alias expanded: %s/%s -> %s", dim_key, alias, topic)
    return aliases


def _apply_orphan_plans(conn, taxonomy, auto_activate, now, stats, appends,
                        plans, drop_plans):
    """阶段3（单写事务内调用）：应用处置计划完成全部落库。"""
    for p in drop_plans:
        if p["taboo"]:
            _queue_audit(conn, p["rows"], now,
                         note=f"taboo_orphan_expired: {p['topic']}")
            continue  # taboo 词表外候选禁自动处置（不废弃、不建桶）
        _physically_drop(conn, p["rows"], require_statuses=("orphan_topic",))
        stats["dropped_orphan"] += len(p["rows"])
    for p in plans:
        if p.get("taboo_queue"):
            _queue_audit(conn, p["rows"], now, note=f"taboo_orphan: {p['topic']}")
            continue
        _apply_orphan_decision(conn, taxonomy, auto_activate, now, stats, appends, p)


def _apply_orphan_decision(conn, taxonomy, auto_activate, now, stats, appends, plan):
    """单组判定应用：校验链（I1 修复）→ 白名单/sensitive/taboo 禁自动 → re-key 转正。"""
    rows, decision, source_topic = plan["rows"], plan["decision"], plan["topic"]
    action = decision.get("action") or ""
    is_merge = action == "merge_to" or action.startswith("merge_to:")  # 兼容 merge_to:<topic> 字面格式
    is_new = action == "new_topic"
    dim, topic = decision.get("dimension"), decision.get("topic")
    if is_merge and not topic:
        topic = action.split(":", 1)[1]
    # 校验链（I1 修复）：action 白名单 → dimension 合法 → merge_to 目标必须在词表内
    #（schema 是服务端软约束，本地不校验则词表外 merge_to 在 auto_activate=False 下绕过人工队列）
    if (not is_merge and not is_new) or not dim or not topic or dim not in taxonomy.dimensions:
        _queue_audit(conn, rows, now, note=f"invalid_decision: {decision}")
        return
    if topic in (getattr(taxonomy.dimensions[dim], "disabled_topics", None) or []):
        _queue_audit(conn, rows, now, note=f"disabled_topic: {dim}/{topic}")
        return
    if is_merge and topic not in (taxonomy.dimensions[dim].topics or []):
        _queue_audit(conn, rows, now, note=f"merge_target_not_in_taxonomy: {dim}/{topic}")
        return
    if _topic_is_sensitive(taxonomy.dimensions[dim], topic):
        _queue_audit(conn, rows, now, note=f"sensitive_topic: {dim}/{topic}")
        return
    if is_new:
        if dim == "taboo":
            # taboo 禁止运行期扩充（spec §7）：orphan 组不得建成 taboo 新桶，仅进人工队列
            _queue_audit(conn, rows, now, note=f"taboo_new_topic_queued: {dim}/{topic}")
            return
        if not auto_activate:
            _queue_audit(conn, rows, now, note=f"new_topic_queued: {dim}/{topic}")
            return
        append = _stage_taxonomy(taxonomy, dim, topic, source_topic, rows, appends,
                                 plan.get("aliases"))
        stats["aliases_added"] += len(append.get("aliases") or {})
    n = _rekey(conn, rows, dim, topic, now)
    stats["activated"] += n
    if is_merge:
        stats["merged"] += n
        if n and _alias_worthy(source_topic):
            alias_edit = plan_topic_alias(taxonomy, dim, source_topic, topic)
            if alias_edit is not None:
                appends.append(alias_edit)
                stats["aliases_added"] += len(alias_edit["aliases"])


def _topic_is_sensitive(dim, topic):
    overrides = dim.topic_overrides or {}
    return bool(overrides.get(topic, {}).get("sensitive"))


def _rekey(conn, rows, dim, topic, now):
    """整组 re-key 转正：dimension/topic 按 LLM 指定；id 稳定不变，证据键无需迁移；目标键被占的行进人工队列。"""
    activated = 0
    for r in rows:
        exists = conn.execute(
            "SELECT 1 FROM entries WHERE user_source=? AND user_id=? AND dimension=?"
            " AND topic=? AND variant='normal' AND id<>?",
            (r["user_source"], r["user_id"], dim, topic, r["id"])).fetchone()
        if exists:
            _queue_audit(conn, [r], now, note=f"merge_key_conflict: {dim}_{topic}")
            continue
        if r["status"] != "active":
            try:
                check_transition("auto", r["status"], "active")
            except IllegalTransition:
                _queue_audit(
                    conn, [r], now, note=f"illegal_transition: {r['status']}->active")
                continue
        conn.execute(
            "UPDATE entries SET dimension=?, topic=?, variant='normal', variant_seq=0,"
            " status='active', topic_new=NULL, updated_at=? WHERE id=?",
            (dim, topic, now, r["id"]))
        activated += 1
    return activated


def _already_queued(conn, rows) -> bool:
    """整组行都已按当前版本进过人工队列 → 本轮跳过重复判定。"""
    for r in rows:
        hit = conn.execute(
            "SELECT 1 FROM review_history WHERE entry_id=? AND user_source=? AND user_id=?"
            " AND actor='audit' AND decision='audit_pending' AND entry_version=? LIMIT 1",
            (r["id"], r["user_source"], r["user_id"], r["updated_at"])).fetchone()
        if hit is None:
            return False
    return True


def _queue_audit(conn, rows, now, note):
    """逐行入人工队列；同条目同版本同原因重复入队直接跳过（日批可重跑）。"""
    for r in rows:
        hit = conn.execute(
            "SELECT 1 FROM review_history WHERE entry_id=? AND user_source=? AND user_id=?"
            " AND actor='audit' AND decision='audit_pending' AND note=? AND entry_version=?"
            " LIMIT 1",
            (r["id"], r["user_source"], r["user_id"], note, r["updated_at"])).fetchone()
        if hit is not None:
            continue
        conn.execute(
            "INSERT INTO review_history (entry_id, user_source, user_id, decision, actor,"
            " ts, note, entry_version) VALUES (?, ?, ?, 'audit_pending', 'audit', ?, ?, ?)",
            (r["id"], r["user_source"], r["user_id"], now, note, r["updated_at"]))


def _physically_drop(conn, rows, *, require_statuses=None):
    """整条清理：复用条目删除口径，证据/历史/互标/澄清引用一并清掉。

    require_statuses 防止选中后状态被并发改写：状态不再匹配时 purge_entry 返回空，
    不误删已转入其他生命周期的行。
    """
    for r in rows:
        purge_entry(
            conn,
            user_source=r["user_source"],
            user_id=r["user_id"],
            entry_id=r["id"],
            cascade_conflicts=False,
            require_statuses=require_statuses,
            forbid_variants=(),
        )


def _alias_worthy(text: str) -> bool:
    """裸主题只有中文说法才值得做别名；英文 slug 是 canonical 形态，写别名会污染映射。"""
    return any("\u4e00" <= ch <= "\u9fff" for ch in text or "")


def _stage_taxonomy(taxonomy, dim, topic, source_topic, rows, appends, extra_aliases=()):
    """内存词表立即追加（同轮后续组要能 merge 到新 topic）；yaml 落盘交给 flush_taxonomy_edits。

    裸主题别名先写，LLM 扩写项随后逐条过同一守卫（只增不改 → 重复项自动跳过）。
    """
    d = taxonomy.dimensions[dim]
    added = topic not in d.topics
    if added:
        d.topics.append(topic)
    append = {
        "dim": dim,
        "topics": [topic] if added else [],
        "case": {"quote": rows[0]["body"],
                 "expect": {"dimension": dim, "topic": topic, "kind": "inferred"}},
    }
    alias_map = {}
    bare = source_topic
    bare_edit = plan_topic_alias(taxonomy, dim, bare, topic) if _alias_worthy(bare) else None
    if bare_edit is not None:
        alias_map.update(bare_edit["aliases"])
    for alias in extra_aliases or ():
        alias_edit = plan_topic_alias(taxonomy, dim, alias, topic)
        if alias_edit is not None:
            alias_map.update(alias_edit["aliases"])
    if alias_map:
        append["aliases"] = alias_map
    appends.append(append)
    return append


def _decay(conn, now, degrade_days: int = 90, degrade_confidence: float = 0.7):
    """degrade_days 天无强化且 conf<degrade_confidence 的 active 条目衰减（taboo 恒不时间衰减，spec §11）。

    conflict 副本没有正常演进路径，必须同样随时间陈旧；但还带 conflict_with 的副本
    仍在等人工裁决，不自动衰减（否则待裁决行被改写成 stale 噪声）。
    """
    # 批量迁移：from 由 WHERE status='active' 保证，to 是常量；边表见 core.lifecycle。
    cur = conn.execute(
        "UPDATE entries SET status='degraded', degraded_reason='stale'"
        " WHERE status='active' AND variant IN (?,?) AND dimension!='taboo' AND confidence<?"
        "   AND (variant=? OR conflict_with IS NULL)"
        "   AND julianday(last_reinforced_at) < julianday(?) - ?"
        f"   AND {_ALIVE}",
        (VARIANT_NORMAL, VARIANT_CONFLICT, degrade_confidence, VARIANT_NORMAL,
         now, degrade_days))
    return cur.rowcount


def _archive(conn, now):
    """degraded 180 天无任何更新 → 归档（衰减 UPDATE 不刷 updated_at，观察期自 last write 起算）。

    normal 原地转 trace 让出唯一槽位，同键后续 ADD 才能重新占用 normal；
    conflict 副本只把 status 改为 archived（变体语义不变），且仅在 conflict_with
    已清空——仍有待裁决对手的冲突必须等人工，日批不能替用户拍板。
    """
    rows = conn.execute(
        "SELECT * FROM entries WHERE status='degraded'"
        " AND variant IN (?,?)"
        " AND julianday(updated_at) < julianday(?) - 180"
        " AND (variant=? OR conflict_with IS NULL)"
        f"   AND {_ALIVE}",
        (VARIANT_NORMAL, VARIANT_CONFLICT, now, VARIANT_NORMAL)).fetchall()
    for row in rows:
        if row["variant"] == VARIANT_NORMAL:
            archive_as_trace(conn, row, now)
        else:
            conn.execute(
                "UPDATE entries SET status='archived', archived_at=?,"
                " review_reason=NULL, review_reason_code=NULL, updated_at=?"
                " WHERE id=?", (now, now, row["id"]))
    return len(rows)


def _drop_expired_reviews(conn, now):
    """pending_review 超 14 天 → 物理删除（行+证据链）并写 review_history 留痕。"""
    rows = conn.execute(
        f"SELECT * FROM entries WHERE {_ALIVE} AND status='pending_review'"
        "   AND CASE WHEN variant='snapshot' THEN julianday(updated_at)"
        "            ELSE julianday(created_at) END"
        "       < julianday(?) - 14", (now,)).fetchall()
    _physically_drop(conn, rows, require_statuses=("pending_review",))
    for r in rows:
        conn.execute(
            "INSERT INTO review_history (entry_id, user_source, user_id, decision, actor,"
            " ts, note, entry_version) VALUES (?, ?, ?, 'expired', 'audit', ?, NULL, ?)",
            (r["id"], r["user_source"], r["user_id"], now, r["updated_at"]))
    return len(rows)


def _open_merge_tasks(conn, taxonomy, now, threshold: int) -> int:
    """taboo 存活条数超阈值的用户 → 幂等建 open 归并任务，附自由 topic 提案。

    任务粒度 = 用户（全量汇总），与装配侧 merge_task 同阈值同语义；
    已存在 open 任务只刷新计数与提案，不重置 created_at。不做任何 entries 改动：
    实际归并走 review.decision(topic=...) 人工确认。
    """
    dim = taxonomy.dimensions.get("taboo")
    allowed = set(getattr(dim, "topics", None) or []) if dim else set()
    rows = conn.execute(
        "SELECT user_source, user_id, COUNT(*) AS n,"
        " GROUP_CONCAT(DISTINCT topic) AS topics"
        f" FROM entries WHERE {_ALIVE} AND dimension='taboo'"
        " AND status IN ('active','degraded') AND variant IN ('normal','conflict')"
        " GROUP BY user_source, user_id").fetchall()
    per_user: dict[tuple[str, str], dict] = {}
    for r in rows:
        bucket = per_user.setdefault(
            (r["user_source"], r["user_id"]), {"count": 0, "free": set()})
        bucket["count"] += r["n"]
        for t in (r["topics"] or "").split(","):
            if t and t not in allowed:
                bucket["free"].add(t)
    detail = conn.execute(
        "SELECT user_source, user_id, topic, COUNT(*) AS n"
        f" FROM entries WHERE {_ALIVE} AND dimension='taboo'"
        " AND status IN ('active','degraded') AND variant IN ('normal','conflict')"
        " GROUP BY user_source, user_id, topic").fetchall()
    for r in detail:
        bucket = per_user.setdefault(
            (r["user_source"], r["user_id"]), {"count": 0, "free": set()})
        bucket.setdefault("topic_counts", {})[r["topic"]] = r["n"]
    opened = 0
    for (us, uid), b in per_user.items():
        if b["count"] <= threshold:
            continue
        proposal = json.dumps(
            {"taboo_count": b["count"], "free_topics": sorted(b["free"]),
             "allowed_topics": sorted(allowed),
             "topic_counts": dict(sorted(b.get("topic_counts", {}).items()))},
            ensure_ascii=False)
        conn.execute(
            "INSERT OR IGNORE INTO merge_tasks"
            "(user_source, user_id, taboo_count, status, proposal_json,"
            " created_at, updated_at) VALUES (?, ?, ?, 'open', ?, ?, ?)",
            (us, uid, b["count"], proposal, now, now))
        conn.execute(
            "UPDATE merge_tasks SET taboo_count=?, proposal_json=?, updated_at=?"
            " WHERE user_source=? AND user_id=? AND status='open'",
            (b["count"], proposal, now, us, uid))
        opened += 1
    return opened
