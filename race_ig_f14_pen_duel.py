#!/usr/bin/env python3
"""inkgrind-14 · 并发双请求脚本：race_ig_f14_pen_duel.py

场景（编号 inkgrind-14，主链路「投料湿重与溶剂减重须同笔对齐」）：
  一号釜「分散釜甲」(kettle_no=1) 上的「琥珀金」批次 IG-2401-A (lot_id=1)
  有同一笔 pen_key 先停在影子对账袋：湿重 100g 已报、溶剂减重缺失(0g)。
  两名操作员在同一刻对**同一笔**发起升正改写：
    - mixer01（研磨员一号）提交对齐值 湿 100 / 溶剂 100（差额 0）；
    - mixer02（研磨员二号）提交多记一克 湿 101 / 溶剂 100（差额 1）。

正确性底线（脚本逐条核验，任一不满足则退出码 1）：
  1. 两个会话分别登录在 mixer01 / mixer02 名下；
  2. 同一 pen_key 的正式笔头至多一条，且最终差额为 0、金额为 100/100
     （多记的那一克不得污染正式账）；
  3. 正式湿重分录、溶剂分录恰好各一条；
  4. 影子袋行置 promoted，且恰好一次「新升正」响应；
  5. 研磨看板该卡的 pen_alignment.status == aligned，且 wet_row /
     solvent_row 同时指向两条正式分录。

用法：
  # 先启动服务（仓库根目录）：
  #   /tmp/ig-venv/bin/uvicorn backend.main:app --host 127.0.0.1 --port 13511
  # 然后：
  python3 race_ig_f14_pen_duel.py
  # 或指定地址/账号：
  python3 race_ig_f14_pen_duel.py --base-url http://127.0.0.1:13511
  INKGRIND_BASE=http://127.0.0.1:13511 python3 race_ig_f14_pen_duel.py

仅使用 Python 标准库；可被 pytest 之外的验收方直接运行。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

LOT_AMBER = 1
KETTLE_ONE = 1


class HttpError(RuntimeError):
    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}: {body[:300]}")
        self.status = status
        self.body = body


def http_request(base: str, method: str, path: str, token: str | None = None,
                payload: dict | None = None, timeout: float = 20.0) -> tuple[int, dict]:
    url = base.rstrip("/") + path
    data = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            raise HttpError(exc.code, raw) from exc
    except urllib.error.URLError as exc:
        raise SystemExit(
            f"[FATAL] 连不上 {url}：{exc.reason}\n"
            f"请先在 /workspace 启动服务：uvicorn backend.main:app --port 13511"
        ) from exc


def login(base: str, username: str, password: str) -> tuple[str, dict]:
    status, body = http_request(base, "POST", "/api/auth/login",
                               payload={"username": username, "password": password})
    if status != 200:
        raise SystemExit(f"[FATAL] 登录 {username} 失败：{status} {body}")
    return body["token"], body["user"]


def main() -> int:
    parser = argparse.ArgumentParser(description="inkgrind-14 同笔争用双请求 duel")
    parser.add_argument("--base-url", default=os.environ.get("INKGRIND_BASE", "http://127.0.0.1:13511"))
    parser.add_argument("--user-a", default=os.environ.get("IG_USER_A", "mixer01"))
    parser.add_argument("--pass-a", default=os.environ.get("IG_PASS_A", "mixer01"))
    parser.add_argument("--user-b", default=os.environ.get("IG_USER_B", "mixer02"))
    parser.add_argument("--pass-b", default=os.environ.get("IG_PASS_B", "mixer02"))
    args = parser.parse_args()
    base = args.base_url

    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))

    print(f"=== inkgrind-14 pen duel @ {base} ===")
    token_a, user_a = login(base, args.user_a, args.pass_a)
    token_b, user_b = login(base, args.user_b, args.pass_b)
    print(f"会话 A：{user_a.get('username')}（{user_a.get('display_name')}）id={user_a.get('id')}")
    print(f"会话 B：{user_b.get('username')}（{user_b.get('display_name')}）id={user_b.get('id')}")
    check("两个会话分属不同登录账号",
          user_a.get("username") != user_b.get("username")
          and user_a.get("id") != user_b.get("id"),
          f"{user_a.get('username')} vs {user_b.get('username')}")

    pen_key = f"PEN-F14-DUEL-{time.strftime('%Y%m%d%H%M%S')}-{os.getpid()}"
    status, shadow = http_request(
        base, "POST", "/api/pen/shadow", token=token_a,
        payload={
            "pen_key": pen_key, "kettle_no": KETTLE_ONE, "lot_id": LOT_AMBER,
            "channel": "A", "wet_weight_g": 100.0, "solvent_reduction_g": 0.0,
            "note": "race_ig_f14_pen_duel 并发争用复现",
        },
    )
    check("缺口笔先进入影子对账袋（不进正式账）",
          status == 200 and shadow.get("status") == "shadow"
          and abs(shadow.get("gap_delta_g", 0) - 100.0) < 1e-9,
          f"status={status} body={json.dumps(shadow, ensure_ascii=False)[:200]}")

    barrier = threading.Barrier(2)
    outcomes: list[tuple[str, int, dict]] = []
    outcome_lock = threading.Lock()

    def duel(who: str, token: str, payload: dict) -> None:
        barrier.wait(timeout=15)
        st, body = http_request(base, "POST", f"/api/pen/shadow/{pen_key}/promote",
                                token=token, payload=payload)
        with outcome_lock:
            outcomes.append((who, st, body))

    with ThreadPoolExecutor(max_workers=2) as pool:
        fa = pool.submit(duel, args.user_a, token_a,
                         {"wet_weight_g": 100.0, "solvent_reduction_g": 100.0})
        fb = pool.submit(duel, args.user_b, token_b,
                         {"wet_weight_g": 101.0, "solvent_reduction_g": 100.0})
        fa.result(timeout=30)
        fb.result(timeout=30)

    for who, st, body in sorted(outcomes):
        print(f"  并发请求 {who}: HTTP {st} -> {json.dumps(body, ensure_ascii=False)[:260]}")

    new_promotions = [
        (who, st, body) for who, st, body in outcomes
        if st == 200 and body.get("newly_promoted") is True
    ]
    check("两个并发改写中恰好一次原子升正", len(new_promotions) == 1,
          f"newly_promoted 响应数={len(new_promotions)}")
    no_double_formal = all(
        not (st == 200 and body.get("pen", {}).get("status") == "formal"
             and body.get("newly_promoted") is True and who != new_promotions[0][0])
        for who, st, body in outcomes
    )
    check("失败/幂等方没有再写成第二笔正式", no_double_formal)

    st, view = http_request(base, "GET", f"/api/pen/key/{pen_key}", token=token_a)
    pen = view.get("pen") or {}
    legs = pen.get("legs") or []
    leg_amounts = {leg.get("leg"): leg.get("amount_g") for leg in legs}
    shadow_row = view.get("shadow") or {}
    check("同一 pen_key 只有一条正式笔头且差额为 0",
          st == 200 and pen.get("status") == "formal"
          and abs(pen.get("reconcile_delta_g", 999) - 0.0) < 1e-9
          and pen.get("wet_weight_g") == 100.0
          and pen.get("solvent_reduction_g") == 100.0,
          f"pen={json.dumps(pen, ensure_ascii=False)[:240]}")
    check("正式湿重/溶剂分录恰好各一条且金额对齐",
          len(legs) == 2 and leg_amounts == {"wet": 100.0, "solvent": 100.0},
          f"legs={leg_amounts}")
    check("影子袋行已置 promoted", shadow_row.get("status") == "promoted",
          f"shadow.status={shadow_row.get('status')}")

    st, board = http_request(base, "GET", "/api/board", token=token_a)
    card = next(
        (c for col in board.get("columns", []) for c in col.get("cards", [])
         if c.get("id") == LOT_AMBER),
        None,
    )
    pa = (card or {}).get("pen_alignment") or {}
    wet_row = pa.get("wet_row") or {}
    sol_row = pa.get("solvent_row") or {}
    leg_ids = {leg.get("id") for leg in legs}
    check("研磨看板把这笔显示成已对齐", pa.get("status") == "aligned",
          f"pen_alignment.status={pa.get('status')} reason={pa.get('reason')}")
    check("看板已对齐同时指向湿重行与溶剂行（id 均为正式分录）",
          bool(wet_row.get("id")) and bool(sol_row.get("id"))
          and wet_row.get("id") in leg_ids and sol_row.get("id") in leg_ids
          and wet_row.get("id") != sol_row.get("id"),
          f"wet_row={wet_row} solvent_row={sol_row} leg_ids={leg_ids}")

    # 调度队列同口径：对齐后琥珀金应在队列且带 aligned 状态。
    st, queue = http_request(base, "GET", "/api/dispatch/queue", token=token_a)
    queued = next((it for it in queue.get("queue", []) if it.get("lot_id") == LOT_AMBER), None)
    print(f"  调度队列当前含琥珀金：{bool(queued)}（注：批次仍在研磨中列时本就不入队；"
          f"队列过滤卡口由 pytest 链路口径覆盖）")

    failed = [name for name, ok, _ in checks if not ok]
    print("\n=== duel 结论：" + ("全部守住，湿重与溶剂同笔落成" if not failed else f"{len(failed)} 项失守：{failed}") + " ===")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
