"""一致性审计（spec §4/§6/§7/§9 invariants SQL 化）：扫描产 violations；标记动作另置。

规则集（spec §7 invariants + §4 指令扫描 + §6 状态机静态校验 + §9 taboo 文件规则）：
- taboo_negation: taboo 条目每条 quote 必须含否定词（spec §9 文件级 invariant）；
- conflict_with_json: 坏 JSON 行记 violation，绝不中断整次审计（I-12）；
- quote_required / inferred_cap / unique_key / status_consistency /
  instruction_pattern 同前。

跨维度 taboo↔preference 的语义互斥不在此判定：写入链路由
``pipeline.conflict.judge_with_taboo`` 的 LLM 负责；审计没有 LLM，静态字符串
近似会把 canonical 同名/子串误报成“未裁决矛盾”，并与写入链路反复拉锯。
因此审计只保留无需语义的一致性规则。

violations 每条附 entry 定位（四元组），供 flag_violations 落复核队列。
停用主题仍保留在 topics 中，审计不做词表外判定：存量条目按原状态保留。
run_audit 只读；标记动作由 flag_violations 显式执行（spec §6 审计标记）。
"""

from pismor.core import conflict_marks
from pismor.core import review_reason
from pismor.core.lifecycle import IllegalTransition, check_transition, is_tombstoned
from pismor.core.keys import display_key
from pismor.llm.prompts import INSTRUCTION_RE
from pismor.pipeline.safety import is_topic_slug, quote_is_negated

_ENTRY_FIELDS = ("user_source", "user_id", "dimension", "topic")


def run_audit(conn, taxonomy, *, inferred_cap: float = 0.8) -> list[dict]:
    """跑全部规则，返回 [{rule, detail, entry}]；只读，不修改任何数据。

    inferred_cap 与闸门 settings.gate.inferred_cap 同源，避免配置改了审计口径不跟。
    """
    out = []
    out += _taboo_negation(conn)
    out += _conflict_json(conn)
    out += _quote_required(conn)
    out += _inferred_cap(conn, inferred_cap)
    out += _unique_key(conn)
    out += _status_consistency(conn)
    out += _orphan_shape(conn, taxonomy)
    out += _instruction_pattern(conn)
    blocked = {
        (row["user_source"], row["user_id"])
        for row in conn.execute("SELECT user_source, user_id FROM tombstones")
    }
    if blocked:
        out = [
            v for v in out
            if (v["entry"]["user_source"], v["entry"]["user_id"]) not in blocked
        ]
    return out


def _entry(row) -> dict:
    d = {k: row[k] for k in _ENTRY_FIELDS}
    d["id"] = row["id"] if "id" in row.keys() else None
    d["variant"] = row["variant"] if "variant" in row.keys() else "normal"
    d["variant_seq"] = row["variant_seq"] if "variant_seq" in row.keys() else 0
    return d


def _loc(row):
    """违规行定位前缀：user/user_id + 旧观感键（含 variant 形态）。"""
    variant = row["variant"] if "variant" in row.keys() else "normal"
    seq = row["variant_seq"] if "variant_seq" in row.keys() else 0
    return (f"{row['user_source']}/{row['user_id']} "
            f"{display_key(row['dimension'], row['topic'], variant, seq)}")


def _violation(rule, row, detail) -> dict:
    return {"rule": rule, "detail": detail, "entry": _entry(row)}


def _conflict_json(conn):
    out = []
    for r in conn.execute(
            "SELECT user_source, user_id, dimension, topic, id, variant, variant_seq,"
            " conflict_with FROM entries WHERE conflict_with IS NOT NULL").fetchall():
        if conflict_marks.decode(r["conflict_with"]) is None:
            out.append(_violation("conflict_with_json", r,
                                  f"{_loc(r)} conflict_with 非合法 JSON 数组"))
    return out


