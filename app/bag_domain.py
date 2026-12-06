"""代管袋业务：会务员封袋发领袋单、会员凭单整袋领取、作废与柜台拆袋。

业务规则（与需求逐条对应）
--------------------------
1. **封袋核对**（``seal_bag``）：会务员提交 ``member`` 与袋内卡号清单。
   每张卡必须 (a) 已登记；(b) ``cards.current_holder == member``（卡归这位
   会员）；(c) 没有装在柜台的其他袋里——即不存在状态为 ``sealed``/``void``
   的袋包含该卡。任一卡不符，整袋退回：不建袋、不发单，返回 409 与全部
   不符明细（``rejections``）。
2. **发领袋单**：核对全部通过后，同一事务写 ``bags``(sealed)、
   ``bag_cards``（含封袋时持有人快照）、``pickup_orders``(active) 与
   sealed 事件，领袋单号 ``PK-...`` 即会员到柜台凭以领袋的单号。
3. **换卡/退回照常入账并联动作废**：换卡入账（``domain.register_exchange``）
   与退回确认入账（``domain.confirm_return_list``）在各自写事务内、持卡人
   更新之后调用 ``record_holder_changes``。只要袋内有卡随**一次入账**换了
   持有人：
   - 记录一条 ``turnover`` 流水（前后持有人、入账类型与单号）；
   - 若袋仍 ``sealed``、领袋单仍 ``active``，立即把袋置 ``void``、单置
     ``voided`` 并写 ``voided`` 事件。作废**不可逆**——即使后来又换回来，
     领取仍被 409 拒绝。
   已 ``void`` 的袋只继续追加转手流水；已 ``picked_up``/``unsealed`` 的袋
   与柜台占用无关，不再联动。
4. **待拆袋查询**（``list_pending_unseal``）：列出所有 ``void`` 袋，并逐袋
   列出“转过手的卡”（有 turnover 流水或现持有人不同于封袋快照）及其
   现持有人与完整转手链。
5. **确认拆袋**（``unseal_bag``）：只有 ``void`` 袋可由柜台确认拆袋，
   置 ``unsealed`` 并记流水；此后袋内卡不再被占用，才能重新装袋。
   重复拆袋幂等回放。
6. **领取**（``claim_pickup``）：在 ``BEGIN IMMEDIATE`` 写事务内按单号
   （领袋单号或袋号均可）重读状态：
   - ``picked``：再扫原单只回放**原领取回执**（同回执号、同领取时间），
     ``replayed=true``，不重复放行；
   - ``voided``：409 拒绝，附作废原因、触发入账与转过手的卡/现持有人；
   - ``active``：事务内逐卡终检现持有人仍为会员，通过则生成回执号，
     单置 ``picked``、袋置 ``picked_up``，一次提交——**只有首次领成才
     放行**。终检万一发现持有人已变（正常路径下钩子已同步作废），
     当场把袋/单作废并提交，再返回 409。
7. **并发“先办成的为准”**：领取与换卡/退回都走 ``BEGIN IMMEDIATE`` 写锁，
   且作废与持卡人更新在同一个入账事务内提交，因此两者并发时由 SQLite
   串行化：入账先提交则领取看到 voided 被拒；领取先提交则袋已 picked_up，
   随后入账照常完成且不会作废已领走的袋。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Iterable

from .domain import DomainError, now_str, transaction

# 仍在柜台、袋内卡仍被“这个袋”占用的袋状态。
COUNTER_BAG_STATUSES = ("sealed", "void")

BAG_STATUS_LABELS = {
    "sealed": "已封袋·待领取",
    "void": "已作废·待柜台确认拆袋",
    "picked_up": "会员已领走",
    "unsealed": "已确认拆袋·卡已释放",
}

PICKUP_STATUS_LABELS = {
    "active": "有效·待领取",
    "voided": "已作废·不可领取",
    "picked": "已首次领取",
}

_REF_LABELS = {"exchange": "换卡单", "return_list": "退回清单", "pickup": "领取", "seal": "封袋"}


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")


def new_bag_no() -> str:
    return "BAG-" + _stamp() + "-" + uuid.uuid4().hex[:6].upper()


def new_pickup_no() -> str:
    return "PK-" + _stamp() + "-" + uuid.uuid4().hex[:6].upper()


def new_receipt_no() -> str:
    return "RC-" + _stamp() + "-" + uuid.uuid4().hex[:6].upper()


def _ref_label(ref_type: str | None) -> str:
    return _REF_LABELS.get(ref_type or "", ref_type or "入账")


# ---------------------------------------------------------------------------
# 读取 / 组装
# ---------------------------------------------------------------------------

def _turnover_chain(conn, bag_no: str, card_no: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT id, ref_type, ref_no, seq, from_holder, to_holder, note, created_at
        FROM bag_events
        WHERE bag_no=? AND card_no=? AND event_type='turnover'
        ORDER BY id
        """,
        (bag_no, card_no),
    ).fetchall()
    return [dict(r) for r in rows]


