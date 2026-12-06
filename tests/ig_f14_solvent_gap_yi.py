"""inkgrind-14 · 乙路径（Yi）：未对齐的湿重/溶剂只进影子对账袋，对齐后原子升正。

乙路径口径（影子派）：
1. 差额不为零的同笔对**不得**进正式账：只写入 ``shadow_pen_bag`` 影子对账袋，
   ``pen_records`` / ``pen_ledger_entries`` / ``feed_registrations`` 都不增；
2. 在影子袋内补齐或纠正到差额为 0 后，一次事务原子升正：正式笔头 + 湿/溶剂
   两条分录 + 正式投料行 + 影子行置 promoted，要么全成要么全回滚；
3. 研磨看板的「已对齐」必须由真实双行推导，并且同时指向湿重行与溶剂行
   （两个行 id 都在），不能再靠客户端布尔位显示假绿；
4. 下游同口径：粘度读数达标不能充当溶剂已扣的证据；色样实验室不得用未对齐
   的缸比对；调度队列不收未对齐批次；会话操作人记在登录账号名下。

锚点同样是一号釜琥珀金 IG-2401-A (lot_id=1)。修复前这些新路由/新读模型
不存在，本文件先红。
"""

from __future__ import annotations

from backend.sqlite_boot import fetch_all, fetch_one

LOT_AMBER = 1
KETTLE_JIA = 1


def _conn():
    import backend.sqlite_boot as boot

    assert boot._shared_db is not None
    return boot._shared_db.conn


def _login(client, username: str, password: str) -> dict[str, str]:
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _shadow_intake(client, headers, *, key: str, wet: float, solvent: float,
                   lot_id: int = LOT_AMBER, kettle_no: int = KETTLE_JIA,
                   channel: str = "A", note: str = "inkgrind-14 乙路径影子对账"):
    return client.post(
        "/api/pen/shadow",
        headers=headers,
        json={
            "pen_key": key,
            "kettle_no": kettle_no,
            "lot_id": lot_id,
            "channel": channel,
            "wet_weight_g": wet,
            "solvent_reduction_g": solvent,
            "note": note,
        },
    )


def _promote(client, headers, key: str, payload: dict):
    return client.post(f"/api/pen/shadow/{key}/promote", headers=headers, json=payload)


def test_yi_gapped_pair_only_lands_in_shadow_bag(client, auth_headers):
    """湿重 100 已报、溶剂减重缺失（0）：乙路径只准进影子袋。"""
    conn = _conn()
    key = "PEN-F14-YI-SHADOW-01"
    r = _shadow_intake(client, auth_headers, key=key, wet=100.0, solvent=0.0)
    assert r.status_code == 200, f"影子暂存应返回 200，实际 {r.status_code}: {r.text}"
    body = r.json()
    assert body["status"] == "shadow"
    assert abs(body["gap_delta_g"] - 100.0) < 1e-9
    assert body["shadow"]["pen_key"] == key
    assert body["shadow"]["status"] == "shadow"

    bag = fetch_all(conn, "SELECT * FROM shadow_pen_bag WHERE pen_key=?", (key,))
    assert len(bag) == 1 and bag[0]["status"] == "shadow"
    # 正式三账一律不增。
    assert fetch_one(conn, "SELECT COUNT(*) AS c FROM pen_records WHERE pen_key=?", (key,))["c"] == 0
    assert fetch_one(conn, "SELECT COUNT(*) AS c FROM pen_ledger_entries WHERE pen_key=?", (key,))["c"] == 0
    assert fetch_one(conn, "SELECT COUNT(*) AS c FROM feed_registrations WHERE pen_key=?", (key,))["c"] == 0

    listing = client.get("/api/pen/shadow", headers=auth_headers)
    assert listing.status_code == 200
    assert any(item["pen_key"] == key for item in listing.json()["shadow"])


def test_yi_one_gram_gap_still_cannot_promote(client, auth_headers):
    """影子袋内只把溶剂补到 99（仍差 1g）：升正必须 422，且继续停在袋里。"""
    conn = _conn()
    key = "PEN-F14-YI-GRAM-02"
    r0 = _shadow_intake(client, auth_headers, key=key, wet=100.0, solvent=0.0)
    assert r0.status_code == 200

    r = _promote(client, auth_headers, key, {"wet_weight_g": 100.0, "solvent_reduction_g": 99.0})
    assert r.status_code == 422, f"仍差 1g 不得升正，实际 {r.status_code}: {r.text}"
    assert "差额" in r.json().get("detail", "")

    bag = fetch_one(conn, "SELECT * FROM shadow_pen_bag WHERE pen_key=?", (key,))
    assert bag["status"] == "shadow"
    assert fetch_one(conn, "SELECT COUNT(*) AS c FROM pen_records WHERE pen_key=?", (key,))["c"] == 0
    assert fetch_one(conn, "SELECT COUNT(*) AS c FROM pen_ledger_entries WHERE pen_key=?", (key,))["c"] == 0


