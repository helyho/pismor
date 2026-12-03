"""topic_aliases 自动补写：守卫集中在 plan_topic_alias，落盘由 flush 负责。"""
import unicodedata

from pismor.core.config_files import (
    ConfigVersionConflict,
    dump_yaml,
    read_yaml,
    write_config,
)
from pismor.core.taxonomy import Taxonomy, load_taxonomy


def clean_alias_candidates(values, *, limit: int = 5, max_chars: int = 12) -> list[str]:
    """LLM 产出的别名候选硬过滤：类型、空值、长度、空白/斜杠/标点、去重、条数上限。

    只做字面清洗；语义与词表守卫交给 plan_topic_alias。
    """
    if not isinstance(values, (list, tuple)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            continue
        alias = value.strip()
        if not alias or alias in seen or len(alias) > max_chars:
            continue
        if any(ch.isspace() or ch == "/" for ch in alias):
            continue
        if any(unicodedata.category(ch).startswith("P") for ch in alias):
            continue
        seen.add(alias)
        out.append(alias)
        if len(out) >= limit:
            break
    return out


def plan_topic_alias(
    taxonomy: Taxonomy, dim_key: str, alias: str, canonical: str
) -> dict | None:
    """把一个裸自由主题映射到同维度 canonical；不满足守卫返回 None。

    只增不改：已有映射（人工或自动）一律跳过；不写文件，只改内存并返回 append 项。
    """
    alias = (alias or "").strip()
    canonical = (canonical or "").strip()
    if not alias or not canonical:
        return None
    dim = taxonomy.dimensions.get(dim_key)
    if dim is None:
        return None
    if alias == canonical:
        return None
    disabled = dim.disabled_topics or []
    if alias in dim.topics or alias in disabled:
        return None
    if canonical not in dim.topics or canonical in disabled:
        return None
    if alias in dim.topic_aliases:
        return None
    dim.topic_aliases[alias] = canonical
    return {"dim": dim_key, "aliases": {alias: canonical}}


def flush_taxonomy_edits(
    taxonomy: Taxonomy,
    appends: list[dict],
    *,
    backup_root=None,
    keep: int = 30,
    label: str = "taxonomy-edit",
) -> Taxonomy | None:
    """事务提交成功后 round-trip 写回（保留注释），返回新 Taxonomy；无追加返回 None。"""
    if not appends or taxonomy.path is None:
        return None
    for attempt in range(2):
        data, _text, version = read_yaml(taxonomy.path)
        for a in appends:
            for d in data.get("dimensions", []):
                if d.get("key") != a.get("dim"):
                    continue
                topics = d.get("topics")
                if isinstance(topics, dict):
                    # 新格式：主题属性内聚，新增主题和别名都写进主题自身。
                    for topic in a.get("topics") or []:
                        topics.setdefault(topic, {})
                    for alias, canonical in (a.get("aliases") or {}).items():
                        # 别名已被其他主题占用：保持先写者，避免重复别名。
                        if any(
                            alias in ((spec or {}).get("aliases") or [])
                            for spec in topics.values() if isinstance(spec, dict)
                        ):
                            continue
                        spec = topics.get(canonical)
                        if not isinstance(spec, dict):
                            spec = {}
                            topics[canonical] = spec
                        aliases = spec.get("aliases")
                        if not isinstance(aliases, list):
                            aliases = []
                            spec["aliases"] = aliases
                        if alias not in aliases:
                            aliases.append(alias)
                else:
                    if topics is None:
                        d["topics"] = topics = []
                    for topic in a.get("topics") or []:
                        if topic not in topics:
                            topics.append(topic)
                    aliases = d.get("topic_aliases")
                    if aliases is None and a.get("aliases"):
                        d["topic_aliases"] = aliases = {}
                    for alias, canonical in (a.get("aliases") or {}).items():
                        aliases.setdefault(alias, canonical)
            if a.get("case"):
                data.setdefault("regression_cases", []).append(a["case"])
        try:
            write_config(
                taxonomy.path,
                dump_yaml(data),
                expected_version=version,
                backup_root=backup_root,
                keep=keep,
                label=label,
            )
            return load_taxonomy(taxonomy.path)
        except ConfigVersionConflict:
            if attempt == 1:
                raise
    return None


def revert_taxonomy_edits(taxonomy: Taxonomy, appends: list[dict]) -> None:
    """事务回滚时撤销本轮内存追加，避免内存词表领先于库与文件。"""
    for a in reversed(appends):
        dim = taxonomy.dimensions.get(a.get("dim"))
        if dim is None:
            continue
        for alias in a.get("aliases") or {}:
            dim.topic_aliases.pop(alias, None)
        for topic in a.get("topics") or []:
            if topic in dim.topics:
                dim.topics.remove(topic)


def write_pending_alias(
    taxonomy: Taxonomy,
    pending: dict | None,
    *,
    backup_root=None,
    keep: int = 30,
) -> Taxonomy | None:
    """复核归一后的别名落盘：守卫交给 plan_topic_alias，无新增返回 None。

    落盘失败时撤销内存追加并向上抛，调用方据此保留旧 store。
    """
    if not pending:
        return None
    edit = plan_topic_alias(
        taxonomy, pending.get("dim"), pending.get("alias"), pending.get("canonical"))
    if edit is None:
        return None
    try:
        return flush_taxonomy_edits(
            taxonomy, [edit], backup_root=backup_root, keep=keep, label="taxonomy-alias")
    except Exception:
        revert_taxonomy_edits(taxonomy, [edit])
        raise
