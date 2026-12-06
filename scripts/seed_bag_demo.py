#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""代管袋领袋 / 拆袋演示数据脚本（只走 HTTP，仅需 Python 标准库）。

用法：
    python3 scripts/seed_bag_demo.py                  # 默认 http://127.0.0.1:8000
    BASE_URL=http://localhost:8000 python3 scripts/seed_bag_demo.py

建议先 `docker compose up --build`，再运行本脚本（或本地裸跑 uvicorn 后运行）。
脚本会造好三组可直接在 http://localhost:8000/docs 上点的样例：

  样例 1（顺利领袋）：会员「林岚」的两张卡封成一个有效袋，领袋单 PK-... 待领；
     在 /docs 调 POST /pickups/claim 填 {"order_no": "PK-..."} 即可首次领成并
     拿到回执；再调一次同一接口，只回放原回执（replayed=true）。

  样例 2（换卡作废）：会员「陈默」的卡 BAGDEMO-C1 封袋后，登记一笔换卡把它
     换给「周越」，领袋单被系统在入账事务内自动作废；GET /bags/pending-unseal
     可看到该袋与“转过手的卡 BAGDEMO-C1 / 现持有人 周越”；对原 PK 领取会
     得到 409；POST /bags/{bag_no}/unseal 确认拆袋后即可重新封袋。

  样例 3（换回也不能领）：另一张卡连换两手又换回陈默名下，袋仍作废；待拆查询
     里能看到完整转手链（陈默→周越→陈默）与现持有人陈默，但原单依旧 409。

脚本只造数据并打印操作指南，不替你领取/拆袋，方便在 /docs 亲手演示。
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
P = "BAGDEMO"

# 样例 1：顺利领袋的会员与卡
HAPPY_MEMBER = "林岚"
HAPPY_CARDS = [f"{P}-H1", f"{P}-H2"]

# 样例 2：换卡作废（卡被换走，现持有人变成周越）
VOID_MEMBER = "陈默"
RIVAL = "周越"
VOID_CARD = f"{P}-C1"
RIVAL_CARD = f"{P}-Z1"
VOID_EX = f"{P}-EX-VOID1"

# 样例 3：换走又换回（仍作废）
BACK_CARD = f"{P}-C2"
BACK_RIVAL_CARD = f"{P}-Z2"
BACK_EX1 = f"{P}-EX-BACK1"
BACK_EX2 = f"{P}-EX-BACK2"


def call(method: str, path: str, body=None):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json; charset=utf-8", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}


def register_card(card_no: str, holder: str) -> bool:
    status, body = call("POST", "/cards", {"card_no": card_no, "initial_holder": holder})
    if status == 201:
        print(f"  登记卡 {card_no}，初始持有人 {holder}")
        return True
    if status == 409:
        print(f"  卡 {card_no} 已存在，跳过登记")
        return True
    print(f"  登记卡 {card_no} 失败：{status} {body}")
    return False


def post_exchange(order_no: str, pa: str, ca: str, pb: str, cb: str) -> bool:
    status, body = call("POST", "/exchanges", {
        "order_no": order_no, "party_a": pa, "card_a": ca,
        "party_b": pb, "card_b": cb,
    })
    if status == 201:
        print(f"  入账换卡单 {order_no}：{pa} 出 {ca} <-> {pb} 出 {cb}")
        return True
    if status == 409 and "已存在" in json.dumps(body, ensure_ascii=False):
        print(f"  换卡单 {order_no} 已存在，跳过")
        return True
    print(f"  换卡单 {order_no} 失败：{status} {body}")
    return False


def seal(member: str, cards: list[str], operator: str = "seed-会务员"):
    status, body = call("POST", "/bags/seal", {"member": member, "card_nos": cards, "operator": operator})
    if status == 201:
        print(f"  封袋成功：{body['bag_no']}（会员 {member}，{body['card_count']} 张）"
              f" -> 领袋单 {body['pickup_order']['pickup_no']}")
        return body
    if status == 409 and "已" in json.dumps(body, ensure_ascii=False):
        print(f"  封袋 {member}/{cards} 返回 409（可能重复运行且袋仍在）：{body.get('error', {}).get('message')}")
        return None
    print(f"  封袋失败 {member} {cards}：{status} {body}")
    return None


