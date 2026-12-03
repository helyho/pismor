"""每日聚合测试：orphan 启用/废弃/audit 队列、衰减、归档、复核超期、澄清过期、时区混算。

时区一致性（计划裁决 8）：created_at/issued_at 存带 +08:00 后缀的 ISO，now 注入纯日期或
带时区 ISO，SQLite julianday 对两者均归一到 UTC 后混算——边界用例钉死不误删/不漏删。
"""
import shutil
from pathlib import Path

import pytest
import yaml

from pismor.core.keys import new_id
from pismor.pipeline.aggregator import run_daily
from pismor.pipeline.writer import apply_actions
from pismor.core.taxonomy import load_taxonomy
from pismor.pipeline.extractor import extract as _extract
from pismor.pipeline.normalize import normalize

REPO = Path(__file__).resolve().parent.parent
NOW = "2026-12-24T10:00:00+08:00"


class FakeLLM:
    """记录调用的假 LLM；默认回复 merge_to 语言桶。

    alias_reply 仅作用于 schema.name == "topic_alias_expansion" 的调用，用于模拟扩写；
    Exception 实例表示扩写调用失败。
    """

    def __init__(self, reply=None, *, alias_reply=None):
        self.reply = reply or {"action": "merge_to", "dimension": "preference", "topic": "lang"}
        self.alias_reply = alias_reply
        self.calls = []

    def chat_json(self, system, user, schema):
        self.calls.append((system, user, schema))
        if schema.get("name") == "topic_alias_expansion":
            if isinstance(self.alias_reply, Exception):
                raise self.alias_reply
            if self.alias_reply is not None:
                return self.alias_reply
            return {"aliases": []}
        return self.reply


def _entry(conn, *, us="w", uid="u1", dim="preference", topic="orphan",
           variant=None, status="orphan_topic", topic_new=None, confidence=0.9,
           created="2026-12-10T09:00:00+08:00", updated=None, reinforced=None,
           body="偏好简短回复", summary="简短回复", reinforcements=0):
    updated = updated or created
    reinforced = reinforced or created
    if variant is None:
        variant = "orphan" if status == "orphan_topic" else "normal"
    entry_id = new_id()
    conn.execute(
        "INSERT INTO entries (user_source,user_id,dimension,topic,id,variant,confidence,status,"
        "body,summary,created_at,updated_at,last_reinforced_at,topic_new,reinforcements)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (us, uid, dim, topic, entry_id, variant, confidence, status, body, summary,
         created, updated, reinforced, topic_new, reinforcements))
    conn.execute(
        "INSERT INTO sources (entry_id,user_source,user_id,origin_type,origin_ref,quote,kind)"
        " VALUES (?,?,?,?,?,?,?)",
        (entry_id, us, uid, "conversation", "s1:1", "回答短一点", "explicit"))
    return entry_id


def _seed_orphans(conn, topic_new="回复要简短", n=3, dim="preference",
                  created="2026-12-10T09:00:00+08:00", uid_base=1,
                  same_user=True, uid="u1", topic_start=0, summary="简短回复"):
    # 新口径：同 (dimension, topic) 一行，复现次数累加在 reinforcements。
    if same_user:
        return _entry(conn, uid=uid, dim=dim, topic=topic_new, topic_new=topic_new,
                      created=created, summary=summary,
                      reinforcements=max(0, n - 1))
    for i in range(n):
        _entry(conn, uid=f"u{uid_base + i}", dim=dim, topic=topic_new,
               topic_new=topic_new, created=created, summary=summary)
    return conn


@pytest.fixture
def fake_llm_merge():
    return FakeLLM()


@pytest.fixture
def fake_llm_new_topic():
    return FakeLLM({"action": "new_topic", "dimension": "preference", "topic": "brevity"})


@pytest.fixture
def fake_llm_sensitive():
    return FakeLLM({"action": "merge_to", "dimension": "identity", "topic": "region"})


@pytest.fixture
def fake_llm_merge_offvocab():
    # merge_to 指向词表外 topic（拼写漂移/幻觉场景）
    return FakeLLM({"action": "merge_to", "dimension": "preference", "topic": "oddtopic"})


@pytest.fixture
def fake_llm_invalid_action():
    # action 白名单外的输出
    return FakeLLM({"action": "activate_all", "dimension": "preference", "topic": "lang"})


@pytest.fixture
def seeded_orphans_3(conn):
    return _seed_orphans(conn)


@pytest.fixture
def seeded_orphans_1(conn):
    # 65 天前入库的单行观察条目：超期未达门槛 → 废弃
    return _seed_orphans(conn, n=1, created="2026-10-20T09:00:00+08:00")


@pytest.fixture
def seeded_orphans_fresh_2(conn):
    # 2 行新鲜观察条目：未达门槛且未超期 → 继续观察
    return _seed_orphans(conn, n=2)


@pytest.fixture
def seeded_taboo_orphan(conn):
    # taboo 维度词表外候选且已超期：禁自动建桶也禁物理废弃 → 只进人工队列
    return _entry(conn, dim="taboo", topic_new="不上传代码到云端",
                  created="2026-10-20T09:00:00+08:00")


@pytest.fixture
def seeded_stale_active(conn):
    # 100 天无强化 + 低置信 → 衰减；updated_at 保持近期 → 不会被同轮归档
    return _entry(conn, dim="preference", topic="verbosity", status="active",
                  confidence=0.6, created="2026-12-14T09:00:00+08:00",
                  updated="2026-12-14T09:00:00+08:00",
                  reinforced="2026-09-15T09:00:00+08:00")


@pytest.fixture
def seeded_stale_taboo(conn):
    return _entry(conn, dim="taboo", topic="tool", status="active",
                  confidence=0.6, created="2026-12-14T09:00:00+08:00",
                  updated="2026-12-14T09:00:00+08:00",
                  reinforced="2026-09-15T09:00:00+08:00",
                  body="表格类结果不用 Excel 公式", summary="禁 Excel")


@pytest.fixture
def seeded_degraded_old(conn):
    # degraded 且 180 天无任何更新 → 归档
    return _entry(conn, dim="preference", topic="format", status="degraded",
                  confidence=0.5, created="2026-05-01T09:00:00+08:00",
                  updated="2026-05-01T09:00:00+08:00",
                  reinforced="2026-05-01T09:00:00+08:00",
                  body="偏好 markdown 输出", summary="markdown")


