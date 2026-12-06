#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""集卡退回系统端到端实测脚本（仅用 Python 标准库）。

两种运行方式：
  1) 自启服务（默认，使用临时 SQLite，测完即弃）：
       python3 tests/e2e_check.py
  2) 指向已运行的服务（例如 docker compose up 后的 http://localhost:8000）：
       BASE_URL=http://127.0.0.1:8000 python3 tests/e2e_check.py

覆盖：
  A. 多手退回（一张卡连换 3 手）+ 清单后新增“无关换卡”仍可确认 + 重复确认幂等；
  B. 开清单后、确认前又发生波及本卡的换卡 -> 确认时范围变化 -> 新清单、本次不入账
     -> 确认新清单 -> 全链还原 -> 重复确认幂等 -> 旧清单确认被拒；
  C. 现持卡号核对失败 / 未登记卡号 / 同号重复 / 单号重复等入账校验；
  D. 分支交织的 6 单闭包，验证逆序还卡步骤序列与最终持有人；
  E. /docs 与 /openapi.json 可访问；
  F. 代管袋：封袋两核对与“一张不符整袋退回”、发领袋单、首次领取出回执、
     再扫原单回放原回执、换卡入账自动作废、换回也不能领、待拆袋列出转手卡与
     现持有人、确认拆袋后才能重新装袋；
  G. 退回确认入账同样联动作废；领取与换卡/并发双扫的写锁竞速（先办成的为准、
     首次唯一放行、重复扫码只回放原回执）。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

PASS = 0
FAIL = 0
FAILURES: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        FAILURES.append(f"{name} :: {detail}")
        print(f"  [FAIL] {name}  -> {detail}")


def section(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


class Client:
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")

    def call(self, method: str, path: str, body=None):
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {"raw": raw}
            return exc.code, payload
        except urllib.error.URLError as exc:
            return 0, {"_transport_error": str(exc)}

    def get(self, path):
        return self.call("GET", path)

    def post(self, path, body):
        return self.call("POST", path, body)


def start_server_if_needed() -> tuple[Client, subprocess.Popen | None, Path | None]:
    base_url = os.environ.get("BASE_URL")
    if base_url:
        print(f"使用外部服务：{base_url}")
        return Client(base_url), None, None

    port = int(os.environ.get("E2E_PORT", "8011"))
    workdir = Path(tempfile.mkdtemp(prefix="card-e2e-"))
    db_path = workdir / "cards.db"
    log_path = workdir / "uvicorn.log"
    log_f = open(log_path, "w", encoding="utf-8")
    env = os.environ.copy()
    env["DB_PATH"] = str(db_path)
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT),
        env=env,
        stdout=log_f,
        stderr=subprocess.STDOUT,
    )
    client = Client(f"http://127.0.0.1:{port}")
    deadline = time.time() + 40
    while time.time() < deadline:
        if proc.poll() is not None:
            log_f.close()
            print(log_path.read_text(encoding="utf-8", errors="replace"))
            raise RuntimeError("uvicorn 进程提前退出")
        status, _ = client.get("/health")
        if status == 200:
            print(f"已自启 uvicorn：http://127.0.0.1:{port}（临时库 {db_path}）")
            return client, proc, log_path
        time.sleep(0.3)
    proc.kill()
    log_f.close()
    print(log_path.read_text(encoding="utf-8", errors="replace"))
    raise RuntimeError("等待 /health 就绪超时")


def register_cards(c: Client, prefix: str, holders: dict[str, str]) -> dict[str, str]:
    """holders: 卡后缀 -> 初始持有人；返回 完整卡号 -> 初始持有人。"""
    full = {f"{prefix}-{suffix}": holder for suffix, holder in holders.items()}
    for card_no, holder in full.items():
        status, body = c.post("/cards", {"card_no": card_no, "initial_holder": holder})
        check(f"登记卡号 {card_no}（初始持有人 {holder}）", status == 201, f"status={status} body={body}")
    return full


def exchange(c: Client, order_no: str, pa: str, ca: str, pb: str, cb: str,
             expect: int = 201) -> tuple[int, dict]:
    return c.post("/exchanges", {
        "order_no": order_no,
        "party_a": pa, "card_a": ca,
        "party_b": pb, "card_b": cb,
    })


def holder_map(c: Client, card_nos: list[str]) -> dict[str, str]:
    out = {}
    for card in card_nos:
        status, body = c.get(f"/cards/{urllib.parse.quote(card)}")
        assert status == 200, (card, status, body)
        out[card] = body["current_holder"]
    return out


def step_tuples(list_detail: dict) -> list[tuple[str, str, str]]:
    return [(s["from_party"], s["card_no"], s["to_party"]) for s in list_detail["steps"]]


def print_plan(title: str, lst: dict) -> None:
    print(f"\n  【{title}】清单号 {lst['list_no']} | 原单 {lst['original_order_no']} | "
          f"状态 {lst['status_label']} | 原单 {lst['original_count']} + 牵连 {lst['implicated_count']} | "
          f"还卡步骤 {lst['step_count']}")
    for order in lst["orders"]:
        tag = "原单" if order["kind"] == "original" else "牵连"
        ex = order["exchange"]
        print(f"    批次{order['position']} [{tag}] {order['order_no']} "
              f"({ex['party_a']}出{ex['card_a']} <-> {ex['party_b']}出{ex['card_b']})")
        for s in order["steps"]:
            print(f"        第{s['step_no']:>2}步  {s['instruction']}")


# ---------------------------------------------------------------------------
# 代管袋 / 领袋 辅助
# ---------------------------------------------------------------------------

def seal_bag(c: Client, member: str, card_nos: list[str], operator: str | None = None):
    body: dict = {"member": member, "card_nos": card_nos}
    if operator is not None:
        body["operator"] = operator
    return c.post("/bags/seal", body)


def claim_pickup(c: Client, code: str, via_path: bool = False):
    if via_path:
        return c.post(f"/pickups/{urllib.parse.quote(code)}/claim", {})
    # 交替使用两种单号字段，验证兼容
    field = "pickup_no" if code.startswith("PK-") else "order_no"
    return c.post("/pickups/claim", {field: code})


def unseal_bag(c: Client, bag_no: str, operator: str | None = "柜台·验袋员"):
    return c.post(f"/bags/{urllib.parse.quote(bag_no)}/unseal", {"operator": operator})


def pending_bags(c: Client) -> list[dict]:
    s, b = c.get("/bags/pending-unseal")
    assert s == 200, (s, b)
    return b.get("pending_unseal", [])


def find_pending(pending: list[dict], bag_no: str) -> dict | None:
    return next((x for x in pending if x["bag_no"] == bag_no), None)


def bag_claim_expect_void(c: Client, pk: str, tag: str) -> dict:
    s, b = claim_pickup(c, pk)
    ok = (
        s == 409
        and b.get("error", {}).get("details", {}).get("status") == "voided"
        and bool(b.get("error", {}).get("details", {}).get("turned_cards"))
    )
    check(f"{tag} 凭作废领袋单领取 -> 409 voided 且附转过手的卡", ok, f"status={s} body={b}")
    return b.get("error", {}).get("details", {})


