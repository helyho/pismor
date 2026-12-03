import shutil
from pathlib import Path

from fastapi.testclient import TestClient

from pismor.admin.config_service import settings_to_data, validate_settings
from pismor.core.config import load_settings
from pismor.core.db import get_conn
from pismor.serving.api import create_app


class FakeLLM:
    def chat_json(self, system, user, schema):
        return {"candidates": []}


def _app(tmp_path: Path) -> TestClient:
    settings_path = tmp_path / "settings.yaml"
    shutil.copy(Path("config/settings.example.yaml"), settings_path)
    text = settings_path.read_text(encoding="utf-8")
    text = text.replace("./data/index.db", str(tmp_path / "index.db"))
    text = text.replace("./config/taxonomy.yaml", str(tmp_path / "taxonomy.yaml"))
    text = text.replace("  enabled: true", "  enabled: false")
    text = text.replace("root: ./backups", f"root: {tmp_path / 'backups'}")
    settings_path.write_text(text, encoding="utf-8")
    shutil.copy(Path("config/taxonomy.yaml"), tmp_path / "taxonomy.yaml")
    settings = load_settings(settings_path)
    return TestClient(create_app(settings, llm=FakeLLM()))


def test_config_read_has_comments(tmp_path):
    client = _app(tmp_path)
    settings = client.get("/admin/api/config/settings")
    assert settings.status_code == 200
    body = settings.json()
    assert body["version"]
    assert "单次请求超时" in body["comments"]["llm.timeout_seconds"]
    assert body["data"]["gate"]["auto_min"] == 0.85

    taxonomy = client.get("/admin/api/config/taxonomy")
    assert taxonomy.status_code == 200
    assert "抽取提示词" in taxonomy.json()["comments"]["dimensions[].guidance"]


def test_settings_save_preserves_comments_and_updates_store(tmp_path):
    client = _app(tmp_path)
    doc = client.get("/admin/api/config/settings").json()
    data = doc["data"]
    data["gate"]["auto_min"] = 0.9
    response = client.put(
        "/admin/api/config/settings",
        json={"expected_version": doc["version"], "data": data},
    )
    assert response.status_code == 200, response.text
    assert response.json()["ok"] is True
    assert client.app.state.settings_store.current().gate.auto_min == 0.9
    assert "单次请求超时" in (tmp_path / "settings.yaml").read_text(encoding="utf-8")
    audit = client.get("/admin/api/system/audit").json()
    assert any(item["action"] == "settings.save" for item in audit["items"])

    stale = client.put(
        "/admin/api/config/settings",
        json={"expected_version": doc["version"], "data": data},
    )
    assert stale.status_code == 409


def test_taxonomy_save_adds_topic_and_keeps_comments(tmp_path):
    client = _app(tmp_path)
    doc = client.get("/admin/api/config/taxonomy").json()
    data = doc["data"]
    data["dimensions"][0]["topics"]["new_topic"] = {}
    response = client.put(
        "/admin/api/config/taxonomy",
        json={"expected_version": doc["version"], "data": data},
    )
    assert response.status_code == 200, response.text
    assert "new_topic" in client.app.state.taxonomy_store.current().dimensions["taboo"].topics
    assert "抽取提示词" in (tmp_path / "taxonomy.yaml").read_text(encoding="utf-8")
    backups = client.get("/admin/api/config/taxonomy/backups")
    assert backups.status_code == 200
    assert backups.json()[0]["kind"] == "taxonomy"


def test_taxonomy_validate_rejects_duplicate_priority(tmp_path):
    client = _app(tmp_path)
    doc = client.get("/admin/api/config/taxonomy").json()
    data = doc["data"]
    data["dimensions"][1]["priority"] = 0
    response = client.post("/admin/api/config/taxonomy/validate", json={"data": data})
    assert response.status_code == 200
    assert response.json()["ok"] is False
    assert any("priority" in item for item in response.json()["errors"])


def test_taxonomy_validate_ignores_topics_outside_vocabulary(tmp_path):
    client = _app(tmp_path)
    conn = get_conn(tmp_path / "index.db")
    try:
        for dim, topic, entry_id, status, variant in [
            ("preference", "weekend_hiking", "orphan_weekend_hiking", "orphan_topic", "orphan"),
            ("preference", "lang:20260101T000000Z:1", "preference_lang:20260101T000000Z:1",
             "archived", "trace"),
            ("taboo", "tool", "taboo_tool", "active", "normal"),
        ]:
            archived = status == "archived"
            conn.execute(
                "INSERT INTO entries (user_source,user_id,dimension,topic,id,variant,variant_seq,"
                "confidence,status,body,summary,created_at,updated_at,last_reinforced_at,"
                "degraded_reason,archived_at)"
                " VALUES ('webchat','u1',?,?,?,?,?,0.9,?,'正文','摘要',"
                "'2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00',"
                "'2026-01-01T00:00:00+00:00',?,?)",
                (dim, topic, entry_id, variant,
                 1 if archived else 0, status,
                 "superseded" if archived else None,
                 "2026-01-01T00:00:00+00:00" if archived else None),
            )
        conn.commit()
    finally:
        conn.close()

    doc = client.get("/admin/api/config/taxonomy").json()
    result = client.post("/admin/api/config/taxonomy/validate", json={"data": doc["data"]}).json()
    assert result["ok"] is True
    assert not result["impact"]


