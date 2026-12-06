"""分散釜投料与占用。"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from backend.auth_session import require_user
from backend.cut_stubs.dual_feed_race import DualFeedRaceError
from backend.cut_stubs.dual_grind_kettle_claim import KettleClaimError
from backend.cut_stubs.feed_solvent_same_pen import SamePenAlignError
from backend.cut_stubs.kettle_align_feed import KettleAlignError
from backend.cut_stubs.solvent_valve_grind_timer import SolventValveTimerError, assert_valve_before_grind_timer
from backend.pen_alignment import PenConflictError, register_feed as register_pen_feed
from backend.sqlite_boot import Database, fetch_all, fetch_one, get_database

router = APIRouter(tags=["kettles"])


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def kettle_dict(row: dict[str, Any] | None) -> dict[str, Any]:
    if not row:
        return {}
    return {
        "kettle_no": row["kettle_no"],
        "label": row["label"],
        "aligned": bool(row["aligned"]),
        "occupied_lot_id": row["occupied_lot_id"],
        "channel_a_open": bool(row["channel_a_open"]),
        "channel_b_open": bool(row["channel_b_open"]),
        "solvent_valve_ok": bool(row["solvent_valve_ok"]),
        "last_wash_hue": row["last_wash_hue"],
        "wash_complete": bool(row["wash_complete"]),
    }


@router.get("/api/kettles")
def list_kettles(
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    rows = fetch_all(db.conn, "SELECT * FROM kettle_units ORDER BY kettle_no")
    return {"kettles": [kettle_dict(r) for r in rows]}


@router.get("/api/kettles/{kettle_no}")
def get_kettle(
    kettle_no: int,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    row = fetch_one(db.conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,))
    if not row:
        raise HTTPException(status_code=404, detail="釜不存在")
    feeds = fetch_all(
        db.conn,
        "SELECT * FROM feed_registrations WHERE kettle_no=? ORDER BY id DESC LIMIT 10",
        (kettle_no,),
    )
    return {"kettle": kettle_dict(row), "recent_feeds": feeds}


class FeedBody(BaseModel):
    lot_id: int
    channel: str = Field(pattern="^[ABab]$")
    wet_weight_g: float = Field(gt=0)
    solvent_reduction_g: float = Field(ge=0)
    # 兼容旧客户端字段：它不再是对齐依据，真实对齐由差额与同事务写入判定。
    same_pen_aligned: bool = True
    # 甲路径=严格同笔事务（差额非零整笔拒绝）；乙路径=未对齐只进影子袋。
    mode: str = Field(default="jia", pattern="^(jia|yi)$")
    pen_key: str | None = Field(default=None, max_length=80)


@router.post("/api/kettles/{kettle_no}/feed")
def register_feed(
    kettle_no: int,
    body: FeedBody,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    kettle = fetch_one(db.conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,))
    if not kettle:
        raise HTTPException(status_code=404, detail="釜不存在")
    lot = fetch_one(db.conn, "SELECT * FROM ink_lots WHERE id=?", (body.lot_id,))
    if not lot:
        raise HTTPException(status_code=404, detail="批次不存在")
    try:
        result = register_pen_feed(
            db.conn,
            kettle_no=kettle_no,
            lot_id=body.lot_id,
            channel=body.channel,
            wet_weight_g=body.wet_weight_g,
            solvent_reduction_g=body.solvent_reduction_g,
            same_pen_flag=body.same_pen_aligned,
            mode=body.mode,
            actor=user["username"],
            pen_key=body.pen_key,
        )
    except PenConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (KettleAlignError, DualFeedRaceError, SamePenAlignError, KettleClaimError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    refreshed = fetch_one(db.conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,))
    return {
        "status": "recorded" if result.get("path") == "jia" else result.get("status", "recorded"),
        "mode": result.get("path", body.mode),
        "pen": result.get("pen"),
        "shadow": result.get("shadow"),
        "gap_delta_g": result.get("gap_delta_g"),
        "kettle": kettle_dict(refreshed),
    }

class AlignBody(BaseModel):
    aligned: bool


@router.post("/api/kettles/{kettle_no}/align")
def set_alignment(
    kettle_no: int,
    body: AlignBody,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    db.conn.execute(
        "UPDATE kettle_units SET aligned=? WHERE kettle_no=?",
        (1 if body.aligned else 0, kettle_no),
    )
    db.conn.commit()
    row = fetch_one(db.conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,))
    return {"kettle": kettle_dict(row)}


class ValveBody(BaseModel):
    ok: bool


@router.post("/api/kettles/{kettle_no}/valve")
def set_valve(
    kettle_no: int,
    body: ValveBody,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    db.conn.execute(
        "UPDATE kettle_units SET solvent_valve_ok=? WHERE kettle_no=?",
        (1 if body.ok else 0, kettle_no),
    )
    db.conn.commit()
    return {"kettle": kettle_dict(fetch_one(db.conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,)))}


@router.post("/api/kettles/{kettle_no}/grind-timer")
def start_grind_timer(
    kettle_no: int,
    lot_id: int,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    kettle = fetch_one(db.conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,))
    lot = fetch_one(db.conn, "SELECT * FROM ink_lots WHERE id=?", (lot_id,))
    if not kettle or not lot:
        raise HTTPException(status_code=404, detail="釜或批次不存在")
    try:
        assert_valve_before_grind_timer(kettle)
    except SolventValveTimerError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.conn.execute(
        "UPDATE ink_lots SET grind_timer_started=1, updated_at=? WHERE id=?",
        (_now(), lot_id),
    )
    db.conn.commit()
    return {"lot_id": lot_id, "grind_timer_started": True}


@router.post("/api/kettles/{kettle_no}/release-channel")
def release_channel(
    kettle_no: int,
    channel: str,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    ch = channel.upper()
    field = "channel_a_open" if ch == "A" else "channel_b_open"
    db.conn.execute(f"UPDATE kettle_units SET {field}=1 WHERE kettle_no=?", (kettle_no,))
    db.conn.commit()
    return {"kettle": kettle_dict(fetch_one(db.conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,)))}