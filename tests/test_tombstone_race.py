"""墓碑竞态：intake 成功后被墓碑跳过的管线必须撤销 seen 标记（审查 #2）。

否则事件永久丢失：恢复用户后重发同一 event_id 会得到 200 deduplicated，
而 docs/Integration.md 3.3 承诺"管线失败可重放"。
"""
from pathlib import Path

import pytest

from pismor.core.config import EmbeddingSettings, LLMSettings, Settings
from pismor.pipeline import runner
from pismor.pipeline.intake import intake_event


REPO = Path(__file__).resolve().parents[1]
NOW = "2026-11-24T10:00:00+08:00"


def event(event_id="e1"):
    return {
        "source": "webchat", "user_ref": "u1", "event_id": event_id,
        "event_type": "conversation", "session_id": "s1", "turn": 1, "ts": NOW,
        "messages": [{"role": "user", "text": "回答短一点"},
                     {"role": "assistant", "text": "好的"}],
    }


@pytest.fixture
def settings(tmp_path):
    return Settings(
        db_path=tmp_path / "race.db",
        taxonomy_path=REPO / "config" / "taxonomy.yaml",
        llm=LLMSettings(endpoint="http://llm.test", model="m", api_key_env="LLM_API_KEY"),
        embedding=EmbeddingSettings(
            enabled=False, endpoint="", model="", api_key_env="",
            dimensions=4, batch_size=8,
        ),
    )


def _seen(conn):
    return conn.execute("SELECT COUNT(*) c FROM events_seen").fetchone()["c"]


def _tombstone(conn, source="webchat", user_id="u1"):
    conn.execute(
        "INSERT INTO tombstones (user_source,user_id,deleted_at,requested_by)"
        " VALUES (?,?,?,?)",
        (source, user_id, NOW, "test"),
    )
    conn.commit()


def test_tombstone_skip_releases_seen_marker(conn, settings, taxonomy):
    ev = event()
    ok, _ = intake_event(conn, ev)
    assert ok is True and _seen(conn) == 1
    _tombstone(conn)

    assert runner.run_pipeline(
        conn, settings, ev, taxonomy=taxonomy, llm=object()) is False
    assert _seen(conn) == 0


def test_replay_after_restore(conn, settings, taxonomy):
    ev = event()
    intake_event(conn, ev)
    _tombstone(conn)
    assert runner.run_pipeline(
        conn, settings, ev, taxonomy=taxonomy, llm=object()) is False

    conn.execute("DELETE FROM tombstones WHERE user_source='webchat' AND user_id='u1'")
    conn.commit()

    ok, ack = intake_event(conn, ev)
    assert ok is True
    assert ack != {"deduplicated": True}


def test_normalized_keys_are_written_back_to_event(conn, settings, taxonomy):
    """管线侧再兜一层：即便调用方绕过 intake，也按归一键判墓碑并回写事件。"""
    ev = event()
    ev["source"] = " webchat "
    _tombstone(conn, "webchat", "u1")

    assert runner.run_pipeline(
        conn, settings, ev, taxonomy=taxonomy, llm=object()) is False
    assert ev["source"] == "webchat"
