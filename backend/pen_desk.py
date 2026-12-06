"""inkgrind-14 同笔对齐路由：影子对账袋、原子升正与统一对齐读模型。

- ``POST /api/pen/shadow``              乙路径入口：未对齐只进影子袋，已对齐直接升正
- ``GET  /api/pen/shadow``              影子对账袋列表（分散釜页）
- ``POST /api/pen/shadow/{key}/promote`` 补齐/纠正后原子升正（争用 duel 目标）
- ``GET  /api/pen/key/{key}``           按笔号读正式笔 + 影子行
- ``GET  /api/pen/lot/{lot_id}/alignment`` 批次同笔对齐状态（看板/实验室/队列共用）
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from backend.auth_session import require_user
from backend.cut_stubs.dual_feed_race import DualFeedRaceError
from backend.cut_stubs.dual_grind_kettle_claim import KettleClaimError
from backend.cut_stubs.feed_solvent_same_pen import SamePenAlignError
from backend.cut_stubs.kettle_align_feed import KettleAlignError
from backend.pen_alignment import (
    PenConflictError,
    PenNotFoundError,
    get_pen_detail,
    get_shadow,
    intake_shadow,
    list_shadow_bag,
    lot_pen_alignment,
    promote_shadow,
)
from backend.sqlite_boot import Database, get_database

router = APIRouter(prefix="/api/pen", tags=["pen-alignment"])

_DOMAIN_ERRORS = (
    SamePenAlignError,
    KettleAlignError,
    DualFeedRaceError,
    KettleClaimError,
    PenConflictError,
    PenNotFoundError,
)


class ShadowIntakeBody(BaseModel):
    pen_key: str | None = Field(default=None, max_length=80)
    kettle_no: int
    lot_id: int
    channel: str = Field(pattern="^[ABab]$")
    wet_weight_g: float | None = Field(default=None, gt=0)
    solvent_reduction_g: float | None = Field(default=None, ge=0)
    note: str = Field(default="", max_length=200)


class PromoteBody(BaseModel):
    wet_weight_g: float | None = Field(default=None, gt=0)
    solvent_reduction_g: float | None = Field(default=None, ge=0)


@router.post("/shadow")
def create_shadow(
    body: ShadowIntakeBody,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    try:
        return intake_shadow(
            db.conn,
            kettle_no=body.kettle_no,
            lot_id=body.lot_id,
            channel=body.channel,
            wet_weight_g=body.wet_weight_g,
            solvent_reduction_g=body.solvent_reduction_g,
            actor=user["username"],
            pen_key=body.pen_key,
            note=body.note,
        )
    except _DOMAIN_ERRORS as exc:
        status = 409 if isinstance(exc, PenConflictError) else 422
        raise HTTPException(status_code=status, detail=str(exc)) from exc


@router.get("/shadow")
def shadow_list(
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    return {"shadow": list_shadow_bag(db.conn)}


@router.post("/shadow/{pen_key}/promote")
def promote(
    pen_key: str,
    body: PromoteBody,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    try:
        return promote_shadow(
            db.conn,
            pen_key,
            wet_weight_g=body.wet_weight_g,
            solvent_reduction_g=body.solvent_reduction_g,
            actor=user["username"],
        )
    except PenNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PenConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except _DOMAIN_ERRORS as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/key/{pen_key}")
def pen_by_key(
    pen_key: str,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    return {
        "pen": get_pen_detail(db.conn, pen_key),
        "shadow": get_shadow(db.conn, pen_key),
        "alignment": lot_pen_alignment(db.conn, _lot_for_key(db, pen_key)),
    }


def _lot_for_key(db: Database, pen_key: str) -> int:
    row = get_shadow(db.conn, pen_key)
    if row:
        return row["lot_id"]
    pen = get_pen_detail(db.conn, pen_key)
    return pen["lot_id"] if pen else 0


@router.get("/lot/{lot_id}/alignment")
def lot_alignment(
    lot_id: int,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    return lot_pen_alignment(db.conn, lot_id)
