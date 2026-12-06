"""inkgrind-14 核心：投料湿重与溶剂减重「同笔对齐」领域服务。

两条路径共用同一套差额口径（见
:mod:`backend.cut_stubs.feed_solvent_same_pen`），正确性标准不得混用：

- 甲路径 ``jia``（严格事务派）：湿重增加与溶剂减重扣减在**同一个数据库
  事务**里落正式笔头 ``pen_records`` + 两条正式分录 ``pen_ledger_entries``
  + 正式投料行 ``feed_registrations``；差额不为零则整笔拒绝（422），
  正式两边分录一条都不增。
- 乙路径 ``yi``（影子对账袋派）：未对齐的一对只写入 ``shadow_pen_bag``
  影子对账袋，正式三账不增；在袋内补齐/纠正至差额为 0 后，由
  :func:`promote_shadow` 在**一个事务**内原子升正（一次过账）。

争用安全：所有「读-校验-写-提交」的笔操作都在进程级
:data:`PEN_WRITE_LOCK` 内串行，并以 ``pen_key`` UNIQUE 与
``UNIQUE(pen_id, leg)`` 作为数据库层硬约束；跨进程/重复提交时
``IntegrityError`` 回滚并转成 :class:`PenConflictError`（409）。

看板、调度队列、色样实验室都通过 :func:`lot_pen_alignment` 这一个读模型
判断同一笔的真实对齐状态，不接受客户端布尔位自证。
"""

from __future__ import annotations

import secrets
import threading
from datetime import datetime, timezone
from typing import Any

from backend.cut_stubs.dual_feed_race import DualFeedRaceError, assert_single_channel_feed
from backend.cut_stubs.dual_grind_kettle_claim import (
    KettleClaimError,
    assert_kettle_not_double_claimed,
)
from backend.cut_stubs.feed_solvent_same_pen import (
    PEN_DELTA_TOLERANCE_G,
    SamePenAlignError,
    is_pen_aligned,
    pen_reconcile_delta,
    assert_wet_and_solvent_same_pen,
)
from backend.cut_stubs.kettle_align_feed import KettleAlignError, assert_kettle_aligned_for_feed
from backend.sqlite_boot import fetch_all, fetch_one

# 笔操作临界区锁：同一进程内把并发的同笔改写串行化（uvicorn 单 worker /
# TestClient 线程池场景的第一道闸；UNIQUE 约束是跨进程兜底）。
PEN_WRITE_LOCK = threading.RLock()


class PenConflictError(RuntimeError):
    """同一 pen_key 已落正式笔或并发写入冲突。"""


class PenNotFoundError(RuntimeError):
    """影子袋中找不到指定笔。"""


class PenAlignmentGateError(RuntimeError):
    """批次存在未对齐笔，下游（流转/色样比对/调度）必须拦截。"""


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def derive_pen_key(kettle_no: int, lot_id: int, channel: str) -> str:
    return f"PEN-K{kettle_no}-L{lot_id}-{channel.upper()}-{secrets.token_hex(4)}"


def get_pen_detail(conn: Any, pen_key: str) -> dict[str, Any] | None:
    pen = fetch_one(conn, "SELECT * FROM pen_records WHERE pen_key=?", (pen_key,))
    if not pen:
        return None
    legs = fetch_all(
        conn,
        "SELECT id,pen_id,pen_key,leg,amount_g,source,actor,created_at "
        "FROM pen_ledger_entries WHERE pen_id=? ORDER BY leg",
        (pen["id"],),
    )
    pen["legs"] = legs
    return pen


def get_shadow(conn: Any, pen_key: str) -> dict[str, Any] | None:
    return fetch_one(conn, "SELECT * FROM shadow_pen_bag WHERE pen_key=?", (pen_key,))


def list_shadow_bag(conn: Any, only_open: bool = False) -> list[dict[str, Any]]:
    sql = "SELECT * FROM shadow_pen_bag"
    if only_open:
        sql += " WHERE status='shadow'"
    sql += " ORDER BY id DESC"
    return fetch_all(conn, sql)


