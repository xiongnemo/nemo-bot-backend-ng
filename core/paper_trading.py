"""
Paper Trading Engine (core/paper_trading.py)
--------------------------------------------
USDT-M Perpetual Futures simulator for group chat users:
- Global cross-platform accounts via `user_link` (10,000 USDT starting balance).
- Isolated (default) and Cross margin modes, bidirectional (hedge) positions.
- Market and Limit orders with Gate VIP0 fees (Maker 0.02%, Taker 0.05%).
- Take-Profit / Stop-Loss (TP/SL) at entry or updated live.
- Deterministic offline K-line replay (1m / coarse 1h) so limit fills, TP/SL,
  and flash-crash liquidations are never missed during downtime/restarts.
- Independent of LLM maintenance mode (pure HTTP market data + SQLite).
- "下海开启 B 计划" bankruptcy reset.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from config import get_platform
from core.market_data import (
    Candle,
    ContractSpec,
    DEFAULT_EXCHANGE,
    MarketDataError,
    MarketDataProvider,
    normalize_exchange,
)
from store.database import Database
from store.state_store import StateStore

logger = logging.getLogger(__name__)

INITIAL_BALANCE_USDT = 10000.0
MAKER_FEE_RATE = 0.0002   # Gate VIP0 Maker: 0.02%
TAKER_FEE_RATE = 0.0005   # Gate VIP0 Taker: 0.05%
PLAN_B_EQUITY_THRESHOLD = 100.0
PLAN_B_EMPTY_BALANCE_THRESHOLD = 10.0


class PaperTradeError(Exception):
    """User-facing validation or business logic error with HTTP-like status code."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def calc_unrealized_pnl(side: str, qty: float, entry_price: float, mark_price: float) -> float:
    if side == "long":
        return qty * (mark_price - entry_price)
    return qty * (entry_price - mark_price)


def calc_isolated_liq_price(side: str, entry_price: float, leverage: int, mmr: float) -> float:
    """Isolated liquidation price where IM + uPnL = Notional * (MMR + TakerFee)."""
    if side == "long":
        liq = entry_price * (1.0 - (1.0 / leverage) + mmr + TAKER_FEE_RATE)
        return max(0.0, liq)
    liq = entry_price * (1.0 + (1.0 / leverage) - mmr - TAKER_FEE_RATE)
    return max(0.0, liq)


def _fmt_px(px: float) -> str:
    if px >= 1000:
        return f"{px:,.2f}"
    if px >= 1:
        return f"{px:.4f}".rstrip("0").rstrip(".")
    return f"{px:.6f}".rstrip("0").rstrip(".")


BEIJING_TZ = timezone(timedelta(hours=8))


