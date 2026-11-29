"""管理后台的操作日志（best-effort，非合规审计）。

契约：
- 日志写入失败绝不决定业务成败；业务事务提交后再调用 ``*_safe``。
- 失败只记 WARNING，包含 action/target/detail 截断，作为最后兜底。
- 不做 outbox、重试队列、完整性校验、请求上下文采集。
"""
from __future__ import annotations

import json
import logging
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from pismor.admin.deps import Principal
from pismor.core.db import get_conn

logger = logging.getLogger("mem.admin.audit")


def record_actor_audit(
    conn,
    actor: str,
    action: str,
    target: str,
    detail: Any = None,
) -> None:
    """按原始 actor 写入审计；调用方负责事务边界。"""
    conn.execute(
        "INSERT INTO admin_audit (actor, action, target, ts, detail) VALUES (?, ?, ?, ?, ?)",
        (
            actor,
            action,
            target,
            datetime.now(timezone.utc).isoformat(timespec="microseconds"),
            json.dumps(detail, ensure_ascii=False, default=str) if detail is not None else None,
        ),
    )


def record_admin_audit(
    conn,
    principal: Principal,
    action: str,
    target: str,
    detail: Any = None,
) -> None:
    """按 Principal 写入审计；调用方负责事务边界。"""
    record_actor_audit(conn, principal.subject, action, target, detail)


def _truncate_detail(detail: Any, limit: int = 1000) -> str:
    if detail is None:
        return ""
    try:
        text = json.dumps(detail, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = repr(detail)
    return text[:limit]


def record_actor_audit_safe(
    db_path: Path,
    actor: str,
    action: str,
    target: str,
    detail: Any = None,
) -> None:
    """best-effort 写入：独立连接、独立事务，失败只 WARNING，绝不冒泡。"""
    try:
        with closing(get_conn(db_path)) as conn, conn:
            record_actor_audit(conn, actor, action, target, detail)
    except Exception as exc:  # 日志系统不该拖垮业务
        logger.warning(
            "admin audit lost: actor=%s action=%s target=%s detail=%s err=%s",
            actor, action, target, _truncate_detail(detail), exc,
        )


def record_admin_audit_safe(
    db_path: Path,
    principal: Principal,
    action: str,
    target: str,
    detail: Any = None,
) -> None:
    """按 Principal 的 best-effort 审计；业务提交后调用。"""
    record_actor_audit_safe(
        db_path, getattr(principal, "subject", "unknown"), action, target, detail,
    )


def purge_admin_audit(conn, keep_days: int, *, now: datetime | None = None) -> int:
    """删除超过保留期的日志行；keep_days<=0 表示永久保留。返回删除行数。"""
    if keep_days <= 0:
        return 0
    cutoff = ((now or datetime.now(timezone.utc)) - timedelta(days=keep_days)).isoformat(
        timespec="microseconds")
    cur = conn.execute("DELETE FROM admin_audit WHERE ts < ?", (cutoff,))
    conn.commit()
    return cur.rowcount
