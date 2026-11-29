"""向量表分区：schema 校验 + 召回按用户隔离（锁定全库 KNN 回归）。"""
import json

import pytest

from pismor.core.db import get_conn, init_schema
from pismor.serving.assembler import _vector_recall

NOW = "2026-11-24T00:00:00+00:00"


def _db(tmp_path, dims=2, chunk_size=64):
    c = get_conn(tmp_path / "p.db")
    init_schema(c, dims, chunk_size=chunk_size)
    return c


def _entry(conn, eid, uid):
    conn.execute(
        "INSERT INTO entries (user_source,user_id,dimension,topic,id,variant,variant_seq,"
        "confidence,status,body,summary,created_at,updated_at,last_reinforced_at,reinforcements)"
        " VALUES ('w',?,'preference',?,?,'normal',0,0.9,'active','b','s',?,?,?,0)",
        (uid, eid, eid, NOW, NOW, NOW))


def _vec(conn, eid, uid, vec):
    conn.execute("INSERT INTO embeddings (entry_id,user_source,user_id,embedding)"
                 " VALUES (?,?,?,?)", (eid, "w", uid, json.dumps(vec)))


def test_init_schema_creates_partitioned_table(tmp_path):
    c = _db(tmp_path)
    ddl = c.execute("SELECT sql FROM sqlite_master WHERE name='embeddings'").fetchone()[0]
    assert "PARTITION KEY" in ddl
    meta = dict(c.execute("SELECT key,value FROM vec_meta").fetchall())
    assert meta == {"layout": "partitioned", "dimensions": "2", "chunk_size": "64"}


def test_init_schema_rejects_legacy_embeddings(tmp_path):
    c = get_conn(tmp_path / "legacy.db")
    c.execute("CREATE VIRTUAL TABLE embeddings USING vec0("
              "entry_id TEXT PRIMARY KEY, user_source TEXT, user_id TEXT, embedding float[2])")
    c.commit()
    with pytest.raises(RuntimeError, match="migrate_vectors"):
        init_schema(c, 2)


def test_init_schema_rejects_dimension_change(tmp_path):
    c = _db(tmp_path)
    with pytest.raises(RuntimeError, match="维度"):
        init_schema(c, 4)


def test_vector_recall_is_isolated_by_user(tmp_path):
    """40 个其他用户占满全局 top-k：旧写法过滤后 0 条，分区写法必须召回本用户。"""
    c = _db(tmp_path)
    query = [1.0, 0.0]
    for i in range(40):
        _entry(c, f"o{i}", "other")
        _vec(c, f"o{i}", "other", query)  # 距离 0，霸占全局 top-20
    _entry(c, "t1", "target")
    _vec(c, "t1", "target", [0.99, 0.14])
    c.commit()

    rows = _vector_recall(c, json.dumps(query), "w", "target", None,
                          top_k=20, min_similarity=-1.0)
    assert [r["id"] for r in rows] == ["t1"]


def test_vector_recall_isolated_by_source_too(tmp_path):
    """同 user_id、不同 source 的近距离向量不得串号：两个分区键都要生效。"""
    c = _db(tmp_path)
    query = [1.0, 0.0]
    c.execute(
        "INSERT INTO entries (user_source,user_id,dimension,topic,id,variant,variant_seq,"
        "confidence,status,body,summary,created_at,updated_at,last_reinforced_at,reinforcements)"
        " VALUES ('other','target','preference','foreign','foreign','normal',0,0.9,'active',"
        "'b','s',?,?,?,0)", (NOW, NOW, NOW))
    c.execute("INSERT INTO embeddings (entry_id,user_source,user_id,embedding)"
              " VALUES ('foreign','other','target',?)", (json.dumps(query),))
    _entry(c, "own", "target")
    _vec(c, "own", "target", [0.99, 0.14])
    c.commit()

    rows = _vector_recall(c, json.dumps(query), "w", "target", None,
                          top_k=20, min_similarity=-1.0)
    assert [r["id"] for r in rows] == ["own"]


def test_vector_recall_applies_dimension_filter(tmp_path):
    c = _db(tmp_path)
    query = [1.0, 0.0]
    for eid, dim in (("p1", "preference"), ("f1", "fact")):
        c.execute(
            "INSERT INTO entries (user_source,user_id,dimension,topic,id,variant,variant_seq,"
            "confidence,status,body,summary,created_at,updated_at,last_reinforced_at,reinforcements)"
            " VALUES ('w','u1',?,?,?,'normal',0,0.9,'active','b','s',?,?,?,0)",
            (dim, eid, eid, NOW, NOW, NOW))
        _vec(c, eid, "u1", query)
    c.commit()

    rows = _vector_recall(c, json.dumps(query), "w", "u1", ["preference"],
                          top_k=20, min_similarity=-1.0)
    assert [r["id"] for r in rows] == ["p1"]
