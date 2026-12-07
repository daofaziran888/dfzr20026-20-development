"""年检证书办理接口：按批号收件、逐证补正、交监察核查、重启核对与回单落账。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.schemas import ActionResult
from app.services import service_for

router = APIRouter(prefix="/api/annual", tags=["年检证书"])


class BatchRequest(BaseModel):
    batch_no: str = Field(min_length=1, alias="批号", description="整批送交的批号")
    agency: str = Field(min_length=1, alias="检验机构", description="送交材料的检验机构")
    issuer: str | None = Field(default=None, alias="签出人", description="机构签出人")
    receiver: str | None = Field(default=None, alias="收件人", description="年检端收件人")
    delivered: str | None = Field(default=None, alias="送交日期")
    certificates: list[dict[str, Any]] = Field(
        default_factory=list, alias="证书", description="逐证材料，证号唯一标识一张证书"
    )

    model_config = {"populate_by_name": True}


class CorrectionRequest(BaseModel):
    material: dict[str, Any] = Field(default_factory=dict, alias="材料")
    issuer: str | None = Field(default=None, alias="签出人")
    note: str | None = Field(default=None, alias="说明")

    model_config = {"populate_by_name": True}


class ReturnRequest(BaseModel):
    reference: str = Field(min_length=1, alias="任务编号")
    worker: str = Field(min_length=1, alias="回执人")
    result: str = Field(min_length=1, alias="回执结果")

    model_config = {"populate_by_name": True}


def annual_service():
    service = service_for("annual")
    if service is None:
        raise HTTPException(404, "年检模块不可用")
    return service


def values(model: BaseModel) -> dict[str, Any]:
    return model.model_dump(by_alias=True, exclude_none=True)


def result(entry: dict[str, Any] | None, message: str) -> ActionResult:
    if entry is None:
        raise HTTPException(409, detail=message)
    return ActionResult(ok=True, message=message, entry=entry)


@router.post("/batches", response_model=ActionResult, status_code=201)
def receive_batch(payload: BatchRequest):
    """按批号收件：合格证先受理，缺件证登记为待补正并保留在批内。"""
    body = values(payload)
    body["证书"] = body.get("证书") or []
    batch, message = annual_service().create_batch(body)
    if batch is None:
        raise HTTPException(409, detail=message)
    return result(batch, message)


@router.get("/batches/{batch_no}")
def query_batch(batch_no: str):
    """机构沿原批号查询整批，逐证回证号、材料和责任人。"""
    return annual_service().batch(batch_no)


@router.get("/certificates/{entry_id}")
def query_certificate(entry_id: int):
    entry = annual_service().get_certificate(entry_id)
    if entry is None:
        raise HTTPException(404, f"年检证书 {entry_id} 不存在")
    return entry


@router.post("/certificates/{entry_id}/corrections", response_model=ActionResult)
def correct_certificate(entry_id: int, payload: CorrectionRequest):
    """逐证补正：更正材料只落到本证，同批其他证书不受影响。"""
    entry, message = annual_service().correct(entry_id, values(payload))
    return result(entry, message)


@router.post("/certificates/{entry_id}/check", response_model=ActionResult)
def send_to_supervise(entry_id: int):
    entry, message = annual_service().issue_check(entry_id)
    return result(entry, message)


@router.post("/certificates/{entry_id}/reconcile", response_model=ActionResult)
def reopen_certificate(entry_id: int):
    """重开这一证：以监察队列状态区分仅入队与已被核查员领走。"""
    entry, message = annual_service().reconcile(entry_id)
    return result(entry, message)


@router.post("/certificates/{entry_id}/complete", response_model=ActionResult)
def complete_certificate(entry_id: int):
    entry, message = annual_service().complete(entry_id)
    return result(entry, message)


@router.post("/certificates/{entry_id}/reject", response_model=ActionResult)
def reject_certificate(entry_id: int, reason: str = ""):
    entry, message = annual_service().reject(entry_id, reason)
    return result(entry, message)


@router.post("/check-returns", response_model=ActionResult)
def record_check_return(payload: ReturnRequest):
    """监察重送同一回单：按任务编号幂等落账，重复回送不改写已交回的结论。"""
    body = values(payload)
    changed = annual_service().record_check_return(
        body["任务编号"], body["回执人"], body["回执结果"]
    )
    if not changed:
        raise HTTPException(409, detail=f"未找到核查任务 {body['任务编号']} 对应的证书")
    return ActionResult(
        ok=True,
        message=f"核查任务{body['任务编号']}回执已落账，涉及证书{len(changed)}张",
    )
