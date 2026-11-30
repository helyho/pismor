import sqlite3

import pytest

from pismor.core.db import get_conn, init_schema


def test_schema_tables(conn):
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    names = {r["name"] for r in rows}
    assert {"entries", "sources", "review_history", "events_seen", "pending_clarifications", "tombstones"} <= names

def test_duplicate_key_rejected(conn):
    conn.execute("INSERT INTO entries (user_source,user_id,dimension,topic,id,confidence,status,body,summary,created_at,updated_at,last_reinforced_at) VALUES ('w','u','preference','lang','pref_lang',0.9,'active','a','a','t','t','t')")
    import pytest
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO entries (user_source,user_id,dimension,topic,id,confidence,status,body,summary,created_at,updated_at,last_reinforced_at) VALUES ('w','u','preference','lang','pref_lang',0.9,'active','b','b','t','t','t')")

def test_vec_table_optional(tmp_path):
    c = get_conn(tmp_path / "v.db")
    init_schema(c, vec_dimensions=1024)
    names = {r[0] for r in c.execute("SELECT name FROM sqlite_master")}
    assert "embeddings" in names


def test_legacy_v1_db_rejected(tmp_path):
    """v1 库不再迁移：检测到旧版本直接拒绝，要求删库重建。"""
    c = get_conn(tmp_path / "legacy.db")
    c.execute("CREATE TABLE entries (id TEXT PRIMARY KEY)")
    c.execute("PRAGMA user_version=1")
    c.commit()
    with pytest.raises(RuntimeError, match="不兼容"):
        init_schema(c, vec_dimensions=None)


def _insert(conn, **over):
    """绕过默认值造行；CHECK 不变量由数据库兜底。"""
    row = {
        "user_source": "w", "user_id": "u", "dimension": "preference",
        "topic": "lang", "id": "e1", "variant": "normal", "variant_seq": 0,
        "confidence": 0.9, "status": "active", "body": "a", "summary": "a",
        "created_at": "t", "updated_at": "t", "last_reinforced_at": "t",
        "degraded_reason": None, "superseded_by": None, "topic_new": None,
        "conflict_with": None, "reinforcements": 0, "archived_at": None,
    }
    row.update(over)
    cols = ",".join(row)
    marks = ",".join("?" * len(row))
    conn.execute(f"INSERT INTO entries ({cols}) VALUES ({marks})", tuple(row.values()))


@pytest.mark.parametrize("over", [
    {"variant": "normal", "status": "archived", "archived_at": "t"},
    {"variant": "conflict", "variant_seq": 1, "status": "pending_review"},
])
def test_schema_rejects_illegal_status_variant_pairs(conn, over):
    """normal 不得占 archived 槽位；conflict 不得进复核队列。"""
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, **over)


@pytest.mark.parametrize("over", [
    {"variant": "trace", "variant_seq": 1, "status": "archived",
     "degraded_reason": "stale", "archived_at": "t"},
    {"variant": "trace", "variant_seq": 1, "status": "archived",
     "degraded_reason": "superseded", "archived_at": None},
])
def test_schema_rejects_inconsistent_trace_rows(conn, over):
    """轨迹行必须 archived + reason=superseded + archived_at 非空。"""
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, **over)


def test_init_schema_adds_review_reason_columns(tmp_path):
    db = tmp_path / "old.db"
    c = get_conn(db)
    init_schema(c, vec_dimensions=None)
    c.execute("ALTER TABLE entries DROP COLUMN review_reason")
    c.execute("ALTER TABLE entries DROP COLUMN review_reason_code")
    c.commit()
    c.close()

    c2 = get_conn(db)
    init_schema(c2, vec_dimensions=None)
    cols = {r["name"] for r in c2.execute("PRAGMA table_info(entries)")}
    assert {"review_reason", "review_reason_code"} <= cols
