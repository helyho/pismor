import pytest
from pydantic import ValidationError

from pismor.pipeline.intake import intake_event

CONV = {"source": "webchat", "user_ref": "u1", "event_id": "e1", "event_type": "conversation",
        "session_id": "s1", "turn": 1, "ts": "2026-11-24T10:00:00+08:00",
        "messages": [{"role": "user", "text": "以后都用 Python"}]}

def test_first_event_processed(conn):
    ok, ack = intake_event(conn, CONV)
    assert ok and not ack.get("deduplicated")
    assert conn.execute("SELECT COUNT(*) c FROM events_seen").fetchone()["c"] == 1

def test_duplicate_event_deduplicated(conn):  # Review Focus #1
    intake_event(conn, CONV)
    ok, ack = intake_event(conn, CONV)
    assert not ok and ack == {"deduplicated": True}

def test_hash_fallback_event_id(conn):
    ev = dict(CONV, event_id=None)
    ok, _ = intake_event(conn, ev)
    assert ok
    row = conn.execute("SELECT event_id FROM events_seen").fetchone()
    assert row["event_id"] and row["event_id"].startswith("sha256:")

def test_unknown_event_type_rejected(conn):
    with pytest.raises(ValidationError):
        intake_event(conn, dict(CONV, event_id="e2", event_type="audio"))

def test_text_over_8192_rejected(conn):  # Review Important #1：8K 硬顶，拒绝且不落库
    ev = {"source": "docs", "user_ref": "u1", "event_id": "e10", "event_type": "text",
          "ts": "2026-11-24T09:00:00+08:00", "content": "x" * 8193}
    with pytest.raises(ValidationError):
        intake_event(conn, ev)
    assert conn.execute("SELECT COUNT(*) c FROM events_seen").fetchone()["c"] == 0
    assert conn.execute("SELECT COUNT(*) c FROM entries").fetchone()["c"] == 0


def test_max_content_chars_configurable(conn):
    ev = {"source": "docs", "user_ref": "u1", "event_id": "e12", "event_type": "text",
          "ts": "2026-11-24T09:00:00+08:00", "content": "x" * 50}
    with pytest.raises(ValidationError):  # 上限收紧到 10：50 字符被拒且不落库
        intake_event(conn, dict(ev), max_content_chars=10)
    assert conn.execute("SELECT COUNT(*) c FROM events_seen").fetchone()["c"] == 0
    ok, _ = intake_event(conn, dict(ev), max_content_chars=100)  # 放宽到 100：放行
    assert ok

@pytest.mark.parametrize("field", ["source", "user_ref", "session_id", "ts"])
def test_missing_required_field_rejected(conn, field):  # Review Important #1：缺必填字段拒绝且不落库
    ev = {k: v for k, v in CONV.items() if k != field} | {"event_id": "e11"}
    with pytest.raises(ValidationError):
        intake_event(conn, ev)
    assert conn.execute("SELECT COUNT(*) c FROM events_seen").fetchone()["c"] == 0

def test_text_event_accepted(conn):
    ev = {"source": "docs", "user_ref": "u1", "event_id": "e9", "event_type": "text",
          "ts": "2026-11-24T09:00:00+08:00", "content": "用户本周笔记……"}
    ok, _ = intake_event(conn, ev)
    assert ok


# ---- fix wave 新增：入口校验 / hash 兜底回写 ----

def test_empty_messages_rejected(conn):
    with pytest.raises(ValidationError):
        intake_event(conn, dict(CONV, event_id="e20", messages=[]))
    assert conn.execute("SELECT COUNT(*) c FROM events_seen").fetchone()["c"] == 0


@pytest.mark.parametrize("message", [{"role": "user"}, {"role": "user", "text": " "},
                                     {"role": "system", "text": "x"}])
def test_invalid_message_rejected(conn, message):
    with pytest.raises(ValidationError):
        intake_event(conn, dict(CONV, event_id="e21", messages=[message]))
    assert conn.execute("SELECT COUNT(*) c FROM events_seen").fetchone()["c"] == 0


