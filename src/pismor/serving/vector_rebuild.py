"""单条目向量重建：按当前正文重算 embedding，补齐缺失或覆盖已有向量。

入口在管理后台的条目详情抽屉（memory.write），与编辑保存时的自动重嵌不同：
这里不要求正文发生变化，用于补齐历史缺失、修复嵌入失败留下的空洞，或替换
怀疑已失效的旧向量。批量回填仍在 scripts/backfill_vectors.py。
"""
import json
import logging
import sqlite3

from pismor.pipeline import writer

logger = logging.getLogger("mem.vector_rebuild")


class VectorUnavailable(Exception):
    """单条重建不可执行；reason 供路由映射 HTTP 状态。"""

    def __init__(self, reason: str, message: str):
        self.reason = reason
        super().__init__(message)


def _has_embeddings_table(conn) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='embeddings'"
    ).fetchone() is not None


def requires_vector(status: str, variant: str) -> bool:
    """该行是否应持有向量：与 vector_health / backfill_vectors 的目标集一致。"""
    if status in ("pending_review", "orphan_topic"):
        return True
    return status in ("active", "degraded") and variant in ("normal", "conflict")


def reembed_entry(conn, embedder, *, user_source: str, user_id: str, entry_id: str) -> dict:
    """重算单条向量并落库，返回 {id, had_vector, body_chars}。

    网络 IO 在写事务外完成（与 writer 既有原则一致）；写入失败整体回滚，
    旧向量保留，不会因重建失败让条目失去召回。
    """
    if embedder is None:
        raise VectorUnavailable("embedding_disabled", "嵌入服务未启用，无法重建向量")
    if not _has_embeddings_table(conn):
        raise VectorUnavailable(
            "table_missing", "向量表不存在：请以 embedding.enabled=true 启动服务后再试")
    row = conn.execute(
        "SELECT id, body, status, variant FROM entries"
        " WHERE user_source=? AND user_id=? AND id=?",
        (user_source, user_id, entry_id),
    ).fetchone()
    if row is None:
        raise VectorUnavailable("not_found", "条目不存在或已被删除")
    if not requires_vector(row["status"], row["variant"]):
        raise VectorUnavailable(
            "not_recallable", "该条目不在向量召回集合内（归档/trace 行不需要向量）")
    body = (row["body"] or "").strip()
    if not body:
        raise VectorUnavailable("empty_body", "条目正文为空，无法生成向量")
    vector = writer.compute_vector(embedder, body)
    if vector is None:
        raise VectorUnavailable("embed_failed", "嵌入服务不可用，向量未重建")
    had_vector = bool(writer.entry_has_vector(conn, entry_id))
    try:
        with conn:
            conn.execute("DELETE FROM embeddings WHERE entry_id=?", (entry_id,))
            conn.execute(
                "INSERT INTO embeddings (entry_id,user_source,user_id,embedding)"
                " VALUES (?,?,?,?)",
                (entry_id, user_source, user_id, json.dumps(list(vector))),
            )
    except sqlite3.Error as exc:
        logger.exception("vector rebuild write failed for %s", entry_id)
        raise VectorUnavailable("write_failed", f"向量写入失败：{exc}") from exc
    return {"id": entry_id, "had_vector": had_vector, "body_chars": len(body)}
