"""条目级物理删除：预览与执行（管理端）。"""
from contextlib import closing

from fastapi import APIRouter, Depends, HTTPException, Request

from pismor.admin.audit import record_admin_audit_safe
from pismor.admin.deps import get_settings, require
from pismor.admin.entry_service import resolve_keys
from pismor.admin.schemas import EntryDeleteOut, EntryDeletePreviewOut
from pismor.core.db import get_conn
from pismor.core.keys import display_key
from pismor.serving.purge import preview_entry_delete, purge_entry

router = APIRouter(prefix="/admin/api/entries", tags=["admin-entries"])


@router.get("/delete-preview", response_model=EntryDeletePreviewOut)
def delete_preview(
    request: Request,
    user_source: str,
    user_id: str,
    entry_id: str,
    cascade: bool = True,
    _principal=Depends(require("memory.delete")),
):
    settings = get_settings(request)
    with closing(get_conn(settings.db_path)) as conn:
        user_source, user_id = resolve_keys(conn, user_source, user_id)
        preview = preview_entry_delete(
            conn,
            user_source=user_source,
            user_id=user_id,
            entry_id=entry_id,
            cascade=cascade,
        )
    if preview is None:
        raise HTTPException(status_code=404, detail="entry not found")
    return preview


@router.delete("", response_model=EntryDeleteOut)
def delete_entry(
    request: Request,
    user_source: str,
    user_id: str,
    entry_id: str,
    cascade: bool = True,
    expected_version: str | None = None,
    force: bool = False,
    principal=Depends(require("memory.delete")),
):
    settings = get_settings(request)
    # 清理已删除用户的残留是高风险操作：默认与公开删除一致 410，需显式 force + 独立权限
    if force and not principal.has("memory.purge_tombstoned"):
        raise HTTPException(
            status_code=403, detail="missing capability: memory.purge_tombstoned")
    # 预览与执行同一事务：避免两次查询之间级联集合变化（expected_cascaded 再兜底）
    with closing(get_conn(settings.db_path)) as conn:
        with conn:
            user_source, user_id = resolve_keys(conn, user_source, user_id)
            preview = preview_entry_delete(
                conn,
                user_source=user_source,
                user_id=user_id,
                entry_id=entry_id,
                cascade=cascade,
            )
            if preview is None:
                raise HTTPException(status_code=404, detail="entry not found")
            if preview["user_deleted"] and not force:
                raise HTTPException(
                    status_code=410,
                    detail={"errors": ["用户已删除；清理残留需 force=true"]},
                )
            if (expected_version is not None
                    and preview["target"]["updated_at"] != expected_version):
                raise HTTPException(
                    status_code=409,
                    detail={"errors": ["条目已变化，请重新预览"]},
                )
            deleted = purge_entry(
                conn,
                user_source=user_source,
                user_id=user_id,
                entry_id=entry_id,
                cascade_conflicts=cascade,
                expected_version=expected_version,
                taboo_merge_threshold=settings.assembler.taboo_merge_threshold,
                expected_cascaded=frozenset(c["id"] for c in preview["cascaded"]),
            )
            if not deleted:
                raise HTTPException(
                    status_code=409,
                    detail={"errors": ["条目已变化，请重新预览"]},
                )
    # 审计是 best-effort：删除已提交，日志失败不影响删除结果
    record_admin_audit_safe(
        settings.db_path,
        principal,
        "entry.delete",
        display_key(preview["target"]["dimension"], preview["target"]["topic"]),
        {
            "user_source": user_source,
            "user_id": user_id,
            "entry_id": entry_id,
            "variant": preview["target"]["variant"],
            "status": preview["target"]["status"],
            "cascade": cascade,
            "deleted_ids": deleted,
            "force": force,
        },
    )
    return {"deleted": deleted}
