"""SQLite 连接管理与建表脚本。

设计要点：
- 每张卡登记 ``card_no``（卡号，主键）与 ``initial_holder``（初始持有人），
  ``current_holder`` 由已入账换卡单/已确认退回清单在事务中维护。
- 换卡单 ``exchanges`` 用全局单调 ``seq`` 表示办成先后；``status`` 为
  ``posted``（已入账/办成）或 ``refunded``（已被某份退回清单退回）。
- 退回清单 ``return_lists`` + ``return_items`` + ``return_steps`` 保存
  开单时的完整快照；确认时会按最新数据重算闭包并比对 ``scope_key``。
- 代管袋域：``bags``（柜台封袋，状态 sealed/void/picked_up/unsealed）、
  ``bag_cards``（袋内卡与封袋时持有人快照）、``pickup_orders``（封袋核对
  通过即发出的领袋单，active/voided/picked，与袋 1:1）、``bag_events``
  （封袋/转手/作废/领取/拆袋流水，含每次持有人变动的前后值）。
  换卡入账与退回确认在**同一事务**内调用袋域钩子：只要袋内卡随一次入账
  换了持有人，领袋单即刻作废且不可恢复；作废袋的卡仍被占用，直到
  柜台 ``确认拆袋`` 后才能重新装袋。
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

# 容器内由 docker-compose 注入 DB_PATH=/data/cards.db（命名卷挂载）；
# 本地直接运行时默认落在 ./data/cards.db。
_DEFAULT_PATH = "/data/cards.db" if Path("/data").is_dir() else "./data/cards.db"
DB_PATH: str = os.environ.get("DB_PATH", _DEFAULT_PATH)

SCHEMA = """
CREATE TABLE IF NOT EXISTS cards (
    card_no         TEXT PRIMARY KEY,
    initial_holder  TEXT NOT NULL,
    current_holder  TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS exchanges (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no         TEXT NOT NULL UNIQUE,
    seq              INTEGER NOT NULL UNIQUE,
    party_a          TEXT NOT NULL,
    card_a           TEXT NOT NULL REFERENCES cards(card_no),
    party_b          TEXT NOT NULL,
    card_b           TEXT NOT NULL REFERENCES cards(card_no),
    status           TEXT NOT NULL DEFAULT 'posted'
                     CHECK (status IN ('posted', 'refunded')),
    refund_list_no   TEXT,
    refunded_at      TEXT,
    created_at       TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_exchanges_card_a ON exchanges(card_a);
CREATE INDEX IF NOT EXISTS idx_exchanges_card_b ON exchanges(card_b);
CREATE INDEX IF NOT EXISTS idx_exchanges_seq    ON exchanges(seq);
CREATE INDEX IF NOT EXISTS idx_exchanges_status ON exchanges(status);

CREATE TABLE IF NOT EXISTS return_lists (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    list_no            TEXT NOT NULL UNIQUE,
    original_order_no  TEXT NOT NULL,
    status             TEXT NOT NULL DEFAULT 'draft'
                       CHECK (status IN ('draft', 'confirmed', 'superseded')),
    scope_key          TEXT NOT NULL,
    projection_json    TEXT,
    derived_from       TEXT,
    superseded_by      TEXT,
    confirm_count      INTEGER NOT NULL DEFAULT 0,
    created_at         TEXT NOT NULL DEFAULT (datetime('now')),
    applied_at         TEXT
);

CREATE INDEX IF NOT EXISTS idx_rl_original ON return_lists(original_order_no);
CREATE INDEX IF NOT EXISTS idx_rl_status   ON return_lists(status);

CREATE TABLE IF NOT EXISTS return_items (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    list_no     TEXT NOT NULL REFERENCES return_lists(list_no),
    order_no    TEXT NOT NULL,
    kind        TEXT NOT NULL CHECK (kind IN ('original', 'implicated')),
    seq         INTEGER NOT NULL,
    position    INTEGER NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_return_items_list_order
    ON return_items(list_no, order_no);

CREATE TABLE IF NOT EXISTS return_steps (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    list_no     TEXT NOT NULL REFERENCES return_lists(list_no),
    step_no     INTEGER NOT NULL,
    order_no    TEXT NOT NULL,
    from_party  TEXT NOT NULL,
    card_no     TEXT NOT NULL,
    to_party    TEXT NOT NULL,
    instruction TEXT NOT NULL,
    UNIQUE (list_no, step_no)
);

-- ---------------------------------------------------------------------------
-- 代管袋 / 领袋单 / 袋事件
-- ---------------------------------------------------------------------------

-- 柜台代管袋：sealed=已封袋待领；void=领袋单因卡换持有人而作废、待拆袋；
-- picked_up=会员已首次领走整袋（终态）；unsealed=柜台已确认拆袋、卡已释放（终态）。
CREATE TABLE IF NOT EXISTS bags (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    bag_no        TEXT NOT NULL UNIQUE,
    member        TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'sealed'
                  CHECK (status IN ('sealed', 'void', 'picked_up', 'unsealed')),
    card_count    INTEGER NOT NULL DEFAULT 0,
    sealed_by     TEXT,
    sealed_at     TEXT NOT NULL DEFAULT (datetime('now')),
    voided_at     TEXT,
    void_reason   TEXT,
    picked_up_at  TEXT,
    receipt_no    TEXT,
    unsealed_at   TEXT,
    unsealed_by   TEXT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_bags_status ON bags(status);
CREATE INDEX IF NOT EXISTS idx_bags_member ON bags(member);

-- 袋内卡清单；holder_at_seal 是封袋核对时该卡的现持有人（必然等于 bags.member）。
CREATE TABLE IF NOT EXISTS bag_cards (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    bag_no           TEXT NOT NULL REFERENCES bags(bag_no),
    card_no          TEXT NOT NULL REFERENCES cards(card_no),
    holder_at_seal   TEXT NOT NULL,
    UNIQUE (bag_no, card_no)
);

CREATE INDEX IF NOT EXISTS idx_bag_cards_card ON bag_cards(card_no);
CREATE INDEX IF NOT EXISTS idx_bag_cards_bag ON bag_cards(bag_no);

-- 领袋单：封袋核对通过即发出，会员凭 pickup_no 到柜台一次领走整袋。
-- active=可领；voided=已作废（换卡/退回导致袋内卡换手，永久不可领）；
-- picked=已首次领成（再扫原单只回放原回执）。
CREATE TABLE IF NOT EXISTS pickup_orders (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    pickup_no      TEXT NOT NULL UNIQUE,
    bag_no         TEXT NOT NULL UNIQUE REFERENCES bags(bag_no),
    member         TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'active'
                   CHECK (status IN ('active', 'voided', 'picked')),
    receipt_no     TEXT UNIQUE,
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    voided_at      TEXT,
    void_reason    TEXT,
    void_ref_type  TEXT,
    void_ref_no    TEXT,
    picked_at      TEXT
);

CREATE INDEX IF NOT EXISTS idx_pickup_status ON pickup_orders(status);
CREATE INDEX IF NOT EXISTS idx_pickup_bag    ON pickup_orders(bag_no);

-- 袋流水：sealed 封袋；turnover 袋内卡随一次入账换持有人（记前后持有人）；
-- voided 领袋单作废；picked 首次领取放行；unsealed 柜台确认拆袋。
CREATE TABLE IF NOT EXISTS bag_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    bag_no       TEXT NOT NULL REFERENCES bags(bag_no),
    event_type   TEXT NOT NULL
                 CHECK (event_type IN ('sealed', 'turnover', 'voided', 'picked', 'unsealed')),
    ref_type     TEXT,
    ref_no       TEXT,
    seq          INTEGER,
    card_no      TEXT,
    from_holder  TEXT,
    to_holder    TEXT,
    note         TEXT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_bag_events_bag ON bag_events(bag_no);
CREATE INDEX IF NOT EXISTS idx_bag_events_card ON bag_events(card_no);
"""


def connect(db_path: str | None = None) -> sqlite3.Connection:
    """打开一个 SQLite 连接（autocommit 模式，事务由业务层显式控制）。"""
    path = db_path or DB_PATH
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        path,
        isolation_level=None,  # 显式 BEGIN IMMEDIATE / COMMIT / ROLLBACK
        timeout=15,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


def init_db(conn: sqlite3.Connection | None = None) -> None:
    """建表（幂等）。传入连接时不关闭它。"""
    own = conn is None
    if own:
        conn = connect()
    try:
        conn.executescript(SCHEMA)
    finally:
        if own:
            conn.close()
