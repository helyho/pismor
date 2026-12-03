"""事件 → 记忆条目候选：对话/文本双模板抽取 + 指令/敏感安全防线 + 澄清回答规范化。

Candidate 键固定：dimension/topic/body/summary/confidence/kind/quote/topic_new，
观察区候选额外带 status="orphan_topic"，落库时 variant 置 "orphan"。

词表硬约束（spec §7/§8）：
- dimension 只能取词表 key；不在词表先查 meta.dimension_aliases，仍未命中返回
  _drop 标记，由 runner 记未决维度，不落库。
- 维度合法但 topic ∉ 该维度 topics → 非 taboo 进观察区（topic 用裸英文 slug；
  中文 topic 转人工复核）；taboo 维度词表外候选强制人工队列（force_review）。
- summary 在出口截断到 20 字（spec §5）。
"""
import logging
import math
import re

from pismor.llm.prompts import (CLARIFY_EXTRACT_SYSTEM, CLARIFY_EXTRACT_USER,
                         EXTRACT_CONVERSATION, EXTRACT_TEXT, MAX_BODY)
from pismor.pipeline.normalize import NormalizedEvent
from pismor.pipeline.safety import (has_sensitive_detail, is_topic_slug,
                             normalize_topic, scan_instruction, sensitive_cap)

logger = logging.getLogger("mem.extractor")

_CANDIDATE_ITEM = {
    "type": "object",
    "properties": {
        "dimension": {"type": ["string", "null"]},
        "topic": {"type": "string"},
        "body": {"type": "string"},
        "summary": {"type": "string"},
        "confidence": {"type": "number"},
        "kind": {"type": "string", "enum": ["explicit", "inferred", "feedback"]},
        "quote": {"type": ["string", "null"]},
        "topic_new": {"type": ["string", "null"]},
    },
}


def _schema(name: str) -> dict:
    return {"name": name, "schema": {
        "type": "object",
        "properties": {"candidates": {"type": "array", "items": _CANDIDATE_ITEM}},
        "required": ["candidates"],
    }}


_OUTPUT_SCHEMA = _schema("extract_candidates")
_CLARIFY_SCHEMA = _schema("clarify_candidates")


def extract(ev: NormalizedEvent, taxonomy, llm, known_ids: list[str], *,
            max_body: int = MAX_BODY) -> list[dict]:
    """单事件抽取记忆条目候选。dialogue/document 走各自模板；逐条过滤后返回。"""
    block = _dimension_block(taxonomy)
    ids_line = ", ".join(known_ids) if known_ids else "（无）"
    if ev.mode == "document":
        system = EXTRACT_TEXT.format(dimension_block=block, known_ids=ids_line)
    else:
        system = EXTRACT_CONVERSATION.format(dimension_block=block, known_ids=ids_line)
    result = llm.chat_json(system, ev.prompt_text, _OUTPUT_SCHEMA)
    out = []
    for raw in result.get("candidates", []):
        cand = _to_candidate(raw, taxonomy, max_body=max_body)
        if cand:
            out.append(cand)
    return out


def extract_clarification(answer: str, taxonomy, llm, pair_rows, *,
                          max_body: int = MAX_BODY) -> list[dict]:
    """把澄清回答规范化为记忆条目候选（body/summary 来自抽取，不直接使用用户原句）。

    pair_rows 为矛盾对现存行（dimension/topic/summary），仅作理解上下文。
    输出候选 kind 统一为 clarification（证据类别，spec §5/§11）。
    """
    pairs = "\n".join(
        f"- {r['dimension']}/{r['topic']}：{r['summary']}" for r in pair_rows
    ) or "（无）"
    system = CLARIFY_EXTRACT_SYSTEM.format(dimension_block=_dimension_block(taxonomy), pairs=pairs)
    result = llm.chat_json(system, CLARIFY_EXTRACT_USER.format(answer=answer),
                           _CLARIFY_SCHEMA)
    out = []
    for raw in result.get("candidates", []):
        cand = _to_candidate(raw, taxonomy, max_body=max_body)
        if not cand or cand.get("_drop") or cand.get("status") == "orphan_topic":
            continue  # 澄清回答只收敛既有矛盾主题，不新建观察区桶
        if not cand.get("quote"):
            cand["quote"] = answer
        cand["kind"] = "clarification"
        _conf = float(cand.get("confidence") or 0)
        if not math.isfinite(_conf):  # F6: NaN 使 max/比较失效，先归零
            _conf = 0.0
        cand["confidence"] = max(_conf, 0.85)
        out.append(cand)
    return out