def _bag_summary(bag: dict[str, Any], pickup: dict[str, Any] | None, card_count: int) -> dict[str, Any]:
    return {
        "bag_no": bag["bag_no"],
        "member": bag["member"],
        "status": bag["status"],
        "status_label": BAG_STATUS_LABELS.get(bag["status"], bag["status"]),
        "card_count": card_count,
        "pickup_no": pickup["pickup_no"] if pickup else None,
        "pickup_status": pickup["status"] if pickup else None,
        "receipt_no": bag.get("receipt_no"),
        "sealed_at": bag.get("sealed_at"),
        "voided_at": bag.get("voided_at"),
        "void_reason": bag.get("void_reason"),
        "picked_up_at": bag.get("picked_up_at"),
        "unsealed_at": bag.get("unsealed_at"),
    }


def get_bag_detail(conn, bag_no: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM bags WHERE bag_no=?", (bag_no,)).fetchone()
    if row is None:
        raise DomainError(f"代管袋 {bag_no} 不存在", 404, {"bag_no": bag_no})
    bag = dict(row)

    po_row = conn.execute("SELECT * FROM pickup_orders WHERE bag_no=?", (bag_no,)).fetchone()
    pickup = dict(po_row) if po_row is not None else None

    card_rows = conn.execute(
        """
        SELECT bc.card_no, bc.holder_at_seal, c.current_holder,
               (SELECT COUNT(*) FROM bag_events e
                 WHERE e.bag_no = bc.bag_no AND e.card_no = bc.card_no
                   AND e.event_type = 'turnover') AS turnover_count
        FROM bag_cards bc
        JOIN cards c ON c.card_no = bc.card_no
        WHERE bc.bag_no = ?
        ORDER BY bc.id
        """,
        (bag_no,),
    ).fetchall()
    cards: list[dict[str, Any]] = []
    for r in card_rows:
        c = dict(r)
        c["changed_since_seal"] = c["current_holder"] != c["holder_at_seal"]
        c["turnovers"] = _turnover_chain(conn, bag_no, r["card_no"])
        cards.append(c)

    events = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM bag_events WHERE bag_no=? ORDER BY id", (bag_no,)
        ).fetchall()
    ]

    detail = _bag_summary(bag, pickup, len(cards))
    detail.update(
        {
            "sealed_by": bag.get("sealed_by"),
            "unsealed_by": bag.get("unsealed_by"),
            "created_at": bag.get("created_at"),
            "pickup_order": (
                {
                    "pickup_no": pickup["pickup_no"],
                    "bag_no": pickup["bag_no"],
                    "member": pickup["member"],
                    "status": pickup["status"],
                    "status_label": PICKUP_STATUS_LABELS.get(pickup["status"], pickup["status"]),
                    "receipt_no": pickup.get("receipt_no"),
                    "created_at": pickup.get("created_at"),
                    "voided_at": pickup.get("voided_at"),
                    "void_reason": pickup.get("void_reason"),
                    "void_ref_type": pickup.get("void_ref_type"),
                    "void_ref_no": pickup.get("void_ref_no"),
                    "picked_at": pickup.get("picked_at"),
                }
                if pickup
                else None
            ),
            "cards": cards,
            "events": events,
        }
    )
    return detail


