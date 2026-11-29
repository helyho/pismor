"""管线编排失败口径：失败必须回滚"已见"标记，重发同一事件可重放。

背景（审查 #1）：intake 先 commit events_seen 再入队后台任务，若 run_pipeline 吞掉异常
且不撤销标记，LLM/嵌入 的瞬时故障会让事件被永久判重丢失。
"""
from pathlib import Path

import pytest

from pismor.core.config import EmbeddingSettings, LLMSettings, Settings
from pismor.pipeline import runner
from pismor.pipeline.intake import intake_event

REPO = Path(__file__).resolve().parent.parent
NOW = "2026-11-24T10:00:00+08:00"


def event(event_id="e1"):
    return {"source": "webchat", "user_ref": "u1", "event_id": event_id,
            "event_type": "conversation", "session_id": "s1", "turn": 1, "ts": NOW,
            "messages": [{"role": "user", "text": "回答短一点"},
                         {"role": "assistant", "text": "好的"}]}


@pytest.fixture
def settings(tmp_path):
    return Settings(
        db_path=tmp_path / "runner.db",
        taxonomy_path=REPO / "config" / "taxonomy.yaml",
        llm=LLMSettings(endpoint="http://llm.test", model="m", api_key_env="LLM_API_KEY"),
        embedding=EmbeddingSettings(enabled=False, endpoint="", model="",
                                    api_key_env="", dimensions=4, batch_size=8),
    )


def _seen(conn):
    return conn.execute("SELECT COUNT(*) c FROM events_seen").fetchone()["c"]


def test_failure_returns_false_and_clears_seen_marker(conn, settings, taxonomy, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("llm 429")

    monkeypatch.setattr(runner, "_run", boom)
    ok, _ = intake_event(conn, event())
    assert ok is True and _seen(conn) == 1

    assert runner.run_pipeline(conn, settings, event(), taxonomy=taxonomy, llm=object()) is False
    assert _seen(conn) == 0  # 撤销已见标记 → 允许重放
    # 同一事件重发不再被判重
    ok2, _ = intake_event(conn, event())
    assert ok2 is True


def test_success_returns_true_and_keeps_seen_marker(conn, settings, taxonomy, monkeypatch):
    called = []

    def ok_run(*args, **kwargs):
        called.append(args[2]["event_id"])

    monkeypatch.setattr(runner, "_run", ok_run)
    intake_event(conn, event())
    assert runner.run_pipeline(conn, settings, event(), taxonomy=taxonomy, llm=object()) is True
    assert called == ["e1"]
    assert _seen(conn) == 1


def test_apply_failure_records_history_without_entry_id(conn, settings, taxonomy, monkeypatch):
    """逐条重放失败：entries.id 未知，review_history.entry_id 必须为 NULL，
    display_key 只能落 note（否则引用字段指向不存在的行）。"""
    from pismor.pipeline import writer

    def boom(*a, **kw):
        raise writer.IllegalTransition("archived")

    monkeypatch.setattr(writer, "apply_actions", boom)
    action = {"candidate": {"dimension": "preference", "topic": "style",
                            "summary": "s", "body": "b", "quote": "q"}}
    assert runner._apply(conn, "webchat", "u1", [action], None,
                         "conversation", "e1", NOW) == []
    row = conn.execute(
        "SELECT entry_id, decision, actor, note FROM review_history").fetchone()
    assert row["entry_id"] is None
    assert row["decision"] == "apply_failed"
    assert row["actor"] == "pipeline"
    assert row["note"].startswith("preference_style: ")


def test_run_links_revive_threshold_to_auto_min(conn, settings, taxonomy, monkeypatch):
    """复活门槛跟随 gate.auto_min：与显式直通门槛联动，而不是硬编码 0.85。"""
    from dataclasses import replace

    captured = {}
    monkeypatch.setattr(runner.extractor, "extract", lambda *a, **k: [])
    monkeypatch.setattr(runner, "_apply", lambda *a, **kw: captured.update(kw))
    tuned = replace(settings, gate=replace(settings.gate, auto_min=0.6))
    runner._run(conn, tuned, event(), taxonomy, None, None)
    assert captured["revive_min_confidence"] == 0.6


# ---- 审查 #3：上报 ts 钳制（未来 5 分钟 / 过去 365 天）----

def _ref_now():
    from datetime import datetime, timezone
    return datetime(2026, 11, 24, 10, 0, tzinfo=timezone.utc)


def test_safe_event_time_clamps_future_ts():
    now = _ref_now()
    assert runner._safe_event_time("2030-01-01T00:00:00+00:00", now) == \
        now.isoformat(timespec="microseconds")


def test_safe_event_time_clamps_ancient_ts():
    now = _ref_now()
    assert runner._safe_event_time("2000-01-01T00:00:00+00:00", now) == \
        now.isoformat(timespec="microseconds")


def test_safe_event_time_keeps_valid_ts():
    now = _ref_now()
    raw = "2026-11-24T09:00:00+08:00"
    assert runner._safe_event_time(raw, now) == raw


def test_safe_event_time_falls_back_when_missing_or_invalid():
    now = _ref_now()
    expected = now.isoformat(timespec="microseconds")
    assert runner._safe_event_time(None, now) == expected
    assert runner._safe_event_time("", now) == expected
    assert runner._safe_event_time("not-a-time", now) == expected
    # 无时区无法与服务器时间比较：不猜 UTC，一律回落
    assert runner._safe_event_time("2026-11-24T10:00:00", now) == expected
