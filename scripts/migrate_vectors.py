"""向量表迁移：非分区 vec0 → (user_source,user_id) 双分区键布局。

vec0 虚拟表不支持 ALTER TABLE ... RENAME（会留下指向旧名的 shadow table，
后续查询报 no such table: main.embeddings_chunks），因此走「普通表中转」：

  1. CREATE TABLE vec_backup AS SELECT ... FROM embeddings   （丢掉分区键为 NULL 的行）
  2. DROP TABLE embeddings
  3. CREATE VIRTUAL TABLE embeddings USING vec0(...分区..., chunk_size=N)
  4. INSERT INTO embeddings(...) SELECT ... FROM vec_backup
  5. DROP TABLE vec_backup
  6. 事务外 VACUUM（回收旧表页；DELETE/DROP 只进 freelist）

所有 DDL/DML 在一个事务内完成，失败自动回滚；脚本幂等，已是分区布局则直接退出。

用法：
  python scripts/migrate_vectors.py --db data/index.db [--chunk-size 128] [--dry-run]
"""
import argparse
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from pismor.core.db import get_conn

_DIM_RE = re.compile(r"embedding\s+float\[(\d+)\]", re.IGNORECASE)


def migrate(conn, *, chunk_size: int = 128, vacuum: bool = True) -> dict:
    """执行迁移；返回 {migrated, rows, dropped_null, dimensions, chunk_size}。"""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='embeddings'").fetchone()
    if row is None:
        raise RuntimeError("embeddings 表不存在：请先让服务以 embedding.enabled=true 启动建表")
    ddl = row["sql"] or ""
    match = _DIM_RE.search(ddl)
    if match is None:
        raise RuntimeError(f"无法从 embeddings DDL 解析向量维度：{ddl}")
    dimensions = int(match.group(1))
    if "PARTITION KEY" in ddl:
        return {"migrated": False, "rows": _count(conn), "dropped_null": 0,
                "dimensions": dimensions, "chunk_size": _chunk_size(conn)}

    dropped = conn.execute(
        "SELECT COUNT(*) FROM embeddings WHERE user_source IS NULL OR user_id IS NULL"
    ).fetchone()[0]
    # 旧库可能从未跑过新 init_schema：vec_meta 不存在，迁移脚本自建
    conn.execute("CREATE TABLE IF NOT EXISTS vec_meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.commit()
    with conn:
        conn.execute(
            "CREATE TABLE vec_backup AS SELECT entry_id, user_source, user_id, embedding"
            " FROM embeddings WHERE user_source IS NOT NULL AND user_id IS NOT NULL")
        conn.execute("DROP TABLE embeddings")
        conn.execute(
            f"CREATE VIRTUAL TABLE embeddings USING vec0("
            f"entry_id TEXT PRIMARY KEY, user_source TEXT PARTITION KEY,"
            f" user_id TEXT PARTITION KEY, embedding float[{dimensions}],"
            f" chunk_size={int(chunk_size)})")
        conn.execute(
            "INSERT INTO embeddings(entry_id, user_source, user_id, embedding)"
            " SELECT entry_id, user_source, user_id, embedding FROM vec_backup")
        conn.execute("DROP TABLE vec_backup")
        for key, value in (("layout", "partitioned"), ("dimensions", str(dimensions)),
                           ("chunk_size", str(int(chunk_size)))):
            conn.execute(
                "INSERT OR REPLACE INTO vec_meta(key,value) VALUES(?,?)", (key, value))
    rows = _count(conn)
    if vacuum:
        conn.execute("VACUUM")  # 回收旧表页；大库耗时与库体积成正比
    return {"migrated": True, "rows": rows, "dropped_null": dropped,
            "dimensions": dimensions, "chunk_size": int(chunk_size)}


def _count(conn) -> int:
    return conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0]


def _chunk_size(conn) -> str | None:
    row = conn.execute("SELECT value FROM vec_meta WHERE key='chunk_size'").fetchone()
    return row["value"] if row is not None else None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--chunk-size", type=int, default=128)
    parser.add_argument("--dry-run", action="store_true",
                        help="只检查布局与行数，不写库")
    args = parser.parse_args(argv)
    with closing(get_conn(args.db)) as conn:
        if args.dry_run:
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='embeddings'").fetchone()
            if row is None:
                print("embeddings 表不存在")
                return 1
            print(f"partitioned={'PARTITION KEY' in (row['sql'] or '')} rows={_count(conn)}")
            return 0
        stats = migrate(conn, chunk_size=args.chunk_size)
    if not stats["migrated"]:
        print(f"已是分区布局，无需迁移（rows={stats['rows']}）")
        return 0
    print(f"迁移完成：rows={stats['rows']} dropped_null={stats['dropped_null']} "
          f"dimensions={stats['dimensions']} chunk_size={stats['chunk_size']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
