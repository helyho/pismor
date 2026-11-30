from pismor.core import review_reason as rr


def _entry(conn, **over):
    row = {
        "user_source": "w", "user_id": "u", "dimension": "preference",
        "topic": "lang", "id": "e1", "variant": "normal", "variant_seq": 0,
        "confidence": 0.7, "status": "pending_review", "body": "b", "summary": "s",
        "created_at": "t", "updated_at": "v1", "last_reinforced_at": "t",
    }
    row.update(over)
    cols = ",".join(row)
    marks = ",".join("?" * len(row))
    conn.execute(f"INSERT INTO entries ({cols}) VALUES ({marks})", tuple(row.values()))
    conn.commit()


def test_build_gate_reasons():
    _, low = rr.build(rr.GATE_LOW_CONFIDENCE, confidence=0.7, auto_min=0.85)
    assert "0.70" in low and "未达自动入档阈值" in low
    _, inferred = rr.build(rr.GATE_INFERRED, confidence=0.8, auto_min=0.85)
    assert "推断类" in inferred
    assert "禁止自动建桶" in rr.build(rr.GATE_FORCE)[1]
    assert "词表外主题" in rr.build(rr.GATE_ORPHAN)[1]


def test_build_audit_uses_chinese_label():
    code, text = rr.build("audit:instruction_pattern")
    assert code == "audit:instruction_pattern"
    assert text == "审计命中：正文包含指令模式"


def test_derive_prefers_stored_reason(conn):
    row = {"review_reason": "人工原因", "review_reason_code": "manual"}
    assert rr.derive_reason(conn, row) == ("manual", "人工原因")


def test_derive_snapshot_and_conflict(conn):
    _entry(conn, id="s1", variant="snapshot", variant_seq=1)
    _entry(conn, id="c1", variant="conflict", variant_seq=1, status="degraded",
           conflict_with='["s1"]')
    rows = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM entries")}
    assert rr.derive_reason(conn, rows["s1"])[0] == rr.SUPERSEDED
    assert rr.derive_reason(conn, rows["c1"])[0] == rr.CONFLICT


def test_derive_audit_requires_matching_version(conn):
    _entry(conn, updated_at="v2")
    conn.execute(
        "INSERT INTO review_history (entry_id,user_source,user_id,decision,actor,ts,note,entry_version)"
        " VALUES ('e1','w','u','flagged','audit','t','instruction_pattern','v1')")
    conn.commit()
    row = dict(conn.execute("SELECT * FROM entries WHERE id='e1'").fetchone())
    assert rr.derive_reason(conn, row)[0] != "audit:instruction_pattern"
    conn.execute("UPDATE entries SET updated_at='v1' WHERE id='e1'")
    conn.commit()
    row = dict(conn.execute("SELECT * FROM entries WHERE id='e1'").fetchone())
    assert rr.derive_reason(conn, row)[0] == "audit:instruction_pattern"


def test_derive_inferred_low_confidence_and_unknown(conn):
    _entry(conn, id="i1", topic="lang_i", confidence=0.9)
    conn.execute("INSERT INTO sources (entry_id,user_source,user_id,origin_type,"
                 "origin_ref,quote,kind) VALUES ('i1','w','u','text','r','q','inferred')")
    _entry(conn, id="l1", topic="lang_l", confidence=0.7)
    conn.execute("INSERT INTO sources (entry_id,user_source,user_id,origin_type,"
                 "origin_ref,quote,kind) VALUES ('l1','w','u','text','r','q','explicit')")
    _entry(conn, id="x1", topic="lang_x", confidence=0.9)
    conn.execute("INSERT INTO sources (entry_id,user_source,user_id,origin_type,"
                 "origin_ref,quote,kind) VALUES ('x1','w','u','text','r','q','explicit')")
    conn.commit()
    rows = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM entries")}
    assert rr.derive_reason(conn, rows["i1"])[0] == rr.GATE_INFERRED
    assert rr.derive_reason(conn, rows["l1"])[0] == rr.GATE_LOW_CONFIDENCE
    assert rr.derive_reason(conn, rows["x1"])[0] == rr.UNKNOWN
    assert "可能为人工转入" in rr.derive_reason(conn, rows["x1"])[1]
