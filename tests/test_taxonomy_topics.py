"""词表主题结构：一主题一处配置 aliases/multi/sensitive/disable。"""
from pathlib import Path

import pytest

from pismor.core.taxonomy import load_taxonomy

REPO = Path(__file__).resolve().parents[1]


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "taxonomy.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_new_topic_map_loads_all_properties(tmp_path):
    path = _write(tmp_path, """
meta: {version: 4}
dimensions:
  - key: d1
    name: D1
    priority: 0
    guidance: g
    multi: true
    topics:
      a:
        aliases: [aa, aaa]
      b:
        multi: false
        sensitive: true
        note: n
      c:
        disable: true
""")
    tax = load_taxonomy(path)
    dim = tax.dimensions["d1"]
    assert dim.topics == ["a", "b", "c"]
    assert dim.topic_aliases == {"aa": "a", "aaa": "a"}
    assert dim.disabled_topics == ["c"]
    assert dim.topic_overrides == {"b": {"sensitive": True, "note": "n"}}
    assert dim.is_multi("a") is True
    assert dim.is_multi("b") is False
    assert dim.is_multi("c") is True
    assert dim.is_sensitive("b") is True
    assert dim.is_sensitive("a") is False


def test_legacy_list_still_loads(tmp_path):
    path = _write(tmp_path, """
meta: {version: 3}
dimensions:
  - key: d
    name: D
    priority: 0
    guidance: g
    topics: [a, b]
    disabled_topics: [b]
    topic_aliases: {aa: a}
    topic_overrides: {a: {sensitive: true, note: n}}
""")
    dim = load_taxonomy(path).dimensions["d"]
    assert dim.topics == ["a", "b"]
    assert dim.topic_aliases == {"aa": "a"}
    assert dim.disabled_topics == ["b"]
    assert dim.topic_overrides == {"a": {"sensitive": True, "note": "n"}}
    assert dim.multi is False
    assert dim.is_multi("a") is False


def test_duplicate_alias_across_topics_rejected(tmp_path):
    path = _write(tmp_path, """
dimensions:
  - key: d
    name: D
    priority: 0
    guidance: g
    topics:
      a: {aliases: [x]}
      b: {aliases: [x]}
""")
    with pytest.raises(ValueError, match="别名重复"):
        load_taxonomy(path)


def test_alias_shadowing_topic_rejected(tmp_path):
    path = _write(tmp_path, """
dimensions:
  - key: d
    name: D
    priority: 0
    guidance: g
    topics:
      a: {}
      b: {aliases: [a]}
""")
    with pytest.raises(ValueError, match="与主题同名"):
        load_taxonomy(path)


def test_shipped_taxonomy_keeps_semantics():
    tax = load_taxonomy(REPO / "config" / "taxonomy.yaml")
    assert tax.dimensions["taboo"].topics == [
        "format", "tone", "action", "topic_area", "tool"]
    assert tax.dimensions["identity"].topics == [
        "name", "language", "timezone", "occupation", "org", "region"]
    assert tax.dimensions["preference"].topics == [
        "verbosity", "style", "format", "depth", "tool", "lang", "framework", "code_style"]
    assert tax.dimensions["fact"].topics == [
        "family", "possession", "event", "health", "education", "skill"]
    assert tax.dimensions["context"].topics == [
        "current_task", "constraint", "one_off_request"]
    assert tax.dimensions["taboo"].is_multi("format") is True
    assert tax.dimensions["identity"].is_multi("occupation") is False
    assert tax.dimensions["preference"].is_multi("tool") is True
    assert tax.dimensions["preference"].is_multi("lang") is False
    assert tax.dimensions["fact"].is_multi("skill") is True
    assert tax.dimensions["fact"].is_multi("education") is False
    assert tax.dimensions["context"].is_multi("constraint") is True
    assert tax.dimensions["identity"].is_sensitive("region") is True
    assert tax.dimensions["fact"].is_sensitive("health") is True
    assert tax.dimensions["identity"].is_sensitive("occupation") is False
    assert tax.dimensions["fact"].is_sensitive("family") is False
    assert tax.dimensions["preference"].topic_aliases["措辞"] == "style"
    assert tax.dimensions["taboo"].topic_aliases["不要表格"] == "format"
