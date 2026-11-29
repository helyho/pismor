"""快照清理：彻底删除的用户不得留在任何滚动快照里；幂等、保留其他用户。"""
import json

from pismor.core.db import get_conn, init_schema
from pismor.serving.snapshot_purge import purge_snapshots

NOW = "2026-11-24T00:00:00+00:00"


def _seed(conn):
    for uid, eid in (("u1", "e1"), ("u2", "e2")):
        conn.execute(
            "INSERT INTO entries (user_source,user_id,dimension,topic,id,variant,variant_seq,"
            "confidence,status,body,summary,created_at,updated_at,last_reinforced_at,reinforcements)"
            " VALUES ('w',?,'preference',?,?,'normal',0,0.9,'active','b','s',?,?,?,0)",
            (uid, eid, eid, NOW, NOW, NOW))
        conn.execute("INSERT INTO embeddings (entry_id,user_source,user_id,embedding)"
                     " VALUES (?,?,?,?)", (eid, "w", uid, json.dumps([1.0, 0.0])))
        conn.execute("INSERT INTO sources (entry_id,user_source,user_id,origin_type,origin_ref,"
                     "quote,kind) VALUES (?,?,?,'text','r','q','explicit')", (eid, "w", uid))
    conn.execute("INSERT INTO tombstones VALUES ('w','u1',?, 'admin', ?)", (NOW, NOW))
    conn.commit()


def _snapshots(conn, backup_dir):
    backup_dir.mkdir(parents=True, exist_ok=True)
    for day in ("20261101", "20261102"):
        target = backup_dir / f"backup-{day}.db"
        conn.execute("VACUUM INTO ?", (str(target),))
    return sorted(backup_dir.glob("backup-*.db"))


def test_purge_removes_user_from_every_snapshot(tmp_path):
    conn = get_conn(tmp_path / "main.db")
    init_schema(conn, 2, chunk_size=64)
    _seed(conn)
    snaps = _snapshots(conn, tmp_path / "backups")

    stats = purge_snapshots(conn, tmp_path / "backups")
    assert stats["purged"] == 2 and stats["snapshots"] == 2

    for snap in snaps:
        s = get_conn(snap)
        assert s.execute("SELECT COUNT(*) c FROM entries WHERE user_id='u1'").fetchone()["c"] == 0
        assert s.execute("SELECT COUNT(*) c FROM entries WHERE user_id='u2'").fetchone()["c"] == 1
        assert s.execute("SELECT COUNT(*) c FROM embeddings WHERE user_id='u1'").fetchone()["c"] == 0
        assert s.execute("SELECT COUNT(*) c FROM embeddings WHERE user_id='u2'").fetchone()["c"] == 1
        s.close()


def test_purge_is_idempotent(tmp_path):
    conn = get_conn(tmp_path / "main.db")
    init_schema(conn, 2, chunk_size=64)
    _seed(conn)
    _snapshots(conn, tmp_path / "backups")

    purge_snapshots(conn, tmp_path / "backups")
    stats = purge_snapshots(conn, tmp_path / "backups")
    assert stats["purged"] == 0 and stats["skipped"] == 2


def test_snapshot_remains_queryable_after_purge(tmp_path):
    """清理必须保留分区向量结构：VACUUM INTO 副本仍可 KNN。"""
    conn = get_conn(tmp_path / "main.db")
    init_schema(conn, 2, chunk_size=64)
    _seed(conn)
    snaps = _snapshots(conn, tmp_path / "backups")
    purge_snapshots(conn, tmp_path / "backups")

    s = get_conn(snaps[0])
    rows = s.execute("SELECT entry_id FROM embeddings WHERE user_source=? AND user_id=?"
                     " AND embedding MATCH ? AND k=5", ("w", "u2", json.dumps([1.0, 0.0]))).fetchall()
    assert [r["entry_id"] for r in rows] == ["e2"]
    s.close()


def test_no_purged_users_leaves_snapshots_untouched(tmp_path):
    conn = get_conn(tmp_path / "main.db")
    init_schema(conn, 2, chunk_size=64)
    _seed(conn)
    conn.execute("DELETE FROM tombstones")
    conn.commit()
    snaps = _snapshots(conn, tmp_path / "backups")
    before = [(p.name, p.stat().st_mtime_ns) for p in snaps]
    stats = purge_snapshots(conn, tmp_path / "backups")
    assert stats["purged"] == 0
    assert [(p.name, p.stat().st_mtime_ns) for p in snaps] == before


def test_snapshot_without_purged_user_is_not_rewritten(tmp_path):
    """备份发生在 hard delete 之后：快照本就干净，只记账不重写。"""
    conn = get_conn(tmp_path / "main.db")
    init_schema(conn, 2, chunk_size=64)
    _seed(conn)
    for table in ("entries", "sources", "review_history",
                  "pending_clarifications", "merge_tasks"):
        conn.execute(f"DELETE FROM {table} WHERE user_id='u1'")
    conn.execute("DELETE FROM embeddings WHERE user_id='u1'")
    conn.commit()
    snaps = _snapshots(conn, tmp_path / "backups")
    before = [p.stat().st_mtime_ns for p in snaps]

    stats = purge_snapshots(conn, tmp_path / "backups")
    assert stats["rewritten"] == 0 and stats["skipped"] == 2
    assert [p.stat().st_mtime_ns for p in snaps] == before
    assert purge_snapshots(conn, tmp_path / "backups")["skipped"] == 2


def test_rewrite_leaves_no_wal_sidecar(tmp_path):
    """原子替换后不得残留 -wal/-shm：否则下一次打开快照会误读旧日志。"""
    from pathlib import Path
    conn = get_conn(tmp_path / "main.db")
    init_schema(conn, 2, chunk_size=64)
    _seed(conn)
    snaps = _snapshots(conn, tmp_path / "backups")
    purge_snapshots(conn, tmp_path / "backups")
    for snap in snaps:
        assert not Path(str(snap) + "-wal").exists()
        assert not Path(str(snap) + "-shm").exists()


def test_rewrite_removes_preexisting_wal_sidecar(tmp_path):
    """历史遗留的 -wal/-shm 必须随原子替换一起清掉，否则旧页会被重放。"""
    from pathlib import Path
    conn = get_conn(tmp_path / "main.db")
    init_schema(conn, 2, chunk_size=64)
    _seed(conn)
    snaps = _snapshots(conn, tmp_path / "backups")
    for snap in snaps:
        Path(str(snap) + "-wal").write_bytes(b"stale")
        Path(str(snap) + "-shm").write_bytes(b"stale")
    purge_snapshots(conn, tmp_path / "backups")
    for snap in snaps:
        assert not Path(str(snap) + "-wal").exists()
        assert not Path(str(snap) + "-shm").exists()
