"""向量巡检计数：缺向量与孤儿向量都要被日批看见。"""
import json

from pismor.core.db import get_conn, init_schema
from pismor.serving.vector_health import vector_health

NOW = "2026-11-24T00:00:00+00:00"


def _entry(conn, eid, *, status="active", variant="normal", uid="u1"):
    conn.execute(
        "INSERT INTO entries (user_source,user_id,dimension,topic,id,variant,variant_seq,"
        "confidence,status,body,summary,created_at,updated_at,last_reinforced_at,reinforcements)"
        " VALUES ('w',?,'preference',?,?,?,?,0.9,?,'b','s',?,?,?,0)",
        (uid, eid, eid, variant, 0 if variant == "normal" else 1, status, NOW, NOW, NOW))
    conn.commit()


def test_counts_missing_and_orphan(tmp_path):
    conn = get_conn(tmp_path / "h.db")
    init_schema(conn, 2, chunk_size=64)
    _entry(conn, "with_vec")
    _entry(conn, "no_vec")
    conn.execute("INSERT INTO embeddings (entry_id,user_source,user_id,embedding)"
                 " VALUES ('with_vec','w','u1',?)", (json.dumps([1.0, 0.0]),))
    conn.execute("INSERT INTO embeddings (entry_id,user_source,user_id,embedding)"
                 " VALUES ('gone','w','u1',?)", (json.dumps([1.0, 0.0]),))
    conn.commit()
    health = vector_health(conn)
    assert health["missing_vectors"] == 1 and health["orphan_vectors"] == 1
    assert health["embeddings_total"] == 2 and health["vector_bloat_ratio"] == 1.0


def test_no_embeddings_table_is_not_a_failure(tmp_path):
    conn = get_conn(tmp_path / "n.db")
    init_schema(conn, None)
    _entry(conn, "e1")
    assert vector_health(conn) == {"missing_vectors": 0, "orphan_vectors": 0,
                                   "embeddings_total": 0, "vector_bloat_ratio": 0.0}