def list_bags(conn, status: str | None = None, member: str | None = None) -> list[dict[str, Any]]:
    sql = """
        SELECT b.*,
               (SELECT COUNT(DISTINCT e.card_no) FROM bag_events e
                 WHERE e.bag_no = b.bag_no AND e.event_type = 'turnover') AS turned_card_count,
               po.pickup_no, po.status AS pickup_status
        FROM bags b
        LEFT JOIN pickup_orders po ON po.bag_no = b.bag_no
        WHERE 1=1
    """
    args: list[Any] = []
    if status:
        status = status.strip()
        if status not in BAG_STATUS_LABELS:
            raise DomainError(
                f"未知袋状态 {status}；可选：{', '.join(BAG_STATUS_LABELS)}",
                400, {"status": status, "allowed": list(BAG_STATUS_LABELS)},
            )
        sql += " AND b.status = ?"
        args.append(status)
    if member:
        sql += " AND b.member = ?"
        args.append(member.strip())
    sql += " ORDER BY b.id DESC"
    rows = conn.execute(sql, args).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["status_label"] = BAG_STATUS_LABELS.get(d["status"], d["status"])
        d["pickup_status_label"] = (
            PICKUP_STATUS_LABELS.get(d["pickup_status"], d["pickup_status"])
            if d.get("pickup_status")
            else None
        )
        out.append(d)
    return out


