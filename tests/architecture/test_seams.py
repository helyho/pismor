"""架构护栏：条目生命周期规则只在 core.lifecycle 声明。

这些测试扫描源码，防止同一业务不变量重新散落成多份 SQL 片段。
新增例外时请先问：它是否真的拥有这条规则，还是应该调用 core.lifecycle。
"""
from pathlib import Path
import re

SRC = Path(__file__).resolve().parents[2] / "src" / "pismor"

# 硬编码的墓碑谓词副本：只允许 core/lifecycle.py 用 {alias} 生成。
ALIVE_LITERAL = re.compile(r"t\.user_source=entries\.user_source")

# 直接读 tombstones 的文件白名单：规则声明 + 墓碑写/报表所有权。
TOMBSTONE_READERS = {
    "core/lifecycle.py",       # 规则本身
    "serving/memory.py",       # soft delete / restore / purge 的写路径
    "serving/audit.py",        # 一次取全量墓碑集合
    "admin/queries/users.py",  # 墓碑列表与详情
    "admin/queries/system.py", # tombstones 计数
    "admin/queries/overview.py",  # tombstones 计数
}

# 直接改 entries.status 的文件白名单：每处都必须接 core.lifecycle 的校验。
STATUS_WRITERS = {
    "pipeline/writer.py",
    "pipeline/aggregator.py",
    "pipeline/runner.py",
    "serving/review.py",
    "serving/audit.py",
    "admin/entry_service.py",
}

# 同一个 UPDATE 语句内出现 status=；窗口只够覆盖跨行拼接的列清单。
_STATUS_UPDATE = re.compile(r"UPDATE\s+entries\s+SET[\s\S]{0,300}?\bstatus\s*=", re.I)


def _sources():
    for path in SRC.rglob("*.py"):
        yield path.relative_to(SRC).as_posix(), path.read_text(encoding="utf-8")


def _hits(pattern: re.Pattern) -> dict[str, list[int]]:
    found: dict[str, list[int]] = {}
    for rel, text in _sources():
        lines = [n for n, line in enumerate(text.splitlines(), 1) if pattern.search(line)]
        if lines:
            found[rel] = lines
    return found


def test_tombstone_predicate_is_not_copied():
    hits = _hits(ALIVE_LITERAL)
    assert hits == {}, f"用 core.lifecycle.alive_sql(alias) 代替手写谓词: {hits}"


def test_tombstone_reads_are_confined():
    offenders = sorted(set(_hits(re.compile(r"FROM\s+tombstones", re.I))) - TOMBSTONE_READERS)
    assert offenders == [], f"tombstones 读取越界，改走 core.lifecycle: {offenders}"


def test_status_updates_are_confined():
    offenders = sorted(set(_hits(_STATUS_UPDATE)) - STATUS_WRITERS)
    assert offenders == [], f"entries.status 写入越界，接 core.lifecycle: {offenders}"


def test_status_writers_import_the_rule():
    missing = []
    for rel, text in _sources():
        if rel not in STATUS_WRITERS:
            continue
        if "check_transition" not in text:
            missing.append(rel)
    assert missing == [], f"白名单文件没有接状态机校验: {missing}"


# 直接对 entries.conflict_with 做 JSON 解析/序列化的文件白名单：只有值类型自己。
CONFLICT_MARK_OWNER = "core/conflict_marks.py"

_JSON_ON_CONFLICT = re.compile(
    r"json\.(?:loads|dumps)\s*\([^\n]*(?:conflict_with|conflicting_ids)", re.I)

# 各模块曾各自复制的标记辅助函数名；回潮即失败。
_OLD_MARK_HELPERS = re.compile(r"def\s+_(?:load|parse|replace)_marks\s*\(")


def test_conflict_marks_json_is_confined():
    offenders = sorted(set(_hits(_JSON_ON_CONFLICT)) - {CONFLICT_MARK_OWNER})
    assert offenders == [], f"conflict_with 的 JSON 读写越界，改走 core.conflict_marks: {offenders}"


