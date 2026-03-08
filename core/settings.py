"""配置加载与持久化。

运行时所有模块通过 get_settings() 获取唯一的 Settings 单例。
支持通过 save_settings() 热更新部分字段（写回 config.yaml）。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, field_validator

load_dotenv()

_CONFIG_PATH = Path(__file__).parent.parent / "config.yaml"

# ── Pydantic 模型 ──────────────────────────────────────────────────────────


class OKXConfig(BaseModel):
    api_key: str = ""
    secret_key: str = ""
    passphrase: str = ""
    demo: bool = False


class ContractConfig(BaseModel):
    instId: str                    # OKX 合约 ID，如 "BTC-USDT-SWAP"
    timeframe: str = "15m"
    enabled: bool = True

    @field_validator("timeframe")
    @classmethod
    def _validate_tf(cls, v: str) -> str:
        valid = {"1m", "3m", "5m", "15m", "30m", "1h", "1H", "2h", "2H",
                 "4h", "4H", "6h", "6H", "12h", "12H", "1d", "1D"}
        if v not in valid:
            raise ValueError(f"timeframe 不合法: {v!r}")
        return v

    @property
    def key(self) -> str:
        return self.instId

    @property
    def channel(self) -> str:
        """WebSocket 频道名，如 candle15m, candle1H"""
        _map = {
            "1m": "candle1m", "3m": "candle3m", "5m": "candle5m",
            "15m": "candle15m", "30m": "candle30m",
            "1h": "candle1H", "1H": "candle1H",
            "2h": "candle2H", "2H": "candle2H",
            "4h": "candle4H", "4H": "candle4H",
            "6h": "candle6H", "6H": "candle6H",
            "12h": "candle12H", "12H": "candle12H",
            "1d": "candle1D", "1D": "candle1D",
        }
        return _map.get(self.timeframe, f"candle{self.timeframe}")

    @property
    def bar(self) -> str:
        """REST API 使用的 bar 格式"""
        _map = {
            "1h": "1H", "2h": "2H", "4h": "4H",
            "6h": "6H", "12h": "12H", "1d": "1D",
        }
        return _map.get(self.timeframe, self.timeframe)


class StrategyConfig(BaseModel):
    signal_enabled: bool = True
    signal_cooldown_sec: int = 30


class NotifyConfig(BaseModel):
    enabled: bool = True
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    min_interval_sec: int = 10


class EquityLogConfig(BaseModel):
    enabled: bool = True
    record_time: str = "00:00"


class Settings(BaseModel):
    okx: OKXConfig = OKXConfig()
    contracts: list[ContractConfig] = []
    pos_side_mode: str = "long_short"   # "long_short" or "net"
    td_mode: str = "cross"              # "cross" or "isolated"
    strategy: StrategyConfig = StrategyConfig()
    notify: NotifyConfig = NotifyConfig()
    equity_log: EquityLogConfig = EquityLogConfig()

    @property
    def active_contracts(self) -> list[ContractConfig]:
        return [c for c in self.contracts if c.enabled]


# ── 加载 ──────────────────────────────────────────────────────────────────

def _load_raw() -> dict:
    if not _CONFIG_PATH.exists():
        return {}
    with open(_CONFIG_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_settings() -> Settings:
    raw = _load_raw()

    # 从环境变量注入 OKX 凭证
    okx_section = raw.get("okx", {})
    if os.getenv("OKX_API_KEY"):
        okx_section["api_key"] = os.environ["OKX_API_KEY"]
    if os.getenv("OKX_SECRET_KEY"):
        okx_section["secret_key"] = os.environ["OKX_SECRET_KEY"]
    if os.getenv("OKX_PASSPHRASE"):
        okx_section["passphrase"] = os.environ["OKX_PASSPHRASE"]
    if os.getenv("OKX_DEMO"):
        okx_section["demo"] = os.environ["OKX_DEMO"].lower() in ("1", "true", "yes")
    raw["okx"] = okx_section

    # 从环境变量注入 Telegram 配置
    notify_section = raw.get("notify", {})
    if os.getenv("TELEGRAM_BOT_TOKEN"):
        notify_section["telegram_bot_token"] = os.environ["TELEGRAM_BOT_TOKEN"]
    if os.getenv("TELEGRAM_CHAT_ID"):
        notify_section["telegram_chat_id"] = os.environ["TELEGRAM_CHAT_ID"]
    raw["notify"] = notify_section

    return Settings(**raw)


def save_settings(settings: Settings) -> None:
    """将当前 settings 写回 config.yaml（敏感字段不写文件）。"""
    raw = _load_raw()
    raw["pos_side_mode"] = settings.pos_side_mode
    raw["td_mode"] = settings.td_mode
    raw["strategy"] = settings.strategy.model_dump()
    raw["notify"] = {
        k: v for k, v in settings.notify.model_dump().items()
        if k not in ("telegram_bot_token", "telegram_chat_id")
    }
    with open(_CONFIG_PATH, "w", encoding="utf-8") as f:
        yaml.dump(raw, f, allow_unicode=True, sort_keys=False)


# ── 单例 ──────────────────────────────────────────────────────────────────

_settings: Optional[Settings] = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = load_settings()
    return _settings