@pytest.mark.parametrize("ts", ["not-a-time", "2026-11-24T10:00:00"])
def test_invalid_ts_rejected(conn, ts):
    # 无时区/非 ISO 的 ts 会让 julianday 归 NULL，降级/归档静默失效
    with pytest.raises(ValidationError):
        intake_event(conn, dict(CONV, event_id="e22", ts=ts))
    assert conn.execute("SELECT COUNT(*) c FROM events_seen").fetchone()["c"] == 0


def test_hash_fallback_writes_back_event_id(conn):
    ev = dict(CONV, event_id=None)
    ok, ack = intake_event(conn, ev)
    assert ok and ev["event_id"] == ack["event_id"] and ev["event_id"].startswith("sha256:")


def test_conversation_requires_user_message(conn):
    # 仅 assistant 的对话无记忆证据，入口即拒（避免 force_extract 空转）
    with pytest.raises(ValidationError):
        intake_event(conn, dict(CONV, event_id="e23",
                                messages=[{"role": "assistant", "text": "好的"}]))
    assert conn.execute("SELECT COUNT(*) c FROM events_seen").fetchone()["c"] == 0


def test_force_extract_defaults_false(conn):
    ev = dict(CONV, event_id="e25")
    ok, _ = intake_event(conn, ev)
    assert ok and ev["force_extract"] is False


def test_force_extract_normalized_to_bool(conn):
    # lax 校验会把 "False" 转成 False；必须回写原始 dict，否则 trigger 读到 truthy
    ev = dict(CONV, event_id="e26", force_extract="False")
    ok, _ = intake_event(conn, ev)
    assert ok and ev["force_extract"] is False


def test_force_extract_accepts_null(conn):
    # 可选布尔：null 等价未传，不应 422
    ev = dict(CONV, event_id="e27", force_extract=None)
    ok, _ = intake_event(conn, ev)
    assert ok and ev["force_extract"] is False


def test_default_event_type_written_back(conn):
    # 省略 event_type 的 conversation 必须回写，否则 runner 当成 text 跳过触发分级
    ev = {k: v for k, v in CONV.items() if k != "event_type"} | {"event_id": "e28"}
    ok, _ = intake_event(conn, ev)
    assert ok and ev["event_type"] == "conversation"


# ---- P1-4：对话消息体积上限（防止放大 LLM 成本与落库体积） ----

def _conversation(messages, event_id="e30"):
    return dict(CONV, event_id=event_id, messages=messages)


def test_too_many_messages_rejected(conn):
    from pismor.pipeline.intake import ContentTooLong
    msgs = [{"role": "user", "text": f"第{i}条"} for i in range(101)]
    with pytest.raises(ContentTooLong, match="超过上限"):
        intake_event(conn, _conversation(msgs))
    assert conn.execute("SELECT COUNT(*) c FROM events_seen").fetchone()["c"] == 0


def test_message_too_long_rejected(conn):
    from pismor.pipeline.intake import ContentTooLong
    msgs = [{"role": "user", "text": "x" * 8193}]
    with pytest.raises(ContentTooLong, match="超过上限"):
        intake_event(conn, _conversation(msgs))
    assert conn.execute("SELECT COUNT(*) c FROM events_seen").fetchone()["c"] == 0


def test_total_message_chars_rejected(conn):
    from pismor.pipeline.intake import ContentTooLong
    msgs = [{"role": "user", "text": "x" * 300} for _ in range(3)]
    with pytest.raises(ContentTooLong, match="超过上限"):
        intake_event(conn, _conversation(msgs), max_total_chars=500)
    assert conn.execute("SELECT COUNT(*) c FROM events_seen").fetchone()["c"] == 0
    # 边界值放行：总量恰等于上限
    ok, _ = intake_event(conn, _conversation(msgs, event_id="e31"), max_total_chars=900)
    assert ok


# ---- 审查 #4：输入边界 / #1：键归一 ----

def test_event_id_max_length_enforced(conn):
    with pytest.raises(ValidationError):
        intake_event(conn, dict(CONV, event_id="x" * 257))
    ok, _ = intake_event(conn, dict(CONV, event_id="x" * 256))
    assert ok


