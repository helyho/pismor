"""行键与变体约定（variant 重构后）。

- entries.id 是与业务字段解耦的稳定行键（uuid4 hex），改键/合并不再迁移 id。
- 条目寻址：内部一律用 id；(user_source,user_id,dimension,topic,variant,variant_seq)
  是唯一约束，用于同主题多形态共存。
- display_key 仅用于展示、日志、抽取提示词（known_ids），非唯一，不得写入
  sources.entry_id / conflict_with / pending_clarifications 等引用字段。
"""
import json
import uuid

VARIANT_NORMAL = "normal"
VARIANT_CONFLICT = "conflict"
VARIANT_TRACE = "trace"
VARIANT_SNAPSHOT = "snapshot"
VARIANT_ORPHAN = "orphan"
VARIANTS = (VARIANT_NORMAL, VARIANT_CONFLICT, VARIANT_TRACE, VARIANT_SNAPSHOT, VARIANT_ORPHAN)


def new_id() -> str:
    """稳定行键：32 字符 uuid4 hex。写 entries / sources / conflict_with 一律用它。"""
    return uuid.uuid4().hex


def display_key(dimension: str, topic: str, variant: str = VARIANT_NORMAL,
                seq: int = 0) -> str:
    """人类可读键，仅展示/提示词用；非唯一。

    规范行为 `dimension_topic`；normal 的 seq>0（含复核候选）追加 `:seq`，
    避免与 seq=0 的规范行同名。其余变体追加 `@variant`，同变体多行再带
    `:seq`（seq<=1 省略），以便审计定位与 known_ids 区分轨迹/冲突行。
    不要用它做数据库引用。
    """
    if variant == VARIANT_NORMAL:
        suffix = f":{seq}" if seq > 0 else ""
        return f"{dimension}_{topic}{suffix}"
    suffix = f":{seq}" if seq > 1 else ""
    return f"{dimension}_{topic}@{variant}{suffix}"


def canonical_ids(ids) -> str:
    """澄清对规范化：集合语义（顺序无关）的 JSON 串，作为 pending 主键。"""
    return json.dumps(sorted(set(ids)), ensure_ascii=False)