@pytest.fixture
def seeded_degraded_old_conflict(conn):
    # degraded 冲突副本 180 天无更新：不占 normal 槽位，归档规则不应改动它
    entry_id = _entry(conn, dim="preference", topic="format", status="degraded",
                      confidence=0.5, created="2026-05-01T09:00:00+08:00",
                      updated="2026-05-01T09:00:00+08:00",
                      body="偏好 markdown 输出", summary="markdown")
    conn.execute(
        "UPDATE entries SET variant='conflict', variant_seq=1 WHERE id=?", (entry_id,))
    return entry_id


@pytest.fixture
def seeded_old_pending_review(conn):
    return _entry(conn, dim="preference", topic="style", status="pending_review",
                  created="2026-12-04T09:00:00+08:00",
                  updated="2026-12-04T09:00:00+08:00")


@pytest.fixture
def seeded_fresh_pending_review(conn):
    return _entry(conn, dim="fact", topic="family", status="pending_review",
                  created="2026-12-17T09:00:00+08:00",
                  updated="2026-12-17T09:00:00+08:00",
                  body="女儿九月上小学", summary="女儿上学")


@pytest.fixture
def taxonomy_writable(tmp_path):
    dst = tmp_path / "taxonomy.yaml"
    shutil.copy(REPO / "config" / "taxonomy.yaml", dst)
    return load_taxonomy(dst)


def test_orphan_activated_after_threshold(conn, seeded_orphans_3, taxonomy, fake_llm_merge):
    stats = run_daily(conn, taxonomy, fake_llm_merge, auto_activate=True, now=NOW)
    # 单用户复现≥3次/30天 → 该用户组整体进入判定；一行转正，不留观察区行
    assert stats["activated"] == 1
    assert stats["merged"] == 1
    assert conn.execute(
        "SELECT COUNT(*) c FROM entries WHERE status='orphan_topic'").fetchone()["c"] == 0
    row = conn.execute(
        "SELECT status, topic, dimension, id, topic_new FROM entries WHERE status='active'"
    ).fetchone()
    assert row["status"] == "active" and row["topic"] == "lang" and row["topic_new"] is None
    assert row["dimension"] == "preference" and len(row["id"]) == 32
    # re-key 只改 dimension/topic，id 稳定，证据链 entry_id 不变
    assert conn.execute(
        "SELECT COUNT(*) c FROM sources WHERE entry_id=?", (row["id"],)
    ).fetchone()["c"] == 1


def test_orphan_new_topic_activated_and_yaml(conn, taxonomy_writable, fake_llm_new_topic):
    _seed_orphans(conn)
    before = taxonomy_writable.path.read_text(encoding="utf-8")
    stats = run_daily(conn, taxonomy_writable, fake_llm_new_topic, auto_activate=True, now=NOW)
    assert stats["activated"] == 1
    row = conn.execute(
        "SELECT status, topic, dimension FROM entries WHERE status='active'").fetchone()
    assert (row["status"], row["topic"], row["dimension"]) == ("active", "brevity", "preference")
    import yaml
    raw = yaml.safe_load(taxonomy_writable.path.read_text(encoding="utf-8"))
    pref = next(d for d in raw["dimensions"] if d["key"] == "preference")
    assert "brevity" in pref["topics"]  # 词表追加
    # 自动生成回归样例已追加（基线条数随 taxonomy 演进，不写死）
    assert len(raw["regression_cases"]) == len(yaml.safe_load(before)["regression_cases"]) + 1
    assert raw["regression_cases"][-1]["expect"]["dimension"] == "preference"
    assert before != taxonomy_writable.path.read_text(encoding="utf-8")


def test_orphan_new_topic_queued_when_no_auto_activate(conn, taxonomy_writable, fake_llm_new_topic):
    _seed_orphans(conn)
    before = taxonomy_writable.path.read_text(encoding="utf-8")
    stats = run_daily(conn, taxonomy_writable, fake_llm_new_topic, auto_activate=False, now=NOW)
    assert stats["activated"] == 0
    row = conn.execute("SELECT status FROM entries").fetchone()
    assert row["status"] == "orphan_topic"  # 不转正，进人工队列
    n = conn.execute("SELECT COUNT(*) c FROM review_history WHERE actor='audit'").fetchone()["c"]
    assert n >= 1
    assert taxonomy_writable.path.read_text(encoding="utf-8") == before  # 词表不动


def test_orphan_dropped_below_threshold(conn, seeded_orphans_1, taxonomy, fake_llm_merge):
    stats = run_daily(conn, taxonomy, fake_llm_merge, auto_activate=True, now=NOW)
    assert stats["dropped_orphan"] == 1  # 超期未达门槛
    assert conn.execute("SELECT COUNT(*) c FROM entries").fetchone()["c"] == 0
    assert conn.execute("SELECT COUNT(*) c FROM sources").fetchone()["c"] == 0  # 证据链级联清理


def test_orphan_fresh_below_threshold_kept(conn, seeded_orphans_fresh_2, taxonomy, fake_llm_merge):
    stats = run_daily(conn, taxonomy, fake_llm_merge, auto_activate=True, now=NOW)
    assert stats["activated"] == 0 and stats["dropped_orphan"] == 0  # 观察中
    assert conn.execute("SELECT COUNT(*) c FROM entries WHERE status='orphan_topic'").fetchone()["c"] == 1


def test_orphan_old_group_dropped(conn, taxonomy, fake_llm_merge):
    # 3 次命中全部超 30 天：窗口内零复现 → 整组废弃（不再滞留观察区）
    _seed_orphans(conn, n=3, created="2026-10-01T09:00:00+08:00")
    stats = run_daily(conn, taxonomy, fake_llm_merge, auto_activate=True, now=NOW)
    assert stats["activated"] == 0 and stats["dropped_orphan"] == 1
    assert conn.execute("SELECT COUNT(*) c FROM entries").fetchone()["c"] == 0


def test_orphan_below_hits_with_recent_activity_kept(conn, taxonomy, fake_llm_merge):
    # 累计命中 1+1=2 < 3，且最近 30 天有活动 → 保留等复现
    _entry(conn, topic="回复要简短", topic_new="回复要简短", reinforcements=1)
    stats = run_daily(conn, taxonomy, fake_llm_merge, auto_activate=True, now=NOW)
    assert stats["activated"] == 0 and stats["dropped_orphan"] == 0
    c = conn.execute("SELECT COUNT(*) c FROM entries WHERE status='orphan_topic'").fetchone()["c"]
    assert c == 1