def test_yi_aligned_promotion_is_atomic_and_board_marks_aligned_with_both_rows(client, auth_headers):
    """补齐到 100/100 后原子升正；研磨看板把这笔显示成「已对齐」，
    且该标记必须同时指向湿重行与溶剂行（两条正式分录 id）。"""
    conn = _conn()
    key = "PEN-F14-YI-AMBER-ALIGNED"
    r0 = _shadow_intake(client, auth_headers, key=key, wet=100.0, solvent=0.0)
    assert r0.status_code == 200

    r = _promote(client, auth_headers, key, {"wet_weight_g": 100.0, "solvent_reduction_g": 100.0})
    assert r.status_code == 200, f"对齐后应原子升正，实际 {r.status_code}: {r.text}"
    promoted = r.json()
    assert promoted["status"] == "promoted"
    assert promoted["newly_promoted"] is True
    pen = promoted["pen"]
    assert pen["status"] == "formal"
    assert pen["reconcile_delta_g"] == 0.0
    leg_by_leg = {leg["leg"]: leg for leg in pen["legs"]}
    assert leg_by_leg["wet"]["amount_g"] == 100.0
    assert leg_by_leg["solvent"]["amount_g"] == 100.0

    # 落库形态：一笔头、两分录、一正式投料行、影子置 promoted。
    pen_row = fetch_one(conn, "SELECT * FROM pen_records WHERE pen_key=?", (key,))
    assert pen_row is not None and pen_row["status"] == "formal"
    legs = fetch_all(conn, "SELECT * FROM pen_ledger_entries WHERE pen_id=? ORDER BY leg", (pen_row["id"],))
    assert len(legs) == 2
    feed = fetch_one(conn, "SELECT * FROM feed_registrations WHERE pen_key=?", (key,))
    assert feed is not None and feed["same_pen_aligned"] == 1 and feed["pen_id"] == pen_row["id"]
    bag = fetch_one(conn, "SELECT * FROM shadow_pen_bag WHERE pen_key=?", (key,))
    assert bag["status"] == "promoted" and bag["promoted_at"]

    # —— 研磨看板：同一笔读通 ——
    board = client.get("/api/board", headers=auth_headers)
    assert board.status_code == 200
    amber_card = None
    for col in board.json()["columns"]:
        for card in col["cards"]:
            if card["id"] == LOT_AMBER:
                amber_card = card
    assert amber_card is not None, "看板必须能找到一号釜琥珀金卡片"
    pa = amber_card["pen_alignment"]
    assert pa["status"] == "aligned", f"看板必须显示已对齐，实际：{pa}"
    assert pa["pen_key"] == key
    # 已对齐必须同时指向湿重行和溶剂行，且行 id 与正式分录一致。
    assert pa["wet_row"] and pa["wet_row"]["id"] == leg_by_leg["wet"]["id"]
    assert pa["solvent_row"] and pa["solvent_row"]["id"] == leg_by_leg["solvent"]["id"]
    assert pa["wet_row"]["amount_g"] == 100.0
    assert pa["solvent_row"]["amount_g"] == 100.0

    # 卡片最近投料行也带上真实对齐标记与笔号（前端抽屉据此渲染）。
    top_feed = amber_card["recent_feeds"][0]
    assert top_feed["pen_key"] == key
    assert top_feed["pen_aligned"] is True

    detail = client.get(f"/api/lots/{LOT_AMBER}", headers=auth_headers)
    assert detail.status_code == 200
    assert detail.json()["pen_alignment"]["status"] == "aligned"

    direct = client.get(f"/api/pen/lot/{LOT_AMBER}/alignment", headers=auth_headers)
    assert direct.status_code == 200 and direct.json()["status"] == "aligned"


def test_yi_viscosity_pass_must_not_be_treated_as_solvent_deduction(client, auth_headers):
    """粘度台的正常波动/达标只是粘度证据：不能把 viscosity_pass 当成溶剂已扣，
    影子缺口必须原样保留，溶剂分录不得被粘度流程凭空写出。"""
    conn = _conn()
    key = "PEN-F14-YI-VISC-INDEP"
    r0 = _shadow_intake(client, auth_headers, key=key, wet=100.0, solvent=0.0)
    assert r0.status_code == 200

    vr = client.post(
        "/api/viscosity/reading",
        headers=auth_headers,
        json={"lot_id": LOT_AMBER, "reading_cp": 30.5, "instrument_online": True,
              "eye_substitute_flag": False, "operator_note": "粘度正常波动"},
    )
    assert vr.status_code == 200, vr.text
    assert vr.json()["viscosity_pass"] is True

    pa = client.get(f"/api/pen/lot/{LOT_AMBER}/alignment", headers=auth_headers).json()
    assert pa["status"] == "gap", "粘度达标不得改变同笔对齐状态"
    assert abs(pa["gap_delta_g"] - 100.0) < 1e-9
    assert fetch_one(conn, "SELECT COUNT(*) AS c FROM pen_ledger_entries WHERE pen_key=?", (key,))["c"] == 0
    assert fetch_one(conn, "SELECT COUNT(*) AS c FROM shadow_pen_bag WHERE pen_key=? AND status='shadow'",
                      (key,))["c"] == 1
    # 粘度读数确实落了自己的表（两本账互不冒充）。
    visc = fetch_one(conn, "SELECT COUNT(*) AS c FROM viscosity_readings WHERE lot_id=?", (LOT_AMBER,))
    assert visc["c"] == 1