def test_taxonomy_disabled_topic_keeps_stock_but_blocks_hard_delete(tmp_path):
    client = _app(tmp_path)
    conn = get_conn(tmp_path / "index.db")
    try:
        conn.execute(
            "INSERT INTO entries (user_source,user_id,dimension,topic,id,confidence,status,"
            "body,summary,created_at,updated_at,last_reinforced_at)"
            " VALUES ('webchat','u1','preference','lang','preference_lang',"
            "0.9,'active','主语言 Python','主语言Python','2026-01-01T00:00:00+00:00',"
            "'2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00')"
        )
        conn.commit()
    finally:
        conn.close()
    doc = client.get("/admin/api/config/taxonomy").json()
    data = doc["data"]
    pref = next(dim for dim in data["dimensions"] if dim["key"] == "preference")
    del pref["topics"]["lang"]

    removed = client.post("/admin/api/config/taxonomy/validate", json={"data": data}).json()
    assert removed["ok"] is False
    assert any("硬删除" in item for item in removed["errors"])

    pref["topics"]["lang"] = {}
    pref["topics"]["lang"]["disable"] = True
    disabled = client.post("/admin/api/config/taxonomy/validate", json={"data": data}).json()
    assert disabled["ok"] is True
    assert any("停用" in item for item in disabled["warnings"])


def test_taxonomy_disabled_topic_must_be_subset(tmp_path):
    client = _app(tmp_path)
    doc = client.get("/admin/api/config/taxonomy").json()
    data = doc["data"]
    pref = next(dim for dim in data["dimensions"] if dim["key"] == "preference")
    pref["topics"] = list(pref["topics"].keys())
    pref["disabled_topics"] = ["not_in_topics"]
    result = client.post("/admin/api/config/taxonomy/validate", json={"data": data}).json()
    assert result["ok"] is False
    assert any("不在 topics" in item for item in result["errors"])


def test_settings_validate_rejects_zero_per_topic_limit():
    settings = load_settings(Path("config/settings.example.yaml"))
    raw = settings_to_data(settings)
    raw["assembler"]["per_topic_limit"] = 0
    report = validate_settings(raw, settings)
    assert report["ok"] is False
    assert any("per_topic_limit" in item for item in report["errors"])


def test_settings_validate_accepts_normalized_paths():
    settings = load_settings(Path("config/settings.example.yaml"))
    raw = settings_to_data(settings)
    raw["db_path"] = "./data/index.db"
    raw["taxonomy_path"] = "./config/taxonomy.yaml"
    raw["backup"]["root"] = "./backups"

    report = validate_settings(raw, settings)
    assert report["ok"] is True, report["errors"]
    assert not any("只读字段" in item for item in report["errors"])


def test_settings_validate_request_params_must_be_mapping():
    settings = load_settings(Path("config/settings.example.yaml"))
    raw = settings_to_data(settings)
    raw["llm"]["request_params"] = ["temperature", 0]
    report = validate_settings(raw, settings)
    assert report["ok"] is False
    assert any("llm.request_params" in item for item in report["errors"])


def test_settings_validate_request_params_cannot_override_protected():
    settings = load_settings(Path("config/settings.example.yaml"))
    raw = settings_to_data(settings)
    raw["llm"]["request_params"] = {"model": "evil", "temperature": 0}
    report = validate_settings(raw, settings)
    assert report["ok"] is False
    assert any("model" in item for item in report["errors"])


def test_settings_validate_request_params_marks_restart():
    settings = load_settings(Path("config/settings.example.yaml"))
    raw = settings_to_data(settings)
    raw["llm"]["request_params"] = {"temperature": 0}
    report = validate_settings(raw, settings)
    assert report["ok"] is True, report["errors"]
    assert "llm.request_params" in report["restart_required"]
    assert not any(
        path.startswith("llm.request_params") for path in report["applied"]
    )


def test_settings_validate_parses_request_params_json_string():
    settings = load_settings(Path("config/settings.example.yaml"))
    raw = settings_to_data(settings)
    raw["llm"]["request_params"] = (
        '{"thinking": {"type": "enabled"}, "reasoning_effort": "low"}'
    )
    report = validate_settings(raw, settings)
    assert report["ok"] is True, report["errors"]
    assert report["settings"]["llm"]["request_params"] == {
        "thinking": {"type": "enabled"},
        "reasoning_effort": "low",
    }


