"""核心业务逻辑：换卡入账、退回闭包、还卡顺序、确认与幂等。

规则（对应需求）
----------------
1. 登记卡号与初始持有人；换卡单为“两人各出一张卡”，登记时按双方
   **当前**持有的卡号核对，全部相符才在一个事务内入账并交换持卡人。
2. 凭原单号开退回清单：从原单出发，对清单内每一笔换卡的两张卡，把
   “在该单之后办成且尚未退”的换卡单全部拉入（前向传递闭包）。
   清单只含原单与受牵连单。
3. 还卡顺序按换卡序号 **从新到旧** 反向执行：每笔单生成两条反向
   还卡指令（接收方把卡还给原交出方）。开清单时会用一份持有人推演
   做可执行性校验，保证每条指令的还卡人当时确实持有该卡。
4. 清单开出后换卡照常登记。确认时在事务内重算闭包并与清单快照
   ``scope_key`` 比对：范围变化则落一份新清单（旧清单置 superseded），
   本次绝不入账；范围未变才在同一事务里逐指令核对、更新整份清单涉及
   的全部持卡人、把相关换卡单标记 refunded、清单置 confirmed。
5. 已 confirmed 的清单重复确认只增加确认计数并回放原结果，不再次退回。
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from .schemas import ExchangeCreate


class DomainError(Exception):
    """业务校验错误；``status_code`` 决定 HTTP 状态。"""

    def __init__(self, message: str, status_code: int = 400, details: Any = None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.details = details


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """显式写事务：BEGIN IMMEDIATE 立即拿写锁，异常回滚。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def now_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def new_list_no() -> str:
    return "RL-" + datetime.now().strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:6].upper()


# ---------------------------------------------------------------------------
# 卡号 / 持卡人
# ---------------------------------------------------------------------------

def register_card(conn: sqlite3.Connection, card_no: str, initial_holder: str) -> dict[str, Any]:
    card_no, initial_holder = card_no.strip(), initial_holder.strip()
    if not card_no or not initial_holder:
        raise DomainError("卡号与初始持有人均不能为空")
    exists = conn.execute("SELECT 1 FROM cards WHERE card_no=?", (card_no,)).fetchone()
    if exists:
        raise DomainError(f"卡号 {card_no} 已登记", 409, {"card_no": card_no})
    conn.execute(
        "INSERT INTO cards(card_no, initial_holder, current_holder) VALUES (?, ?, ?)",
        (card_no, initial_holder, initial_holder),
    )
    return get_card(conn, card_no)


