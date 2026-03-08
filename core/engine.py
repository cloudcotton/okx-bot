"""交易引擎：协调合约监控、信号检测、下单执行。

功能：
  1. 止损监控   — 双K止损，自动市价平仓
  2. 手动开仓   — 市价/限价，开仓后可自动挂 OKX Algo 止损单
  3. 止损管理   — 设置/修改止损价（OKX 条件单）
  4. 手动平仓   — 市价平仓 + 自动撤销止损单
  5. 抄底摸顶   — K线收盘时自动检测并开仓

止损双层保护：
  - OKX Algo 条件止损单：服务端执行，Bot 断线后仍有效
  - 双K止损逻辑：Bot 运行时作为辅助退出信号
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Optional

from adapters.okx_client import OKXRestClient, OKXWebSocketClient
from core.equity_recorder import EquityRecorder
from core.kline_manager import Bar, KlineBuffer
from core.notifier import TelegramNotifier
from core.settings import ContractConfig, Settings, save_settings
from core.strategy import Signal, check_signal

logger = logging.getLogger(__name__)

_POSITION_POLL_INTERVAL = 5   # 秒


def _safe_ensure_future(coro, label: str = "") -> asyncio.Task:
    """后台协程的安全包装，未捕获异常通过 done_callback 记录。"""
    task = asyncio.ensure_future(coro)

    def _on_done(t: asyncio.Task) -> None:
        if not t.cancelled() and (exc := t.exception()):
            logger.error(f"后台任务异常 [{label}]", exc_info=exc)

    task.add_done_callback(_on_done)
    return task


# ── ContractMonitor ────────────────────────────────────────────────────────


class ContractMonitor:
    """监控单个合约：K 线缓冲 + 持仓状态 + 止损单追踪。"""

    def __init__(
        self,
        cfg: ContractConfig,
        rest_client: OKXRestClient,
        notifier: Optional[TelegramNotifier],
        cooldown_sec: int,
        pos_side_mode: str,
        td_mode: str,
    ) -> None:
        self.cfg = cfg
        self.inst_id = cfg.instId
        self._client = rest_client
        self._notifier = notifier
        self._cooldown = cooldown_sec
        self._pos_side_mode = pos_side_mode
        self._td_mode = td_mode

        self.buffer = KlineBuffer()
        self._initialized: bool = False
        self._signal_enabled: bool = True

        # 持仓状态（由位置轮询器更新）
        self._position: float = 0.0          # >0 多头，<0 空头，0 平仓
        self._entry_price: Optional[float] = None
        self._pos_side: str = "net"           # "long" | "short" | "net"
        self._mgn_mode: str = "cross"
        self._unrealized_pnl: Optional[float] = None

        # OKX Algo 止损单追踪
        self._stop_algo_id: Optional[str] = None
        self._stop_price: Optional[float] = None

        # 平仓执行状态
        self._in_flight: bool = False
        self._close_lock = asyncio.Lock()
        self._open_lock = asyncio.Lock()     # 防止持仓同步延迟期间重复开仓
        self._last_signal_time: dict[str, datetime] = {}
        self._last_signal: Optional[str] = None

        # 抄底摸顶目标价
        self._buy_target: Optional[float] = None
        self._sell_target: Optional[float] = None
        self._reversal_qty: float = 1.0

    # ── 持仓更新（由引擎轮询器调用）──────────────────────────────────────

    def update_position(
        self,
        qty: float,
        avg_px: float,
        pos_side: str,
        mgn_mode: str,
        unrealized_pnl: Optional[float] = None,
    ) -> None:
        old = self._position
        self._position = qty
        self._pos_side = pos_side
        self._mgn_mode = mgn_mode
        self._unrealized_pnl = unrealized_pnl
        if qty != 0 and avg_px:
            self._entry_price = avg_px
        elif qty == 0 and old != 0:
            # 仅在持仓从非零变为零（真实平仓事件）时才清除止损状态。
            # 若 old == 0（如限价单未成交期间轮询始终返回 0），不做任何清除，
            # 保留已挂载的 Algo 止损单，避免"限价开仓+止损"组合被误撤。
            self._entry_price = None
            self._stop_price = None
            if self._stop_algo_id is not None:
                _safe_ensure_future(
                    self._cancel_stop_algo(),
                    label=f"{self.inst_id} 平仓后撤止损",
                )
        if old != qty:
            logger.info(
                f"[{self.inst_id}] 持仓: {old} → {qty}  均价={avg_px:.4f}"
                f"  posSide={pos_side}  mgnMode={mgn_mode}"
            )

    # ── K 线更新回调（由 WebSocket 客户端触发）────────────────────────────

    def on_candle_update(self, raw: list) -> None:
        """处理 OKX WebSocket 推送的 K 线数据。

        raw 格式: [ts, open, high, low, close, vol, volCcy, volCcyQuote, confirm]
        confirm: "0" = 成形中，"1" = 已完成
        """
        try:
            ts      = int(raw[0])
            o, h, l, c = float(raw[1]), float(raw[2]), float(raw[3]), float(raw[4])
            vol     = float(raw[5])
            confirm = raw[8] == "1"

            bar = Bar(
                time=str(datetime.fromtimestamp(ts / 1000)),
                open=o, high=h, low=l, close=c, volume=vol,
            )

            if confirm:
                # K 线已完结：加入 completed 队列
                self.buffer.add_completed(bar)
                self._check_reversal_entry(bar)
                logger.debug(
                    f"[{self.inst_id}] K线完结 close={c} high={h} low={l}"
                )
            else:
                # K 线成形中：更新 current
                if not self._initialized:
                    self._initialized = True
                    logger.info(
                        f"[{self.inst_id}] 首根成形K线已接收"
                        f"（已完成={len(self.buffer.completed)} 根"
                        f", ready={self.buffer.ready}）"
                    )
                self.buffer.update_current(bar)

        except Exception as e:
            logger.error(f"[{self.inst_id}] K线更新异常: {e}")
            return

        self._check_and_fire()

    def _check_and_fire(self) -> None:
        """双K止损检测。"""
        if not self._signal_enabled:
            return
        signal = check_signal(self.buffer, self._position)
        if signal is None:
            return
        now = datetime.now()
        last = self._last_signal_time.get(signal.value)
        if last and (now - last).total_seconds() < self._cooldown:
            return
        if self._in_flight:
            return
        self._in_flight = True
        self._last_signal_time[signal.value] = now
        self._last_signal = signal.value
        logger.info(f"[{self.inst_id}] 双K止损信号: {signal.value} 持仓={self._position}")
        _safe_ensure_future(
            self._execute_close(signal, reason="双K止损"),
            label=f"{self.inst_id} _execute_close",
        )

    def _check_reversal_entry(self, bar: Bar) -> None:
        """K 线收盘时检查抄底/摸顶开仓信号。"""
        if not self._signal_enabled:
            return
        if self._position != 0:
            return

        buy_triggered = sell_triggered = False
        buy_target = sell_target = None

        if self._buy_target is not None and bar.low < self._buy_target:
            buy_target = self._buy_target
            self._buy_target = None
            buy_triggered = True

        if self._sell_target is not None and bar.high > self._sell_target:
            sell_target = self._sell_target
            self._sell_target = None
            sell_triggered = True

        if buy_triggered and sell_triggered:
            logger.warning(
                f"[{self.inst_id}] 抄底价 {buy_target:.4f} 与摸顶价 {sell_target:.4f} "
                f"在同一K线同时被突破，信号矛盾，两者均清零不开仓"
            )
            return

        if buy_triggered:
            if bar.close >= buy_target:
                logger.info(
                    f"[{self.inst_id}] 抄底信号: low={bar.low:.4f} < {buy_target:.4f},"
                    f" close={bar.close:.4f} >= {buy_target:.4f} → 买入 {self._reversal_qty} 张"
                )
                _safe_ensure_future(
                    self._execute_open("long", buy_target),
                    label=f"{self.inst_id} _execute_open(long)",
                )
            else:
                logger.info(
                    f"[{self.inst_id}] 抄底价 {buy_target:.4f} 被突破，"
                    f"收盘 {bar.close:.4f} 未回升 → 清零不开仓"
                )

        if sell_triggered:
            if bar.close <= sell_target:
                logger.info(
                    f"[{self.inst_id}] 摸顶信号: high={bar.high:.4f} > {sell_target:.4f},"
                    f" close={bar.close:.4f} <= {sell_target:.4f} → 卖出 {self._reversal_qty} 张"
                )
                _safe_ensure_future(
                    self._execute_open("short", sell_target),
                    label=f"{self.inst_id} _execute_open(short)",
                )
            else:
                logger.info(
                    f"[{self.inst_id}] 摸顶价 {sell_target:.4f} 被突破，"
                    f"收盘 {bar.close:.4f} 未回落 → 清零不开仓"
                )

    async def _execute_open(self, direction: str, trigger_price: float) -> None:
        """市价开仓（抄底/摸顶）。
        使用 _open_lock 防止持仓轮询延迟期间重复信号导致仓位倍增。
        """
        if self._open_lock.locked():
            logger.warning(f"[{self.inst_id}] 开仓已在进行中，丢弃重复信号")
            return
        async with self._open_lock:
            # 双重检查：拿到锁之后再确认仍然无持仓
            if self._position != 0:
                logger.warning(f"[{self.inst_id}] 抄底/摸顶开仓跳过：已有持仓 {self._position}")
                return
            label = "抄底" if direction == "long" else "摸顶"
            side = "buy" if direction == "long" else "sell"
            pos_side = "long" if direction == "long" else "short"
            if self._pos_side_mode == "net":
                pos_side = "net"
            try:
                ord_id = await self._client.place_order(
                    inst_id=self.inst_id,
                    side=side,
                    pos_side=pos_side,
                    ord_type="market",
                    sz=self._reversal_qty,
                    td_mode=self._td_mode,
                )
                if ord_id:
                    logger.info(
                        f"[{self.inst_id}] {label} 开仓指令已发送: {direction} "
                        f"{self._reversal_qty} 张 触发价={trigger_price:.4f} ordId={ord_id}"
                    )
                    if self._notifier:
                        side_zh = "多" if direction == "long" else "空"
                        self._notifier.send(
                            f"🎯 <b>{label}开仓</b>\n"
                            f"合约: <code>{self.inst_id}</code>\n"
                            f"方向: {side_zh}  数量: {self._reversal_qty} 张\n"
                            f"触发价: {trigger_price:.4f}"
                        )
            except Exception as e:
                logger.error(f"[{self.inst_id}] {label} 开仓异常: {e}")

    async def _execute_close(self, signal: Signal, reason: str = "") -> None:
        """双K止损触发的自动平仓。
        撤止损单与发平仓单并发执行，消除串行等待引入的滑点。
        """
        if self._close_lock.locked():
            logger.debug(f"[{self.inst_id}] 平仓已在进行中，丢弃重复信号")
            self._in_flight = False
            return
        async with self._close_lock:
            pos_qty = self._position
            pos_side = self._pos_side
            mgn_mode = self._mgn_mode
            try:
                # 并发：撤止损 Algo 单 + 市价平仓，不让撤单延迟拖累平仓时机
                results = await asyncio.gather(
                    self._cancel_stop_algo(),
                    self._client.close_position(self.inst_id, mgn_mode, pos_side),
                    return_exceptions=True,
                )
                cancel_err = results[0]
                close_result = results[1]

                if isinstance(cancel_err, Exception):
                    logger.warning(f"[{self.inst_id}] 撤止损单异常（平仓仍继续）: {cancel_err}")
                if isinstance(close_result, Exception):
                    raise close_result

                success = bool(close_result)
                if success and self._notifier:
                    price = self.buffer.current.close if self.buffer.current else 0.0
                    self._notifier.notify_close(
                        inst_id=self.inst_id,
                        direction=signal.value,
                        qty=abs(pos_qty),
                        price=price,
                    )
            except Exception as e:
                logger.error(f"[{self.inst_id}] 执行平仓异常: {e}")
            finally:
                self._in_flight = False

    # ── Algo 止损单操作 ────────────────────────────────────────────────────

    async def _cancel_stop_algo(self) -> None:
        if self._stop_algo_id is not None:
            try:
                await self._client.cancel_algo_order(self.inst_id, self._stop_algo_id)
            except Exception as e:
                logger.warning(f"[{self.inst_id}] 撤止损 Algo 单异常: {e}")
            self._stop_algo_id = None
            self._stop_price = None

    # ── 状态快照 ───────────────────────────────────────────────────────────

    def get_status(self) -> dict:
        buf = self.buffer
        current = buf.current
        k1 = buf.completed[-1] if len(buf.completed) >= 2 else None
        k2 = buf.completed[-2] if len(buf.completed) >= 2 else None
        pos = self._position
        cp = current.close if current else None

        pnl_pts: Optional[float] = None
        if pos != 0 and cp and self._entry_price:
            pnl_pts = (cp - self._entry_price) * (1 if pos > 0 else -1) * abs(pos)

        return {
            "inst_id":      self.inst_id,
            "timeframe":    self.cfg.timeframe,
            "position":     pos,
            "position_side": "long" if pos > 0 else ("short" if pos < 0 else "flat"),
            "pos_side":     self._pos_side,
            "mgn_mode":     self._mgn_mode,
            "entry_price":  self._entry_price,
            "current_price": cp,
            "pnl_pts":      round(pnl_pts, 4) if pnl_pts is not None else None,
            "unrealized_pnl": self._unrealized_pnl,
            "stop_price":   self._stop_price,
            "stop_algo_id": self._stop_algo_id,
            "klines_ready": buf.ready,
            "in_flight":    self._in_flight,
            "last_signal":  self._last_signal,
            "last_signal_time": (
                self._last_signal_time[self._last_signal].isoformat()
                if self._last_signal and self._last_signal in self._last_signal_time
                else None
            ),
            "ema20":         round(buf.ema20, 4) if buf.ema20 is not None else None,
            "current_bar":   current.to_dict() if current else None,
            "k1":            k1.to_dict() if k1 else None,
            "k2":            k2.to_dict() if k2 else None,
            "bars_buffered": len(buf.completed),
            "buy_target":    self._buy_target,
            "sell_target":   self._sell_target,
            "reversal_qty":  self._reversal_qty,
        }


# ── TradingEngine ──────────────────────────────────────────────────────────


class TradingEngine:
    """顶层引擎：管理 OKX 连接、合约监控、开仓/止损操作。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.okx_client = OKXRestClient(
            api_key=settings.okx.api_key,
            secret_key=settings.okx.secret_key,
            passphrase=settings.okx.passphrase,
            demo=settings.okx.demo,
        )
        self._monitors: dict[str, ContractMonitor] = {}
        self._notifier: Optional[TelegramNotifier] = None
        self._equity_recorder: Optional[EquityRecorder] = None
        self._ws_client: Optional[OKXWebSocketClient] = None
        self._ws_task: Optional[asyncio.Task] = None
        self._poll_task: Optional[asyncio.Task] = None
        self._running = False
        self._stopping = False
        self._ws_connected = False
        self._account_cache: dict = {}          # 账户余额缓存
        self._account_poll_counter: int = 0     # 控制账户余额拉取频率

    # ── 生命周期 ───────────────────────────────────────────────────────────

    async def start(self) -> None:
        logger.info("引擎启动中…")

        # 通知器
        nc = self.settings.notify
        if nc.enabled:
            from core.notifier import init_notifier
            self._notifier = init_notifier(
                nc.telegram_bot_token, nc.telegram_chat_id, nc.min_interval_sec
            )

        # 初始化合约监控器
        for cfg in self.settings.active_contracts:
            monitor = ContractMonitor(
                cfg=cfg,
                rest_client=self.okx_client,
                notifier=self._notifier,
                cooldown_sec=self.settings.strategy.signal_cooldown_sec,
                pos_side_mode=self.settings.pos_side_mode,
                td_mode=self.settings.td_mode,
            )
            monitor._signal_enabled = self.settings.strategy.signal_enabled
            self._monitors[cfg.key] = monitor

        # 同步初始持仓和账户余额
        await self._sync_positions()
        try:
            self._account_cache = await self.okx_client.get_account_balance()
        except Exception as e:
            logger.warning(f"初始账户余额获取失败: {e}")

        # 预热 K 线缓冲区
        await self._init_kline_buffers()

        # 启动 WebSocket
        self._ws_client = OKXWebSocketClient(
            on_candle=self._on_candle,
            on_connected=self._on_ws_connected,
            on_disconnected=self._on_ws_disconnected,
            on_reconnect=self._on_ws_reconnect,
        )
        for cfg in self.settings.active_contracts:
            self._ws_client.add_subscription(cfg.channel, cfg.instId)

        self._ws_task = _safe_ensure_future(
            self._ws_client.run(), label="ws_client.run"
        )

        # 启动持仓轮询
        self._poll_task = _safe_ensure_future(
            self._position_poll_loop(), label="_position_poll_loop"
        )

        # 净值记录
        elc = self.settings.equity_log
        if elc.enabled:
            self._equity_recorder = EquityRecorder(self.okx_client, elc.record_time)
            self._equity_recorder.start()

        self._running = True
        logger.info(f"引擎就绪，监控 {len(self._monitors)} 个合约")

    async def stop(self) -> None:
        logger.info("引擎停止中…")
        self._stopping = True
        self._running = False
        if self._equity_recorder:
            self._equity_recorder.stop()
        for task in [self._ws_task, self._poll_task]:
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        await self.okx_client.close()
        logger.info("引擎已停止")

    # ── K 线缓冲区初始化 ───────────────────────────────────────────────────

    async def _init_kline_buffers(self) -> None:
        """通过 REST 预热各合约 K 线缓冲区。

        拉取 200 根历史 K 线：EMA 属于 IIR 滤波器，冷启动误差需要足够多的
        历史数据才能衰减。仅用 20 根 SMA 种子再递推几根的结果与真实值偏差极大；
        200 根可将起始误差压缩到可忽略不计的水平（约 0.05% 量级）。
        """
        for inst_id, monitor in self._monitors.items():
            try:
                candles = await self.okx_client.get_candles(
                    inst_id, monitor.cfg.bar, limit=200
                )
                count = 0
                for raw in candles:
                    confirm = raw[8] == "1"
                    if not confirm:
                        continue
                    ts = int(raw[0])
                    bar = Bar(
                        time=str(datetime.fromtimestamp(ts / 1000)),
                        open=float(raw[1]), high=float(raw[2]),
                        low=float(raw[3]),  close=float(raw[4]),
                        volume=float(raw[5]),
                    )
                    monitor.buffer.add_completed(bar)
                    count += 1
                logger.info(
                    f"[{inst_id}] K线缓冲区预热完成"
                    f"（{count} 根已完成，ready={monitor.buffer.ready}"
                    f"，ema20={monitor.buffer.ema20}）"
                )
            except Exception as e:
                logger.error(f"[{inst_id}] K线缓冲区初始化失败: {e}")

    # ── 持仓同步 ───────────────────────────────────────────────────────────

    async def _sync_positions(self) -> None:
        """从 REST 同步全部持仓状态到各监控器。

        get_positions 返回 None（API 失败）时直接返回，保留现有状态不做任何修改。
        只有返回列表（含空列表）时才视为可信数据并更新监控器。
        """
        try:
            positions = await self.okx_client.get_positions()
        except Exception as e:
            logger.error(f"持仓同步异常（保留上次状态）: {e}")
            return

        if positions is None:
            # API 报错：无法区分"真实无持仓"与"查询失败"，放弃本次同步
            return

        # 构建 inst_id → positions 映射
        pos_map: dict[str, list] = {}
        for p in positions:
            iid = p.get("instId", "")
            pos_map.setdefault(iid, []).append(p)

        for inst_id, monitor in self._monitors.items():
            if inst_id not in pos_map:
                # 无持仓
                if monitor._position != 0:
                    monitor.update_position(0, 0.0, "net", monitor._mgn_mode)
                continue

            plist = pos_map[inst_id]
            if self.settings.pos_side_mode == "long_short":
                long_qty = 0.0
                short_qty = 0.0
                long_avg = 0.0
                short_avg = 0.0
                mgn_mode = "cross"
                long_upl = 0.0
                short_upl = 0.0
                for p in plist:
                    ps  = p.get("posSide", "net")
                    qty = float(p.get("pos", 0) or 0)
                    avg = float(p.get("avgPx", 0) or 0)
                    mgn = p.get("mgnMode", "cross")
                    upl = float(p.get("upl", 0) or 0)
                    mgn_mode = mgn
                    if ps == "long":
                        long_qty, long_avg, long_upl = qty, avg, upl
                    elif ps == "short":
                        short_qty, short_avg, short_upl = qty, avg, upl

                if long_qty > 0:
                    monitor.update_position(long_qty, long_avg, "long", mgn_mode, long_upl)
                elif short_qty > 0:
                    monitor.update_position(-short_qty, short_avg, "short", mgn_mode, short_upl)
                else:
                    monitor.update_position(0, 0.0, "long", mgn_mode)
            else:
                # net mode
                p = plist[0]
                qty  = float(p.get("pos", 0) or 0)
                avg  = float(p.get("avgPx", 0) or 0)
                mgn  = p.get("mgnMode", "cross")
                upl  = float(p.get("upl", 0) or 0)
                monitor.update_position(qty, avg, "net", mgn, upl)

    async def _position_poll_loop(self) -> None:
        """每隔 N 秒轮询一次持仓，每 6 次（约 30 秒）拉取一次账户余额。"""
        while not self._stopping:
            await asyncio.sleep(_POSITION_POLL_INTERVAL)
            if self._stopping:
                break
            try:
                await self._sync_positions()
                self._account_poll_counter += 1
                if self._account_poll_counter >= 6:
                    self._account_poll_counter = 0
                    self._account_cache = await self.okx_client.get_account_balance()
            except Exception as e:
                logger.error(f"持仓轮询异常: {e}")

    # ── WebSocket 事件回调 ─────────────────────────────────────────────────

    async def _on_candle(self, channel: str, inst_id: str, raw: list) -> None:
        """WebSocket K线推送回调，分发到对应监控器。"""
        monitor = self._monitors.get(inst_id)
        if monitor is None:
            return
        # 验证频道与合约配置匹配
        if channel != monitor.cfg.channel:
            return
        monitor.on_candle_update(raw)

    async def _on_ws_connected(self) -> None:
        self._ws_connected = True
        logger.info("WebSocket 已连接")
        if self._notifier and not self._stopping:
            self._notifier.notify_connected()

    async def _on_ws_disconnected(self) -> None:
        self._ws_connected = False
        logger.warning("WebSocket 已断开")
        if self._notifier and not self._stopping:
            self._notifier.notify_disconnected()

    async def _on_ws_reconnect(self) -> None:
        """重连后重新初始化 K 线缓冲区。"""
        logger.info("WebSocket 重连，重新初始化 K 线缓冲区…")
        for monitor in self._monitors.values():
            monitor.buffer.reset()
            monitor._initialized = False
        await self._init_kline_buffers()
        await self._sync_positions()

    # ── 开仓 ───────────────────────────────────────────────────────────────

    async def open_position(
        self,
        inst_id: str,
        direction: str,
        qty: float,
        order_type: str,
        limit_price: Optional[float] = None,
        stop_price: Optional[float] = None,
    ) -> dict:
        """开仓（市价/限价），可同时设置止损价（自动挂 OKX Algo 止损单）。"""
        monitor = self._monitors.get(inst_id)
        if not monitor:
            return {"success": False, "error": f"合约 {inst_id!r} 不在监控列表中"}
        if monitor._position != 0:
            return {"success": False, "error": "已有持仓，请先平仓"}

        side = "buy" if direction == "long" else "sell"
        pos_side = (
            ("long" if direction == "long" else "short")
            if self.settings.pos_side_mode == "long_short"
            else "net"
        )

        try:
            ord_id = await self.okx_client.place_order(
                inst_id=inst_id,
                side=side,
                pos_side=pos_side,
                ord_type=order_type,
                sz=qty,
                price=limit_price,
                td_mode=self.settings.td_mode,
            )
        except Exception as e:
            return {"success": False, "error": str(e)}

        if ord_id is None:
            return {"success": False, "error": "下单失败，请检查日志"}

        # 同时挂止损 Algo 单
        if stop_price is not None:
            await self._submit_stop(monitor, direction, qty, stop_price)

        return {
            "success":    True,
            "order_id":   ord_id,
            "order_type": order_type,
            "direction":  direction,
            "qty":        qty,
            "stop_price": stop_price,
        }

    async def _submit_stop(
        self,
        monitor: ContractMonitor,
        direction: str,
        qty: float,
        stop_price: float,
    ) -> None:
        """提交 OKX Algo 止损单，并记录 algoId。"""
        try:
            await monitor._cancel_stop_algo()

            stop_side = "sell" if direction == "long" else "buy"
            stop_pos_side = (
                ("long" if direction == "long" else "short")
                if self.settings.pos_side_mode == "long_short"
                else "net"
            )

            algo_id = await self.okx_client.place_stop_algo(
                inst_id=monitor.inst_id,
                side=stop_side,
                pos_side=stop_pos_side,
                sz=qty,
                sl_trigger_px=stop_price,
                td_mode=self.settings.td_mode,
            )
            if algo_id:
                monitor._stop_algo_id = algo_id
                monitor._stop_price = stop_price
                logger.info(
                    f"[{monitor.inst_id}] OKX Algo 止损单已提交"
                    f" @ {stop_price} algoId={algo_id}"
                )
        except Exception as e:
            logger.error(f"[{monitor.inst_id}] 提交止损 Algo 单失败: {e}")

    # ── 止损价管理 ─────────────────────────────────────────────────────────

    async def set_stop_loss(self, inst_id: str, stop_price: float) -> dict:
        """为当前持仓设置或修改止损价（重新挂 OKX Algo 止损单）。"""
        monitor = self._monitors.get(inst_id)
        if not monitor:
            return {"success": False, "error": f"合约 {inst_id!r} 不在监控列表中"}
        if monitor._position == 0:
            return {"success": False, "error": "当前无持仓"}

        direction = "long" if monitor._position > 0 else "short"
        qty = abs(monitor._position)
        await self._submit_stop(monitor, direction, qty, stop_price)
        return {"success": True, "stop_price": stop_price}

    async def cancel_stop_loss(self, inst_id: str) -> dict:
        """撤销当前止损单（不平仓）。"""
        monitor = self._monitors.get(inst_id)
        if not monitor:
            return {"success": False, "error": f"合约 {inst_id!r} 不在监控列表中"}
        await monitor._cancel_stop_algo()
        return {"success": True}

    # ── 手动平仓 ───────────────────────────────────────────────────────────

    async def manual_close(
        self,
        inst_id: str,
        order_type: str = "market",
        limit_price: Optional[float] = None,
    ) -> dict:
        """手动平仓（市价或限价），同时撤销止损单。"""
        monitor = self._monitors.get(inst_id)
        if not monitor:
            return {"success": False, "error": f"合约 {inst_id!r} 不在监控列表中"}
        if monitor._position == 0:
            return {"success": False, "error": "当前无持仓"}

        await monitor._cancel_stop_algo()

        if order_type == "market":
            success = await self.okx_client.close_position(
                monitor.inst_id, monitor._mgn_mode, monitor._pos_side
            )
        else:
            # 限价平仓：手动下反向限价单
            side = "sell" if monitor._position > 0 else "buy"
            pos_side = monitor._pos_side
            ord_id = await self.okx_client.place_order(
                inst_id=monitor.inst_id,
                side=side,
                pos_side=pos_side,
                ord_type="limit",
                sz=abs(monitor._position),
                price=limit_price,
                td_mode=monitor._mgn_mode,
            )
            success = ord_id is not None

        return {"success": success}

    # ── 抄底摸顶 ───────────────────────────────────────────────────────────

    async def set_reversal_prices(
        self,
        inst_id: str,
        buy_target: Optional[float] = None,
        sell_target: Optional[float] = None,
        qty: Optional[float] = None,
    ) -> dict:
        """设置/清除指定合约的抄底/摸顶目标价。
        传 0 表示清零，传正数表示设置，传 None 表示不变。
        """
        monitor = self._monitors.get(inst_id)
        if not monitor:
            return {"success": False, "error": f"合约 {inst_id!r} 不在监控列表中"}
        if buy_target is not None:
            monitor._buy_target = None if buy_target == 0 else buy_target
        if sell_target is not None:
            monitor._sell_target = None if sell_target == 0 else sell_target
        if qty is not None and qty > 0:
            monitor._reversal_qty = qty
        logger.info(
            f"[{inst_id}] 抄底/摸顶目标价更新: buy={monitor._buy_target}"
            f" sell={monitor._sell_target} qty={monitor._reversal_qty}"
        )
        return {
            "success":      True,
            "buy_target":   monitor._buy_target,
            "sell_target":  monitor._sell_target,
            "reversal_qty": monitor._reversal_qty,
        }

    # ── 参数热更新 ─────────────────────────────────────────────────────────

    async def update_strategy_params(
        self,
        cooldown_sec: Optional[int] = None,
        signal_enabled: Optional[bool] = None,
    ) -> None:
        if cooldown_sec is not None:
            self.settings.strategy.signal_cooldown_sec = cooldown_sec
            for m in self._monitors.values():
                m._cooldown = cooldown_sec
        if signal_enabled is not None:
            self.settings.strategy.signal_enabled = signal_enabled
            for m in self._monitors.values():
                m._signal_enabled = signal_enabled
            save_settings(self.settings)
            logger.info(f"双K止损已{'启用' if signal_enabled else '暂停'}")

    # ── 状态快照 ───────────────────────────────────────────────────────────

    def get_status(self) -> dict:
        return {
            "connected":      self._ws_connected,
            "running":        self._running,
            "demo_mode":      self.settings.okx.demo,
            "signal_enabled": self.settings.strategy.signal_enabled,
            "pos_side_mode":  self.settings.pos_side_mode,
            "account":        self._account_cache,
            "contracts":      [m.get_status() for m in self._monitors.values()],
            "timestamp":      datetime.now().isoformat(timespec="seconds"),
        }
