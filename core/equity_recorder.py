"""账户净值定时记录器。

每天在指定时刻（默认 00:00 北京时间）将账户净值写入 CSV 文件，
便于追踪权益变化趋势。

记录文件：data/equity_log.csv
字段：date, time, total_equity, currency
"""

from __future__ import annotations

import asyncio
import csv
import logging
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from adapters.okx_client import OKXRestClient

logger = logging.getLogger(__name__)

_CST = ZoneInfo("Asia/Shanghai")
_LOG_PATH = Path(__file__).parent.parent / "data" / "equity_log.csv"
_HEADER = ["date", "time", "total_equity", "currency"]


class EquityRecorder:
    """后台异步任务：每天定时记录账户净值到 CSV。"""

    def __init__(self, client: "OKXRestClient", record_time: str = "00:00") -> None:
        self._client = client
        hour, minute = record_time.split(":")
        self._record_hour = int(hour)
        self._record_minute = int(minute)
        self._last_recorded: date | None = None
        self._task: asyncio.Task | None = None

        _LOG_PATH.parent.mkdir(exist_ok=True)
        if not _LOG_PATH.exists():
            with open(_LOG_PATH, "w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow(_HEADER)
            logger.info(f"净值记录文件已创建: {_LOG_PATH}")

    def start(self) -> None:
        self._task = asyncio.ensure_future(self._loop())
        logger.info(
            f"净值记录器已启动，每日 {self._record_hour:02d}:{self._record_minute:02d} 北京时间记录"
        )

    def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()

    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(60)
                now = datetime.now(_CST)
                if (
                    now.hour == self._record_hour
                    and now.minute == self._record_minute
                    and self._last_recorded != now.date()
                ):
                    await self._record(now)
                    self._last_recorded = now.date()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"净值记录异常: {e}", exc_info=e)

    async def _record(self, now: datetime) -> None:
        try:
            balance = await self._client.get_account_balance()
        except Exception as e:
            logger.warning(f"净值记录跳过：获取账户余额失败 {e}")
            return

        total_eq = balance.get("total_equity")
        if total_eq is None:
            logger.warning("净值记录跳过：total_equity 为空")
            return

        with open(_LOG_PATH, "a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow([
                now.strftime("%Y-%m-%d"),
                now.strftime("%H:%M:%S"),
                total_eq,
                "USDT",
            ])
        logger.info(f"账户净值已记录: {total_eq} USDT → {_LOG_PATH.name}")