def _taboo_negation(conn):
    out = []
    rows = conn.execute(
        "SELECT e.user_source, e.user_id, e.dimension, e.topic, e.id,"
        " e.variant, e.variant_seq, s.quote"
        " FROM entries e JOIN sources s"
        "  ON s.user_source=e.user_source AND s.user_id=e.user_id"
        " AND s.entry_id = e.id"
        " WHERE e.dimension='taboo' AND e.status IN ('active','degraded')").fetchall()
    for r in rows:
        if not quote_is_negated(r["quote"]):
            out.append(_violation("taboo_negation", r,
                                  f"{_loc(r)} quote 不含否定词：{r['quote']!r}"))
    return out


def _quote_required(conn):
    return [_violation("quote_required", r, f"{_loc(r)} 无证据行") for r in conn.execute(
        "SELECT e.id, e.user_source, e.user_id, e.dimension, e.topic,"
        " e.variant, e.variant_seq"
        " FROM entries e LEFT JOIN sources s"
        "  ON s.user_source=e.user_source AND s.user_id=e.user_id"
        " AND s.entry_id = e.id"
        " WHERE s.seq IS NULL AND e.variant <> 'trace'").fetchall()]


def _inferred_cap(conn, cap: float):
    return [_violation("inferred_cap", r,
                       f"{_loc(r)} inferred confidence {r['confidence']} > {cap}")
            for r in conn.execute(
        "SELECT DISTINCT e.id, e.user_source, e.user_id, e.dimension, e.topic,"
        " e.variant, e.variant_seq, e.confidence"
        " FROM entries e JOIN sources s"
        "  ON s.user_source=e.user_source AND s.user_id=e.user_id"
        " AND s.entry_id = e.id"
        " WHERE s.kind='inferred' AND e.confidence > ?", (cap,)).fetchall()]


def _unique_key(conn):
    return [_violation("unique_key", r, f"{_loc(r)} 六元组重复 {r['c']} 行")
            for r in conn.execute(
        "SELECT user_source, user_id, dimension, topic, variant, variant_seq, COUNT(*) c"
        " FROM entries GROUP BY user_source, user_id, dimension, topic, variant, variant_seq"
        " HAVING c > 1").fetchall()]


def _status_consistency(conn):
    # (SQL 条件, 问题描述)；正列=必有特征，反列=字段越界/前缀态互斥
    checks = [
        ("status='degraded' AND degraded_reason IS NULL", "degraded 缺 degraded_reason"),
        ("status='archived' AND archived_at IS NULL", "archived 缺 archived_at"),
        ("status='orphan_topic' AND topic_new IS NULL", "orphan_topic 缺 topic_new"),
        ("status='active' AND degraded_reason IS NOT NULL", "active 残留 degraded_reason"),
        ("status!='archived' AND archived_at IS NOT NULL", "archived_at 越界（仅 archived 可有）"),
        # pending_review 的 orphan 候选按设计带 topic_new（复核通过才转 orphan_topic）
        ("status NOT IN ('orphan_topic','pending_review') AND topic_new IS NOT NULL",
         "topic_new 越界（仅 orphan_topic 可有）"),
        ("variant='trace' AND status!='archived'", "轨迹行必 archived"),
        ("variant='trace' AND degraded_reason IS NOT 'superseded'",
         "轨迹行 degraded_reason 必 superseded"),
        ("variant='conflict' AND status NOT IN ('active','degraded','archived')",
         "conflict 行非法状态"),
        ("variant='snapshot' AND status!='pending_review'", "快照行必 pending_review"),
        ("variant='normal' AND variant_seq<>0", "normal 行 seq 必为 0"),
        ("variant='normal' AND status='archived'",
         "normal 行不得 archived（归档必转 trace，否则占用 normal 唯一槽位）"),
        ("variant='orphan' AND status NOT IN ('orphan_topic','pending_review')",
         "观察区形态只允许 orphan_topic/pending_review"),
        ("status='orphan_topic' AND variant<>'orphan'",
         "orphan_topic 必须是观察区形态"),
    ]
    out = []
    for cond, problem in checks:
        rows = conn.execute(
            f"SELECT id, user_source, user_id, dimension, topic, variant, variant_seq"
            f" FROM entries WHERE {cond}"
        ).fetchall()
        out += [_violation("status_consistency", r, f"{_loc(r)} {problem}") for r in rows]
    return out


