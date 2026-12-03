"""跨用户条目检索与编辑。"""
import hashlib
import logging
import sqlite3
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from pismor.admin.audit import record_admin_audit_safe
from pismor.admin.deps import get_settings, get_taxonomy, require
from pismor.admin.entry_service import (
    EntryExistsError,
    SafetyRejectedError,
    UserDeletedError,
    apply_entry_edit,
    check_entry_create,
    check_entry_edit,
    check_safety,
    create_entry,
    find_conflicting_taboo,
    resolve_keys,
)
from pismor.admin.queries.entries import get_entry_facets, list_entries
from pismor.admin.queries.review import get_entry_detail
from pismor.admin.schemas import (
    EntryCreateIn,
    EntryCreateOut,
    EntryEditCheckOut,
    EntryEditIn,
    EntryEditOut,
    EntryFacetsOut,
    EntryListOut,
    EntryValidateOut,
    EntryVectorRebuildIn,
    EntryVectorRebuildOut,
    ReviewDetailOut,
)
from pismor.core.db import get_conn
from pismor.core.keys import display_key
from pismor.pipeline import writer
from pismor.pipeline.resolver import LlmUnavailable
from pismor.serving import vector_rebuild


logger = logging.getLogger("mem.admin.entries")

router = APIRouter(prefix="/admin/api/entries", tags=["admin-entries"])


@router.get("", response_model=EntryListOut)
def entries(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    dimension: str | None = None,
    status: str | None = None,
    user_source: str | None = None,
    user_id: str | None = None,
    topic: str | None = None,
    q: str | None = None,
    confidence_min: float | None = None,
    confidence_max: float | None = None,
    updated_from: str | None = None,
    updated_to: str | None = None,
    order: Literal["updated_desc", "updated_asc", "confidence_desc"] = "updated_desc",
    _principal=Depends(require("memory.read")),
):
    settings = get_settings(request)
    with closing(get_conn(settings.db_path)) as conn:
        return list_entries(
            conn,
            page=page,
            page_size=page_size,
            dimension=dimension,
            status=status,
            user_source=user_source,
            user_id=user_id,
            topic=topic,
            q=q,
            confidence_min=confidence_min,
            confidence_max=confidence_max,
            updated_from=updated_from,
            updated_to=updated_to,
            order=order,
        )


@router.get("/facets", response_model=EntryFacetsOut)
def facets(request: Request, _principal=Depends(require("memory.read"))):
    settings = get_settings(request)
    with closing(get_conn(settings.db_path)) as conn:
        return get_entry_facets(conn)


