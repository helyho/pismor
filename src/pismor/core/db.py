import sqlite3
from pathlib import Path

import sqlite_vec

from pismor.core import fts as _fts
from pismor.core import tokenizer as _tokenizer

# 2 = variant 重构（id 与 topic 解耦，同主题多形态共存）。不迁移 v1 数据。
# 4 = entries 去掉 DDL CHECK，改由触发器维护：SQLite 无法 ALTER 增删 CHECK，
#     规则变更只能重建表；触发器每次启动 DROP+CREATE，规则可随代码演进。
SCHEMA_VERSION = 4


def _fts_terms(summary):
    """mem_fts 触发器分词 UDF：summary → 空格分隔 token 串（不去重不截断，保 TF）。"""
    return " ".join(_tokenizer.tokenize(summary or ""))


def get_conn(path: Path, check_same_thread: bool = True) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    # 每请求/每后台任务各建独立短连接（api 层不传 check_same_thread），
    # 连接只在自己线程内使用，因此保持默认 True 即可。
    conn = sqlite3.connect(path, check_same_thread=check_same_thread)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.enable_load_extension(True)  # Python 3.12+ 默认禁止扩展加载，需先授权
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)
    conn.execute("SELECT vec_version()")  # 加载 sqlite-vec 扩展
    # mem_fts 触发器分词 UDF（deterministic：同 summary 恒同输出，可进触发器）
    conn.create_function("fts_terms", 1, _fts_terms, deterministic=True)
    return conn