def list_pickup_orders(conn) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT po.*, b.status AS bag_status
        FROM pickup_orders po JOIN bags b ON b.bag_no = po.bag_no
        ORDER BY po.id DESC
        """
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["status_label"] = PICKUP_STATUS_LABELS.get(d["status"], d["status"])
        d["bag_status_label"] = BAG_STATUS_LABELS.get(d.get("bag_status"), d.get("bag_status"))
        out.append(d)
    return out


def get_pickup_detail(conn, code: str) -> dict[str, Any]:
    po = _find_pickup(conn, code)
    if po is None:
        raise DomainError(f"领袋单号 {code} 不存在", 404, {"pickup_no": code})
    return {
        "pickup_order": dict(po),
        "bag": get_bag_detail(conn, po["bag_no"]),
    }


def _find_pickup(conn, code: str):
    """按领袋单号查找；也兼容直接扫袋号（领袋单与袋 1:1）。"""
    return conn.execute(
        """
        SELECT po.* FROM pickup_orders po
        WHERE po.pickup_no = ?
           OR po.bag_no = (SELECT b.bag_no FROM bags b WHERE b.bag_no = ?)
        LIMIT 1
        """,
        (code, code),
    ).fetchone()


def _turned_cards_payload(detail: dict[str, Any]) -> list[dict[str, Any]]:
    turned = []
    for c in detail["cards"]:
        if c["turnover_count"] > 0 or c["changed_since_seal"]:
            turned.append(
                {
                    "card_no": c["card_no"],
                    "holder_at_seal": c["holder_at_seal"],
                    "current_holder": c["current_holder"],
                    "changed_since_seal": c["changed_since_seal"],
                    "swapped_back": c["current_holder"] == c["holder_at_seal"]
                    and c["turnover_count"] > 0,
                    "turnover_count": c["turnover_count"],
                    "turnovers": c["turnovers"],
                }
            )
    return turned


def list_pending_unseal(conn) -> dict[str, Any]:
    """待拆袋（void）清单：逐袋列出转过手的卡与现持有人。"""
    bags = conn.execute("SELECT bag_no FROM bags WHERE status='void' ORDER BY id").fetchall()
    result: list[dict[str, Any]] = []
    for row in bags:
        detail = get_bag_detail(conn, row["bag_no"])
        po = detail["pickup_order"] or {}
        turned = _turned_cards_payload(detail)
        result.append(
            {
                "bag_no": detail["bag_no"],
                "member": detail["member"],
                "status": "void",
                "status_label": detail["status_label"],
                "pickup_no": po.get("pickup_no"),
                "pickup_status": po.get("status"),
                "void_reason": detail.get("void_reason") or po.get("void_reason"),
                "voided_at": detail.get("voided_at") or po.get("voided_at"),
                "void_ref_type": po.get("void_ref_type"),
                "void_ref_no": po.get("void_ref_no"),
                "card_count": detail["card_count"],
                "turned_card_count": len(turned),
                "turned_cards": turned,
                "hint": "柜台确认拆袋后（POST /bags/{bag_no}/unseal），袋内卡才能重新装袋。",
            }
        )
    return {"pending_count": len(result), "pending_unseal": result}


# ---------------------------------------------------------------------------
# 封袋
# ---------------------------------------------------------------------------

def seal_bag(
    conn,
    member: str,
    card_nos: list[str],
    operator: str | None = None,
) -> dict[str, Any]:
    member = (member or "").strip()
    if not member:
        raise DomainError("会员不能为空", 400, {"member": member})
    cards = [c.strip() for c in (card_nos or []) if c and c.strip()]
    if not cards:
        raise DomainError("袋内至少要有一张卡", 400)
    if len(cards) != len(set(cards)):
        dup = sorted({c for c in cards if cards.count(c) > 1})
        raise DomainError(f"同一次封袋不能重复装同一张卡：{', '.join(dup)}", 400, {"duplicate_cards": dup})
    operator = (operator or "").strip() or None

    with transaction(conn):
        placeholders = ",".join("?" for _ in cards)
        card_rows = {
            r["card_no"]: r
            for r in conn.execute(
                f"SELECT * FROM cards WHERE card_no IN ({placeholders})", cards
            ).fetchall()
        }

        rejections: list[dict[str, Any]] = []
        for card_no in cards:
            crow = card_rows.get(card_no)
            if crow is None:
                rejections.append(
                    {
                        "card_no": card_no,
                        "reason": "card_not_registered",
                        "message": f"卡号 {card_no} 尚未登记，不能装袋",
                    }
                )
                continue
            if crow["current_holder"] != member:
                rejections.append(
                    {
                        "card_no": card_no,
                        "reason": "holder_mismatch",
                        "declared_member": member,
                        "actual_holder": crow["current_holder"],
                        "message": (
                            f"卡 {card_no} 现持有人为「{crow['current_holder']}」，"
                            f"不是会员「{member}」，不能装入该会员的袋"
                        ),
                    }
                )
                continue
            other = conn.execute(
                """
                SELECT b.bag_no, b.status AS bag_status, b.member AS bag_member,
                       po.pickup_no, po.status AS pickup_status
                FROM bag_cards bc
                JOIN bags b ON b.bag_no = bc.bag_no
                LEFT JOIN pickup_orders po ON po.bag_no = b.bag_no
                WHERE bc.card_no = ? AND b.status IN ('sealed', 'void')
                ORDER BY b.id DESC
                LIMIT 1
                """,
                (card_no,),
            ).fetchone()
            if other is not None:
                rejections.append(
                    {
                        "card_no": card_no,
                        "reason": "in_other_bag",
                        "bag_no": other["bag_no"],
                        "bag_status": other["bag_status"],
                        "bag_status_label": BAG_STATUS_LABELS.get(other["bag_status"], other["bag_status"]),
                        "bag_member": other["bag_member"],
                        "pickup_no": other["pickup_no"],
                        "pickup_status": other["pickup_status"],
                        "message": (
                            f"卡 {card_no} 已装在柜台的"
                            f"{BAG_STATUS_LABELS.get(other['bag_status'], other['bag_status'])}袋 "
                            f"{other['bag_no']}（会员 {other['bag_member']}，领袋单 {other['pickup_no']}）中，"
                            f"不能重复装袋"
                        ),
                    }
                )

        if rejections:
            # 一张不符就整袋退回：不写任何袋/单数据（事务内目前只有 SELECT）。
            raise DomainError(
                f"封袋核对不通过，整袋退回：{len(rejections)} 张卡不符，未生成代管袋与领袋单",
                409,
                {
                    "seal_rejected": True,
                    "member": member,
                    "requested_cards": cards,
                    "rejection_count": len(rejections),
                    "rejections": rejections,
                },
            )

        bag_no = new_bag_no()
        pickup_no = new_pickup_no()
        now = now_str()
        conn.execute(
            """
            INSERT INTO bags(bag_no, member, status, card_count, sealed_by, sealed_at)
            VALUES (?, ?, 'sealed', ?, ?, ?)
            """,
            (bag_no, member, len(cards), operator, now),
        )
        for card_no in cards:
            conn.execute(
                "INSERT INTO bag_cards(bag_no, card_no, holder_at_seal) VALUES (?, ?, ?)",
                (bag_no, card_no, member),
            )
        conn.execute(
            """
            INSERT INTO pickup_orders(pickup_no, bag_no, member, status, created_at)
            VALUES (?, ?, ?, 'active', ?)
            """,
            (pickup_no, bag_no, member, now),
        )
        conn.execute(
            """
            INSERT INTO bag_events(bag_no, event_type, ref_type, ref_no, note, created_at)
            VALUES (?, 'sealed', 'seal', ?, ?, ?)
            """,
            (
                bag_no,
                bag_no,
                f"会务员 {operator or '柜台'} 为会员 {member} 封袋 {len(cards)} 张卡，"
                f"核对全部通过，发出领袋单 {pickup_no}",
                now,
            ),
        )

    detail = get_bag_detail(conn, bag_no)
    detail["message"] = (
        f"封袋核对全部通过：袋 {bag_no} 已封入 {len(cards)} 张卡，"
        f"领袋单 {pickup_no} 已发出；会员凭该单号到柜台一次领走整袋。"
    )
    return detail


# ---------------------------------------------------------------------------
# 入账联动钩子（在换卡/退回事务内调用，与持卡人更新同提交）
# ---------------------------------------------------------------------------

def record_holder_changes(
    conn,
    changes: Iterable[tuple[str, str | None, str | None]],
    ref_type: str,
    ref_no: str,
    seq: int | None = None,
) -> None:
    """对一次入账造成的持卡人变动，登记袋转手流水并即时作废受影响的有效袋。

    必须在调用方已执行 ``BEGIN IMMEDIATE`` 的写事务内、持卡人 UPDATE 之后调用；
    本函数只做 INSERT/UPDATE，不自行开关事务。
    """
    for card_no, from_holder, to_holder in changes:
        if not card_no or from_holder == to_holder:
            continue
        memberships = conn.execute(
            """
            SELECT b.bag_no, b.status AS bag_status, po.pickup_no
            FROM bag_cards bc
            JOIN bags b ON b.bag_no = bc.bag_no
            LEFT JOIN pickup_orders po ON po.bag_no = b.bag_no
            WHERE bc.card_no = ? AND b.status IN ('sealed', 'void')
            ORDER BY b.id
            """,
            (card_no,),
        ).fetchall()
        for m in memberships:
            bag_no = m["bag_no"]
            conn.execute(
                """
                INSERT INTO bag_events
                    (bag_no, event_type, ref_type, ref_no, seq, card_no,
                     from_holder, to_holder, note)
                VALUES (?, 'turnover', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    bag_no,
                    ref_type,
                    ref_no,
                    seq,
                    card_no,
                    from_holder,
                    to_holder,
                    f"卡 {card_no} 随{_ref_label(ref_type)} {ref_no} 一次入账换持有人："
                    f"{from_holder} → {to_holder}",
                ),
            )
            if m["bag_status"] == "sealed":
                reason = (
                    "exchange_holder_changed"
                    if ref_type == "exchange"
                    else "return_applied_holder_changed"
                )
                now = now_str()
                conn.execute(
                    "UPDATE bags SET status='void', voided_at=?, void_reason=? "
                    "WHERE bag_no=? AND status='sealed'",
                    (now, reason, bag_no),
                )
                conn.execute(
                    """
                    UPDATE pickup_orders
                       SET status='voided', voided_at=?, void_reason=?,
                           void_ref_type=?, void_ref_no=?
                     WHERE bag_no=? AND status='active'
                    """,
                    (now, reason, ref_type, ref_no, bag_no),
                )
                conn.execute(
                    """
                    INSERT INTO bag_events
                        (bag_no, event_type, ref_type, ref_no, card_no, note, created_at)
                    VALUES (?, 'voided', ?, ?, ?, ?, ?)
                    """,
                    (
                        bag_no,
                        ref_type,
                        ref_no,
                        card_no,
                        f"领袋单 {m['pickup_no']} 即刻作废：袋内卡 {card_no} 在领袋前随"
                        f"{_ref_label(ref_type)} {ref_no} 入账换了持有人（{from_holder}→{to_holder}）；"
                        f"即使后来换回也不能凭单领取，袋内卡须等柜台确认拆袋后才能重新装袋。",
                        now,
                    ),
                )