def feed_row_is_aligned(feed: dict[str, Any]) -> bool:
    """旧 ``feed_registrations`` 行的真实对齐判定（不看自报布尔位）。"""
    if feed.get("pen_id"):
        return bool(feed.get("same_pen_aligned"))
    return is_pen_aligned(feed["wet_weight_g"], feed["solvent_reduction_g"])


def lot_pen_alignment(conn: Any, lot_id: int) -> dict[str, Any]:
    """同一批次「当前这笔」的统一对齐读模型。

    优先级：未升正的影子袋笔 > 最新正式笔 > 旧形态 feed_registrations 行。
    看板抽屉、调度队列过滤、色样实验室卡口全部读这里，保证五页同一口径。
    """
    shadow = fetch_one(
        conn,
        "SELECT * FROM shadow_pen_bag WHERE lot_id=? AND status='shadow' "
        "ORDER BY id DESC LIMIT 1",
        (lot_id,),
    )
    if shadow:
        delta = pen_reconcile_delta(
            shadow["wet_weight_g"] or 0.0, shadow["solvent_reduction_g"] or 0.0
        )
        return {
            "status": "gap",
            "path": "yi-shadow",
            "pen_key": shadow["pen_key"],
            "shadow_id": shadow["id"],
            "gap_delta_g": delta,
            "wet_row": {
                "kind": "shadow_pen_bag",
                "id": shadow["id"],
                "amount_g": shadow["wet_weight_g"],
            },
            "solvent_row": {
                "kind": "shadow_pen_bag",
                "id": shadow["id"],
                "amount_g": shadow["solvent_reduction_g"],
            },
            "reason": f"笔 {shadow['pen_key']} 停在影子对账袋，差额 {delta:g}g 未清零",
        }

    pen = fetch_one(
        conn,
        "SELECT * FROM pen_records WHERE lot_id=? AND status='formal' "
        "ORDER BY id DESC LIMIT 1",
        (lot_id,),
    )
    if pen:
        legs = fetch_all(
            conn,
            "SELECT * FROM pen_ledger_entries WHERE pen_id=? ORDER BY leg",
            (pen["id"],),
        )
        wet = next((row for row in legs if row["leg"] == "wet"), None)
        solvent = next((row for row in legs if row["leg"] == "solvent"), None)
        return {
            "status": "aligned",
            "path": pen.get("mode") or "jia",
            "pen_key": pen["pen_key"],
            "pen_id": pen["id"],
            "gap_delta_g": pen["reconcile_delta_g"],
            "wet_row": (
                {"kind": "pen_ledger", "id": wet["id"], "amount_g": wet["amount_g"]}
                if wet
                else None
            ),
            "solvent_row": (
                {"kind": "pen_ledger", "id": solvent["id"], "amount_g": solvent["amount_g"]}
                if solvent
                else None
            ),
            "reason": "湿重行与溶剂行同笔同事务落正，差额为 0",
        }

    feed = fetch_one(
        conn,
        "SELECT * FROM feed_registrations WHERE lot_id=? ORDER BY id DESC LIMIT 1",
        (lot_id,),
    )
    if feed:
        delta = pen_reconcile_delta(feed["wet_weight_g"], feed["solvent_reduction_g"])
        aligned = abs(delta) <= PEN_DELTA_TOLERANCE_G
        return {
            "status": "aligned" if aligned else "gap",
            "path": "legacy-feed",
            "pen_key": feed.get("pen_key") or f"LEGACY-FEED-{feed['id']}",
            "feed_id": feed["id"],
            "gap_delta_g": delta,
            "wet_row": {
                "kind": "feed_registration",
                "id": feed["id"],
                "amount_g": feed["wet_weight_g"],
            },
            "solvent_row": {
                "kind": "feed_registration",
                "id": feed["id"],
                "amount_g": feed["solvent_reduction_g"],
            },
            "reason": (
                "旧投料行两边金额对齐"
                if aligned
                else f"历史投料行湿重/溶剂差额 {delta:g}g，溶剂减重缺失或不符"
            ),
        }

    return {
        "status": "none",
        "path": None,
        "pen_key": None,
        "gap_delta_g": 0.0,
        "wet_row": None,
        "solvent_row": None,
        "reason": "该批次尚无投料笔",
    }


