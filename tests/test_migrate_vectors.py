"""向量表迁移：普通表中转（vec0 不支持 RENAME）、保留数据、幂等、报告 NULL 行。"""
import json

import pytest

from pismor.core.db import get_conn, init_schema
from pismor.serving.assembler import _vector_recall
from scripts.migrate_vectors import migrate

NOW = "2026-11-24T00:00:00+00:00"


def _legacy(tmp_path):
    c = get_conn(tmp_path / "legacy.db")
    init_schema(c, None)  # 建 entries/sources 等主表，但不建 embeddings（模拟旧布局）
    c.execute(
        "INSERT INTO entries (user_source,user_id,dimension,topic,id,variant,variant_seq,"
        "confidence,status,body,summary,created_at,updated_at,last_reinforced_at,reinforcements)"
        " VALUES ('w','u1','preference','t1','e1','normal',0,0.9,'active','b','s',?,?,?,0)",
        (NOW, NOW, NOW))
    c.execute("CREATE VIRTUAL TABLE embeddings USING vec0("
              "entry_id TEXT PRIMARY KEY, user_source TEXT, user_id TEXT, embedding float[2])")
    c.execute("INSERT INTO embeddings VALUES ('e1','w','u1',?)", (json.dumps([0.6, 0.8]),))
    c.execute("INSERT INTO embeddings VALUES ('e2','w','u2',?)", (json.dumps([1.0, 0.0]),))
    c.commit()
    return c


def test_migrate_rewrites_legacy_table_and_reports_null_rows(tmp_path):
    c = _legacy(tmp_path)
    stats = migrate(c, chunk_size=64, vacuum=False)
    assert stats["migrated"] is True
    # vec0 的 metadata 列本身不允许 NULL，dropped_null 只是防御性计数
    assert stats["rows"] == 2 and stats["dropped_null"] == 0
    ddl = c.execute("SELECT sql FROM sqlite_master WHERE name='embeddings'").fetchone()[0]
    assert "PARTITION KEY" in ddl and "chunk_size=64" in ddl
    meta = dict(c.execute("SELECT key,value FROM vec_meta").fetchall())
    assert meta == {"layout": "partitioned", "dimensions": "2", "chunk_size": "64"}


def test_migrate_keeps_vectors_queryable(tmp_path):
    c = _legacy(tmp_path)
    migrate(c, chunk_size=64, vacuum=False)
    rows = _vector_recall(c, json.dumps([0.6, 0.8]), "w", "u1", None,
                          top_k=5, min_similarity=-1.0)
    assert [r["id"] for r in rows] == ["e1"]


def test_migrate_is_idempotent(tmp_path):
    c = _legacy(tmp_path)
    migrate(c, chunk_size=64, vacuum=False)
    stats = migrate(c, chunk_size=128, vacuum=False)
    assert stats["migrated"] is False
    assert c.execute("SELECT COUNT(*) c FROM embeddings").fetchone()["c"] == 2


def test_migrated_db_passes_init_schema(tmp_path):
    c = _legacy(tmp_path)
    migrate(c, chunk_size=64, vacuum=False)
    init_schema(c, 2)  # 不应抛「非分区旧布局」或维度不一致
