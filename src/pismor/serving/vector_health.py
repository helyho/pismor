"""向量层健康巡检：可召回行缺向量、孤儿向量。供日批写入 job_runs.stats_json。

两类计数都是「静默失效」型故障：
- 缺向量：条目留在 BM25 通道，向量召回永远看不到它（转正路径漏写时出现）；
- 孤儿向量：entries 已删但向量行残留，占 KNN 名额与磁盘（新增删除路径漏删时出现）。
"""
import sqlite3


def vector_health(conn) -> dict:
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table'"
                    " AND name='embeddings'").fetchone() is None:
        return {"missing_vectors": 0, "orphan_vectors": 0,
                "embeddings_total": 0, "vector_bloat_ratio": 0.0}
    # 目标集与 backfill 一致：可召回 + 可能转正。trace 归档行不要求向量。
    missing = conn.execute(
        "SELECT COUNT(*) FROM entries e"
        " WHERE ((e.status IN ('active','degraded') AND e.variant IN ('normal','conflict'))"
        "        OR e.status IN ('pending_review','orphan_topic'))"
        " AND NOT EXISTS (SELECT 1 FROM embeddings v WHERE v.entry_id = e.id)"
    ).fetchone()[0]
    orphan = conn.execute(
        "SELECT COUNT(*) FROM embeddings WHERE entry_id NOT IN (SELECT id FROM entries)"
    ).fetchone()[0]
    recallable = conn.execute(
        "SELECT COUNT(*) FROM entries WHERE status IN ('active','degraded')"
    ).fetchone()[0]
    total = conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0]
    ratio = round(total / recallable, 2) if recallable else 0.0
    return {"missing_vectors": int(missing), "orphan_vectors": int(orphan),
            "embeddings_total": int(total), "vector_bloat_ratio": ratio}
