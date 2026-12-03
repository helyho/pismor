"""多值主题分流：同义强化、不同内容并存；单值主题仍走决策器。"""
from pismor.pipeline.resolver import resolve


def cand(dimension, topic, body):
    return {"dimension": dimension, "topic": topic, "body": body,
            "summary": "摘要", "confidence": 0.9, "kind": "explicit",
            "quote": "对话原文", "topic_new": None}


class RecordingLLM:
    def __init__(self, decision="UPDATE"):
        self.decision = decision
        self.calls = []

    def chat_json(self, system, user, schema):
        self.calls.append((system, user, schema))
        return {"decision": self.decision, "reason": "test"}


def seed(conn, dimension, topic, body, seq, status="active"):
    entry_id = f"{dimension}_{topic}_{seq}"
    ts = "2026-11-01T00:00:00+08:00"
    conn.execute(
        "INSERT INTO entries (user_source,user_id,dimension,topic,id,variant,variant_seq,"
        "confidence,status,body,summary,created_at,updated_at,last_reinforced_at)"
        " VALUES ('w','u',?,?,?,'normal',?,0.9,?,?,'摘要',?,?,?)",
        (dimension, topic, entry_id, seq, status, body, ts, ts, ts))
    conn.commit()
    return entry_id


def test_multi_topic_adds_different_constraint_without_llm(conn, taxonomy):
    seed(conn, "taboo", "format", "别再给我写 Excel 公式", 0)
    llm = RecordingLLM()
    actions = resolve(conn, "w", "u", [cand("taboo", "format", "不要在回答里用 emoji")],
                      llm, taxonomy)
    assert actions[0]["op"] == "ADD"
    assert llm.calls == []


def test_multi_topic_reinforces_similar_row(conn, taxonomy):
    first = seed(conn, "taboo", "format", "不要在回答里用 emoji", 0)
    seed(conn, "taboo", "format", "别再给我写 Excel 公式", 1)
    llm = RecordingLLM()
    actions = resolve(conn, "w", "u", [cand("taboo", "format", "不要用 emoji")], llm, taxonomy)
    assert actions[0]["op"] == "NOOP"
    assert actions[0]["target_id"] == first
    assert llm.calls == []


def test_multi_topic_targets_the_similar_row(conn, taxonomy):
    seed(conn, "taboo", "format", "不要在回答里用 emoji", 0)
    second = seed(conn, "taboo", "format", "别再给我写 Excel 公式", 1)
    actions = resolve(conn, "w", "u", [cand("taboo", "format", "别再给我写 Excel 公式")],
                      RecordingLLM(), taxonomy)
    assert actions[0]["op"] == "NOOP"
    assert actions[0]["target_id"] == second


def test_single_topic_still_asks_the_decision_model(conn, taxonomy):
    seed(conn, "identity", "occupation", "我在一家支付公司做后端工程师", 0)
    llm = RecordingLLM("UPDATE")
    actions = resolve(conn, "w", "u", [cand("identity", "occupation", "我换到一家电商公司")],
                      llm, taxonomy)
    assert actions[0]["op"] == "UPDATE"
    assert len(llm.calls) == 1


def test_pending_row_does_not_block_a_new_multi_entry(conn, taxonomy):
    seed(conn, "taboo", "format", "不要在回答里用 emoji", 0, status="pending_review")
    actions = resolve(conn, "w", "u", [cand("taboo", "format", "不要再输出加粗")],
                      RecordingLLM(), taxonomy)
    assert actions[0]["op"] == "ADD"
