"""review_flow：一条用例编排，两个入口共用。"""

from pismor.serving import review_flow
from pismor.serving.review_flow import DecisionRequest, ReviewRuntime, execute_decision

VERSION = "2026-01-01T00:00:00+00:00"


class FakeEmbedder:
    def __init__(self):
        self.calls = []

    def embed(self, texts):
        self.calls.append(list(texts))
        return [[0.1, 0.2]]


class FakeStore:
    def __init__(self):
        self.replaced = []

    def replace(self, taxonomy):
        self.replaced.append(taxonomy)


def _seed(conn, *, body="旧正文", topic="手工模型", status="pending_review",
          dimension="preference", variant="normal", seq=0, entry_id=None):
    eid = entry_id or f"preference_{topic}"
    conn.execute(
        "INSERT INTO entries (user_source,user_id,dimension,topic,id,variant,variant_seq,"
        "confidence,status,body,summary,created_at,updated_at,last_reinforced_at,reinforcements)"
        " VALUES ('webchat','u1',?,?,?,?,?,0.9,?,?,'s',?,?,?,0)",
        (dimension, topic, eid, variant, seq, status, body, VERSION, VERSION, VERSION),
    )
    conn.commit()
    return eid


def _request(eid, **overrides):
    base = dict(
        user_source="webchat", user_id="u1", entry_id=eid,
        decision="confirm", entry_version=VERSION,
    )
    base.update(overrides)
    return DecisionRequest(**base)


def _runtime(taxonomy, **overrides):
    base = dict(taxonomy=taxonomy, embedder=None, backup_root=None, backup_keep=2)
    base.update(overrides)
    return ReviewRuntime(**base)


def test_fix_with_changed_body_precomputes_vector(conn, taxonomy):
    eid = _seed(conn)
    embedder = FakeEmbedder()
    runtime = _runtime(taxonomy, embedder=embedder)
    result = execute_decision(
        conn, _request(eid, decision="fix", body="新正文"), runtime)
    assert result["noop"] is False
    assert embedder.calls == [["新正文"]]


def test_fix_with_same_body_skips_embedder(conn, taxonomy):
    eid = _seed(conn)
    embedder = FakeEmbedder()
    runtime = _runtime(taxonomy, embedder=embedder)
    execute_decision(conn, _request(eid, decision="fix", body="旧正文"), runtime)
    assert embedder.calls == []


def test_confirm_skips_embedder(conn, taxonomy):
    eid = _seed(conn)
    embedder = FakeEmbedder()
    runtime = _runtime(taxonomy, embedder=embedder)
    execute_decision(conn, _request(eid), runtime)
    assert embedder.calls == []


def test_in_txn_hook_runs_inside_transaction(conn, taxonomy):
    eid = _seed(conn)
    seen = []

    def hook(conn_, result):
        seen.append((conn_.in_transaction, result["noop"]))

    execute_decision(conn, _request(eid), _runtime(taxonomy, in_txn=hook))
    assert seen == [(True, False)]


def test_pending_alias_is_committed_after_transaction(conn, taxonomy):
    canon = taxonomy.dimensions["preference"].topics[0]
    eid = _seed(conn)
    store = FakeStore()
    alias_seen_in_txn = []

    def hook(conn_, result):
        alias_seen_in_txn.append(list(store.replaced))

    result = execute_decision(
        conn,
        _request(eid, topic=canon),
        _runtime(taxonomy, taxonomy_store=store, in_txn=hook),
    )
    assert result["rekeyed_to"] == canon
    assert alias_seen_in_txn == [[]]
    assert len(store.replaced) == 1


def test_alias_write_failure_keeps_committed_decision(conn, taxonomy, monkeypatch):
    canon = taxonomy.dimensions["preference"].topics[0]
    eid = _seed(conn)

    def boom(*args, **kwargs):
        raise RuntimeError("file write failed")

    monkeypatch.setattr(review_flow, "write_pending_alias", boom)
    result = execute_decision(
        conn, _request(eid, topic=canon), _runtime(taxonomy))
    assert result["rekeyed_to"] == canon
    row = conn.execute(
        "SELECT topic FROM entries WHERE id=?", (eid,)).fetchone()
    assert row is None or row["topic"] == canon


def test_noop_on_version_mismatch(conn, taxonomy):
    eid = _seed(conn)
    result = execute_decision(
        conn, _request(eid, entry_version="2026-01-02T00:00:00+00:00"),
        _runtime(taxonomy))
    assert result["noop"] is True


