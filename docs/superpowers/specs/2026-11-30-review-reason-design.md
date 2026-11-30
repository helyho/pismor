# 待复核原因（Review Reason）设计

日期：2026-11-30
状态：已确认（方案 B：落库 + 历史查询时推导兜底）

## 1. 问题

复核工作台的队列由两类行组成（`pismor.core.lifecycle.queue_condition`）：

1. `status='pending_review'` 的条目（normal 或 snapshot 变体）；
2. `variant='conflict'`、`status IN ('active','degraded')` 且 `conflict_with` 非空的未消解矛盾行。

队列接口目前把 `entries.degraded_reason` 当作 `note` 返回。该列只对冲突败方
有值（`conflict_lost`），对自动抽取入队的待复核行、审计打回的行、转快照的行
一律为 NULL。管理员因此看不到“为什么这条记录需要复核”。

## 2. 目标与非目标

目标：

- 复核队列的每一条记录都能看到进入复核的原因（中文一句话，必要时带关键数值）。
- 原因在入队时确定、离开队列时清除，不随查询时刻的配置漂移。
- 历史记录（本功能上线前已入队）在查询时按现有线索推导，不要求写回库。
- 管理端复核台、复核详情、条目详情抽屉、外部 `/review/queue` 口径一致。

非目标：

- 不按原因筛选、不做原因维度的积压统计（后续可基于 `review_reason_code` 增加）。
- 不重建 `review_history`，不改现有决策留痕语义。
- 不改变队列的构成条件。

## 3. 进入复核队列的路径

| # | 路径 | 代码位置 | 现有可追溯线索 |
|---|------|----------|----------------|
| 1 | 自动抽取闸门 review 档 | `pipeline/gate.gate` → `pipeline/runner._write_pending` | `confidence`、`sources.kind`、`force_review`（未落库） |
| 2 | 审计规则命中 | `serving/audit.flag_violations` | `review_history`：`decision='flagged'`、`note=<rule>`、`entry_version` |
| 3 | 同主题新证据，旧 pending 行转快照 | `pipeline/writer._release_pending` | `variant='snapshot'` |
| 4 | 矛盾双存 | `pipeline/writer._conflict` | `variant='conflict'`、`conflict_with`、`degraded_reason='conflict_lost'` |
| 5 | 管理员编辑状态为待复核 | `admin/entry_service.apply_entry_edit` | 无（只有 admin_audit 全库操作日志） |

路径 1 的三种子原因：

- `force_review`：taboo 维度词表外候选，禁止自动建桶；
- `inferred`：推断类证据被压到 `inferred_cap`，未达 `auto_min`；
- 低置信：`confidence < auto_min`。

`dimension='orphan'` 的 review 候选单独标记为“词表外主题待归类”。

## 4. 方案对比

| 方案 | 覆盖历史 | 准确性 | 成本 |
|------|----------|--------|------|
| A 仅在查询时推导 | 全量 | `force_review`、人工转入无法区分 | 小 |
| **B 落库 + 查询时推导兜底** | 全量 | 新数据准确；历史尽力推导 | 中 |
| C B + 按原因筛选/统计 | 全量 | 高 | 中偏大 |

选择 B：用户要求“所有待复核记录说明原因”，历史数据必须能显示；同时
`force_review` 与人工转入只能靠写入时记录。C 作为后续扩展。

## 5. 设计

### 5.1 存储

`entries` 增加两列（不 bump `SCHEMA_VERSION`，沿用 `tombstones.purged_at` 的
`ALTER TABLE ADD COLUMN` 升级方式）：

- `review_reason TEXT`：中文一句，给人看；
- `review_reason_code TEXT`：稳定枚举，供测试与后续筛选。

新库直接写入 `SCHEMA`；旧库由 `init_schema` 检测缺列后补。

### 5.2 原因模块

新建 `src/pismor/core/review_reason.py`，集中所有 code、中文模板与历史推导，
写路径与查询路径共用，避免文案分叉。

code 约定：

- `gate_force` / `gate_inferred` / `gate_low_confidence` / `gate_orphan`
- `audit:<rule>`（rule 为 `serving/audit.py` 的规则名）
- `superseded` / `conflict` / `manual` / `unknown`

审计规则名到中文的映射表也放在该模块，覆盖 `instruction_pattern`、
`taboo_negation`、`inferred_cap`、`unique_key`、`quote_required`、
`status_consistency`、`conflict_with_json`；未知规则回退显示原始 rule 名。