def test_cross_user_same_topic_new_does_not_activate(conn, taxonomy, fake_llm_merge):
    # 3 个不同用户各 1 条同 topic_new：按用户隔离后都不足 3 次，不触发也不调 LLM
    _seed_orphans(conn, n=3, same_user=False)
    stats = run_daily(conn, taxonomy, fake_llm_merge, auto_activate=True, now=NOW)
    assert stats["activated"] == 0 and stats["dropped_orphan"] == 0
    assert conn.execute(
        "SELECT COUNT(*) c FROM entries WHERE status='orphan_topic'").fetchone()["c"] == 3
    assert fake_llm_merge.calls == []  # 连归并判定都不该发起


def test_orphan_prompt_isolated_per_user(conn, taxonomy, fake_llm_new_topic):
    # 两个用户各自复现 3 次：分两组判定，每个 prompt 只含本用户 summary
    _seed_orphans(conn, topic_new="甲主题", n=3, uid="u1",
                  summary="甲用户的观察")
    _seed_orphans(conn, topic_new="乙主题", n=3, uid="u2",
                  summary="乙用户的观察")
    run_daily(conn, taxonomy, fake_llm_new_topic, auto_activate=True, now=NOW)
    prompts = [call[1] for call in fake_llm_new_topic.calls
               if call[2].get("name") == "orphan_merge_decision"]
    assert len(prompts) == 2
    jia = next(p for p in prompts if "甲主题" in p)
    yi = next(p for p in prompts if "乙主题" in p)
    assert "甲用户的观察" in jia and "乙用户的观察" not in jia
    assert "乙用户的观察" in yi and "甲用户的观察" not in yi


def test_taboo_orphan_never_auto_activate(conn, seeded_taboo_orphan, taxonomy, fake_llm_merge):
    run_daily(conn, taxonomy, fake_llm_merge, auto_activate=True, now=NOW)
    # taboo 词表外候选只进人工队列: status 仍 orphan_topic 且有 pending 标记（写入 review_history actor=audit）
    c = conn.execute(
        "SELECT COUNT(*) c FROM entries WHERE dimension='taboo' AND status='orphan_topic'"
    ).fetchone()["c"]
    assert c == 1
    n = conn.execute("SELECT COUNT(*) c FROM review_history WHERE actor='audit'").fetchone()["c"]
    assert n == 1


def test_merge_to_sensitive_topic_queued(conn, seeded_orphans_3, taxonomy, fake_llm_sensitive):
    stats = run_daily(conn, taxonomy, fake_llm_sensitive, auto_activate=True, now=NOW)
    assert stats["activated"] == 0  # 归并目标 region 挂 sensitive override → 禁自动转正
    row = conn.execute("SELECT status FROM entries").fetchone()
    assert row["status"] == "orphan_topic"
    n = conn.execute("SELECT COUNT(*) c FROM review_history WHERE actor='audit'").fetchone()["c"]
    assert n == 1


def test_merge_to_offvocab_topic_queued(conn, seeded_orphans_3, taxonomy_writable,
                                        fake_llm_merge_offvocab):
    # merge_to + 词表外 topic：不转正（否则 auto_activate=False 下等效绕过人工队列建桶）
    stats = run_daily(conn, taxonomy_writable, fake_llm_merge_offvocab, auto_activate=True, now=NOW)
    assert stats["activated"] == 0
    row = conn.execute("SELECT status FROM entries").fetchone()
    assert row["status"] == "orphan_topic"
    n = conn.execute("SELECT COUNT(*) c FROM review_history WHERE actor='audit'").fetchone()["c"]
    assert n == 1
    import yaml
    raw = yaml.safe_load(taxonomy_writable.path.read_text(encoding="utf-8"))
    pref = next(d for d in raw["dimensions"] if d["key"] == "preference")
    assert "oddtopic" not in pref["topics"]  # 词表不被污染


def test_invalid_action_queued(conn, seeded_orphans_3, taxonomy, fake_llm_invalid_action):
    # action 白名单 {merge_to, new_topic} 之外 → 整组落 audit，不转正
    stats = run_daily(conn, taxonomy, fake_llm_invalid_action, auto_activate=True, now=NOW)
    assert stats["activated"] == 0
    n = conn.execute("SELECT COUNT(*) c FROM review_history WHERE actor='audit'").fetchone()["c"]
    assert n == 1


def test_llm_failure_leaves_no_writes(conn, seeded_orphans_3, taxonomy):
    # F17：阶段2（无锁 LLM 判定）失败 → 本轮零写入：孤儿行原样保留、无审计行
    class FailingLLM:
        def chat_json(self, system, user, schema):
            raise RuntimeError("llm down")

    with pytest.raises(RuntimeError):
        run_daily(conn, taxonomy, FailingLLM(), auto_activate=True, now=NOW)
    assert conn.execute(
        "SELECT COUNT(*) c FROM entries WHERE status='orphan_topic'").fetchone()["c"] == 1
    assert conn.execute(
        "SELECT COUNT(*) c FROM review_history").fetchone()["c"] == 0


def test_decay_stale(conn, seeded_stale_active, taxonomy):
    stats = run_daily(conn, taxonomy, FakeLLM([]), True, now=NOW)
    assert stats["decayed"] == 1
    assert conn.execute("SELECT status FROM entries").fetchone()["status"] == "degraded"


def test_decay_thresholds_configurable(conn, seeded_stale_active, taxonomy):
    # 默认 90 天阈值命中（100 天无强化 conf 0.6）；放宽到 120 天/0.5 后同条不衰减
    stats = run_daily(conn, taxonomy, FakeLLM([]), True, now=NOW,
                      degrade_days=120, degrade_confidence=0.5)
    assert stats["decayed"] == 0
    assert conn.execute("SELECT status FROM entries").fetchone()["status"] == "active"


def test_taboo_not_decayed_by_time(conn, seeded_stale_taboo, taxonomy):
    stats = run_daily(conn, taxonomy, FakeLLM([]), True, now=NOW)
    assert stats["decayed"] == 0
    assert conn.execute("SELECT status FROM entries").fetchone()["status"] == "active"


