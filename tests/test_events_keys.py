"""上报键归一：/events 的墓碑预检与 intake 必须与 admin 侧同口径（审查 #1）。

上报方键不做 strip 时，`" u1 "` 会绕过 tombstones('u1')，写出"另一个用户"的
条目；admin 的 check_keys/create_entry 一直按 strip 后校验。
"""
from contextlib import closing
from pathlib import Path

from fastapi.testclient import TestClient

from pismor.core.config import EmbeddingSettings, LLMSettings, Settings
from pismor.core.db import get_conn
from pismor.serving.api import create_app


REPO = Path(__file__).resolve().parents[1]
NOW = "2026-11-24T10:00:00+08:00"


class FakeLLM:
    def chat_json(self, system, user, schema):
        return {"candidates": []}


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        db_path=tmp_path / "keys.db",
        taxonomy_path=REPO / "config" / "taxonomy.yaml",
        llm=LLMSettings(endpoint="http://llm.test", model="m", api_key_env="LLM_API_KEY"),
        embedding=EmbeddingSettings(
            enabled=False, endpoint="", model="", api_key_env="",
            dimensions=4, batch_size=8,
        ),
    )


def _make(tmp_path: Path):
    settings = _settings(tmp_path)
    app = create_app(settings, llm=FakeLLM(), embedder=None)
    return TestClient(app), settings.db_path


def _conv(source="webchat", user_ref="u1", event_id="e1"):
    return {
        "source": source, "user_ref": user_ref, "event_id": event_id,
        "event_type": "conversation", "session_id": "s1", "turn": 1, "ts": NOW,
        "messages": [{"role": "user", "text": "以后都用 Python"}],
    }


def _tombstone(db_path: Path, source: str, user_ref: str) -> None:
    with closing(get_conn(db_path)) as conn, conn:
        conn.execute(
            "INSERT INTO tombstones (user_source,user_id,deleted_at,requested_by)"
            " VALUES (?,?,?,?)",
            (source, user_ref, NOW, "test"),
        )


def test_tombstone_precheck_normalizes_padded_keys(tmp_path):
    client, db_path = _make(tmp_path)
    _tombstone(db_path, "u1", "x")

    res = client.post("/events", json=_conv(source=" u1 ", user_ref=" x "))

    assert res.status_code == 410


def test_padded_only_key_rejected(tmp_path):
    client, _ = _make(tmp_path)

    res = client.post("/events", json=_conv(source="   "))

    assert res.status_code == 422


def test_events_seen_stores_normalized_keys(tmp_path):
    client, db_path = _make(tmp_path)

    res = client.post("/events", json=_conv(source=" webchat ", user_ref=" u1 "))

    assert res.status_code == 202
    with closing(get_conn(db_path)) as conn:
        row = conn.execute("SELECT source FROM events_seen").fetchone()
    assert row["source"] == "webchat"