def current_bag_membership(conn, card_no: str) -> dict[str, Any] | None:
    """供卡详情使用：该卡当前是否在柜台占用中的袋（sealed/void）。"""
    row = conn.execute(
        """
        SELECT b.bag_no, b.status, b.member, po.pickup_no, po.status AS pickup_status
        FROM bag_cards bc
        JOIN bags b ON b.bag_no = bc.bag_no
        LEFT JOIN pickup_orders po ON po.bag_no = b.bag_no
        WHERE bc.card_no = ? AND b.status IN ('sealed', 'void')
        ORDER BY b.id DESC LIMIT 1
        """,
        (card_no,),
    ).fetchone()
    return dict(row) if row is not None else None


# ---------------------------------------------------------------------------
# 领取（首次放行 / 重复回放原回执 / 作废拒绝）
# ---------------------------------------------------------------------------

def _build_receipt(detail: dict[str, Any]) -> dict[str, Any]:
    return {
        "receipt_no": detail.get("receipt_no") or detail["pickup_order"]["receipt_no"],
        "pickup_no": detail["pickup_order"]["pickup_no"],
        "bag_no": detail["bag_no"],
        "member": detail["member"],
        "card_count": detail["card_count"],
        "cards": [
            {"card_no": c["card_no"], "holder": c["current_holder"]}
            for c in detail["cards"]
        ],
        "sealed_at": detail.get("sealed_at"),
        "picked_at": detail["pickup_order"].get("picked_at") or detail.get("picked_up_at"),
        "channel": "counter",
        "note": "会员到柜台凭领袋单号一次领走整袋代管卡；本回执为首次领取凭证，重复扫码只回放本回执。",
    }


