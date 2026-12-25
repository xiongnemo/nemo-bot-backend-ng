"""
Unified Market Data Layer (core/market_data.py)
-----------------------------------------------
Provides normalized contract specs (max leverage, MMR, live bid/ask/last) and
historical OHLCV candlestick fetching across Gate, Binance, OKX, Hyperliquid,
and TradingView (for TradFi/macro symbols).

Designed as a shared foundation for Paper Trading, and future unification with
`crypto_trend` (画线) and `tradingview` (tv).
"""

from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlparse

import requests

logger = logging.getLogger(__name__)

DEFAULT_EXCHANGE = "gate"
FALLBACK_MAX_LEVERAGE = 5
DEFAULT_MMR = 0.005

EXCHANGE_ALIASES = {
    "gate": "gate",
    "gateio": "gate",
    "gate.io": "gate",
    "gt": "gate",
    "binance": "binance",
    "bn": "binance",
    "币安": "binance",
    "okx": "okx",
    "ok": "okx",
    "欧易": "okx",
    "hl": "hyperliquid",
    "hyperliquid": "hyperliquid",
    "tv": "tv",
    "tradingview": "tv",
}

INTERVAL_MS = {
    "1m": 60_000,
    "5m": 300_000,
    "15m": 900_000,
    "1h": 3_600_000,
    "4h": 14_400_000,
    "1d": 86_400_000,
}

# Known Binance USDT-M max leverage defaults (Binance leverageBracket requires auth)
BINANCE_MAX_LEVERAGE = {
    "BTC": 125,
    "ETH": 100,
    "BNB": 75,
    "SOL": 75,
    "XRP": 75,
    "DOGE": 75,
    "ADA": 75,
    "AVAX": 50,
    "LINK": 75,
    "DOT": 50,
    "SUI": 75,
    "LTC": 75,
    "BCH": 75,
    "TRX": 75,
    "TON": 50,
    "PEPE": 50,
    "1000PEPE": 50,
    "WIF": 50,
    "HYPE": 50,
    "ZEC": 50,
}

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "application/json",
}


class MarketDataError(Exception):
    """Raised when market data or symbol spec cannot be fetched."""


@dataclass(frozen=True)
class ContractSpec:
    exchange: str
    symbol: str           # Canonical symbol (e.g. "BTC", "ETH", or TV symbol "OANDA:XAUUSD")
    max_leverage: int
    mmr: float
    last_price: float
    bid: float
    ask: float
    market_type: str = "futures"  # "futures" | "tradfi"


@dataclass(frozen=True)
class Candle:
    open_ms: int
    close_ms: int
    open: float
    high: float
    low: float
    close: float
    is_closed: bool = True


def normalize_exchange(exchange: Optional[str]) -> str:
    if not exchange:
        return DEFAULT_EXCHANGE
    return EXCHANGE_ALIASES.get(exchange.strip().lower(), exchange.strip().lower())


def normalize_cex_base(symbol: str) -> str:
    """Normalize 'BTCUSDT', 'BTC_USDT', 'BTC-USDT-SWAP', 'btc' -> 'BTC'."""
    s = symbol.strip().upper().replace("$", "")
    for suffix in ("-USDT-SWAP", "_USDT", "-USDT", "/USDT", "USDT", ".P"):
        if s.endswith(suffix) and len(s) > len(suffix):
            s = s[: -len(suffix)]
            break
    return s


def _is_binance_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host == "binance.com" or host.endswith(".binance.com")


