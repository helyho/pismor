"""回填复核原因错误文案。

用法：
  PYTHONPATH=src .venv/bin/python scripts/backfill_review_reasons.py --db data/index.db
  PYTHONPATH=src .venv/bin/python scripts/backfill_review_reasons.py --db data/index.db --apply

处理两类存量行：
- gate_low_confidence 且置信度>=auto_min：证据类型非 explicit，改 gate_evidence_kind；
- gate_inferred：旧文案归因于阈值，改按 inferred_cap 表述。

默认只打印将修改的行；--apply 才写库。阈值默认取 settings.gate：0.85 / 0.8。
"""
from __future__ import annotations

import argparse
import sqlite3

from pismor.core import review_reason

NON_AUTO_KINDS = ("feedback", "clarification")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="data/index.db")
    ap.add_argument("--auto-min", type=float, default=0.85)
    ap.add_argument("--inferred-cap", type=float, default=0.8)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    conn = sqlite3.connect(args.db, timeout=30)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, user_source, user_id, confidence, review_reason, review_reason_code"
        " FROM entries WHERE review_reason_code IN (?,?)",
        (review_reason.GATE_LOW_CONFIDENCE, review_reason.GATE_INFERRED)).fetchall()
    plan = []
    for row in rows:
        if row["review_reason_code"] == review_reason.GATE_INFERRED:
            code, text = review_reason.build(
                review_reason.GATE_INFERRED, confidence=row["confidence"],
                inferred_cap=args.inferred_cap)
            plan.append((row["id"], "inferred", row["confidence"],
                         row["review_reason"], code, text))
            continue
        if row["confidence"] < args.auto_min:
            continue
        src = conn.execute(
            "SELECT kind FROM sources WHERE user_source=? AND user_id=?"
            " AND entry_id=? ORDER BY seq DESC LIMIT 1",
            (row["user_source"], row["user_id"], row["id"])).fetchone()
        kind = src["kind"] if src is not None else None
        if kind not in NON_AUTO_KINDS:
            continue
        code, text = review_reason.build(review_reason.GATE_EVIDENCE_KIND, kind=kind)
        plan.append((row["id"], kind, row["confidence"],
                     row["review_reason"], code, text))

    for entry_id, kind, confidence, old, code, text in plan:
        print(f"{entry_id} kind={kind} conf={confidence:.2f}")
        print(f"  旧: {old}")
        print(f"  新: {code} / {text}")
    print(f"待回填 {len(plan)} 条，模式={'写入' if args.apply else '试运行'}")

    if args.apply and plan:
        with conn:
            for entry_id, _kind, _confidence, _old, code, text in plan:
                conn.execute(
                    "UPDATE entries SET review_reason=?, review_reason_code=?"
                    " WHERE id=? AND review_reason_code IN (?,?)",
                    (text, code, entry_id, review_reason.GATE_LOW_CONFIDENCE,
                     review_reason.GATE_INFERRED))
    conn.close()


if __name__ == "__main__":
    main()