def assert_lot_pen_clear(conn: Any, lot: dict[str, Any]) -> None:
    """下游卡口：批次存在未对齐笔时禁止流转/色样比对/入队。"""
    alignment = lot_pen_alignment(conn, lot["id"])
    if alignment["status"] == "gap":
        raise PenAlignmentGateError(
            f"批次 {lot.get('lot_code') or lot['id']} 的投料湿重与溶剂减重未同笔对齐"
            f"（{alignment['reason']}），须先在分散釜影子对账袋对齐升正"
        )


def _write_formal_pen(
    conn: Any,
    *,
    pen_key: str,
    kettle_no: int,
    lot_id: int,
    channel: str,
    wet_weight_g: float,
    solvent_reduction_g: float,
    mode: str,
    actor: str,
    shadow_id: int | None = None,
) -> dict[str, Any]:
    """在单个事务内把一对对齐的湿/溶剂写成正式两边分录。

    调用方必须已持有 :data:`PEN_WRITE_LOCK`（本函数用 RLock 可重入）。
    任何异常都回滚，保证「要么同笔落成，要么都不增」。
    """
    delta = pen_reconcile_delta(wet_weight_g, solvent_reduction_g)
    if abs(delta) > PEN_DELTA_TOLERANCE_G:
        raise SamePenAlignError(
            f"同笔对齐差额为 {delta:g}g，禁止正式过账（湿重 {wet_weight_g:g}g / "
            f"溶剂减重 {solvent_reduction_g:g}g）"
        )
    now = _now()
    ch = channel.upper()
    with PEN_WRITE_LOCK:
        try:
            if fetch_one(conn, "SELECT id FROM pen_records WHERE pen_key=?", (pen_key,)):
                raise PenConflictError(f"笔号 {pen_key} 已存在正式记录，禁止重复过账")
            pen_cur = conn.execute(
                """
                INSERT INTO pen_records(
                    pen_key,kettle_no,lot_id,channel,mode,wet_weight_g,
                    solvent_reduction_g,reconcile_delta_g,status,actor,
                    created_at,updated_at,promoted_at
                ) VALUES(?,?,?,?,?,?,?,?,'formal',?,?,?,?)
                """,
                (
                    pen_key,
                    kettle_no,
                    lot_id,
                    ch,
                    mode,
                    wet_weight_g,
                    solvent_reduction_g,
                    delta,
                    actor or "system",
                    now,
                    now,
                    now,
                ),
            )
            pen_id = pen_cur.lastrowid
            feed_cur = conn.execute(
                """
                INSERT INTO feed_registrations(
                    kettle_no,lot_id,channel,wet_weight_g,solvent_reduction_g,
                    recorded_at,same_pen_aligned,pen_id,pen_key
                ) VALUES(?,?,?,?,?,?,1,?,?)
                """,
                (kettle_no, lot_id, ch, wet_weight_g, solvent_reduction_g, now, pen_id, pen_key),
            )
            feed_id = feed_cur.lastrowid
            conn.execute(
                "UPDATE pen_records SET feed_registration_id=? WHERE id=?",
                (feed_id, pen_id),
            )
            conn.execute(
                """
                INSERT INTO pen_ledger_entries(
                    pen_id,pen_key,leg,amount_g,source,actor,created_at
                ) VALUES(?,?, 'wet',?,'formal',?,?)
                """,
                (pen_id, pen_key, wet_weight_g, actor or "system", now),
            )
            conn.execute(
                """
                INSERT INTO pen_ledger_entries(
                    pen_id,pen_key,leg,amount_g,source,actor,created_at
                ) VALUES(?,?, 'solvent',?,'formal',?,?)
                """,
                (pen_id, pen_key, solvent_reduction_g, actor or "system", now),
            )
            ch_field = "channel_a_open" if ch == "A" else "channel_b_open"
            conn.execute(
                f"UPDATE kettle_units SET {ch_field}=0, occupied_lot_id=? WHERE kettle_no=?",
                (lot_id, kettle_no),
            )
            conn.execute(
                "UPDATE ink_lots SET kettle_no=?, updated_at=? WHERE id=?",
                (kettle_no, now, lot_id),
            )
            conn.execute(
                """
                INSERT INTO board_audit(lot_id,from_column,to_column,actor,detail,created_at)
                VALUES(?,?,?,?,?,?)
                """,
                (
                    lot_id,
                    None,
                    None,
                    actor or "system",
                    f"同笔对齐过账 {pen_key}（{mode}）：湿重 {wet_weight_g:g}g 与溶剂减重 "
                    f"{solvent_reduction_g:g}g 同事务落正，差额 {delta:g}g",
                    now,
                ),
            )
            if shadow_id is not None:
                conn.execute(
                    "UPDATE shadow_pen_bag SET status='promoted', promoted_at=?, updated_at=? "
                    "WHERE id=?",
                    (now, now, shadow_id),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    detail = get_pen_detail(conn, pen_key)
    assert detail is not None
    return detail


def _upsert_shadow(
    conn: Any,
    *,
    pen_key: str,
    kettle_no: int,
    lot_id: int,
    channel: str,
    wet_weight_g: float | None,
    solvent_reduction_g: float | None,
    actor: str,
    note: str = "",
) -> dict[str, Any]:
    now = _now()
    wet = wet_weight_g if wet_weight_g is not None else 0.0
    solvent = solvent_reduction_g if solvent_reduction_g is not None else 0.0
    delta = pen_reconcile_delta(wet, solvent)
    with PEN_WRITE_LOCK:
        try:
            existing = get_shadow(conn, pen_key)
            if existing and existing["status"] == "promoted":
                # 已升正的笔不得被影子写入复活；返回正式笔。
                conn.commit()
                return {"status": "promoted", "shadow": existing, "pen": get_pen_detail(conn, pen_key)}
            if existing:
                conn.execute(
                    """
                    UPDATE shadow_pen_bag SET kettle_no=?,lot_id=?,channel=?,
                        wet_weight_g=?,solvent_reduction_g=?,wet_present=?,solvent_present=?,
                        gap_delta_g=?,actor=?,note=?,updated_at=?
                    WHERE pen_key=?
                    """,
                    (
                        kettle_no,
                        lot_id,
                        channel.upper(),
                        wet_weight_g,
                        solvent_reduction_g,
                        1 if wet and wet > 0 else 0,
                        1 if solvent and solvent > 0 else 0,
                        delta,
                        actor or "",
                        note,
                        now,
                        pen_key,
                    ),
                )
                shadow_id = existing["id"]
            else:
                cur = conn.execute(
                    """
                    INSERT INTO shadow_pen_bag(
                        shadow_key,pen_key,kettle_no,lot_id,channel,wet_weight_g,
                        solvent_reduction_g,wet_present,solvent_present,gap_delta_g,
                        status,actor,note,created_at,updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,'shadow',?,?,?,?)
                    """,
                    (
                        pen_key,
                        pen_key,
                        kettle_no,
                        lot_id,
                        channel.upper(),
                        wet_weight_g,
                        solvent_reduction_g,
                        1 if wet and wet > 0 else 0,
                        1 if solvent and solvent > 0 else 0,
                        delta,
                        actor or "",
                        note,
                        now,
                        now,
                    ),
                )
                shadow_id = cur.lastrowid
            conn.execute(
                """
                INSERT INTO board_audit(lot_id,from_column,to_column,actor,detail,created_at)
                VALUES(?,?,?,?,?,?)
                """,
                (
                    lot_id,
                    None,
                    None,
                    actor or "system",
                    f"未对齐同笔 {pen_key} 进入影子对账袋：湿重 {wet:g}g / 溶剂减重 "
                    f"{solvent:g}g，差额 {delta:g}g，正式分录不增",
                    now,
                ),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    shadow = fetch_one(conn, "SELECT * FROM shadow_pen_bag WHERE id=?", (shadow_id,))
    return {"status": "shadow", "shadow": shadow, "gap_delta_g": delta}


def intake_shadow(
    conn: Any,
    *,
    kettle_no: int,
    lot_id: int,
    channel: str,
    wet_weight_g: float | None,
    solvent_reduction_g: float | None,
    actor: str,
    pen_key: str | None = None,
    note: str = "",
) -> dict[str, Any]:
    """乙路径入口：未对齐只进影子袋；若提交时已对齐则直接原子升正。"""
    kettle = fetch_one(conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,))
    if not kettle:
        raise KettleAlignError(f"釜 {kettle_no} 不存在")
    assert_kettle_aligned_for_feed(kettle)
    key = pen_key or derive_pen_key(kettle_no, lot_id, channel)
    wet = wet_weight_g if wet_weight_g is not None else 0.0
    solvent = solvent_reduction_g if solvent_reduction_g is not None else 0.0
    if is_pen_aligned(wet, solvent):
        # 已对齐的乙路径提交：与甲路径同一套正式落正事务；锁内重读釜状态。
        with PEN_WRITE_LOCK:
            fresh_kettle = fetch_one(
                conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,)
            )
            if fresh_kettle:
                assert_single_channel_feed(fresh_kettle, channel)
                lot = fetch_one(conn, "SELECT * FROM ink_lots WHERE id=?", (lot_id,))
                if lot:
                    assert_kettle_not_double_claimed(fresh_kettle, lot_id)
        pen = _write_formal_pen(
            conn,
            pen_key=key,
            kettle_no=kettle_no,
            lot_id=lot_id,
            channel=channel,
            wet_weight_g=wet,
            solvent_reduction_g=solvent,
            mode="yi",
            actor=actor,
        )
        return {"status": "promoted", "path": "yi", "newly_promoted": True,
                "pen": pen, "shadow": None, "gap_delta_g": 0.0}
    return _upsert_shadow(
        conn,
        pen_key=key,
        kettle_no=kettle_no,
        lot_id=lot_id,
        channel=channel,
        wet_weight_g=wet_weight_g,
        solvent_reduction_g=solvent_reduction_g,
        actor=actor,
        note=note,
    )