def test_decay_covers_active_conflict_without_mark(conn, taxonomy):
    """无待裁决标记的 active conflict 副本同样会陈旧：按 status 衰减，不因 variant 漏网。"""
    _entry(conn, dim="preference", topic="style", status="active", confidence=0.6,
           created="2026-12-14T09:00:00+08:00",
           updated="2026-12-14T09:00:00+08:00",
           reinforced="2026-09-15T09:00:00+08:00")
    conn.execute("UPDATE entries SET variant='conflict', variant_seq=1")
    conn.commit()

    stats = run_daily(conn, taxonomy, FakeLLM([]), True, now=NOW)

    assert stats["decayed"] == 1
    row = conn.execute("SELECT status, degraded_reason FROM entries").fetchone()
    assert row["status"] == "degraded"
    assert row["degraded_reason"] == "stale"


def test_decay_skips_conflict_with_pending_mark(conn, taxonomy):
    """仍带 conflict_with 的冲突副本等人工裁决，不自动衰减（避免把待裁决行打成陈旧噪声）。"""
    _entry(conn, dim="preference", topic="style", status="active", confidence=0.6,
           created="2026-12-14T09:00:00+08:00",
           updated="2026-12-14T09:00:00+08:00",
           reinforced="2026-09-15T09:00:00+08:00")
    conn.execute(
        "UPDATE entries SET variant='conflict', variant_seq=1, conflict_with='[\"other\"]'")
    conn.commit()

    stats = run_daily(conn, taxonomy, FakeLLM([]), True, now=NOW)

    assert stats["decayed"] == 0
    row = conn.execute("SELECT status, degraded_reason FROM entries").fetchone()
    assert row["status"] == "active"
    assert row["degraded_reason"] is None


def test_degraded_archived_after_180d(conn, seeded_degraded_old, taxonomy):
    stats = run_daily(conn, taxonomy, FakeLLM([]), True, now=NOW)
    assert stats["archived"] == 1
    row = conn.execute(
        "SELECT status, archived_at, variant, degraded_reason FROM entries").fetchone()
    assert row["variant"] == "trace" and row["status"] == "archived"
    assert row["archived_at"] == NOW
    # 轨迹行的唯一原因口径：被新版本替代，而非当初的 stale
    assert row["degraded_reason"] == "superseded"
    # 归档让出 normal 唯一槽位（不再以 normal 形态占位）
    assert conn.execute(
        "SELECT COUNT(*) c FROM entries WHERE variant='normal'").fetchone()["c"] == 0


def test_degraded_conflict_archived_when_resolved(conn, seeded_degraded_old_conflict, taxonomy):
    """无待裁决标记的 conflict 副本也是死行：180 天后归档，让出召回/存储。"""
    stats = run_daily(conn, taxonomy, FakeLLM([]), True, now=NOW)
    assert stats["archived"] == 1
    row = conn.execute(
        "SELECT variant, status, archived_at, conflict_with FROM entries").fetchone()
    assert row["variant"] == "conflict" and row["status"] == "archived"
    assert row["archived_at"] == NOW


def test_degraded_conflict_with_mark_not_archived(conn, seeded_degraded_old_conflict, taxonomy):
    """仍有 conflict_with 的冲突副本等人工裁决，日批不得替用户拍板。"""
    conn.execute("UPDATE entries SET conflict_with='[\"other\"]'")
    conn.commit()
    stats = run_daily(conn, taxonomy, FakeLLM([]), True, now=NOW)
    assert stats["archived"] == 0
    row = conn.execute("SELECT variant, status, archived_at FROM entries").fetchone()
    assert row["variant"] == "conflict" and row["status"] == "degraded"
    assert row["archived_at"] is None


def test_orphan_single_row_hits_activate(conn, taxonomy, fake_llm_merge):
    """复现 3 次被合并成同一行（reinforcements=2）也应晋级：门槛看累计命中，不看行数。"""
    _entry(conn, dim="preference", topic="orphan0", topic_new="回复要简短")
    conn.execute("UPDATE entries SET reinforcements=2")
    conn.commit()
    stats = run_daily(conn, taxonomy, fake_llm_merge, auto_activate=True, now=NOW)
    assert stats["activated"] == 1


def test_archived_entry_releases_slot_for_same_topic(conn, seeded_degraded_old, taxonomy):
    """归档转 trace 后，同键新记忆能重新占用 normal 槽位（旧实现会被唯一键静默丢弃）。"""
    run_daily(conn, taxonomy, FakeLLM([]), True, now=NOW)
    cand = {"dimension": "preference", "topic": "format", "body": "偏好纯文本",
            "summary": "纯文本", "confidence": 0.9, "kind": "explicit",
            "quote": "别用 markdown"}
    applied = apply_actions(conn, "w", "u1", [{"op": "ADD", "candidate": cand}],
                            None, "conversation", "s2:1", NOW)
    assert applied
    cur = conn.execute(
        "SELECT * FROM entries WHERE variant='normal' AND topic='format'").fetchone()
    assert cur["status"] == "active" and cur["body"] == "偏好纯文本"


def test_review_expired(conn, seeded_old_pending_review, seeded_fresh_pending_review, taxonomy):
    stats = run_daily(conn, taxonomy, FakeLLM([]), True, now=NOW)
    assert stats["dropped_review"] == 1  # 20 天前的待复核废弃；7 天前的保留
    n = conn.execute(
        "SELECT COUNT(*) c FROM review_history WHERE decision='expired' AND actor='audit'"
    ).fetchone()["c"]
    assert n == 1
    assert conn.execute("SELECT COUNT(*) c FROM entries WHERE status='pending_review'"
                        ).fetchone()["c"] == 1


def test_review_expired_snapshot_counts_from_updated_at(conn, taxonomy):
    """快照的 14 天从转档（updated_at）起算：旧候选刚转 snapshot 不应被立即清掉。"""
    entry_id = _entry(conn, dim="preference", topic="snap", status="pending_review",
                      created="2026-12-04T09:00:00+08:00",
                      updated="2026-12-17T09:00:00+08:00")
    conn.execute("UPDATE entries SET variant='snapshot', variant_seq=1 WHERE id=?",
                 (entry_id,))
    conn.commit()

    stats = run_daily(conn, taxonomy, FakeLLM([]), True, now=NOW)

    assert stats["dropped_review"] == 0
    assert conn.execute("SELECT COUNT(*) c FROM entries WHERE id=?",
                        (entry_id,)).fetchone()["c"] == 1


