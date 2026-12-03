"""配置中心的校验、差异与影响分析。

这里不写文件；路由负责写盘/备份/刷新 store。校验函数只接收 JSON 化后的
普通 dict，保证 YAML 源码模式与结构化表单走同一条校验链。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from pismor.core.config import (
    Settings,
    numeric_rules,
    parse_settings_strict,
    path_fields,
    readonly_fields,
    restart_fields,
)

# 字段约束与分类只在 core.config 的 field metadata 声明一次，这里派生使用。
READONLY_SETTINGS = readonly_fields()
PATH_SETTINGS = path_fields()
UNUSED_TAXONOMY_META = {"id_pattern", "entry_language", "scenario"}


def normalize_request_params(raw: dict) -> None:
    """兼容把 JSON 对象写成字符串的表单/手写配置。

    旧版结构化表单对对象字段只给文本框，提交的是 JSON 字符串；能解析成
    mapping 就原地替换，解析失败保持原样交给 validate_settings 报错。
    只作用于 llm.request_params，YAML 模式保存原始文本时不受影响。
    """
    if not isinstance(raw, dict):
        return
    llm = raw.get("llm")
    if not isinstance(llm, dict):
        return
    extra = llm.get("request_params")
    if isinstance(extra, str) and extra.strip():
        try:
            parsed = json.loads(extra)
        except ValueError:
            return
        if isinstance(parsed, dict):
            llm["request_params"] = parsed


def _comparable(path: str, value: Any) -> Any:
    """路径字段按规范化后的 Path 比较，避免 ./data 与 data 被当成修改。"""
    if path in PATH_SETTINGS and isinstance(value, str) and value:
        return Path(value).expanduser()
    return value


def flatten(value: Any, prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(value, dict):
        for key, item in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            out.update(flatten(item, path))
    elif isinstance(value, list):
        out[prefix] = ", ".join("" if v is None else str(v) for v in value)
    else:
        out[prefix] = value
    return out


def diff_values(old: Any, new: Any) -> list[dict]:
    old_flat = flatten(old)
    new_flat = flatten(new)
    changes = []
    for path in sorted(set(old_flat) | set(new_flat)):
        before = old_flat.get(path)
        after = new_flat.get(path)
        if _comparable(path, before) != _comparable(path, after):
            changes.append({"path": path, "old": before, "new": after})
    return changes


def _num_errors(data: dict, path: str, *, lo=None, hi=None, integer=False) -> list[str]:
    value = data
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            # 可选段/字段可整体省略，缺省由 dataclass 默认值补齐；必填字段由 parse_settings 兜底。
            return []
        value = value[part]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return [f"{path}: 必须是数字"]
    if integer and int(value) != value:
        return [f"{path}: 必须是整数"]
    if lo is not None and value < lo:
        return [f"{path}: 不能小于 {lo}"]
    if hi is not None and value > hi:
        return [f"{path}: 不能大于 {hi}"]
    return []


def _settings_restart_paths(changes: list[dict]) -> list[str]:
    """命中重启字段，含其嵌套子键（如 llm.request_params.temperature）。"""
    restart = restart_fields()
    return sorted(
        {
            root
            for change in changes
            for root in restart
            if (change["path"] == root or change["path"].startswith(root + "."))
            and root not in READONLY_SETTINGS
        }
    )


def validate_settings(
    raw: dict,
    current: Settings,
    *,
    config_path: Path | None = None,
) -> dict:
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(raw, dict):
        return {
            "ok": False,
            "errors": ["settings 顶层必须是 mapping"],
            "warnings": [],
            "changes": [],
            "restart_required": [],
            "applied": [],
        }
    normalize_request_params(raw)
    unknown: list[str] = []
    try:
        new_settings, unknown = parse_settings_strict(
            raw, path=config_path or current.config_path
        )
    except Exception as exc:  # noqa: BLE001 - 校验阶段把所有解析错误转成字段提示
        return {
            "ok": False,
            "errors": [f"配置解析失败: {exc}"],
            "warnings": [],
            "changes": [],
            "restart_required": [],
            "applied": [],
        }

    for path, rule in numeric_rules():
        errors += _num_errors(
            raw,
            path,
            lo=rule.get("min"),
            hi=rule.get("max"),
            integer=bool(rule.get("integer")),
        )

    llm_raw = raw.get("llm") or {}
    if isinstance(llm_raw, dict) and llm_raw.get("request_params") is not None:
        extra = llm_raw["request_params"]
        if not isinstance(extra, dict):
            errors.append("llm.request_params 必须是 mapping")
        else:
            for protected in ("model", "messages"):
                if protected in extra:
                    errors.append(f"llm.request_params 不能覆盖受保护字段 {protected}")

    for path in unknown:
        warnings.append(f"{path}: 未知配置项，已忽略（原文件中的该键会保留）")

    gate = raw.get("gate") or {}
    if (
        isinstance(gate.get("auto_min"), (int, float))
        and isinstance(gate.get("review_min"), (int, float))
        and gate["auto_min"] <= gate["review_min"]
    ):
        errors.append("gate.auto_min 必须大于 gate.review_min")

    keywords = (raw.get("pipeline") or {}).get("trigger_explicit_keywords")
    if keywords is not None:
        if not isinstance(keywords, list) or not keywords:
            errors.append("pipeline.trigger_explicit_keywords 必须是非空列表")
        elif any(not isinstance(item, str) or not item.strip() for item in keywords):
            errors.append("pipeline.trigger_explicit_keywords 不能包含空字符串")

    old_data = settings_to_data(current)
    # 未知键已在 warnings 里提示“已忽略”，不应再算进 changes/applied
    unknown_paths = set(unknown)
    changes = [c for c in diff_values(old_data, raw) if c["path"] not in unknown_paths]
    for change in changes:
        if change["path"] in READONLY_SETTINGS:
            errors.append(f"{change['path']}: 只读字段，不能在线修改")
    restart = _settings_restart_paths(changes)
    applied = [
        c["path"] for c in changes
        if not any(c["path"] == root or c["path"].startswith(root + ".")
                   for root in restart)
    ]

    taxonomy_path = new_settings.taxonomy_path
    if not taxonomy_path.exists():
        warnings.append(f"taxonomy_path 不存在: {taxonomy_path}")
    db_parent = new_settings.db_path.parent
    probe = db_parent if db_parent.exists() else db_parent.parent
    if probe.exists() and not os.access(probe, os.W_OK):
        warnings.append(f"db_path 目录不可写: {db_parent}")

    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "changes": changes,
        "restart_required": restart,
        "applied": applied,
        "settings": settings_to_data(new_settings),
    }


def settings_to_data(settings: Settings) -> dict:
    def conv(value: Any) -> Any:
        if isinstance(value, Path):
            return str(value)
        if isinstance(value, tuple):
            return list(value)
        if hasattr(value, "__dataclass_fields__"):
            return {
                k: conv(getattr(value, k))
                for k in value.__dataclass_fields__
                if k != "config_path"
            }
        return value

    return conv(settings)


def validate_taxonomy(raw: dict, current, conn) -> dict:
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(raw, dict):
        return {"ok": False, "errors": ["词表顶层必须是 mapping"], "warnings": [], "impact": []}

    dims = raw.get("dimensions")
    if not isinstance(dims, list) or not dims:
        errors.append("dimensions 必须是非空列表")
        dims = []

    keys: set[str] = set()
    priorities: set[int] = set()
    topics_by_dim: dict[str, set[str]] = {}
    disabled_by_dim: dict[str, set[str]] = {}
    multi_by_dim: dict[str, dict[str, bool]] = {}
    for idx, dim in enumerate(dims):
        where = f"dimensions[{idx}]"
        if not isinstance(dim, dict):
            errors.append(f"{where}: 必须是 mapping")
            continue
        key = dim.get("key")
        if not isinstance(key, str) or not key.strip():
            errors.append(f"{where}.key 不能为空")
            continue
        key = key.strip()
        if key in keys:
            errors.append(f"{where}.key 重复: {key}")
        keys.add(key)
        for field in ("name", "guidance"):
            if not isinstance(dim.get(field), str) or not dim[field].strip():
                errors.append(f"{where}.{field} 不能为空")
        priority = dim.get("priority")
        if not isinstance(priority, int) or isinstance(priority, bool):
            errors.append(f"{where}.priority 必须是整数")
        elif priority in priorities:
            errors.append(f"{where}.priority 重复: {priority}")
        else:
            priorities.add(priority)
        topics = dim.get("topics")
        clean_topics: list[str] = []
        aliases: dict[str, str] = {}
        clean_disabled: list[str] = []
        overrides: dict[str, dict] = {}
        if isinstance(topics, dict):
            for topic, spec in topics.items():
                if not isinstance(topic, str) or not topic.strip():
                    errors.append(f"{where}.topics 不能包含空主题")
                    continue
                topic = topic.strip()
                if topic in clean_topics:
                    errors.append(f"{where}.topics 重复: {topic}")
                clean_topics.append(topic)
                if spec is None:
                    spec = {}
                if not isinstance(spec, dict):
                    errors.append(f"{where}.topics.{topic} 必须是 mapping")
                    continue
                for field in sorted(set(spec) - {"aliases", "multi", "sensitive", "note", "disable"}):
                    warnings.append(
                        f"{where}.topics.{topic}.{field} 当前版本不参与运行逻辑")
                alias_list = spec.get("aliases")
                if alias_list is None:
                    alias_list = []
                if not isinstance(alias_list, list):
                    errors.append(f"{where}.topics.{topic}.aliases 必须是列表")
                    alias_list = []
                for alias in alias_list:
                    if not isinstance(alias, str) or not alias.strip():
                        errors.append(f"{where}.topics.{topic}.aliases 不能包含空字符串")
                        continue
                    alias = alias.strip()
                    if alias in aliases and aliases[alias] != topic:
                        errors.append(
                            f"{where}.topics.{topic}.aliases 别名重复: {alias} 已属于 {aliases[alias]}")
                        continue
                    aliases[alias] = topic
                if spec.get("disable"):
                    clean_disabled.append(topic)
                override = {k: spec[k] for k in ("sensitive", "note") if k in spec}
                if override:
                    overrides[topic] = override
                if "multi" in spec and not isinstance(spec["multi"], bool):
                    errors.append(f"{where}.topics.{topic}.multi 必须是布尔值")
        else:
            if not isinstance(topics, list) or not topics:
                errors.append(f"{where}.topics 必须是非空列表或 mapping")
                topics = []
            for topic in topics:
                if not isinstance(topic, str) or not topic.strip():
                    errors.append(f"{where}.topics 不能包含空字符串")
                    continue
                if topic in clean_topics:
                    errors.append(f"{where}.topics 重复: {topic}")
                clean_topics.append(topic)
            disabled = dim.get("disabled_topics")
            if disabled is None:
                disabled = []
            if not isinstance(disabled, list):
                errors.append(f"{where}.disabled_topics 必须是列表")
                disabled = []
            for topic in disabled:
                if not isinstance(topic, str) or not topic.strip():
                    errors.append(f"{where}.disabled_topics 不能包含空字符串")
                    continue
                if topic in clean_disabled:
                    errors.append(f"{where}.disabled_topics 重复: {topic}")
                if topic not in clean_topics:
                    errors.append(f"{where}.disabled_topics.{topic} 不在 topics 中；停用主题必须保留在 topics 内")
                clean_disabled.append(topic)
            legacy_aliases = dim.get("topic_aliases")
            if legacy_aliases is None:
                legacy_aliases = {}
            if not isinstance(legacy_aliases, dict):
                errors.append(f"{where}.topic_aliases 必须是 mapping")
            else:
                aliases.update(legacy_aliases)
            legacy_overrides = dim.get("topic_overrides")
            if legacy_overrides is None:
                legacy_overrides = {}
            if not isinstance(legacy_overrides, dict):
                errors.append(f"{where}.topic_overrides 必须是 mapping")
            else:
                overrides.update(legacy_overrides)
        topics_by_dim[key] = set(clean_topics)
        disabled_by_dim[key] = set(clean_disabled)
        default_multi = bool(dim.get("multi", False))
        if isinstance(topics, dict):
            multi_by_dim[key] = {
                topic: bool((topics.get(topic) or {}).get("multi", default_multi))
                for topic in clean_topics}
        else:
            multi_by_dim[key] = {topic: default_multi for topic in clean_topics}
        for alias, canonical in aliases.items():
            if not isinstance(alias, str) or not alias.strip():
                errors.append(f"{where}.topic_aliases 不能包含空别名")
                continue
            if alias in clean_topics:
                errors.append(
                    f"{where}.topic_aliases.{alias} 与 topics 中的主题同名；"
                    "别名会覆盖白名单主题原义，请改用其他别名"
                )
            if not isinstance(canonical, str) or not canonical.strip():
                errors.append(f"{where}.topic_aliases.{alias} 必须是非空字符串")
            elif canonical not in clean_topics:
                errors.append(f"{where}.topic_aliases.{alias} 指向的 {canonical} 不在 topics 中")
            elif canonical in clean_disabled:
                warnings.append(
                    f"{where}.topic_aliases.{alias} 指向已停用主题 {canonical}，别名会被丢弃"
                )
        for topic, override in overrides.items():
            if not isinstance(topic, str) or not topic.strip():
                errors.append(f"{where}.topic_overrides 不能包含空主题")
                continue
            if topic not in clean_topics:
                errors.append(f"{where}.topic_overrides.{topic} 不在 topics 中")
            if not isinstance(override, dict):
                errors.append(f"{where}.topic_overrides.{topic} 必须是 mapping")
                continue
            for field in sorted(set(override) - {"sensitive", "note"}):
                warnings.append(
                    f"{where}.topic_overrides.{topic}.{field} 当前版本不参与运行逻辑，"
                    "只有 sensitive/note 生效"
                )
            sensitive = override.get("sensitive")
            if (
                sensitive is not None
                and not isinstance(sensitive, bool)
                and sensitive != "partial"
            ):
                warnings.append(
                    f"{where}.topic_overrides.{topic}.sensitive 建议用布尔值或 partial；"
                    "其他真值会按敏感处理"
                )
            note = override.get("note")
            if note is not None and not isinstance(note, str):
                warnings.append(f"{where}.topic_overrides.{topic}.note 建议为字符串")

    cases = raw.get("regression_cases") or []
    if not isinstance(cases, list):
        errors.append("regression_cases 必须是列表")
        cases = []
    for idx, case in enumerate(cases):
        if not isinstance(case, dict):
            errors.append(f"regression_cases[{idx}] 必须是 mapping")
        elif not isinstance(case.get("quote"), str) or not case["quote"].strip():
            errors.append(f"regression_cases[{idx}].quote 不能为空")

    meta = raw.get("meta") or {}
    if not isinstance(meta, dict):
        errors.append("meta 必须是 mapping")
        meta = {}
    for field in sorted(UNUSED_TAXONOMY_META):
        if field in meta:
            warnings.append(f"meta.{field} 当前版本不参与运行逻辑，仅作说明")
    dim_aliases = meta.get("dimension_aliases")
    if dim_aliases is not None:
        if not isinstance(dim_aliases, dict):
            errors.append("meta.dimension_aliases 必须是 mapping")
        else:
            for alias, target in dim_aliases.items():
                if not isinstance(alias, str) or not alias.strip():
                    errors.append("meta.dimension_aliases 不能包含空别名")
                    continue
                if alias in keys:
                    errors.append(f"meta.dimension_aliases.{alias} 与维度 key 同名")
                if not isinstance(target, str) or not target.strip():
                    errors.append(
                        f"meta.dimension_aliases.{alias} 必须是非空维度 key")
                elif target not in keys:
                    errors.append(
                        f"meta.dimension_aliases.{alias} 指向不存在的维度 {target}")
    if "invariants" in raw:
        warnings.append("invariants 当前版本仅作文档性不变量，不参与运行逻辑")

    impact = _taxonomy_impact(current, keys, topics_by_dim, disabled_by_dim, conn)
    removed = [item for item in impact if item["removed"]]
    if removed:
        affected = {(item["dimension"], item["topic"]) for item in removed}
        errors.append(
            f"本次将硬删除 {len(affected)} 个维度/主题，影响 {sum(i['count'] for i in removed)} 条存量条目；"
            "被引用主题不能硬删除，请改为停用（disabled_topics）"
        )
    for key, old_dim in current.dimensions.items():
        new_multi = multi_by_dim.get(key)
        if new_multi is None:
            continue
        for topic in old_dim.topics:
            if not old_dim.is_multi(topic) or new_multi.get(topic, False):
                continue
            affected_users = conn.execute(
                "SELECT COUNT(*) FROM (SELECT user_source, user_id FROM entries"
                " WHERE dimension=? AND topic=? AND variant='normal'"
                " AND status IN ('active','degraded','pending_review')"
                " GROUP BY user_source, user_id HAVING COUNT(*) > 1)",
                (key, topic)).fetchone()[0]
            if affected_users:
                errors.append(
                    f"主题 {key}/{topic} 从多值改回单值前需先合并存量："
                    f"{affected_users} 个用户存在同主题多条记忆")
    disabled = [item for item in impact if item.get("disabled")]
    if disabled:
        affected = {(item["dimension"], item["topic"]) for item in disabled}
        warnings.append(
            f"本次停用 {len(affected)} 个主题，{sum(i['count'] for i in disabled)} 条存量条目保留；"
            "停用只阻止新条目，审计不会因此隔离存量条目"
        )
    return {"ok": not errors, "errors": errors, "warnings": warnings, "impact": impact}


def _taxonomy_impact(
    current,
    new_keys: set[str],
    new_topics: dict[str, set[str]],
    new_disabled: dict[str, set[str]],
    conn,
) -> list[dict]:
    rows = conn.execute(
        "SELECT dimension, topic, status, COUNT(*) AS count FROM entries"
        " GROUP BY dimension, topic, status"
    ).fetchall()
    old_keys = set(current.dimensions)
    old_topics = {
        key: set(getattr(dim, "topics", None) or [])
        for key, dim in current.dimensions.items()
    }
    old_disabled = {
        key: set(getattr(dim, "disabled_topics", None) or [])
        for key, dim in current.dimensions.items()
    }
    impact = []
    for row in rows:
        dim, topic = row["dimension"], row["topic"]
        # 只统计当前词表内确实存在的主题被移除；
        # orphan 维度、~ 归档主题、+ 合成主题等词表外数据不算硬删除。
        if topic not in old_topics.get(dim, set()):
            continue
        removed = dim not in new_keys or topic not in new_topics.get(dim, set())
        if removed:
            impact.append(
                {
                    "dimension": dim,
                    "topic": topic,
                    "status": row["status"],
                    "count": row["count"],
                    "removed": True,
                    "dimension_removed": dim in old_keys and dim not in new_keys,
                }
            )
            continue
        if topic in new_disabled.get(dim, set()) - old_disabled.get(dim, set()):
            impact.append(
                {
                    "dimension": dim,
                    "topic": topic,
                    "status": row["status"],
                    "count": row["count"],
                    "removed": False,
                    "disabled": True,
                }
            )
    return impact