def promote_shadow(
    conn: Any,
    pen_key: str,
    *,
    wet_weight_g: float | None = None,
    solvent_reduction_g: float | None = None,
    actor: str = "",
) -> dict[str, Any]:
    """把影子袋中的一笔补齐/纠正到差额为 0 后原子升正（争用同一把锁）。"""
    with PEN_WRITE_LOCK:
        shadow = get_shadow(conn, pen_key)
        if not shadow:
            raise PenNotFoundError(f"影子对账袋中没有笔 {pen_key}")
        if shadow["status"] == "promoted":
            pen = get_pen_detail(conn, pen_key)
            return {
                "status": "promoted",
                "newly_promoted": False,
                "already_promoted": True,
                "pen": pen,
                "shadow": shadow,
                "gap_delta_g": 0.0,
            }
        wet = wet_weight_g if wet_weight_g is not None else shadow["wet_weight_g"]
        solvent = (
            solvent_reduction_g
            if solvent_reduction_g is not None
            else shadow["solvent_reduction_g"]
        )
        if wet is None or solvent is None:
            raise SamePenAlignError("升正前必须同时具备湿重与溶剂减重两边数值")
        if wet <= 0:
            raise SamePenAlignError("投料湿重须大于零")
        if solvent < 0:
            raise SamePenAlignError("溶剂减重不可为负")
        delta = pen_reconcile_delta(wet, solvent)
        now = _now()
        if abs(delta) > PEN_DELTA_TOLERANCE_G:
            # 仍未对齐：把最新尝试值记回影子袋，正式账依旧不增，然后明确拒绝。
            try:
                conn.execute(
                    """
                    UPDATE shadow_pen_bag SET wet_weight_g=?, solvent_reduction_g=?,
                        wet_present=1, solvent_present=CASE WHEN ? > 0 THEN 1 ELSE 0 END,
                        gap_delta_g=?, updated_at=? WHERE id=?
                    """,
                    (wet, solvent, solvent, delta, now, shadow["id"]),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            raise SamePenAlignError(
                f"影子笔 {pen_key} 升正被拒：同笔差额仍为 {delta:g}g"
                f"（湿重 {wet:g}g / 溶剂减重 {solvent:g}g），两边正式分录不增"
            )
        pen = _write_formal_pen(
            conn,
            pen_key=pen_key,
            kettle_no=shadow["kettle_no"],
            lot_id=shadow["lot_id"],
            channel=shadow["channel"],
            wet_weight_g=wet,
            solvent_reduction_g=solvent,
            mode="yi",
            actor=actor or shadow.get("actor") or "system",
            shadow_id=shadow["id"],
        )
    refreshed_shadow = get_shadow(conn, pen_key)
    return {
        "status": "promoted",
        "newly_promoted": True,
        "already_promoted": False,
        "pen": pen,
        "shadow": refreshed_shadow,
        "gap_delta_g": 0.0,
    }


def register_feed(
    conn: Any,
    *,
    kettle_no: int,
    lot_id: int,
    channel: str,
    wet_weight_g: float,
    solvent_reduction_g: float,
    same_pen_flag: bool = True,
    mode: str = "jia",
    actor: str = "",
    pen_key: str | None = None,
) -> dict[str, Any]:
    """分散釜 ``/feed`` 的统一入口：甲严格事务 / 乙影子对账。

    存在性由路由层先判 404；这里在写锁内重读釜状态，保证并发竞争时
    通道占用与双釜占用判定基于最新数据。
    """
    ch = channel.upper()
    key = pen_key or derive_pen_key(kettle_no, lot_id, ch)
    if mode == "yi":
        return intake_shadow(
            conn,
            kettle_no=kettle_no,
            lot_id=lot_id,
            channel=ch,
            wet_weight_g=wet_weight_g,
            solvent_reduction_g=solvent_reduction_g,
            actor=actor,
            pen_key=key,
            note="分散釜投料登记（乙路径）",
        )

    # 甲路径：所有闸口 + 数值对齐在临界区内完成，任一失败零写入。
    with PEN_WRITE_LOCK:
        kettle = fetch_one(conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,))
        if not kettle:
            raise KettleAlignError(f"釜 {kettle_no} 不存在")
        lot = fetch_one(conn, "SELECT * FROM ink_lots WHERE id=?", (lot_id,))
        if not lot:
            raise KettleAlignError(f"批次 {lot_id} 不存在")
        assert_kettle_aligned_for_feed(kettle)
        assert_single_channel_feed(kettle, ch)
        assert_kettle_not_double_claimed(kettle, lot_id)
        # 真实同笔校验（不再信任客户端布尔位；差额非零即抛）。
        assert_wet_and_solvent_same_pen(
            wet_weight_g, solvent_reduction_g, same_pen_flag
        )
        try:
            pen = _write_formal_pen(
                conn,
                pen_key=key,
                kettle_no=kettle_no,
                lot_id=lot_id,
                channel=ch,
                wet_weight_g=wet_weight_g,
                solvent_reduction_g=solvent_reduction_g,
                mode="jia",
                actor=actor,
            )
        except Exception as exc:  # 唯一约束等冲突统一翻译
            if isinstance(exc, PenConflictError):
                raise
            if type(exc).__name__ == "IntegrityError":
                raise PenConflictError(f"同笔写入冲突：{exc}") from exc
            raise
    return {"status": "recorded", "path": "jia", "newly_promoted": True, "pen": pen}
