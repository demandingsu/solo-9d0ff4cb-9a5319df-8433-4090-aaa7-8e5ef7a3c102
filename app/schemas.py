"""请求体模型与基础清洗。"""
from __future__ import annotations

from pydantic import BaseModel, Field, field_validator, model_validator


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


class BagSealCreate(BaseModel):
    """会务员封袋请求：会员 + 袋里的卡号清单。"""

    member: str = Field(min_length=1, max_length=64, description="会员姓名/编号；袋内每张卡的现持有人都必须是该会员")
    card_nos: list[str] | None = Field(
        default=None, min_length=1, max_length=200,
        description="袋内卡号清单（至少 1 张，同一次请求不得重复）；规范字段名",
    )
    cards: list[str] | None = Field(
        default=None, min_length=1, max_length=200,
        description="card_nos 的兼容别名字段（同样为卡号清单）",
    )
    operator: str | None = Field(default=None, max_length=64, description="封袋会务员（可选，记入袋流水）")

    @field_validator("member", "operator")
    @classmethod
    def _strip_person(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        return v or None

    @model_validator(mode="after")
    def _resolve_and_clean_cards(self) -> "BagSealCreate":
        # card_nos 优先；缺省时接受常见别名 cards。
        raw = self.card_nos if self.card_nos is not None else self.cards
        if raw is None:
            raise ValueError("card_nos（袋内卡号清单）不能为空")
        cleaned = [c.strip() for c in raw]
        if any(not c for c in cleaned):
            raise ValueError("卡号不能为空字符串")
        if len(cleaned) != len(set(cleaned)):
            dup = sorted({c for c in cleaned if cleaned.count(c) > 1})
            raise ValueError(f"同一次封袋不能重复装同一张卡：{', '.join(dup)}")
        self.card_nos = cleaned
        return self


class PickupClaimCreate(BaseModel):
    """会员柜台领袋：领袋单号（pickup_no；兼容字段名 order_no）。"""

    pickup_no: str | None = Field(default=None, max_length=64, description="领袋单号 PK-...（封袋通过时发放）")
    order_no: str | None = Field(default=None, max_length=64, description="领袋单号的兼容字段名")

    @field_validator("pickup_no", "order_no")
    @classmethod
    def _strip_code(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        return v or None


class BagUnsealCreate(BaseModel):
    """柜台确认拆袋（仅作废袋需要）；operator 可选。"""

    operator: str | None = Field(default=None, max_length=64, description="确认拆袋的柜台/会务员（可选）")

    @field_validator("operator")
    @classmethod
    def _strip_operator(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        return v or None