def test_yi_lab_and_queue_use_same_alignment_then_open_after_promote(client, auth_headers):
    """五页同读一笔：未对齐时色样实验室拒绝用该缸比对、流转拒绝、队列不收；
    对齐升正后三处同口径放行。"""
    conn = _conn()
    key = "PEN-F14-YI-CHAIN"
    assert _shadow_intake(client, auth_headers, key=key, wet=100.0, solvent=0.0).status_code == 200

    # 色样实验室：不得用未对齐的缸做比对（琥珀金参照 L72/a8/b48）。
    sw = client.post(
        "/api/lab/swatch",
        headers=auth_headers,
        json={"lot_id": LOT_AMBER, "target_l": 72.0, "target_a": 8.0, "target_b": 48.0,
              "measured_l": 72.1, "measured_a": 8.1, "measured_b": 47.9},
    )
    assert sw.status_code == 422, f"未对齐缸禁止色样比对，实际 {sw.status_code}: {sw.text}"

    # 看板流转卡口。
    adv = client.post(f"/api/lots/{LOT_AMBER}/advance", headers=auth_headers, json={})
    assert adv.status_code == 422

    # 绕过看板直接置为可调度，队列服务仍须过滤。
    conn.execute("UPDATE ink_lots SET board_column='可调度' WHERE id=?", (LOT_AMBER,))
    conn.execute("UPDATE dispatch_slots SET schedulable=1 WHERE lot_id=?", (LOT_AMBER,))
    conn.commit()
    queue = client.get("/api/dispatch/queue", headers=auth_headers).json()["queue"]
    assert LOT_AMBER not in {item["lot_id"] for item in queue}

    # 对齐升正。
    pr = _promote(client, auth_headers, key, {"wet_weight_g": 100.0, "solvent_reduction_g": 100.0})
    assert pr.status_code == 200, pr.text

    # 实验室同口径放行。
    sw2 = client.post(
        "/api/lab/swatch",
        headers=auth_headers,
        json={"lot_id": LOT_AMBER, "target_l": 72.0, "target_a": 8.0, "target_b": 48.0,
              "measured_l": 72.1, "measured_a": 8.1, "measured_b": 47.9},
    )
    assert sw2.status_code == 200, f"对齐后应允许比对，实际 {sw2.status_code}: {sw2.text}"
    assert sw2.json()["approved"] is True

    # 队列收下，且条目自带对齐状态（前端据此显示）。
    queue2 = client.get("/api/dispatch/queue", headers=auth_headers).json()["queue"]
    amber = next((item for item in queue2 if item["lot_id"] == LOT_AMBER), None)
    assert amber is not None, "对齐后的琥珀金批次必须进入调度队列"
    assert amber["pen_status"] == "aligned"


def test_yi_session_identity_is_attributed_to_logged_in_user(client):
    """登录页会话记在谁名下：mixer01 与 mixer02 是两个独立会话，
    升正审计的操作人必须是持令牌的登录账号。"""
    h1 = _login(client, "mixer01", "mixer01")
    me1 = client.get("/api/auth/me", headers=h1)
    assert me1.status_code == 200
    assert me1.json()["username"] == "mixer01"
    assert me1.json()["display_name"] == "研磨员一号"

    h2 = _login(client, "mixer02", "mixer02")
    me2 = client.get("/api/auth/me", headers=h2)
    assert me2.status_code == 200
    assert me2.json()["username"] == "mixer02"
    assert me2.json()["display_name"] == "研磨员二号"

    conn = _conn()
    key = "PEN-F14-YI-ACTOR-SESSION"
    r0 = _shadow_intake(client, h2, key=key, wet=100.0, solvent=0.0)
    assert r0.status_code == 200
    rp = _promote(client, h2, key, {"wet_weight_g": 100.0, "solvent_reduction_g": 100.0})
    assert rp.status_code == 200, rp.text
    pen = fetch_one(conn, "SELECT actor FROM pen_records WHERE pen_key=?", (key,))
    assert pen["actor"] == "mixer02"
    audit = fetch_all(conn,
                      "SELECT actor FROM board_audit WHERE lot_id=1 AND detail LIKE ? ORDER BY id DESC",
                      (f"%{key}%",))
    assert audit and audit[0]["actor"] == "mixer02"

    # 未登录不得触碰影子对账袋。
    assert client.get("/api/pen/shadow").status_code == 401
    assert client.post("/api/pen/shadow", json={}).status_code == 401