def _fmt_utc_offset(dt: datetime) -> str:
    offset = dt.utcoffset()
    if offset is None:
        return "UTC"
    total_minutes = int(offset.total_seconds() // 60)
    sign = "+" if total_minutes >= 0 else "-"
    abs_min = abs(total_minutes)
    hours, minutes = divmod(abs_min, 60)
    if minutes:
        return f"UTC{sign}{hours}:{minutes:02d}"
    return f"UTC{sign}{hours}"


def _fmt_time(ts_sec: float) -> str:
    bj_dt = datetime.fromtimestamp(ts_sec, tz=BEIJING_TZ)
    local_dt = datetime.fromtimestamp(ts_sec).astimezone()
    bj_str = bj_dt.strftime("%m-%d %H:%M")
    if local_dt.utcoffset() == BEIJING_TZ.utcoffset(None):
        return f"{bj_str} 北京时间(UTC+8)"
    local_str = local_dt.strftime("%m-%d %H:%M")
    return f"{bj_str} 北京时间 / {local_str} 本地({_fmt_utc_offset(local_dt)})"


class PaperTradingService:
    """Core paper trading ledger, matching engine, and offline K-line replayer."""

    def __init__(
        self,
        db: Database,
        sender: Any = None,
        state_store: Optional[StateStore] = None,
        market: Optional[MarketDataProvider] = None,
    ):
        self.db = db
        self.sender = sender
        self.state_store = state_store
        self.market = market or MarketDataProvider()
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    # Identity & Account Management
    # ------------------------------------------------------------------

    def resolve_user_id(self, frontend: str, raw_user_id: str) -> str:
        uid = str(raw_user_id or "").strip()
        if not uid:
            return uid
        if self.state_store is not None and frontend:
            platform = get_platform(frontend)
            link_key = f"{platform}:{uid}"
            linked = self.state_store.get("user_link", "global", link_key, default=None)
            if linked:
                return str(linked)
        return uid

    def get_or_create_account(self, user_id: str, display_name: str = "") -> dict[str, Any]:
        now = time.time()
        conn = self.db.get_conn()
        row = conn.execute("SELECT * FROM sim_accounts WHERE user_id = ?", (user_id,)).fetchone()
        if row is None:
            conn.execute(
                """
                INSERT INTO sim_accounts
                    (user_id, display_name, default_margin_mode, balance_usdt, created_at, updated_at)
                VALUES (?, ?, 'isolated', ?, ?, ?)
                """,
                (user_id, display_name or user_id, INITIAL_BALANCE_USDT, now, now),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM sim_accounts WHERE user_id = ?", (user_id,)).fetchone()
        elif display_name and display_name != row["display_name"]:
            conn.execute(
                "UPDATE sim_accounts SET display_name = ?, updated_at = ? WHERE user_id = ?",
                (display_name, now, user_id),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM sim_accounts WHERE user_id = ?", (user_id,)).fetchone()
        return dict(row)

    def set_default_margin_mode(self, user_id: str, mode: str, display_name: str = "") -> str:
        m = mode.strip().lower()
        if m in ("isolated", "逐仓", "iso"):
            norm = "isolated"
        elif m in ("cross", "全仓"):
            norm = "cross"
        else:
            raise PaperTradeError("保证金模式仅支持 `逐仓 (isolated)` 或 `全仓 (cross)`。", 400)
        with self._lock:
            self.get_or_create_account(user_id, display_name)
            conn = self.db.get_conn()
            conn.execute(
                "UPDATE sim_accounts SET default_margin_mode = ?, updated_at = ? WHERE user_id = ?",
                (norm, time.time(), user_id),
            )
            conn.commit()
        return norm

    # ------------------------------------------------------------------
    # Order Placement
    # ------------------------------------------------------------------

    def _validate_tp_sl(self, side: str, ref_price: float, tp: Optional[float], sl: Optional[float]) -> None:
        if tp is not None:
            if tp <= 0:
                raise PaperTradeError("止盈价必须大于 0。", 400)
            if side == "long" and tp <= ref_price:
                raise PaperTradeError(f"多单止盈价 ({_fmt_px(tp)}) 必须高于开仓价 ({_fmt_px(ref_price)})。", 400)
            if side == "short" and tp >= ref_price:
                raise PaperTradeError(f"空单止盈价 ({_fmt_px(tp)}) 必须低于开仓价 ({_fmt_px(ref_price)})。", 400)
        if sl is not None:
            if sl <= 0:
                raise PaperTradeError("止损价必须大于 0。", 400)
            if side == "long" and sl >= ref_price:
                raise PaperTradeError(f"多单止损价 ({_fmt_px(sl)}) 必须低于开仓价 ({_fmt_px(ref_price)})。", 400)
            if side == "short" and sl <= ref_price:
                raise PaperTradeError(f"空单止损价 ({_fmt_px(sl)}) 必须高于开仓价 ({_fmt_px(ref_price)})。", 400)

    def place_order(
        self,
        user_id: str,
        display_name: str,
        symbol: str,
        side: str,
        margin_spec: str | float,
        leverage: Optional[int] = None,
        limit_price: Optional[float] = None,
        exchange: Optional[str] = None,
        margin_mode: Optional[str] = None,
        tp_price: Optional[float] = None,
        sl_price: Optional[float] = None,
        notify_frontend: str = "",
        notify_group_id: str = "",
        notify_message_id: str = "",
    ) -> dict[str, Any]:
        """Place a market or limit perpetual futures order."""
        side = side.strip().lower()
        if side not in ("long", "short"):
            raise PaperTradeError("方向仅支持 long（做多）或 short（做空）。", 400)

        # Fetch live market spec first (outside lock to avoid holding lock on HTTP)
        try:
            spec = self.market.get_contract_spec(
                symbol,
                exchange=exchange,
                allow_fallback=(exchange is None),
            )
        except MarketDataError as e:
            raise PaperTradeError(f"获取标的 `{symbol}` 行情失败: {e}", 404)

        with self._lock:
            acc = self.get_or_create_account(user_id, display_name)
            # Sync user's existing positions first so available balance is exact
            self._sync_user_locked(user_id)
            acc = self.get_or_create_account(user_id, display_name)

            mode = (margin_mode or acc["default_margin_mode"] or "isolated").lower()
            if mode not in ("isolated", "cross"):
                raise PaperTradeError("保证金模式仅支持 isolated 或 cross。", 400)

            lev = int(leverage) if leverage is not None else min(5, spec.max_leverage)
            if lev < 1:
                raise PaperTradeError("杠杆倍数必须 >= 1。", 400)
            if lev > spec.max_leverage:
                raise PaperTradeError(
                    f"{spec.exchange.upper()} 上 {spec.symbol} 最高仅支持 {spec.max_leverage}x 杠杆（你输入了 {lev}x）。",
                    400,
                )

            # Determine execution price & whether limit crosses market
            exec_price = spec.ask if side == "long" else spec.bid
            if exec_price <= 0:
                exec_price = spec.last_price

            is_limit = limit_price is not None
            immediate_fill = not is_limit
            fee_rate = TAKER_FEE_RATE

            if is_limit:
                if limit_price <= 0:
                    raise PaperTradeError("限价单价格必须大于 0。", 400)
                if (side == "long" and limit_price >= exec_price) or (
                    side == "short" and limit_price <= exec_price
                ):
                    # Crossing limit order -> immediate Taker fill at market
                    immediate_fill = True
                    fee_rate = TAKER_FEE_RATE
                    fill_price = exec_price
                else:
                    immediate_fill = False
                    fee_rate = MAKER_FEE_RATE
                    fill_price = float(limit_price)
            else:
                fill_price = exec_price

            self._validate_tp_sl(side, fill_price, tp_price, sl_price)

            # Parse margin amount (USDT or percentage / 'all')
            avail = float(acc["balance_usdt"])
            margin_usdt = self._resolve_margin_amount(margin_spec, avail, lev, fee_rate)
            if margin_usdt < 5.0:
                raise PaperTradeError("单笔下单保证金不能低于 5 USDT。", 400)

            notional = margin_usdt * lev
            fee_usdt = notional * fee_rate
            total_needed = margin_usdt + fee_usdt

            if total_needed > avail + 1e-6:
                max_margin = avail / (1.0 + lev * fee_rate)
                raise PaperTradeError(
                    f"可用余额不足！当前可用 {avail:,.2f} USDT，本次需 {total_needed:,.2f} USDT"
                    f"（保证金 {margin_usdt:,.2f} + 手续费 {fee_usdt:,.2f}）。"
                    f"在 {lev}x 下最多可开 {max(0.0, max_margin):,.2f} USDT 保证金。",
                    400,
                )

            now = time.time()
            conn = self.db.get_conn()
            self._ensure_cursor_locked(spec.exchange, spec.symbol, int(now * 1000))

            if immediate_fill:
                # Deduct margin + taker fee and open/add position
                new_bal = max(0.0, avail - total_needed)
                conn.execute(
                    "UPDATE sim_accounts SET balance_usdt = ?, total_fees = total_fees + ?, updated_at = ? WHERE user_id = ?",
                    (new_bal, fee_usdt, now, user_id),
                )
                pos = self._upsert_position_locked(
                    user_id=user_id,
                    exchange=spec.exchange,
                    symbol=spec.symbol,
                    side=side,
                    margin_mode=mode,
                    add_margin=margin_usdt,
                    fill_price=fill_price,
                    leverage=lev,
                    mmr=spec.mmr,
                    tp_price=tp_price,
                    sl_price=sl_price,
                    notify_frontend=notify_frontend,
                    notify_group_id=notify_group_id,
                    notify_message_id=notify_message_id,
                    now=now,
                    fee_usdt=fee_usdt,
                )
                conn.commit()
                return {
                    "filled": True,
                    "order_type": "market" if not is_limit else "limit_crossed_market",
                    "fee_type": "Taker (0.05%)",
                    "fee_usdt": fee_usdt,
                    "fill_price": fill_price,
                    "position": pos,
                    "balance_usdt": new_bal,
                    "spec": spec,
                }
            else:
                # Resting limit order: freeze margin + maker fee
                new_bal = max(0.0, avail - total_needed)
                conn.execute(
                    "UPDATE sim_accounts SET balance_usdt = ?, updated_at = ? WHERE user_id = ?",
                    (new_bal, now, user_id),
                )
                cur = conn.execute(
                    """
                    INSERT INTO sim_orders
                        (user_id, exchange, symbol, side, margin_mode, order_type, price,
                         margin_usdt, reserved_fee, leverage, tp_price, sl_price, status,
                         notify_frontend, notify_group_id, notify_message_id, created_at)
                    VALUES (?, ?, ?, ?, ?, 'limit', ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?)
                    """,
                    (
                        user_id, spec.exchange, spec.symbol, side, mode, fill_price,
                        margin_usdt, fee_usdt, lev, tp_price, sl_price,
                        notify_frontend, notify_group_id, str(notify_message_id or ""), now,
                    ),
                )
                order_id = cur.lastrowid
                conn.commit()
                return {
                    "filled": False,
                    "order_id": order_id,
                    "order_type": "limit",
                    "fee_type": "Maker (0.02%)",
                    "reserved_fee": fee_usdt,
                    "limit_price": fill_price,
                    "margin_usdt": margin_usdt,
                    "leverage": lev,
                    "side": side,
                    "margin_mode": mode,
                    "tp_price": tp_price,
                    "sl_price": sl_price,
                    "balance_usdt": new_bal,
                    "spec": spec,
                }

    def _resolve_margin_amount(
        self, margin_spec: str | float, avail: float, leverage: int, fee_rate: float
    ) -> float:
        if isinstance(margin_spec, (int, float)):
            val = float(margin_spec)
            if val <= 0:
                raise PaperTradeError("保证金金额必须大于 0。", 400)
            return val
        s = str(margin_spec).strip().lower()
        if s in ("all", "max", "full", "梭哈", "满仓", "全部", "100%"):
            # Account for fee so total_needed == avail exactly
            return max(0.0, (avail / (1.0 + leverage * fee_rate)) - 0.01)
        if s.endswith("%"):
            try:
                pct = float(s[:-1])
            except ValueError:
                raise PaperTradeError(f"无效的百分比金额: {margin_spec}", 400)
            if pct <= 0 or pct > 100:
                raise PaperTradeError("仓位百分比必须在 1% ~ 100% 之间。", 400)
            max_m = avail / (1.0 + leverage * fee_rate)
            return max(0.0, max_m * (pct / 100.0) - (0.01 if pct >= 99.9 else 0.0))
        try:
            val = float(s.rstrip("u"))
        except ValueError:
            raise PaperTradeError(f"无效的保证金金额: {margin_spec}", 400)
        if val <= 0:
            raise PaperTradeError("保证金金额必须大于 0。", 400)
        return val

    def _upsert_position_locked(
        self,
        user_id: str,
        exchange: str,
        symbol: str,
        side: str,
        margin_mode: str,
        add_margin: float,
        fill_price: float,
        leverage: int,
        mmr: float,
        tp_price: Optional[float],
        sl_price: Optional[float],
        notify_frontend: str,
        notify_group_id: str,
        now: float,
        fee_usdt: float,
        notify_message_id: str = "",
    ) -> dict[str, Any]:
        conn = self.db.get_conn()
        add_notional = add_margin * leverage
        add_qty = add_notional / fill_price
        mid = str(notify_message_id or "")

        existing = conn.execute(
            """
            SELECT * FROM sim_positions
            WHERE user_id = ? AND exchange = ? AND symbol = ? AND side = ? AND margin_mode = ?
            """,
            (user_id, exchange, symbol, side, margin_mode),
        ).fetchone()

        if existing is None:
            liq_price = calc_isolated_liq_price(side, fill_price, leverage, mmr)
            conn.execute(
                """
                INSERT INTO sim_positions
                    (user_id, exchange, symbol, side, margin_mode, qty, entry_price,
                     leverage, margin_usdt, mmr, liq_price, tp_price, sl_price,
                     notify_frontend, notify_group_id, notify_message_id,
                     tp_message_id, sl_message_id, opened_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id, exchange, symbol, side, margin_mode, add_qty, fill_price,
                    leverage, add_margin, mmr, liq_price, tp_price, sl_price,
                    notify_frontend, notify_group_id, mid,
                    mid if tp_price is not None else "",
                    mid if sl_price is not None else "",
                    now, now,
                ),
            )
            action = "OPEN"
        else:
            old_qty = float(existing["qty"])
            old_entry = float(existing["entry_price"])
            old_margin = float(existing["margin_usdt"])
            new_qty = old_qty + add_qty
            new_entry = (old_qty * old_entry + add_qty * fill_price) / new_qty
            new_margin = old_margin + add_margin
            eff_lev = max(1, round((new_qty * new_entry) / new_margin))
            new_mmr = max(float(existing["mmr"]), mmr)
            new_liq = calc_isolated_liq_price(side, new_entry, eff_lev, new_mmr)
            new_tp = tp_price if tp_price is not None else existing["tp_price"]
            new_sl = sl_price if sl_price is not None else existing["sl_price"]
            new_tp_mid = mid if (tp_price is not None and mid) else (existing["tp_message_id"] or "")
            new_sl_mid = mid if (sl_price is not None and mid) else (existing["sl_message_id"] or "")
            conn.execute(
                """
                UPDATE sim_positions
                SET qty = ?, entry_price = ?, leverage = ?, margin_usdt = ?,
                    mmr = ?, liq_price = ?, tp_price = ?, sl_price = ?,
                    notify_frontend = COALESCE(NULLIF(?, ''), notify_frontend),
                    notify_group_id = COALESCE(NULLIF(?, ''), notify_group_id),
                    notify_message_id = COALESCE(NULLIF(?, ''), notify_message_id),
                    tp_message_id = ?, sl_message_id = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    new_qty, new_entry, eff_lev, new_margin,
                    new_mmr, new_liq, new_tp, new_sl,
                    notify_frontend, notify_group_id, mid,
                    new_tp_mid, new_sl_mid, now, existing["id"],
                ),
            )
            action = "ADD"

        conn.execute(
            """
            INSERT INTO sim_trades
                (user_id, exchange, symbol, side, margin_mode, action, qty, price, fee_usdt, realized_pnl, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?)
            """,
            (user_id, exchange, symbol, side, margin_mode, action, add_qty, fill_price, fee_usdt, now),
        )
        row = conn.execute(
            """
            SELECT * FROM sim_positions
            WHERE user_id = ? AND exchange = ? AND symbol = ? AND side = ? AND margin_mode = ?
            """,
            (user_id, exchange, symbol, side, margin_mode),
        ).fetchone()
        return dict(row)

    # ------------------------------------------------------------------
    # Close, TP/SL, Cancel, Plan B
    # ------------------------------------------------------------------

    def close_position(
        self,
        user_id: str,
        target: str,
        side: Optional[str] = None,
        ratio: float = 1.0,
        exchange: Optional[str] = None,
        position_id: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """Close matching position(s) by position_id (preferred) or symbol/all at live market price."""
        if ratio <= 0 or ratio > 1.0:
            raise PaperTradeError("平仓比例必须在 (0, 100%] 之间。", 400)

        with self._lock:
            self._sync_user_locked(user_id)
            conn = self.db.get_conn()

            target_clean = str(target or "").strip()
            resolved_pid = position_id
            if resolved_pid is None and target_clean:
                pid_str = target_clean[1:] if target_clean.startswith("#") else target_clean
                if pid_str.isdigit():
                    resolved_pid = int(pid_str)

            if resolved_pid is not None:
                rows = conn.execute(
                    "SELECT * FROM sim_positions WHERE user_id = ? AND id = ?",
                    (user_id, resolved_pid),
                ).fetchall()
                if not rows:
                    raise PaperTradeError(f"未找到属于你的持仓 `#{resolved_pid}`（可能已平仓或已爆仓）。", 404)
            elif target_clean.upper() in ("ALL", "全部"):
                rows = conn.execute("SELECT * FROM sim_positions WHERE user_id = ?", (user_id,)).fetchall()
            else:
                sym_clean = target_clean.upper()
                q = "SELECT * FROM sim_positions WHERE user_id = ? AND (UPPER(symbol) = ? OR UPPER(symbol) LIKE ?)"
                params: list[Any] = [user_id, sym_clean, f"%:{sym_clean}"]
                if side:
                    q += " AND side = ?"
                    params.append(side.lower())
                if exchange:
                    q += " AND exchange = ?"
                    params.append(normalize_exchange(exchange))
                rows = conn.execute(q, params).fetchall()
                if len(rows) > 1:
                    desc = "、".join(
                        f"#{r['id']}({r['symbol']} {r['leverage']}x {'全仓' if r['margin_mode']=='cross' else '逐仓'}{'多' if r['side']=='long' else '空'})"
                        for r in rows
                    )
                    raise PaperTradeError(
                        f"你持有多个 `{target_clean}` 仓位（{desc}），平仓/减仓请绑定具体仓位 ID，例如：`平仓 #{rows[0]['id']}`。",
                        400,
                    )

            if not rows:
                raise PaperTradeError(f"未找到可平仓的 `{target}` 持仓（可能已平仓或已触发止盈/止损/爆仓）。", 404)

            results = []
            now = time.time()
            for r in rows:
                pos = dict(r)
                try:
                    spec = self.market.get_contract_spec(pos["symbol"], exchange=pos["exchange"], allow_fallback=False)
                    close_px = spec.bid if pos["side"] == "long" else spec.ask
                    if close_px <= 0:
                        close_px = spec.last_price
                except MarketDataError as e:
                    raise PaperTradeError(f"获取 {pos['symbol']} 平仓报价失败: {e}", 502)

                res = self._settle_position_close_locked(
                    pos=pos,
                    close_price=close_px,
                    ratio=ratio,
                    action="CLOSE",
                    fee_rate=TAKER_FEE_RATE,
                    now=now,
                )
                results.append(res)
            conn.commit()
            return results

    def _settle_position_close_locked(
        self,
        pos: dict[str, Any],
        close_price: float,
        ratio: float,
        action: str,
        fee_rate: float,
        now: float,
        note: str = "",
    ) -> dict[str, Any]:
        conn = self.db.get_conn()
        full_qty = float(pos["qty"])
        full_margin = float(pos["margin_usdt"])
        close_qty = full_qty * ratio
        released_margin = full_margin * ratio

        gross_pnl = calc_unrealized_pnl(pos["side"], close_qty, float(pos["entry_price"]), close_price)
        fee_usdt = close_qty * close_price * fee_rate
        net_pnl = gross_pnl - fee_usdt

        if pos["margin_mode"] == "isolated":
            # Isolated loss cannot exceed released margin
            payout = max(0.0, released_margin + net_pnl)
            actual_net_pnl = payout - released_margin
        else:
            # Cross draws from / returns to shared wallet balance
            payout = released_margin + net_pnl
            actual_net_pnl = net_pnl

        acc = conn.execute("SELECT balance_usdt FROM sim_accounts WHERE user_id = ?", (pos["user_id"],)).fetchone()
        new_bal = max(0.0, float(acc["balance_usdt"]) + payout)

        win_inc = 1 if actual_net_pnl > 0 else 0
        loss_inc = 1 if actual_net_pnl <= 0 else 0
        conn.execute(
            """
            UPDATE sim_accounts
            SET balance_usdt = ?, realized_pnl = realized_pnl + ?, total_fees = total_fees + ?,
                win_trades = win_trades + ?, loss_trades = loss_trades + ?, updated_at = ?
            WHERE user_id = ?
            """,
            (new_bal, actual_net_pnl, fee_usdt, win_inc, loss_inc, now, pos["user_id"]),
        )

        if ratio >= 0.9999:
            conn.execute("DELETE FROM sim_positions WHERE id = ?", (pos["id"],))
        else:
            rem_qty = full_qty - close_qty
            rem_margin = full_margin - released_margin
            conn.execute(
                "UPDATE sim_positions SET qty = ?, margin_usdt = ?, updated_at = ? WHERE id = ?",
                (rem_qty, rem_margin, now, pos["id"]),
            )

        conn.execute(
            """
            INSERT INTO sim_trades
                (user_id, exchange, symbol, side, margin_mode, action, qty, price, fee_usdt, realized_pnl, note, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                pos["user_id"], pos["exchange"], pos["symbol"], pos["side"], pos["margin_mode"],
                action, close_qty, close_price, fee_usdt, actual_net_pnl, note, now,
            ),
        )
        return {
            "position_id": int(pos["id"]),
            "symbol": pos["symbol"],
            "exchange": pos["exchange"],
            "side": pos["side"],
            "margin_mode": pos["margin_mode"],
            "entry_price": float(pos["entry_price"]),
            "close_price": close_price,
            "close_qty": close_qty,
            "released_margin": released_margin,
            "fee_usdt": fee_usdt,
            "net_pnl": actual_net_pnl,
            "roi_pct": (actual_net_pnl / released_margin * 100.0) if released_margin > 0 else 0.0,
            "balance_usdt": new_bal,
            "action": action,
        }

    def set_tp_sl(
        self,
        user_id: str,
        target: str,
        tp_price: Optional[float] = None,
        sl_price: Optional[float] = None,
        side: Optional[str] = None,
        clear_tp: bool = False,
        clear_sl: bool = False,
        position_id: Optional[int] = None,
        notify_message_id: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            self._sync_user_locked(user_id)
            conn = self.db.get_conn()
            target_clean = str(target or "").strip()
            resolved_pid = position_id
            if resolved_pid is None and target_clean:
                pid_str = target_clean[1:] if target_clean.startswith("#") else target_clean
                if pid_str.isdigit():
                    resolved_pid = int(pid_str)

            if resolved_pid is not None:
                rows = conn.execute(
                    "SELECT * FROM sim_positions WHERE user_id = ? AND id = ?",
                    (user_id, resolved_pid),
                ).fetchall()
                if not rows:
                    raise PaperTradeError(f"未找到属于你的持仓 `#{resolved_pid}`。", 404)
            else:
                sym_clean = target_clean.upper()
                q = "SELECT * FROM sim_positions WHERE user_id = ? AND (UPPER(symbol) = ? OR UPPER(symbol) LIKE ?)"
                params: list[Any] = [user_id, sym_clean, f"%:{sym_clean}"]
                if side:
                    q += " AND side = ?"
                    params.append(side.lower())
                rows = conn.execute(q, params).fetchall()
                if not rows:
                    raise PaperTradeError(f"未找到 `{target}` 持仓。", 404)
                if len(rows) > 1:
                    desc = "、".join(
                        f"#{r['id']}({r['symbol']} {r['leverage']}x {'全仓' if r['margin_mode']=='cross' else '逐仓'}{'多' if r['side']=='long' else '空'})"
                        for r in rows
                    )
                    raise PaperTradeError(
                        f"你持有多个 `{target}` 仓位（{desc}），请指定仓位 ID，例如：`止盈止损 #{rows[0]['id']} tp=...`。",
                        400,
                    )

            pos = dict(rows[0])
            new_tp = None if clear_tp else (tp_price if tp_price is not None else pos["tp_price"])
            new_sl = None if clear_sl else (sl_price if sl_price is not None else pos["sl_price"])

            # Validate against current mark price (or entry price if market unavailable)
            ref_px = float(pos["entry_price"])
            try:
                spec = self.market.get_contract_spec(pos["symbol"], exchange=pos["exchange"], allow_fallback=False)
                ref_px = spec.last_price
            except Exception:
                pass
            self._validate_tp_sl(pos["side"], ref_px, new_tp, new_sl)

            # Remember which chat message set / changed each leg so the trigger notice quotes it.
            mid = str(notify_message_id or "")
            tp_mid = pos.get("tp_message_id") or ""
            sl_mid = pos.get("sl_message_id") or ""
            if clear_tp:
                tp_mid = ""
            elif tp_price is not None and mid:
                tp_mid = mid
            if clear_sl:
                sl_mid = ""
            elif sl_price is not None and mid:
                sl_mid = mid

            conn.execute(
                "UPDATE sim_positions SET tp_price = ?, sl_price = ?, tp_message_id = ?, sl_message_id = ?, updated_at = ? WHERE id = ?",
                (new_tp, new_sl, tp_mid, sl_mid, time.time(), pos["id"]),
            )
            conn.commit()
            pos["tp_price"] = new_tp
            pos["sl_price"] = new_sl
            pos["tp_message_id"] = tp_mid
            pos["sl_message_id"] = sl_mid
            return pos

    def cancel_order(self, user_id: str, target: str) -> list[dict[str, Any]]:
        with self._lock:
            self._sync_user_locked(user_id)
            conn = self.db.get_conn()
            t = str(target).strip().lower()
            if t in ("all", "全部"):
                rows = conn.execute(
                    "SELECT * FROM sim_orders WHERE user_id = ? AND status = 'OPEN'",
                    (user_id,),
                ).fetchall()
            elif t.isdigit():
                rows = conn.execute(
                    "SELECT * FROM sim_orders WHERE user_id = ? AND id = ? AND status = 'OPEN'",
                    (user_id, int(t)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM sim_orders WHERE user_id = ? AND UPPER(symbol) = ? AND status = 'OPEN'",
                    (user_id, t.upper()),
                ).fetchall()

            if not rows:
                raise PaperTradeError(f"未找到可撤销的挂单 `{target}`。", 404)

            now = time.time()
            refund_total = 0.0
            cancelled = []
            for r in rows:
                o = dict(r)
                refund_total += float(o["margin_usdt"]) + float(o["reserved_fee"])
                conn.execute("UPDATE sim_orders SET status = 'CANCELLED' WHERE id = ?", (o["id"],))
                cancelled.append(o)

            conn.execute(
                "UPDATE sim_accounts SET balance_usdt = balance_usdt + ?, updated_at = ? WHERE user_id = ?",
                (refund_total, now, user_id),
            )
            conn.commit()
            return cancelled

    def trigger_plan_b(self, user_id: str, display_name: str = "") -> dict[str, Any]:
        """'下海开启 B 计划' — bankruptcy reset back to 10,000 USDT."""
        with self._lock:
            self.get_or_create_account(user_id, display_name)
            self._sync_user_locked(user_id)
            portfolio = self.get_portfolio(user_id, display_name=display_name, sync_first=False)
            total_eq = portfolio["total_equity"]
            has_active = bool(portfolio["positions"] or portfolio["orders"])
            avail = portfolio["balance_usdt"]

            eligible = (total_eq < PLAN_B_EQUITY_THRESHOLD) or (
                not has_active and avail < PLAN_B_EMPTY_BALANCE_THRESHOLD
            )
            if not eligible:
                raise PaperTradeError(
                    f"还不到下海的时候！当前总净值 {total_eq:,.2f} USDT（需低于 {PLAN_B_EQUITY_THRESHOLD:.0f} USDT "
                    f"或空仓余额低于 {PLAN_B_EMPTY_BALANCE_THRESHOLD:.0f} USDT 才允许开启 B 计划）。",
                    400,
                )

            now = time.time()
            conn = self.db.get_conn()
            conn.execute("UPDATE sim_orders SET status = 'CANCELLED' WHERE user_id = ? AND status = 'OPEN'", (user_id,))
            conn.execute("DELETE FROM sim_positions WHERE user_id = ?", (user_id,))
            conn.execute(
                """
                UPDATE sim_accounts
                SET balance_usdt = ?, plan_b_count = plan_b_count + 1, updated_at = ?
                WHERE user_id = ?
                """,
                (INITIAL_BALANCE_USDT, now, user_id),
            )
            conn.execute(
                """
                INSERT INTO sim_trades
                    (user_id, exchange, symbol, side, margin_mode, action, qty, price, fee_usdt, realized_pnl, note, created_at)
                VALUES (?, 'system', 'USDT', 'long', 'isolated', 'PLAN_B', ?, 1.0, 0.0, 0.0, '下海开启B计划', ?)
                """,
                (user_id, INITIAL_BALANCE_USDT, now),
            )
            conn.commit()
            acc = self.get_or_create_account(user_id, display_name)
            return {
                "previous_equity": total_eq,
                "new_balance": INITIAL_BALANCE_USDT,
                "plan_b_count": int(acc["plan_b_count"]),
                "liquidation_count": int(acc["liquidation_count"]),
            }

    # ------------------------------------------------------------------
    # Offline K-line Replay & Background Sync
    # ------------------------------------------------------------------

    def _ensure_cursor_locked(self, exchange: str, symbol: str, ts_ms: int) -> None:
        conn = self.db.get_conn()
        row = conn.execute(
            "SELECT last_checked_ms FROM sim_symbol_cursors WHERE exchange = ? AND symbol = ?",
            (exchange, symbol),
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO sim_symbol_cursors (exchange, symbol, last_checked_ms, updated_at) VALUES (?, ?, ?, ?)",
                (exchange, symbol, ts_ms, time.time()),
            )

    def _get_cursor_locked(self, exchange: str, symbol: str, fallback_ms: int) -> int:
        conn = self.db.get_conn()
        row = conn.execute(
            "SELECT last_checked_ms FROM sim_symbol_cursors WHERE exchange = ? AND symbol = ?",
            (exchange, symbol),
        ).fetchone()
        return int(row["last_checked_ms"]) if row else fallback_ms

    def _advance_cursor_locked(self, exchange: str, symbol: str, closed_ms: int) -> None:
        conn = self.db.get_conn()
        conn.execute(
            """
            INSERT INTO sim_symbol_cursors (exchange, symbol, last_checked_ms, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(exchange, symbol) DO UPDATE SET
                last_checked_ms = MAX(last_checked_ms, excluded.last_checked_ms),
                updated_at = excluded.updated_at
            """,
            (exchange, symbol, closed_ms, time.time()),
        )

    def _fetch_replay_candles(self, exchange: str, symbol: str, start_ms: int, end_ms: int) -> list[Candle]:
        """Fetch 1m candles over [start_ms, end_ms]; for long gaps (>12h), coarse-scan 1h first."""
        span_ms = end_ms - start_ms
        if span_ms <= 12 * 3600 * 1000:
            return self.market.fetch_klines_range(exchange, symbol, "1m", start_ms, end_ms)

        # Coarse 1h scan to stay lightweight during multi-day offline recovery
        hourly = self.market.fetch_klines_range(exchange, symbol, "1h", start_ms, end_ms)
        if not hourly:
            return []
        # Zoom into 1m for the last 2 hours + any hour if needed (here return hourly + fine tail)
        tail_start = max(start_ms, end_ms - 2 * 3600 * 1000)
        fine_tail = self.market.fetch_klines_range(exchange, symbol, "1m", tail_start, end_ms)
        prefix = [c for c in hourly if c.close_ms < tail_start]
        return prefix + fine_tail

    def sync_all_active(self) -> list[dict[str, Any]]:
        """Sync all symbols with open orders or active positions. Safe for background scheduler."""
        events: list[dict[str, Any]] = []
        with self._lock:
            conn = self.db.get_conn()
            # 1. All users with cross positions or open cross orders -> portfolio time-aligned replay
            cross_users = {
                r["user_id"]
                for r in conn.execute(
                    "SELECT DISTINCT user_id FROM sim_positions WHERE margin_mode = 'cross' "
                    "UNION SELECT DISTINCT user_id FROM sim_orders WHERE status = 'OPEN' AND margin_mode = 'cross'"
                ).fetchall()
            }
            for uid in cross_users:
                try:
                    events.extend(self._sync_cross_user_locked(uid))
                except Exception as e:
                    logger.warning("[PaperTrade] Cross sync failed for user %s: %s", uid, e)

            # 2. All (exchange, symbol) pairs with isolated positions or open isolated orders
            iso_pairs = conn.execute(
                "SELECT DISTINCT exchange, symbol FROM sim_positions WHERE margin_mode = 'isolated' "
                "UNION SELECT DISTINCT exchange, symbol FROM sim_orders WHERE status = 'OPEN' AND margin_mode = 'isolated'"
            ).fetchall()
            for row in iso_pairs:
                try:
                    events.extend(self._sync_isolated_symbol_locked(row["exchange"], row["symbol"]))
                except Exception as e:
                    logger.warning("[PaperTrade] Isolated sync failed for %s:%s: %s", row["exchange"], row["symbol"], e)

            conn.commit()

        self._deliver_notifications(events)
        return events

    def sync_user(self, user_id: str) -> list[dict[str, Any]]:
        with self._lock:
            events = self._sync_user_locked(user_id)
            self.db.get_conn().commit()
        self._deliver_notifications(events)
        return events

    def _sync_user_locked(self, user_id: str) -> list[dict[str, Any]]:
        conn = self.db.get_conn()
        events: list[dict[str, Any]] = []

        has_cross = conn.execute(
            "SELECT 1 FROM sim_positions WHERE user_id = ? AND margin_mode = 'cross' "
            "UNION SELECT 1 FROM sim_orders WHERE user_id = ? AND status = 'OPEN' AND margin_mode = 'cross' LIMIT 1",
            (user_id, user_id),
        ).fetchone()
        if has_cross:
            events.extend(self._sync_cross_user_locked(user_id))

        iso_pairs = conn.execute(
            "SELECT DISTINCT exchange, symbol FROM sim_positions WHERE user_id = ? AND margin_mode = 'isolated' "
            "UNION SELECT DISTINCT exchange, symbol FROM sim_orders WHERE user_id = ? AND status = 'OPEN' AND margin_mode = 'isolated'",
            (user_id, user_id),
        ).fetchall()
        for row in iso_pairs:
            events.extend(self._sync_isolated_symbol_locked(row["exchange"], row["symbol"]))
        return events

    def _sync_isolated_symbol_locked(self, exchange: str, symbol: str) -> list[dict[str, Any]]:
        conn = self.db.get_conn()
        now_ms = int(time.time() * 1000)

        # Find earliest active timestamp if cursor missing
        earliest_row = conn.execute(
            """
            SELECT MIN(ts) AS min_ts FROM (
                SELECT opened_at AS ts FROM sim_positions WHERE exchange = ? AND symbol = ? AND margin_mode = 'isolated'
                UNION ALL
                SELECT created_at AS ts FROM sim_orders WHERE exchange = ? AND symbol = ? AND margin_mode = 'isolated' AND status = 'OPEN'
            )
            """,
            (exchange, symbol, exchange, symbol),
        ).fetchone()
        if not earliest_row or earliest_row["min_ts"] is None:
            return []

        earliest_ms = int(float(earliest_row["min_ts"]) * 1000)
        # Resume strictly AFTER the last fully-processed candle (+1ms) so the closed bar isn't rescanned every 30s,
        # and never reach back before the oldest active order/position (stale cursors from idle symbols).
        start_ms = max(self._get_cursor_locked(exchange, symbol, earliest_ms) + 1, earliest_ms)
        candles = self._fetch_replay_candles(exchange, symbol, start_ms, now_ms)
        if not candles:
            return []

        events: list[dict[str, Any]] = []
        last_closed_ms = 0

        for c in candles:
            c_ts = min(c.close_ms, now_ms) / 1000.0
            # 1. Check resting isolated limit orders
            open_orders = conn.execute(
                """
                SELECT * FROM sim_orders
                WHERE exchange = ? AND symbol = ? AND margin_mode = 'isolated' AND status = 'OPEN'
                ORDER BY created_at ASC
                """,
                (exchange, symbol),
            ).fetchall()
            for o_row in open_orders:
                o = dict(o_row)
                # Skip the placement minute: its low/high may predate the order (can't know intra-bar order).
                if c.open_ms < int(float(o["created_at"]) * 1000):
                    continue
                lim_px = float(o["price"])
                triggered = (o["side"] == "long" and c.low <= lim_px) or (
                    o["side"] == "short" and c.high >= lim_px
                )
                if triggered:
                    ev = self._fill_limit_order_locked(o, lim_px, c_ts)
                    events.append(ev)

            # 2. Check isolated positions (Liquidation > SL > TP)
            iso_positions = conn.execute(
                """
                SELECT * FROM sim_positions
                WHERE exchange = ? AND symbol = ? AND margin_mode = 'isolated'
                """,
                (exchange, symbol),
            ).fetchall()
            for p_row in iso_positions:
                pos = dict(p_row)
                opened_ms = int(float(pos["opened_at"]) * 1000)
                if opened_ms > c.close_ms:
                    continue
                # If opened mid-candle, only evaluate against candle.close (avoid pre-open intra-bar wick)
                eff_c = (
                    Candle(c.open_ms, c.close_ms, c.close, c.close, c.close, c.close, c.is_closed)
                    if opened_ms > c.open_ms
                    else c
                )
                ev = self._check_isolated_position_on_candle_locked(pos, eff_c, c_ts)
                if ev:
                    events.append(ev)

            if c.is_closed:
                last_closed_ms = max(last_closed_ms, c.close_ms)

        if last_closed_ms > 0:
            self._advance_cursor_locked(exchange, symbol, last_closed_ms)
        return events

    def _fill_limit_order_locked(self, order: dict[str, Any], fill_price: float, fill_ts: float) -> dict[str, Any]:
        conn = self.db.get_conn()
        fee_usdt = float(order["reserved_fee"])
        conn.execute(
            "UPDATE sim_orders SET status = 'FILLED', filled_at = ?, fill_price = ? WHERE id = ?",
            (fill_ts, fill_price, order["id"]),
        )
        conn.execute(
            "UPDATE sim_accounts SET total_fees = total_fees + ?, updated_at = ? WHERE user_id = ?",
            (fee_usdt, fill_ts, order["user_id"]),
        )
        # Fetch MMR from spec cache/default
        mmr = 0.005
        try:
            spec = self.market.get_contract_spec(order["symbol"], exchange=order["exchange"], allow_fallback=False)
            mmr = spec.mmr
        except Exception:
            pass

        pos = self._upsert_position_locked(
            user_id=order["user_id"],
            exchange=order["exchange"],
            symbol=order["symbol"],
            side=order["side"],
            margin_mode=order["margin_mode"],
            add_margin=float(order["margin_usdt"]),
            fill_price=fill_price,
            leverage=int(order["leverage"]),
            mmr=mmr,
            tp_price=order["tp_price"],
            sl_price=order["sl_price"],
            notify_frontend=order["notify_frontend"] or "",
            notify_group_id=order["notify_group_id"] or "",
            notify_message_id=order.get("notify_message_id") or "",
            now=fill_ts,
            fee_usdt=fee_usdt,
        )
        acc = conn.execute("SELECT display_name FROM sim_accounts WHERE user_id = ?", (order["user_id"],)).fetchone()
        name = acc["display_name"] if acc else order["user_id"]
        side_cn = "做多" if order["side"] == "long" else "做空"
        mode_cn = "全仓" if order["margin_mode"] == "cross" else "逐仓"
        return {
            "type": "LIMIT_FILL",
            "user_id": order["user_id"],
            "frontend": order["notify_frontend"] or "",
            "group_id": order["notify_group_id"] or "",
            "message_id": order.get("notify_message_id") or "",
            "text": (
                f"✅ [模拟盘挂单成交] {name} 的 {order['symbol']} {order['leverage']}x {mode_cn}{side_cn} (仓位 #{pos['id']}) "
                f"在 {_fmt_time(fill_ts)} 以 {_fmt_px(fill_price)} 成交（保证金 {float(order['margin_usdt']):,.2f} U，Maker 手续费 {fee_usdt:.2f} U）"
            ),
            "position": pos,
        }

    def _check_isolated_position_on_candle_locked(
        self, pos: dict[str, Any], c: Candle, c_ts: float
    ) -> Optional[dict[str, Any]]:
        side = pos["side"]
        liq = float(pos["liq_price"])
        sl = float(pos["sl_price"]) if pos["sl_price"] is not None else None
        tp = float(pos["tp_price"]) if pos["tp_price"] is not None else None

        hit_liq = (side == "long" and c.low <= liq) or (side == "short" and c.high >= liq)
        hit_sl = sl is not None and ((side == "long" and c.low <= sl) or (side == "short" and c.high >= sl))
        hit_tp = tp is not None and ((side == "long" and c.high >= tp) or (side == "short" and c.low <= tp))

        # Conservative priority: LIQUIDATION > SL > TP
        if hit_liq:
            return self._liquidate_isolated_position_locked(pos, liq, c_ts)
        if hit_sl:
            res = self._settle_position_close_locked(pos, sl, 1.0, "SL", TAKER_FEE_RATE, c_ts, note="止损触发")
            return self._build_close_event(pos, res, "🛑 [模拟盘止损]", c_ts)
        if hit_tp:
            res = self._settle_position_close_locked(pos, tp, 1.0, "TP", TAKER_FEE_RATE, c_ts, note="止盈触发")
            return self._build_close_event(pos, res, "🎯 [模拟盘止盈]", c_ts)
        return None

    def _liquidate_isolated_position_locked(
        self, pos: dict[str, Any], liq_price: float, ts: float
    ) -> dict[str, Any]:
        conn = self.db.get_conn()
        margin = float(pos["margin_usdt"])
        qty = float(pos["qty"])
        fee_usdt = qty * liq_price * TAKER_FEE_RATE
        loss = -margin

        conn.execute("DELETE FROM sim_positions WHERE id = ?", (pos["id"],))
        conn.execute(
            """
            UPDATE sim_accounts
            SET realized_pnl = realized_pnl + ?, total_fees = total_fees + ?,
                loss_trades = loss_trades + 1, liquidation_count = liquidation_count + 1, updated_at = ?
            WHERE user_id = ?
            """,
            (loss, fee_usdt, ts, pos["user_id"]),
        )
        conn.execute(
            """
            INSERT INTO sim_trades
                (user_id, exchange, symbol, side, margin_mode, action, qty, price, fee_usdt, realized_pnl, note, created_at)
            VALUES (?, ?, ?, ?, 'isolated', 'LIQUIDATION', ?, ?, ?, ?, '逐仓强平', ?)
            """,
            (pos["user_id"], pos["exchange"], pos["symbol"], pos["side"], qty, liq_price, fee_usdt, loss, ts),
        )
        acc = conn.execute("SELECT display_name, balance_usdt FROM sim_accounts WHERE user_id = ?", (pos["user_id"],)).fetchone()
        name = acc["display_name"] if acc else pos["user_id"]
        side_cn = "多单" if pos["side"] == "long" else "空单"
        return {
            "type": "LIQUIDATION",
            "user_id": pos["user_id"],
            "frontend": pos["notify_frontend"] or "",
            "group_id": pos["notify_group_id"] or "",
            "message_id": pos.get("notify_message_id") or "",
            "text": (
                f"💀 [模拟盘爆仓播报] {name} 的 {pos['symbol']} {pos['leverage']}x 逐仓{side_cn} (仓位 #{pos['id']}) "
                f"在 {_fmt_time(ts)} 触及强平价 {_fmt_px(liq_price)} 被强平！亏损 -{margin:,.2f} USDT"
                f"（剩余可用余额 {float(acc['balance_usdt']):,.2f} U）"
            ),
        }

    def _sync_cross_user_locked(self, user_id: str) -> list[dict[str, Any]]:
        """Time-aligned multi-symbol K-line replay for a user's cross-margin portfolio."""
        conn = self.db.get_conn()
        now_ms = int(time.time() * 1000)

        pairs = conn.execute(
            """
            SELECT DISTINCT exchange, symbol FROM sim_positions WHERE user_id = ? AND margin_mode = 'cross'
            UNION
            SELECT DISTINCT exchange, symbol FROM sim_orders WHERE user_id = ? AND status = 'OPEN' AND margin_mode = 'cross'
            """,
            (user_id, user_id),
        ).fetchall()
        if not pairs:
            return []

        # Fetch candles for every (exchange, symbol) in the cross portfolio
        series_by_pair: dict[tuple[str, str], dict[int, Candle]] = {}
        all_timestamps: set[int] = set()
        last_closed_by_pair: dict[tuple[str, str], int] = {}

        for row in pairs:
            ex, sym = row["exchange"], row["symbol"]
            earliest = conn.execute(
                """
                SELECT MIN(ts) AS min_ts FROM (
                    SELECT opened_at AS ts FROM sim_positions WHERE user_id = ? AND exchange = ? AND symbol = ? AND margin_mode = 'cross'
                    UNION ALL
                    SELECT created_at AS ts FROM sim_orders WHERE user_id = ? AND exchange = ? AND symbol = ? AND margin_mode = 'cross' AND status = 'OPEN'
                )
                """,
                (user_id, ex, sym, user_id, ex, sym),
            ).fetchone()
            if not earliest or earliest["min_ts"] is None:
                continue
            earliest_ms = int(float(earliest["min_ts"]) * 1000)
            start_ms = max(self._get_cursor_locked(ex, sym, earliest_ms) + 1, earliest_ms)
            candles = self._fetch_replay_candles(ex, sym, start_ms, now_ms)
            cmap = {c.open_ms: c for c in candles}
            series_by_pair[(ex, sym)] = cmap
            all_timestamps.update(cmap.keys())
            closed_list = [c.close_ms for c in candles if c.is_closed]
            if closed_list:
                last_closed_by_pair[(ex, sym)] = max(closed_list)

        if not all_timestamps:
            return []

        events: list[dict[str, Any]] = []
        last_known_price: dict[tuple[str, str], float] = {}

        for open_ms in sorted(all_timestamps):
            # Step 1: Fill cross limit orders & check TP/SL for each pair that has a candle at open_ms
            c_end_ts = min(open_ms + 59_999, now_ms) / 1000.0
            for (ex, sym), cmap in series_by_pair.items():
                c = cmap.get(open_ms)
                if c is None:
                    continue
                c_end_ts = min(c.close_ms, now_ms) / 1000.0
                last_known_price[(ex, sym)] = c.close

                open_orders = conn.execute(
                    """
                    SELECT * FROM sim_orders
                    WHERE user_id = ? AND exchange = ? AND symbol = ? AND margin_mode = 'cross' AND status = 'OPEN'
                    ORDER BY created_at ASC
                    """,
                    (user_id, ex, sym),
                ).fetchall()
                for o_row in open_orders:
                    o = dict(o_row)
                    if c.open_ms < int(float(o["created_at"]) * 1000):
                        continue
                    lim_px = float(o["price"])
                    triggered = (o["side"] == "long" and c.low <= lim_px) or (
                        o["side"] == "short" and c.high >= lim_px
                    )
                    if triggered:
                        events.append(self._fill_limit_order_locked(o, lim_px, c_end_ts))

                # Check TP / SL on cross positions (SL priority over TP)
                c_positions = conn.execute(
                    """
                    SELECT * FROM sim_positions
                    WHERE user_id = ? AND exchange = ? AND symbol = ? AND margin_mode = 'cross'
                    """,
                    (user_id, ex, sym),
                ).fetchall()
                for p_row in c_positions:
                    pos = dict(p_row)
                    if int(float(pos["opened_at"]) * 1000) > c.close_ms:
                        continue
                    sl = float(pos["sl_price"]) if pos["sl_price"] is not None else None
                    tp = float(pos["tp_price"]) if pos["tp_price"] is not None else None
                    hit_sl = sl is not None and (
                        (pos["side"] == "long" and c.low <= sl) or (pos["side"] == "short" and c.high >= sl)
                    )
                    hit_tp = tp is not None and (
                        (pos["side"] == "long" and c.high >= tp) or (pos["side"] == "short" and c.low <= tp)
                    )
                    if hit_sl:
                        res = self._settle_position_close_locked(pos, sl, 1.0, "SL", TAKER_FEE_RATE, c_end_ts, note="全仓止损")
                        events.append(self._build_close_event(pos, res, "🛑 [模拟盘止损]", c_end_ts))
                    elif hit_tp:
                        res = self._settle_position_close_locked(pos, tp, 1.0, "TP", TAKER_FEE_RATE, c_end_ts, note="全仓止盈")
                        events.append(self._build_close_event(pos, res, "🎯 [模拟盘止盈]", c_end_ts))

            # Step 2: Evaluate shared cross-margin portfolio liquidation at this minute
            cross_pos_rows = conn.execute(
                "SELECT * FROM sim_positions WHERE user_id = ? AND margin_mode = 'cross'",
                (user_id,),
            ).fetchall()
            active_cross = [
                dict(r) for r in cross_pos_rows if int(float(r["opened_at"]) * 1000) <= open_ms + 60_000
            ]
            if not active_cross:
                continue

            if self._is_cross_liquidated_at_minute(user_id, active_cross, series_by_pair, open_ms, last_known_price):
                # Real exchange rule: first cancel open cross orders and refund frozen funds, then re-check
                open_cross_orders = conn.execute(
                    "SELECT * FROM sim_orders WHERE user_id = ? AND margin_mode = 'cross' AND status = 'OPEN'",
                    (user_id,),
                ).fetchall()
                if open_cross_orders:
                    refund = sum(float(o["margin_usdt"]) + float(o["reserved_fee"]) for o in open_cross_orders)
                    conn.execute(
                        "UPDATE sim_orders SET status = 'CANCELLED' WHERE user_id = ? AND margin_mode = 'cross' AND status = 'OPEN'",
                        (user_id,),
                    )
                    conn.execute(
                        "UPDATE sim_accounts SET balance_usdt = balance_usdt + ?, updated_at = ? WHERE user_id = ?",
                        (refund, c_end_ts, user_id),
                    )
                if self._is_cross_liquidated_at_minute(user_id, active_cross, series_by_pair, open_ms, last_known_price):
                    ev = self._liquidate_cross_portfolio_locked(user_id, active_cross, series_by_pair, open_ms, last_known_price, c_end_ts)
                    events.append(ev)
                    break  # Entire cross portfolio liquidated

        for (ex, sym), closed_ms in last_closed_by_pair.items():
            self._advance_cursor_locked(ex, sym, closed_ms)
        return events

    def _is_cross_liquidated_at_minute(
        self,
        user_id: str,
        active_cross: list[dict[str, Any]],
        series_by_pair: dict[tuple[str, str], dict[int, Candle]],
        open_ms: int,
        last_known_price: dict[tuple[str, str], float],
    ) -> bool:
        conn = self.db.get_conn()
        acc = conn.execute("SELECT balance_usdt FROM sim_accounts WHERE user_id = ?", (user_id,)).fetchone()
        balance = float(acc["balance_usdt"]) if acc else 0.0

        # Group cross positions by (exchange, symbol) so hedged long+short on same symbol
        # evaluate both endpoints (low vs high) consistently instead of double-counting impossible extremes.
        by_pair: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for p in active_cross:
            by_pair.setdefault((p["exchange"], p["symbol"]), []).append(p)

        total_margin = 0.0
        total_worst_upnl = 0.0
        total_mm = 0.0

        for pair, plist in by_pair.items():
            c = series_by_pair.get(pair, {}).get(open_ms)
            for p in plist:
                total_margin += float(p["margin_usdt"])
                notional = float(p["qty"]) * float(p["entry_price"])
                total_mm += notional * (float(p["mmr"]) + TAKER_FEE_RATE)

            if c is not None:
                pnl_at_low = sum(
                    calc_unrealized_pnl(p["side"], float(p["qty"]), float(p["entry_price"]), c.low)
                    for p in plist
                )
                pnl_at_high = sum(
                    calc_unrealized_pnl(p["side"], float(p["qty"]), float(p["entry_price"]), c.high)
                    for p in plist
                )
                total_worst_upnl += min(pnl_at_low, pnl_at_high)
            else:
                px = last_known_price.get(pair)
                if px is not None:
                    total_worst_upnl += sum(
                        calc_unrealized_pnl(p["side"], float(p["qty"]), float(p["entry_price"]), px)
                        for p in plist
                    )

        cross_equity = balance + total_margin + total_worst_upnl
        return cross_equity <= total_mm

    def _liquidate_cross_portfolio_locked(
        self,
        user_id: str,
        active_cross: list[dict[str, Any]],
        series_by_pair: dict[tuple[str, str], dict[int, Candle]],
        open_ms: int,
        last_known_price: dict[tuple[str, str], float],
        ts: float,
    ) -> dict[str, Any]:
        conn = self.db.get_conn()
        acc = conn.execute("SELECT display_name, balance_usdt FROM sim_accounts WHERE user_id = ?", (user_id,)).fetchone()
        name = acc["display_name"] if acc else user_id
        wiped_balance = float(acc["balance_usdt"]) if acc else 0.0
        wiped_margin = sum(float(p["margin_usdt"]) for p in active_cross)
        total_loss = -(wiped_balance + wiped_margin)
        total_fee = 0.0

        symbols_desc = []
        notify_fe, notify_gid, notify_mid = "", "", ""
        for p in active_cross:
            pair = (p["exchange"], p["symbol"])
            c = series_by_pair.get(pair, {}).get(open_ms)
            liq_px = (c.low if p["side"] == "long" else c.high) if c else last_known_price.get(pair, float(p["entry_price"]))
            fee = float(p["qty"]) * liq_px * TAKER_FEE_RATE
            total_fee += fee
            if not notify_gid and p.get("notify_group_id"):
                notify_fe = p.get("notify_frontend") or ""
                notify_gid = p.get("notify_group_id") or ""
                notify_mid = p.get("notify_message_id") or ""
            elif not notify_mid and p.get("notify_message_id"):
                notify_mid = p.get("notify_message_id") or ""
            symbols_desc.append(f"{p['symbol']}({p['leverage']}x {'多' if p['side']=='long' else '空'})")
            conn.execute(
                """
                INSERT INTO sim_trades
                    (user_id, exchange, symbol, side, margin_mode, action, qty, price, fee_usdt, realized_pnl, note, created_at)
                VALUES (?, ?, ?, ?, 'cross', 'LIQUIDATION', ?, ?, ?, ?, '全仓强平', ?)
                """,
                (user_id, p["exchange"], p["symbol"], p["side"], float(p["qty"]), liq_px, fee, -float(p["margin_usdt"]), ts),
            )

        conn.execute("DELETE FROM sim_positions WHERE user_id = ? AND margin_mode = 'cross'", (user_id,))
        conn.execute(
            """
            UPDATE sim_accounts
            SET balance_usdt = 0.0, realized_pnl = realized_pnl + ?, total_fees = total_fees + ?,
                loss_trades = loss_trades + ?, liquidation_count = liquidation_count + 1, updated_at = ?
            WHERE user_id = ?
            """,
            (total_loss, total_fee, len(active_cross), ts, user_id),
        )
        return {
            "type": "CROSS_LIQUIDATION",
            "user_id": user_id,
            "frontend": notify_fe,
            "group_id": notify_gid,
            "message_id": notify_mid,
            "text": (
                f"💀💀 [模拟盘全仓穿仓爆仓] {name} 的全仓组合 [{', '.join(symbols_desc)}] "
                f"在 {_fmt_time(ts)} 触发全仓强平！可用余额与全仓保证金共计 {abs(total_loss):,.2f} USDT 全部归零！"
                f"（发送 `下海` 或 `B计划` 可开启 B 计划重启人生）"
            ),
        }

    def _build_close_event(self, pos: dict[str, Any], res: dict[str, Any], prefix: str, ts: float) -> dict[str, Any]:
        conn = self.db.get_conn()
        acc = conn.execute("SELECT display_name FROM sim_accounts WHERE user_id = ?", (pos["user_id"],)).fetchone()
        name = acc["display_name"] if acc else pos["user_id"]
        side_cn = "多单" if pos["side"] == "long" else "空单"
        sign = "+" if res["net_pnl"] >= 0 else ""
        # Quote the message that set TP/SL if present, else fall back to opening message
        target_mid = ""
        if res["action"] == "TP":
            target_mid = pos.get("tp_message_id") or pos.get("notify_message_id") or ""
        elif res["action"] == "SL":
            target_mid = pos.get("sl_message_id") or pos.get("notify_message_id") or ""
        else:
            target_mid = pos.get("notify_message_id") or ""
        return {
            "type": res["action"],
            "user_id": pos["user_id"],
            "frontend": pos["notify_frontend"] or "",
            "group_id": pos["notify_group_id"] or "",
            "message_id": target_mid,
            "text": (
                f"{prefix} {name} 的 {pos['symbol']} {pos['leverage']}x {side_cn} (仓位 #{pos['id']}) "
                f"在 {_fmt_time(ts)} 以 {_fmt_px(res['close_price'])} 平仓 | "
                f"净盈亏: {sign}{res['net_pnl']:,.2f} USDT ({sign}{res['roi_pct']:.1f}%) | "
                f"余额: {res['balance_usdt']:,.2f} U"
            ),
        }

    def _deliver_notifications(self, events: list[dict[str, Any]]) -> None:
        if not events or not self.sender:
            return
        # Batch by (frontend, group_id, message_id) so events tied to an original message
        # quote-reply directly to that message, while still preventing spam on bulk recovery.
        grouped: dict[tuple[str, str, str], list[str]] = {}
        for ev in events:
            fe = ev.get("frontend") or ""
            gid = ev.get("group_id") or ""
            mid = str(ev.get("message_id") or "").strip()
            txt = ev.get("text") or ""
            if fe and gid and txt:
                grouped.setdefault((fe, gid, mid), []).append(txt)

        for (fe, gid, mid), texts in grouped.items():
            merged = "\n".join(texts[:10])
            if len(texts) > 10:
                merged += f"\n...（另有 {len(texts) - 10} 条模拟盘成交/结算记录）"
            msg_dict = {
                "frontend": fe,
                "context": {"group_id": gid, "user_id": "", "message_id": mid},
            }
            try:
                if mid:
                    self.sender.send_text(msg_dict, merged, reply=True, target_id=mid)
                else:
                    self.sender.send_text(msg_dict, merged, reply=False)
            except Exception as e:
                logger.warning("[PaperTrade] Failed to deliver notification to %s:%s (mid=%s): %s", fe, gid, mid, e)

    # ------------------------------------------------------------------
    # Portfolio & Global Leaderboard
    # ------------------------------------------------------------------

    def get_portfolio(
        self,
        user_id: str,
        display_name: str = "",
        sync_first: bool = True,
    ) -> dict[str, Any]:
        if sync_first:
            self.sync_user(user_id)

        with self._lock:
            acc = self.get_or_create_account(user_id, display_name)
            conn = self.db.get_conn()
            pos_rows = [dict(r) for r in conn.execute("SELECT * FROM sim_positions WHERE user_id = ? ORDER BY opened_at ASC", (user_id,)).fetchall()]
            ord_rows = [dict(r) for r in conn.execute("SELECT * FROM sim_orders WHERE user_id = ? AND status = 'OPEN' ORDER BY id ASC", (user_id,)).fetchall()]

        # Fetch live mark prices for all active positions
        mark_prices: dict[tuple[str, str], float] = {}
        for p in pos_rows:
            key = (p["exchange"], p["symbol"])
            if key not in mark_prices:
                try:
                    spec = self.market.get_contract_spec(p["symbol"], exchange=p["exchange"], allow_fallback=False)
                    mark_prices[key] = spec.last_price
                except Exception:
                    mark_prices[key] = float(p["entry_price"])

        balance = float(acc["balance_usdt"])
        frozen_orders = sum(float(o["margin_usdt"]) + float(o["reserved_fee"]) for o in ord_rows)

        cross_positions = [p for p in pos_rows if p["margin_mode"] == "cross"]
        cross_margin_sum = sum(float(p["margin_usdt"]) for p in cross_positions)
        cross_upnl_sum = sum(
            calc_unrealized_pnl(p["side"], float(p["qty"]), float(p["entry_price"]), mark_prices[(p["exchange"], p["symbol"])])
            for p in cross_positions
        )
        cross_mm_sum = sum(
            float(p["qty"]) * float(p["entry_price"]) * (float(p["mmr"]) + TAKER_FEE_RATE)
            for p in cross_positions
        )
        cross_equity = balance + cross_margin_sum + cross_upnl_sum
        cross_cushion = cross_equity - cross_mm_sum
        cross_margin_ratio = (cross_mm_sum / cross_equity * 100.0) if (cross_positions and cross_equity > 0) else (100.0 if cross_positions else 0.0)

        enriched_positions = []
        total_pos_margin = 0.0
        total_upnl = 0.0
        for p in pos_rows:
            mark = mark_prices[(p["exchange"], p["symbol"])]
            upnl = calc_unrealized_pnl(p["side"], float(p["qty"]), float(p["entry_price"]), mark)
            margin = float(p["margin_usdt"])
            total_pos_margin += margin
            total_upnl += upnl
            if p["margin_mode"] == "cross":
                qty = float(p["qty"])
                ref_liq = max(0.0, mark - cross_cushion / qty) if p["side"] == "long" else (mark + cross_cushion / qty)
            else:
                ref_liq = float(p["liq_price"])

            enriched_positions.append({
                **p,
                "mark_price": mark,
                "unrealized_pnl": upnl,
                "roi_pct": (upnl / margin * 100.0) if margin > 0 else 0.0,
                "display_liq_price": ref_liq,
            })

        total_equity = balance + frozen_orders + total_pos_margin + total_upnl
        total_roi_pct = ((total_equity - INITIAL_BALANCE_USDT) / INITIAL_BALANCE_USDT) * 100.0
        return {
            "account": acc,
            "balance_usdt": balance,
            "frozen_orders_usdt": frozen_orders,
            "positions": enriched_positions,
            "orders": ord_rows,
            "total_upnl": total_upnl,
            "total_equity": total_equity,
            "total_roi_pct": total_roi_pct,
            "cross_equity": cross_equity if cross_positions else None,
            "cross_margin_ratio": cross_margin_ratio if cross_positions else None,
        }

    def get_leaderboard(self, sort_by: str = "equity", limit: int = 15) -> list[dict[str, Any]]:
        """Global cross-platform leaderboard."""
        self.sync_all_active()
        conn = self.db.get_conn()
        accounts = [dict(r) for r in conn.execute("SELECT * FROM sim_accounts").fetchall()]
        if not accounts:
            return []

        # Fetch unique active prices once
        all_pos = [dict(r) for r in conn.execute("SELECT * FROM sim_positions").fetchall()]
        all_ord = [dict(r) for r in conn.execute("SELECT * FROM sim_orders WHERE status = 'OPEN'").fetchall()]

        mark_prices: dict[tuple[str, str], float] = {}
        for p in all_pos:
            key = (p["exchange"], p["symbol"])
            if key not in mark_prices:
                try:
                    spec = self.market.get_contract_spec(p["symbol"], exchange=p["exchange"], allow_fallback=False)
                    mark_prices[key] = spec.last_price
                except Exception:
                    mark_prices[key] = float(p["entry_price"])

        pos_by_u: dict[str, list[dict[str, Any]]] = {}
        for p in all_pos:
            pos_by_u.setdefault(p["user_id"], []).append(p)
        ord_by_u: dict[str, list[dict[str, Any]]] = {}
        for o in all_ord:
            ord_by_u.setdefault(o["user_id"], []).append(o)

        board = []
        for acc in accounts:
            uid = acc["user_id"]
            bal = float(acc["balance_usdt"])
            frozen = sum(float(o["margin_usdt"]) + float(o["reserved_fee"]) for o in ord_by_u.get(uid, []))
            p_margin = 0.0
            upnl = 0.0
            for p in pos_by_u.get(uid, []):
                p_margin += float(p["margin_usdt"])
                mark = mark_prices[(p["exchange"], p["symbol"])]
                upnl += calc_unrealized_pnl(p["side"], float(p["qty"]), float(p["entry_price"]), mark)

            equity = bal + frozen + p_margin + upnl
            roi_pct = ((equity - INITIAL_BALANCE_USDT) / INITIAL_BALANCE_USDT) * 100.0
            wins = int(acc["win_trades"])
            losses = int(acc["loss_trades"])
            win_rate = (wins / (wins + losses) * 100.0) if (wins + losses) > 0 else 0.0

            board.append({
                "user_id": uid,
                "display_name": acc["display_name"] or uid,
                "equity": equity,
                "roi_pct": roi_pct,
                "realized_pnl": float(acc["realized_pnl"]),
                "unrealized_pnl": upnl,
                "win_trades": wins,
                "loss_trades": losses,
                "win_rate": win_rate,
                "liquidation_count": int(acc["liquidation_count"]),
                "plan_b_count": int(acc["plan_b_count"]),
                "open_positions": len(pos_by_u.get(uid, [])),
            })

        if sort_by in ("plan_b", "下海", "爆仓", "liq"):
            board.sort(key=lambda x: (x["plan_b_count"], x["liquidation_count"], -x["equity"]), reverse=True)
        else:
            board.sort(key=lambda x: (x["equity"], -x["plan_b_count"]), reverse=True)

        return board[:limit]
