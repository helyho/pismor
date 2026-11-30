"""跨维度语义互斥判定（taboo ↔ preference）。

单一判定核心：admin 手工录入与管线写入共用，避免两套字符串/LLM 口径分叉。

候选
----
对端维度（taboo↔preference）的 active 规范行 + 同批未落库候选。
不做 canonical 过滤：不同名 canonical 也交给 LLM，词表名只用于排序，
不再作为“同主题”的唯一证据。

判定
----
- 批量一次 LLM（每批最多 ``_BATCH_SIZE`` 条），返回按相关度排序的第一条互斥候选；
- 排序：同 topic → ``topics_near`` → 其余，保证最强的冲突优先被采用；
- LLM 指认多个目标时只取第一条，其余记日志（``_conflict`` 是单目标契约）。

LLM 不可用
----------
- ``strict=True``（admin 手工录入/编辑/预检）→ raise ``LlmUnavailable``，拒绝写入；
- ``strict=False``（管线/日批写入）→ 退化为现状：同 topic 直接恒胜，
  ``topics_near`` 命中视为冲突；其余候选不判冲突。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from pismor.llm.prompts import NEIGHBOR_BATCH_SYSTEM, NEIGHBOR_BATCH_USER
from pismor.pipeline.safety import topics_near

logger = logging.getLogger("mem.conflict")

NEIGHBOR_BATCH_SCHEMA = {
    "name": "neighbor_conflict_batch",
    "schema": {
        "type": "object",
        "properties": {
            "conflicting": {
                "type": "array",
                "items": {"type": "string"},
            },
            "reason": {"type": "string"},
        },
        "required": ["conflicting"],
    },
}

# 跨维度比对配对（taboo↔preference）；其余维度不参与互斥判定
_NEIGHBOR_PAIRS = {"taboo": ("preference",), "preference": ("taboo",)}
_BATCH_SIZE = 8
_CANDIDATE_LIMIT = 32


class LlmUnavailable(RuntimeError):
    """strict 模式下语义互斥检测无法执行（LLM 缺失或调用失败）。"""


@dataclass(frozen=True)
class ConflictCandidate:
    """参与互斥判定的一条既有条目；同批候选 ``in_batch=True`` 且 id 为临时标记。"""

    id: str
    dimension: str
    topic: str
    body: str
    summary: str
    in_batch: bool = False


def _rank(topic: str, row: ConflictCandidate) -> tuple[int, str, str]:
    if row.topic == topic:
        return (0, row.dimension, row.topic)
    if topics_near(topic, row.topic):
        return (1, row.dimension, row.topic)
    return (2, row.dimension, row.topic)


def collect_candidates(
    conn,
    user_source: str,
    user_id: str,
    dimension: str,
    topic: str,
    *,
    batch: list[dict] | None = None,
) -> list[ConflictCandidate]:
    """收集对端维度候选：库内 active 规范行 + 同批未落库候选。

    同批候选只保留尚未出现在库内同 (dimension, topic) 的项，避免重复判定。
    """
    dims = _NEIGHBOR_PAIRS.get(dimension)
    if not dims:
        return []
    placeholders = ",".join("?" * len(dims))
    rows = conn.execute(
        "SELECT id, dimension, topic, body, summary FROM entries"
        " WHERE user_source=? AND user_id=? AND dimension IN ("
        + placeholders
        + ") AND status IN ('active','degraded') AND variant='normal' LIMIT ?",
        (user_source, user_id, *dims, _CANDIDATE_LIMIT),
    ).fetchall()
    out = [
        ConflictCandidate(
            id=row["id"],
            dimension=row["dimension"],
            topic=row["topic"],
            body=row["body"] or "",
            summary=row["summary"] or "",
        )
        for row in rows
    ]
    seen = {(row.dimension, row.topic) for row in out}
    for item in batch or []:
        if item.get("dimension") not in dims:
            continue
        key = (item.get("dimension"), item.get("topic"))
        if key in seen:
            continue
        seen.add(key)
        out.append(ConflictCandidate(
            id=f"batch:{key[0]}/{key[1]}",
            dimension=key[0],
            topic=key[1],
            body=item.get("body") or "",
            summary=item.get("summary") or "",
            in_batch=True,
        ))
    out.sort(key=lambda row: _rank(topic, row))
    return out


def _fallback(candidate: dict, rows: list[ConflictCandidate]) -> ConflictCandidate | None:
    """LLM 不可用的退化规则：同 topic 恒胜；``topics_near`` 命中视为冲突。"""
    topic = candidate.get("topic") or ""
    for row in rows:
        if row.topic == topic or topics_near(topic, row.topic):
            return row
    return None


def _ask_llm(llm, candidate: dict, rows: list[ConflictCandidate]) -> list[str]:
    """分批调用 LLM；返回命中的候选 id 列表（保持 rows 顺序）。"""
    hits: set[str] = set()
    new_label = f"{candidate.get('dimension')}/{candidate.get('topic')}"
    new_body = candidate.get("body") or ""
    for start in range(0, len(rows), _BATCH_SIZE):
        chunk = rows[start:start + _BATCH_SIZE]
        neighbors = "\n".join(
            f"- id={row.id} {row.dimension}/{row.topic}：{row.body}"
            for row in chunk
        )
        resolution = llm.chat_json(
            NEIGHBOR_BATCH_SYSTEM,
            NEIGHBOR_BATCH_USER.format(new_label=new_label, new_body=new_body,
                                       neighbors=neighbors),
            NEIGHBOR_BATCH_SCHEMA,
        )
        for value in resolution.get("conflicting") or []:
            hits.add(str(value))
    return [row.id for row in rows if row.id in hits]


def judge_mutex(
    candidate: dict,
    rows: list[ConflictCandidate],
    llm,
    *,
    strict: bool = False,
) -> ConflictCandidate | None:
    """批量判定候选与既有行是否互斥，返回排序最靠前的一条互斥目标。"""
    if not rows:
        return None
    if llm is None:
        if strict:
            raise LlmUnavailable("语义互斥检测需要 LLM 但未提供")
        return _fallback(candidate, rows)
    try:
        hits = _ask_llm(llm, candidate, rows)
    except LlmUnavailable:
        raise
    except Exception as exc:
        if strict:
            raise LlmUnavailable(f"语义互斥检测 LLM 调用失败：{exc}") from exc
        logger.warning("mutex judge failed; falling back to string rules: %s", exc)
        return _fallback(candidate, rows)
    if not hits:
        return None
    hit_set = set(hits)
    targets = [row for row in rows if row.id in hit_set]
    if len(targets) > 1:
        logger.info(
            "multiple mutex targets for %s/%s: %s; using %s",
            candidate.get("dimension"), candidate.get("topic"),
            [row.id for row in targets], targets[0].id,
        )
    return targets[0] if targets else None


def judge_with_taboo(
    conn,
    user_source: str,
    user_id: str,
    candidate: dict,
    llm,
    *,
    batch: list[dict] | None = None,
    strict: bool = False,
) -> ConflictCandidate | None:
    """组合入口：收集对端候选并做一次（分批）LLM 互斥判定。"""
    if not candidate.get("quote"):
        return None
    dimension = candidate.get("dimension")
    if dimension not in _NEIGHBOR_PAIRS:
        return None
    rows = collect_candidates(
        conn, user_source, user_id, dimension,
        candidate.get("topic") or "", batch=batch,
    )
    return judge_mutex(candidate, rows, llm, strict=strict)


def preflight_actions(
    conn,
    user_source: str,
    user_id: str,
    actions: list[dict],
    llm,
) -> dict[int, ConflictCandidate]:
    """事务外预判：为 ADD 的非 taboo 候选找互斥目标。

    返回 ``{action 下标: 互斥目标}``；同批 taboo 候选作为临时候选参与判定，
    这样一次抽取同时产出 taboo/preference 时也不会漏掉同批冲突。
    """
    batch = [
        action["candidate"]
        for action in actions
        if (action.get("candidate") or {}).get("dimension") == "taboo"
    ]
    out: dict[int, ConflictCandidate] = {}
    for index, action in enumerate(actions):
        if action.get("op") != "ADD":
            continue
        candidate = action.get("candidate") or {}
        if candidate.get("dimension") == "taboo":
            continue
        target = judge_with_taboo(
            conn, user_source, user_id, candidate, llm,
            batch=batch, strict=False,
        )
        if target is not None:
            out[index] = target
    return out