def test_negative_turn_rejected(conn):
    with pytest.raises(ValidationError):
        intake_event(conn, dict(CONV, event_id="e40", turn=-1))


def _text_event(**overrides):
    ev = {"source": "docs", "user_ref": "u1", "event_id": "e41",
          "event_type": "text", "ts": "2026-11-24T09:00:00+08:00", "content": "正文"}
    ev.update(overrides)
    return ev


def test_text_title_max_length_enforced(conn):
    with pytest.raises(ValidationError):
        intake_event(conn, _text_event(title="x" * 201))
    ok, _ = intake_event(conn, _text_event(title="x" * 200))
    assert ok


def test_text_origin_ref_max_length_enforced(conn):
    with pytest.raises(ValidationError):
        intake_event(conn, _text_event(event_id="e42", origin_ref="x" * 513))
    ok, _ = intake_event(conn, _text_event(event_id="e43", origin_ref="x" * 512))
    assert ok


def test_keys_are_stripped_and_written_back(conn):
    """上报键与 admin 侧 strip 同口径：落库与回写都用归一值（审查 #1）。"""
    ev = dict(CONV, event_id="e44", source="  webchat  ", user_ref=" u1 ")
    ok, _ = intake_event(conn, ev)
    assert ok
    assert ev["source"] == "webchat" and ev["user_ref"] == "u1"
    row = conn.execute("SELECT source FROM events_seen").fetchone()
    assert row["source"] == "webchat"


# ---- 审查修复 #4：字段长度/范围 ----

def test_event_id_too_long_rejected(conn):
    with pytest.raises(ValidationError):
        intake_event(conn, dict(CONV, event_id="e" * 257))
    assert conn.execute("SELECT COUNT(*) c FROM events_seen").fetchone()["c"] == 0


def test_event_id_boundary_accepted(conn):
    ok, _ = intake_event(conn, dict(CONV, event_id="e" * 256))
    assert ok


@pytest.mark.parametrize("turn", [-1, 1_000_001])
def test_turn_out_of_range_rejected(conn, turn):
    with pytest.raises(ValidationError):
        intake_event(conn, dict(CONV, event_id="e40", turn=turn))
    assert conn.execute("SELECT COUNT(*) c FROM events_seen").fetchone()["c"] == 0


def test_text_title_too_long_rejected(conn):
    ev = {"source": "docs", "user_ref": "u1", "event_id": "e41", "event_type": "text",
          "ts": "2026-11-24T09:00:00+08:00", "content": "笔记", "title": "t" * 201}
    with pytest.raises(ValidationError):
        intake_event(conn, ev)
    assert conn.execute("SELECT COUNT(*) c FROM events_seen").fetchone()["c"] == 0


def test_text_origin_ref_too_long_rejected(conn):
    ev = {"source": "docs", "user_ref": "u1", "event_id": "e42", "event_type": "text",
          "ts": "2026-11-24T09:00:00+08:00", "content": "笔记", "origin_ref": "o" * 513}
    with pytest.raises(ValidationError):
        intake_event(conn, ev)
    assert conn.execute("SELECT COUNT(*) c FROM events_seen").fetchone()["c"] == 0


def test_text_optional_field_boundaries_accepted(conn):
    ev = {"source": "docs", "user_ref": "u1", "event_id": "e43", "event_type": "text",
          "ts": "2026-11-24T09:00:00+08:00", "content": "笔记",
          "title": "t" * 200, "origin_ref": "o" * 512}
    ok, _ = intake_event(conn, ev)
    assert ok


def test_padded_keys_normalized_on_intake(conn):
    """上报键 strip 后落库，并与 admin 侧口径一致（审查 #1）。"""
    ev = dict(CONV, source=" webchat ", user_ref=" u1 ", event_id="e44")
    ok, _ = intake_event(conn, ev)
    assert ok
    assert ev["source"] == "webchat" and ev["user_ref"] == "u1"
    row = conn.execute("SELECT source FROM events_seen").fetchone()
    assert row["source"] == "webchat"