def test_orphan_drop_cleans_related_rows(conn, taxonomy):
    """废弃观察行必须整条清理：证据、历史、待澄清、其他行的互标/后继引用都不能悬空。"""
    orphan_id = _entry(conn, uid="u1", topic="orphan0", topic_new="回复要简短",
                       created="2026-10-01T09:00:00+08:00",
                       updated="2026-10-01T09:00:00+08:00",
                       reinforced="2026-10-01T09:00:00+08:00")
    other_id = _entry(conn, uid="u1", topic="lang", status="active",
                      created="2026-12-20T09:00:00+08:00")
    conn.execute("UPDATE entries SET conflict_with=? WHERE id=?",
                 (f'["{orphan_id}"]', other_id))
    conn.execute("UPDATE entries SET superseded_by=? WHERE id=?", (orphan_id, other_id))
    conn.execute(
        "INSERT INTO review_history (entry_id,user_source,user_id,decision,actor,ts,entry_version)"
        " VALUES (?,?,?,?,?,?,?)",
        (orphan_id, "w", "u1", "flagged", "audit", "2026-10-02T09:00:00+08:00", "t"))
    conn.execute(
        "INSERT INTO pending_clarifications (user_source,user_id,conflicting_ids,question,issued_at)"
        " VALUES ('w','u1',?,?,?)",
        (f'["{orphan_id}"]', "以哪种为准?", "2026-10-02T09:00:00+08:00"))
    conn.commit()

    stats = run_daily(conn, taxonomy, FakeLLM([]), True, now=NOW)

    assert stats["dropped_orphan"] == 1
    assert conn.execute("SELECT COUNT(*) c FROM entries WHERE id=?",
                        (orphan_id,)).fetchone()["c"] == 0
    assert conn.execute("SELECT COUNT(*) c FROM sources WHERE entry_id=?",
                        (orphan_id,)).fetchone()["c"] == 0
    assert conn.execute("SELECT COUNT(*) c FROM review_history WHERE entry_id=?",
                        (orphan_id,)).fetchone()["c"] == 0
    assert conn.execute("SELECT COUNT(*) c FROM pending_clarifications").fetchone()["c"] == 0
    row = conn.execute("SELECT conflict_with, superseded_by FROM entries WHERE id=?",
                       (other_id,)).fetchone()
    assert row["conflict_with"] is None
    assert row["superseded_by"] is None


def test_review_expired_cleans_related_rows(conn, taxonomy):
    """过期待复核行被物理删除时，关联证据与互标同样要清；只留一条 expired 审计记录。"""
    pending_id = _entry(conn, uid="u1", topic="pending0", status="pending_review",
                        created="2026-12-01T09:00:00+08:00",
                        updated="2026-12-01T09:00:00+08:00",
                        reinforced="2026-12-01T09:00:00+08:00")
    other_id = _entry(conn, uid="u1", topic="lang", status="active",
                      created="2026-12-20T09:00:00+08:00")
    conn.execute("UPDATE entries SET conflict_with=? WHERE id=?",
                 (f'["{pending_id}"]', other_id))
    conn.execute(
        "INSERT INTO pending_clarifications (user_source,user_id,conflicting_ids,question,issued_at)"
        " VALUES ('w','u1',?,?,?)",
        (f'["{pending_id}"]', "以哪种为准?", "2026-12-02T09:00:00+08:00"))
    conn.commit()

    stats = run_daily(conn, taxonomy, FakeLLM([]), True, now=NOW)

    assert stats["dropped_review"] == 1
    assert conn.execute("SELECT COUNT(*) c FROM entries WHERE id=?",
                        (pending_id,)).fetchone()["c"] == 0
    assert conn.execute("SELECT COUNT(*) c FROM sources WHERE entry_id=?",
                        (pending_id,)).fetchone()["c"] == 0
    assert conn.execute("SELECT COUNT(*) c FROM pending_clarifications").fetchone()["c"] == 0
    assert conn.execute("SELECT conflict_with FROM entries WHERE id=?",
                        (other_id,)).fetchone()["conflict_with"] is None
    rows = conn.execute(
        "SELECT decision FROM review_history WHERE entry_id=?", (pending_id,)).fetchall()
    assert [r["decision"] for r in rows] == ["expired"]


def test_clarification_expiry_timezone_boundary(conn, taxonomy):
    # issued_at 带 +08:00（= UTC 2026-12-20T00:00），TTL 7 天到期 = UTC 12-27T00:00
    conn.execute(
        "INSERT INTO pending_clarifications (user_source,user_id,conflicting_ids,question,issued_at)"
        " VALUES ('w','u1','[\"a\",\"b\"]','以哪种为准?','2026-12-20T08:00:00+08:00')")
    conn.commit()
    # now = UTC 2026-12-26T23:59 → 差 6.999 天，未过期不删
    s1 = run_daily(conn, taxonomy, FakeLLM([]), True, now="2026-12-27T07:59:00+08:00")
    assert s1["expired_clarifications"] == 0
    assert conn.execute("SELECT COUNT(*) c FROM pending_clarifications").fetchone()["c"] == 1
    # now = UTC 2026-12-27T00:01 → 差 7.001 天，过期删除
    s2 = run_daily(conn, taxonomy, FakeLLM([]), True, now="2026-12-27T08:01:00+08:00")
    assert s2["expired_clarifications"] == 1
    assert conn.execute("SELECT COUNT(*) c FROM pending_clarifications").fetchone()["c"] == 0


def test_decay_timezone_consistency(conn, taxonomy):
    # last_reinforced_at 两种时区写法（+08:00 与 +00:00）与纯日期 now 混算，均判 >90 天
    _entry(conn, uid="u1", topic="verbosity", status="active", confidence=0.6,
           created="2026-12-14T09:00:00+08:00", updated="2026-12-14T09:00:00+08:00",
           reinforced="2026-09-14T02:00:00+08:00")
    _entry(conn, uid="u2", topic="style", status="active", confidence=0.6,
           created="2026-12-14T09:00:00+08:00", updated="2026-12-14T09:00:00+08:00",
           reinforced="2026-09-20T00:00:00+00:00")
    stats = run_daily(conn, taxonomy, FakeLLM([]), True, now="2026-12-24")
    assert stats["decayed"] == 2
    c = conn.execute("SELECT COUNT(*) c FROM entries WHERE status='degraded'").fetchone()["c"]
    assert c == 2