# ---------------------------------------------------------------------------
# 场景 A：多手退回 + 无关新换卡可确认 + 重复确认幂等
# ---------------------------------------------------------------------------

def scenario_a(c: Client, run: str) -> None:
    section("场景 A：一张卡连换 3 手后退回原单；清单后新增【无关换卡】仍可确认；重复确认只退一次")
    p = f"A{run}"
    cards = register_cards(c, p, {
        "C1": "甲", "C2": "乙", "C3": "丙", "C4": "丁", "C5": "戊", "C6": "己",
    })
    c1, c2, c3, c4, c5, c6 = (f"{p}-{x}" for x in ("C1", "C2", "C3", "C4", "C5", "C6"))

    s, b = exchange(c, f"{p}-E1", "甲", c1, "乙", c2)
    check("A-E1 入账（甲 C1 ↔ 乙 C2）", s == 201, f"{s} {b}")
    s, b = exchange(c, f"{p}-E2", "乙", c1, "丙", c3)
    check("A-E2 入账（乙 现持 C1 ↔ 丙 C3）", s == 201, f"{s} {b}")
    s, b = exchange(c, f"{p}-E3", "丙", c1, "丁", c4)
    check("A-E3 入账（丙 现持 C1 ↔ 丁 C4）", s == 201, f"{s} {b}")

    hm = holder_map(c, [c1])
    check("三手后 C1 现持有人为 丁", hm[c1] == "丁", str(hm))

    s, lst = c.post("/return-lists", {"original_order_no": f"{p}-E1"})
    check("凭原单 A-E1 开退回清单 -> 201", s == 201, f"{s} {lst}")
    list_no = lst.get("list_no", "")
    check("清单只列原单+受牵连单：共 3 单（1 原 + 2 牵连）",
          lst.get("order_count") == 3 and lst.get("original_count") == 1
          and lst.get("implicated_count") == 2, str({k: lst.get(k) for k in ("order_count", "original_count", "implicated_count")}))
    check("清单按从新到旧排序：E3 -> E2 -> E1",
          [o["order_no"] for o in lst.get("orders", [])] == [f"{p}-E3", f"{p}-E2", f"{p}-E1"],
          str([o.get("order_no") for o in lst.get("orders", [])]))

    expected_steps = [
        ("丁", c1, "丙"), ("丙", c4, "丁"),
        ("丙", c1, "乙"), ("乙", c3, "丙"),
        ("乙", c1, "甲"), ("甲", c2, "乙"),
    ]
    check("6 条还卡指令的人物/卡号/方向与逆序推演完全一致",
          step_tuples(lst) == expected_steps,
          f"actual={step_tuples(lst)}\nexpected={expected_steps}")
    check("每条指令文案均为“谁 把 哪张卡 还给 谁”",
          all(f"{f} 把 {card} 还给 {t}" == txt
              for (f, card, t), txt in zip(expected_steps, [s["instruction"] for s in lst["steps"]])),
          str([s["instruction"] for s in lst["steps"]]))
    check("清单推演结果：C1..C4 全部回到初始持有人",
          lst.get("result_holders") == {c1: "甲", c2: "乙", c3: "丙", c4: "丁"},
          str(lst.get("result_holders")))
    print_plan("A 退回清单（确认前）", lst)

    # 出清单后照常登记一笔无关换卡（C5/C6 与闭包无涉）。
    s, b = exchange(c, f"{p}-E4", "戊", c5, "己", c6)
    check("清单开出后照常登记无关换卡 A-E4（戊 C5 ↔ 己 C6）", s == 201, f"{s} {b}")
    hm = holder_map(c, [c5, c6])
    check("无关换卡 A-E4 已入账：C5@己、C6@戊", hm == {c5: "己", c6: "戊"}, str(hm))

    s, conf = c.post(f"/return-lists/{list_no}/confirm", {})
    check("确认 A 清单 -> 200 且 scope_changed=false / applied=true",
          s == 200 and conf.get("scope_changed") is False and conf.get("applied") is True
          and conf.get("confirmed") is True, f"{s} {conf}")

    hm = holder_map(c, [c1, c2, c3, c4, c5, c6])
    expected_final = {c1: "甲", c2: "乙", c3: "丙", c4: "丁", c5: "己", c6: "戊"}
    check("确认后整份清单持卡人一次更新：C1..C4 还原，无关单 C5/C6 保持新换结果",
          hm == expected_final, f"actual={hm}\nexpected={expected_final}")

    for on, want_status, want_list in [
        (f"{p}-E1", "refunded", list_no),
        (f"{p}-E2", "refunded", list_no),
        (f"{p}-E3", "refunded", list_no),
        (f"{p}-E4", "posted", None),
    ]:
        s, o = c.get(f"/exchanges/{on}")
        ok = s == 200 and o.get("status") == want_status and (want_list is None or o.get("refund_list_no") == want_list)
        check(f"换卡单 {on} 状态={want_status}" + (f" 且归属清单 {list_no}" if want_list else ""),
              ok, f"{s} {o}")

    # 重复确认：只退一次。
    s, conf2 = c.post(f"/return-lists/{list_no}/confirm", {})
    check("重复确认已确认清单 -> 200 且 replayed=true / applied=false",
          s == 200 and conf2.get("replayed") is True and conf2.get("applied") is False, f"{s} {conf2}")
    hm2 = holder_map(c, [c1, c2, c3, c4, c5, c6])
    check("重复确认后持卡人不发生二次变动", hm2 == expected_final, str(hm2))
    s, o1 = c.get(f"/exchanges/{f'{p}-E1'}")
    check("重复确认后原单仍只标记一次退回（refund_list_no 不变）",
          o1.get("status") == "refunded" and o1.get("refund_list_no") == list_no, str(o1))
    s, ld = c.get(f"/return-lists/{list_no}")
    check("清单 confirm_count 已累计（证明重复请求到达但退回只执行一次）",
          s == 200 and ld.get("confirm_count", 0) >= 2, str(ld))


# ---------------------------------------------------------------------------
# 场景 B：确认前再换卡（波及范围扩大）-> 新清单、本次不入账 -> 确认新清单
# ---------------------------------------------------------------------------

