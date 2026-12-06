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

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from . import domain
from .db import connect, init_db
from .schemas import CardCreate, ExchangeCreate, ReturnListCreate


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="集卡换卡退回系统",
    description=(
        "登记卡号与初始持有人；登记“两人各出一张卡”的换卡单并按双方现持卡号核对入账。"
        "凭原单号生成退回清单：前向闭包拉入之后办成且未退的牵连换卡单，"
        "按从新到旧、可实际还卡的顺序给出“谁把哪张卡还给谁”。"
        "确认时重算范围：变化则出新清单且本次不入账；无关新换卡不影响确认。"
        "确认在一个事务内更新整份清单的持卡人，重复确认幂等。"
    ),
    version="1.0.0",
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
