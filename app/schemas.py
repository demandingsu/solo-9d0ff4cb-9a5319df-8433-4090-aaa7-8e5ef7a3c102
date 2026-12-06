"""请求体模型与基础清洗。"""
from __future__ import annotations

from pydantic import BaseModel, Field, field_validator


class CardCreate(BaseModel):
    card_no: str = Field(min_length=1, max_length=64, description="卡号，全局唯一")
    initial_holder: str = Field(min_length=1, max_length=64, description="初始持有人（姓名/编号）")

    @field_validator("card_no", "initial_holder")
    @classmethod
    def _strip_required(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("不能为空字符串")
        return v


class ExchangeCreate(BaseModel):
    order_no: str | None = Field(
        default=None, max_length=64, description="换卡单号；留空则自动生成 EX-00001"
    )
    party_a: str = Field(min_length=1, max_length=64, description="甲方（出 card_a 的人）")
    card_a: str = Field(min_length=1, max_length=64, description="甲方现持的卡号")
    party_b: str = Field(min_length=1, max_length=64, description="乙方（出 card_b 的人）")
    card_b: str = Field(min_length=1, max_length=64, description="乙方现持的卡号")

    @field_validator("party_a", "card_a", "party_b", "card_b")
    @classmethod
    def _strip_required(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("不能为空字符串")
        return v

    @field_validator("order_no")
    @classmethod
    def _strip_optional(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        return v or None


class ReturnListCreate(BaseModel):
    original_order_no: str = Field(min_length=1, max_length=64, description="要退的原换卡单号")

    @field_validator("original_order_no")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("原换卡单号不能为空")
        return v
