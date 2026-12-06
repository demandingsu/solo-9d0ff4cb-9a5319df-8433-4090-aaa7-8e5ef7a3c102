"""FastAPI 入口：集卡换卡退回系统。

启动：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
或：
    docker compose up --build
交互文档：http://localhost:8000/docs
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from fastapi import Body, Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from . import bag_domain, domain
from .db import connect, init_db
from .schemas import (
    BagSealCreate,
    BagUnsealCreate,
    CardCreate,
    ExchangeCreate,
    PickupClaimCreate,
    ReturnListCreate,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="集卡换卡退回 + 代管袋领袋拆袋系统",
    description=(
        "集卡换卡退回域：登记卡号与初始持有人；登记“两人各出一张卡”的换卡单并按双方现持卡号"
        "核对入账；凭原单号生成退回清单，确认时重算范围、原子退回，重复确认幂等。\n\n"
        "代管袋域（本次新增）：会务员 `POST /bags/seal` 填会员与袋内卡号，逐卡核对"
        "“卡归该会员且不在柜台其他袋中”，一张不符整袋退回；全部通过即发领袋单 `PK-...`。"
        "开单后换卡、退回照常入账；袋内卡只要在领袋前随一次入账换了持有人，领袋单即刻作废"
        "（后来换回也不能领）。`GET /bags/pending-unseal` 列出待拆袋中转过手的卡与现持有人；"
        "作废袋须经 `POST /bags/{bag_no}/unseal` 确认拆袋后，卡才能重新装袋。"
        "会员凭单号 `POST /pickups/claim` 一次领走整袋：首次领成放行并出回执，再扫原单只回放"
        "原回执；领取与换卡/退回并发时由 SQLite 写锁保证先办成的为准。"
    ),
    version="1.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins="*",
    allow_methods=["*"],
    allow_headers=["*"],
)


def get_conn():
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


@app.exception_handler(domain.DomainError)
async def domain_error_handler(request, exc: domain.DomainError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "ok": False,
            "error": {"message": exc.message, "details": exc.details},
        },
    )


@app.get("/", tags=["meta"], summary="服务首页/入口提示")
def root() -> dict[str, str]:
    return {
        "service": "card-exchange-return",
        "docs": "/docs",
        "openapi": "/openapi.json",
        "health": "/health",
    }


@app.get("/health", tags=["meta"], summary="健康检查")
def health() -> dict[str, str]:
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# 卡号登记
# ---------------------------------------------------------------------------

@app.post("/cards", tags=["卡号"], status_code=201, summary="登记一张卡的卡号与初始持有人")
def create_card(body: CardCreate, conn=Depends(get_conn)) -> dict[str, Any]:
    return domain.register_card(conn, body.card_no, body.initial_holder)


@app.get("/cards", tags=["卡号"], summary="列出全部卡（可按当前持有人过滤）")
def get_cards(holder: str | None = None, conn=Depends(get_conn)) -> list[dict[str, Any]]:
    return domain.list_cards(conn, holder)


@app.get("/cards/{card_no}", tags=["卡号"], summary="查询卡的当前持有人与全部换卡历史")
def get_card(card_no: str, conn=Depends(get_conn)) -> dict[str, Any]:
    return domain.card_history(conn, card_no)


# ---------------------------------------------------------------------------
# 换卡单
# ---------------------------------------------------------------------------

@app.post("/exchanges", tags=["换卡单"], status_code=201,
          summary="登记一笔两人各出一张卡的换卡单（核对现持卡号后入账）")
def create_exchange(body: ExchangeCreate, conn=Depends(get_conn)) -> dict[str, Any]:
    return domain.register_exchange(conn, body)


@app.get("/exchanges", tags=["换卡单"], summary="列出换卡单（可按 posted/refunded 过滤）")
def get_exchanges(status: str | None = None, conn=Depends(get_conn)) -> list[dict[str, Any]]:
    return domain.list_exchanges(conn, status)


@app.get("/exchanges/{order_no}", tags=["换卡单"], summary="按单号查询换卡单")
def get_exchange(order_no: str, conn=Depends(get_conn)) -> dict[str, Any]:
    return domain.get_exchange(conn, order_no)


# ---------------------------------------------------------------------------
# 退回清单
# ---------------------------------------------------------------------------

@app.post("/return-lists", tags=["退回清单"], status_code=201,
          summary="凭原换卡单号开退回清单（含闭包牵连单与逆序还卡步骤）")
def create_return_list(body: ReturnListCreate, conn=Depends(get_conn)) -> dict[str, Any]:
    return domain.create_return_list(conn, body.original_order_no)


@app.get("/return-lists", tags=["退回清单"], summary="列出全部退回清单（摘要）")
def get_return_lists(conn=Depends(get_conn)) -> list[dict[str, Any]]:
    return domain.list_return_lists(conn)


@app.get("/return-lists/{list_no}", tags=["退回清单"], summary="查看退回清单完整内容")
def get_return_list(list_no: str, conn=Depends(get_conn)) -> dict[str, Any]:
    return domain.get_return_list(conn, list_no)


@app.post("/return-lists/{list_no}/confirm", tags=["退回清单"],
          summary="确认清单：范围变了则返回新清单且不入账；未变则原子退回，重复确认幂等")
def confirm_return_list(list_no: str, conn=Depends(get_conn)) -> dict[str, Any]:
    return domain.confirm_return_list(conn, list_no)


# ---------------------------------------------------------------------------
# 代管袋：封袋 / 待拆查询 / 拆袋
# ---------------------------------------------------------------------------

@app.post("/bags/seal", tags=["代管袋·封袋与拆袋"], status_code=201,
          summary="会务员封袋：填会员和袋里卡号，逐卡核对（归该会员且不在其他袋），通过即发领袋单；一张不符整袋退回")
@app.post("/bags", tags=["代管袋·封袋与拆袋"], status_code=201,
          summary="封袋的集合根路径别名：POST /bags（请求体同 /bags/seal）")
def seal_bag(body: BagSealCreate, conn=Depends(get_conn)) -> dict[str, Any]:
    return bag_domain.seal_bag(conn, body.member, body.card_nos, body.operator)


@app.get("/bags", tags=["代管袋·封袋与拆袋"],
         summary="列出代管袋（可按 status=sealed/void/picked_up/unsealed 或 member 过滤）")
def list_bags(status: str | None = None, member: str | None = None,
              conn=Depends(get_conn)) -> list[dict[str, Any]]:
    return bag_domain.list_bags(conn, status, member)


@app.get("/bags/pending-unseal", tags=["代管袋·封袋与拆袋"],
         summary="查待拆（已作废）的袋：逐袋列出转过手的卡及其现持有人与转手链")
@app.get("/bags/pending", tags=["代管袋·封袋与拆袋"],
         summary="/bags/pending-unseal 的短路径别名（同一待拆袋清单）")
def list_pending_unseal(conn=Depends(get_conn)) -> dict[str, Any]:
    return bag_domain.list_pending_unseal(conn)


@app.get("/bags/{bag_no}", tags=["代管袋·封袋与拆袋"],
         summary="查看单个袋：状态、领袋单、袋内卡（封袋持有人/现持有人/转手记录）与事件流水")
def get_bag(bag_no: str, conn=Depends(get_conn)) -> dict[str, Any]:
    return bag_domain.get_bag_detail(conn, bag_no)


@app.post("/bags/{bag_no}/unseal", tags=["代管袋·封袋与拆袋"],
          summary="柜台确认拆袋：仅作废袋可拆；拆袋后袋内卡解除占用才能重新装袋（重复调用幂等回放）")
@app.post("/bags/{bag_no}/open", tags=["代管袋·封袋与拆袋"],
          summary="/bags/{bag_no}/unseal 的别名（确认拆袋/开袋）")
def unseal_bag(bag_no: str, body: BagUnsealCreate | None = Body(default=None),
                conn=Depends(get_conn)) -> dict[str, Any]:
    return bag_domain.unseal_bag(conn, bag_no, body.operator if body is not None else None)


@app.post("/bags/{bag_no}/claim", tags=["领袋单·柜台领取"],
          summary="按袋号领袋的别名：POST /bags/{bag_no}/claim（等价于 /pickups/claim 填该单号/袋号）")
@app.post("/bags/{bag_no}/pickup", tags=["领袋单·柜台领取"],
          summary="按袋号领袋的另一别名：POST /bags/{bag_no}/pickup")
def claim_bag_by_path(bag_no: str, conn=Depends(get_conn)) -> dict[str, Any]:
    return bag_domain.claim_pickup(conn, bag_no)


# ---------------------------------------------------------------------------
# 领袋单：会员凭单整袋领取 / 回执回放 / 查询
# ---------------------------------------------------------------------------

@app.post("/pickups/claim", tags=["领袋单·柜台领取"],
          summary="会员凭领袋单号（order_no 或 pickup_no）一次领走整袋；首次领成放行出回执，再扫原单只回原回执，作废单 409")
def claim_pickup(body: PickupClaimCreate, conn=Depends(get_conn)) -> dict[str, Any]:
    code = (body.pickup_no or body.order_no or "").strip()
    if not code:
        raise domain.DomainError("请提供领袋单号（pickup_no 或 order_no）", 400)
    return bag_domain.claim_pickup(conn, code)


@app.post("/pickups/{pickup_no}/claim", tags=["领袋单·柜台领取"],
          summary="路径式领袋：POST /pickups/{pickup_no}/claim（单号也可填袋号）")
@app.post("/pickups/{pickup_no}", tags=["领袋单·柜台领取"],
          summary="路径式领袋的简短别名：POST /pickups/{pickup_no}")
def claim_pickup_by_path(pickup_no: str, conn=Depends(get_conn)) -> dict[str, Any]:
    return bag_domain.claim_pickup(conn, pickup_no)


@app.get("/pickups", tags=["领袋单·柜台领取"], summary="列出全部领袋单及其袋状态")
def list_pickups(conn=Depends(get_conn)) -> list[dict[str, Any]]:
    return bag_domain.list_pickup_orders(conn)


@app.get("/pickups/{pickup_no}", tags=["领袋单·柜台领取"],
         summary="按领袋单号查询领袋单与对应袋详情（单号或袋号均可）")
def get_pickup(pickup_no: str, conn=Depends(get_conn)) -> dict[str, Any]:
    return bag_domain.get_pickup_detail(conn, pickup_no)