class MarketDataProvider:
    """Unified multi-exchange market data & historical K-line client."""

    def __init__(self, timeout: float = 8.0):
        self.timeout = timeout
        self._session = requests.Session()
        self._session.headers.update(_HEADERS)
        self._direct_session = requests.Session()
        self._direct_session.trust_env = False
        self._direct_session.headers.update(_HEADERS)
        self._spec_cache: dict[tuple[str, str], tuple[float, int, float]] = {}
        self._cache_lock = threading.Lock()
        self._hl_meta_cache: tuple[float, dict] = (0.0, {})

    def _get_json(self, url: str, params: dict | None = None):
        session = self._direct_session if _is_binance_url(url) else self._session
        resp = session.get(url, params=params, timeout=self.timeout)
        if resp.status_code != 200:
            raise MarketDataError(f"HTTP {resp.status_code} from {url}: {resp.text[:160]}")
        return resp.json()

    def _post_json(self, url: str, payload: dict):
        session = self._direct_session if _is_binance_url(url) else self._session
        resp = session.post(url, json=payload, timeout=self.timeout)
        if resp.status_code != 200:
            raise MarketDataError(f"HTTP {resp.status_code} from {url}: {resp.text[:160]}")
        return resp.json()

    # ------------------------------------------------------------------
    # Contract Spec & Live Quote
    # ------------------------------------------------------------------

    def get_contract_spec(
        self,
        symbol: str,
        exchange: Optional[str] = None,
        allow_fallback: bool = True,
    ) -> ContractSpec:
        """Fetch live price + exchange max leverage + MMR for a symbol."""
        ex = normalize_exchange(exchange)
        raw_sym = symbol.strip()
        if not raw_sym:
            raise MarketDataError("标的名称不能为空")

        # Explicit TradingView symbol (e.g. "NASDAQ:NVDA", "OANDA:XAUUSD")
        if ":" in raw_sym and ex != "tv":
            ex = "tv"

        if ex == "gate":
            try:
                return self._spec_gate(raw_sym)
            except MarketDataError as e:
                if not allow_fallback:
                    raise
                logger.info("[MarketData] Gate spec miss for %s (%s), trying fallbacks...", raw_sym, e)
                for fb in ("binance", "tv"):
                    try:
                        return self.get_contract_spec(raw_sym, exchange=fb, allow_fallback=False)
                    except MarketDataError:
                        continue
                raise e
        elif ex == "binance":
            return self._spec_binance(raw_sym)
        elif ex == "okx":
            return self._spec_okx(raw_sym)
        elif ex == "hyperliquid":
            return self._spec_hyperliquid(raw_sym)
        elif ex == "tv":
            return self._spec_tv(raw_sym)
        else:
            raise MarketDataError(f"不支持的交易所: {exchange}")

    def _spec_gate(self, raw_sym: str) -> ContractSpec:
        base = normalize_cex_base(raw_sym)
        pair = f"{base}_USDT"
        try:
            contract = self._get_json(f"https://api.gateio.ws/api/v4/futures/usdt/contracts/{pair}")
            if isinstance(contract, dict) and contract.get("name"):
                max_lev = int(float(contract.get("leverage_max") or FALLBACK_MAX_LEVERAGE))
                mmr = float(contract.get("maintenance_rate") or DEFAULT_MMR)
                last_px = float(contract.get("last_price") or contract.get("mark_price") or 0)
                if last_px <= 0:
                    raise MarketDataError(f"Gate 合约 {pair} 无有效价格")
                # Fetch top-of-book bid/ask from tickers endpoint
                bid, ask = last_px, last_px
                try:
                    tickers = self._get_json(
                        "https://api.gateio.ws/api/v4/futures/usdt/tickers",
                        params={"contract": pair},
                    )
                    if isinstance(tickers, list) and tickers:
                        t0 = tickers[0]
                        b = float(t0.get("highest_bid") or 0)
                        a = float(t0.get("lowest_ask") or 0)
                        if b > 0:
                            bid = b
                        if a > 0:
                            ask = a
                        lp = float(t0.get("last") or 0)
                        if lp > 0:
                            last_px = lp
                except Exception:
                    pass
                return ContractSpec(
                    exchange="gate",
                    symbol=base,
                    max_leverage=max(1, max_lev),
                    mmr=max(0.001, mmr),
                    last_price=last_px,
                    bid=bid,
                    ask=ask,
                    market_type="futures",
                )
        except MarketDataError:
            pass

        # Fallback: Gate TradFi (US stocks / metals on Gate)
        try:
            data = self._get_json(
                f"https://api.gateio.ws/api/v4/tradfi/symbols/{base}/klines",
                params={"kline_type": "1m", "limit": 2},
            )
            bars = data.get("data", {}).get("list", []) if isinstance(data, dict) else []
            if bars:
                last_px = float(bars[-1].get("c") or 0)
                if last_px > 0:
                    return ContractSpec(
                        exchange="gate",
                        symbol=base,
                        max_leverage=FALLBACK_MAX_LEVERAGE,
                        mmr=0.01,
                        last_price=last_px,
                        bid=last_px,
                        ask=last_px,
                        market_type="tradfi",
                    )
        except Exception:
            pass

        raise MarketDataError(f"Gate 未找到合约标的 {base}")

    def _spec_binance(self, raw_sym: str) -> ContractSpec:
        base = normalize_cex_base(raw_sym)
        pair = f"{base}USDT"
        data = self._get_json(
            "https://fapi.binance.com/fapi/v1/ticker/bookTicker",
            params={"symbol": pair},
        )
        bid = float(data.get("bidPrice") or 0)
        ask = float(data.get("askPrice") or 0)
        last_px = (bid + ask) / 2.0 if (bid > 0 and ask > 0) else max(bid, ask)
        if last_px <= 0:
            raise MarketDataError(f"Binance 未找到合约标的 {pair}")
        max_lev = BINANCE_MAX_LEVERAGE.get(base, FALLBACK_MAX_LEVERAGE)
        return ContractSpec(
            exchange="binance",
            symbol=base,
            max_leverage=max_lev,
            mmr=DEFAULT_MMR,
            last_price=last_px,
            bid=bid or last_px,
            ask=ask or last_px,
            market_type="futures",
        )

    def _spec_okx(self, raw_sym: str) -> ContractSpec:
        base = normalize_cex_base(raw_sym)
        inst_id = f"{base}-USDT-SWAP"
        max_lev = self._get_cached_okx_lever(inst_id)
        t_data = self._get_json(
            "https://www.okx.com/api/v5/market/ticker",
            params={"instId": inst_id},
        )
        rows = t_data.get("data", []) if isinstance(t_data, dict) else []
        if not rows:
            raise MarketDataError(f"OKX 未找到永续合约 {inst_id}")
        row = rows[0]
        last_px = float(row.get("last") or 0)
        bid = float(row.get("bidPx") or last_px)
        ask = float(row.get("askPx") or last_px)
        if last_px <= 0:
            raise MarketDataError(f"OKX {inst_id} 价格无效")
        return ContractSpec(
            exchange="okx",
            symbol=base,
            max_leverage=max_lev,
            mmr=DEFAULT_MMR,
            last_price=last_px,
            bid=bid,
            ask=ask,
            market_type="futures",
        )

    def _get_cached_okx_lever(self, inst_id: str) -> int:
        key = ("okx", inst_id)
        now = time.time()
        with self._cache_lock:
            hit = self._spec_cache.get(key)
            if hit and now - hit[0] < 600:
                return hit[1]
        max_lev = FALLBACK_MAX_LEVERAGE
        try:
            res = self._get_json(
                "https://www.okx.com/api/v5/public/instruments",
                params={"instType": "SWAP", "instId": inst_id},
            )
            rows = res.get("data", []) if isinstance(res, dict) else []
            if rows and rows[0].get("lever"):
                max_lev = max(1, int(float(rows[0]["lever"])))
        except Exception:
            pass
        with self._cache_lock:
            self._spec_cache[key] = (now, max_lev, DEFAULT_MMR)
        return max_lev

    def _spec_hyperliquid(self, raw_sym: str) -> ContractSpec:
        base = normalize_cex_base(raw_sym)
        res = self._post_json("https://api.hyperliquid.xyz/info", {"type": "metaAndAssetCtxs"})
        if not isinstance(res, list) or len(res) < 2:
            raise MarketDataError("Hyperliquid 返回格式异常")
        universe = res[0].get("universe", [])
        ctxs = res[1]
        for idx, asset in enumerate(universe):
            if str(asset.get("name", "")).upper() == base:
                ctx = ctxs[idx] if idx < len(ctxs) else {}
                last_px = float(ctx.get("markPx") or ctx.get("midPx") or 0)
                if last_px <= 0:
                    raise MarketDataError(f"Hyperliquid {base} 价格无效")
                max_lev = int(asset.get("maxLeverage") or FALLBACK_MAX_LEVERAGE)
                return ContractSpec(
                    exchange="hyperliquid",
                    symbol=base,
                    max_leverage=max(1, max_lev),
                    mmr=DEFAULT_MMR,
                    last_price=last_px,
                    bid=last_px,
                    ask=last_px,
                    market_type="futures",
                )
        raise MarketDataError(f"Hyperliquid 未找到标的 {base}")

    def _spec_tv(self, raw_sym: str) -> ContractSpec:
        try:
            from plugins.tradingview import TradingViewClient, resolve_symbol
        except Exception as e:
            raise MarketDataError(f"TradingView 模块不可用: {e}")

        tv_sym = resolve_symbol(raw_sym)
        client = TradingViewClient()
        last_px = 0.0
        try:
            quote = client.fetch_quote(tv_sym)
            if quote and quote.get("lp"):
                last_px = float(quote["lp"])
        except Exception:
            pass
        if last_px <= 0:
            df = client.fetch_klines(tv_sym, interval="1m", n_bars=5)
            if df is not None and not df.empty:
                close_col = "Close" if "Close" in df.columns else "close"
                last_px = float(df[close_col].iloc[-1])
        if last_px <= 0:
            raise MarketDataError(f"TradingView 未获取到 {tv_sym} 报价")
        return ContractSpec(
            exchange="tv",
            symbol=tv_sym,
            max_leverage=FALLBACK_MAX_LEVERAGE,
            mmr=0.01,
            last_price=last_px,
            bid=last_px,
            ask=last_px,
            market_type="tradfi",
        )

    # ------------------------------------------------------------------
    # Historical K-lines Range Fetcher (for Offline Replay)
    # ------------------------------------------------------------------

    def fetch_klines_range(
        self,
        exchange: str,
        symbol: str,
        interval: str,
        start_ms: int,
        end_ms: int,
    ) -> list[Candle]:
        """Fetch OHLC candles covering [start_ms, end_ms], sorted ascending by open_ms."""
        ex = normalize_exchange(exchange)
        step_ms = INTERVAL_MS.get(interval, 60_000)
        if end_ms < start_ms:
            return []

        if ex == "gate":
            candles = self._klines_gate(symbol, interval, start_ms, end_ms, step_ms)
        elif ex == "binance":
            candles = self._klines_binance(symbol, interval, start_ms, end_ms, step_ms)
        elif ex == "okx":
            candles = self._klines_okx(symbol, interval, start_ms, end_ms, step_ms)
        elif ex == "hyperliquid":
            candles = self._klines_hyperliquid(symbol, interval, start_ms, end_ms, step_ms)
        elif ex == "tv":
            candles = self._klines_tv(symbol, interval, start_ms, end_ms, step_ms)
        else:
            raise MarketDataError(f"不支持的 K 线交易所: {exchange}")

        # Deduplicate by open_ms and sort ascending
        dedup: dict[int, Candle] = {}
        now_ms = int(time.time() * 1000)
        for c in candles:
            if c.close_ms < start_ms or c.open_ms > end_ms:
                continue
            dedup[c.open_ms] = Candle(
                open_ms=c.open_ms,
                close_ms=c.close_ms,
                open=c.open,
                high=c.high,
                low=c.low,
                close=c.close,
                is_closed=(c.close_ms <= now_ms),
            )
        return [dedup[k] for k in sorted(dedup.keys())]

    def _klines_gate(
        self, symbol: str, interval: str, start_ms: int, end_ms: int, step_ms: int
    ) -> list[Candle]:
        base = normalize_cex_base(symbol)
        pair = f"{base}_USDT"
        out: list[Candle] = []
        cursor_s = max(0, start_ms // 1000)
        end_s = max(cursor_s + 1, math.ceil(end_ms / 1000))
        step_s = max(1, step_ms // 1000)
        max_span_s = step_s * 1800  # Gate max ~2000 candles per call

        try:
            while cursor_s <= end_s:
                chunk_end = min(end_s, cursor_s + max_span_s)
                rows = self._get_json(
                    "https://api.gateio.ws/api/v4/futures/usdt/candlesticks",
                    params={
                        "contract": pair,
                        "interval": interval,
                        "from": cursor_s,
                        "to": chunk_end,
                    },
                )
                if not isinstance(rows, list) or not rows:
                    if chunk_end >= end_s:
                        break
                    cursor_s = chunk_end + step_s
                    continue
                for r in rows:
                    o_ms = int(r["t"]) * 1000
                    out.append(
                        Candle(
                            open_ms=o_ms,
                            close_ms=o_ms + step_ms - 1,
                            open=float(r["o"]),
                            high=float(r["h"]),
                            low=float(r["l"]),
                            close=float(r["c"]),
                        )
                    )
                if chunk_end >= end_s:
                    break
                cursor_s = chunk_end + step_s
            if out:
                return out
        except MarketDataError:
            pass

        # Fallback: Gate TradFi klines
        try:
            limit = min(500, max(10, int((end_ms - start_ms) / step_ms) + 5))
            data = self._get_json(
                f"https://api.gateio.ws/api/v4/tradfi/symbols/{base}/klines",
                params={"kline_type": interval, "limit": limit},
            )
            bars = data.get("data", {}).get("list", []) if isinstance(data, dict) else []
            for r in bars:
                o_ms = int(r["t"]) * 1000
                out.append(
                    Candle(
                        open_ms=o_ms,
                        close_ms=o_ms + step_ms - 1,
                        open=float(r["o"]),
                        high=float(r["h"]),
                        low=float(r["l"]),
                        close=float(r["c"]),
                    )
                )
        except Exception as e:
            logger.warning("[MarketData] Gate klines fallback failed for %s: %s", symbol, e)
        return out

    def _klines_binance(
        self, symbol: str, interval: str, start_ms: int, end_ms: int, step_ms: int
    ) -> list[Candle]:
        base = normalize_cex_base(symbol)
        pair = f"{base}USDT"
        out: list[Candle] = []
        cursor = start_ms
        while cursor <= end_ms:
            rows = self._get_json(
                "https://fapi.binance.com/fapi/v1/klines",
                params={
                    "symbol": pair,
                    "interval": interval,
                    "startTime": cursor,
                    "endTime": end_ms,
                    "limit": 1500,
                },
            )
            if not isinstance(rows, list) or not rows:
                break
            for r in rows:
                o_ms = int(r[0])
                c_ms = int(r[6])
                out.append(
                    Candle(
                        open_ms=o_ms,
                        close_ms=c_ms,
                        open=float(r[1]),
                        high=float(r[2]),
                        low=float(r[3]),
                        close=float(r[4]),
                    )
                )
            last_open = int(rows[-1][0])
            if last_open < cursor or len(rows) < 1500:
                break
            cursor = last_open + step_ms
        return out

    def _klines_okx(
        self, symbol: str, interval: str, start_ms: int, end_ms: int, step_ms: int
    ) -> list[Candle]:
        base = normalize_cex_base(symbol)
        inst_id = f"{base}-USDT-SWAP"
        bar_map = {"1m": "1m", "5m": "5m", "15m": "15m", "1h": "1H", "4h": "4H", "1d": "1D"}
        bar = bar_map.get(interval, interval)
        out: list[Candle] = []
        # OKX returns newest-first; `after` returns older records strictly before timestamp
        after_cursor: Optional[int] = end_ms + step_ms
        for _ in range(15):
            params: dict = {"instId": inst_id, "bar": bar, "limit": "100"}
            if after_cursor is not None:
                params["after"] = str(after_cursor)
            res = self._get_json("https://www.okx.com/api/v5/market/candles", params=params)
            rows = res.get("data", []) if isinstance(res, dict) else []
            if not rows:
                break
            oldest = None
            for r in rows:
                o_ms = int(r[0])
                if oldest is None or o_ms < oldest:
                    oldest = o_ms
                out.append(
                    Candle(
                        open_ms=o_ms,
                        close_ms=o_ms + step_ms - 1,
                        open=float(r[1]),
                        high=float(r[2]),
                        low=float(r[3]),
                        close=float(r[4]),
                    )
                )
            if oldest is None or oldest <= start_ms or len(rows) < 100:
                break
            after_cursor = oldest
        return out

    def _klines_hyperliquid(
        self, symbol: str, interval: str, start_ms: int, end_ms: int, step_ms: int
    ) -> list[Candle]:
        base = normalize_cex_base(symbol)
        rows = self._post_json(
            "https://api.hyperliquid.xyz/info",
            {
                "type": "candleSnapshot",
                "req": {
                    "coin": base,
                    "interval": interval,
                    "startTime": start_ms,
                    "endTime": end_ms,
                },
            },
        )
        out: list[Candle] = []
        if isinstance(rows, list):
            for r in rows:
                o_ms = int(r["t"])
                c_ms = int(r.get("T") or (o_ms + step_ms - 1))
                out.append(
                    Candle(
                        open_ms=o_ms,
                        close_ms=c_ms,
                        open=float(r["o"]),
                        high=float(r["h"]),
                        low=float(r["l"]),
                        close=float(r["c"]),
                    )
                )
        return out

    def _klines_tv(
        self, symbol: str, interval: str, start_ms: int, end_ms: int, step_ms: int
    ) -> list[Candle]:
        try:
            from plugins.tradingview import TradingViewClient, resolve_symbol
        except Exception as e:
            raise MarketDataError(f"TradingView 模块不可用: {e}")

        tv_sym = symbol if ":" in symbol else resolve_symbol(symbol)
        n_bars = min(500, max(10, int((end_ms - start_ms) / step_ms) + 10))
        client = TradingViewClient()
        df = client.fetch_klines(tv_sym, interval=interval, n_bars=n_bars)
        out: list[Candle] = []
        if df is not None and not df.empty:
            o_col = "Open" if "Open" in df.columns else "open"
            h_col = "High" if "High" in df.columns else "high"
            l_col = "Low" if "Low" in df.columns else "low"
            c_col = "Close" if "Close" in df.columns else "close"
            for ts, row in df.iterrows():
                o_ms = int(ts.timestamp() * 1000)
                out.append(
                    Candle(
                        open_ms=o_ms,
                        close_ms=o_ms + step_ms - 1,
                        open=float(row[o_col]),
                        high=float(row[h_col]),
                        low=float(row[l_col]),
                        close=float(row[c_col]),
                    )
                )
        return out