def scenario_b(c: Client, run: str) -> None:
    section("场景 B：开清单后、确认前再发生一手波及 C1 的换卡；确认时出【新清单】且本次不入账")
    p = f"B{run}"
    register_cards(c, p, {"C1": "甲", "C2": "乙", "C3": "丙", "C4": "丁", "C5": "戊"})
    c1, c2, c3, c4, c5 = (f"{p}-{x}" for x in ("C1", "C2", "C3", "C4", "C5"))

    for on, pa, ca, pb, cb in [
        (f"{p}-E1", "甲", c1, "乙", c2),
        (f"{p}-E2", "乙", c1, "丙", c3),
        (f"{p}-E3", "丙", c1, "丁", c4),
    ]:
        s, b = exchange(c, on, pa, ca, pb, cb)
        check(f"B {on} 入账", s == 201, f"{s} {b}")

    s, lst1 = c.post("/return-lists", {"original_order_no": f"{p}-E1"})
    check("B 首份清单开出（闭包 E1/E2/E3）", s == 201 and lst1.get("order_count") == 3, f"{s} {lst1}")
    old_no = lst1["list_no"]
    print_plan("B 首份清单（开单时）", lst1)

    # 确认前再换一手：丁 把 C1 换给 戊，戊出 C5。C1 又多一手，闭包必须扩大。
    s, b = exchange(c, f"{p}-E4", "丁", c1, "戊", c5)
    check("确认前新增波及换卡 B-E4（丁 现持 C1 ↔ 戊 C5）", s == 201, f"{s} {b}")
    hm = holder_map(c, [c1, c5])
    check("B-E4 已正常入账：C1@戊、C5@丁（换卡照常登记）", hm == {c1: "戊", c5: "丁"}, str(hm))

    s, conf = c.post(f"/return-lists/{old_no}/confirm", {})
    check("确认旧清单 -> 200 且 scope_changed=true、confirmed=false、applied=false",
          s == 200 and conf.get("scope_changed") is True and conf.get("confirmed") is False
          and conf.get("applied") is False and bool(conf.get("new_list_no")), f"{s} {conf}")
    new_no = conf.get("new_list_no", "")
    new_lst = conf.get("list", {})
    check("新清单包含 4 单且顺序为 E4 -> E3 -> E2 -> E1",
          [o["order_no"] for o in new_lst.get("orders", [])] == [f"{p}-E4", f"{p}-E3", f"{p}-E2", f"{p}-E1"],
          str([o.get("order_no") for o in new_lst.get("orders", [])]))
    expected_first = ("戊", c1, "丁")
    check("新清单第一步是最新一手 E4 的反向：戊 把 C1 还给 丁",
          bool(new_lst.get("steps")) and step_tuples(new_lst)[0] == expected_first,
          str(step_tuples(new_lst)[:2]))
    check("新清单共 8 条还卡步骤", new_lst.get("step_count") == 8, str(new_lst.get("step_count")))
    print_plan("B 确认时给出的新清单", new_lst)

    # 关键：本次不入账——退回效果一个都不能发生，只有 E1..E4 正向换卡的状态。
    hm = holder_map(c, [c1, c2, c3, c4, c5])
    forward_state = {c1: "戊", c2: "甲", c3: "乙", c4: "丙", c5: "丁"}
    check("【本次不入账】持卡人仍停留在 E1..E4 全部正向办成后的状态",
          hm == forward_state, f"actual={hm}\nexpected={forward_state}")
    for on in (f"{p}-E1", f"{p}-E2", f"{p}-E3", f"{p}-E4"):
        s, o = c.get(f"/exchanges/{on}")
        check(f"新清单未确认前 {on} 仍为 posted", s == 200 and o.get("status") == "posted", str(o))
    s, old = c.get(f"/return-lists/{old_no}")
    check("旧清单已置 superseded 并指向新清单",
          s == 200 and old.get("status") == "superseded" and old.get("superseded_by") == new_no, str(old))

    # 确认新清单 -> 全链退回。
    s, conf2 = c.post(f"/return-lists/{new_no}/confirm", {})
    check("确认新清单 -> applied=true", s == 200 and conf2.get("applied") is True
          and conf2.get("scope_changed") is False, f"{s} {conf2}")
    hm = holder_map(c, [c1, c2, c3, c4, c5])
    initial_state = {c1: "甲", c2: "乙", c3: "丙", c4: "丁", c5: "戊"}
    check("新清单确认后 5 张卡全部还原到初始持有人（多手全链退回成功）",
          hm == initial_state, f"actual={hm}\nexpected={initial_state}")
    for on in (f"{p}-E1", f"{p}-E2", f"{p}-E3", f"{p}-E4"):
        s, o = c.get(f"/exchanges/{on}")
        check(f"{on} 标记 refunded 且归属新清单 {new_no}",
              o.get("status") == "refunded" and o.get("refund_list_no") == new_no, str(o))

    # 重复确认新清单幂等。
    s, conf3 = c.post(f"/return-lists/{new_no}/confirm", {})
    check("重复确认新清单 -> replayed=true", s == 200 and conf3.get("replayed") is True, f"{s} {conf3}")
    hm = holder_map(c, [c1, c2, c3, c4, c5])
    check("重复确认新清单后持有人仍为初始状态", hm == initial_state, str(hm))

    # 再确认旧清单应被拒绝并指明新清单。
    s, body = c.post(f"/return-lists/{old_no}/confirm", {})
    check("确认已被取代的旧清单 -> 409 并给出 superseded_by",
          s == 409 and body.get("error", {}).get("details", {}).get("superseded_by") == new_no,
          f"{s} {body}")


# ---------------------------------------------------------------------------
# 场景 C：入账核对与重复约束
# ---------------------------------------------------------------------------

def scenario_c(c: Client, run: str) -> None:
    section("场景 C：登记/入账校验（现持卡号核对、未登记卡、同人同卡、单号重复）")
    p = f"C{run}"
    register_cards(c, p, {"X1": "甲", "X2": "乙", "X3": "丙"})
    x1, x2, x3 = f"{p}-X1", f"{p}-X2", f"{p}-X3"

    s, b = c.post("/cards", {"card_no": x1, "initial_holder": "甲"})
    check("重复登记同一卡号 -> 409", s == 409, f"{s} {b}")

    s, b = exchange(c, f"{p}-E0", "甲", f"{p}-NOPE", "乙", x2)
    check("换卡使用未登记卡号 -> 400 且提示未登记",
          s == 400 and "未登记" in b.get("error", {}).get("message", ""), f"{s} {b}")

    s, b = exchange(c, f"{p}-E1", "甲", x1, "乙", x2)
    check("C-E1 正常入账", s == 201, f"{s} {b}")

    s, b = exchange(c, f"{p}-E2-BAD", "甲", x1, "丙", x3)
    check("申报人不是卡的现持有人（X1 实际在乙）-> 409 核对失败且给出 actual_holder",
          s == 409 and b.get("error", {}).get("details", {}).get("holder_mismatches", [{}])[0]
          .get("actual_holder") == "乙", f"{s} {b}")

    s, b = exchange(c, f"{p}-E3-SAME", "乙", x1, "乙", x2)
    check("双方为同一人 -> 400", s == 400, f"{s} {b}")

    s, b = exchange(c, f"{p}-E2", "乙", x1, "甲", x2)
    check("C-E2 合法换回（乙 X1 ↔ 甲 X2）-> 201", s == 201, f"{s} {b}")

    # 此刻 holdings 与 E1 之后再 E2 的状态一致，用 E1 的单号+内容重放触发单号唯一约束。
    s, b = exchange(c, f"{p}-E1", "甲", x1, "乙", x2)
    check("重复使用已存在换卡单号 -> 409", s == 409 and "已存在" in b.get("error", {}).get("message", ""), f"{s} {b}")

    s, b = c.get(f"/exchanges/{p}-E1")
    check("失败的重复提交没有改动 E1（仍为 posted）", s == 200 and b.get("status") == "posted", str(b))

    s, b = c.get(f"/cards/{x1}")
    check("卡详情接口含换卡历史", s == 200 and any(e["order_no"] == f"{p}-E2" for e in b.get("exchanges", [])),
          f"{s} {b}")


# ---------------------------------------------------------------------------
# 场景 D：分支交织闭包（6 单 / 6 卡），严格校验逆序序列
# ---------------------------------------------------------------------------