def test_confirm_rejects_when_partner_is_taboo(conn, taxonomy):
    """taboo 恒胜：与存活 taboo 互标的普通行不能 confirm 成 active。"""
    conn.execute(
        "INSERT INTO entries (user_source,user_id,dimension,topic,id,confidence,status,"
        "body,summary,created_at,updated_at,last_reinforced_at,reinforcements)"
        " VALUES ('webchat','u1','taboo','lang','taboo_lang',0.9,'active','t','t',?,?,?,0)",
        (VERSION, VERSION, VERSION))
    eid = _seed(conn, topic="lang2")
    conn.execute("UPDATE entries SET conflict_with=? WHERE id=?", ('["taboo_lang"]', eid))
    conn.commit()

    result = execute_decision(conn, _request(eid), _runtime(taxonomy))

    assert result.get("invalid") == "taboo_conflict"
    row = conn.execute("SELECT status FROM entries WHERE id=?", (eid,)).fetchone()
    assert row["status"] == "pending_review"


def test_snapshot_confirm_links_superseded_by(conn, taxonomy):
    """快照因新演进被归档时，superseded_by 指向占用 normal 槽位的新行。"""
    eid = _seed(conn, topic="lang3")
    conn.execute("UPDATE entries SET variant='snapshot', variant_seq=1 WHERE id=?", (eid,))
    conn.execute(
        "INSERT INTO entries (user_source,user_id,dimension,topic,id,confidence,status,"
        "body,summary,created_at,updated_at,last_reinforced_at,reinforcements)"
        " VALUES ('webchat','u1','preference','lang3','preference_lang3_new',0.9,'active',"
        "'new','n',?,?,?,0)",
        (VERSION, VERSION, VERSION))
    conn.commit()

    result = execute_decision(conn, _request(eid), _runtime(taxonomy))

    assert result["noop"] is False
    trace = conn.execute(
        "SELECT variant, status, superseded_by FROM entries WHERE id=?", (eid,)).fetchone()
    assert trace["variant"] == "trace" and trace["status"] == "archived"
    assert trace["superseded_by"] == "preference_lang3_new"


def test_confirm_single_topic_replaces_existing_value(conn, taxonomy):
    old = _seed(conn, dimension="identity", topic="occupation", body="后端工程师",
                status="active", seq=0, entry_id="identity_old")
    new = _seed(conn, dimension="identity", topic="occupation", body="产品经理",
                status="pending_review", seq=1, entry_id="identity_new")

    result = execute_decision(conn, _request(new), _runtime(taxonomy))

    assert result["noop"] is False
    current = conn.execute(
        "SELECT status, variant, variant_seq FROM entries WHERE id=?", (new,)).fetchone()
    assert (current["status"], current["variant"], current["variant_seq"]) == (
        "active", "normal", 0)
    previous = conn.execute(
        "SELECT status, variant FROM entries WHERE id=?", (old,)).fetchone()
    assert (previous["status"], previous["variant"]) == ("archived", "trace")


def test_confirm_multi_topic_keeps_both_rows(conn, taxonomy):
    first = _seed(conn, dimension="taboo", topic="format", body="别用 emoji",
                  status="active", seq=0, entry_id="taboo_format_0")
    second = _seed(conn, dimension="taboo", topic="format", body="别用 Excel 公式",
                   status="pending_review", seq=1, entry_id="taboo_format_1")

    result = execute_decision(conn, _request(second), _runtime(taxonomy))

    assert result["noop"] is False
    rows = {row["id"]: row["status"] for row in conn.execute(
        "SELECT id, status FROM entries WHERE dimension='taboo' AND topic='format'")}
    assert rows == {first: "active", second: "active"}


def test_confirm_merges_into_named_target_row(conn, taxonomy):
    target = _seed(conn, dimension="taboo", topic="format", body="别用 emoji",
                   status="active", seq=0, entry_id="taboo_target")
    source = _seed(conn, dimension="taboo", topic="format", body="别用表格",
                   status="pending_review", seq=1, entry_id="taboo_source")

    result = execute_decision(
        conn, _request(source, target_id=target), _runtime(taxonomy))

    assert result["merged_into_id"] == target
    assert conn.execute("SELECT 1 FROM entries WHERE id=?", (source,)).fetchone() is None
    kept = conn.execute("SELECT status FROM entries WHERE id=?", (target,)).fetchone()
    assert kept["status"] == "active"
