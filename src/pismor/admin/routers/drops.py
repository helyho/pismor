"""未决维度：词表外维度候选的聚合、明细与人工处置标记。"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from pismor.admin.audit import record_admin_audit_safe
from pismor.admin.deps import Principal, get_settings, require
from pismor.core.db import get_conn

router = APIRouter(prefix="/admin/api/extraction-drops", tags=["admin-extraction-drops"])


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _since(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


@router.get("/summary")
def summary(request: Request, days: int = Query(30, ge=1, le=365),
            _=Depends(require("taxonomy.read"))):
    settings = get_settings(request)
    with closing(get_conn(settings.db_path)) as conn:
        rows = conn.execute(
            "SELECT dimension_raw, reason, COUNT(*) AS count,"
            " MIN(ts) AS first_ts, MAX(ts) AS latest_ts"
            " FROM extraction_drops WHERE ts >= ? AND replayed_at IS NULL"
            " AND reason='dimension_uncovered'"
            " GROUP BY dimension_raw, reason ORDER BY count DESC, dimension_raw",
            (_since(days),)).fetchall()
    return {"days": days, "items": [dict(r) for r in rows]}


@router.get("")
def list_rows(request: Request, dimension_raw: str | None = None,
              reason: str | None = "dimension_uncovered",
              include_resolved: bool = False, limit: int = Query(100, ge=1, le=500),
              _=Depends(require("taxonomy.read"))):
    settings = get_settings(request)
    where, args = [], []
    if dimension_raw is not None:
        where.append("dimension_raw = ?")
        args.append(dimension_raw)
    if reason:
        where.append("reason = ?")
        args.append(reason)
    if not include_resolved:
        where.append("replayed_at IS NULL")
    sql = ("SELECT id, ts, user_source, user_id, dimension_raw, topic_raw, summary,"
           " reason, origin_type, origin_ref, replayed_at FROM extraction_drops")
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    with closing(get_conn(settings.db_path)) as conn:
        rows = conn.execute(sql, args).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.post("/{drop_id}/resolve")
def resolve(drop_id: int, request: Request,
            principal: Principal = Depends(require("taxonomy.write"))):
    settings = get_settings(request)
    now = _utcnow()
    with closing(get_conn(settings.db_path)) as conn:
        cur = conn.execute(
            "UPDATE extraction_drops SET replayed_at=? WHERE id=? AND replayed_at IS NULL",
            (now, drop_id))
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="未决维度记录不存在或已处理")
    record_admin_audit_safe(settings.db_path, principal, "orphan_drop.resolve",
                            f"drop:{drop_id}", {"resolved_at": now})
    return {"ok": True, "id": drop_id, "resolved_at": now}
