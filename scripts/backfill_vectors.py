"""存量向量回填：把缺向量的「可召回 + 可转正」行补齐。幂等，可重复执行。

目标是 status ∈ (active, degraded) 且 variant ∈ (normal, conflict)，以及
pending_review / orphan_topic —— 后两者按设计也会转成 active，缺向量会让转正后的
条目只能走 BM25。trace 归档历史不补（不可召回，且会让向量表按演进次数膨胀）。

幂等性：候选条件本身是 NOT EXISTS 向量行，已补齐的行不会再次出现；失败的行用
rowid 游标跳过，本轮不重复选中，重跑时会再试。

用法：
  python scripts/backfill_vectors.py --settings config/settings.yaml [--batch 200]
"""
import argparse
import logging
import sqlite3
from contextlib import closing
from pathlib import Path

from pismor.core.config import load_settings
from pismor.core.db import get_conn
from pismor.llm.embedder import Embedder, l2_normalize
from pismor.pipeline.writer import embed_texts

logger = logging.getLogger("mem.backfill")

_TARGET = (
    "(status IN ('active','degraded') AND variant IN ('normal','conflict'))"
    " OR status IN ('pending_review','orphan_topic')"
)


def _missing(conn, after_rowid: int, limit: int):
    return conn.execute(
        f"SELECT rowid, user_source, user_id, id, body FROM entries e"
        f" WHERE ({_TARGET}) AND body IS NOT NULL AND TRIM(body) <> ''"
        " AND e.rowid > ?"
        " AND NOT EXISTS (SELECT 1 FROM embeddings v WHERE v.entry_id = e.id)"
        " ORDER BY e.rowid LIMIT ?",
        (after_rowid, limit)).fetchall()


def backfill(conn, embedder, batch_size: int = 200) -> dict:
    """按 rowid 游标分批补齐；返回 {scanned, written, failed}。"""
    stats = {"scanned": 0, "written": 0, "failed": 0}
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table'"
                       " AND name='embeddings'").fetchone()
    if row is None:
        return stats  # 向量未启用（embedding.enabled=false）：无事可做
    if "PARTITION KEY" not in (row["sql"] or ""):
        raise RuntimeError(
            "embeddings 是非分区旧布局：请先执行 scripts/migrate_vectors.py，"
            "否则回填的向量在服务启动时会被布局校验拒绝")
    after = 0
    while True:
        rows = _missing(conn, after, batch_size)
        if not rows:
            break
        after = rows[-1]["rowid"]
        stats["scanned"] += len(rows)
        precomputed = embed_texts(conn, embedder, [r["body"] for r in rows])
        with conn:
            for r in rows:
                vec = precomputed.get(r["body"])
                if vec is None:
                    stats["failed"] += 1
                    continue
                try:
                    conn.execute(
                        "INSERT INTO embeddings (entry_id,user_source,user_id,embedding)"
                        " VALUES (?,?,?,?)",
                        (r["id"], r["user_source"], r["user_id"],
                         _json(l2_normalize(vec))))
                    stats["written"] += 1
                except (sqlite3.Error, TypeError):
                    stats["failed"] += 1
    return stats


def _json(vec) -> str:
    import json
    return json.dumps(list(vec))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, default=Path("config/settings.yaml"))
    parser.add_argument("--batch", type=int, default=200)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    settings = load_settings(args.settings)
    if not settings.embedding.enabled:
        print("embedding.enabled=false：未启用向量，跳过")
        return 0
    embedder = Embedder(settings.embedding)
    with closing(get_conn(settings.db_path)) as conn:
        stats = backfill(conn, embedder, batch_size=args.batch)
    print(f"scanned={stats['scanned']} written={stats['written']} failed={stats['failed']}")
    return 0 if stats["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