@router.get("/detail", response_model=ReviewDetailOut)
def entry_detail(
    request: Request,
    user_source: str,
    user_id: str,
    entry_id: str,
    _principal=Depends(require("memory.read")),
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
    if detail is None:
        raise HTTPException(status_code=404, detail="entry not found")
    return detail


@router.post("/validate-edit", response_model=EntryEditCheckOut)
def validate_edit(
    payload: EntryEditIn,
    request: Request,
    _principal=Depends(require("memory.write")),
):
    settings = get_settings(request)
    taxonomy = get_taxonomy(request)
    llm = getattr(request.app.state, "llm", None)
    with closing(get_conn(settings.db_path)) as conn:
        user_source, user_id = resolve_keys(conn, payload.user_source, payload.user_id)
        try:
            return check_entry_edit(
                conn,
                taxonomy,
                user_source=user_source,
                user_id=user_id,
                entry_id=payload.entry_id,
                new_dimension=payload.new_dimension,
                new_topic=payload.new_topic,
                confidence=payload.confidence,
                status=payload.status,
                summary=payload.summary,
                body=payload.body,
                degraded_reason=payload.degraded_reason,
                expected_version=payload.expected_version,
                max_body_chars=settings.pipeline.max_body_chars,
                llm=llm,
            )
        except LlmUnavailable:
            return {
                "ok": True,
                "errors": [],
                "codes": [],
                "warnings": ["提交时需要语义互斥检查，该服务当前不可用，提交将被拒绝"],
                "conflicts": [],
                "topic": payload.new_topic,
                "confidence": payload.confidence,
                "predicted_status": None,
            }


@router.patch("", response_model=EntryEditOut)
def edit_entry(
    payload: EntryEditIn,
    request: Request,
    principal=Depends(require("memory.write")),
):
    settings = get_settings(request)
    taxonomy = get_taxonomy(request)
    embedder = getattr(request.app.state, "embedder", None)
    llm = getattr(request.app.state, "llm", None)
    with closing(get_conn(settings.db_path)) as conn:
        # 先解析定位键：原值优先、strip 兜底，兼容两种存量键
        user_source, user_id = resolve_keys(conn, payload.user_source, payload.user_id)
        # 向量在写事务外预计算（writer 的既有原则：网络 IO 不持有 WAL 写锁）
        current = conn.execute(
            "SELECT summary, body, dimension, topic, status, variant, confidence, degraded_reason"
            " FROM entries WHERE user_source=? AND user_id=? AND id=?",
            (user_source, user_id, payload.entry_id),
        ).fetchone()
        body_changed = current is not None and payload.body.strip() != current["body"]
        vector = writer.compute_vector(embedder, payload.body) if body_changed else None
        try:
            with conn:
                result = apply_entry_edit(
                    conn,
                    taxonomy,
                    user_source=user_source,
                    user_id=user_id,
                    entry_id=payload.entry_id,
                    expected_version=payload.expected_version,
                    new_dimension=payload.new_dimension,
                    new_topic=payload.new_topic,
                    confidence=payload.confidence,
                    status=payload.status,
                    summary=payload.summary,
                    body=payload.body,
                    degraded_reason=payload.degraded_reason,
                    vector=vector,
                    vector_requested=embedder is not None,
                    max_body_chars=settings.pipeline.max_body_chars,
                    llm=llm,
                )
        except sqlite3.IntegrityError as exc:
            # 兜底：状态/变体组合被 entries 约束触发器拒绝时返回可读 422，避免 500。
            raise HTTPException(status_code=422, detail={
                "errors": [f"条目状态组合不合法：{exc}"],
                "codes": ["invalid_state_combination"],
            }) from None
        except LlmUnavailable:
            return JSONResponse(status_code=503, content={
                "ok": False,
                "code": "llm_unavailable",
                "message": "语义互斥检查服务暂时不可用，记忆未保存，请稍后重试",
            })
    if not result["ok"]:
        status_code = 409 if result.get("stale") or result.get("conflicts") else 422
        raise HTTPException(
            status_code=status_code,
            detail={
                "errors": result["errors"],
                "codes": result.get("codes", []),
                "warnings": result["warnings"],
                "conflicts": result["conflicts"],
            },
        )
    # 审计是 best-effort：业务已提交，日志失败不影响本次编辑
    promoted = (current is not None and current["variant"] == "orphan"
                and payload.status in ("active", "degraded"))
    record_admin_audit_safe(
        settings.db_path,
        principal,
        "orphan.manual_activate" if promoted else "entry.edit",
        display_key(result["dimension"], result["topic"]),
        {
            "old_id": payload.entry_id,
            "new_id": result["id"],
            "from_variant": current["variant"] if current is not None else None,
            "status": result.get("status", payload.status),
            "dimension": payload.new_dimension,
            "topic": payload.new_topic,
            # 审计必须能回答"改了什么"：只记 key/status 无法追溯正文（审查 #10）
            "changed_fields": _changed_fields(current, payload),
            "before": {
                "summary": current["summary"] if current is not None else None,
                "body_sha256": _sha256(current["body"]) if current is not None else None,
                "dimension": current["dimension"] if current is not None else None,
                "topic": current["topic"] if current is not None else None,
                "status": current["status"] if current is not None else None,
                "confidence": current["confidence"] if current is not None else None,
                "degraded_reason": current["degraded_reason"] if current is not None else None,
            },
            "after": {
                "summary": payload.summary.strip(),
                "body_sha256": _sha256(payload.body.strip()),
                "dimension": result["dimension"],
                "topic": result["topic"],
                "status": result.get("status", payload.status),
                "confidence": result.get("confidence"),
                "degraded_reason": payload.degraded_reason,
            },
        },
    )
    return {
        "ok": True,
        "id": result["id"],
        "updated_at": result["updated_at"],
        "warnings": result["warnings"],
    }


@router.post("/vector/rebuild", response_model=EntryVectorRebuildOut)
def rebuild_vector(
    payload: EntryVectorRebuildIn,
    request: Request,
    principal=Depends(require("memory.write")),
):
    """单条重建向量：按当前正文重算，补齐缺失或覆盖旧向量。"""
    settings = get_settings(request)
    embedder = getattr(request.app.state, "embedder", None)
    with closing(get_conn(settings.db_path)) as conn:
        user_source, user_id = resolve_keys(conn, payload.user_source, payload.user_id)
        try:
            result = vector_rebuild.reembed_entry(
                conn,
                embedder,
                user_source=user_source,
                user_id=user_id,
                entry_id=payload.entry_id,
            )
        except vector_rebuild.VectorUnavailable as exc:
            status_code = {"not_found": 404, "embed_failed": 502}.get(exc.reason, 409)
            raise HTTPException(status_code=status_code, detail=str(exc)) from exc
    record_admin_audit_safe(
        settings.db_path,
        principal,
        "entry.vector.rebuild",
        payload.entry_id,
        {
            "user_source": user_source,
            "user_id": user_id,
            "had_vector": result["had_vector"],
            "body_chars": result["body_chars"],
        },
    )
    return {"ok": True, **result}


def _sha256(text: str | None) -> str | None:
    return None if text is None else hashlib.sha256(text.encode()).hexdigest()


def _changed_fields(current, payload: EntryEditIn) -> list[str]:
    if current is None:
        return []
    changed = []
    if (current["summary"] or "") != payload.summary.strip():
        changed.append("summary")
    if (current["body"] or "") != payload.body.strip():
        changed.append("body")
    if current["dimension"] != payload.new_dimension.strip():
        changed.append("dimension")
    if current["topic"] != payload.new_topic.strip():
        changed.append("topic")
    if current["status"] != payload.status:
        changed.append("status")
    if current["confidence"] != payload.confidence:
        changed.append("confidence")
    if (current["degraded_reason"] or "") != (payload.degraded_reason or "").strip():
        changed.append("degraded_reason")
    return changed


def _audit_rejected(db_path, principal, payload, reason: str, target: str) -> None:
    """拒绝创建留痕：条目未写；审计 best-effort，失败只记日志。"""
    record_admin_audit_safe(
        db_path,
        principal,
        "entry.create.rejected",
        target,
        {
            "user_source": payload.user_source,
            "user_id": payload.user_id,
            "dimension": payload.dimension,
            "topic": payload.topic,
            "reason": reason,
        },
    )


def _field_errors(errors) -> list[dict]:
    return [asdict(e) if hasattr(e, "field") else e for e in errors]


@router.post("/validate-create", response_model=EntryValidateOut)
def validate_create(
    payload: EntryCreateIn,
    request: Request,
    _principal=Depends(require("memory.write")),
):
    """创建前只读校验：绝不写入；LLM 缺失且有近邻候选时预警提交将被拒绝。"""
    settings = get_settings(request)
    taxonomy = get_taxonomy(request)
    llm = getattr(request.app.state, "llm", None)
    with closing(get_conn(settings.db_path)) as conn:
        user_source, user_id = resolve_keys(conn, payload.user_source, payload.user_id)
        checked = check_entry_create(
            conn,
            taxonomy,
            user_source=user_source,
            user_id=user_id,
            dimension=payload.dimension,
            topic=payload.topic,
            summary=payload.summary,
            body=payload.body,
            quote=payload.quote,
            confidence=payload.confidence,
            max_body_chars=settings.pipeline.max_body_chars,
        )
        warnings = list(checked.warnings)
        # 敏感主题的置信度会被创建路径压到 cap，预检必须返回同一结果（审查 #5）
        _, _, cap = check_safety(
            taxonomy, payload.dimension, checked.normalized_topic,
            payload.summary, payload.body, payload.quote,
        )
        confidence = min(payload.confidence, cap)
        predicted_status = None
        if checked.ok and not checked.conflicts:
            candidate = {
                "dimension": payload.dimension,
                "topic": checked.normalized_topic,
                "summary": payload.summary,
                "body": payload.body,
                "quote": payload.quote,
            }
            try:
                # 与 create_entry 同源：命中才调 LLM，strict=True 把不可用转成预警
                hit = find_conflicting_taboo(
                    conn, user_source, user_id, candidate, llm, strict=True)
            except LlmUnavailable:
                hit = None
                warnings.append("提交时需要语义互斥检查，该服务当前不可用，提交将被拒绝")
            if hit is not None:
                predicted_status = "degraded"
                warnings.append("命中禁忌冲突，提交后会以冲突降级状态保存")
        return {
            # 与编辑校验同语义：ok = 无字段错误且无同键冲突（conflicts 由前端展示）
            "ok": checked.ok and not checked.conflicts,
            "normalized_topic": checked.normalized_topic,
            "errors": _field_errors(checked.errors),
            "warnings": warnings,
            "conflicts": checked.conflicts,
            "predicted_status": predicted_status,
            "confidence": confidence,
        }


@router.post("", response_model=EntryCreateOut, status_code=201)
def create_entry_endpoint(
    payload: EntryCreateIn,
    request: Request,
    principal=Depends(require("memory.write")),
):
    settings = get_settings(request)
    taxonomy = get_taxonomy(request)
    embedder = getattr(request.app.state, "embedder", None)
    llm = getattr(request.app.state, "llm", None)
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat(timespec="microseconds")
    origin_ref = payload.origin_ref or (
        f"admin:{principal.subject}:{int(now_dt.timestamp())}")
    with closing(get_conn(settings.db_path)) as conn:
        try:
            result = create_entry(
                conn,
                taxonomy,
                user_source=payload.user_source,
                user_id=payload.user_id,
                dimension=payload.dimension,
                topic=payload.topic,
                summary=payload.summary,
                body=payload.body,
                quote=payload.quote,
                confidence=payload.confidence,
                origin_ref=origin_ref,
                embedder=embedder,
                llm=llm,
                now=now,
                max_body_chars=settings.pipeline.max_body_chars,
            )
        except SafetyRejectedError as exc:
            # write_rejected 是写入层基建失败（applied 为空），与安全规则拒绝分开留痕
            reason = ("write_rejected"
                      if exc.errors and exc.errors[0].code == "write_rejected"
                      else "safety_rejected")
            _audit_rejected(settings.db_path, principal, payload, reason,
                            display_key(payload.dimension, payload.topic))
            raise HTTPException(
                status_code=422,
                detail={"errors": _field_errors(exc.errors)},
            ) from exc
        except LlmUnavailable:
            _audit_rejected(settings.db_path, principal, payload, "llm_unavailable",
                            display_key(payload.dimension, payload.topic))
            return JSONResponse(status_code=503, content={
                "ok": False,
                "code": "llm_unavailable",
                "message": "语义互斥检查服务暂时不可用，记忆未保存，请稍后重试",
            })
        except EntryExistsError as exc:
            _audit_rejected(settings.db_path, principal, payload, "entry_exists",
                            display_key(payload.dimension.strip(),
                                        payload.topic.strip()))
            raise HTTPException(
                status_code=409,
                detail={"errors": [exc.message], "existing": exc.existing},
            ) from exc
        except UserDeletedError as exc:
            _audit_rejected(settings.db_path, principal, payload, "user_deleted",
                            display_key(payload.dimension.strip(),
                                        payload.topic.strip()))
            raise HTTPException(
                status_code=409,
                detail={"errors": [str(exc)]},
            ) from exc
        if not result["ok"]:
            raise HTTPException(
                status_code=400,
                detail={
                    "errors": _field_errors(result["errors"]),
                    "warnings": result["warnings"],
                },
            )
        # 审计是 best-effort：apply_actions 已提交，日志失败不影响记忆
        record_admin_audit_safe(
            settings.db_path,
            principal,
            "entry.create",
            display_key(result["dimension"], result["topic"]),
            {
                "user_source": payload.user_source,
                "user_id": payload.user_id,
                "dimension": result["dimension"],
                "topic": result["topic"],
                "status": result["status"],
                "confidence": result["confidence"],
                "origin_type": "admin_manual",
                "origin_ref": origin_ref,
            },
        )
        return result


@router.get("/topics")
def topics(request: Request, detail: bool = False,
           _principal=Depends(require("memory.read"))):
    """词表可用主题（按维度分组）：排除停用主题，供录入表单下拉。

    detail=1 时返回每个主题的 multi/sensitive/aliases，供配置页与录入页渲染。
    """
    taxonomy = get_taxonomy(request)
    if detail:
        return {
            dim.key: {
                topic: {
                    "multi": dim.is_multi(topic),
                    "sensitive": dim.is_sensitive(topic),
                    "aliases": [alias for alias, canonical in
                                (dim.topic_aliases or {}).items()
                                if canonical == topic],
                }
                for topic in dim.enabled_topics()
            }
            for dim in taxonomy.dimensions.values()
        }
    return {
        dim.key: list(dim.enabled_topics())
        for dim in taxonomy.dimensions.values()
    }
