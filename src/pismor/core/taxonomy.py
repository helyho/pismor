from dataclasses import dataclass, field
from pathlib import Path

import yaml


@dataclass(frozen=True)
class Topic:
    """单个主题的属性。配置里一个主题只写一处，运行期再展开成兼容视图。"""

    name: str
    aliases: tuple[str, ...] = ()
    multi: bool | None = None      # None = 继承维度默认值
    sensitive: bool | str | None = None  # None = 继承维度默认值
    note: str | None = None
    disable: bool = False


@dataclass(frozen=True)
class Dimension:
    key: str
    name: str
    priority: int
    topics: list[str]
    guidance: str
    sensitive: bool | str = False
    multi: bool = False
    topic_defs: dict = field(default_factory=dict)
    topic_overrides: dict = None
    # 停用主题仍保留在 topics 中：存量条目继续可读，审计不因此隔离；
    # 抽取与 orphan 启用不再接收这些主题的新条目。
    disabled_topics: list[str] = field(default_factory=list)
    # 自由 topic → 白名单 topic 的归一别名：抽取时命中即改写为 canonical，
    # 避免同一语义拆成多个 topic 行（taboo 禁止运行期扩充，靠别名收敛碎片）。
    topic_aliases: dict = field(default_factory=dict)

    def topic_def(self, topic: str) -> Topic | None:
        return (self.topic_defs or {}).get(topic)

    def is_multi(self, topic: str) -> bool:
        """主题是否允许多条独立记忆；主题未配则继承维度默认值。"""
        td = self.topic_def(topic)
        if td is not None and td.multi is not None:
            return bool(td.multi)
        return bool(self.multi)

    def is_sensitive(self, topic: str) -> bool:
        """主题是否触发敏感上限（置信压顶、禁精确细节、禁自动启用）。

        主题显式值优先；维度默认的 "partial" 表示部分敏感，不触发上限，
        与既有抽取口径保持一致。
        """
        td = self.topic_def(topic)
        if td is not None and td.sensitive is not None:
            return bool(td.sensitive)
        default = self.sensitive
        if isinstance(default, str) and default.lower() == "partial":
            return False
        return bool(default)

    def enabled_topics(self) -> list[str]:
        disabled = set(self.disabled_topics or [])
        return [t for t in (self.topics or []) if t not in disabled]


@dataclass(frozen=True)
class Taxonomy:
    meta: dict
    dimensions: dict[str, Dimension]
    invariants: list[str]
    regression_cases: list[dict]
    path: Path | None = None  # 词表文件路径（aggregator 启用时写回 topics/regression_cases 用）

    def priority_order(self) -> tuple[str, ...]:
        """运行时维度顺序：priority 升序（配置校验保证不重复）。"""
        return tuple(d.key for d in sorted(self.dimensions.values(), key=lambda x: x.priority))


def _parse_new_topics(dim_key: str, raw: dict) -> tuple[list[str], dict, list, dict]:
    """新格式 topics 映射 → 名称列表、别名、停用、覆盖视图。

    一个别名在同一维度内只能指向一个主题；别名也不得与任一主题同名，
    否则归一化无法判断该用哪个主题。
    """
    names = list(raw.keys())
    aliases: dict[str, str] = {}
    disabled: list[str] = []
    overrides: dict[str, dict] = {}
    owner: dict[str, str] = {}
    for name in names:
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"{dim_key}.topics 不能包含空主题名")
        spec = raw[name]
        if spec is None:
            spec = {}
        if not isinstance(spec, dict):
            raise ValueError(f"{dim_key}.topics.{name} 必须是 mapping")
        unknown = set(spec) - {"aliases", "multi", "sensitive", "note", "disable"}
        if unknown:
            raise ValueError(
                f"{dim_key}.topics.{name} 含未知字段: {', '.join(sorted(unknown))}")
        topic_aliases = spec.get("aliases") or []
        if not isinstance(topic_aliases, list):
            raise ValueError(f"{dim_key}.topics.{name}.aliases 必须是列表")
        for alias in topic_aliases:
            if not isinstance(alias, str) or not alias.strip():
                raise ValueError(f"{dim_key}.topics.{name}.aliases 不能包含空字符串")
            alias = alias.strip()
            if alias in owner and owner[alias] != name:
                raise ValueError(
                    f"{dim_key}.topics.{name}.aliases 别名重复: {alias} 已属于 {owner[alias]}")
            if alias in raw:
                raise ValueError(
                    f"{dim_key}.topics.{name}.aliases.{alias} 与主题同名；"
                    "别名会覆盖白名单主题原义")
            owner[alias] = name
            aliases[alias] = name
        if spec.get("disable"):
            disabled.append(name)
        override = {k: spec[k] for k in ("sensitive", "note") if k in spec}
        if override:
            overrides[name] = override
    return names, aliases, disabled, overrides


def _parse_dimension(d: dict) -> Dimension:
    key = d["key"]
    raw_topics = d["topics"]
    if isinstance(raw_topics, dict):
        names, aliases, disabled, overrides = _parse_new_topics(key, raw_topics)
        defs = {
            name: Topic(
                name=name,
                aliases=tuple(
                    (raw_topics[name] or {}).get("aliases") or []),
                multi=(raw_topics[name] or {}).get("multi"),
                sensitive=(raw_topics[name] or {}).get("sensitive"),
                note=(raw_topics[name] or {}).get("note"),
                disable=bool((raw_topics[name] or {}).get("disable")),
            )
            for name in names
        }
    elif isinstance(raw_topics, list):
        # 兼容旧格式：四个平级字段在加载时展开成同一套运行期视图。
        names = list(raw_topics)
        aliases = dict(d.get("topic_aliases") or {})
        disabled = list(d.get("disabled_topics") or [])
        overrides = dict(d.get("topic_overrides") or {})
        defs = {
            name: Topic(
                name=name,
                aliases=tuple(a for a, c in aliases.items() if c == name),
                sensitive=(overrides.get(name) or {}).get("sensitive"),
                note=(overrides.get(name) or {}).get("note"),
                disable=name in disabled,
            )
            for name in names
        }
    else:
        raise ValueError(f"{key}.topics 必须是列表或 mapping")
    return Dimension(
        key=key, name=d["name"], priority=d["priority"],
        topics=names, guidance=d["guidance"],
        sensitive=d.get("sensitive", False),
        multi=bool(d.get("multi", False)),
        topic_defs=defs,
        topic_overrides=overrides,
        disabled_topics=disabled,
        topic_aliases=aliases,
    )


def load_taxonomy(path: Path) -> Taxonomy:
    if not path.exists():
        raise FileNotFoundError(path)
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    dims = {}
    for d in raw["dimensions"]:
        dim = _parse_dimension(d)
        dims[dim.key] = dim
    return Taxonomy(meta=raw.get("meta", {}), dimensions=dims,
                    invariants=raw.get("invariants", []), regression_cases=raw.get("regression_cases", []),
                    path=path)
