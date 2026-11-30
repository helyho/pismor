"""单条目向量重建接口：补齐、覆盖、拒绝条件与详情里的向量状态。"""
import json
import struct
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pismor.core.config import EmbeddingSettings, LLMSettings, Settings
from pismor.core.db import get_conn
from pismor.serving.api import create_app


REPO = Path(__file__).resolve().parents[2]
VERSION = "2026-01-01T00:00:00+00:00"


class FakeLLM:
    def chat_json(self, system, user, schema):
        return {"candidates": []}


class FakeEmbedder:
    def __init__(self, vector=(0.1, 0.2, 0.3, 0.4)):
        self.vector = list(vector)
        self.texts: list[str] = []

    def embed(self, texts):
        self.texts.extend(texts)
        return [list(self.vector) for _ in texts]


def _settings(tmp_path: Path, *, embedding_enabled: bool) -> Settings:
    return Settings(
        db_path=tmp_path / "vector.db",
        taxonomy_path=REPO / "config" / "taxonomy.yaml",
        llm=LLMSettings(endpoint="http://llm.test", model="m", api_key_env="LLM_API_KEY"),
        embedding=EmbeddingSettings(
            enabled=embedding_enabled, endpoint="", model="", api_key_env="",
            dimensions=4, batch_size=8,
        ),
    )


def _client(tmp_path: Path, *, embedder=None, embedding_enabled: bool = True):
    app = create_app(
        _settings(tmp_path, embedding_enabled=embedding_enabled),
        llm=FakeLLM(),
        embedder=embedder,
    )
    return TestClient(app), tmp_path / "vector.db"


def _insert_entry(
    conn,
    *,
    entry_id="preference_style",
    body="喜欢深色主题",
    status="active",
    variant="normal",
    variant_seq=0,
    degraded_reason=None,
    archived_at=None,
):
    conn.execute(
        "INSERT INTO entries (user_source,user_id,dimension,topic,id,confidence,status,"
        "body,summary,created_at,updated_at,last_reinforced_at,variant,variant_seq,"
        "degraded_reason,archived_at)"
        " VALUES ('webchat','u1','preference','style',?,0.9,?,?,?,?,?,?,?,?,?,?)",
        (entry_id, status, body, body, VERSION, VERSION, VERSION,
         variant, variant_seq, degraded_reason, archived_at),
    )
    conn.commit()
    return entry_id


def _payload(entry_id: str) -> dict:
    return {"user_source": "webchat", "user_id": "u1", "entry_id": entry_id}


def _unit(vector) -> list[float]:
    norm = sum(float(v) * float(v) for v in vector) ** 0.5
    return [float(v) / norm for v in vector]


def test_rebuild_fills_missing_vector_and_audits(tmp_path):
    embedder = FakeEmbedder()
    client, db_path = _client(tmp_path, embedder=embedder)
    with closing(get_conn(db_path)) as conn:
        entry_id = _insert_entry(conn)

    res = client.post("/admin/api/entries/vector/rebuild", json=_payload(entry_id))
    assert res.status_code == 200, res.text
    assert res.json() == {
        "ok": True,
        "id": entry_id,
        "had_vector": False,
        "body_chars": len("喜欢深色主题"),
    }
    assert embedder.texts == ["喜欢深色主题"]
    with closing(get_conn(db_path)) as conn:
        row = conn.execute(
            "SELECT embedding FROM embeddings WHERE entry_id=?", (entry_id,)
        ).fetchone()
        assert row is not None
        raw = struct.unpack("<4f", row["embedding"])
        assert raw == pytest.approx(_unit(embedder.vector), abs=1e-6)
        audit = conn.execute(
            "SELECT actor, action, target FROM admin_audit ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert (audit["actor"], audit["action"], audit["target"]) == (
            "local-admin", "entry.vector.rebuild", entry_id,
        )


def test_rebuild_replaces_existing_vector(tmp_path):
    embedder = FakeEmbedder(vector=(1.0, 0.0, 0.0, 0.0))
    client, db_path = _client(tmp_path, embedder=embedder)
    with closing(get_conn(db_path)) as conn:
        entry_id = _insert_entry(conn)
        conn.execute(
            "INSERT INTO embeddings (entry_id,user_source,user_id,embedding) VALUES (?,?,?,?)",
            (entry_id, "webchat", "u1", json.dumps([0.0, 0.0, 0.0, 1.0])),
        )
        conn.commit()

    res = client.post("/admin/api/entries/vector/rebuild", json=_payload(entry_id))
    assert res.status_code == 200, res.text
    assert res.json()["had_vector"] is True
    with closing(get_conn(db_path)) as conn:
        rows = conn.execute(
            "SELECT embedding FROM embeddings WHERE entry_id=?", (entry_id,)
        ).fetchall()
        assert len(rows) == 1
        raw = struct.unpack("<4f", rows[0]["embedding"])
        assert raw == pytest.approx([1.0, 0.0, 0.0, 0.0], abs=1e-6)


def test_rebuild_rejects_when_embedding_disabled(tmp_path):
    client, db_path = _client(tmp_path, embedder=None, embedding_enabled=False)
    with closing(get_conn(db_path)) as conn:
        entry_id = _insert_entry(conn)

    res = client.post("/admin/api/entries/vector/rebuild", json=_payload(entry_id))
    assert res.status_code == 409
    assert "嵌入服务未启用" in res.json()["detail"]


def test_rebuild_rejects_missing_entry(tmp_path):
    client, _ = _client(tmp_path, embedder=FakeEmbedder())
    res = client.post("/admin/api/entries/vector/rebuild", json=_payload("missing_entry"))
    assert res.status_code == 404
    assert "条目不存在" in res.json()["detail"]


def test_rebuild_rejects_empty_body_and_archived_entry(tmp_path):
    client, db_path = _client(tmp_path, embedder=FakeEmbedder())
    with closing(get_conn(db_path)) as conn:
        empty_id = _insert_entry(conn, entry_id="preference_empty", body="   ")
        archived_id = _insert_entry(
            conn, entry_id="preference_old", status="archived", variant="trace",
            variant_seq=1, degraded_reason="superseded", archived_at=VERSION,
        )

    empty = client.post("/admin/api/entries/vector/rebuild", json=_payload(empty_id))
    assert empty.status_code == 409
    assert "正文为空" in empty.json()["detail"]

    archived = client.post("/admin/api/entries/vector/rebuild", json=_payload(archived_id))
    assert archived.status_code == 409
    assert "召回集合" in archived.json()["detail"]


def test_detail_exposes_vector_state(tmp_path):
    client, db_path = _client(tmp_path, embedder=FakeEmbedder())
    with closing(get_conn(db_path)) as conn:
        entry_id = _insert_entry(conn)

    detail = client.get("/admin/api/review/entry", params=_payload(entry_id))
    assert detail.status_code == 200
    assert detail.json()["entry"]["has_vector"] is False

    assert client.post(
        "/admin/api/entries/vector/rebuild", json=_payload(entry_id)
    ).status_code == 200
    detail = client.get("/admin/api/review/entry", params=_payload(entry_id))
    assert detail.json()["entry"]["has_vector"] is True


def test_detail_reports_unknown_when_embedding_disabled(tmp_path):
    client, db_path = _client(tmp_path, embedder=None, embedding_enabled=False)
    with closing(get_conn(db_path)) as conn:
        entry_id = _insert_entry(conn)

    detail = client.get("/admin/api/review/entry", params=_payload(entry_id))
    assert detail.status_code == 200
    assert detail.json()["entry"]["has_vector"] is None
