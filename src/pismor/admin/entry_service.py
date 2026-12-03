"""管理后台条目校验：创建前校验原语、编辑前校验、键变更与关联数据同步。

调用方负责开启事务；本模块不 commit。条目四元组
(user_source,user_id,dimension,topic) 是主键，id 是派生的 mark，
编辑键时必须同步 sources / review_history / conflict_with / 澄清与向量。

校验原语（check_keys/check_taxonomy/check_content/check_safety/check_tombstone）
为创建与编辑两条路径共用；安全规则一律经 pipeline/safety.py（单一权威），
本模块不保留副本定义。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone

from pismor.core.schemas import _KEY_UNSAFE_CHARS
from pismor.pipeline.safety import (
    has_sensitive_detail,
    normalize_topic,
    quote_is_negated,
    scan_instruction,
    sensitive_cap,
)
from pismor.core import conflict_marks, review_reason
from pismor.core.lifecycle import (
    STATUSES, IllegalTransition, check_transition, is_tombstoned,
)
from pismor.pipeline import writer
from pismor.pipeline.conflict import judge_with_taboo


# 键字段长度上限（与 core/schemas.py 的 source/user_ref max_length 一致）
_KEY_MAX_LEN = 128


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


@dataclass
class FieldError:
    """字段级校验错误：field 是表单字段名，code 是稳定的机器可读码。"""
    field: str
    code: str
    message: str


@dataclass
class CheckResult:
    """check_entry_create 的结果；ok 只反映字段级硬错误，conflicts 由路由判 409。"""
    ok: bool
    errors: list[FieldError]
    warnings: list[str]
    conflicts: list[dict]           # {id, dimension, topic, status, summary, ...}
    normalized_topic: str


def resolve_keys(conn, user_source: str, user_id: str) -> tuple[str, str]:
    """定位用户键：原值优先，strip 兜底；tombstone 先于 entries。

    兼容两种存量：带空格的旧键用原值命中；strip 后的新键用兜底命中。
    两者都不存在时返回原值（写入口仍会 strip 后落库）。
    """
    pair = (user_source, user_id)
    stripped = ((user_source or "").strip(), (user_id or "").strip())
    if pair == stripped or not stripped[0] or not stripped[1]:
        return pair
    candidates = (pair, stripped)
    for cand in candidates:
        if is_tombstoned(conn, *cand):
            return cand
    for cand in candidates:
        row = conn.execute(
            "SELECT 1 FROM entries WHERE user_source=? AND user_id=? LIMIT 1", cand,
        ).fetchone()
        if row is not None:
            return cand
    return pair


def _entry_row(conn, *, user_source: str, user_id: str, entry_id: str):
    return conn.execute(
        "SELECT * FROM entries WHERE user_source=? AND user_id=? AND id=?",
        (user_source, user_id, entry_id),
    ).fetchone()


def check_keys(user_source: str, user_id: str) -> list[FieldError]:
    """结构键校验：空 → missing、超 128 字 → too_long、含控制字符 → unsafe_chars。

    一个键可同时产出多条错误（如既含控制字符又超长）；键含 \\x00-\\x1f/\\x7f
    会串号行键/向量键（用户串扰），必须硬拒。
    """
    errors: list[FieldError] = []
    for field, value in (("user_source", user_source), ("user_id", user_id)):
        text = value or ""
        if not text.strip():
            errors.append(FieldError(field, "missing", f"{field} 不能为空"))
            continue
        if len(text) > _KEY_MAX_LEN:
            errors.append(FieldError(field, "too_long", f"{field} 超过 128 字符"))
        if _KEY_UNSAFE_CHARS.search(text):
            errors.append(FieldError(field, "unsafe_chars", f"{field} 含控制字符"))
    return errors


def check_taxonomy(
    taxonomy, dimension: str, topic: str, *, allow_foreign: bool,
) -> tuple[str, list[FieldError], list[str]]:
    """维度与主题校验，返回 (归一后 topic, errors, warnings)。

    顺序固定：维度存在 → normalize_topic（别名归一并判词表，ValueError 即词表外）
    → disabled_topics → 长度 ≤128。allow_foreign=False（新建）时
    词表外/停用是硬错误；True（编辑）时降级为 warning——编辑只改存量
    条目，不能因词表演进堵死存量数据的修改路径。维度不存在始终是 error。
    """
    errors: list[FieldError] = []
    warnings: list[str] = []
    dimension = (dimension or "").strip()
    topic = (topic or "").strip()

    dim = taxonomy.dimensions.get(dimension)
    if dim is None:
        errors.append(FieldError("dimension", "missing", f"维度不存在: {dimension}"))
        return topic, errors, warnings

    try:
        normalized = normalize_topic(taxonomy, dimension, topic)
    except ValueError:
        normalized = topic
        if allow_foreign:
            warnings.append("主题不在当前词表中；本次只修改存量条目，不会新增主题")
        else:
            errors.append(FieldError("topic", "foreign", "主题不在词表中"))
    if normalized in (dim.disabled_topics or []):
        if allow_foreign:
            warnings.append("主题已停用；停用只阻止新条目，存量条目仍可编辑")
        else:
            errors.append(FieldError("topic", "disabled", "主题已停用，不能新建条目"))
    if len(normalized) > _KEY_MAX_LEN:
        message = "主题不能超过 128 字"
        if allow_foreign:
            warnings.append(message)
        else:
            errors.append(FieldError("topic", "too_long", message))
    return normalized, errors, warnings


def check_content(
    summary: str, body: str, quote: str | None, confidence: float,
    *, max_body: int = 200,
) -> list[FieldError]:
    """内容长度与置信度校验：summary 1..20、body 1..max_body、quote 1..500、confidence 0..1。

    max_body 默认 200（与手工录入的历史口径一致）；pipeline.max_body_chars 调大后
    由调用方传入 max(200, 配置值)，否则存量超长条目无法再编辑保存。
    quote=None 跳过该字段（编辑路径没有 quote）；错误顺序与编辑路径的
    历史错误顺序一致（置信度→摘要→正文）。
    """
    errors: list[FieldError] = []
    if not 0 <= confidence <= 1:
        errors.append(FieldError("confidence", "out_of_range", "置信度必须在 0 到 1 之间"))
    summary = (summary or "").strip()
    if not summary:
        errors.append(FieldError("summary", "missing", "摘要不能为空"))
    elif len(summary) > 20:
        errors.append(FieldError("summary", "too_long", "摘要不能超过 20 字"))
    body = (body or "").strip()
    if not body:
        errors.append(FieldError("body", "missing", "正文不能为空"))
    elif len(body) > max_body:
        errors.append(FieldError("body", "too_long", f"正文不能超过 {max_body} 字"))
    if quote is not None:
        quote = (quote or "").strip()
        if not quote:
            errors.append(FieldError("quote", "missing", "原话引用不能为空"))
        elif len(quote) > 500:
            errors.append(FieldError("quote", "too_long", "原话引用不能超过 500 字"))
    return errors


def check_safety(
    taxonomy, dimension: str, topic: str,
    summary: str, body: str, quote: str, *, scan_quote: bool = True,
) -> tuple[list[FieldError], list[str], float]:
    """安全规则校验，返回 (errors, warnings, cap)，cap = sensitive_cap(...) or 1.0。

    topic 须传归一后的 canonical（sensitive_cap 按 topic_overrides 的
    canonical key 查）。指令检测用拼接后的整体文本扫描：\\s* 可跨段吸收
    \\n，分段传参会漏掉跨边界命中。精确细节只在敏感主题（cap 非 None）下
    拒绝，与 extractor 同口径；quote 是用户原话，非敏感主题不应因措辞被拦。
    """
    errors: list[FieldError] = []
    warnings: list[str] = []

    # 编辑不改 quote，但存量 quote 可能已含历史文本：指令扫描只看本次可改的字段
    scanned = f"{body}\n{quote}\n{summary}" if scan_quote else f"{body}\n{summary}"
    if scan_instruction(scanned):
        errors.append(FieldError(
            "body", "instruction_detected", "内容包含指令注入意图，拒绝保存"))
    cap = sensitive_cap(taxonomy, dimension, topic)
    if cap is not None and has_sensitive_detail(body, quote):
        errors.append(FieldError(
            "body", "sensitive_detail",
            "敏感主题不得包含精确细节（门牌/楼栋/确诊/处方），请改为概括性描述"))
    if dimension == "taboo" and not quote_is_negated(quote):
        errors.append(FieldError(
            "quote", "quote_not_negated", "禁忌条目的原话必须包含否定词"))

    cap = cap or 1.0
    if cap < 1.0 and not any(e.code == "sensitive_detail" for e in errors):
        warnings.append(f"该主题为敏感主题：仅可保存概括性内容，置信度上限 {cap}")
    return errors, warnings, cap


def check_tombstone(conn, user_source: str, user_id: str) -> list[FieldError]:
    """用户墓碑检查（查询模式同 serving/audit.py）。"""
    if is_tombstoned(conn, user_source, user_id):
        return [FieldError("user_id", "user_deleted", "用户已删除，恢复后才能新建条目")]
    return []


def _conflict_columns() -> str:
    return "id, dimension, topic, status, summary, confidence, updated_at"


def find_same_key(
    conn, user_source: str, user_id: str, dimension: str, topic: str,
) -> dict | None:
    """同键规范行（normal 形态，不限状态）；归档行已转 trace，不再占用此键。"""
    row = conn.execute(
        f"SELECT {_conflict_columns()} FROM entries"
        " WHERE user_source=? AND user_id=? AND dimension=? AND topic=?"
        " AND variant='normal'",
        (user_source, user_id, dimension, topic),
    ).fetchone()
    return dict(row) if row else None


def find_conflicting_taboo(
    conn, user_source: str, user_id: str, candidate: dict, llm,
    *, strict: bool = True,
):
    """存活 taboo 中与候选语义互斥的第一条。

    同 topic / 近似 topic / canonical 不同名统一交给 ``pipeline.conflict`` 的
    LLM 批量判定；只有内容真正互斥才返回对端行。
    """
    return judge_with_taboo(
        conn, user_source, user_id, candidate, llm, strict=strict,
    )


def check_entry_create(
    conn, taxonomy, *, user_source, user_id, dimension, topic,
    summary, body, quote, confidence, max_body_chars: int = 200,
) -> CheckResult:
    """创建前校验（纯本地：无 LLM、不查近似 taboo/近邻——那些在 create_entry 做）。

    组装顺序即 Global Constraints：键 → 词表(硬拒) → 内容 → 安全
    → tombstone → 同键；归一后 topic 用于同键判定并回传给调用方。
    """
    errors: list[FieldError] = []
    warnings: list[str] = []
    dimension = (dimension or "").strip()
    topic = (topic or "").strip()
    summary = (summary or "").strip()
    body = (body or "").strip()
    quote = (quote or "").strip()

    errors.extend(check_keys(user_source, user_id))
    normalized_topic, topic_errors, topic_warnings = check_taxonomy(
        taxonomy, dimension, topic, allow_foreign=False,
    )
    errors.extend(topic_errors)
    warnings.extend(topic_warnings)
    errors.extend(check_content(
        summary, body, quote, confidence, max_body=max(200, max_body_chars),
    ))
    safety_errors, safety_warnings, _cap = check_safety(
        taxonomy, dimension, normalized_topic, summary, body, quote,
    )
    errors.extend(safety_errors)
    warnings.extend(safety_warnings)
    errors.extend(check_tombstone(conn, user_source, user_id))
    conflict = find_same_key(conn, user_source, user_id, dimension, normalized_topic)
    conflicts = [conflict] if conflict else []

    return CheckResult(
        ok=not errors,
        errors=errors,
        warnings=warnings,
        conflicts=conflicts,
        normalized_topic=normalized_topic,
    )


def check_entry_edit(
    conn,
    taxonomy,
    *,
    user_source: str,
    user_id: str,
    entry_id: str,
    new_dimension: str,
    new_topic: str,
    confidence: float,
    status: str,
    summary: str,
    body: str,
    degraded_reason: str | None = None,
    expected_version: str | None = None,
    max_body_chars: int = 200,
    llm=None,
) -> dict:
    errors: list[str] = []
    codes: list[str] = []
    warnings: list[str] = []
    conflicts: list[dict] = []

    row = _entry_row(
        conn, user_source=user_source, user_id=user_id,
        entry_id=entry_id,
    )
    if row is None:
        return {
            "ok": False,
            "errors": ["条目不存在或已被删除"],
            "codes": ["not_found"],
            "warnings": [],
            "conflicts": [],
        }
    if is_tombstoned(conn, user_source, user_id):
        return {
            "ok": False,
            "errors": ["用户已删除，恢复后才能编辑条目"],
            "codes": ["user_deleted"],
            "warnings": [],
            "conflicts": [],
        }
    if expected_version is not None and row["updated_at"] != expected_version:
        return {
            "ok": False,
            "errors": ["条目已变化，请刷新后重试"],
            "codes": ["stale"],
            "warnings": [],
            "conflicts": [],
        }

    new_dimension = (new_dimension or "").strip()
    new_topic = (new_topic or "").strip()
    summary = (summary or "").strip()
    body = (body or "").strip()
    key_changed = (new_dimension, new_topic) != (row["dimension"], row["topic"])

    if status not in STATUSES:
        errors.append(f"未知状态: {status}")
        codes.append("unknown_status")
    # 组装校验原语；编辑无 quote 输入（None 跳过）。词表外/停用只在键未变时降级为
    # warning（存量兼容）；改键等同于新建，必须过词表硬校验。
    content_errors = check_content(
        summary, body, None, confidence, max_body=max(200, max_body_chars),
    )
    errors.extend(fe.message for fe in content_errors)
    codes.extend(fe.code for fe in content_errors)
    # 观察区行（variant='orphan'）原地改正文时跳过主题白名单；要改主题就同时改成 active。
    retaining_orphan = (
        row["variant"] == writer.VARIANT_ORPHAN
        and status == "orphan_topic"
        and new_dimension == row["dimension"]
    )
    if retaining_orphan:
        topic_errors, topic_warnings = [], []
        if new_topic != row["topic"]:
            topic_errors.append(FieldError(
                "topic", "orphan_topic_topic_change",
                "观察区条目不能直接改主题；请改为启用并归入词表维度"))
    else:
        # 观察区转正式形态时键必须过白名单，避免只改状态就绕过词表。
        allow_foreign = not key_changed and not (
            row["variant"] == writer.VARIANT_ORPHAN
            and status in ("active", "degraded"))
        new_topic, topic_errors, topic_warnings = check_taxonomy(
            taxonomy, new_dimension, new_topic, allow_foreign=allow_foreign,
        )
    errors.extend(fe.message for fe in topic_errors)
    codes.extend(fe.code for fe in topic_errors)
    warnings.extend(topic_warnings)
    # 安全规则与创建同源（审查 #7）：编辑改正文同样可能写入敏感细节/注入指令。
    # taboo 维度取该条目最近一条来源引文判否定式，其余维度不扫 quote。
    if new_dimension == "taboo":
        source_row = conn.execute(
            "SELECT quote FROM sources WHERE user_source=? AND user_id=? AND entry_id=?"
            " ORDER BY rowid DESC LIMIT 1",
            (user_source, user_id, entry_id),
        ).fetchone()
        source_quote = (source_row["quote"] or "") if source_row else ""
    else:
        source_quote = ""
    safety_errors, safety_warnings, cap = check_safety(
        taxonomy, new_dimension, new_topic, summary, body, source_quote,
        scan_quote=False,
    )
    errors.extend(fe.message for fe in safety_errors)
    codes.extend(fe.code for fe in safety_errors)
    warnings.extend(safety_warnings)
    # 敏感主题置信度上限与创建一致；返回实际写入值，避免预检/提交结果不一致
    confidence = min(confidence, cap)
    if status == "degraded" and not (degraded_reason or "").strip():
        warnings.append("状态为降级但未填写降级原因")

    # 观察区行必须保留 topic_new：普通条目手工改成 orphan_topic 后既不会被日批
    # 聚合，也不召回、不进复核，会成为永久滞留的僵尸行。
    if status == "orphan_topic":
        keeps_topic_new = new_topic == row["topic"]
        resulting_topic_new = row["topic_new"] if keeps_topic_new else None
        if not resulting_topic_new:
            errors.append("观察区条目必须保留待确认主题；普通条目不能手工设为观察区")
            codes.append("orphan_topic_missing_topic_new")
    # conflict 副本只能停留 active/degraded/archived；转 pending_review 会撞
    # entries 组合触发器，这里提前给出可读错误而不是 500。
    if status == "pending_review" and row["variant"] == "conflict":
        errors.append("冲突副本不能直接转入待复核，请先处理冲突或改选其他状态")
        codes.append("conflict_to_pending_review")

    # 编辑改键命中存活 taboo：与新建同规则降级，不硬拒（人工仍可覆盖）
    taboo_conflict = None
    predicted_status = None
    if key_changed and status != "archived" and new_dimension != "taboo":
        source_quote = conn.execute(
            "SELECT quote FROM sources WHERE user_source=? AND user_id=? AND entry_id=?"
            " ORDER BY rowid DESC LIMIT 1",
            (user_source, user_id, entry_id),
        ).fetchone()
        candidate = {
            "dimension": new_dimension,
            "topic": new_topic,
            "summary": summary,
            "body": body,
            "quote": (source_quote["quote"] if source_quote else "") or "（编辑）",
        }
        taboo = find_conflicting_taboo(
            conn, user_source, user_id, candidate, llm, strict=True,
        )
        if taboo is not None:
            taboo_conflict = {"id": taboo.id, "topic": taboo.topic}
            predicted_status = "degraded"
            confidence = confidence * 0.8
            warnings.append("命中禁忌冲突，将按降级状态保存（置信度 ×0.8）")

    if not errors:
        rows = conn.execute(
            "SELECT id, dimension, topic, status, summary FROM entries"
            " WHERE user_source=? AND user_id=? AND dimension=? AND topic=?"
            " AND variant='normal' AND id<>?",
            (
                user_source, user_id, new_dimension, new_topic, entry_id,
            ),
        ).fetchall()
        conflicts = [dict(item) for item in rows]

    return {
        "ok": not errors and not conflicts,
        "errors": errors,
        "codes": codes,
        "warnings": warnings,
        "conflicts": conflicts,
        # 归一后的 canonical topic：写库必须用它，否则别名主题按原文落盘
        "topic": new_topic,
        "confidence": confidence,
        "predicted_status": predicted_status,
        "taboo_conflict": taboo_conflict,
    }


def apply_entry_edit(
    conn,
    taxonomy,
    *,
    user_source: str,
    user_id: str,
    entry_id: str,
    expected_version: str,
    new_dimension: str,
    new_topic: str,
    confidence: float,
    status: str,
    summary: str,
    body: str,
    degraded_reason: str | None = None,
    vector: list[float] | None = None,
    vector_requested: bool = False,
    max_body_chars: int = 200,
    llm=None,
) -> dict:
    checked = check_entry_edit(
        conn, taxonomy,
        user_source=user_source, user_id=user_id, entry_id=entry_id,
        new_dimension=new_dimension, new_topic=new_topic,
        confidence=confidence, status=status, summary=summary, body=body,
        degraded_reason=degraded_reason, expected_version=expected_version,
        max_body_chars=max_body_chars, llm=llm,
    )
    if not checked["ok"]:
        return {
            **checked,
            "stale": "stale" in checked.get("codes", []),
            "id": None,
            "updated_at": None,
        }

    row = _entry_row(
        conn, user_source=user_source, user_id=user_id,
        entry_id=entry_id,
    )
    if row is None:
        return {
            "ok": False, "errors": ["条目不存在或已被删除"], "warnings": [],
            "conflicts": [], "stale": False, "id": None, "updated_at": None,
        }

    try:
        check_transition("manual", row["status"], status)
    except IllegalTransition as exc:
        return {
            "ok": False, "errors": [str(exc)], "warnings": [],
            "conflicts": [], "stale": False, "id": None, "updated_at": None,
        }

    new_dimension = (new_dimension or "").strip()
    new_topic = (checked.get("topic") or new_topic or "").strip()
    # check_entry_edit 已把敏感主题的置信度压到 cap，写库必须用归一值
    confidence = checked.get("confidence", confidence)
    taboo_conflict = checked.get("taboo_conflict")
    now = utcnow()
    archived_at = row["archived_at"]
    if status == "archived":
        archived_at = archived_at or now
    else:
        archived_at = None
    superseded_by = row["superseded_by"] if status == "archived" else None
    variant, variant_seq = row["variant"], row["variant_seq"]
    reason = (degraded_reason or "").strip() or None
    key_changed = (new_dimension, new_topic) != (row["dimension"], row["topic"])
    if status == "archived" and variant in (
        writer.VARIANT_NORMAL, writer.VARIANT_SNAPSHOT, writer.VARIANT_ORPHAN,
    ):
        # 归档必为 trace：normal 让出唯一槽位；snapshot 离开 pending；orphan 离开观察区。
        variant = writer.VARIANT_TRACE
        variant_seq = writer._next_variant_seq(
            conn, user_source, user_id, new_dimension, new_topic, variant)
        reason = "superseded"
    elif status != "archived" and variant == writer.VARIANT_TRACE:
        # 归档统一为 trace 形态：编辑恢复时改回规范行，否则触发
        # trg_entries_combo（trace 必 archived）；同键已有 normal 行时
        # check_entry_edit 已用 conflicts 拦下（ok=False），不会撞唯一键。
        variant, variant_seq = (
            (writer.VARIANT_ORPHAN, 0) if status == "orphan_topic"
            else (writer.VARIANT_NORMAL, 0))
    elif status != "pending_review" and variant == writer.VARIANT_SNAPSHOT:
        # 快照离开复核队列必须先归一回规范行，否则违反 snapshot→pending 约束。
        variant, variant_seq = writer.VARIANT_NORMAL, 0
    elif variant == writer.VARIANT_ORPHAN and status in ("active", "degraded"):
        # 手动转正：形态必须一起离开观察区，否则触发器拒绝组合。
        variant, variant_seq = writer.VARIANT_NORMAL, 0
    elif variant == writer.VARIANT_NORMAL and status == "orphan_topic":
        # 普通行手工设观察区：形态同步改 orphan，保留 topic_new。
        variant, variant_seq = writer.VARIANT_ORPHAN, 0
    if key_changed and variant != writer.VARIANT_NORMAL:
        # 目标键可能已有同形态同序号：主行先按目标 MAX+1 重排，兄弟行随后跟随
        variant_seq = writer._next_variant_seq(
            conn, user_source, user_id, new_dimension, new_topic, variant)
    # 改键命中 taboo：与新建同规则降级为 conflict 变体；人工仍可保存到该主题
    if taboo_conflict is not None and status != "archived":
        status = "degraded"
        variant = writer.VARIANT_CONFLICT
        variant_seq = writer._next_variant_seq(
            conn, user_source, user_id, new_dimension, new_topic, variant)
        reason = "conflict_lost"

    # orphan_topic 的 topic_new 是观察区待确认主题：只改正文/摘要时不得静默清空（审查 #8）
    keep_topic_new = status == "orphan_topic" and new_topic == row["topic"]
    conflict_with = (
        [taboo_conflict["id"]] if taboo_conflict is not None else None
    )
    if status == "pending_review":
        if row["status"] == "pending_review" and row["review_reason_code"]:
            review_reason_code, review_reason_text = (
                row["review_reason_code"], row["review_reason"])
        else:
            review_reason_code, review_reason_text = review_reason.build(
                review_reason.MANUAL)
    else:
        review_reason_code, review_reason_text = None, None
    current = conn.execute(
        "UPDATE entries SET dimension=?, topic=?, confidence=?,"
        " status=?, body=?, summary=?, degraded_reason=?, archived_at=?,"
        " superseded_by=?,"
        " topic_new=CASE WHEN ? THEN topic_new ELSE NULL END,"
        " conflict_with=CASE WHEN ? THEN ? ELSE conflict_with END,"
        " variant=?, variant_seq=?, review_reason=?, review_reason_code=?, updated_at=?"
        " WHERE user_source=? AND user_id=? AND id=? AND updated_at=?",
        (
            new_dimension, new_topic, confidence, status,
            body.strip(), summary.strip(), reason,
            archived_at, superseded_by,
            1 if keep_topic_new else 0,
            1 if conflict_with is not None else 0,
            conflict_marks.encode(conflict_with) if conflict_with is not None else None,
            variant, variant_seq, review_reason_text, review_reason_code, now,
            user_source, user_id, entry_id, expected_version,
        ),
    )
    if current.rowcount == 0:
        return {
            "ok": False, "errors": ["条目已变化，请刷新后重试"], "warnings": [],
            "conflicts": [], "stale": True, "id": None, "updated_at": None,
        }

    if taboo_conflict is not None:
        # 反向登记：让 taboo 行也指向本条，保持冲突对双向可解析
        taboo_row = conn.execute(
            "SELECT id, conflict_with FROM entries"
            " WHERE user_source=? AND user_id=? AND id=?",
            (user_source, user_id, taboo_conflict["id"]),
        ).fetchone()
        if taboo_row is not None:
            writer._append_conflict_mark(conn, taboo_row, entry_id)

    if row["status"] == "archived" and status != "archived":
        # 取消归档：其他行的 superseded_by 指向本行会让它们永远像"被取代"（审查 #12）
        conn.execute(
            "UPDATE entries SET superseded_by=NULL, updated_at=?"
            " WHERE user_source=? AND user_id=? AND superseded_by=? AND id<>?",
            (now, user_source, user_id, entry_id, entry_id),
        )

    # 同键全部变体跟随改键，seq 按目标 MAX+1 重排；id 稳定，引用无需迁移
    writer.rekey_topic(
        conn, user_source, user_id,
        row["dimension"], row["topic"], new_dimension, new_topic, now,
        exclude_id=entry_id,
    )

    vector_state = writer.sync_entry_vector(
        conn, user_source=user_source, user_id=user_id, entry_id=entry_id,
        old_body=row["body"], new_body=body.strip(),
        vector=vector, vector_requested=vector_requested,
    )
    warnings = list(checked["warnings"])
    if vector_state == "replaced":
        warnings.append("正文已更新，向量已重建")
    elif vector_state == "dropped":
        if vector_requested:
            warnings.append("正文已更新，嵌入服务不可用，该条目已退出向量召回")
        else:
            warnings.append("正文已更新，嵌入未启用，旧向量已移除")

    return {
        "ok": True,
        "errors": [],
        "warnings": warnings,
        "conflicts": [],
        "stale": False,
        "id": entry_id,
        "dimension": new_dimension,
        "topic": new_topic,
        "status": status,
        "confidence": confidence,
        "updated_at": now,
    }


# ---------------------------------------------------------------------------
# 手工录入创建（admin manual entry）
# ---------------------------------------------------------------------------

# check_entry_create 错误中直接映射 SafetyRejectedError 的安全码（422）；
# user_deleted 映射 UserDeletedError（409）；其余为字段级错误（400）。
_SAFETY_REJECT_CODES = frozenset({
    "instruction_detected", "sensitive_detail", "quote_not_negated",
})

# 向量化失败告警（brief 固定文案）
_VECTOR_FAILED_WARNING = (
    "记忆已保存但向量化失败，语义召回可能找不到它；可编辑正文触发重新向量化"
)


class EntryExistsError(Exception):
    """同键条目已存在（含 archived）→ 路由 409；existing 为 7 列冲突行。"""

    def __init__(self, existing: dict, message: str = "相同主题的条目已存在"):
        super().__init__(message)
        self.existing = existing
        self.message = message


class UserDeletedError(Exception):
    """用户已删除（墓碑未恢复）→ 路由 409。"""


class SafetyRejectedError(Exception):
    """安全规则拒绝或写入被拒 → 路由 422；errors 为 FieldError 列表。"""

    def __init__(self, errors: list[FieldError]):
        super().__init__("; ".join(e.message for e in errors) or "safety rejected")
        self.errors = errors


def create_entry(conn, taxonomy, *, user_source, user_id, dimension, topic,
                 summary, body, quote, confidence, origin_ref, embedder, llm,
                 now, max_body_chars: int = 200) -> dict:
    """手工录入创建：校验 → 冲突决策 → 单动作落库 → 回读实际行。

    返回 {ok, id, dimension, topic(归一后 canonical), status, confidence,
    warnings, conflicts, errors}。ok=False 时 errors 为字段级 FieldError
    （路由 400），条目未写；同键抛 EntryExistsError、墓碑抛 UserDeletedError、
    安全拒绝抛 SafetyRejectedError、近邻检查 LLM 不可用抛 LlmUnavailable，
    均由路由映射状态码并留痕。调用方负责 audit（本函数不审计、不 commit
    之外的连接操作——apply_actions 自带事务）。

    冲突决策：``pipeline.conflict.judge_with_taboo`` 收集对端维度全部 active 规范行
    （同 topic / 近似 / canonical 不同名一视同仁），批量一次 LLM 判内容是否互斥；
    互斥 → CONFLICT(对端键)，否则 ADD。同 topic 不再自动降级。
    """
    # 键先归一：校验内部会 strip，但查重与落库必须用同一份值，否则
    # " preference " 能建出第二行并绕过 taboo 恒胜比较。
    user_source = (user_source or "").strip()
    user_id = (user_id or "").strip()
    dimension = (dimension or "").strip()
    checked = check_entry_create(
        conn, taxonomy,
        user_source=user_source, user_id=user_id, dimension=dimension,
        topic=topic, summary=summary, body=body, quote=quote,
        confidence=confidence, max_body_chars=max_body_chars,
    )
    normalized = checked.normalized_topic

    safety_errors = [e for e in checked.errors if e.code in _SAFETY_REJECT_CODES]
    if safety_errors:
        raise SafetyRejectedError(safety_errors)
    if any(e.code == "user_deleted" for e in checked.errors):
        raise UserDeletedError("用户已删除，恢复后才能新建条目")
    if checked.errors:
        # 其余字段级错误：条目未写，交路由 400
        return {"ok": False, "id": None, "dimension": dimension,
                "topic": normalized, "status": None, "confidence": None,
                "warnings": checked.warnings, "conflicts": [],
                "errors": checked.errors}

    dim_obj = taxonomy.dimensions.get(dimension)
    multi = bool(dim_obj and normalized in dim_obj.topics and dim_obj.is_multi(normalized))
    existing = find_same_key(conn, user_source, user_id, dimension, normalized)
    if existing is not None:
        if not multi:
            # 归档行已转 trace，不占 normal 槽位；此处只剩活着的规范行
            raise EntryExistsError(existing)
        from pismor.pipeline.similarity import is_same_fact

        rows = conn.execute(
            "SELECT id, dimension, topic, status, summary, confidence, updated_at, body"
            " FROM entries WHERE user_source=? AND user_id=? AND dimension=? AND topic=?"
            " AND variant='normal'",
            (user_source, user_id, dimension, normalized)).fetchall()
        duplicate = next(
            (row for row in rows if is_same_fact(row["body"], body)), None)
        if duplicate is not None:
            raise EntryExistsError({k: duplicate[k] for k in (
                "id", "dimension", "topic", "status", "summary", "confidence",
                "updated_at")})
    max_rowid = conn.execute(
        "SELECT COALESCE(MAX(rowid), 0) FROM entries"
        " WHERE user_source=? AND user_id=? AND dimension=? AND topic=?",
        (user_source, user_id, dimension, normalized)).fetchone()[0]

    candidate = {
        "dimension": dimension,
        "topic": normalized,
        "summary": (summary or "").strip(),
        "body": (body or "").strip(),
        "quote": (quote or "").strip(),
        "confidence": float(confidence),
        "kind": "explicit",  # 手工录入按显式证据，避开 inferred_cap 0.8
    }
    target = find_conflicting_taboo(
        conn, user_source, user_id, candidate, llm, strict=True,
    )
    if target is not None:
        action = {"op": "CONFLICT", "candidate": candidate,
                  "target": (target.dimension, target.topic)}
    else:
        action = {"op": "ADD", "candidate": candidate}

    # 敏感主题置信上限（按归一后 canonical topic 查 topic_overrides）
    candidate["confidence"] = min(
        float(confidence), sensitive_cap(taxonomy, dimension, normalized) or 1.0)

    try:
        applied = writer.apply_actions(conn, user_source, user_id, [action],
                                       embedder, "admin_manual", origin_ref, now,
                                       llm=llm, preflight=False)
    except sqlite3.IntegrityError:
        # 并发同键竞态：另一请求在本请求 find_same_key 之后先落库同一四元组。
        # 重新查询给 409 带上 existing；条目未重复写入。
        winner = find_same_key(conn, user_source, user_id, dimension, normalized)
        raise EntryExistsError(winner or {}) from None
    if not applied:
        raise SafetyRejectedError([FieldError(
            "body", "write_rejected", "条目未能写入：缺少原话引用，无法保存")])

    # fetch_final：优先取本次新写入的行（同主题多值时不能取任意规范行）
    row = conn.execute(
        "SELECT id, dimension, topic, status, confidence FROM entries"
        " WHERE user_source=? AND user_id=? AND dimension=? AND topic=?"
        " AND variant IN ('normal','conflict') AND rowid>?"
        " ORDER BY CASE variant WHEN 'normal' THEN 0 ELSE 1 END, variant_seq DESC"
        " LIMIT 1",
        (user_source, user_id, dimension, normalized, max_rowid),
    ).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT id, dimension, topic, status, confidence FROM entries"
            " WHERE user_source=? AND user_id=? AND dimension=? AND topic=?"
            " AND variant IN ('normal','conflict')"
            " ORDER BY CASE variant WHEN 'normal' THEN 0 ELSE 1 END, variant_seq DESC"
            " LIMIT 1",
            (user_source, user_id, dimension, normalized),
        ).fetchone()
    warnings = list(checked.warnings)
    conflicts: list[dict] = []
    if row is not None:
        if row["status"] == "degraded":
            warnings.append("记忆已保存，但与既有条目冲突，已降级并降低置信度")
        marks = conn.execute(
            "SELECT conflict_with FROM entries WHERE id=?", (row["id"],)
        ).fetchone()
        ids = conflict_marks.decode_or_empty(marks["conflict_with"] if marks else None)
        if ids:
            placeholders = ",".join("?" * len(ids))
            conflicts = [dict(r) for r in conn.execute(
                f"SELECT {_conflict_columns()} FROM entries"
                f" WHERE id IN ({placeholders})", ids)]
        if writer.entry_has_vector(conn, row["id"]) is False:
            # None（表未启用）不算故障，不告警；embeddings.entry_id 直接存 entries.id
            warnings.append(_VECTOR_FAILED_WARNING)

    return {
        "ok": row is not None,
        "id": row["id"] if row else None,
        "dimension": row["dimension"] if row else dimension,
        "topic": row["topic"] if row else normalized,
        "status": row["status"] if row else None,
        "confidence": row["confidence"] if row else None,
        "warnings": warnings,
        "conflicts": conflicts,
        "errors": [],
    }
