"""存量向量回填：只补缺失、幂等、不碰归档轨迹行。"""
import pytest

from scripts.backfill_vectors import backfill

NOW = "2026-11-24T00:00:00+00:00"


def _entry(conn, eid, *, status="active", variant="normal", body="正文", uid="u1"):
    trace = variant == "trace"
    conn.execute(
        "INSERT INTO entries (user_source,user_id,dimension,topic,id,variant,variant_seq,"
        "confidence,status,body,summary,created_at,updated_at,last_reinforced_at,reinforcements,"
        "degraded_reason,archived_at)"
        " VALUES ('w',?,'preference',?,?,?,?,0.9,?,?,'摘要',?,?,?,0,?,?)",
        (uid, eid, eid, variant, 1 if trace else 0, status, body, NOW, NOW, NOW,
         "superseded" if trace else None, NOW if trace else None))


def _vec_table(conn):
    conn.execute("CREATE VIRTUAL TABLE embeddings USING vec0("
                 "entry_id TEXT PRIMARY KEY, user_source TEXT PARTITION KEY,"
                 " user_id TEXT PARTITION KEY, embedding float[2], chunk_size=64)")
    conn.commit()


class E:
    def __init__(self):
        self.calls = []

    def embed(self, texts):
        self.calls.append(list(texts))
        return [[3.0, 4.0] for _ in texts]


def test_backfill_fills_every_row_that_can_be_recalled_or_promoted(conn):
    _vec_table(conn)
    _entry(conn, "a1", body="active 缺向量")
    _entry(conn, "p1", status="pending_review", body="待复核缺向量")
    _entry(conn, "o1", status="orphan_topic", variant="orphan", body="观察区缺向量")
    _entry(conn, "t1", status="archived", variant="trace", body="归档轨迹不补")
    conn.commit()

    stats = backfill(conn, E())
    assert stats["scanned"] == 3 and stats["written"] == 3
    keys = {r["entry_id"] for r in conn.execute("SELECT entry_id FROM embeddings").fetchall()}
    assert keys == {"a1", "p1", "o1"}


def test_backfill_is_idempotent(conn):
    _vec_table(conn)
    _entry(conn, "a1")
    conn.commit()
    e = E()
    backfill(conn, e)
    assert e.calls and len(e.calls[0]) == 1
    e.calls.clear()
    stats = backfill(conn, e)
    assert stats["scanned"] == 0 and stats["written"] == 0
    assert e.calls == []


def test_backfill_keeps_existing_vector_untouched(conn):
    _vec_table(conn)
    _entry(conn, "a1", body="已有向量")
    conn.execute("INSERT INTO embeddings VALUES ('a1','w','u1',?)",
                 ('[0.6,0.8]',))
    conn.commit()
    e = E()
    stats = backfill(conn, e)
    assert stats["scanned"] == 0 and e.calls == []


def test_backfill_skips_rows_without_body(conn):
    _vec_table(conn)
    _entry(conn, "a1", body="   ")
    conn.commit()
    stats = backfill(conn, E())
    assert stats["scanned"] == 0 and stats["written"] == 0