def scenario_d(c: Client, run: str) -> None:
    section("场景 D：分支交织多手链（6 单 6 卡，闭包全覆盖）验证还卡顺序")
    p = f"D{run}"
    register_cards(c, p, {f"C{i}": h for i, h in enumerate("甲乙丙丁戊己", start=1)})
    d = {f"C{i}": f"{p}-C{i}" for i in range(1, 7)}

    # 每笔的双方与卡都按当时现持状态精心构造（见实测报告中的账本行）。
    plan_orders = [
        (f"{p}-E1", "甲", d["C1"], "乙", d["C2"]),
        (f"{p}-E2", "乙", d["C1"], "丙", d["C3"]),
        (f"{p}-E3", "乙", d["C3"], "丁", d["C4"]),
        (f"{p}-E4", "丙", d["C1"], "戊", d["C5"]),
        (f"{p}-E5", "丁", d["C3"], "己", d["C6"]),
        (f"{p}-E6", "乙", d["C4"], "丙", d["C5"]),
    ]
    for on, pa, ca, pb, cb in plan_orders:
        s, b = exchange(c, on, pa, ca, pb, cb)
        check(f"D {on} 核对通过并入账", s == 201, f"{s} {b}")

    s, lst = c.post("/return-lists", {"original_order_no": f"{p}-E1"})
    check("D 闭包覆盖全部 6 单（1 原 + 5 牵连）",
          s == 201 and lst.get("order_count") == 6 and lst.get("implicated_count") == 5,
          f"{s} counts={lst.get('order_count')}/{lst.get('implicated_count')}")
    expected_order_seq = [f"{p}-E6", f"{p}-E5", f"{p}-E4", f"{p}-E3", f"{p}-E2", f"{p}-E1"]
    check("D 清单批次顺序 E6,E5,E4,E3,E2,E1（全局从新到旧）",
          [o["order_no"] for o in lst.get("orders", [])] == expected_order_seq,
          str([o.get("order_no") for o in lst.get("orders", [])]))
    expected_steps = [
        ("丙", d["C4"], "乙"), ("乙", d["C5"], "丙"),   # E6
        ("己", d["C3"], "丁"), ("丁", d["C6"], "己"),   # E5
        ("戊", d["C1"], "丙"), ("丙", d["C5"], "戊"),   # E4
        ("丁", d["C3"], "乙"), ("乙", d["C4"], "丁"),   # E3
        ("丙", d["C1"], "乙"), ("乙", d["C3"], "丙"),   # E2
        ("乙", d["C1"], "甲"), ("甲", d["C2"], "乙"),   # E1
    ]
    check("D 12 条还卡指令序列与逐手反向推演一致（顺序错则实际还不上卡）",
          step_tuples(lst) == expected_steps,
          f"actual={step_tuples(lst)}\nexpected={expected_steps}")
    print_plan("D 交织链退回清单", lst)

    s, conf = c.post(f"/return-lists/{lst['list_no']}/confirm", {})
    check("D 清单一次确认入账成功", s == 200 and conf.get("applied") is True, f"{s} {conf}")
    hm = holder_map(c, list(d.values()))
    initial = {card: h for card, h in zip(d.values(), "甲乙丙丁戊己")}
    check("D 确认后 6 张卡全部回到各自初始持有人", hm == initial, f"actual={hm}\nexpected={initial}")


# ---------------------------------------------------------------------------
# 场景 F：代管袋封袋 -> 领袋 -> 作废 -> 待拆查询 -> 拆袋 -> 重装（含幂等回执）
# ---------------------------------------------------------------------------