### 5.3 写入与清理矩阵

| 事件 | 写入/清理 | code |
|------|-----------|------|
| gate review 档 | `gate.gate` 给候选盖 `review_reason(_code)`，`runner._write_pending` 落库 | 见 5.2 |
| 审计打回 | `audit.flag_violations` 的 UPDATE | `audit:<rule>` |
| 旧 pending 转快照 | `writer._release_pending` | `superseded` |
| 新建矛盾双存 | `writer._conflict` 给新行与旧行都写 | `conflict` |
| 人工编辑转入 | `entry_service.apply_entry_edit` | `manual` |
| 复核 confirm / rekey / 快照归档 | `serving/review.apply_review_decision` 对应 UPDATE | 清空 |
| 合并 dst 转 active | `writer.merge_entries` | 清空 |
| 冲突消解 | `writer.resolve_conflicts`（`conflict_with` 变为空的各行） | 清空 |
| 归档为 trace | `writer.archive_as_trace` | 清空 |
| 人工编辑离开待复核 | `entry_service.apply_entry_edit` | 清空 |

已处于 `pending_review` 的行再次编辑时保留原原因，除非旧原因为空才补
`manual`，避免覆盖更有信息量的入队原因。

### 5.4 历史推导优先级

`review_reason` 已有值直接使用；否则：

1. `variant='snapshot'` → `superseded`；
2. `variant='conflict'` 且 `conflict_with` 非空 → `conflict`（尽量带对手 topic）；
3. 最近一条 `review_history`：`actor='audit'`、`decision='flagged'` 且
   `entry_version` **等于当前 `updated_at`** → `audit:<note>`。版本不等说明审计
   后条目被编辑过，旧结论不能套用；
4. `dimension='orphan'` → `gate_orphan`；
5. `sources.kind='inferred'` → `gate_inferred`；`confidence < auto_min` →
   `gate_low_confidence`；
6. 其余 → `unknown`：「历史记录未保留入队原因（可能为人工转入）」，不编造低置信理由。

历史推导需要 `auto_min` 与 `inferred_cap`，由调用方从当前 `settings.gate` 传入；
默认值与 `GateSettings` 一致（0.85 / 0.8）。

### 5.5 API 与前端

- `admin/queries/review.list_queue`、`get_entry_detail`：SELECT 增加两列；
  仅对仍在复核队列的行（`status='pending_review'`，或未消解的 conflict 行）
  在空值时调用推导并补进返回 dict。已离开队列的条目返回 NULL，避免 confirm
  之后在条目详情里仍显示复核原因。
- `serving/api.py` 的 `/review/queue` 同样处理，保持外部接口语义一致。
- `ReviewQueueItem`、`ReviewEntryOut`（admin）与 `web/src/api/types.ts` 增加
  `review_reason`、`review_reason_code`；保留 `note` 字段兼容。
- 复核台队列卡片显示“入队原因”（有 `review_reason` 时不再显示旧的 `note`）；
  复核详情与条目详情抽屉在状态附近显示原因。

## 6. 风险与边界

- 新增列不能 bump `SCHEMA_VERSION`：`init_schema` 对低于当前版本的库直接硬拒绝，
  bump 会让现有 v3 库无法启动。
- `_ENTRY_COLS` / `_PENDING_COLS` 与 INSERT 占位符数量必须同步，否则所有写入错列。
- 历史推导依赖 `entry_version` 匹配，防止旧审计结论套到编辑后的新版本。
- 历史人工转入推不出来，会落到 `unknown` 文案；这是“不写回库”的已知代价。
- 冲突行的原因在 `conflict_with` 清空后必须删除，否则已离开队列的条目仍显示
  “待澄清”。

## 7. 测试策略

- `tests/core/test_review_reason.py`：模板构造、审计前缀、推导优先级、
  版本不匹配不误用旧审计。
- `tests/test_db.py`：旧库缺列时 `init_schema` 自动补齐。
- `tests/test_extractor.py`：gate 给 review 候选盖正确 code。
- `tests/test_runner.py`：`_write_pending` 落库原因。
- `tests/test_writer.py`：快照、冲突写入；冲突消解、合并、归档后清空。
- `tests/test_audit.py`：审计打回写原因。
- `tests/admin/test_entry_edit.py`：人工转入/离开待复核。
- `tests/admin/test_review.py`、`tests/test_api.py`：队列与详情返回原因，
  历史行返回推导值。
- 前端：`npm run typecheck` + `npm run build`。