def main() -> int:
    print(f"连接 {BASE} ...")
    status, health = call("GET", "/health")
    if status != 200:
        print(f"服务不可用（/health={status} {health}）。请先启动：docker compose up --build")
        return 1
    print("服务健康检查通过。\n")

    # ---- 样例 1：顺利领袋 ----
    print("[样例 1] 准备“首次领取”演示袋（有效领袋单）")
    for card in HAPPY_CARDS:
        if not register_card(card, HAPPY_MEMBER):
            return 1
    happy = seal(HAPPY_MEMBER, HAPPY_CARDS)

    # ---- 样例 2：封袋后换卡 -> 自动作废 ----
    print("\n[样例 2] 准备“换卡作废 + 待拆查询 + 拆袋重装”演示袋")
    for card, holder in ((VOID_CARD, VOID_MEMBER), (RIVAL_CARD, RIVAL)):
        if not register_card(card, holder):
            return 1
    void_bag = seal(VOID_MEMBER, [VOID_CARD])
    if void_bag is not None:
        if not post_exchange(VOID_EX, VOID_MEMBER, VOID_CARD, RIVAL, RIVAL_CARD):
            return 1

    # ---- 样例 3：换走又换回 -> 仍作废 ----
    print("\n[样例 3] 准备“后来换回也不能领”演示袋（两手链）")
    for card, holder in ((BACK_CARD, VOID_MEMBER), (BACK_RIVAL_CARD, RIVAL)):
        if not register_card(card, holder):
            return 1
    back_bag = seal(VOID_MEMBER, [BACK_CARD])
    if back_bag is not None:
        if not post_exchange(BACK_EX1, VOID_MEMBER, BACK_CARD, RIVAL, BACK_RIVAL_CARD):
            return 1
        if not post_exchange(BACK_EX2, RIVAL, BACK_CARD, VOID_MEMBER, BACK_RIVAL_CARD):
            return 1

    # ---- 待拆袋现状 ----
    print("\n" + "=" * 78)
    status, pending = call("GET", "/bags/pending-unseal")
    if status == 200:
        print(f"当前待拆（作废）袋 {pending['pending_count']} 个：")
        for bag in pending["pending_unseal"]:
            print(f"  - 袋 {bag['bag_no']} | 会员 {bag['member']} | 领袋单 {bag['pickup_no']} | "
                  f"作废来源 {bag.get('void_ref_type')}:{bag.get('void_ref_no')}")
            for tc in bag["turned_cards"]:
                chain = " -> ".join(
                    f"{t['from_holder']}→{t['to_holder']}({t['ref_no']})" for t in tc["turnovers"]
                )
                print(f"      转手卡 {tc['card_no']}：封袋时 {tc['holder_at_seal']}，"
                      f"现持有人 {tc['current_holder']}；链：{chain or '（无流水）'}")
    print("=" * 78)

    print("\n下一步在 http://localhost:8000/docs 演示（或用 curl）：")
    if happy is not None:
        pk = happy["pickup_order"]["pickup_no"]
        print(f"  1) 领袋成功：POST /pickups/claim，body {{\"order_no\": \"{pk}\"}}")
        print(f"     再 Execute 一次同一请求 -> replayed=true，回执号不变（原领取回执回放）")
    if void_bag is not None:
        vpk = void_bag["pickup_order"]["pickup_no"]
        vbag = void_bag["bag_no"]
        print(f"  2) 作废单领取被拒：POST /pickups/claim，body {{\"order_no\": \"{vpk}\"}} -> 409")
        print(f"  3) 查待拆袋：GET /bags/pending-unseal（看 {VOID_CARD} 现持有人 {RIVAL}）")
        print(f"  4) 柜台确认拆袋：POST /bags/{vbag}/unseal，body {{\"operator\": \"演示柜台\"}}")
        print(f"  5) 拆袋后重装：POST /bags/seal，body {{\"member\": \"{RIVAL}\", \"card_nos\": [\"{VOID_CARD}\"]}}")
    if back_bag is not None:
        bpk = back_bag["pickup_order"]["pickup_no"]
        bbag = back_bag["bag_no"]
        print(f"  6) 换回也不能领：POST /pickups/claim，body {{\"order_no\": \"{bpk}\"}} -> 409")
        print(f"     （GET /bags/pending-unseal 中 {BACK_CARD} 现持有人已是 {VOID_MEMBER}，但袋仍作废）")
        print(f"  7) 确认拆袋：POST /bags/{bbag}/unseal")
    print("\n  8) 整袋退回核对演示：POST /bags/seal，body "
          f"{{\"member\": \"{HAPPY_MEMBER}\", \"card_nos\": [\"{VOID_CARD}\"]}}")
    print(f"     （{VOID_CARD} 归 {RIVAL} 且在作废袋中 -> 409，rejections 给出全部不符项，整袋不建单）")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    sys.exit(main())
