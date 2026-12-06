"""inkgrind-14 · 争用失败测（Pen Race）：两人同时改同一笔湿重与溶剂减重。

事故形态：一号釜琥珀金的同一笔（固定 pen_key）先停在影子对账袋
（湿 100g、溶剂缺失）。两名操作员几乎同时对这同一笔发起升正/改写：
- 甲（mixer01）提交对齐值 湿 100 / 溶剂 100（差额 0）；
- 乙（mixer02）提交多记一克的 湿 101 / 溶剂 100（差额 1）。

旧实现没有跨「读-校验-写」的串行化与唯一约束，两个请求可能在同一连接/
同一事务窗口里各自把这笔写成正式，产生两套正式湿重/溶剂分录（假绿）。

正确口径（与甲/乙同一套实现，不得各搞一套）：
- 同一 pen_key 的正式笔头至多一条（UNIQUE + 写锁 + 单事务）；
- 升正只发生一次，正式分录恰好湿/溶剂各一条且金额为对齐值 100/100；
- 差额 1g 的那次改写要么被 422 拒绝，要么在已升正后幂等返回，
  绝不能再落第二条正式笔；
- 两个会话分别记在 mixer01 / mixer02 名下。

修复前运行本文件必须红（/api/pen/shadow 尚不存在或并发下出现双正式）。
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

from backend.sqlite_boot import fetch_all, fetch_one

LOT_AMBER = 1
KEY_DUEL = "PEN-F14-RACE-DUEL-001"
KEY_JIA_RACE = "PEN-F14-RACE-JIA-FEED-001"


def _conn():
    import backend.sqlite_boot as boot

    assert boot._shared_db is not None
    return boot._shared_db.conn


def _login(client, username: str, password: str) -> dict[str, str]:
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def test_two_concurrent_promotes_same_pen_cannot_both_become_formal(client):
    h1 = _login(client, "mixer01", "mixer01")
    h2 = _login(client, "mixer02", "mixer02")

    # 同一笔先在影子袋（溶剂缺失）。
    setup = client.post(
        "/api/pen/shadow",
        headers=h1,
        json={
            "pen_key": KEY_DUEL,
            "kettle_no": 1,
            "lot_id": LOT_AMBER,
            "channel": "A",
            "wet_weight_g": 100.0,
            "solvent_reduction_g": 0.0,
            "note": "inkgrind-14 争用 duel",
        },
    )
    assert setup.status_code == 200, setup.text
    assert setup.json()["status"] == "shadow"

    barrier = threading.Barrier(2)
    outcomes: list[tuple[str, int, dict]] = []
    out_lock = threading.Lock()

    def duel(who: str, headers: dict[str, str], payload: dict) -> None:
        barrier.wait(timeout=10)
        resp = client.post(f"/api/pen/shadow/{KEY_DUEL}/promote", headers=headers, json=payload)
        try:
            data = resp.json()
        except Exception:
            data = {"raw": resp.text}
        with out_lock:
            outcomes.append((who, resp.status_code, data))

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_a = pool.submit(duel, "mixer01", h1,
                           {"wet_weight_g": 100.0, "solvent_reduction_g": 100.0})
        f_b = pool.submit(duel, "mixer02", h2,
                           {"wet_weight_g": 101.0, "solvent_reduction_g": 100.0})
        f_a.result(timeout=30)
        f_b.result(timeout=30)

    assert len(outcomes) == 2, outcomes
    statuses = {who: code for who, code, _ in outcomes}
    print("\n[race duel] outcomes:", [(w, c) for w, c, _ in outcomes])

    newly = [d for _, c, d in outcomes if c == 200 and d.get("newly_promoted") is True]
    assert len(newly) == 1, f"必须恰好一次原子升正，实际升正响应：{outcomes}"

    conn = _conn()
    pens = fetch_all(conn, "SELECT * FROM pen_records WHERE pen_key=?", (KEY_DUEL,))
    assert len(pens) == 1, f"同一笔不得写成两条正式笔头：{pens}"
    pen = pens[0]
    assert pen["status"] == "formal"
    assert pen["reconcile_delta_g"] == 0.0
    # 最终落正的必须是对齐值；多记的那一克不得污染正式笔。
    assert pen["wet_weight_g"] == 100.0
    assert pen["solvent_reduction_g"] == 100.0

    legs = fetch_all(conn, "SELECT * FROM pen_ledger_entries WHERE pen_id=? ORDER BY leg", (pen["id"],))
    assert len(legs) == 2, "正式两边分录必须恰好各一条"
    amounts = {row["leg"]: row["amount_g"] for row in legs}
    assert amounts == {"wet": 100.0, "solvent": 100.0}

    feeds = fetch_all(conn, "SELECT * FROM feed_registrations WHERE pen_key=?", (KEY_DUEL,))
    assert len(feeds) == 1 and feeds[0]["same_pen_aligned"] == 1

    bag = fetch_one(conn, "SELECT * FROM shadow_pen_bag WHERE pen_key=?", (KEY_DUEL,))
    assert bag["status"] == "promoted"

    # 读模型与看板同样只认这一笔已对齐、双行齐全。
    key_view = client.get(f"/api/pen/key/{KEY_DUEL}", headers=h1)
    assert key_view.status_code == 200, key_view.text
    view = key_view.json()
    assert view["pen"]["status"] == "formal"
    assert len(view["pen"]["legs"]) == 2

    board = client.get("/api/board", headers=h1).json()
    card = next(c for col in board["columns"] for c in col["cards"] if c["id"] == LOT_AMBER)
    pa = card["pen_alignment"]
    assert pa["status"] == "aligned"
    assert pa["wet_row"] and pa["solvent_row"]
    assert pa["wet_row"]["id"] == legs[0]["id"] or pa["wet_row"]["id"] == legs[1]["id"]
    assert pa["solvent_row"]["id"] in {row["id"] for row in legs}


def test_two_concurrent_jia_feeds_same_pen_key_exactly_one_formal(client):
    """甲路径直发竞争：两人用同一 pen_key 同时登记对齐笔，
    通道占用/唯一约束/写锁必须保证只有一笔正式落成，另一路 422/409。"""
    h1 = _login(client, "mixer01", "mixer01")
    h2 = _login(client, "mixer02", "mixer02")
    barrier = threading.Barrier(2)
    codes: list[int] = []
    lock = threading.Lock()

    def feed(headers: dict[str, str]) -> None:
        barrier.wait(timeout=10)
        resp = client.post(
            "/api/kettles/1/feed",
            headers=headers,
            json={
                "lot_id": LOT_AMBER,
                "channel": "A",
                "wet_weight_g": 100.0,
                "solvent_reduction_g": 100.0,
                "same_pen_aligned": True,
                "mode": "jia",
                "pen_key": KEY_JIA_RACE,
            },
        )
        with lock:
            codes.append(resp.status_code)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(feed, h1)
        f2 = pool.submit(feed, h2)
        f1.result(timeout=30)
        f2.result(timeout=30)

    print("\n[race jia feed] status codes:", codes)
    assert sorted(codes) == [200, 422] or sorted(codes) == [200, 409], codes

    conn = _conn()
    pens = fetch_all(conn, "SELECT * FROM pen_records WHERE pen_key=?", (KEY_JIA_RACE,))
    assert len(pens) == 1
    legs = fetch_all(conn, "SELECT * FROM pen_ledger_entries WHERE pen_id=?", (pens[0]["id"],))
    assert len(legs) == 2
    assert fetch_one(conn, "SELECT COUNT(*) AS c FROM feed_registrations WHERE pen_key=?",
                     (KEY_JIA_RACE,))["c"] == 1
