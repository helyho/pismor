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
    mode = conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0]  # 不落 -wal
    if str(mode).lower() != "delete":
        conn.close()
        raise RuntimeError(f"快照无法切换到 DELETE 日志模式：{mode}")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)
    return conn


def _has_embeddings(conn) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='embeddings'"
    ).fetchone() is not None


def _snap_key(snap: Path) -> str:
    """日志键带 mtime：backup 同日重跑会原子覆盖同名文件，仅用文件名会误判已清理。"""
    return f"{snap.name}@{snap.stat().st_mtime_ns}"


def _log(conn, snapshot_key: str, users) -> None:
    """写收敛记录；内部 with conn 提交，调用方不得持有未提交事务。"""
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with conn:
        for user_source, user_id in users:
            conn.execute(
                "INSERT OR REPLACE INTO snapshot_purge_log VALUES (?,?,?,?)",
                (snapshot_key, user_source, user_id, now))


def _user_sets(conn) -> tuple[set, set]:
    """一次构建 (业务表用户集合, 向量表用户集合)。

    vec0 的元数据列没有可用索引，按用户逐条 SELECT/DELETE 都是全表扫描；
    干净快照的短路判断如果逐用户探测，1000 个 purged 用户会放大成小时级。
    """
    entry_users = set()
    for table in _USER_TABLES:
        entry_users.update((r[0], r[1]) for r in conn.execute(
            f"SELECT DISTINCT user_source, user_id FROM {table}"))
    vec_users = set()
    if _has_embeddings(conn):
        vec_users.update((r[0], r[1]) for r in conn.execute(
            "SELECT DISTINCT user_source, user_id FROM embeddings"))
    return entry_users, vec_users


def purge_snapshots(conn, backup_dir, *, vacuum: bool = True) -> dict:
    """把 purged 用户从每份 backup-*.db 清除；返回 {snapshots, purged, rewritten, skipped}。

    best-effort 语义：单份快照损坏/被锁会抛异常，调用方（日批）应捕获并留待下轮重试。
    """
    backup_dir = Path(backup_dir)
    stats = {"snapshots": 0, "purged": 0, "rewritten": 0, "skipped": 0}
    users = purged_users(conn)
    if not users or not backup_dir.is_dir():
        return stats
    keys = []
    for snap in sorted(backup_dir.glob("backup-*.db")):
        stats["snapshots"] += 1
        key = _snap_key(snap)
        keys.append(key)
        done = {(r[0], r[1]) for r in conn.execute(
            "SELECT user_source, user_id FROM snapshot_purge_log WHERE snapshot=?",
            (key,))}
        todo = [u for u in users if u not in done]
        if not todo:
            stats["skipped"] += 1
            continue
        all_todo = list(todo)
        sconn = _open_snapshot(snap)
        tmp = snap.with_name(snap.name + ".clean")
        try:
            # 当日快照可能已不含被删用户（备份发生在 hard delete 之后）：跳过重写，
            # 只记账，避免每天把干净快照全量 VACUUM 一遍。
            entry_users, vec_users = _user_sets(sconn)
            todo = [u for u in todo if u in entry_users or u in vec_users]
            if not todo:
                sconn.close()
                _log(conn, key, all_todo)
                stats["skipped"] += 1
                continue
            for user_source, user_id in todo:
                ids = [r[0] for r in sconn.execute(
                    "SELECT id FROM entries WHERE user_source=? AND user_id=?",
                    (user_source, user_id))]
                for table in _USER_TABLES:
                    sconn.execute(f"DELETE FROM {table} WHERE user_source=? AND user_id=?",
                                  (user_source, user_id))
                if _has_embeddings(sconn):
                    # 正常行按 entry_id 主键逐条删（避免 vec0 对 user 条件全表扫）；
                    # 纯孤儿用户（entries 已无该用户）再按 user 删一次兜底。
                    for entry_id in ids:
                        sconn.execute("DELETE FROM embeddings WHERE entry_id=?", (entry_id,))
                    if not ids and (user_source, user_id) in vec_users:
                        sconn.execute(
                            "DELETE FROM embeddings WHERE user_source=? AND user_id=?",
                            (user_source, user_id))
            sconn.commit()
            if vacuum:
                tmp.unlink(missing_ok=True)
                sconn.execute("VACUUM INTO ?", (str(tmp),))
                sconn.close()
                os.replace(tmp, snap)  # 原子替换：失败时原快照完好
                # 历史遗留的 sidecar 必须一并清掉：旧页可能被重放回"干净"快照
                for suffix in ("-wal", "-shm"):
                    tmp.with_name(snap.name + suffix).unlink(missing_ok=True)
            else:
                sconn.close()
        except Exception:
            sconn.close()
            tmp.unlink(missing_ok=True)
            raise
        _log(conn, key, todo)
        stats["purged"] += len(todo)
        stats["rewritten"] += 1
    if keys:  # 已被 keep 轮替删除 / 被覆盖的快照行不再保留
        with conn:
            conn.execute(
                f"DELETE FROM snapshot_purge_log WHERE snapshot NOT IN"
                f" ({','.join('?' * len(keys))})", keys)
    return stats
