"""滚动快照清理：把「已彻底删除」的用户从所有备份快照里物理清除。

真相源是主库 `tombstones.purged_at`，不是删除请求本身：删除时只写墓碑，日批在这里
声明式收敛，崩溃后下一轮自动补做。每份快照处理完写 `snapshot_purge_log`，重复执行
不会重复重写。

为什么用 VACUUM INTO 副本 + 原子替换，而不是就地 VACUUM：快照是独立文件，重写副本
失败时原快照完好；就地 VACUUM 失败会留下半清理的文件。副本必须显式以 DELETE 日志
模式打开（不用 WAL），否则替换后遗留的 -wal 会被下一次打开误读。
"""
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import sqlite_vec

from pismor.core.lifecycle import purged_users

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


def _log(conn, snapshot: str, users) -> None:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with conn:
        for user_source, user_id in users:
            conn.execute(
                "INSERT OR REPLACE INTO snapshot_purge_log VALUES (?,?,?,?)",
                (snapshot, user_source, user_id, now))


def _user_present(conn, user_source: str, user_id: str) -> bool:
    for table in _USER_TABLES:
        if conn.execute(f"SELECT 1 FROM {table} WHERE user_source=? AND user_id=? LIMIT 1",
                        (user_source, user_id)).fetchone():
            return True
    return _has_embeddings(conn) and conn.execute(
        "SELECT 1 FROM embeddings WHERE user_source=? AND user_id=? LIMIT 1",
        (user_source, user_id)).fetchone() is not None


def purge_snapshots(conn, backup_dir, *, vacuum: bool = True) -> dict:
    """把 purged 用户从每份 backup-*.db 清除；返回 {snapshots, purged, rewritten, skipped}。"""
    backup_dir = Path(backup_dir)
    stats = {"snapshots": 0, "purged": 0, "rewritten": 0, "skipped": 0}
    users = purged_users(conn)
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
        all_todo = list(todo)
        sconn = _open_snapshot(snap)
        try:
            # 当日快照可能已不含被删用户（备份发生在 hard delete 之后）：跳过重写，
            # 只记账，避免每天把干净快照全量 VACUUM 一遍。
            todo = [u for u in todo if _user_present(sconn, *u)]
            if not todo:
                sconn.close()
                _log(conn, snap.name, all_todo)
                stats["skipped"] += 1
                continue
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
        _log(conn, snap.name, todo)
        stats["purged"] += len(todo)
        stats["rewritten"] += 1
    return stats