def scenario_f(c: Client, run: str) -> None:
    section("场景 F：会务员封袋发领袋单；两张核对任一不符整袋退回；首次领取放行、再扫只回原回执；"
            "换卡自动作废且换回不复活；待拆袋列转手卡；确认拆袋后才能重装")
    p = f"F{run}"
    register_cards(c, p, {
        "L1": "林岚", "L2": "林岚", "Z1": "周越", "Z2": "周越",
        "T1": "陈默", "T2": "陈默", "T3": "周越", "T4": "陈默",
    })
    l1, l2, z1, z2 = (f"{p}-{x}" for x in ("L1", "L2", "Z1", "Z2"))
    t1, t2, t3, t4 = (f"{p}-{x}" for x in ("T1", "T2", "T3", "T4"))

    # ---- F1：正常封袋，发出领袋单 ----
    s, seal = seal_bag(c, "林岚", [l1, l2], operator="会务员·小钱")
    check("F1 封袋 [L1,L2]（均归林岚、不在其他袋）-> 201 并发领袋单",
          s == 201 and seal.get("status") == "sealed" and seal.get("card_count") == 2
          and seal.get("pickup_order", {}).get("status") == "active"
          and str(seal.get("pickup_order", {}).get("pickup_no", "")).startswith("PK-"),
          f"{s} {seal}")
    bag1 = seal["bag_no"]
    pk1 = seal["pickup_order"]["pickup_no"]
    check("F1 封袋回传每张卡的封袋持有人快照且等于会员",
          {x["card_no"]: x["holder_at_seal"] for x in seal["cards"]} == {l1: "林岚", l2: "林岚"},
          str(seal.get("cards")))
    s, bd = c.get(f"/bags/{urllib.parse.quote(bag1)}")
    check("F1 GET /bags/{bag_no} 袋详情为 sealed", s == 200 and bd.get("status") == "sealed", f"{s} {bd}")
    s, pkdetail = c.get(f"/pickups/{urllib.parse.quote(pk1)}")
    check("F1 GET /pickups/{pk} 可查领袋单与袋", s == 200 and pkdetail["pickup_order"]["status"] == "active"
          and pkdetail["bag"]["bag_no"] == bag1, f"{s} {pkdetail}")
    s, bags_all = c.get("/bags")
    bags_before = len(bags_all)
    check("F1 GET /bags 列表含新袋", s == 200 and any(b["bag_no"] == bag1 for b in bags_all), f"{s}")

    # ---- F2：首次领取成功，出回执 ----
    s, claim = claim_pickup(c, pk1)  # 使用 order_no 字段
    check("F2 会员凭单首次领袋 -> 200 first_pickup=true / released=true",
          s == 200 and claim.get("first_pickup") is True and claim.get("released") is True
          and bool(claim.get("receipt", {}).get("receipt_no", "").startswith("RC-")),
          f"{s} {claim}")
    rc1 = claim["receipt"]["receipt_no"]
    check("F2 回执内容：回执号/领袋单/袋/会员/2 张卡/领取时间齐全",
          claim["receipt"].get("pickup_no") == pk1 and claim["receipt"].get("bag_no") == bag1
          and claim["receipt"].get("member") == "林岚" and claim["receipt"].get("card_count") == 2
          and {x["card_no"] for x in claim["receipt"]["cards"]} == {l1, l2}
          and bool(claim["receipt"].get("picked_at")), str(claim.get("receipt")))
    s, bd = c.get(f"/bags/{urllib.parse.quote(bag1)}")
    check("F2 领取后袋状态 picked_up、领袋单 picked、回执号落库",
          s == 200 and bd.get("status") == "picked_up"
          and bd["pickup_order"]["status"] == "picked"
          and bd["pickup_order"]["receipt_no"] == rc1 and bool(bd.get("picked_up_at")), f"{s} {bd}")

    # ---- F3：再扫原单只回原领取回执（两种单号字段/路径都试）----
    s, replay = claim_pickup(c, pk1, via_path=True)
    check("F3 再扫原单（路径式）-> 200 replayed=true / first_pickup=false 且回执号与首次完全相同",
          s == 200 and replay.get("replayed") is True and replay.get("first_pickup") is False
          and replay["receipt"]["receipt_no"] == rc1
          and replay["receipt"].get("picked_at") == claim["receipt"].get("picked_at"),
          f"{s} {replay}")
    s, replay2 = claim_pickup(c, pk1)  # order_no 字段再来一次
    check("F3 第三次扫原单仍只回放同一回执，不产生新回执",
          s == 200 and replay2.get("replayed") is True and replay2["receipt"]["receipt_no"] == rc1,
          f"{s} {replay2}")
    s, pkdetail = c.get(f"/pickups/{urllib.parse.quote(pk1)}")
    check("F3 重复扫码后领袋单 picked_at 不被刷新、无重复领取",
          s == 200 and pkdetail["pickup_order"]["status"] == "picked"
          and pkdetail["pickup_order"]["receipt_no"] == rc1, f"{s} {pkdetail}")

    # ---- F4：封袋核对失败：持有人不符 / 在其他袋 / 未登记 / 重复卡 ----
    s, rej = seal_bag(c, "林岚", [l1, z1])  # l1 虽已领走但持有人仍林岚；z1 是周越的
    check("F4 给林岚封 [L1(林岚), Z1(周越)] -> 409 整袋退回，1 条 holder_mismatch 且回传 actual_holder",
          s == 409 and rej.get("error", {}).get("details", {}).get("seal_rejected") is True
          and rej["error"]["details"]["rejection_count"] == 1
          and rej["error"]["details"]["rejections"][0]["reason"] == "holder_mismatch"
          and rej["error"]["details"]["rejections"][0]["actual_holder"] == "周越",
          f"{s} {rej}")

    s, seal_a = seal_bag(c, "陈默", [t1, t2], operator="会务员·小钱")
    check("F4 陈默正常封袋 A（T1,T2）-> 201", s == 201 and seal_a.get("status") == "sealed", f"{s} {seal_a}")
    bag_a = seal_a["bag_no"]
    pk_a = seal_a["pickup_order"]["pickup_no"]

    s, rej2 = seal_bag(c, "陈默", [t1])  # T1 在袋 A 中
    d2 = rej2.get("error", {}).get("details", {})
    check("F4 把已在柜台袋 A 的 T1 再封进新袋 -> 409 in_other_bag 并指明原袋/领袋单",
          s == 409 and d2.get("rejections", [{}])[0].get("reason") == "in_other_bag"
          and d2["rejections"][0].get("bag_no") == bag_a
          and d2["rejections"][0].get("pickup_no") == pk_a, f"{s} {rej2}")

    s, rej3 = seal_bag(c, "陈默", [t2, t3])  # T2 在袋 A；T3 持有人是周越
    reasons3 = sorted(r["reason"] for r in rej3.get("error", {}).get("details", {}).get("rejections", []))
    check("F4 一张在别的袋 + 一张持有人不符 -> 409 且两条不符一次性全部列出、整袋退回",
          s == 409 and reasons3 == ["holder_mismatch", "in_other_bag"]
          and rej3["error"]["details"]["rejection_count"] == 2, f"{s} {rej3}")

    s, rej4 = seal_bag(c, "陈默", [f"{p}-NOT-REGISTERED"])
    check("F4 封入未登记卡号 -> 409 card_not_registered",
          s == 409 and rej4.get("error", {}).get("details", {}).get("rejections", [{}])[0]
          .get("reason") == "card_not_registered", f"{s} {rej4}")

    s, rej5 = c.post("/bags/seal", {"member": "陈默", "card_nos": [t1, t1]})
    check("F4 同一请求重复装同一张卡 -> 422（Pydantic 清洗拦截）", s == 422, f"{s} {rej5}")

    s, bags_after_reject = c.get("/bags")
    check("F4 所有失败封袋均未生成新袋（快照后仅成功封了袋 A，袋数 +1）",
          s == 200 and len(bags_after_reject) == bags_before + 1
          and any(b["bag_no"] == bag_a for b in bags_after_reject),
          f"before={bags_before} after={len(bags_after_reject)}")

    # ---- F5：袋内卡随换卡入账换手 -> 领袋单自动作废；换回也不复活 ----
    s, ex1 = exchange(c, f"{p}-FEX1", "陈默", t1, "周越", t3)
    check("F5 换卡 FEX1（陈默 现持 T1 ↔ 周越 T3）正常入账", s == 201, f"{s} {ex1}")
    hm = holder_map(c, [t1, t3])
    check("F5 FEX1 后 T1@周越、T3@陈默", hm == {t1: "周越", t3: "陈默"}, str(hm))

    s, bd_a = c.get(f"/bags/{urllib.parse.quote(bag_a)}")
    check("F5 入账同事务联动：袋 A 置 void、领袋单 pkA 置 voided 并记录触发单号",
          s == 200 and bd_a.get("status") == "void"
          and bd_a["pickup_order"]["status"] == "voided"
          and bd_a["pickup_order"]["void_ref_type"] == "exchange"
          and bd_a["pickup_order"]["void_ref_no"] == f"{p}-FEX1", f"{s} {bd_a}")
    turnover_events = [e for e in bd_a.get("events", []) if e["event_type"] == "turnover"]
    check("F5 袋流水含 T1 的 turnover（陈默→周越）与 voided 事件",
          any(e.get("card_no") == t1 and e.get("from_holder") == "陈默" and e.get("to_holder") == "周越"
              and e.get("ref_no") == f"{p}-FEX1" for e in turnover_events)
          and any(e["event_type"] == "voided" for e in bd_a.get("events", [])),
          str(bd_a.get("events")))

    void_detail = bag_claim_expect_void(c, pk_a, "F5 换卡后")
    turned_now = {x["card_no"]: x for x in void_detail.get("turned_cards", [])}
    check("F5 作废拒绝明细列出转过手的 T1 及其现持有人（周越）",
          t1 in turned_now and turned_now[t1]["current_holder"] == "周越", str(void_detail))

    # 后来换回：周越 T1 ↔ 陈默 T3（按当前现持构造，合法）
    s, ex2 = exchange(c, f"{p}-FEX2", "周越", t1, "陈默", t3)
    check("F5 合法换回 FEX2（周越 T1 ↔ 陈默 T3）入账", s == 201, f"{s} {ex2}")
    hm = holder_map(c, [t1, t3])
    check("F5 换回后 T1 重新回到陈默名下", hm == {t1: "陈默", t3: "周越"}, str(hm))

    s, bd_a2 = c.get(f"/bags/{urllib.parse.quote(bag_a)}")
    check("F5 第二次入账追加一条 turnover（周越→陈默），袋仍为 void、单仍 voided（不复活）",
          s == 200 and bd_a2.get("status") == "void" and bd_a2["pickup_order"]["status"] == "voided"
          and len([e for e in bd_a2["events"] if e["event_type"] == "turnover" and e.get("card_no") == t1]) == 2,
          f"{s} {bd_a2}")
    bag_claim_expect_void(c, pk_a, "F5 换回后（仍不可领）")

    # ---- F6：待拆袋查询：列出转过手的卡和现持有人（含“换回”的卡）----
    pending = pending_bags(c)
    pa = find_pending(pending, bag_a)
    check("F6 GET /bags/pending-unseal 包含作废袋 A", pa is not None, str([x["bag_no"] for x in pending]))
    if pa:
        tc = {x["card_no"]: x for x in pa["turned_cards"]}
        check("F6 待拆袋 A 的转手卡清单只含 T1（T2 未转手），且现持有人=陈默（已换回）",
              set(tc.keys()) == {t1} and tc[t1]["current_holder"] == "陈默"
              and tc[t1].get("swapped_back") is True and tc[t1]["turnover_count"] == 2,
              str(pa))
        chain = [(x["from_holder"], x["to_holder"], x["ref_no"]) for x in tc[t1]["turnovers"]]
        check("F6 转手链完整：陈默→周越(FEX1)→陈默(FEX2)",
              chain == [("陈默", "周越", f"{p}-FEX1"), ("周越", "陈默", f"{p}-FEX2")], str(chain))

    # ---- F7：拆袋前卡仍被占用；确认拆袋后才能重新装袋 ----
    s, reseal_block = seal_bag(c, "陈默", [t1])
    check("F7 拆袋前用作废袋 A 里的 T1 重新装袋 -> 仍 409 in_other_bag",
          s == 409 and reseal_block["error"]["details"]["rejections"][0]["reason"] == "in_other_bag"
          and reseal_block["error"]["details"]["rejections"][0]["bag_no"] == bag_a,
          f"{s} {reseal_block}")

    s, unseal = unseal_bag(c, bag_a)
    check("F7 柜台确认拆袋 A -> 200 unsealed=true / replayed=false / 袋状态 unsealed",
          s == 200 and unseal.get("unsealed") is True and unseal.get("replayed") is False
          and unseal["bag"]["status"] == "unsealed", f"{s} {unseal}")
    s, unseal2 = unseal_bag(c, bag_a)
    check("F7 重复确认拆袋 -> 200 幂等回放 replayed=true",
          s == 200 and unseal2.get("replayed") is True and unseal2["bag"]["status"] == "unsealed", f"{s} {unseal2}")
    pending_after = pending_bags(c)
    check("F7 拆袋后待拆列表不再含袋 A", find_pending(pending_after, bag_a) is None,
          str([x["bag_no"] for x in pending_after]))

    s, reseal_ok = seal_bag(c, "陈默", [t1, t2], operator="会务员·小钱")
    check("F7 拆袋后 T1/T2 可重新装袋 -> 201 新袋 C + 新领袋单",
          s == 201 and reseal_ok.get("status") == "sealed"
          and reseal_ok["bag_no"] != bag_a
          and reseal_ok["pickup_order"]["pickup_no"] != pk_a, f"{s} {reseal_ok}")
    bag_c = reseal_ok["bag_no"]
    pk_c = reseal_ok["pickup_order"]["pickup_no"]
    s, claim_c = claim_pickup(c, pk_c)
    check("F7 新领袋单首次领取成功", s == 200 and claim_c.get("first_pickup") is True
          and claim_c["receipt"]["card_count"] == 2, f"{s} {claim_c}")
    s, claim_c2 = claim_pickup(c, bag_c)  # 直接扫袋号也应能回放原回执
    check("F7 用袋号扫原单同样只回原回执",
          s == 200 and claim_c2.get("replayed") is True
          and claim_c2["receipt"]["receipt_no"] == claim_c["receipt"]["receipt_no"], f"{s} {claim_c2}")

    # 对 sealed 的袋调用拆袋应被拒；对不存在的袋 404；领不存在的单 404
    s, seal_d = seal_bag(c, "陈默", [t4])  # T4 初始/当前持有人均为陈默
    check("F8 为陈默封 T4 成功（用于拆袋状态校验）", s == 201, f"{s} {seal_d}")
    bag_d = seal_d["bag_no"]
    s, bad_unseal = unseal_bag(c, bag_d)
    check("F8 对仍 sealed 的有效袋确认拆袋 -> 409 且 allowed_status=void",
          s == 409 and bad_unseal.get("error", {}).get("details", {}).get("allowed_status") == "void",
          f"{s} {bad_unseal}")
    s, missing_unseal = unseal_bag(c, "BAG-NO-SUCH")
    check("F8 拆不存在的袋 -> 404", s == 404, f"{s} {missing_unseal}")
    s, missing_claim = claim_pickup(c, "PK-NO-SUCH")
    check("F8 领不存在的领袋单 -> 404", s == 404, f"{s} {missing_claim}")
    s, bad_claim_body = c.post("/pickups/claim", {})
    check("F8 领袋请求两个单号字段都为空 -> 400", s == 400, f"{s} {bad_claim_body}")

    # 卡详情带出当前袋占用（bag_membership）
    s, card_t4 = c.get(f"/cards/{urllib.parse.quote(t4)}")
    check("F8 GET /cards/{t4} 带 bag_membership 指向 sealed 袋 D",
          s == 200 and card_t4.get("bag_membership", {}).get("bag_no") == bag_d
          and card_t4["bag_membership"]["status"] == "sealed", f"{s} {card_t4.get('bag_membership')}")
    s, card_l1 = c.get(f"/cards/{urllib.parse.quote(l1)}")
    check("F8 已领走袋中的卡 bag_membership=null（不再占用柜台袋）",
          s == 200 and card_l1.get("bag_membership") is None, f"{s} {card_l1.get('bag_membership')}")

    # ---- F9：兼容性别名（cards 字段 / /bags/pending / /bags/{bag}/claim / /bags/{bag}/open）----
    al1 = f"{p}-AL1"
    s, reg_al = c.post("/cards", {"card_no": al1, "initial_holder": "别名会员"})
    check("F9 别名样例卡登记成功", s == 201, f"{s} {reg_al}")
    s, seal_alias = c.post("/bags/seal", {"member": "别名会员", "cards": [al1], "operator": "别名"})
    check("F9 封袋接受 cards 别名字段（等价 card_nos）-> 201",
          s == 201 and seal_alias.get("status") == "sealed"
          and seal_alias["pickup_order"]["pickup_no"].startswith("PK-"), f"{s} {seal_alias}")
    bag_alias = seal_alias["bag_no"]
    s, pending_alias = c.get("/bags/pending")
    check("F9 GET /bags/pending 短路径别名与 /bags/pending-unseal 同形（未被 {bag_no} 吞掉）",
          s == 200 and isinstance(pending_alias, dict) and "pending_unseal" in pending_alias,
          f"{s} {pending_alias}")
    s, claim_alias = c.post(f"/bags/{urllib.parse.quote(bag_alias)}/claim", {})
    check("F9 POST /bags/{bag_no}/claim 袋号领袋别名 -> 200 首次领取",
          s == 200 and claim_alias.get("first_pickup") is True
          and claim_alias["receipt"]["bag_no"] == bag_alias, f"{s} {claim_alias}")
    s, open_alias = c.post(f"/bags/{urllib.parse.quote(bag_a)}/open", {"operator": "别名拆袋"})
    check("F9 POST /bags/{bag_no}/open 拆袋别名对已拆袋 A 幂等回放 -> 200 replayed=true",
          s == 200 and open_alias.get("replayed") is True and open_alias["bag"]["status"] == "unsealed",
          f"{s} {open_alias}")
    s, open_missing = c.post("/bags/BAG-NO-SUCH/open", {})
    check("F9 /open 别名对不存在的袋 -> 404", s == 404, f"{s} {open_missing}")

    # ---- F10：集合根 POST /bags 与更短的领取动作别名 ----
    al2 = f"{p}-AL2"
    s, reg_al2 = c.post("/cards", {"card_no": al2, "initial_holder": "路径别名会员"})
    check("F10 根路径别名样例卡登记成功", s == 201, f"{s} {reg_al2}")
    s, seal_root = c.post("/bags", {"member": "路径别名会员", "card_nos": [al2]})
    check("F10 POST /bags 集合根即封袋接口 -> 201 发领袋单",
          s == 201 and seal_root.get("status") == "sealed"
          and seal_root.get("pickup_order", {}).get("pickup_no", "").startswith("PK-"),
          f"{s} {seal_root}")
    bag_root = seal_root["bag_no"]
    s, pick_bag_alias = c.post(f"/bags/{urllib.parse.quote(bag_root)}/pickup", {})
    check("F10 POST /bags/{bag_no}/pickup 别名首次领取 -> 200",
          s == 200 and pick_bag_alias.get("first_pickup") is True
          and pick_bag_alias["receipt"]["bag_no"] == bag_root, f"{s} {pick_bag_alias}")

    al3 = f"{p}-AL3"
    s, reg_al3 = c.post("/cards", {"card_no": al3, "initial_holder": "短路径会员"})
    check("F10 短路径别名样例卡登记成功", s == 201, f"{s} {reg_al3}")
    s, seal_short = seal_bag(c, "短路径会员", [al3])
    pk_short = seal_short["pickup_order"]["pickup_no"]
    s, pick_short = c.post(f"/pickups/{urllib.parse.quote(pk_short)}", {})
    check("F10 POST /pickups/{pickup_no} 短动作别名首次领取 -> 200（与 GET 同路径不同方法）",
          s == 200 and pick_short.get("first_pickup") is True
          and pick_short["receipt"]["pickup_no"] == pk_short, f"{s} {pick_short}")
    s, get_short = c.get(f"/pickups/{urllib.parse.quote(pk_short)}")
    check("F10 GET /pickups/{pickup_no} 仍为查询详情（方法分流未被 POST 别名影响）",
          s == 200 and get_short["pickup_order"]["status"] == "picked", f"{s} {get_short}")


