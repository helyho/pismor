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


def _has_table(conn, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _recover_stale_backup(conn) -> int:
    """上次迁移中断（旧表已删、新表空、数据困在 vec_backup）时把缺的行补回。

    Python sqlite3 默认 legacy isolation 下 DDL 不隐式 BEGIN，所以旧实现里
    「DROP 已提交、INSERT 失败」会留下空分区表 + 中转表；幂等分支若只看
    PARTITION KEY 就会谎报「已完成」，存量向量静默全丢。
    """
    if not _has_table(conn, "vec_backup"):
        return 0
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        before = _count(conn)
        conn.execute(
            "INSERT INTO embeddings(entry_id, user_source, user_id, embedding)"
            " SELECT entry_id, user_source, user_id, embedding FROM vec_backup v"
            " WHERE NOT EXISTS (SELECT 1 FROM embeddings e WHERE e.entry_id = v.entry_id)")
        after = _count(conn)
        conn.execute("DROP TABLE vec_backup")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return after - before


def migrate(conn, *, chunk_size: int = 128, vacuum: bool = True) -> dict:
    """执行迁移；返回 {migrated, recovered, rows, dropped_null, dimensions, chunk_size}。

    全部 DDL/DML 在显式 BEGIN IMMEDIATE 事务内完成：legacy isolation 下 `with conn`
    不会为 DDL 开事务，失败会留下「旧表已删、新表空」的半迁移。
    """
    if chunk_size <= 0 or chunk_size % 8:
        raise ValueError(f"chunk_size 必须是 8 的正整数倍（vec0 限制），收到 {chunk_size}")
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
        recovered = _recover_stale_backup(conn)
        return {"migrated": False, "recovered": recovered, "rows": _count(conn),
                "dropped_null": 0, "dimensions": dimensions, "chunk_size": _chunk_size(conn)}

    dropped = conn.execute(
        "SELECT COUNT(*) FROM embeddings WHERE user_source IS NULL OR user_id IS NULL"
    ).fetchone()[0]
    # 旧库可能从未跑过新 init_schema：vec_meta 不存在，迁移脚本自建
    conn.execute("CREATE TABLE IF NOT EXISTS vec_meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.commit()
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        if _has_table(conn, "vec_backup"):
            conn.execute("DROP TABLE vec_backup")  # 上次 CREATE 成功但 DROP 失败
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
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    rows = _count(conn)
    if vacuum:
        conn.execute("VACUUM")  # 回收旧表页；大库耗时与库体积成正比
    return {"migrated": True, "recovered": 0, "rows": rows, "dropped_null": dropped,
            "dimensions": dimensions, "chunk_size": int(chunk_size)}


def _count(conn) -> int:
    return conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0]


def _chunk_size(conn) -> str | None:
    try:
        row = conn.execute("SELECT value FROM vec_meta WHERE key='chunk_size'").fetchone()
    except sqlite3.OperationalError:  # 旧库没有 vec_meta
        return None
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
            ddl = row["sql"] or ""
            dims = _DIM_RE.search(ddl)
            print(f"partitioned={'PARTITION KEY' in ddl} rows={_count(conn)} "
                  f"dimensions={dims.group(1) if dims else '?'} chunk_size={_chunk_size(conn)}")
            return 0
        stats = migrate(conn, chunk_size=args.chunk_size)
    if not stats["migrated"]:
        note = f"，恢复中断迁移 {stats['recovered']} 行" if stats.get("recovered") else ""
        print(f"已是分区布局，无需迁移（rows={stats['rows']}{note}）")
        return 0
    print(f"迁移完成：rows={stats['rows']} dropped_null={stats['dropped_null']} "
          f"dimensions={stats['dimensions']} chunk_size={stats['chunk_size']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