# entries 列定义单一来源：建新表与 v3→v4 重建共用，避免两处漂移。
_ENTRIES_COLUMNS_SQL = """
  user_source TEXT NOT NULL, user_id TEXT NOT NULL,
  dimension TEXT NOT NULL, topic TEXT NOT NULL,
  id TEXT PRIMARY KEY,
  variant TEXT NOT NULL DEFAULT 'normal',
  variant_seq INTEGER NOT NULL DEFAULT 0,
  confidence REAL NOT NULL,
  status TEXT NOT NULL,
  body TEXT NOT NULL,
  summary TEXT NOT NULL,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  last_reinforced_at TEXT NOT NULL,
  degraded_reason TEXT, superseded_by TEXT, topic_new TEXT,
  review_reason TEXT, review_reason_code TEXT,
  conflict_with TEXT, reinforcements INTEGER NOT NULL DEFAULT 0, archived_at TEXT,
  last_seen_at TEXT,
  -- 同一用户/维度/主题下，每种形态任意条数；normal 只能一条（seq 固定 0）
  -- 枚举与跨字段组合规则由 ENTRY_CONSTRAINT_TRIGGERS 维护（不用 CHECK：
  -- SQLite 无法 ALTER 增删 CHECK，改规则必须重建表）。
  UNIQUE (user_source, user_id, dimension, topic, variant, variant_seq)
"""

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS entries ({_ENTRIES_COLUMNS_SQL});
CREATE TABLE IF NOT EXISTS sources (
  seq INTEGER PRIMARY KEY,
  entry_id TEXT, user_source TEXT, user_id TEXT,
  origin_type TEXT NOT NULL, origin_ref TEXT NOT NULL,
  quote TEXT NOT NULL, kind TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sources_entry ON sources(user_source, user_id, entry_id);
CREATE INDEX IF NOT EXISTS idx_sources_origin ON sources(user_source, user_id, origin_ref);
CREATE INDEX IF NOT EXISTS idx_entries_status_updated ON entries(status, updated_at);
CREATE INDEX IF NOT EXISTS idx_entries_lookup
  ON entries(user_source, user_id, dimension, topic, variant);
CREATE INDEX IF NOT EXISTS idx_entries_variant_status ON entries(variant, status);
CREATE TABLE IF NOT EXISTS review_history (
  entry_id TEXT, user_source TEXT, user_id TEXT,
  decision TEXT NOT NULL, actor TEXT NOT NULL, ts TEXT NOT NULL, note TEXT,
  entry_version TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_review_history_entry
  ON review_history(entry_id, user_source, user_id, ts);
CREATE TABLE IF NOT EXISTS events_seen (
  source TEXT, event_id TEXT, ts TEXT,
  PRIMARY KEY (source, event_id)
);
CREATE TABLE IF NOT EXISTS pending_clarifications (
  user_source TEXT, user_id TEXT,
  conflicting_ids TEXT NOT NULL, question TEXT NOT NULL,
  issued_at TEXT NOT NULL, ttl_days INTEGER NOT NULL DEFAULT 7,
  -- 主键 = (用户, 矛盾对集合)：同一用户同秒可挂多对；同对重复 issue 由 UPSERT 刷新
  PRIMARY KEY (user_source, user_id, conflicting_ids)
);
CREATE TABLE IF NOT EXISTS tombstones (
  user_source TEXT, user_id TEXT, deleted_at TEXT, requested_by TEXT,
  purged_at TEXT,
  PRIMARY KEY (user_source, user_id)
);
CREATE TABLE IF NOT EXISTS merge_tasks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_source TEXT NOT NULL, user_id TEXT NOT NULL,
  taboo_count INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'open'
    CHECK (status IN ('open','done','dismissed')),
  proposal_json TEXT, note TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
-- 同一用户同时只保留一条 open 任务：读路径重复装配不重复建单
CREATE UNIQUE INDEX IF NOT EXISTS uq_merge_tasks_open
  ON merge_tasks(user_source, user_id) WHERE status='open';
CREATE INDEX IF NOT EXISTS idx_merge_tasks_status ON merge_tasks(status, updated_at);
CREATE TABLE IF NOT EXISTS admin_audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  actor TEXT NOT NULL, action TEXT NOT NULL, target TEXT NOT NULL,
  ts TEXT NOT NULL, detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_admin_audit_ts ON admin_audit(ts);
CREATE TABLE IF NOT EXISTS job_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job TEXT NOT NULL,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  ok INTEGER,
  stats_json TEXT,
  error TEXT
);
CREATE INDEX IF NOT EXISTS idx_job_runs_started ON job_runs(started_at);
-- 未决维度：抽取时维度不在词表、别名映射也未命中的候选，按原维度聚合后可重放。
-- 不存正文/引文；origin_ref 用于回到原始事件重抽。
CREATE TABLE IF NOT EXISTS extraction_drops (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  user_source TEXT NOT NULL, user_id TEXT NOT NULL,
  dimension_raw TEXT, topic_raw TEXT, summary TEXT NOT NULL,
  reason TEXT NOT NULL,
  origin_type TEXT NOT NULL, origin_ref TEXT NOT NULL,
  replayed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_extraction_drops_ts ON extraction_drops(ts);
CREATE INDEX IF NOT EXISTS idx_extraction_drops_dim
  ON extraction_drops(dimension_raw, replayed_at);
CREATE TABLE IF NOT EXISTS fts_meta (
  key TEXT PRIMARY KEY, value TEXT
);
-- 向量布局元数据：layout/dimensions/chunk_size。与 entries 的 user_version 解耦，
-- 向量表重建只改这里，不动 SCHEMA_VERSION。
CREATE TABLE IF NOT EXISTS vec_meta (
  key TEXT PRIMARY KEY, value TEXT
);
-- 快照清理收敛记录：每份 backup-*.db 已清除的 (用户) 组合，重复执行不重复重写。
CREATE TABLE IF NOT EXISTS snapshot_purge_log (
  snapshot TEXT NOT NULL, user_source TEXT NOT NULL, user_id TEXT NOT NULL,
  ts TEXT NOT NULL,
  PRIMARY KEY (snapshot, user_source, user_id)
);
-- BM25 词法影子索引：terms = fts_terms(summary) 预分词串，rowid = entries.rowid。
-- token 均为空格分隔词（分词在 UDF 完成），unicode61 恰好按空白切分。
CREATE VIRTUAL TABLE IF NOT EXISTS mem_fts USING fts5(terms, tokenize='unicode61');
CREATE TRIGGER IF NOT EXISTS trg_mem_fts_ai AFTER INSERT ON entries BEGIN
  INSERT INTO mem_fts(rowid, terms) VALUES (new.rowid, fts_terms(new.summary));
END;
CREATE TRIGGER IF NOT EXISTS trg_mem_fts_au AFTER UPDATE OF summary ON entries BEGIN
  DELETE FROM mem_fts WHERE rowid=new.rowid;
  INSERT INTO mem_fts(rowid, terms) VALUES (new.rowid, fts_terms(new.summary));
END;
CREATE TRIGGER IF NOT EXISTS trg_mem_fts_ad AFTER DELETE ON entries BEGIN
  DELETE FROM mem_fts WHERE rowid=old.rowid;
END;
"""

# 条目约束触发器：替代原 DDL 里的 CHECK。
# 每次 init_schema 先 DROP 再 CREATE，规则随代码演进，无需重建 entries；
# RAISE(ABORT) 抛 sqlite3.IntegrityError，现有写入路径的异常捕获不变。
ENTRY_CONSTRAINT_TRIGGERS = """
DROP TRIGGER IF EXISTS trg_entries_enum_bi;
DROP TRIGGER IF EXISTS trg_entries_enum_bu;
DROP TRIGGER IF EXISTS trg_entries_combo_bi;
DROP TRIGGER IF EXISTS trg_entries_combo_bu;

CREATE TRIGGER trg_entries_enum_bi BEFORE INSERT ON entries
WHEN NEW.variant NOT IN ('normal','conflict','trace','snapshot','orphan')
  OR NEW.status NOT IN ('pending_review','orphan_topic','active','degraded','archived')
BEGIN
  SELECT RAISE(ABORT, 'entries.variant/status 非法枚举');
END;

CREATE TRIGGER trg_entries_enum_bu BEFORE UPDATE OF variant, status ON entries
WHEN NEW.variant NOT IN ('normal','conflict','trace','snapshot','orphan')
  OR NEW.status NOT IN ('pending_review','orphan_topic','active','degraded','archived')
BEGIN
  SELECT RAISE(ABORT, 'entries.variant/status 非法枚举');
END;

CREATE TRIGGER trg_entries_combo_bi BEFORE INSERT ON entries
WHEN (NEW.variant = 'normal' AND NEW.variant_seq <> 0)
  OR (NEW.variant = 'normal' AND NEW.status = 'archived')
  OR (NEW.variant = 'trace' AND NEW.status <> 'archived')
  OR (NEW.variant = 'trace'
      AND (NEW.degraded_reason IS NOT 'superseded' OR NEW.archived_at IS NULL))
  OR (NEW.variant = 'snapshot' AND NEW.status <> 'pending_review')
  OR (NEW.variant = 'conflict' AND NEW.status NOT IN ('active','degraded','archived'))
  OR (NEW.variant = 'orphan' AND NEW.status NOT IN ('orphan_topic','pending_review'))
  OR (NEW.status = 'orphan_topic' AND NEW.variant <> 'orphan')
BEGIN
  SELECT RAISE(ABORT, 'entries.variant/status 组合非法');
END;

CREATE TRIGGER trg_entries_combo_bu
BEFORE UPDATE OF variant, variant_seq, status, degraded_reason, archived_at ON entries
WHEN (NEW.variant = 'normal' AND NEW.variant_seq <> 0)
  OR (NEW.variant = 'normal' AND NEW.status = 'archived')
  OR (NEW.variant = 'trace' AND NEW.status <> 'archived')
  OR (NEW.variant = 'trace'
      AND (NEW.degraded_reason IS NOT 'superseded' OR NEW.archived_at IS NULL))
  OR (NEW.variant = 'snapshot' AND NEW.status <> 'pending_review')
  OR (NEW.variant = 'conflict' AND NEW.status NOT IN ('active','degraded','archived'))
  OR (NEW.variant = 'orphan' AND NEW.status NOT IN ('orphan_topic','pending_review'))
  OR (NEW.status = 'orphan_topic' AND NEW.variant <> 'orphan')
BEGIN
  SELECT RAISE(ABORT, 'entries.variant/status 组合非法');
END;
"""


# vec0 每个分区默认按 1024 行预分配 chunk：用户条目数远小于此会造成 10 倍空间放大。
# 128 适配「每用户 100~200 条」的典型分布，实测 1024 维约 5 KB/行。
EMBEDDING_CHUNK_SIZE = 128


def _ensure_embeddings(conn: sqlite3.Connection, dimensions: int, chunk_size: int) -> None:
    """建表或校验向量表布局。

    非分区旧表会静默退化成全库 KNN（召回被其他用户占满、延迟随存量线性增长），
    所以这里硬拒绝并指向迁移脚本，而不是让服务带着慢查询跑起来。
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='embeddings'").fetchone()
    if row is not None and "PARTITION KEY" not in (row["sql"] or ""):
        raise RuntimeError(
            "embeddings 是非分区旧布局（全库 KNN，召回随存量用户线性退化）。"
            "请先执行：python scripts/migrate_vectors.py --db <db_path>")
    if row is None:
        conn.execute(
            f"CREATE VIRTUAL TABLE embeddings USING vec0("
            f"entry_id TEXT PRIMARY KEY, user_source TEXT PARTITION KEY,"
            f" user_id TEXT PARTITION KEY, embedding float[{dimensions}],"
            f" chunk_size={int(chunk_size)})")
        conn.execute("INSERT OR REPLACE INTO vec_meta(key,value) VALUES('chunk_size',?)",
                     (str(int(chunk_size)),))
    meta = {r["key"]: r["value"] for r in conn.execute("SELECT key,value FROM vec_meta")}
    recorded = meta.get("dimensions")
    try:
        recorded_dims = int(recorded) if recorded is not None else None
    except (TypeError, ValueError):
        raise RuntimeError(
            f"vec_meta.dimensions 脏值 {recorded!r}：请删除 vec_meta 后重启，"
            "或执行 scripts/migrate_vectors.py 重建向量表") from None
    if recorded_dims is not None and recorded_dims != dimensions:
        raise RuntimeError(
            f"向量维度与库不一致（库 {recorded_dims} → 配置 {dimensions}）。"
            "请执行 scripts/migrate_vectors.py 重建向量表")
    conn.execute("INSERT OR REPLACE INTO vec_meta(key,value) VALUES('layout','partitioned')")
    conn.execute("INSERT OR REPLACE INTO vec_meta(key,value) VALUES('dimensions',?)",
                 (str(dimensions),))


_ENTRIES_COLUMNS = (
    "user_source, user_id, dimension, topic, id, variant, variant_seq,"
    " confidence, status, body, summary, created_at, updated_at,"
    " last_reinforced_at, degraded_reason, superseded_by, topic_new,"
    " review_reason, review_reason_code, conflict_with, reinforcements,"
    " archived_at, last_seen_at"
)


def _migrate_entries_drop_checks(conn: sqlite3.Connection) -> None:
    """v3 → v4：去掉 entries 的 DDL CHECK。

    SQLite 没有 ALTER TABLE DROP CONSTRAINT，改 CHECK 只能重建表。重建保留
    rowid（mem_fts 以 rowid 关联），索引与 FTS 触发器由随后的 SCHEMA 重建。
    """
    with conn:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(entries)")}
        if "review_reason" not in cols:
            conn.execute("ALTER TABLE entries ADD COLUMN review_reason TEXT")
        if "review_reason_code" not in cols:
            conn.execute("ALTER TABLE entries ADD COLUMN review_reason_code TEXT")
        conn.execute("DROP TABLE IF EXISTS entries_new")
        conn.execute(f"CREATE TABLE entries_new ({_ENTRIES_COLUMNS_SQL})")
        conn.execute(
            f"INSERT INTO entries_new(rowid, {_ENTRIES_COLUMNS})"
            f" SELECT rowid, {_ENTRIES_COLUMNS} FROM entries")
        conn.execute("DROP TABLE entries")
        conn.execute("ALTER TABLE entries_new RENAME TO entries")


def init_schema(conn: sqlite3.Connection, vec_dimensions: int | None,
                *, chunk_size: int = EMBEDDING_CHUNK_SIZE) -> None:
    # v1/v2 库（无 variant 列）会被 CREATE TABLE IF NOT EXISTS 静默保留，
    # 随后所有写入都会错列；这里在动表之前硬拒绝，避免半迁移状态。
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    has_entries = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='entries'").fetchone()
    if has_entries and version < 3:
        raise RuntimeError(
            "entries schema v1 与当前版本不兼容（variant 重构不迁移历史数据）。"
            "请删除数据库文件后重建，例如：rm data/index.db*"
        )
    migrated_entries = False
    if has_entries and version == 3:
        _migrate_entries_drop_checks(conn)
        migrated_entries = True
    conn.executescript(SCHEMA)
    conn.executescript(ENTRY_CONSTRAINT_TRIGGERS)
    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    # 旧库升级：tombstones 增加 purged_at（软删除/彻底删除双态）
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(tombstones)")}
    if "purged_at" not in columns:
        conn.execute("ALTER TABLE tombstones ADD COLUMN purged_at TEXT")
        # 旧版本的删除是硬删除，存量 tombstone 的数据已不存在，统一标记为已彻底删除，
        # 避免升级后把它们显示成“可恢复”。
        conn.execute("UPDATE tombstones SET purged_at=deleted_at WHERE purged_at IS NULL")
    entry_columns = {row["name"] for row in conn.execute("PRAGMA table_info(entries)")}
    if "review_reason" not in entry_columns:
        conn.execute("ALTER TABLE entries ADD COLUMN review_reason TEXT")
    if "review_reason_code" not in entry_columns:
        conn.execute("ALTER TABLE entries ADD COLUMN review_reason_code TEXT")
    # mem_fts 分词器一致性：配置与建索引时不符 → 全量重建（切换 jieba/bigram 生效）
    name = _tokenizer.current()
    row = conn.execute("SELECT value FROM fts_meta WHERE key='tokenizer'").fetchone()
    if row is None:
        conn.execute("INSERT INTO fts_meta (key, value) VALUES ('tokenizer', ?)", (name,))
        _fts.rebuild(conn)  # 旧库升级：存量 entries 回填
    elif row["value"] != name:
        _fts.rebuild(conn)
        conn.execute("UPDATE fts_meta SET value=? WHERE key='tokenizer'", (name,))
    elif migrated_entries:
        _fts.rebuild(conn)  # 重建表后强制校准 rowid → mem_fts 映射
    # 行数漂移兜底（手工删改/异常中断）：不符即重建，低频启动路径代价可接受
    ne, nf = conn.execute(
        "SELECT (SELECT count(*) FROM entries), (SELECT count(*) FROM mem_fts)").fetchone()
    if ne != nf:
        _fts.rebuild(conn)
    if vec_dimensions:
        _ensure_embeddings(conn, vec_dimensions, chunk_size)
    conn.commit()
