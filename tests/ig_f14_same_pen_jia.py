"""inkgrind-14 · 甲路径（Jia）：投料湿重与溶剂减重须同笔对齐。

甲路径口径（严格事务派）：
1. 湿重增加与溶剂减重扣减必须收进同一个数据库事务，同笔（pen_key）落正；
2. 同一笔两边金额的对齐差额 ``wet_weight_g - solvent_reduction_g`` 必须为 0；
3. 差额不为零——溶剂缺失（记 0）或少一克——时，正式两边分录一律不增，
   分散釜服务必须返回 422，且 ``feed_registrations`` / ``pen_records`` /
   ``pen_ledger_entries`` 中都不得出现这笔的正式记录；
4. 客户端自报的 ``same_pen_aligned=true`` 只是一个布尔位，不能替代真实的
   数值对齐与事务原子性校验。

事故锚点：一号釜「分散釜甲」(kettle_no=1) 上的「琥珀金」批次
IG-2401-A (lot_id=1)。旧实现把湿重 100g 正式写进 feed_registrations，
溶剂减重行不动（solvent_reduction_g=0，却 same_pen_aligned=1）。

本文件在修复前运行必须先红（旧端点对缺口返回 200 并只增正式湿重行）。
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from backend.sqlite_boot import fetch_all, fetch_one

LOT_AMBER = 1  # fixtures/seed_board.json: IG-2401-A 琥珀金, kettle_no=1
KETTLE_JIA = 1


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _count(conn, table: str, where: str = "", params: tuple = ()) -> int | None:
    try:
        row = fetch_one(conn, f"SELECT COUNT(*) AS c FROM {table} {where}", params)
        return int(row["c"]) if row else 0
    except Exception:
        # 新表尚未建立（修复前的红阶段）时返回 None，交由断言判定。
        return None


def _conn():
    import backend.sqlite_boot as boot

    assert boot._shared_db is not None
    return boot._shared_db.conn


def _jia_feed(client, headers, *, key: str, wet: float, solvent: float,
              channel: str = "A", lot_id: int = LOT_AMBER):
    return client.post(
        f"/api/kettles/{KETTLE_JIA}/feed",
        headers=headers,
        json={
            "lot_id": lot_id,
            "channel": channel,
            "wet_weight_g": wet,
            "solvent_reduction_g": solvent,
            # 旧客户端就自带这个标志；修复后它不得再作为对齐依据。
            "same_pen_aligned": True,
            "mode": "jia",
            "pen_key": key,
        },
    )


def test_jia_gap_wet_recorded_solvent_missing_must_block_both_legs(client, auth_headers):
    """复现事故：湿重 100g 已记、溶剂减重缺失（0g，差额 100g）。

    甲断言：分散釜服务不得只增加正式湿重、溶剂行不动；必须 422 且
    正式两边分录都不增。
    """
    conn = _conn()
    before_feeds = _count(conn, "feed_registrations")
    before_pens = _count(conn, "pen_records")
    before_legs = _count(conn, "pen_ledger_entries")

    r = _jia_feed(client, auth_headers, key="PEN-F14-JIA-GAP-MISSING",
                  wet=100.0, solvent=0.0)

    assert r.status_code == 422, (
        f"甲路径缺口笔必须拒绝过账，实际 {r.status_code}: {r.text}"
    )
    detail = r.json().get("detail", "")
    assert "差额" in detail or "对齐" in detail, f"拒绝原因必须点明同笔差额，实际：{detail}"

    # 正式账：一笔都不许增（湿重行、溶剂行都停在账外）。
    assert _count(conn, "feed_registrations") == before_feeds
    assert _count(conn, "pen_records") == before_pens
    assert _count(conn, "pen_ledger_entries") == before_legs
    assert _count(conn, "pen_ledger_entries", "WHERE pen_key=?",
                  ("PEN-F14-JIA-GAP-MISSING",)) == 0

    # 釜状态不得被失败的登记占用：A 路仍开放、未挂批次。
    kettle = fetch_one(conn, "SELECT * FROM kettle_units WHERE kettle_no=1", ())
    assert kettle["channel_a_open"] == 1
    assert kettle["occupied_lot_id"] is None


def test_jia_one_gram_solvent_short_also_blocks(client, auth_headers):
    """溶剂只少一克（湿 100 / 溶剂 99，差额 1g）同样不得单独过账。"""
    conn = _conn()
    r = _jia_feed(client, auth_headers, key="PEN-F14-JIA-ONE-GRAM",
                  wet=100.0, solvent=99.0)
    assert r.status_code == 422, f"少一克也必须整笔拒绝，实际 {r.status_code}: {r.text}"
    assert _count(conn, "pen_records", "WHERE pen_key=?",
                  ("PEN-F14-JIA-ONE-GRAM",)) == 0
    assert _count(conn, "pen_ledger_entries", "WHERE pen_key=?",
                  ("PEN-F14-JIA-ONE-GRAM",)) == 0
    assert _count(conn, "feed_registrations", "WHERE pen_key=?",
                  ("PEN-F14-JIA-ONE-GRAM",)) == 0


def test_jia_balanced_pair_posts_wet_and_solvent_in_one_transaction(client, auth_headers):
    """差额为 0 的同笔对：一次事务落正式笔头 + 湿/溶剂两条分录 + 投料行。"""
    conn = _conn()
    key = "PEN-F14-JIA-ALIGNED-01"
    r = _jia_feed(client, auth_headers, key=key, wet=100.0, solvent=100.0)
    assert r.status_code == 200, f"对齐笔应过账，实际 {r.status_code}: {r.text}"
    body = r.json()
    pen = body["pen"]
    assert pen["status"] == "formal"
    assert pen["reconcile_delta_g"] == 0.0
    legs = {leg["leg"]: leg for leg in pen["legs"]}
    assert set(legs) == {"wet", "solvent"}
    assert legs["wet"]["amount_g"] == 100.0
    assert legs["solvent"]["amount_g"] == 100.0

    # 数据库侧：笔头唯一、分录恰两条且 (pen_id, leg) 唯一。
    pens = fetch_all(conn, "SELECT * FROM pen_records WHERE pen_key=?", (key,))
    assert len(pens) == 1 and pens[0]["status"] == "formal"
    ledger = fetch_all(conn,
                        "SELECT * FROM pen_ledger_entries WHERE pen_id=? ORDER BY leg",
                        (pens[0]["id"],))
    assert len(ledger) == 2
    assert {row["leg"] for row in ledger} == {"wet", "solvent"}

    feeds = fetch_all(conn, "SELECT * FROM feed_registrations WHERE pen_key=?", (key,))
    assert len(feeds) == 1
    assert feeds[0]["same_pen_aligned"] == 1
    assert feeds[0]["pen_id"] == pens[0]["id"]

    # 同事务的釜占用与批次挂釜副作用一并生效。
    kettle = fetch_one(conn, "SELECT * FROM kettle_units WHERE kettle_no=1", ())
    assert kettle["channel_a_open"] == 0
    assert kettle["occupied_lot_id"] == LOT_AMBER

    # 审计必须记下操作人（登录会话归属）。
    audit = fetch_all(
        conn,
        "SELECT * FROM board_audit WHERE lot_id=? AND detail LIKE ? ORDER BY id DESC",
        (LOT_AMBER, f"%{key}%"),
    )
    assert audit and audit[0]["actor"] == "mixer01"


def test_jia_legacy_wet_only_amber_gold_is_detected_as_gap_and_blocks_chain(client, auth_headers):
    """复现历史事故行（旧实现写的湿重-only 正式行），新读模型必须判为未对齐，
    并在流转与队列两个下游卡口拦住这笔琥珀金。"""
    conn = _conn()
    # 直接插入旧形态记录：只有湿重 100g、溶剂 0，却自报同笔对齐。
    conn.execute(
        """
        INSERT INTO feed_registrations(
            kettle_no, lot_id, channel, wet_weight_g, solvent_reduction_g,
            recorded_at, same_pen_aligned
        ) VALUES(1, ?, 'A', 100.0, 0.0, ?, 1)
        """,
        (LOT_AMBER, _now()),
    )
    conn.commit()

    align = client.get(f"/api/pen/lot/{LOT_AMBER}/alignment", headers=auth_headers)
    assert align.status_code == 200, align.text
    pa = align.json()
    assert pa["status"] == "gap"
    assert abs(pa["gap_delta_g"] - 100.0) < 1e-9
    assert pa["wet_row"] and pa["wet_row"]["amount_g"] == 100.0
    assert pa["solvent_row"] and pa["solvent_row"]["amount_g"] == 0.0

    # 主链路卡口：未对齐批次不得向前流转。
    adv = client.post(f"/api/lots/{LOT_AMBER}/advance", headers=auth_headers, json={})
    assert adv.status_code == 422, adv.text

    # 即使有人绕过看板把批次直接拨到「可调度」，调度队列服务也不得收下。
    conn.execute("UPDATE ink_lots SET board_column='可调度' WHERE id=?", (LOT_AMBER,))
    conn.execute("UPDATE dispatch_slots SET schedulable=1 WHERE lot_id=?", (LOT_AMBER,))
    conn.commit()
    queue = client.get("/api/dispatch/queue", headers=auth_headers)
    assert queue.status_code == 200
    queued_ids = {item["lot_id"] for item in queue.json()["queue"]}
    assert LOT_AMBER not in queued_ids, "未对齐的琥珀金批次不得进入调度队列"


@pytest.mark.parametrize("wet,solvent", [(50.0, 0.0), (120.0, 119.0), (1.0, 0.0)])
def test_jia_various_nonzero_deltas_never_post_formal(client, auth_headers, wet, solvent):
    """差额不为零的若干形态（缺失、少 1g、极端小值）一律甲路径拒绝。"""
    key = f"PEN-F14-JIA-PARAM-{wet}-{solvent}".replace(".", "_")
    r = _jia_feed(client, auth_headers, key=key, wet=wet, solvent=solvent)
    assert r.status_code == 422
    assert _count(conn := _conn(), "pen_ledger_entries", "WHERE pen_key=?", (key,)) == 0