def get_card(conn: sqlite3.Connection, card_no: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM cards WHERE card_no=?", (card_no,)).fetchone()
    if row is None:
        raise DomainError(f"卡号 {card_no} 不存在", 404, {"card_no": card_no})
    return dict(row)


def list_cards(conn: sqlite3.Connection, holder: str | None = None) -> list[dict[str, Any]]:
    if holder:
        rows = conn.execute(
            "SELECT * FROM cards WHERE current_holder=? ORDER BY card_no", (holder.strip(),)
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM cards ORDER BY card_no").fetchall()
    return [dict(r) for r in rows]


def card_history(conn: sqlite3.Connection, card_no: str) -> dict[str, Any]:
    card = get_card(conn, card_no)
    rows = conn.execute(
        """
        SELECT * FROM exchanges
        WHERE card_a = ? OR card_b = ?
        ORDER BY seq
        """,
        (card_no, card_no),
    ).fetchall()
    card["exchanges"] = [dict(r) for r in rows]
    # 代管袋占用情况（sealed/void 袋中的卡仍在柜台占用；已领走/已拆袋为 None）。
    from .bag_domain import current_bag_membership

    card["bag_membership"] = current_bag_membership(conn, card_no)
    return card


# ---------------------------------------------------------------------------
# 换卡单：核对现持卡号后入账
# ---------------------------------------------------------------------------

def register_exchange(conn: sqlite3.Connection, data: ExchangeCreate) -> dict[str, Any]:
    party_a = data.party_a.strip()
    card_a = data.card_a.strip()
    party_b = data.party_b.strip()
    card_b = data.card_b.strip()

    if party_a == party_b:
        raise DomainError("换卡双方必须是两个不同的持有人", 400, {"party_a": party_a, "party_b": party_b})
    if card_a == card_b:
        raise DomainError("一张换卡单必须是两张不同的卡", 400, {"card_a": card_a, "card_b": card_b})

    with transaction(conn):
        row_a = conn.execute("SELECT * FROM cards WHERE card_no=?", (card_a,)).fetchone()
        row_b = conn.execute("SELECT * FROM cards WHERE card_no=?", (card_b,)).fetchone()
        missing = [c for c, r in ((card_a, row_a), (card_b, row_b)) if r is None]
        if missing:
            raise DomainError(
                f"以下卡号尚未登记，无法开换卡单：{', '.join(missing)}",
                400,
                {"missing_cards": missing},
            )

        mismatches: list[dict[str, str]] = []
        assert row_a is not None and row_b is not None
        if row_a["current_holder"] != party_a:
            mismatches.append(
                {
                    "card_no": card_a,
                    "declared_holder": party_a,
                    "actual_holder": row_a["current_holder"],
                    "side": "party_a",
                }
            )
        if row_b["current_holder"] != party_b:
            mismatches.append(
                {
                    "card_no": card_b,
                    "declared_holder": party_b,
                    "actual_holder": row_b["current_holder"],
                    "side": "party_b",
                }
            )
        if mismatches:
            raise DomainError(
                "按双方现持卡号核对不通过，换卡单不予入账",
                409,
                {"holder_mismatches": mismatches},
            )

        seq = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 AS s FROM exchanges").fetchone()["s"]
        order_no = data.order_no or f"EX-{seq:05d}"
        try:
            conn.execute(
                """
                INSERT INTO exchanges(order_no, seq, party_a, card_a, party_b, card_b, status)
                VALUES (?, ?, ?, ?, ?, ?, 'posted')
                """,
                (order_no, seq, party_a, card_a, party_b, card_b),
            )
        except sqlite3.IntegrityError as exc:
            raise DomainError(f"换卡单号 {order_no} 已存在", 409, {"order_no": order_no}) from exc

        # 入账：交换两张卡的现持有人（同一事务，一次更新）。
        conn.execute("UPDATE cards SET current_holder=? WHERE card_no=?", (party_b, card_a))
        conn.execute("UPDATE cards SET current_holder=? WHERE card_no=?", (party_a, card_b))

        # 代管袋联动：若这两张卡中有装在柜台未拆袋里的，本次入账换持有人
        # 会在同一事务内登记转手流水并把对应领袋单作废（与入账同提交）。
        from .bag_domain import record_holder_changes

        record_holder_changes(
            conn,
            [(card_a, party_a, party_b), (card_b, party_b, party_a)],
            ref_type="exchange",
            ref_no=order_no,
            seq=seq,
        )

    order = get_exchange(conn, order_no)
    order["holders_after"] = {card_a: party_b, card_b: party_a}
    order["message"] = "已按双方现持卡号核对通过，换卡单已入账"
    return order


def get_exchange(conn: sqlite3.Connection, order_no: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM exchanges WHERE order_no=?", (order_no,)).fetchone()
    if row is None:
        raise DomainError(f"换卡单 {order_no} 不存在", 404, {"order_no": order_no})
    return dict(row)


def list_exchanges(conn: sqlite3.Connection, status: str | None = None) -> list[dict[str, Any]]:
    if status:
        rows = conn.execute(
            "SELECT * FROM exchanges WHERE status=? ORDER BY seq", (status.strip(),)
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM exchanges ORDER BY seq").fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# 退回闭包与还卡计划
# ---------------------------------------------------------------------------

def compute_closure(
    conn: sqlite3.Connection, seed_order_no: str
) -> tuple[sqlite3.Row, dict[str, sqlite3.Row]]:
    """返回 (原单 row, 闭包内全部换卡单 {order_no: row})。

    闭包规则：从原单开始；对闭包内每一笔单的两张卡，拉入所有序号更晚、
    状态仍为 posted（办成且尚未退）的涉卡换卡单，递归直到不再增长。
    """
    seed = conn.execute("SELECT * FROM exchanges WHERE order_no=?", (seed_order_no,)).fetchone()
    if seed is None:
        raise DomainError(f"原换卡单 {seed_order_no} 不存在", 404, {"original_order_no": seed_order_no})
    if seed["status"] == "refunded":
        raise DomainError(
            f"原换卡单 {seed_order_no} 已经退回（清单 {seed['refund_list_no']}），不能重复开退回清单",
            409,
            {"original_order_no": seed_order_no, "refund_list_no": seed["refund_list_no"]},
        )

    orders: dict[str, sqlite3.Row] = {seed["order_no"]: seed}
    queue: list[sqlite3.Row] = [seed]
    while queue:
        current = queue.pop(0)
        for card_no in (current["card_a"], current["card_b"]):
            later = conn.execute(
                """
                SELECT * FROM exchanges
                WHERE (card_a = ? OR card_b = ?)
                  AND seq > ?
                  AND status = 'posted'
                ORDER BY seq
                """,
                (card_no, card_no, current["seq"]),
            ).fetchall()
            for row in later:
                if row["order_no"] not in orders:
                    orders[row["order_no"]] = row
                    queue.append(row)
    return seed, orders


def _step_dict(step: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    if isinstance(step, sqlite3.Row):
        step = dict(step)
    return {
        "step_no": step["step_no"],
        "order_no": step["order_no"],
        "from_party": step["from_party"],
        "card_no": step["card_no"],
        "to_party": step["to_party"],
        "instruction": step["instruction"],
    }


def build_plan(conn: sqlite3.Connection, seed_order_no: str) -> dict[str, Any]:
    """计算闭包并生成逆序还卡步骤，附带可执行性推演与范围指纹。"""
    seed, orders = compute_closure(conn, seed_order_no)

    # 从新到旧：最新办成的单最先反向还卡，保证每张卡的当前占有人正是
    # 该反向步骤的还卡人（更晚的牵连单已先一步被反向）。
    desc_rows = sorted(orders.values(), key=lambda r: r["seq"], reverse=True)

    holders = {
        r["card_no"]: r["current_holder"]
        for r in conn.execute("SELECT card_no, current_holder FROM cards").fetchall()
    }
    projected = dict(holders)

    groups: list[dict[str, Any]] = []
    steps: list[dict[str, Any]] = []
    step_no = 0

    for order in desc_rows:
        # 正向：party_a 把 card_a 交给 party_b；party_b 把 card_b 交给 party_a。
        # 反向即两条还卡指令。
        legs = (
            (order["party_b"], order["card_a"], order["party_a"]),
            (order["party_a"], order["card_b"], order["party_b"]),
        )
        group_steps: list[dict[str, Any]] = []
        for from_party, card_no, to_party in legs:
            step_no += 1
            actual = projected.get(card_no)
            if actual != from_party:
                raise DomainError(
                    "退回计划不可执行："
                    f"第 {step_no} 步要求 {from_party} 归还 {card_no}，"
                    f"但按当前账目推演该卡持有人为 {actual}",
                    409,
                    {
                        "step_no": step_no,
                        "card_no": card_no,
                        "expected_from": from_party,
                        "actual_holder": actual,
                    },
                )
            projected[card_no] = to_party
            step = {
                "step_no": step_no,
                "order_no": order["order_no"],
                "from_party": from_party,
                "card_no": card_no,
                "to_party": to_party,
                "instruction": f"{from_party} 把 {card_no} 还给 {to_party}",
            }
            steps.append(step)
            group_steps.append(step)

        groups.append(
            {
                "position": len(groups) + 1,
                "order_no": order["order_no"],
                "kind": "original" if order["order_no"] == seed["order_no"] else "implicated",
                "seq": order["seq"],
                "party_a": order["party_a"],
                "card_a": order["card_a"],
                "party_b": order["party_b"],
                "card_b": order["card_b"],
                "steps": group_steps,
            }
        )

    scope_key = ",".join(r["order_no"] for r in sorted(orders.values(), key=lambda r: r["seq"]))
    affected_cards = sorted({s["card_no"] for s in steps})
    return {
        "seed_order_no": seed["order_no"],
        "scope_key": scope_key,
        "groups": groups,
        "steps": steps,
        "current_holders": {c: holders[c] for c in affected_cards},
        "result_holders": {c: projected[c] for c in affected_cards},
    }


# ---------------------------------------------------------------------------
# 退回清单持久化与读取
# ---------------------------------------------------------------------------

def _insert_list_rows(
    conn: sqlite3.Connection, list_no: str, plan: dict[str, Any], derived_from: str | None
) -> None:
    projection = json.dumps(
        {
            "current_holders": plan["current_holders"],
            "result_holders": plan["result_holders"],
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    conn.execute(
        """
        INSERT INTO return_lists(list_no, original_order_no, status, scope_key, projection_json,
                                 derived_from, confirm_count)
        VALUES (?, ?, 'draft', ?, ?, ?, 0)
        """,
        (list_no, plan["seed_order_no"], plan["scope_key"], projection, derived_from),
    )
    for group in plan["groups"]:
        conn.execute(
            """
            INSERT INTO return_items(list_no, order_no, kind, seq, position)
            VALUES (?, ?, ?, ?, ?)
            """,
            (list_no, group["order_no"], group["kind"], group["seq"], group["position"]),
        )
    for step in plan["steps"]:
        conn.execute(
            """
            INSERT INTO return_steps(list_no, step_no, order_no, from_party, card_no, to_party, instruction)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                list_no,
                step["step_no"],
                step["order_no"],
                step["from_party"],
                step["card_no"],
                step["to_party"],
                step["instruction"],
            ),
        )


def create_return_list(conn: sqlite3.Connection, original_order_no: str) -> dict[str, Any]:
    plan = build_plan(conn, original_order_no)
    list_no = new_list_no()
    with transaction(conn):
        _insert_list_rows(conn, list_no, plan, derived_from=None)
    return get_return_list(conn, list_no)


def get_return_list(conn: sqlite3.Connection, list_no: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM return_lists WHERE list_no=?", (list_no,)).fetchone()
    if row is None:
        raise DomainError(f"退回清单 {list_no} 不存在", 404, {"list_no": list_no})

    item_rows = conn.execute(
        """
        SELECT ri.position, ri.order_no, ri.kind, ri.seq,
               e.party_a, e.card_a, e.party_b, e.card_b, e.status AS order_status
        FROM return_items ri
        JOIN exchanges e ON e.order_no = ri.order_no
        WHERE ri.list_no = ?
        ORDER BY ri.position
        """,
        (list_no,),
    ).fetchall()
    step_rows = conn.execute(
        "SELECT * FROM return_steps WHERE list_no=? ORDER BY step_no", (list_no,)
    ).fetchall()
    steps = [_step_dict(s) for s in step_rows]

    orders: list[dict[str, Any]] = []
    for item in item_rows:
        orders.append(
            {
                "position": item["position"],
                "order_no": item["order_no"],
                "kind": item["kind"],
                "kind_label": "原单" if item["kind"] == "original" else "受牵连单",
                "seq": item["seq"],
                "order_status": item["order_status"],
                "exchange": {
                    "party_a": item["party_a"],
                    "card_a": item["card_a"],
                    "party_b": item["party_b"],
                    "card_b": item["card_b"],
                },
                "steps": [s for s in steps if s["order_no"] == item["order_no"]],
            }
        )

    status_labels = {"draft": "待确认", "confirmed": "已确认已入账", "superseded": "已被新清单取代"}
    projection: dict[str, Any] = {}
    if row["projection_json"]:
        try:
            projection = json.loads(row["projection_json"])
        except json.JSONDecodeError:
            projection = {}
    return {
        "list_no": row["list_no"],
        "original_order_no": row["original_order_no"],
        "status": row["status"],
        "status_label": status_labels.get(row["status"], row["status"]),
        "scope_key": row["scope_key"],
        "current_holders": projection.get("current_holders", {}),
        "result_holders": projection.get("result_holders", {}),
        "derived_from": row["derived_from"],
        "superseded_by": row["superseded_by"],
        "confirm_count": row["confirm_count"],
        "created_at": row["created_at"],
        "applied_at": row["applied_at"],
        "order_count": len(orders),
        "original_count": sum(1 for o in orders if o["kind"] == "original"),
        "implicated_count": sum(1 for o in orders if o["kind"] == "implicated"),
        "step_count": len(steps),
        "orders": orders,
        "steps": steps,
    }


def list_return_lists(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT rl.list_no, rl.original_order_no, rl.status, rl.scope_key,
               rl.derived_from, rl.superseded_by, rl.confirm_count,
               rl.created_at, rl.applied_at,
               (SELECT COUNT(*) FROM return_items ri WHERE ri.list_no = rl.list_no) AS order_count,
               (SELECT COUNT(*) FROM return_steps rs WHERE rs.list_no = rl.list_no) AS step_count
        FROM return_lists rl
        ORDER BY rl.id DESC
        """
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# 确认：范围比对 / 原子入账 / 幂等回放
# ---------------------------------------------------------------------------

def confirm_return_list(conn: sqlite3.Connection, list_no: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM return_lists WHERE list_no=?", (list_no,)).fetchone()
    if row is None:
        raise DomainError(f"退回清单 {list_no} 不存在", 404, {"list_no": list_no})

    # 已确认：重复确认只回放，不再次执行。
    if row["status"] == "confirmed":
        with transaction(conn):
            conn.execute(
                "UPDATE return_lists SET confirm_count = confirm_count + 1 WHERE list_no=?",
                (list_no,),
            )
        detail = get_return_list(conn, list_no)
        return {
            "scope_changed": False,
            "confirmed": True,
            "applied": False,
            "replayed": True,
            "message": "该退回清单此前已确认并完成入账；重复确认只回放原清单，不会重复退回。",
            "list": detail,
        }

    # 已被新清单取代：请用户确认新清单。
    if row["status"] == "superseded":
        raise DomainError(
            f"清单 {list_no} 已被新清单 {row['superseded_by']} 取代，本次确认无效；请确认新清单。",
            409,
            {"list_no": list_no, "superseded_by": row["superseded_by"]},
        )

    # draft：在同一写事务内重算最新闭包，消除“开单后、确认前”的并发窗口。
    changed_payload: dict[str, Any] | None = None
    applied = False
    with transaction(conn):
        plan = build_plan(conn, row["original_order_no"])

        if plan["scope_key"] != row["scope_key"]:
            # 应退范围变了：给出新清单，本次不入账。
            new_no = new_list_no()
            _insert_list_rows(conn, new_no, plan, derived_from=list_no)
            conn.execute(
                """
                UPDATE return_lists
                   SET status = 'superseded',
                       superseded_by = ?,
                       confirm_count = confirm_count + 1
                 WHERE list_no = ?
                """,
                (new_no, list_no),
            )
            changed_payload = {
                "scope_changed": True,
                "confirmed": False,
                "applied": False,
                "replayed": False,
                "old_list_no": list_no,
                "new_list_no": new_no,
                "message": (
                    "确认时重新核对发现应退范围已变化（开单后有换卡波及本清单的卡），"
                    "已按最新范围生成新退回清单；本次未做任何退回入账，请确认新清单。"
                ),
            }
        else:
            # 范围未变：按计划逐步核对现持有人并更新，整份清单一次提交。
            before_holders: dict[str, str] = {}
            for step in plan["steps"]:
                card_row = conn.execute(
                    "SELECT current_holder FROM cards WHERE card_no=?", (step["card_no"],)
                ).fetchone()
                if card_row is None:
                    raise DomainError(f"卡 {step['card_no']} 不存在，无法退回", 409)
                if card_row["current_holder"] != step["from_party"]:
                    raise DomainError(
                        "确认执行前核对现持卡号失败，已中止且未入账；请重新开清单。",
                        409,
                        {
                            "step_no": step["step_no"],
                            "card_no": step["card_no"],
                            "expected_from": step["from_party"],
                            "actual_holder": card_row["current_holder"],
                        },
                    )
                before_holders.setdefault(step["card_no"], card_row["current_holder"])
                conn.execute(
                    "UPDATE cards SET current_holder=? WHERE card_no=?",
                    (step["to_party"], step["card_no"]),
                )

            # 代管袋联动：退回确认也是一次入账；凡袋内卡因此换了持有人，
            # 同一事务内登记转手并作废对应领袋单。
            from .bag_domain import record_holder_changes

            changes: list[tuple[str, str, str]] = []
            for card_no, before in before_holders.items():
                after_row = conn.execute(
                    "SELECT current_holder FROM cards WHERE card_no=?", (card_no,)
                ).fetchone()
                after = after_row["current_holder"] if after_row is not None else before
                if after != before:
                    changes.append((card_no, before, after))
            record_holder_changes(
                conn, changes, ref_type="return_list", ref_no=list_no
            )

            order_nos = [g["order_no"] for g in plan["groups"]]
            placeholders = ",".join("?" for _ in order_nos)
            conn.execute(
                f"""
                UPDATE exchanges
                   SET status = 'refunded',
                       refund_list_no = ?,
                       refunded_at = ?
                 WHERE order_no IN ({placeholders})
                """,
                [list_no, now_str(), *order_nos],
            )
            conn.execute(
                """
                UPDATE return_lists
                   SET status = 'confirmed',
                       applied_at = ?,
                       confirm_count = confirm_count + 1
                 WHERE list_no = ?
                """,
                (now_str(), list_no),
            )
            applied = True

    if changed_payload is not None:
        changed_payload["list"] = get_return_list(conn, changed_payload["new_list_no"])
        return changed_payload

    detail = get_return_list(conn, list_no)
    return {
        "scope_changed": False,
        "confirmed": True,
        "applied": applied,
        "replayed": False,
        "message": "退回清单已确认：整份清单涉及的持卡人已在一次事务中更新，清单内换卡单均已标记为已退。",
        "list": detail,
    }