# ---------------------------------------------------------------------------
# 场景 G：退回联动作废 + 并发竞速（领取 vs 换卡；并发双扫）
# ---------------------------------------------------------------------------

def scenario_g(c: Client, run: str) -> None:
    section("场景 G：退回确认入账同样作废袋单；领取与换卡/并发扫码竞速——先办成的为准、首次唯一放行")
    p = f"G{run}"

    # ---- G1：退回确认（一次入账）导致袋内卡换手 -> 作废 -> 拆袋 -> 按新持有人重装 ----
    register_cards(c, p, {"R1": "苏晴", "R2": "何川"})
    r1, r2 = f"{p}-R1", f"{p}-R2"
    s, ex = exchange(c, f"{p}-GRE1", "苏晴", r1, "何川", r2)
    check("G1 换卡 GRE1 入账（苏晴 R1 ↔ 何川 R2）", s == 201, f"{s} {ex}")
    s, rl = c.post("/return-lists", {"original_order_no": f"{p}-GRE1"})
    check("G1 凭 GRE1 开退回清单", s == 201 and rl.get("order_count") == 1, f"{s} {rl}")
    rl_no = rl["list_no"]

    s, bag_g = seal_bag(c, "苏晴", [r2])  # GRE1 后 R2 的现持有人是苏晴
    check("G1 退回确认前为苏晴封袋 [R2]（R2 现持苏晴）-> 201", s == 201, f"{s} {bag_g}")
    bg = bag_g["bag_no"]
    pg = bag_g["pickup_order"]["pickup_no"]

    s, conf = c.post(f"/return-lists/{rl_no}/confirm", {})
    check("G1 退回清单确认入账 applied=true（换卡/退回照常入账）",
          s == 200 and conf.get("applied") is True, f"{s} {conf}")
    hm = holder_map(c, [r1, r2])
    check("G1 退回后 R1@苏晴、R2@何川（账目还原）", hm == {r1: "苏晴", r2: "何川"}, str(hm))

    s, bd = c.get(f"/bags/{urllib.parse.quote(bg)}")
    check("G1 退回入账同事务作废袋 G：void/voided，触发来源为 return_list 且单号=清单号",
          s == 200 and bd.get("status") == "void"
          and bd["pickup_order"]["status"] == "voided"
          and bd["pickup_order"]["void_ref_type"] == "return_list"
          and bd["pickup_order"]["void_ref_no"] == rl_no, f"{s} {bd}")
    pending = pending_bags(c)
    pg_pending = find_pending(pending, bg)
    check("G1 待拆列表含袋 G，转手卡 R2 现持有人=何川",
          pg_pending is not None
          and {x["card_no"]: x["current_holder"] for x in pg_pending["turned_cards"]} == {r2: "何川"},
          str(pg_pending))
    bag_claim_expect_void(c, pg, "G1 退回作废后")
    s, u = unseal_bag(c, bg)
    check("G1 确认拆袋 G 成功", s == 200 and u.get("unsealed") is True, f"{s} {u}")
    s, reseal = seal_bag(c, "何川", [r2])  # R2 现在归何川
    check("G1 拆袋后按现持有人何川重新封袋 [R2] -> 201", s == 201 and reseal.get("status") == "sealed",
          f"{s} {reseal}")
    s, claim_new = claim_pickup(c, reseal["pickup_order"]["pickup_no"])
    check("G1 新袋首次领取成功（退回链路与袋链路交织后状态一致）",
          s == 200 and claim_new.get("first_pickup") is True, f"{s} {claim_new}")

    # ---- G2：领取 vs 换卡 并发竞速，多轮，每轮断言状态自洽 ----
    rounds = 8
    claim_wins = 0
    exchange_wins = 0
    for i in range(1, rounds + 1):
        ka = f"{p}-K{i}A"
        kb = f"{p}-K{i}B"
        member = f"赛员{i}"
        rival = f"赛手{i}"
        register_cards(c, p, {f"K{i}A": member, f"K{i}B": rival})
        s, sb = seal_bag(c, member, [ka])
        assert s == 201, (i, s, sb)
        race_bag = sb["bag_no"]
        race_pk = sb["pickup_order"]["pickup_no"]
        ex_no = f"{p}-RACE-E{i}"

        outcomes: dict[str, tuple[int, dict]] = {}
        barrier = threading.Barrier(2)

        def do_claim() -> None:
            barrier.wait()
            outcomes["claim"] = claim_pickup(c, race_pk)

        def do_exchange() -> None:
            barrier.wait()
            outcomes["exchange"] = exchange(c, ex_no, member, ka, rival, kb)

        t1 = threading.Thread(target=do_claim)
        t2 = threading.Thread(target=do_exchange)
        t1.start(); t2.start(); t1.join(timeout=30); t2.join(timeout=30)
        assert not t1.is_alive() and not t2.is_alive(), f"round {i} threads hung"

        cs, cb = outcomes["claim"]
        es, eb = outcomes["exchange"]
        coherent = False
        winner = "?"
        if cs == 200 and cb.get("first_pickup") is True and es == 201:
            # 领取先办成：袋已领走；换卡随后照常入账（领取不改持有人，核对仍通过）。
            winner = "claim"
            claim_wins += 1
            s1, b1 = c.get(f"/bags/{urllib.parse.quote(race_bag)}")
            s2, b2 = c.get(f"/pickups/{urllib.parse.quote(race_pk)}")
            hm = holder_map(c, [ka])
            coherent = (
                s1 == 200 and b1.get("status") == "picked_up"
                and s2 == 200 and b2["pickup_order"]["status"] == "picked"
                and hm[ka] == rival
                and eb.get("order_no") == ex_no
            )
        elif cs == 409 and cb.get("error", {}).get("details", {}).get("status") == "voided" and es == 201:
            # 换卡先办成：入账同事务作废袋单；领取被拒。
            winner = "exchange"
            exchange_wins += 1
            s1, b1 = c.get(f"/bags/{urllib.parse.quote(race_bag)}")
            s2, b2 = c.get(f"/pickups/{urllib.parse.quote(race_pk)}")
            hm = holder_map(c, [ka])
            pend = find_pending(pending_bags(c), race_bag)
            coherent = (
                s1 == 200 and b1.get("status") == "void"
                and s2 == 200 and b2["pickup_order"]["status"] == "voided"
                and hm[ka] == rival and pend is not None
                and any(x["card_no"] == ka and x["current_holder"] == rival for x in pend["turned_cards"])
            )
        check(f"G2 竞速第 {i} 轮（{winner} 先办成）结果自洽：claim={cs} exchange={es}",
              coherent, f"claim={cs} {cb} | exchange={es} {eb}")
    print(f"\n  [G2 竞速分布] 领取先成 {claim_wins} 轮，换卡先成 {exchange_wins} 轮（共 {rounds} 轮）")
    check("G2 竞速 8 轮全部得到“先办成者为准”的唯一自洽终态（无 5xx/ transport 错误）",
          claim_wins + exchange_wins == rounds, f"claim_wins={claim_wins} exchange_wins={exchange_wins}")

    # ---- G3：同一领袋单并发双扫：恰好一次首次放行，另一次回放同一回执 ----
    d1 = f"{p}-D1"
    d2 = f"{p}-D2"
    register_cards(c, p, {"D1": "双扫会员", "D2": "双扫会员"})
    s, sd = seal_bag(c, "双扫会员", [d1, d2])
    check("G3 双扫样例封袋成功", s == 201, f"{s} {sd}")
    d_pk = sd["pickup_order"]["pickup_no"]
    d_bag = sd["bag_no"]
    dual: list[tuple[int, dict]] = []
    barrier3 = threading.Barrier(2)

    def dual_claim() -> None:
        barrier3.wait()
        dual.append(claim_pickup(c, d_pk))

    th = [threading.Thread(target=dual_claim) for _ in range(2)]
    for t in th:
        t.start()
    for t in th:
        t.join(timeout=30)
    assert len(dual) == 2, dual
    codes = [(st, body.get("first_pickup"), body.get("replayed"),
              (body.get("receipt") or {}).get("receipt_no")) for st, body in dual]
    firsts = [x for x in codes if x[1] is True]
    replays = [x for x in codes if x[2] is True]
    receipt_nos = {x[3] for x in codes if x[3]}
    check("G3 并发双扫均 HTTP 200，且恰好 1 次 first_pickup、1 次 replayed",
          all(st == 200 for st, *_ in codes) and len(firsts) == 1 and len(replays) == 1,
          str(codes))
    check("G3 两次返回的领取回执号完全相同（原回执唯一）", len(receipt_nos) == 1, str(receipt_nos))
    s, bd = c.get(f"/bags/{urllib.parse.quote(d_bag)}")
    check("G3 终态袋 picked_up / 领袋单 picked，回执号即并发胜出回执",
          s == 200 and bd.get("status") == "picked_up"
          and bd["pickup_order"]["status"] == "picked"
          and bd["pickup_order"]["receipt_no"] in receipt_nos, f"{s} {bd}")
    s, again = claim_pickup(c, d_pk)
    check("G3 并发结束后再扫仍只回放同一回执",
          s == 200 and again.get("replayed") is True
          and again["receipt"]["receipt_no"] == next(iter(receipt_nos)), f"{s} {again}")


