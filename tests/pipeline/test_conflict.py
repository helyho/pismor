"""pipeline.conflict：候选收集、批量互斥判定、退化规则与同批预判。"""

import pytest

from pismor.pipeline.conflict import (
    LlmUnavailable,
    collect_candidates,
    judge_mutex,
    judge_with_taboo,
    preflight_actions,
)


def _entry(conn, dimension, topic, body="条目正文", *, uid="u",
           status="active", variant="normal", variant_seq=0):
    entry_id = f"{dimension}_{topic}_{variant}_{variant_seq}"
    conn.execute(
        "INSERT INTO entries (user_source,user_id,dimension,topic,id,variant,variant_seq,"
        "confidence,status,body,summary,created_at,updated_at,last_reinforced_at,"
        "degraded_reason,conflict_with,reinforcements,archived_at)"
        " VALUES ('w',?,?,?,?,?,?,0.9,?,?,?,'2026-01-01','2026-01-01','2026-01-01',"
        "NULL,NULL,0,NULL)",
        (uid, dimension, topic, entry_id, variant, variant_seq,
         status, body, body[:20]),
    )
    conn.commit()
    return entry_id


def _candidate(topic, *, dimension="preference", body="新候选正文", quote="用户原话"):
    return {"dimension": dimension, "topic": topic, "body": body,
            "summary": "摘要", "quote": quote}


class BatchLLM:
    def __init__(self, conflicting=None, *, boom=False):
        self.conflicting = list(conflicting or [])
        self.boom = boom
        self.calls = []

    def chat_json(self, system, user, schema):
        self.calls.append(schema["name"])
        if self.boom:
            raise RuntimeError("llm down")
        return {"conflicting": list(self.conflicting), "reason": "test"}


def test_collect_orders_same_topic_first(conn):
    tool = _entry(conn, "taboo", "tool")
    fmt = _entry(conn, "taboo", "output_format")
    style = _entry(conn, "taboo", "style")

    rows = collect_candidates(conn, "w", "u", "preference", "tool")

    assert [r.id for r in rows] == [tool, fmt, style]


def test_judge_batch_single_call_and_second_hit(conn):
    _entry(conn, "taboo", "tool")
    second = _entry(conn, "taboo", "style")
    llm = BatchLLM([second])

    hit = judge_mutex(_candidate("tool"), collect_candidates(
        conn, "w", "u", "preference", "tool"), llm, strict=True)

    assert hit is not None and hit.id == second
    assert llm.calls == ["neighbor_conflict_batch"]


def test_judge_multiple_targets_takes_first_by_rank(conn):
    same = _entry(conn, "taboo", "tool")
    other = _entry(conn, "taboo", "style")
    llm = BatchLLM([other, same])

    hit = judge_mutex(_candidate("tool"), collect_candidates(
        conn, "w", "u", "preference", "tool"), llm, strict=True)

    assert hit is not None and hit.id == same


def test_judge_unknown_id_ignored(conn):
    _entry(conn, "taboo", "tool")
    llm = BatchLLM(["hallucinated"])

    assert judge_mutex(_candidate("tool"), collect_candidates(
        conn, "w", "u", "preference", "tool"), llm, strict=True) is None


def test_judge_missing_llm_strict_raises(conn):
    _entry(conn, "taboo", "tool")

    with pytest.raises(LlmUnavailable):
        judge_mutex(_candidate("tool"), collect_candidates(
            conn, "w", "u", "preference", "tool"), None, strict=True)


def test_judge_missing_llm_falls_back_to_string_rules(conn):
    same = _entry(conn, "taboo", "tool")
    _entry(conn, "taboo", "style")

    hit = judge_mutex(_candidate("tool"), collect_candidates(
        conn, "w", "u", "preference", "tool"), None, strict=False)
    assert hit is not None and hit.id == same

    # 不同名 canonical 且不近似：退化规则不判冲突
    assert judge_mutex(_candidate("verbosity"), collect_candidates(
        conn, "w", "u", "preference", "verbosity"), None, strict=False) is None


def test_judge_llm_error_falls_back(conn):
    same = _entry(conn, "taboo", "tool")
    llm = BatchLLM(boom=True)

    hit = judge_mutex(_candidate("tool"), collect_candidates(
        conn, "w", "u", "preference", "tool"), llm, strict=False)
    assert hit is not None and hit.id == same


def test_judge_splits_batches(conn):
    for index in range(9):
        _entry(conn, "taboo", f"topic_{index}")
    llm = BatchLLM([])

    judge_mutex(_candidate("topic_0"), collect_candidates(
        conn, "w", "u", "preference", "topic_0"), llm, strict=True)

    assert len(llm.calls) == 2


def test_judge_without_quote_returns_none(conn):
    _entry(conn, "taboo", "tool")
    llm = BatchLLM()

    assert judge_with_taboo(
        conn, "w", "u", _candidate("tool", quote=""), llm, strict=True,
    ) is None
    assert llm.calls == []


def test_preflight_includes_same_batch_taboo(conn):
    llm = BatchLLM(["batch:taboo/format"])
    actions = [
        {"op": "ADD", "candidate": {"dimension": "taboo", "topic": "format",
                                    "body": "不要 emoji", "quote": "别用 emoji"}},
        {"op": "ADD", "candidate": {"dimension": "preference", "topic": "format",
                                    "body": "先给结论", "quote": "先给结论"}},
    ]

    preflight = preflight_actions(conn, "w", "u", actions, llm)

    assert set(preflight) == {1}
    target = preflight[1]
    assert target.in_batch is True
    assert (target.dimension, target.topic) == ("taboo", "format")
