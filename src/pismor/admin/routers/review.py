"""复核工作台管理 API：队列、筛选面、条目详情、判定。"""
import logging
from contextlib import closing
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from pismor.admin.audit import record_admin_audit_safe
from pismor.admin.deps import require, get_settings, get_taxonomy
from pismor.admin.queries.review import get_entry_detail, get_facets, list_queue
from pismor.admin.schemas import (
    ReviewDecisionIn,
    ReviewDecisionOut,
    ReviewDetailOut,
    ReviewFacetsOut,
    ReviewQueueOut,
)
from pismor.core.db import get_conn
from pismor.serving.review_flow import DecisionRequest, ReviewRuntime, execute_decision

logger = logging.getLogger("mem.admin.review")


router = APIRouter(prefix="/admin/api/review", tags=["admin-review"])


@router.get("/queue", response_model=ReviewQueueOut)
def queue(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    dimension: str | None = None,
    user_source: str | None = None,
    user_id: str | None = None,
    entry_id: str | None = None,
    q: str | None = None,
    order: Literal["oldest", "newest"] = "oldest",
    _principal=Depends(require("review.read")),
):
    settings = get_settings(request)
    with closing(get_conn(settings.db_path)) as conn:
        return list_queue(
            conn,
            page=page,
            page_size=page_size,
            dimension=dimension,
            user_source=user_source,
            user_id=user_id,
            entry_id=entry_id,
            q=q,
            order=order,
            auto_min=settings.gate.auto_min,
            inferred_cap=settings.gate.inferred_cap,
        )


@router.get("/facets", response_model=ReviewFacetsOut)
def facets(request: Request, _principal=Depends(require("review.read"))):
    settings = get_settings(request)
    with closing(get_conn(settings.db_path)) as conn:
        return get_facets(conn)


@router.get("/entry", response_model=ReviewDetailOut)
def entry_detail(
    request: Request,
    user_source: str,
    user_id: str,
    entry_id: str,
    _principal=Depends(require("review.read")),
):
    settings = get_settings(request)
    with closing(get_conn(settings.db_path)) as conn:
        detail = get_entry_detail(
            conn,
            user_source=user_source,
            user_id=user_id,
            entry_id=entry_id,
            auto_min=settings.gate.auto_min,
            inferred_cap=settings.gate.inferred_cap,
        )
        siblings = []
        if detail is not None:
            entry = detail["entry"]
            siblings = [dict(row) for row in conn.execute(
                "SELECT id, dimension, topic, variant, variant_seq, status, summary"
                " FROM entries WHERE user_source=? AND user_id=? AND dimension=? AND topic=?"
                " AND id<>? AND status IN ('active','degraded','pending_review')"
                " ORDER BY variant_seq, updated_at DESC",
                (user_source, user_id, entry["dimension"], entry["topic"], entry_id),
            ).fetchall()]
    if detail is None:
        raise HTTPException(status_code=404, detail="entry not found")
    # 供复核台把自由 topic 归一到白名单（confirm 的 topic 参数只能在白名单内）
    dim = get_taxonomy(request).dimensions.get(detail["entry"]["dimension"])
    detail["allowed_topics"] = list(getattr(dim, "topics", None) or []) if dim else []
    detail["multi"] = bool(
        dim and detail["entry"]["topic"] in (dim.topics or [])
        and dim.is_multi(detail["entry"]["topic"]))
    detail["siblings"] = siblings
    return detail


@router.post("/decision", response_model=ReviewDecisionOut, response_model_exclude_none=True)
def decide(
    payload: ReviewDecisionIn,
    request: Request,
    principal=Depends(require("review.decide")),
):
    settings = get_settings(request)
    embedder = getattr(request.app.state, "embedder", None)
    store = getattr(request.app.state, "taxonomy_store", None)

    runtime = ReviewRuntime.from_settings(
        settings,
        taxonomy=get_taxonomy(request),
        embedder=embedder,
        taxonomy_store=store,
    )
    with closing(get_conn(settings.db_path)) as conn:
        result = execute_decision(conn, DecisionRequest(**payload.model_dump()), runtime)
    # 审计是 best-effort：判定已提交，日志失败不影响结果
    record_admin_audit_safe(
        settings.db_path,
        principal,
        "review.decision",
        f"{payload.user_source}/{payload.user_id}/{payload.entry_id}",
        {
            "decision": payload.decision,
            "entry_version": payload.entry_version,
            "noop": result.get("noop"),
        },
    )
    return result