# ---- fix wave 新增：orphan 组禁止建 taboo 桶 / 多 topic_new 不合并 ----

def test_orphan_group_never_creates_taboo_bucket(conn, taxonomy_writable):
    _seed_orphans(conn)
    before = taxonomy_writable.path.read_text(encoding="utf-8")
    llm = FakeLLM({"action": "new_topic", "dimension": "taboo", "topic": "weirdtool"})
    stats = run_daily(conn, taxonomy_writable, llm, auto_activate=True, now=NOW)
    assert stats["activated"] == 0
    assert taxonomy_writable.path.read_text(encoding="utf-8") == before  # 词表未污染
    assert conn.execute("SELECT COUNT(*) c FROM entries WHERE status='orphan_topic'"
                        ).fetchone()["c"] == 1
    notes = [r["note"] for r in conn.execute(
        "SELECT note FROM review_history WHERE actor='audit'").fetchall()]
    assert any("taboo_new_topic_queued" in n for n in notes)


def test_same_user_multiple_topic_new_not_merged(conn, taxonomy, fake_llm_merge):
    # I-1：同用户不同 topic_new 的观察条目各自成组，不压成一行
    for i, tn in enumerate(("多肉养护", "茶叶品鉴", "小说创作")):
        _entry(conn, uid="u1", topic=f"orphan{i}", topic_new=tn)
    stats = run_daily(conn, taxonomy, fake_llm_merge, auto_activate=True, now=NOW)
    assert stats["activated"] == 0 and stats["dropped_orphan"] == 0
    rows = conn.execute("SELECT topic_new FROM entries WHERE status='orphan_topic'").fetchall()
    assert {r["topic_new"] for r in rows} == {"多肉养护", "茶叶品鉴", "小说创作"}


# ---- fix wave 新增：审计队列幂等 / 词表落盘与内存一致性 / 日批单事务 ----

def test_audit_queue_idempotent_across_runs(conn, seeded_orphans_3, taxonomy,
                                            fake_llm_invalid_action):
    # 同一批仍未处置的 orphan 组：第二轮不再调 LLM，也不再堆 audit 行
    run_daily(conn, taxonomy, fake_llm_invalid_action, auto_activate=True, now=NOW)
    n1 = conn.execute("SELECT COUNT(*) c FROM review_history WHERE actor='audit'"
                      ).fetchone()["c"]
    calls1 = len(fake_llm_invalid_action.calls)
    assert n1 == 1 and calls1 == 1
    run_daily(conn, taxonomy, fake_llm_invalid_action, auto_activate=True, now=NOW)
    n2 = conn.execute("SELECT COUNT(*) c FROM review_history WHERE actor='audit'"
                      ).fetchone()["c"]
    assert n2 == n1
    assert len(fake_llm_invalid_action.calls) == calls1


def test_taxonomy_yaml_not_written_when_transaction_fails(conn, taxonomy_writable,
                                                          fake_llm_new_topic, monkeypatch):
    # 写盘必须在事务提交之后：事务回滚时文件保持原样，内存追加也要撤掉
    from pismor.pipeline import aggregator

    _seed_orphans(conn)
    conn.commit()  # 种子先落库：本用例要验证的是"日批事务整体回滚"
    before = taxonomy_writable.path.read_text(encoding="utf-8")

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(aggregator, "_rekey", boom)
    with pytest.raises(RuntimeError):
        run_daily(conn, taxonomy_writable, fake_llm_new_topic, auto_activate=True, now=NOW)
    assert taxonomy_writable.path.read_text(encoding="utf-8") == before
    assert "brevity" not in taxonomy_writable.dimensions["preference"].topics
    left = conn.execute("SELECT COUNT(*) c FROM entries WHERE status='orphan_topic'"
                        ).fetchone()["c"]
    assert left == 1  # 事务整体回滚


def test_orphan_new_topic_syncs_memory_topics(conn, taxonomy_writable, fake_llm_new_topic):
    # 同轮内后续组合并到刚建的新 topic 时，内存词表必须已包含它
    _seed_orphans(conn)
    run_daily(conn, taxonomy_writable, fake_llm_new_topic, auto_activate=True, now=NOW)
    assert "brevity" in taxonomy_writable.dimensions["preference"].topics


def test_run_daily_keeps_expire_in_same_transaction(conn, taxonomy, monkeypatch):
    # 日批是单事务：澄清过期不得自己提前 commit
    from pismor.pipeline import clarifier as clarifier_mod

    seen = {}
    real = clarifier_mod.expire

    def spy(conn_, now_, **kwargs):
        seen.update(kwargs)
        return real(conn_, now_, **kwargs)

    monkeypatch.setattr(clarifier_mod, "expire", spy)
    run_daily(conn, taxonomy, FakeLLM([]), auto_activate=True, now=NOW)
    assert seen.get("commit") is False


def test_merge_to_disabled_topic_queued(conn, seeded_orphans_3, taxonomy, fake_llm_merge):
    taxonomy.dimensions["preference"].disabled_topics.append("lang")
    stats = run_daily(conn, taxonomy, fake_llm_merge, auto_activate=True, now=NOW)
    assert stats["activated"] == 0
    row = conn.execute("SELECT status FROM entries").fetchone()
    assert row["status"] == "orphan_topic"
    n = conn.execute("SELECT COUNT(*) c FROM review_history WHERE actor='audit'").fetchone()["c"]
    assert n == 1


def test_daily_opens_merge_task_only_over_threshold(conn, taxonomy):
    import json
    for i in range(40):
        _entry(conn, dim="taboo", topic=f"t{i}", status="active")
    _entry(conn, dim="taboo", topic="不要表格", status="active")
    _entry(conn, uid="u2", dim="taboo", topic="tone", status="active")
    stats = run_daily(conn, taxonomy, FakeLLM(), auto_activate=False, now=NOW,
                      taboo_merge_threshold=40)
    assert stats["merge_tasks"] == 1
    rows = conn.execute("SELECT user_id,taboo_count,proposal_json FROM merge_tasks"
                        " WHERE status='open'").fetchall()
    assert [r["user_id"] for r in rows] == ["u1"]  # u2 仅 1 条，不建单
    assert rows[0]["taboo_count"] == 41
    proposal = json.loads(rows[0]["proposal_json"])
    assert "不要表格" in proposal["free_topics"]
    assert "format" in proposal["allowed_topics"]
    # 幂等：再跑一轮不重复建单，只刷新计数
    run_daily(conn, taxonomy, FakeLLM(), auto_activate=False, now=NOW,
              taboo_merge_threshold=40)
    row = conn.execute("SELECT COUNT(*) c FROM merge_tasks WHERE status='open'").fetchone()
    assert row["c"] == 1


