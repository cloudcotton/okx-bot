"""API 请求 / 响应的 Pydantic 模型。"""

from __future__ import annotations

from typing import Optional
from pydantic import BaseModel


class HealthResponse(BaseModel):
    connected: bool
    running: bool


class OpenPositionRequest(BaseModel):
    inst_id: str
    direction: str          # "long" | "short"
    qty: float
    order_type: str = "market"    # "market" | "limit"
    limit_price: Optional[float] = None
    stop_price: Optional[float] = None


class ManualCloseRequest(BaseModel):
    inst_id: str
    order_type: str = "market"
    limit_price: Optional[float] = None


class SetStopRequest(BaseModel):
    inst_id: str
    stop_price: float


class CancelStopRequest(BaseModel):
    inst_id: str


class UpdateStrategyRequest(BaseModel):
    signal_cooldown_sec: Optional[int] = None
    signal_enabled: Optional[bool] = None


class SetReversalRequest(BaseModel):
    inst_id: str
    buy_target: Optional[float] = None    # None=不变, 0=清空, >0=设置抄底价
    sell_target: Optional[float] = None   # None=不变, 0=清空, >0=设置摸顶价
    qty: Optional[float] = None           # None=不变, >0=更新开仓数量


class UpdateNotifyRequest(BaseModel):
    enabled: Optional[bool] = None
    telegram_bot_token: Optional[str] = None
    telegram_chat_id: Optional[str] = None
    min_interval_sec: Optional[int] = None
