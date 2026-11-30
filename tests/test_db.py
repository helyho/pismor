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
    """绕过默认值造行；约束不变量由数据库触发器兜底。"""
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


_V3_ENTRIES_DDL = """
CREATE TABLE entries (
  user_source TEXT NOT NULL, user_id TEXT NOT NULL,
  dimension TEXT NOT NULL, topic TEXT NOT NULL,
  id TEXT PRIMARY KEY,
  variant TEXT NOT NULL DEFAULT 'normal'
    CHECK (variant IN ('normal','conflict','trace','snapshot')),
  variant_seq INTEGER NOT NULL DEFAULT 0,
  confidence REAL NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('pending_review','orphan_topic','active','degraded','archived')),
  body TEXT NOT NULL,
  summary TEXT NOT NULL,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  last_reinforced_at TEXT NOT NULL,
  degraded_reason TEXT, superseded_by TEXT, topic_new TEXT,
  review_reason TEXT, review_reason_code TEXT,
  conflict_with TEXT, reinforcements INTEGER NOT NULL DEFAULT 0, archived_at TEXT,
  last_seen_at TEXT,
  UNIQUE (user_source, user_id, dimension, topic, variant, variant_seq),
  CHECK (variant <> 'normal' OR variant_seq = 0),
  CHECK (variant <> 'trace' OR status = 'archived'),
  CHECK (variant <> 'snapshot' OR status = 'pending_review'),
  CHECK (variant <> 'normal' OR status <> 'archived'),
  CHECK (variant <> 'conflict' OR status IN ('active','degraded','archived')),
  CHECK (variant <> 'trace' OR (degraded_reason IS 'superseded' AND archived_at IS NOT NULL))
);
"""


def test_v3_entries_migrated_drops_checks_keeps_rows_and_fts(tmp_path):
    """v3 库启动时重建 entries：去 CHECK、保留 rowid、FTS 对齐。"""
    db = tmp_path / "v3.db"
    c = get_conn(db)
    c.executescript(_V3_ENTRIES_DDL)
    c.execute(
        "INSERT INTO entries (user_source,user_id,dimension,topic,id,confidence,status,"
        "body,summary,created_at,updated_at,last_reinforced_at)"
        " VALUES ('w','u','preference','lang','e1',0.9,'active','a','alpha','t','t','t')")
    c.execute("PRAGMA user_version=3")
    c.commit()
    old_rowid = c.execute("SELECT rowid FROM entries WHERE id='e1'").fetchone()[0]
    c.close()

    c2 = get_conn(db)
    init_schema(c2, vec_dimensions=None)

    sql = c2.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='entries'").fetchone()[0]
    assert "CHECK (" not in sql
    assert c2.execute("PRAGMA user_version").fetchone()[0] == 4
    row = c2.execute("SELECT rowid, summary FROM entries WHERE id='e1'").fetchone()
    assert row["rowid"] == old_rowid
    assert row["summary"] == "alpha"
    assert c2.execute("SELECT count(*) FROM mem_fts").fetchone()[0] == 1


def test_entries_constraint_triggers_installed(conn):
    names = {r["name"] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger'"
        " AND name LIKE 'trg_entries_%'")}
    assert names == {
        "trg_entries_enum_bi", "trg_entries_enum_bu",
        "trg_entries_combo_bi", "trg_entries_combo_bu",
    }


def test_entries_constraints_are_droppable(conn):
    """规则放触发器而非 CHECK：删掉触发器即可放开，无需重建表。"""
    conn.execute("DROP TRIGGER trg_entries_enum_bi")
    _insert(conn, status="bogus")
    conn.execute("DELETE FROM entries WHERE status='bogus'")
    assert conn.execute("SELECT count(*) FROM entries").fetchone()[0] == 0


def test_update_trigger_rejects_illegal_variant(conn):
    _insert(conn)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "UPDATE entries SET status='archived', archived_at='t' WHERE id='e1'")