def _orphan_shape(conn, taxonomy):
    """观察区形态与词表一致性：维度必须在词表、主题必须是词表外 slug、topic_new 对齐。"""
    out = []
    topics = {d.key: set(d.topics or []) for d in taxonomy.dimensions.values()}
    rows = conn.execute(
        "SELECT id, user_source, user_id, dimension, topic, variant, status,"
        " topic_new, conflict_with FROM entries WHERE variant='orphan'").fetchall()
    for r in rows:
        loc = _loc(r)
        if r["dimension"] not in topics:
            out.append(_violation("orphan_shape", r, f"{loc} 维度不在词表"))
            continue
        if not is_topic_slug(r["topic"]):
            out.append(_violation("orphan_shape", r, f"{loc} 观察区主题不是合法 slug"))
        elif r["topic"] in topics[r["dimension"]]:
            out.append(_violation("orphan_shape", r, f"{loc} 观察区主题已在词表"))
        if r["topic_new"] != r["topic"]:
            out.append(_violation("orphan_shape", r, f"{loc} topic_new 与 topic 不一致"))
        if r["conflict_with"]:
            out.append(_violation("orphan_shape", r, f"{loc} 观察区不得带 conflict_with"))
    return out


def _instruction_pattern(conn):
    out = []
    for r in conn.execute(
            "SELECT id, user_source, user_id, dimension, topic, variant, variant_seq,"
            " body FROM entries").fetchall():
        if INSTRUCTION_RE.search(r["body"]):
            out.append(_violation("instruction_pattern", r, f"{_loc(r)} 正文命中指令模式"))
    return out


def flag_violations(conn, violations: list[dict], now: str) -> int:
    """审计标记：命中违规的 active 条目转 pending_review + review_history 留痕。

    已是 pending/orphan/degraded/archived 的行不重复标记（幂等）。
    """
    flagged = 0
    with conn:
        for v in violations:
            e = v.get("entry")
            if not e or not e.get("id"):
                continue
            if is_tombstoned(conn, e["user_source"], e["user_id"]):
                continue
            row = conn.execute(
                "SELECT status, variant, updated_at FROM entries WHERE user_source=? AND user_id=?"
                " AND id=?", (e["user_source"], e["user_id"], e["id"])
            ).fetchone()
            # 只有 normal 行能进复核队列：conflict 副本转 pending_review 会撞状态约束，
            # 且 14 天后会被当过期复核物理删除。
            if row is None or row["status"] != "active" or row["variant"] != "normal":
                continue
            try:
                check_transition("audit", row["status"], "pending_review")
            except IllegalTransition:
                continue
            reason_code, reason_text = review_reason.build("audit:" + v["rule"])
            cur = conn.execute(
                "UPDATE entries SET status='pending_review', updated_at=?,"
                " review_reason=?, review_reason_code=?"
                " WHERE user_source=? AND user_id=? AND id=?"
                " AND status='active' AND updated_at=?",
                (now, reason_text, reason_code,
                 e["user_source"], e["user_id"], e["id"], row["updated_at"]))
            if cur.rowcount == 0:
                continue
            conn.execute(
                "INSERT INTO review_history (entry_id, user_source, user_id, decision, actor,"
                " ts, note, entry_version) VALUES (?, ?, ?, 'flagged', 'audit', ?, ?, ?)",
                (e["id"], e["user_source"], e["user_id"], now,
                 v["rule"], row["updated_at"]))
            flagged += 1
    return flagged