def test_merge_to_writes_alias(conn, taxonomy_writable, fake_llm_merge):
    _seed_orphans(conn, topic_new="回复要简短")
    run_daily(conn, taxonomy_writable, fake_llm_merge, auto_activate=True, now=NOW)
    pref = taxonomy_writable.dimensions["preference"]
    assert pref.topic_aliases["回复要简短"] == "lang"
    raw = yaml.safe_load(taxonomy_writable.path.read_text(encoding="utf-8"))
    pref_raw = next(d for d in raw["dimensions"] if d["key"] == "preference")
    assert "回复要简短" in pref_raw["topics"]["lang"]["aliases"]


def test_new_topic_writes_alias(conn, taxonomy_writable, fake_llm_new_topic):
    _seed_orphans(conn, topic_new="回复要简短")
    run_daily(conn, taxonomy_writable, fake_llm_new_topic, auto_activate=True, now=NOW)
    pref = taxonomy_writable.dimensions["preference"]
    assert pref.topic_aliases["回复要简短"] == "brevity"


def test_merge_to_skips_shadow_alias(conn, taxonomy_writable, fake_llm_merge):
    _seed_orphans(conn, topic_new="lang")
    stats = run_daily(conn, taxonomy_writable, fake_llm_merge, auto_activate=True, now=NOW)
    assert stats["activated"] == 1
    assert "lang" not in taxonomy_writable.dimensions["preference"].topic_aliases


def test_unknown_prefix_kept_bare(conn, taxonomy_writable, fake_llm_merge):
    _seed_orphans(conn, topic_new="unknown/回复要简短")
    run_daily(conn, taxonomy_writable, fake_llm_merge, auto_activate=True, now=NOW)
    assert "unknown/回复要简短" in taxonomy_writable.dimensions["preference"].topic_aliases


