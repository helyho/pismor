"""置信度闸门：auto(≥auto_min 且 explicit) / review(review_min~auto_min 或 inferred 压顶后) / dropped(<review_min)。

inferred 一律 cap（默认 0.8，即使原始置信更高也不得自动入库）。
force_review（如 taboo 词表外候选）无视置信直入人工队列（spec §7 禁止自动建桶）。
阈值可由 settings.gate 配置（GateSettings）。
"""
from pismor.core import review_reason


def _mark_review(c, code, **ctx):
    c["review_reason_code"], c["review_reason"] = review_reason.build(code, **ctx)


def gate(candidates, *, auto_min=0.85, review_min=0.6, inferred_cap=0.8):
    auto, review, dropped = [], [], []
    for c in candidates:
        if c.get("_drop"):
            dropped.append(c)
            continue
        if c.get("force_review"):
            code = (review_reason.GATE_ORPHAN_SLUG
                    if c.get("force_reason") == "orphan_slug"
                    else review_reason.GATE_FORCE)
            _mark_review(c, code)
            review.append(c)
            continue
        inferred = c.get("kind") == "inferred"
        if inferred:
            c["confidence"] = min(c["confidence"], inferred_cap)
        if c["confidence"] >= auto_min and c.get("kind") == "explicit":
            auto.append(c)
        elif c["confidence"] >= review_min:
            if c.get("status") == "orphan_topic":
                code = review_reason.GATE_ORPHAN
            elif inferred:
                code = review_reason.GATE_INFERRED
            elif c["confidence"] >= auto_min:
                code = review_reason.GATE_EVIDENCE_KIND
            else:
                code = review_reason.GATE_LOW_CONFIDENCE
            ctx = {"confidence": c["confidence"], "auto_min": auto_min,
                   "inferred_cap": inferred_cap, "kind": c.get("kind")}
            _mark_review(c, code, **ctx)
            review.append(c)
        else:
            dropped.append(c)
    return auto, review, dropped
