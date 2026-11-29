"""滚动快照清理：把「已彻底删除」的用户从所有备份快照里物理清除。

真相源是主库 `tombstones.purged_at`，不是删除请求本身：删除时只写墓碑，日批在这里
声明式收敛，崩溃后下一轮自动补做。每份快照处理完写 `snapshot_purge_log`，重复执行
不会重复重写。

为什么用 VACUUM INTO 副本 + 原子替换，而不是就地 VACUUM：快照是独立文件，重写副本
失败时原快照完好；就地 VACUUM 失败会留下半清理的文件。副本必须显式以 DELETE 日志
模式打开（不用 WAL），否则替换后遗留的 -wal 会被下一次打开误读。

用法：
  python scripts/purge_snapshots.py --settings config/settings.yaml [--no-vacuum]
"""
import argparse
import logging
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import sqlite_vec

from pismor.core.config import load_settings
from pismor.core.db import get_conn

logger = logging.getLogger("mem.snapshot_purge")

_USER_TABLES = ("entries", "sources", "review_history", "pending_clarifications", "merge_tasks")


def _open_snapshot(path: Path) -> sqlite3.Connection:
    """打开快照并加载 vec0：不加载时连 SELECT count(*) FROM embeddings 都会报错。"""
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=DELETE")  # 不落 -wal，避免替换后残留被误读
    conn.execute("PRAGMA busy_timeout=5000")
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)
    return conn


def _has_embeddings(conn) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='embeddings'"
    ).fetchone() is not None


def purge_snapshots(conn, backup_dir, *, vacuum: bool = True) -> dict:
    """把 purged 用户从每份 backup-*.db 清除；返回 {snapshots, purged, skipped}。"""
    backup_dir = Path(backup_dir)
    stats = {"snapshots": 0, "purged": 0, "skipped": 0}
    users = [tuple(r) for r in conn.execute(
        "SELECT user_source, user_id FROM tombstones WHERE purged_at IS NOT NULL")]
    if not users or not backup_dir.is_dir():
        return stats
    for snap in sorted(backup_dir.glob("backup-*.db")):
        stats["snapshots"] += 1
        done = {(r[0], r[1]) for r in conn.execute(
            "SELECT user_source, user_id FROM snapshot_purge_log WHERE snapshot=?",
            (snap.name,))}
        todo = [u for u in users if u not in done]
        if not todo:
            stats["skipped"] += 1
            continue
        sconn = _open_snapshot(snap)
        try:
            for user_source, user_id in todo:
                for table in _USER_TABLES:
                    sconn.execute(f"DELETE FROM {table} WHERE user_source=? AND user_id=?",
                                  (user_source, user_id))
                if _has_embeddings(sconn):
                    sconn.execute("DELETE FROM embeddings WHERE user_source=? AND user_id=?",
                                  (user_source, user_id))
            sconn.commit()
            if vacuum:
                tmp = snap.with_name(snap.name + ".clean")
                tmp.unlink(missing_ok=True)
                sconn.execute("VACUUM INTO ?", (str(tmp),))
                sconn.close()
                os.replace(tmp, snap)  # 原子替换：失败时原快照完好
            else:
                sconn.close()
        except Exception:
            sconn.close()
            raise
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with conn:
            for user_source, user_id in todo:
                conn.execute(
                    "INSERT OR REPLACE INTO snapshot_purge_log VALUES (?,?,?,?)",
                    (snap.name, user_source, user_id, now))
        stats["purged"] += len(todo)
    return stats


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, default=Path("config/settings.yaml"))
    parser.add_argument("--no-vacuum", action="store_true",
                        help="只删除行不重写快照（不回收文件空间，调试用）")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    settings = load_settings(args.settings)
    with closing(get_conn(settings.db_path)) as conn:
        stats = purge_snapshots(conn, settings.backup.root / "db",
                                vacuum=not args.no_vacuum)
    print(f"snapshots={stats['snapshots']} purged={stats['purged']} skipped={stats['skipped']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
