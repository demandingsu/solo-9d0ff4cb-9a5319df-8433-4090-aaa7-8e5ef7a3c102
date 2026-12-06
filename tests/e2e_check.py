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
  E. /docs 与 /openapi.json 可访问。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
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
        for path in ("/cards", "/exchanges", "/return-lists",
                     "/return-lists/{list_no}", "/return-lists/{list_no}/confirm"):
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