def test_settings_save_parses_request_params_json_string(tmp_path):
    client = _app(tmp_path)
    doc = client.get("/admin/api/config/settings").json()
    data = doc["data"]
    data["llm"]["request_params"] = (
        '{"thinking": {"type": "enabled"}, "reasoning_effort": "low"}'
    )
    response = client.put(
        "/admin/api/config/settings",
        json={"expected_version": doc["version"], "data": data},
    )
    assert response.status_code == 200, response.text
    assert client.app.state.settings_store.current().llm.request_params == {
        "thinking": {"type": "enabled"},
        "reasoning_effort": "low",
    }


def test_taxonomy_validate_rejects_alias_not_in_topics(tmp_path):
    client = _app(tmp_path)
    doc = client.get("/admin/api/config/taxonomy").json()
    data = doc["data"]
    dim = next(item for item in data["dimensions"] if item["key"] == "preference")
    dim["topics"] = list(dim["topics"].keys())
    dim.setdefault("topic_aliases", {})["错别名"] = "not_in_topics"
    result = client.post("/admin/api/config/taxonomy/validate", json={"data": data}).json()
    assert result["ok"] is False
    assert any(
        "topic_aliases" in item and "not_in_topics" in item for item in result["errors"]
    )


def test_taxonomy_validate_rejects_alias_shadowing_topic(tmp_path):
    client = _app(tmp_path)
    doc = client.get("/admin/api/config/taxonomy").json()
    data = doc["data"]
    dim = next(item for item in data["dimensions"] if item["key"] == "preference")
    dim["topics"]["tool"].setdefault("aliases", []).append("lang")
    result = client.post("/admin/api/config/taxonomy/validate", json={"data": data}).json()
    assert result["ok"] is False
    assert any("同名" in item for item in result["errors"])


def test_taxonomy_save_persists_topic_aliases(tmp_path):
    client = _app(tmp_path)
    doc = client.get("/admin/api/config/taxonomy").json()
    data = doc["data"]
    dim = data["dimensions"][0]
    canonical = next(iter(dim["topics"]))
    dim["topics"][canonical].setdefault("aliases", []).append("测试别名")
    response = client.put(
        "/admin/api/config/taxonomy",
        json={"expected_version": doc["version"], "data": data},
    )
    assert response.status_code == 200, response.text
    saved = client.app.state.taxonomy_store.current().dimensions[dim["key"]]
    assert saved.topic_aliases["测试别名"] == canonical
    assert "测试别名" in (tmp_path / "taxonomy.yaml").read_text(encoding="utf-8")


def test_taxonomy_validate_warns_unknown_override_field(tmp_path):
    client = _app(tmp_path)
    doc = client.get("/admin/api/config/taxonomy").json()
    data = doc["data"]
    identity = next(item for item in data["dimensions"] if item["key"] == "identity")
    identity["topics"] = list(identity["topics"].keys())
    identity["topic_overrides"] = {
        "region": {"sensitive": True, "note": "n", "extra_key": "x"}}
    result = client.post("/admin/api/config/taxonomy/validate", json={"data": data}).json()
    assert result["ok"] is True
    assert any("extra_key" in item for item in result["warnings"])


def test_taxonomy_validate_warns_alias_to_disabled_topic(tmp_path):
    client = _app(tmp_path)
    doc = client.get("/admin/api/config/taxonomy").json()
    data = doc["data"]
    pref = next(item for item in data["dimensions"] if item["key"] == "preference")
    pref["topics"]["lang"]["disable"] = True
    pref["topics"]["lang"].setdefault("aliases", []).append("主语言")
    result = client.post("/admin/api/config/taxonomy/validate", json={"data": data}).json()
    assert result["ok"] is True
    assert any("别名会被丢弃" in item for item in result["warnings"])


def test_taxonomy_multi_to_single_requires_merge(tmp_path):
    client = _app(tmp_path)
    from contextlib import closing

    with closing(get_conn(tmp_path / "index.db")) as conn:
        ts = "2026-01-01T00:00:00+00:00"
        for seq in (0, 1):
            conn.execute(
                "INSERT INTO entries (user_source,user_id,dimension,topic,id,variant,"
                "variant_seq,confidence,status,body,summary,created_at,updated_at,"
                "last_reinforced_at) VALUES ('webchat','u1','preference','tool',?,"
                "'normal',?,0.9,'active','b','s',?,?,?)",
                (f"preference_tool_{seq}", seq, ts, ts, ts))
        conn.commit()

    doc = client.get("/admin/api/config/taxonomy").json()
    data = doc["data"]
    pref = next(dim for dim in data["dimensions"] if dim["key"] == "preference")
    pref["topics"]["tool"]["multi"] = False
    result = client.post(
        "/admin/api/config/taxonomy/validate", json={"data": data}).json()
    assert result["ok"] is False
    assert any("从多值改回单值" in item for item in result["errors"])
