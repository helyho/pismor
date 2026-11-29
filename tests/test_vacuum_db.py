"""主库 VACUUM 回收删除后的空闲页。"""
from scripts.vacuum_db import vacuum

NOW = "2026-11-24T00:00:00+00:00"


def test_vacuum_reclaims_pages_after_delete(conn):
    for i in range(2000):
        conn.execute(
            "INSERT INTO entries (user_source,user_id,dimension,topic,id,variant,variant_seq,"
            "confidence,status,body,summary,created_at,updated_at,last_reinforced_at,reinforcements)"
            " VALUES ('w','u1','preference',?,?,'normal',0,0.9,'active',?,'s',?,?,?,0)",
            (f"t{i}", f"e{i}", "x" * 200, NOW, NOW, NOW))
    conn.commit()
    conn.execute("DELETE FROM entries WHERE rowid % 2 = 0")
    conn.commit()
    stats = vacuum(conn)
    assert stats["pages_after"] < stats["pages_before"]
    assert stats["bytes_after"] < stats["bytes_before"]