def _voided_error(code: str, po_row, detail: dict[str, Any]) -> DomainError:
    po = dict(po_row)
    turned = _turned_cards_payload(detail)
    return DomainError(
        f"领袋单 {po['pickup_no']} 已作废，不能领取整袋：袋内有卡在领袋前随换卡/退回入账换了"
        "持有人，作废不可恢复（后来换回也不能领）。请由柜台对袋 "
        f"{detail['bag_no']} 确认拆袋，之后袋内卡才可重新装袋。",
        409,
        {
            "pickup_no": po["pickup_no"],
            "bag_no": detail["bag_no"],
            "status": "voided",
            "void_reason": po.get("void_reason") or detail.get("void_reason"),
            "void_ref_type": po.get("void_ref_type"),
            "void_ref_no": po.get("void_ref_no"),
            "voided_at": po.get("voided_at") or detail.get("voided_at"),
            "turned_cards": turned,
            "next_action": f"POST /bags/{detail['bag_no']}/unseal",
        },
    )


def claim_pickup(conn, code: str) -> dict[str, Any]:
    code = (code or "").strip()
    if not code:
        raise DomainError("请提供领袋单号（pickup_no 或 order_no）", 400)

    # 领取全部状态判定都在写事务内完成，与换卡/退回的写锁串行，
    # 保证“领袋碰上换卡或退回，以先办成的为准”。
    deferred_error: DomainError | None = None
    replay: dict[str, Any] | None = None
    success: dict[str, Any] | None = None

    conn.execute("BEGIN IMMEDIATE")
    try:
        po = _find_pickup(conn, code)
        if po is None:
            conn.execute("ROLLBACK")
            raise DomainError(f"领袋单号 {code} 不存在", 404, {"pickup_no": code})

        bag = conn.execute("SELECT * FROM bags WHERE bag_no=?", (po["bag_no"],)).fetchone()
        po_status = po["status"]
        bag_status = bag["status"] if bag is not None else None

        if po_status == "picked" or bag_status == "picked_up":
            # 并发下另一笔领取已先办成：本事务无写入，提交释放锁后回放原回执。
            conn.execute("COMMIT")
            detail = get_bag_detail(conn, po["bag_no"])
            replay = {
                "replayed": True,
                "first_pickup": False,
                "released": True,
                "message": (
                    f"领袋单 {po['pickup_no']} 已由首次领取放行；本次再扫原单只回原领取回执，"
                    "不会重复放行、不重复出单。"
                ),
                "receipt": _build_receipt(detail),
                "pickup_order": detail["pickup_order"],
                "bag": _bag_summary(detail, detail["pickup_order"], detail["card_count"]),
            }
        elif po_status == "voided" or bag_status == "void":
            conn.execute("ROLLBACK")
            detail = get_bag_detail(conn, po["bag_no"])
            raise _voided_error(code, po, detail)
        elif po_status == "active" and bag_status == "sealed":
            member = bag["member"]
            card_rows = conn.execute(
                "SELECT card_no FROM bag_cards WHERE bag_no=? ORDER BY id", (po["bag_no"],)
            ).fetchall()
            mismatches: list[dict[str, Any]] = []
            for cr in card_rows:
                crow = conn.execute(
                    "SELECT current_holder FROM cards WHERE card_no=?", (cr["card_no"],)
                ).fetchone()
                if crow is None:
                    mismatches.append(
                        {"card_no": cr["card_no"], "reason": "card_missing", "actual_holder": None}
                    )
                elif crow["current_holder"] != member:
                    mismatches.append(
                        {
                            "card_no": cr["card_no"],
                            "reason": "holder_changed",
                            "declared_member": member,
                            "actual_holder": crow["current_holder"],
                        }
                    )

            if mismatches:
                # 兜底路径：正常情况下持有人变动的入账钩子已在同一事务里作废本单；
                # 若仍走到这里，当场作废并提交，保证不会放行不符的袋。
                now = now_str()
                conn.execute(
                    "UPDATE bags SET status='void', voided_at=?, void_reason='pickup_holder_mismatch' "
                    "WHERE bag_no=? AND status='sealed'",
                    (now, po["bag_no"]),
                )
                conn.execute(
                    """
                    UPDATE pickup_orders
                       SET status='voided', voided_at=?, void_reason='pickup_holder_mismatch',
                           void_ref_type='pickup', void_ref_no=?
                     WHERE pickup_no=? AND status='active'
                    """,
                    (now, po["pickup_no"], po["pickup_no"]),
                )
                conn.execute(
                    """
                    INSERT INTO bag_events(bag_no, event_type, ref_type, ref_no, note, created_at)
                    VALUES (?, 'voided', 'pickup', ?, ?, ?)
                    """,
                    (
                        po["bag_no"],
                        po["pickup_no"],
                        f"领取终检发现袋内卡持有人已不符（{mismatches}），领袋单 {po['pickup_no']} 作废，整袋不予放行",
                        now,
                    ),
                )
                conn.execute("COMMIT")
                detail = get_bag_detail(conn, po["bag_no"])
                deferred_error = DomainError(
                    "领取核对不通过：袋内有卡的现持有人已不是会员，领袋单作废，整袋不予放行；"
                    "请柜台确认拆袋后重新装袋。",
                    409,
                    {
                        "pickup_no": po["pickup_no"],
                        "bag_no": po["bag_no"],
                        "status": "voided",
                        "mismatches": mismatches,
                        "turned_cards": _turned_cards_payload(detail),
                        "next_action": f"POST /bags/{po['bag_no']}/unseal",
                    },
                )
            else:
                receipt_no = new_receipt_no()
                now = now_str()
                conn.execute(
                    """
                    UPDATE pickup_orders
                       SET status='picked', receipt_no=?, picked_at=?
                     WHERE pickup_no=? AND status='active'
                    """,
                    (receipt_no, now, po["pickup_no"]),
                )
                conn.execute(
                    """
                    UPDATE bags SET status='picked_up', picked_up_at=?, receipt_no=?
                     WHERE bag_no=? AND status='sealed'
                    """,
                    (now, receipt_no, po["bag_no"]),
                )
                conn.execute(
                    """
                    INSERT INTO bag_events(bag_no, event_type, ref_type, ref_no, note, created_at)
                    VALUES (?, 'picked', 'pickup', ?, ?, ?)
                    """,
                    (
                        po["bag_no"],
                        po["pickup_no"],
                        f"会员 {member} 凭领袋单 {po['pickup_no']} 首次领取整袋 "
                        f"{len(card_rows)} 张卡并放行，领取回执 {receipt_no}",
                        now,
                    ),
                )
                conn.execute("COMMIT")
                detail = get_bag_detail(conn, po["bag_no"])
                success = {
                    "replayed": False,
                    "first_pickup": True,
                    "released": True,
                    "message": (
                        f"首次领取成功：会员 {member} 凭 {po['pickup_no']} 一次领走整袋 "
                        f"{detail['card_count']} 张代管卡；领取回执 {receipt_no} 已生成。"
                    ),
                    "receipt": _build_receipt(detail),
                    "pickup_order": detail["pickup_order"],
                    "bag": _bag_summary(
                        detail,
                        detail["pickup_order"],
                        detail["card_count"],
                    ),
                }
        else:
            # 理论上不可达（状态枚举封闭）；保守回滚并报错。
            conn.execute("ROLLBACK")
            raise DomainError(
                f"领袋单 {po['pickup_no']} / 袋 {po['bag_no']} 状态异常："
                f"pickup={po_status}, bag={bag_status}",
                409,
                {"pickup_no": po["pickup_no"], "bag_no": po["bag_no"],
                 "pickup_status": po_status, "bag_status": bag_status},
            )
    except DomainError:
        # 分支内已自行 COMMIT/ROLLBACK；若异常发生在事务中途，确保回滚。
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise

    if deferred_error is not None:
        raise deferred_error
    if replay is not None:
        return replay
    assert success is not None
    return success