def test_no_conflict_mark_helper_copies():
    hits = _hits(_OLD_MARK_HELPERS)
    assert hits == {}, f"标记集合的解析/改写只能有 core.conflict_marks 一份: {hits}"

# 复核判定的编排只允许在 serving/review_flow.py：两个入口不得各自拼事务。
_REVIEW_CALL = re.compile(r"\bapply_review_decision\s*\(", re.I)


def test_review_decision_call_is_confined():
    hits = set(_hits(_REVIEW_CALL)) - {"serving/review_flow.py", "serving/review.py"}
    assert hits == set(), f"复核判定编排只能有 review_flow 一份: {sorted(hits)}"


# 别名落盘只允许在 review_flow（事务提交后），入口不得再直接调用。
_ALIAS_CALL = re.compile(r"\bwrite_pending_alias\s*\(", re.I)


def test_alias_write_is_confined():
    hits = set(_hits(_ALIAS_CALL)) - {"serving/review_flow.py", "core/taxonomy_edit.py"}
    assert hits == set(), f"别名落盘只在 review_flow 的提交后钩子里: {sorted(hits)}"


def _call_args(source: str, callee: str) -> str:
    """取一次调用的括号内文本（括号平衡，够单层嵌套用）。"""
    start = source.index(callee) + len(callee)
    depth = 1
    i = start
    while i < len(source) and depth:
        if source[i] == "(":
            depth += 1
        elif source[i] == ")":
            depth -= 1
        i += 1
    return source[start:i - 1]


def test_assemble_binding_is_centralized():
    """生产入口只构造 AssemblePolicy，不再逐个搬运 settings 字段。"""
    for rel in ("serving/api.py", "admin/routers/users.py"):
        source = (SRC / rel).read_text(encoding="utf-8")
        assert "AssemblePolicy.from_settings(" in source, f"{rel} 未使用 AssemblePolicy"
        args = _call_args(source, "assembler.assemble(")
        for key in ("taboo_budget_share=", "half_life_days=", "min_similarity=",
                    "recall_conflicts=", "taboo_merge_threshold=", "related_top_k="):
            assert key not in args, f"{rel} 的 assemble 调用仍在搬运 {key}"
        assert "policy=" in args, f"{rel} 的 assemble 调用未传 policy"

# ---------------------------------------------------------------------------
# 配置：字段规则只在 core.config，保存/恢复编排只在 admin.config_flow
# ---------------------------------------------------------------------------

# config_files 定义并实现；config_flow 是保存/恢复编排；
# taxonomy_edit 写待审 alias 文件（独立用途，不是保存/恢复）。
CONFIG_WRITE_OWNERS = {
    "core/config_files.py",
    "admin/config_flow.py",
    "core/taxonomy_edit.py",
}
_WRITE_CONFIG = re.compile(r"\bwrite_config\s*\(", re.I)


def test_config_writes_go_through_flow():
    offenders = sorted(set(_hits(_WRITE_CONFIG)) - CONFIG_WRITE_OWNERS)
    assert offenders == [], f"保存/恢复编排越界，改走 admin.config_flow: {offenders}"


def test_config_numeric_rules_are_derived():
    text = (SRC / "admin" / "config_service.py").read_text(encoding="utf-8")
    assert "numeric_rules()" in text, "validate_settings 应从 core.config.numeric_rules() 派生范围"
    assert '_num_errors(raw, "' not in text, "不得再手写字面量路径声明范围"


def test_dead_config_helpers_stay_deleted():
    hits = _hits(re.compile(r"\b(?:restore_config|copy_file)\s*\(", re.I))
    assert hits == {}, f"未使用的旧实现不得回潮: {hits}"


# LIKE 转义符只在 common.py 声明；各查询用 like_expr / like_any 生成片段。
LIKE_OWNER = "admin/queries/common.py"
_LIKE_ESCAPE = re.compile(r"ESCAPE\s+'\\\\'", re.I)


def test_like_escape_is_declared_once():
    offenders = sorted(set(_hits(_LIKE_ESCAPE)) - {LIKE_OWNER})
    assert offenders == [], (
        f"LIKE ESCAPE 只在 common.py 声明，改用 like_expr/like_any: {offenders}"
    )
