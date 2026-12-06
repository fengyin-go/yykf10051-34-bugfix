"""分段办结、养护交接与办结批次的便捷接口。

通用登记 / 动作链仍走 ``app.routers.resource``（``/api/{module}``）；
本路由只提供面向“从养护方案回读施工/验收状态”和“养护交接”的只读视图，
以及批次创建 / 办结的语义化入口，业务规则全部位于 ``app.services.completion``。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel

from app.schemas import ActionResult, PageResult
from app.services import SERVICES
from app.services.completion import (
    CompletionError,
    handover_view_for_code,
    plan_readback,
    reclaim_scope,
)

router = APIRouter(prefix="/api/completion", tags=["分段办结与养护交接"])


class ReclaimPayload(BaseModel):
    方案编号: str
    交工范围: str | None = None
    范围: str | None = None
    分段: str | None = None
    交工凭据: str | None = None
    凭据编号: str | None = None
    领办人: str | None = None


@router.get("/plans/{plan_code}")
def get_plan_readback(plan_code: str) -> dict[str, Any]:
    """从养护方案回读施工状态与验收状态（含完工清单与关联验收单）。"""
    data = plan_readback(plan_code)
    if data is None:
        return {"found": False, "方案编号": plan_code, "message": f"养护方案「{plan_code}」不存在"}
    return {"found": True, **data}


@router.get("/handover/{plan_code}")
def get_handover(plan_code: str) -> dict[str, Any]:
    """养护交接视图：是否持有北幅可立即移交凭据、撤回终态与重新领办要求。"""
    return handover_view_for_code(plan_code)


@router.post("/reclaim", response_model=ActionResult)
def post_reclaim(payload: ReclaimPayload) -> ActionResult:
    """撤回形成终态后，凭已有交工证据为指定分段办理重新领办。"""
    scope = payload.交工范围 or payload.范围 or payload.分段 or ""
    evidence = payload.交工凭据 or payload.凭据编号 or ""
    try:
        record = reclaim_scope(
            payload.方案编号,
            scope,
            evidence or None,
            payload.领办人 or "",
        )
    except CompletionError as exc:
        return ActionResult(ok=False, message=exc.message)
    return ActionResult(
        ok=True,
        message=f"已凭交工凭据「{record['凭据编号']}」为「{record['范围']}」办理重新领办",
        entry=record,
    )


@router.get("/batches", response_model=PageResult[dict])
def list_batches(page: int = 1, size: int = 20) -> PageResult[dict]:
    items, total = SERVICES["closure_batch"].list_entries(page=page, size=size)
    return PageResult(items=items, total=total, page=page, size=size)


@router.post("/batches", response_model=ActionResult)
def create_batch(payload: dict[str, Any]) -> ActionResult:
    # 兼容标准 {values: {...}} 契约与直接提交批次字段两种请求体。
    values = payload.get("values") if isinstance(payload.get("values"), dict) else payload
    entry, missing = SERVICES["closure_batch"].create_entry(values)
    if missing:
        return ActionResult(ok=False, message=f"缺少必填字段：{'、'.join(missing)}")
    return ActionResult(
        ok=True,
        message=f"办结批次「{entry.get('批次编号')}」已受理，明细事项尚未生效，可提交办结",
        entry=entry,
    )


@router.post("/batches/{batch_id}/items", response_model=ActionResult)
def add_batch_items(batch_id: int, payload: dict[str, Any]) -> ActionResult:
    raw_items = (
        payload.get("items")
        or payload.get("明细")
        or payload.get("事项")
        or (payload.get("values") or {}).get("明细")
        if isinstance(payload, dict)
        else None
    )
    entry, message = SERVICES["closure_batch"].add_items(batch_id, raw_items)
    return ActionResult(ok=entry is not None, message=message, entry=entry)


@router.post("/batches/{batch_id}/finalize", response_model=ActionResult)
def finalize_batch(batch_id: int) -> ActionResult:
    entry, message = SERVICES["closure_batch"].run_action(batch_id, "提交办结")
    return ActionResult(ok=entry is not None, message=message, entry=entry)