def test_alias_reverted_when_transaction_fails(conn, taxonomy_writable,
                                               fake_llm_new_topic, monkeypatch):
    from pismor.pipeline import aggregator
    _seed_orphans(conn, topic_new="回复要简短")
    conn.commit()
    monkeypatch.setattr(aggregator, "_rekey", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        run_daily(conn, taxonomy_writable, fake_llm_new_topic, auto_activate=True, now=NOW)
    assert "回复要简短" not in taxonomy_writable.dimensions["preference"].topic_aliases
    raw = yaml.safe_load(taxonomy_writable.path.read_text(encoding="utf-8"))
    pref_raw = next(d for d in raw["dimensions"] if d["key"] == "preference")
    assert all("回复要简短" not in ((spec or {}).get("aliases") or [])
               for spec in pref_raw["topics"].values())



class ExtractLLM:
    """抽取阶段的假 LLM：返回固定 candidates。"""

    def __init__(self, candidates):
        self.reply = {"candidates": candidates}
        self.calls = []

    def chat_json(self, system, user, schema):
        self.calls.append((system, user, schema))
        return self.reply


def test_alias_converges_next_extraction(conn, taxonomy_writable, fake_llm_merge):
    """spec 测试计划 5：日批写别名后，同说法再抽取命中 canonical，不再进观察区。"""
    _seed_orphans(conn, topic_new="回复要简短")
    run_daily(conn, taxonomy_writable, fake_llm_merge, auto_activate=True, now=NOW)
    pref = taxonomy_writable.dimensions["preference"]
    assert pref.topic_aliases["回复要简短"] == "lang"

    llm = ExtractLLM([{
        "dimension": "preference", "topic": "回复要简短",
        "body": "偏好简短回复", "summary": "简短回复", "confidence": 0.9,
        "kind": "explicit", "quote": "回复简短点", "topic_new": None,
    }])
    ev = {"event_type": "text", "source": "d", "user_ref": "u",
          "content": "回复简短点", "ts": "t"}
    out = _extract(normalize(ev), taxonomy_writable, llm, known_ids=[])

    assert len(out) == 1
    assert out[0]["dimension"] == "preference"
    assert out[0]["topic"] == "lang"
    assert "status" not in out[0]  # 命中白名单，不再进 orphan


def test_new_topic_same_as_bare_skips_alias(conn, taxonomy_writable):
    """桶名与裸主题相同时不写别名（alias == canonical 守卫）。"""
    llm = FakeLLM({"action": "new_topic", "dimension": "preference", "topic": "回复要简短"})
    _seed_orphans(conn, topic_new="回复要简短")
    run_daily(conn, taxonomy_writable, llm, auto_activate=True, now=NOW)

    pref = taxonomy_writable.dimensions["preference"]
    assert "回复要简短" in pref.topics
    assert "回复要简短" not in pref.topic_aliases


# ---- new_topic 晋升时 LLM 扩写 alias ----

def _alias_calls(llm):
    return [c for c in llm.calls if c[2].get("name") == "topic_alias_expansion"]


def test_new_topic_expanded_aliases_written(conn, taxonomy_writable):
    llm = FakeLLM({"action": "new_topic", "dimension": "preference", "topic": "brevity"},
                  alias_reply={"aliases": ["简短回复", "回答简洁", "少废话"]})
    _seed_orphans(conn, topic_new="不要太啰嗦")
    stats = run_daily(conn, taxonomy_writable, llm, auto_activate=True, now=NOW)

    pref = taxonomy_writable.dimensions["preference"]
    for alias in ("不要太啰嗦", "简短回复", "回答简洁", "少废话"):
        assert pref.topic_aliases[alias] == "brevity"
    raw = yaml.safe_load(taxonomy_writable.path.read_text(encoding="utf-8"))
    pref_raw = next(d for d in raw["dimensions"] if d["key"] == "preference")
    assert "回答简洁" in pref_raw["topics"]["brevity"]["aliases"]
    assert stats["aliases_added"] == 4
    call = _alias_calls(llm)[0]
    assert "英文 slug" in call[0]           # canonical 语言约束在 system
    assert "不要太啰嗦" in call[1] and "brevity" in call[1]


def test_expanded_aliases_skip_existing_and_invalid(conn, taxonomy_writable):
    # 撞现有 topic / 现有 alias（指向别人）/ canonical 自身 / 含空白：都不写
    llm = FakeLLM({"action": "new_topic", "dimension": "preference", "topic": "brevity"},
                  alias_reply={"aliases": ["lang", "语气", "brevity", "带 空格", "简短回复"]})
    _seed_orphans(conn, topic_new="不要太啰嗦")
    run_daily(conn, taxonomy_writable, llm, auto_activate=True, now=NOW)

    pref = taxonomy_writable.dimensions["preference"]
    assert pref.topic_aliases["语气"] == "style"      # 只增不改
    assert pref.topic_aliases["简短回复"] == "brevity"
    assert "lang" not in pref.topic_aliases
    assert "带 空格" not in pref.topic_aliases


def test_alias_expansion_disabled_by_config(conn, taxonomy_writable):
    llm = FakeLLM({"action": "new_topic", "dimension": "preference", "topic": "brevity"},
                  alias_reply={"aliases": ["简短回复"]})
    _seed_orphans(conn, topic_new="不要太啰嗦")
    stats = run_daily(conn, taxonomy_writable, llm, auto_activate=True, now=NOW,
                      expand_topic_aliases=False)

    assert _alias_calls(llm) == []
    assert stats["activated"] == 1
    pref = taxonomy_writable.dimensions["preference"]
    assert pref.topic_aliases["不要太啰嗦"] == "brevity"
    assert "简短回复" not in pref.topic_aliases


def test_alias_expansion_skipped_when_not_auto_activate(conn, taxonomy_writable):
    llm = FakeLLM({"action": "new_topic", "dimension": "preference", "topic": "brevity"},
                  alias_reply={"aliases": ["简短回复"]})
    _seed_orphans(conn, topic_new="不要太啰嗦")
    stats = run_daily(conn, taxonomy_writable, llm, auto_activate=False, now=NOW)

    assert _alias_calls(llm) == []
    assert stats["activated"] == 0
    assert "简短回复" not in taxonomy_writable.dimensions["preference"].topic_aliases


def test_alias_expansion_skipped_for_taboo(conn, taxonomy_writable):
    # 归并判定把 preference 观察组判成 taboo 新桶：不扩写，且后续走 taboo 禁建桶队列
    llm = FakeLLM({"action": "new_topic", "dimension": "taboo", "topic": "weirdtool"},
                  alias_reply={"aliases": ["奇怪工具"]})
    _seed_orphans(conn, topic_new="奇怪工具")
    stats = run_daily(conn, taxonomy_writable, llm, auto_activate=True, now=NOW)

    assert _alias_calls(llm) == []
    assert stats["activated"] == 0
    assert "奇怪工具" not in taxonomy_writable.dimensions["taboo"].topic_aliases


def test_alias_expansion_skipped_for_existing_topic(conn, taxonomy_writable):
    llm = FakeLLM({"action": "new_topic", "dimension": "preference", "topic": "lang"},
                  alias_reply={"aliases": ["编程语言"]})
    _seed_orphans(conn, topic_new="编程语言")
    stats = run_daily(conn, taxonomy_writable, llm, auto_activate=True, now=NOW)

    assert _alias_calls(llm) == []
    assert stats["activated"] == 1
    # 裸说法仍按现有行为写别名
    assert taxonomy_writable.dimensions["preference"].topic_aliases["编程语言"] == "lang"


def test_alias_expansion_once_per_new_topic_per_round(conn, taxonomy_writable):
    # 两个不同 topic_new 同批判成同一个新桶：只扩写一次
    llm = FakeLLM({"action": "new_topic", "dimension": "preference", "topic": "brevity"},
                  alias_reply={"aliases": ["简短回复"]})
    _seed_orphans(conn, topic_new="甲主题", n=3, uid="u1")
    _seed_orphans(conn, topic_new="乙主题", n=3, uid="u1", topic_start=3)
    run_daily(conn, taxonomy_writable, llm, auto_activate=True, now=NOW)

    assert len(_alias_calls(llm)) == 1
    pref = taxonomy_writable.dimensions["preference"]
    assert pref.topic_aliases["甲主题"] == "brevity"
    assert pref.topic_aliases["乙主题"] == "brevity"


def test_alias_expansion_failure_keeps_promotion(conn, taxonomy_writable, caplog):
    llm = FakeLLM({"action": "new_topic", "dimension": "preference", "topic": "brevity"},
                  alias_reply=RuntimeError("boom"))
    _seed_orphans(conn, topic_new="不要太啰嗦")
    with caplog.at_level("WARNING", logger="mem.aggregator"):
        stats = run_daily(conn, taxonomy_writable, llm, auto_activate=True, now=NOW)

    assert stats["activated"] == 1
    pref = taxonomy_writable.dimensions["preference"]
    assert pref.topic_aliases["不要太啰嗦"] == "brevity"
    assert "topic alias expansion failed" in caplog.text


def test_expanded_alias_reverted_when_transaction_fails(conn, taxonomy_writable, monkeypatch):
    from pismor.pipeline import aggregator
    llm = FakeLLM({"action": "new_topic", "dimension": "preference", "topic": "brevity"},
                  alias_reply={"aliases": ["简短回复"]})
    _seed_orphans(conn, topic_new="不要太啰嗦")
    conn.commit()
    monkeypatch.setattr(
        aggregator, "_rekey",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        run_daily(conn, taxonomy_writable, llm, auto_activate=True, now=NOW)

    pref = taxonomy_writable.dimensions["preference"]
    assert "简短回复" not in pref.topic_aliases
    assert "不要太啰嗦" not in pref.topic_aliases


def test_english_topic_new_skips_bare_alias(conn, taxonomy_writable, fake_llm_merge):
    # 新 topic_new 已是英文 slug：裸别名不再写入（只有中文说法才值得做 alias）。
    _seed_orphans(conn, topic_new="weekend_hiking")
    run_daily(conn, taxonomy_writable, fake_llm_merge, auto_activate=True, now=NOW)
    pref = taxonomy_writable.dimensions["preference"]
    assert "weekend_hiking" not in pref.topic_aliases
