"""OKX 适配层：REST 客户端 + WebSocket 客户端。

OKXRestClient  — 封装所有 REST 接口（下单、止损、持仓、账户、行情）
OKXWebSocketClient — 订阅 K 线频道，自动重连
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

import aiohttp
import websockets
from websockets.exceptions import ConnectionClosed

logger = logging.getLogger(__name__)

_BASE_URL = "https://www.okx.com"
_WS_BUSINESS_URL = "wss://ws.okx.com:8443/ws/v5/business"
_RECONNECT_DELAYS = [3, 5, 10, 30, 60]
_PING_INTERVAL = 20


# ── 工具函数 ──────────────────────────────────────────────────────────────

def _utc_timestamp() -> str:
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def _fmt_num(v: float) -> str:
    """将浮点数格式化为定点字符串，杜绝科学计数法。

    OKX 交易接口不接受科学计数法（如 '1e-04'）。
    使用 :.8f 保证 8 位小数精度，再去除多余尾零。
    示例：0.0001 → '0.0001'，1.5 → '1.5'，100.0 → '100'
    """
    return f"{v:.8f}".rstrip("0").rstrip(".")


# ── OKXRestClient ──────────────────────────────────────────────────────────


class OKXRestClient:
    """封装 OKX REST API：鉴权、下单、止损 Algo、持仓、账户、行情。"""

    def __init__(
        self,
        api_key: str,
        secret_key: str,
        passphrase: str,
        demo: bool = False,
    ) -> None:
        self.api_key = api_key
        self.secret_key = secret_key
        self.passphrase = passphrase
        self.demo = demo
        self._session: Optional[aiohttp.ClientSession] = None

    async def _get_session(self) -> aiohttp.ClientSession:
        """返回复用的 ClientSession，首次调用时在事件循环内懒初始化。"""
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def close(self) -> None:
        """关闭底层 TCP 连接池，应在引擎停止时调用。"""
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    # ── 鉴权 ──────────────────────────────────────────────────────────────

    def _sign(self, timestamp: str, method: str, path: str, body: str = "") -> str:
        message = timestamp + method.upper() + path + body
        mac = hmac.new(
            self.secret_key.encode("utf-8"),
            message.encode("utf-8"),
            digestmod=hashlib.sha256,
        )
        return base64.b64encode(mac.digest()).decode("utf-8")

    def _auth_headers(self, method: str, path: str, body: str = "") -> Dict[str, str]:
        ts = _utc_timestamp()
        headers = {
            "OK-ACCESS-KEY":        self.api_key,
            "OK-ACCESS-SIGN":       self._sign(ts, method, path, body),
            "OK-ACCESS-TIMESTAMP":  ts,
            "OK-ACCESS-PASSPHRASE": self.passphrase,
            "Content-Type":         "application/json",
        }
        if self.demo:
            headers["x-simulated-trading"] = "1"
        return headers

    # ── 内部 HTTP 工具 ─────────────────────────────────────────────────────

    async def _get(self, path: str, auth: bool = True) -> Dict[str, Any]:
        headers = self._auth_headers("GET", path) if auth else {}
        async with (await self._get_session()).get(_BASE_URL + path, headers=headers) as resp:
            return await resp.json()

    async def _post(self, path: str, payload) -> Dict[str, Any]:
        body = json.dumps(payload)
        headers = self._auth_headers("POST", path, body)
        async with (await self._get_session()).post(_BASE_URL + path, headers=headers, data=body) as resp:
            return await resp.json()

    # ── 账户 ──────────────────────────────────────────────────────────────

    async def get_account_balance(self) -> Dict[str, Any]:
        """查询账户余额，返回汇总信息。

        Returns:
            {
                "total_equity": float,      # 总权益（USD）
                "unrealized_pnl": float,    # 未实现盈亏
                "available_equity": float,  # 可用保证金
                "details": [...]            # 各币种明细
            }
        """
        data = await self._get("/api/v5/account/balance")
        if data.get("code") != "0" or not data.get("data"):
            logger.error("get_account_balance 失败: %s", data)
            return {}

        account = data["data"][0]
        total_eq = float(account.get("totalEq") or 0)
        details = account.get("details", [])
        unrealized_pnl = sum(float(d.get("upl") or 0) for d in details)
        avail_eq = sum(float(d.get("availEq") or 0) for d in details)

        return {
            "total_equity": round(total_eq, 4),
            "unrealized_pnl": round(unrealized_pnl, 4),
            "available_equity": round(avail_eq, 4),
            "details": details,
        }

    # ── 持仓 ──────────────────────────────────────────────────────────────

    async def get_positions(self, inst_id: Optional[str] = None) -> Optional[List[Dict[str, Any]]]:
        """查询当前持仓。

        Returns:
            持仓列表（可能为空列表 [] 表示真实无持仓）；
            None 表示 API 请求失败，调用方必须忽略此次结果、保留上次状态。
        """
        path = "/api/v5/account/positions"
        if inst_id:
            path += f"?instType=SWAP&instId={inst_id}"
        else:
            path += "?instType=SWAP"
        data = await self._get(path)
        if data.get("code") != "0":
            logger.error("get_positions 失败（返回 None，保留上次持仓状态）: %s", data)
            return None
        return data.get("data", [])

    # ── 下单 ──────────────────────────────────────────────────────────────

    async def place_order(
        self,
        inst_id: str,
        side: str,       # "buy" | "sell"
        pos_side: str,   # "long" | "short" | "net"
        ord_type: str,   # "market" | "limit"
        sz: float,
        price: Optional[float] = None,
        td_mode: str = "cross",
    ) -> Optional[str]:
        """下单（市价/限价），返回 ordId，失败返回 None。"""
        payload: Dict[str, Any] = {
            "instId":  inst_id,
            "tdMode":  td_mode,
            "side":    side,
            "posSide": pos_side,
            "ordType": ord_type,
            "sz":      _fmt_num(sz),
        }
        if ord_type == "limit" and price is not None:
            payload["px"] = _fmt_num(price)

        data = await self._post("/api/v5/trade/order", payload)
        if data.get("code") != "0":
            logger.error("place_order 失败 %s %s: %s", inst_id, side, data)
            return None

        items = data.get("data", [])
        if not items or items[0].get("sCode") != "0":
            logger.error("place_order sCode 异常 %s: %s", inst_id, items)
            return None

        ord_id = items[0].get("ordId")
        logger.info("下单成功: %s %s %s sz=%s ordId=%s", inst_id, side, ord_type, sz, ord_id)
        return ord_id

    async def cancel_order(self, inst_id: str, ord_id: str) -> bool:
        """撤销普通订单。"""
        data = await self._post("/api/v5/trade/cancel-order", {
            "instId": inst_id,
            "ordId":  ord_id,
        })
        ok = data.get("code") == "0"
        if not ok:
            logger.warning("cancel_order 失败 %s %s: %s", inst_id, ord_id, data)
        return ok

    # ── 平仓（close-position 接口）────────────────────────────────────────

    async def close_position(
        self,
        inst_id: str,
        mgn_mode: str,
        pos_side: str,
    ) -> bool:
        """市价平仓（全部）。"""
        payload: Dict[str, Any] = {
            "instId":  inst_id,
            "mgnMode": mgn_mode,
            "posSide": pos_side,
        }
        data = await self._post("/api/v5/trade/close-position", payload)
        ok = data.get("code") == "0"
        if ok:
            logger.info("平仓成功: %s %s", inst_id, pos_side)
        else:
            logger.error("平仓失败 %s %s: %s", inst_id, pos_side, data)
        return ok

    # ── Algo 止损单 ────────────────────────────────────────────────────────

    async def place_stop_algo(
        self,
        inst_id: str,
        side: str,           # "sell"（平多）或 "buy"（平空）
        pos_side: str,       # "long" | "short" | "net"
        sz: float,
        sl_trigger_px: float,
        td_mode: str = "cross",
    ) -> Optional[str]:
        """挂止损 Algo 单（条件单，市价止损），返回 algoId，失败返回 None。"""
        payload: Dict[str, Any] = {
            "instId":          inst_id,
            "tdMode":          td_mode,
            "side":            side,
            "posSide":         pos_side,
            "ordType":         "conditional",
            "sz":              _fmt_num(sz),
            "slTriggerPx":     _fmt_num(sl_trigger_px),
            "slOrdPx":         "-1",   # -1 = 市价执行
            "slTriggerPxType": "last",
        }
        data = await self._post("/api/v5/trade/order-algo", payload)
        if data.get("code") != "0":
            logger.error("place_stop_algo 失败 %s: %s", inst_id, data)
            return None

        items = data.get("data", [])
        if not items or items[0].get("sCode") != "0":
            logger.error("place_stop_algo sCode 异常 %s: %s", inst_id, items)
            return None

        algo_id = items[0].get("algoId")
        logger.info("止损 Algo 单已挂: %s @ %s algoId=%s", inst_id, sl_trigger_px, algo_id)
        return algo_id

    async def cancel_algo_order(self, inst_id: str, algo_id: str) -> bool:
        """撤销止损 Algo 单。"""
        data = await self._post("/api/v5/trade/cancel-algos", [
            {"instId": inst_id, "algoId": algo_id}
        ])
        if data.get("code") == "0":
            return True
        # 51403: 订单不存在或已完成——止损单已被市场触发，属正常流程，无需告警
        svc_code = (data.get("data") or [{}])[0].get("sCode", "")
        if svc_code == "51403":
            logger.debug(
                "cancel_algo_order: %s %s 已触发/已完成，无需撤销 (51403)", inst_id, algo_id
            )
            return True
        logger.warning("cancel_algo_order 失败 %s %s: %s", inst_id, algo_id, data)
        return False

    async def get_pending_algo_orders(
        self, inst_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """查询挂起的 Algo 止损单。"""
        path = "/api/v5/trade/orders-algo-pending?ordType=conditional"
        if inst_id:
            path += f"&instId={inst_id}"
        data = await self._get(path)
        if data.get("code") != "0":
            logger.error("get_pending_algo_orders 失败: %s", data)
            return []
        return data.get("data", [])

    # ── 行情 ──────────────────────────────────────────────────────────────

    async def get_candles(
        self,
        inst_id: str,
        bar: str,
        limit: int = 200,
    ) -> List[list]:
        """获取历史 K 线（无需鉴权）。返回时间正序列表。

        每项格式: [ts, open, high, low, close, vol, volCcy, volCcyQuote, confirm]
        """
        path = f"/api/v5/market/candles?instId={inst_id}&bar={bar}&limit={limit}"
        data = await self._get(path, auth=False)
        if data.get("code") != "0":
            logger.error("get_candles 失败 %s %s: %s", inst_id, bar, data)
            return []
        return list(reversed(data.get("data", [])))

    async def get_ticker(self, inst_id: str) -> Dict[str, Any]:
        """获取最新行情（last price 等）。"""
        path = f"/api/v5/market/ticker?instId={inst_id}"
        data = await self._get(path, auth=False)
        if data.get("code") != "0" or not data.get("data"):
            return {}
        return data["data"][0]


# ── OKXWebSocketClient ─────────────────────────────────────────────────────


class OKXWebSocketClient:
    """订阅 OKX business WebSocket 的 K 线频道，自动重连。

    on_candle 回调签名：
        async def handler(channel: str, inst_id: str, raw: list) -> None
    on_connected 回调签名（可选）：
        async def on_connected() -> None
    on_disconnected 回调签名（可选）：
        async def on_disconnected() -> None
    on_reconnect 回调签名（可选，用于重建缓冲区）：
        async def on_reconnect() -> None
    """

    def __init__(
        self,
        on_candle: Callable[[str, str, list], Awaitable[None]],
        on_connected: Optional[Callable[[], Awaitable[None]]] = None,
        on_disconnected: Optional[Callable[[], Awaitable[None]]] = None,
        on_reconnect: Optional[Callable[[], Awaitable[None]]] = None,
    ):
        self._on_candle = on_candle
        self._on_connected = on_connected
        self._on_disconnected = on_disconnected
        self._on_reconnect = on_reconnect
        self._subscriptions: List[Dict[str, str]] = []

    def add_subscription(self, channel: str, inst_id: str) -> None:
        self._subscriptions.append({"channel": channel, "instId": inst_id})

    async def _subscribe(self, ws) -> None:
        msg = {"op": "subscribe", "args": self._subscriptions}
        await ws.send(json.dumps(msg))
        logger.info("已发送订阅请求，共 %d 个频道", len(self._subscriptions))

    async def _handle_message(self, raw: str) -> None:
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            return

        if "event" in msg:
            event = msg["event"]
            if event == "subscribe":
                logger.info("订阅成功: %s", msg.get("arg"))
            elif event == "error":
                logger.error("WebSocket 错误事件: %s", msg)
            return

        arg = msg.get("arg", {})
        channel = arg.get("channel", "")
        inst_id = arg.get("instId", "")
        for item in msg.get("data", []):
            await self._on_candle(channel, inst_id, item)

    async def run(self) -> None:
        """启动 WebSocket 连接，断线后自动重连。此协程永久运行，直到外部取消。"""
        attempt = 0

        while True:
            delay = _RECONNECT_DELAYS[min(attempt, len(_RECONNECT_DELAYS) - 1)]
            is_reconnect = attempt > 0
            if is_reconnect:
                logger.info("等待 %ds 后发起第 %d 次重连…", delay, attempt)
                await asyncio.sleep(delay)
                if self._on_disconnected:
                    try:
                        await self._on_disconnected()
                    except Exception:
                        pass

            try:
                async with websockets.connect(
                    _WS_BUSINESS_URL,
                    ping_interval=_PING_INTERVAL,
                    ping_timeout=10,
                    close_timeout=5,
                ) as ws:
                    attempt = 0
                    logger.info("WebSocket 已连接: %s", _WS_BUSINESS_URL)
                    await self._subscribe(ws)

                    if self._on_connected:
                        try:
                            await self._on_connected()
                        except Exception:
                            pass

                    if is_reconnect and self._on_reconnect:
                        try:
                            await self._on_reconnect()
                        except Exception:
                            pass

                    async for message in ws:
                        await self._handle_message(message)

            except ConnectionClosed as e:
                logger.warning("WebSocket 连接关闭: %s", e)
            except (OSError, ConnectionError) as e:
                logger.warning("WebSocket 网络错误: %s", e)
            except asyncio.CancelledError:
                logger.info("WebSocket 任务已取消")
                raise
            except Exception as e:
                logger.exception("WebSocket 未预期的异常: %s", e)

            attempt += 1