# ---------------------------------------------------------------------------
# 柜台确认拆袋
# ---------------------------------------------------------------------------

def unseal_bag(conn, bag_no: str, operator: str | None = None) -> dict[str, Any]:
    bag_no = (bag_no or "").strip()
    row = conn.execute("SELECT * FROM bags WHERE bag_no=?", (bag_no,)).fetchone()
    if row is None:
        raise DomainError(f"代管袋 {bag_no} 不存在", 404, {"bag_no": bag_no})
    bag = dict(row)
    operator = (operator or "").strip() or None

    if bag["status"] == "unsealed":
        detail = get_bag_detail(conn, bag_no)
        return {
            "unsealed": True,
            "replayed": True,
            "message": f"袋 {bag_no} 此前已由柜台确认拆袋，袋内卡已解除占用、可重新装袋；本次为幂等回放。",
            "bag": detail,
        }

    if bag["status"] != "void":
        raise DomainError(
            f"袋 {bag_no} 当前状态为「{BAG_STATUS_LABELS.get(bag['status'], bag['status'])}」，"
            "只有已作废（待拆）的袋需要并可以确认拆袋。",
            409,
            {
                "bag_no": bag_no,
                "status": bag["status"],
                "allowed_status": "void",
                "status_label": BAG_STATUS_LABELS.get(bag["status"], bag["status"]),
            },
        )

    with transaction(conn):
        now = now_str()
        conn.execute(
            "UPDATE bags SET status='unsealed', unsealed_at=?, unsealed_by=? "
            "WHERE bag_no=? AND status='void'",
            (now, operator, bag_no),
        )
        conn.execute(
            """
            INSERT INTO bag_events(bag_no, event_type, ref_type, ref_no, note, created_at)
            VALUES (?, 'unsealed', 'counter', ?, ?, ?)
            """,
            (
                bag_no,
                bag_no,
                f"柜台{('会务员 ' + operator) if operator else ''}确认拆袋：作废袋内全部卡解除占用，"
                "可以重新装袋",
                now,
            ),
        )

    detail = get_bag_detail(conn, bag_no)
    return {
        "unsealed": True,
        "replayed": False,
        "message": f"柜台已确认拆袋 {bag_no}：袋内 {detail['card_count']} 张卡解除占用，现在可以重新装袋。",
        "bag": detail,
    }