# ---------------------------------------------------------------------------
# 文档与元数据
# ---------------------------------------------------------------------------

def scenario_docs(c: Client) -> None:
    section("场景 E：/docs Swagger UI 与 OpenAPI 可达")
    # 用裸 urllib 取 HTML（Client.call 也能取，但这里直接检查内容）。
    base = c.base
    try:
        with urllib.request.urlopen(base + "/docs", timeout=10) as resp:
            html = resp.read().decode("utf-8", errors="replace")
            check("GET /docs -> 200 且为 Swagger UI 页面",
                  resp.status == 200 and "swagger" in html.lower(), f"status={resp.status}")
        with urllib.request.urlopen(base + "/openapi.json", timeout=10) as resp:
            spec = json.loads(resp.read().decode("utf-8"))
        paths = set(spec.get("paths", {}).keys())
        for path in (
            "/cards", "/exchanges", "/return-lists",
            "/return-lists/{list_no}", "/return-lists/{list_no}/confirm",
            "/bags/seal", "/bags", "/bags/pending-unseal", "/bags/{bag_no}",
            "/bags/{bag_no}/unseal", "/pickups/claim", "/pickups/{pickup_no}/claim",
            "/pickups", "/pickups/{pickup_no}",
        ):
            check(f"OpenAPI 包含路径 {path}", path in paths, str(sorted(paths)))
    except Exception as exc:  # noqa: BLE001
        check("/docs 与 /openapi.json 可访问", False, repr(exc))


def main() -> int:
    run = time.strftime("%m%d%H%M%S") + "-" + uuid.uuid4().hex[:4]
    print(f"集卡换卡退回系统 E2E 实测  RUN={run}")
    client, proc, log_path = start_server_if_needed()

    try:
        scenario_docs(client)
        scenario_a(client, run)
        scenario_b(client, run)
        scenario_c(client, run)
        scenario_d(client, run)
        scenario_f(client, run)
        scenario_g(client, run)
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()

    print("\n" + "#" * 78)
    print(f"实测结果：{PASS} 项通过，{FAIL} 项失败")
    if FAIL:
        print("失败项：")
        for item in FAILURES:
            print("  - " + item)
        if log_path is not None:
            print(f"\n--- uvicorn 日志尾部（{log_path}）---")
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            print("\n".join(lines[-40:]))
        return 1
    print("全部断言通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
