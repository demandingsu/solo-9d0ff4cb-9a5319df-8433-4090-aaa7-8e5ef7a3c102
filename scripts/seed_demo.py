#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""向运行中的服务灌入一个“一张卡连换三手”的演示场景并开出退回清单。

用法：
    python3 scripts/seed_demo.py                 # 默认 http://127.0.0.1:8000
    BASE_URL=http://localhost:8000 python3 scripts/seed_demo.py

建议在全新的 Docker 卷上运行（docker compose up --build 后直接运行）。
脚本只造数据并开清单，不替你确认——随后可在 http://localhost:8000/docs
找到 POST /return-lists/{list_no}/confirm 手动确认，观察完整流程。
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
P = "DEMO"

CARDS = {
    f"{P}-C1": "甲",
    f"{P}-C2": "乙",
    f"{P}-C3": "丙",
    f"{P}-C4": "丁",
}

# C1 的三手链：甲 -> 乙(E1) -> 丙(E2) -> 丁(E3)
EXCHANGES = [
    (f"{P}-E1", "甲", f"{P}-C1", "乙", f"{P}-C2"),
    (f"{P}-E2", "乙", f"{P}-C1", "丙", f"{P}-C3"),
    (f"{P}-E3", "丙", f"{P}-C1", "丁", f"{P}-C4"),
]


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


def main() -> int:
    print(f"连接 {BASE} ...")
    status, health = call("GET", "/health")
    if status != 200:
        print(f"服务不可用（/health={status} {health}）。请先启动：docker compose up --build")
        return 1
    print("服务健康检查通过。\n")

    for card_no, holder in CARDS.items():
        status, body = call("POST", "/cards", {"card_no": card_no, "initial_holder": holder})
        if status == 201:
            print(f"  登记卡 {card_no}，初始持有人 {holder}")
        elif status == 409:
            print(f"  卡 {card_no} 已存在，跳过")
        else:
            print(f"  登记卡 {card_no} 失败：{status} {body}")
            return 1

    for order_no, pa, ca, pb, cb in EXCHANGES:
        status, body = call("POST", "/exchanges", {
            "order_no": order_no, "party_a": pa, "card_a": ca,
            "party_b": pb, "card_b": cb,
        })
        if status == 201:
            print(f"  入账换卡单 {order_no}：{pa} 出 {ca} <-> {pb} 出 {cb}")
        elif status == 409 and "已存在" in json.dumps(body, ensure_ascii=False):
            print(f"  换卡单 {order_no} 已存在，跳过")
        else:
            print(f"  换卡单 {order_no} 失败：{status} {body}")
            return 1

    status, lst = call("POST", "/return-lists", {"original_order_no": f"{P}-E1"})
    if status not in (201, 200):
        print(f"  开退回清单失败：{status} {lst}")
        if status == 409:
            print("  可能该演示场景已经退回过；可执行 docker compose down -v 清卷后重来。")
        return 1

    print("\n" + "=" * 72)
    print(f"退回清单已开出：{lst['list_no']}（原单 {lst['original_order_no']}）")
    print(f"范围：{lst['original_count']} 张原单 + {lst['implicated_count']} 张受牵连单，"
          f"共 {lst['step_count']} 步还卡：")
    for order in lst["orders"]:
        tag = "原单" if order["kind"] == "original" else "牵连"
        print(f"  批次{order['position']} [{tag}] {order['order_no']}")
        for step in order["steps"]:
            print(f"      第{step['step_no']:>2}步  {step['instruction']}")
    print("=" * 72)
    print("下一步演示：")
    print(f"  1) 打开 {BASE}/docs")
    print("  2) 找到 POST /return-lists/{list_no}/confirm，list_no 填上面的清单号，Execute")
    print("  3) 再调一次同一接口，可看到重复确认幂等回放")
    print(f"  也可直接：curl -X POST {BASE}/return-lists/{lst['list_no']}/confirm")
    return 0


if __name__ == "__main__":
    sys.exit(main())