def _dimension_block(taxonomy) -> str:
    """维度词表 + 判定要点（guidance 压缩注入）。

    黑盒发现①的修复：此前只注入 topic 列表，taxonomy 的 guidance（kind/
    维度边界判定语义）完全没进 prompt，LLM 对 kind/topic 只能靠猜。
    """
    keys = "、".join(d.key for d in taxonomy.dimensions.values())
    aliases = (getattr(taxonomy, "meta", None) or {}).get("dimension_aliases") or {}
    head = f"可用维度：{keys}。"
    if aliases:
        head += "维度别名（命中即改写）：" + "、".join(
            f"{k}→{v}" for k, v in sorted(aliases.items())) + "。"
    lines = [head]
    for d in taxonomy.dimensions.values():
        guidance = re.sub(r"\s+", " ", (d.guidance or "")).strip()
        if len(guidance) > 200:
            guidance = guidance[:200] + "…"
        sensitive = sorted(t for t, o in (getattr(d, "topic_overrides", None) or {}).items()
                           if o and o.get("sensitive"))
        enabled = _enabled_topics(d)
        lines.append(f"- {d.key}({d.name}): topics={', '.join(enabled) or '（无）'}"
                     + (f"；sensitive topics: {', '.join(sensitive)}（禁精确细节，仅概括）"
                        if sensitive else "")
                     + (f"；判定要点：{guidance}" if guidance else ""))
    return "\n".join(lines)


def _enabled_topics(dim) -> list[str]:
    """停用主题不注入抽取提示词，避免 LLM 继续生成这些主题的新候选。"""
    disabled = set(getattr(dim, "disabled_topics", None) or [])
    return [topic for topic in (dim.topics or []) if topic not in disabled]


def _resolve_dimension(raw_dim, taxonomy) -> str | None:
    """词表外维度先查 dimension_aliases；仍未命中返回 None（丢弃）。"""
    dim = str(raw_dim or "").strip().lower()
    if not dim:
        return None
    if dim in taxonomy.dimensions:
        return dim
    aliases = (getattr(taxonomy, "meta", None) or {}).get("dimension_aliases") or {}
    mapped = str(aliases.get(dim) or "").strip().lower()
    if mapped in taxonomy.dimensions:
        logger.info("dimension alias: %s -> %s", dim, mapped)
        return mapped
    return None


def _to_candidate(raw: dict, taxonomy, *, max_body: int = MAX_BODY) -> dict | None:
    dimension_raw = str(raw.get("dimension") or "").strip()
    dimension = _resolve_dimension(dimension_raw, taxonomy)
    topic_new = raw.get("topic_new")
    topic = str(raw.get("topic") or "").strip()
    force_review = False
    force_reason = None
    status = None
    variant = None
    # 1) 维度不在词表：不落库，交给 runner 记未决维度
    if dimension is None:
        return {
            "_drop": True,
            "dimension_raw": dimension_raw[:64],
            "topic_raw": (topic or str(topic_new or ""))[:128],
            "summary": str(raw.get("summary") or "")[:20],
            "reason": "dimension_uncovered",
        }
    dim = taxonomy.dimensions[dimension]
    # 别名归一先于白名单判定：同一语义的不同说法收敛到 canonical topic，
    # 否则每次换措辞都会新开一行（taboo 词表禁止运行期扩充，只能靠别名收敛）。
    try:
        topic = normalize_topic(taxonomy, dimension, topic)
    except ValueError:
        pass  # 词表外 topic 由下方 orphan/taboo 路径承接（归一权威在 safety）
    if topic in (getattr(dim, "disabled_topics", None) or []):
        logger.info("disabled topic %s/%s ignored", dimension, topic)
        return None
    if topic not in (dim.topics or []):
        # 2) 合法维度 + 词表外 topic（spec §7 禁止发明主题词）
        if dimension == "taboo":
            # taboo 词表禁止运行期扩充：保留维度进人工队列，不自动建桶
            topic = topic or (str(topic_new or "") or "unclassified")
            topic_new = None  # 非 orphan 行不得带 topic_new（审计字段互斥）
            force_review = True
            force_reason = "taboo_orphan"
        else:
            bare = str(topic_new or "").strip() or topic
            if not bare:
                return None
            topic = bare
            topic_new = bare
            status = "orphan_topic"
            variant = "orphan"
            # 观察区主题必须是英文 slug；中文转人工归一后再进观察区。
            if not is_topic_slug(topic_new):
                force_review = True
                force_reason = "orphan_slug"
    else:
        topic_new = None
    body = str(raw.get("body") or "")
    quote = str(raw.get("quote") or "")
    summary = str(raw.get("summary") or "")
    # 安全层 1: 指令类内容不是记忆（body/quote/summary 同扫）
    if scan_instruction(f"{body}\n{quote}\n{summary}"):
        return None
    confidence = float(raw.get("confidence") or 0)
    if not math.isfinite(confidence):  # F6: NaN 会让下游 `NaN < 阈值` 判定恒 False
        confidence = 0.0
    confidence = min(1.0, max(0.0, confidence))
    # 安全层 2: sensitive topic → 置信上限 0.6 + 概括级校验（含精确位置/医疗细节即丢弃）
    cap = sensitive_cap(taxonomy, dimension, topic)
    if cap is not None:
        confidence = min(confidence, cap)
        if has_sensitive_detail(f"{body} {quote}"):
            return None
    cand = {
        "dimension": dimension,
        "topic": topic,
        "body": body[:max_body],
        "summary": summary[:20],  # spec §5：摘要硬顶 20 字
        "confidence": confidence,
        "kind": raw.get("kind") or "explicit",
        "quote": quote or None,
        "topic_new": topic_new,
    }
    if status:
        cand["status"] = status
    if variant:
        cand["variant"] = variant
    if force_review:
        cand["force_review"] = True
        cand["force_reason"] = force_reason
    return cand
