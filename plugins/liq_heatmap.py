"""
Crypto Liquidation Heatmap Plugin (5-Exchange Aggregated Pro Terminal)
----------------------------------------------------------------------
Generates a high-DPI, dark-terminal Liquidation Heatmap + Orderbook Liquidity Wall chart:
  1. Optional Tier-1 CoinGlass Official Open API v4 (if `CG_API_KEY` / config key is configured).
  2. Built-in Tier-2 Multi-Exchange Public Aggregation Engine (zero API key required):
     - Concurrently aggregates 5 major perp venues:
         Binance Futures (BN) + OKX Swap (OKX) + Bitget Futures (BG)
         + Gate.io Futures (GT) + Hyperliquid Perp (HL)
     - Sums real Open Interest, Volume, Taker Flow, OI-weighted Funding & Long/Short Ratios,
       and exact contract-scaled Live Orderbook Depth Walls across all active exchanges!
     - Fuses real 12-exchange 24h actual liquidations & cluster calibration from MarginPad
       (falling back to Gate.io 24h real liquidations when needed).
     - Runs a causal price-sweep extinction liquidation heatmap model with real orderbook
       confluence highlighting.
  3. Pro 5-panel Bloomberg/CoinGlass-Pro dark terminal visual dashboard.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import time
import uuid
import concurrent.futures
from datetime import datetime, timezone, timedelta
from typing import Any

import numpy as np
import requests
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
import matplotlib.ticker as mticker
from matplotlib.colors import LinearSegmentedColormap
from matplotlib.patches import FancyBboxPatch

from config import backend_config
from core.message import Message
from utilities import generic_exception_handler

logger = logging.getLogger(__name__)

# Prefer HarmonyOS Sans SC on Windows for razor-sharp CJK + tabular numerals
matplotlib.rcParams["font.sans-serif"] = [
    "HarmonyOS Sans SC",
    "Microsoft YaHei",
    "PingFang SC",
    "SimHei",
    "WenQuanYi Micro Hei",
    "DejaVu Sans",
    "sans-serif",
]
matplotlib.rcParams["axes.unicode_minus"] = False
matplotlib.rcParams["text.parse_math"] = False

_name = "全网合约爆仓清算热力图 (多所聚合 + 盘口墙)"
_command = ["爆仓图", "清算图", "清算热力图", "爆仓热力图", "liq", "liqmap", "coinglass", "cg"]
_require_space = True
_man = """查询加密货币永续合约全网聚合清算热力图（并发聚合 Binance + OKX + Bitget + Gate + Hyperliquid 行情、持仓量、盘口大单墙与 12 所 24h 实爆数据）。
用法:
  爆仓图 <币种> [时间范围] [交易所]
示例:
  爆仓图 BTC              (默认全网多所聚合 · 3天)
  爆仓图 ETH 24h          (全网聚合 · 24小时)
  爆仓图 MAGMA 3d         (山寨币自动聚合全网有盘的交易所)
  爆仓图 RITUAL 3d gate   (指定单所 Gate.io)
  爆仓图 HYPE 3d hl       (指定单所 Hyperliquid)
支持范围: 12h, 24h(1d), 3d(默认), 7d(1w), 14d, 30d(1m)
支持交易所: 默认全网聚合(all)，也可指定 binance/bn, okx, bitget/bg, gate/gt, hyperliquid/hl
"""

_tool_description = (
    "生成加密货币永续合约全网多所聚合清算热力图（并发聚合 Binance/OKX/Bitget/Gate/Hyperliquid 持仓量、多空比、资金费率、"
    "实时盘口大单墙与 24h 实际爆仓流，渲染 CoinGlass Pro 风格高清终端图表并返回结构化上下方磁吸价位数据）。"
    "当群友询问某币种（BTC、ETH、SOL、MAGMA、BAN、RITUAL、HYPE 等）的爆仓图、清算图、清算热力图、上下方流动性磁吸区、"
    "盘口挂单墙或 CoinGlass 热力图时调用。参数 query 示例：'BTC'、'ETH 24h'、'MAGMA 3d'、'RITUAL 3d gate'。"
)
_enabled = 1

TZ_BJ = timezone(timedelta(hours=8))

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "application/json",
}

# Range specification: label -> (interval, bar_count, x_fmt, cg_range, bar_seconds)
RANGE_SPECS: dict[str, tuple[str, int, str, str, int]] = {
    "12h": ("5m", 144, "%H:%M", "12h", 300),
    "24h": ("15m", 96, "%H:%M", "24h", 900),
    "3d": ("30m", 144, "%m/%d %H:%M", "3d", 1800),
    "7d": ("1h", 168, "%m/%d", "7d", 3600),
    "14d": ("2h", 168, "%m/%d", "14d", 7200),
    "30d": ("4h", 180, "%m/%d", "30d", 14400),
}

RANGE_ALIASES: dict[str, str] = {
    "12H": "12h", "12小时": "12h", "半天": "12h",
    "24H": "24h", "1D": "24h", "24小时": "24h", "1天": "24h", "一天": "24h",
    "3D": "3d", "3天": "3d", "三天": "3d", "72H": "3d",
    "7D": "7d", "1W": "7d", "7天": "7d", "一周": "7d", "1周": "7d",
    "14D": "14d", "2W": "14d", "14天": "14d", "两周": "14d",
    "30D": "30d", "1M": "30d", "30天": "30d", "一月": "30d", "1月": "30d",
}

EXCHANGE_ALIASES: dict[str, str] = {
    "ALL": "all", "聚合": "all", "全网": "all",
    "BINANCE": "binance", "BN": "binance", "币安": "binance",
    "OKX": "okx", "OK": "okx", "欧易": "okx",
    "BITGET": "bitget", "BG": "bitget",
    "GATE": "gate", "GATEIO": "gate", "GT": "gate", "芝麻": "gate",
    "HYPERLIQUID": "hyperliquid", "HL": "hyperliquid",
}

ALL_EXCHANGES: tuple[str, ...] = ("binance", "okx", "bitget", "gate", "hyperliquid")

BINANCE_MAX_LEVERAGE: dict[str, int] = {
    "BTC": 125, "ETH": 100, "BNB": 75, "SOL": 75, "XRP": 75,
    "DOGE": 75, "ADA": 75, "AVAX": 50, "LINK": 75, "DOT": 50,
    "SUI": 75, "LTC": 75, "BCH": 75, "TRX": 75, "TON": 50,
    "PEPE": 50, "WIF": 50, "HYPE": 50, "PAXG": 50,
}

# True CoinGlass-Pro deep obsidian-indigo -> royal-blue -> luminous-teal -> emerald -> molten-gold palette
PRO_HEATMAP_CMAP = LinearSegmentedColormap.from_list(
    "nemo_liq_pro",
    [
        (0.00, "#0a081b"),
        (0.16, "#130d34"),
        (0.32, "#1f1554"),
        (0.48, "#1b3a78"),
        (0.64, "#0f7e90"),
        (0.78, "#20c489"),
        (0.90, "#e5e842"),
        (0.97, "#ffef66"),
        (1.00, "#fffbe0"),
    ],
    N=512,
)


# ---------------------------------------------------------------------------
# Formatting & Argument Parsing Helpers
# ---------------------------------------------------------------------------

def fmt_price(val: float) -> str:
    """Adaptive price formatter preserving meaningful digits for altcoins & BTC alike."""
    try:
        v = float(val)
    except Exception:
        return str(val)
    av = abs(v)
    if av == 0:
        return "0.00"
    if av >= 1000:
        return f"{v:,.1f}"
    if av >= 10:
        return f"{v:,.2f}"
    if av >= 1:
        return f"{v:,.3f}"
    if av >= 0.01:
        return f"{v:.4f}"
    if av >= 0.0001:
        return f"{v:.6f}"
    return f"{v:.8f}"


def fmt_usd(val: float) -> str:
    """Compact USD formatter ($1.24B, $42.5M, $572.0K, $850)."""
    try:
        v = float(val)
    except Exception:
        return "$0"
    av = abs(v)
    sign = "-" if v < 0 else ""
    if av >= 1e9:
        return f"{sign}${av / 1e9:.2f}B"
    if av >= 1e6:
        return f"{sign}${av / 1e6:.2f}M"
    if av >= 1e3:
        return f"{sign}${av / 1e3:.1f}K"
    return f"{sign}${av:.0f}"


def normalize_base_symbol(raw: str) -> str:
    s = (raw or "").strip().upper().replace("$", "")
    for suffix in ("-USDT-SWAP", "_USDT", "-USDT", "/USDT", "USDT", ".P"):
        if s.endswith(suffix) and len(s) > len(suffix):
            s = s[: -len(suffix)]
            break
    return re.sub(r"[^A-Z0-9]", "", s)


def parse_liq_args(raw_args: str) -> tuple[str, str, str | None]:
    """Parse `(symbol, range_key, target_exchange)` from command/tool args.

    `target_exchange=None` means default multi-exchange aggregation across all 5 venues.
    """
    raw = (raw_args or "").strip()
    if raw.startswith("{") and raw.endswith("}"):
        try:
            d = json.loads(raw)
            if "query" in d:
                raw = str(d["query"]).strip()
            else:
                parts = [str(d.get(k, "")) for k in ("symbol", "range", "interval", "exchange") if d.get(k)]
                raw = " ".join(parts).strip()
        except Exception:
            pass

    tokens = [t.strip() for t in re.split(r"[\s\u3000,，、;/／]+", raw) if t.strip()]
    symbol = None
    range_key = "3d"
    target_exchange = None

    for t in tokens:
        tu = t.upper()
        if tu in RANGE_ALIASES:
            range_key = RANGE_ALIASES[tu]
        elif tu in EXCHANGE_ALIASES:
            ex = EXCHANGE_ALIASES[tu]
            target_exchange = None if ex == "all" else ex
        elif symbol is None:
            symbol = normalize_base_symbol(t)

    if not symbol:
        symbol = "BTC"
    return symbol, range_key, target_exchange


# ---------------------------------------------------------------------------
# Tier 1: Official CoinGlass Open API v4 (optional, requires CG-API-KEY)
# ---------------------------------------------------------------------------

def _get_coinglass_api_key(plugin_config: dict | None = None) -> str:
    if isinstance(plugin_config, dict) and plugin_config.get("coinglass_api_key"):
        return str(plugin_config["coinglass_api_key"]).strip()
    cfg_key = (
        backend_config.get("plugins", {})
        .get("liq_heatmap", {})
        .get("coinglass_api_key", "")
    )
    if cfg_key:
        return str(cfg_key).strip()
    return (os.environ.get("COINGLASS_API_KEY") or os.environ.get("CG_API_KEY") or "").strip()


def fetch_coinglass_v4_heatmap(
    symbol: str,
    range_key: str,
    api_key: str,
    target_exchange: str | None = None,
) -> dict[str, Any] | None:
    """Fetch official CoinGlass Open API v4 liquidation heatmap if a valid CG-API-KEY is configured."""
    if not api_key:
        return None
    _, _, _, cg_range, _ = RANGE_SPECS.get(range_key, RANGE_SPECS["3d"])
    headers = {"accept": "application/json", "CG-API-KEY": api_key}
    try:
        if target_exchange:
            ex_name = {
                "binance": "Binance", "okx": "OKX", "bitget": "Bitget",
                "gate": "Gate", "hyperliquid": "Hyperliquid",
            }.get(target_exchange, "Binance")
            url = "https://open-api-v4.coinglass.com/api/futures/liquidation/heatmap/model2"
            params = {"exchange": ex_name, "symbol": f"{symbol}USDT", "range": cg_range}
        else:
            url = "https://open-api-v4.coinglass.com/api/futures/liquidation/aggregated-heatmap/model1"
            params = {"symbol": symbol, "range": cg_range}

        r = requests.get(url, params=params, headers=headers, timeout=12)
        if r.status_code != 200:
            logger.warning("[LiqHeatmap] CoinGlass v4 HTTP %s: %s", r.status_code, r.text[:160])
            return None
        body = r.json()
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, dict):
            return None

        y_vals = data.get("y_axis") or data.get("y")
        candles_raw = data.get("price_candlesticks") or data.get("prices")
        liq_raw = data.get("liquidation_leverage_data") or data.get("liq")
        if not (y_vals and candles_raw and liq_raw):
            return None

        y_arr = np.array([float(v) for v in y_vals], dtype=float)
        times, opens, highs, lows, closes, vols = [], [], [], [], [], []
        for row in candles_raw:
            ts = int(float(row[0]))
            if ts > 1e12:
                ts //= 1000
            times.append(ts)
            opens.append(float(row[1]))
            highs.append(float(row[2]))
            lows.append(float(row[3]))
            closes.append(float(row[4]))
            vols.append(float(row[5]) if len(row) > 5 else 0.0)

        grid = np.zeros((len(y_arr), len(times)), dtype=float)
        for item in liq_raw:
            t_idx, y_idx, val = int(item[0]), int(item[1]), float(item[2])
            if 0 <= y_idx < len(y_arr) and 0 <= t_idx < len(times):
                grid[y_idx, t_idx] = val

        return {
            "source_mode": "coinglass_v4",
            "exchange_label": "CoinGlass V4 全网聚合" if not target_exchange else f"CoinGlass V4 ({target_exchange.upper()})",
            "exchanges_used": ["CG"],
            "symbol": symbol,
            "range_key": range_key,
            "times": np.array(times, dtype=np.int64),
            "opens": np.array(opens, dtype=float),
            "highs": np.array(highs, dtype=float),
            "lows": np.array(lows, dtype=float),
            "closes": np.array(closes, dtype=float),
            "quote_vols": np.array(vols, dtype=float),
            "y_values": y_arr,
            "grid": grid,
            "oi_usd": 0.0,
            "funding_rate": None,
            "ls_ratio": None,
            "top_ls_ratio": None,
            "max_leverage": 100,
            "orderbook": {"bids": [], "asks": []},
        }
    except Exception as e:
        logger.warning("[LiqHeatmap] CoinGlass v4 fetch failed, falling back to public engine: %s", e)
        return None


# ---------------------------------------------------------------------------
# Tier 2: 5-Exchange Public Derivatives + Live Orderbook Fetchers
# ---------------------------------------------------------------------------

def _make_session(direct: bool = False) -> requests.Session:
    s = requests.Session()
    if direct:
        s.trust_env = False
    s.headers.update(DEFAULT_HEADERS)
    return s


def _align_series(times: np.ndarray, ts_map: dict[int, float], default: float = 0.0) -> np.ndarray:
    """Nearest-left alignment of sparse metric timestamps onto candle timestamps."""
    out = np.full(len(times), default, dtype=float)
    if not ts_map:
        return out
    sorted_keys = sorted(ts_map.keys())
    idx = 0
    last_val = ts_map[sorted_keys[0]]
    for i, t in enumerate(times):
        while idx < len(sorted_keys) and sorted_keys[idx] <= t:
            last_val = ts_map[sorted_keys[idx]]
            idx += 1
        out[i] = last_val
    return out


def _align_additive_series(
    primary_times: np.ndarray,
    sec_times: np.ndarray,
    sec_vals: np.ndarray,
    tol_sec: int,
) -> np.ndarray:
    """Map secondary exchange candle values onto primary candle timeline within `tol_sec`."""
    out = np.zeros(len(primary_times), dtype=float)
    if len(sec_times) == 0 or len(primary_times) == 0:
        return out
    idxs = np.searchsorted(primary_times, sec_times)
    for k, pos in enumerate(idxs):
        best_i = -1
        best_dt = tol_sec + 1
        for cand in (pos - 1, pos):
            if 0 <= cand < len(primary_times):
                dt = abs(int(primary_times[cand]) - int(sec_times[k]))
                if dt < best_dt:
                    best_dt = dt
                    best_i = cand
        if best_i >= 0 and best_dt <= tol_sec:
            out[best_i] += float(sec_vals[k])
    return out


def _fetch_binance_bundle(symbol: str, range_key: str) -> dict[str, Any]:
    interval, limit, _, _, _ = RANGE_SPECS[range_key]
    pair = f"{symbol}USDT"
    s = _make_session(direct=True)

    r = s.get(
        "https://fapi.binance.com/fapi/v1/klines",
        params={"symbol": pair, "interval": interval, "limit": limit},
        timeout=7,
    )
    if r.status_code != 200 or not isinstance(r.json(), list) or len(r.json()) < 15:
        raise ValueError(f"Binance 无可用合约数据: {pair}")
    krows = r.json()

    times = np.array([int(row[0]) // 1000 for row in krows], dtype=np.int64)
    opens = np.array([float(row[1]) for row in krows], dtype=float)
    highs = np.array([float(row[2]) for row in krows], dtype=float)
    lows = np.array([float(row[3]) for row in krows], dtype=float)
    closes = np.array([float(row[4]) for row in krows], dtype=float)
    quote_vols = np.array([float(row[7]) for row in krows], dtype=float)
    taker_buy_quote = np.array([float(row[10]) for row in krows], dtype=float)

    stat_period = interval if interval in ("5m", "15m", "30m", "1h", "2h", "4h", "1d") else "1h"

    def _safe_get(url: str, params: dict) -> Any:
        try:
            rr = s.get(url, params=params, timeout=5)
            return rr.json() if rr.status_code == 200 else None
        except Exception:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        f_oi = pool.submit(_safe_get, "https://fapi.binance.com/futures/data/openInterestHist",
                           {"symbol": pair, "period": stat_period, "limit": min(limit, 200)})
        f_ls = pool.submit(_safe_get, "https://fapi.binance.com/futures/data/globalLongShortAccountRatio",
                           {"symbol": pair, "period": stat_period, "limit": min(limit, 200)})
        f_top = pool.submit(_safe_get, "https://fapi.binance.com/futures/data/topLongShortPositionRatio",
                            {"symbol": pair, "period": stat_period, "limit": min(limit, 200)})
        f_prem = pool.submit(_safe_get, "https://fapi.binance.com/fapi/v1/premiumIndex", {"symbol": pair})
        f_depth = pool.submit(_safe_get, "https://fapi.binance.com/fapi/v1/depth", {"symbol": pair, "limit": 500})

        oi_rows = f_oi.result() or []
        ls_rows = f_ls.result() or []
        top_rows = f_top.result() or []
        prem = f_prem.result() or {}
        depth = f_depth.result() or {}

    oi_map = {int(x["timestamp"]) // 1000: float(x.get("sumOpenInterestValue") or 0) for x in oi_rows if isinstance(x, dict) and "timestamp" in x}
    top_map = {int(x["timestamp"]) // 1000: float(x.get("longAccount") or 0.5) for x in top_rows if isinstance(x, dict) and "timestamp" in x}
    ls_map = {int(x["timestamp"]) // 1000: float(x.get("longAccount") or 0.5) for x in ls_rows if isinstance(x, dict) and "timestamp" in x}

    oi_series = _align_series(times, oi_map)
    long_bias_series = _align_series(times, top_map or ls_map, default=0.5)

    oi_usd = float(oi_series[-1]) if np.any(oi_series > 0) else float(np.mean(quote_vols[-12:]) * 6.0)
    funding_rate = float(prem["lastFundingRate"]) if isinstance(prem, dict) and prem.get("lastFundingRate") is not None else None
    ls_ratio = float(ls_rows[-1]["longShortRatio"]) if ls_rows and isinstance(ls_rows[-1], dict) and ls_rows[-1].get("longShortRatio") else None
    top_ls_ratio = float(top_rows[-1]["longShortRatio"]) if top_rows and isinstance(top_rows[-1], dict) and top_rows[-1].get("longShortRatio") else None

    bids, asks = [], []
    if isinstance(depth, dict):
        for px_s, qty_s in depth.get("bids") or []:
            px, qty = float(px_s), float(qty_s)
            if px > 0 and qty > 0:
                bids.append((px, px * qty))
        for px_s, qty_s in depth.get("asks") or []:
            px, qty = float(px_s), float(qty_s)
            if px > 0 and qty > 0:
                asks.append((px, px * qty))

    return {
        "exchange": "binance",
        "short_code": "BN",
        "exchange_label": "Binance 永续",
        "pair": pair,
        "times": times,
        "opens": opens,
        "highs": highs,
        "lows": lows,
        "closes": closes,
        "quote_vols": quote_vols,
        "taker_buy_quote": taker_buy_quote,
        "oi_series": oi_series,
        "long_bias_series": long_bias_series,
        "oi_usd": oi_usd,
        "funding_rate": funding_rate,
        "ls_ratio": ls_ratio,
        "top_ls_ratio": top_ls_ratio,
        "max_leverage": BINANCE_MAX_LEVERAGE.get(symbol, 25),
        "mmr": 0.005 if symbol in ("BTC", "ETH") else 0.01,
        "orderbook": {"bids": bids, "asks": asks},
    }


def _fetch_okx_bundle(symbol: str, range_key: str) -> dict[str, Any]:
    interval, limit, _, _, _ = RANGE_SPECS[range_key]
    bar_map = {"5m": "5m", "15m": "15m", "30m": "30m", "1h": "1H", "2h": "2H", "4h": "4H", "1d": "1D"}
    bar = bar_map.get(interval, "30m")
    inst_id = f"{symbol}-USDT-SWAP"
    s = _make_session(direct=False)

    r = s.get(
        "https://www.okx.com/api/v5/market/candles",
        params={"instId": inst_id, "bar": bar, "limit": str(min(limit, 100))},
        timeout=7,
    )
    rows = (r.json().get("data") or []) if r.status_code == 200 and isinstance(r.json(), dict) else []
    if len(rows) < 15:
        raise ValueError(f"OKX 无可用永续合约数据: {inst_id}")
    rows = list(reversed(rows))

    times = np.array([int(row[0]) // 1000 for row in rows], dtype=np.int64)
    opens = np.array([float(row[1]) for row in rows], dtype=float)
    highs = np.array([float(row[2]) for row in rows], dtype=float)
    lows = np.array([float(row[3]) for row in rows], dtype=float)
    closes = np.array([float(row[4]) for row in rows], dtype=float)
    quote_vols = np.array([float(row[7]) if len(row) > 7 else float(row[5]) * float(row[4]) for row in rows], dtype=float)
    bar_span = np.maximum(highs - lows, 1e-12)
    taker_buy_quote = quote_vols * np.clip((closes - lows) / bar_span, 0.25, 0.75)

    def _safe_get(url: str, params: dict) -> Any:
        try:
            rr = s.get(url, params=params, timeout=5)
            return rr.json() if rr.status_code == 200 else None
        except Exception:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        f_fr = pool.submit(_safe_get, "https://www.okx.com/api/v5/public/funding-rate", {"instId": inst_id})
        f_oi = pool.submit(_safe_get, "https://www.okx.com/api/v5/public/open-interest", {"instType": "SWAP", "instId": inst_id})
        f_inst = pool.submit(_safe_get, "https://www.okx.com/api/v5/public/instruments", {"instType": "SWAP", "instId": inst_id})
        f_book = pool.submit(_safe_get, "https://www.okx.com/api/v5/market/books", {"instId": inst_id, "sz": "200"})
        fr_res = f_fr.result() or {}
        oi_res = f_oi.result() or {}
        inst_res = f_inst.result() or {}
        book_res = f_book.result() or {}

    funding_rate = None
    if isinstance(fr_res, dict) and fr_res.get("data"):
        funding_rate = float(fr_res["data"][0].get("fundingRate") or 0)

    oi_usd = float(np.mean(quote_vols[-12:]) * 6.0)
    if isinstance(oi_res, dict) and oi_res.get("data"):
        oi_ccy = float(oi_res["data"][0].get("oiCcy") or 0)
        if oi_ccy > 0:
            oi_usd = oi_ccy * float(closes[-1])

    ct_val = 1.0
    max_lev = 75 if symbol in ("BTC", "ETH", "SOL") else 25
    if isinstance(inst_res, dict) and inst_res.get("data"):
        d0 = inst_res["data"][0]
        ct_val = float(d0.get("ctVal") or 1.0)
        if d0.get("lever"):
            max_lev = max(5, min(int(float(d0["lever"])), 125))

    bids, asks = [], []
    if isinstance(book_res, dict) and book_res.get("data"):
        b0 = book_res["data"][0]
        for row in b0.get("bids") or []:
            px, sz = float(row[0]), float(row[1])
            if px > 0 and sz > 0:
                bids.append((px, px * sz * ct_val))
        for row in b0.get("asks") or []:
            px, sz = float(row[0]), float(row[1])
            if px > 0 and sz > 0:
                asks.append((px, px * sz * ct_val))

    return {
        "exchange": "okx",
        "short_code": "OKX",
        "exchange_label": "OKX 永续",
        "pair": inst_id,
        "times": times,
        "opens": opens,
        "highs": highs,
        "lows": lows,
        "closes": closes,
        "quote_vols": quote_vols,
        "taker_buy_quote": taker_buy_quote,
        "oi_series": np.full(len(times), oi_usd, dtype=float),
        "long_bias_series": np.full(len(times), 0.5, dtype=float),
        "oi_usd": oi_usd,
        "funding_rate": funding_rate,
        "ls_ratio": None,
        "top_ls_ratio": None,
        "max_leverage": max_lev,
        "mmr": 0.005 if symbol in ("BTC", "ETH") else 0.01,
        "orderbook": {"bids": bids, "asks": asks},
    }


def _fetch_bitget_bundle(symbol: str, range_key: str) -> dict[str, Any]:
    interval, limit, _, _, _ = RANGE_SPECS[range_key]
    gran_map = {"5m": "5m", "15m": "15m", "30m": "30m", "1h": "1H", "2h": "2H", "4h": "4H", "1d": "1D"}
    gran = gran_map.get(interval, "30m")
    pair = f"{symbol}USDT"
    s = _make_session(direct=False)

    r = s.get(
        "https://api.bitget.com/api/v2/mix/market/candles",
        params={"productType": "USDT-FUTURES", "symbol": pair, "granularity": gran, "limit": str(min(limit, 200))},
        timeout=7,
    )
    rows = (r.json().get("data") or []) if r.status_code == 200 and isinstance(r.json(), dict) else []
    if len(rows) < 15:
        raise ValueError(f"Bitget 无可用永续数据: {pair}")
    rows.sort(key=lambda x: int(x[0]))

    times = np.array([int(row[0]) // 1000 for row in rows], dtype=np.int64)
    opens = np.array([float(row[1]) for row in rows], dtype=float)
    highs = np.array([float(row[2]) for row in rows], dtype=float)
    lows = np.array([float(row[3]) for row in rows], dtype=float)
    closes = np.array([float(row[4]) for row in rows], dtype=float)
    quote_vols = np.array([float(row[6]) if len(row) > 6 else float(row[5]) * float(row[4]) for row in rows], dtype=float)
    bar_span = np.maximum(highs - lows, 1e-12)
    taker_buy_quote = quote_vols * np.clip((closes - lows) / bar_span, 0.25, 0.75)

    def _safe_get(url: str, params: dict) -> Any:
        try:
            rr = s.get(url, params=params, timeout=5)
            return rr.json() if rr.status_code == 200 else None
        except Exception:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        f_tk = pool.submit(_safe_get, "https://api.bitget.com/api/v2/mix/market/ticker",
                           {"productType": "USDT-FUTURES", "symbol": pair})
        f_oi = pool.submit(_safe_get, "https://api.bitget.com/api/v2/mix/market/open-interest",
                           {"productType": "USDT-FUTURES", "symbol": pair})
        f_bk = pool.submit(_safe_get, "https://api.bitget.com/api/v2/mix/market/merge-depth",
                           {"productType": "USDT-FUTURES", "symbol": pair, "limit": "100"})
        tk_res = f_tk.result() or {}
        oi_res = f_oi.result() or {}
        bk_res = f_bk.result() or {}

    funding_rate = None
    if isinstance(tk_res, dict) and tk_res.get("data"):
        t0 = tk_res["data"][0]
        if t0.get("fundingRate") is not None:
            funding_rate = float(t0["fundingRate"])

    oi_usd = float(np.mean(quote_vols[-12:]) * 5.0)
    if isinstance(oi_res, dict) and isinstance(oi_res.get("data"), dict):
        olist = oi_res["data"].get("openInterestList") or []
        if olist and olist[0].get("size"):
            oi_usd = float(olist[0]["size"]) * float(closes[-1])

    bids, asks = [], []
    if isinstance(bk_res, dict) and isinstance(bk_res.get("data"), dict):
        bd = bk_res["data"]
        for row in bd.get("bids") or []:
            px, sz = float(row[0]), float(row[1])
            if px > 0 and sz > 0:
                bids.append((px, px * sz))
        for row in bd.get("asks") or []:
            px, sz = float(row[0]), float(row[1])
            if px > 0 and sz > 0:
                asks.append((px, px * sz))

    return {
        "exchange": "bitget",
        "short_code": "BG",
        "exchange_label": "Bitget 永续",
        "pair": pair,
        "times": times,
        "opens": opens,
        "highs": highs,
        "lows": lows,
        "closes": closes,
        "quote_vols": quote_vols,
        "taker_buy_quote": taker_buy_quote,
        "oi_series": np.full(len(times), oi_usd, dtype=float),
        "long_bias_series": np.full(len(times), 0.5, dtype=float),
        "oi_usd": oi_usd,
        "funding_rate": funding_rate,
        "ls_ratio": None,
        "top_ls_ratio": None,
        "max_leverage": 100 if symbol in ("BTC", "ETH") else 25,
        "mmr": 0.005 if symbol in ("BTC", "ETH") else 0.01,
        "orderbook": {"bids": bids, "asks": asks},
    }


def _fetch_gate_bundle(symbol: str, range_key: str) -> dict[str, Any]:
    interval, limit, _, _, _ = RANGE_SPECS[range_key]
    gate_iv = interval
    gate_limit = limit
    if interval == "2h":
        gate_iv = "1h"
        gate_limit = min(limit * 2, 336)

    contract = f"{symbol}_USDT"
    s = _make_session(direct=False)

    r = s.get(
        "https://api.gateio.ws/api/v4/futures/usdt/candlesticks",
        params={"contract": contract, "interval": gate_iv, "limit": gate_limit},
        timeout=7,
    )
    if r.status_code != 200 or not isinstance(r.json(), list) or len(r.json()) < 15:
        raise ValueError(f"Gate.io 无可用合约数据: {contract}")
    krows = [row for row in r.json() if isinstance(row, dict) and all(k in row for k in ("t", "o", "h", "l", "c"))]
    krows.sort(key=lambda x: int(float(x["t"])))

    times = np.array([int(float(row["t"])) for row in krows], dtype=np.int64)
    opens = np.array([float(row["o"]) for row in krows], dtype=float)
    highs = np.array([float(row["h"]) for row in krows], dtype=float)
    lows = np.array([float(row["l"]) for row in krows], dtype=float)
    closes = np.array([float(row["c"]) for row in krows], dtype=float)
    quote_vols = np.array([float(row.get("sum") or (float(row.get("v") or 0) * float(row["c"]))) for row in krows], dtype=float)
    bar_span = np.maximum(highs - lows, 1e-12)
    taker_buy_quote = quote_vols * np.clip((closes - lows) / bar_span, 0.25, 0.75)

    stat_iv = gate_iv if gate_iv in ("5m", "15m", "30m", "1h", "4h", "1d") else "1h"

    def _safe_get(url: str, params: dict | None = None) -> Any:
        try:
            rr = s.get(url, params=params, timeout=5)
            return rr.json() if rr.status_code == 200 else None
        except Exception:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        f_contract = pool.submit(_safe_get, f"https://api.gateio.ws/api/v4/futures/usdt/contracts/{contract}")
        f_stats = pool.submit(
            _safe_get,
            "https://api.gateio.ws/api/v4/futures/usdt/contract_stats",
            {"contract": contract, "interval": stat_iv, "limit": min(gate_limit, 200)},
        )
        f_book = pool.submit(
            _safe_get,
            "https://api.gateio.ws/api/v4/futures/usdt/order_book",
            {"contract": contract, "limit": 100},
        )
        cinfo = f_contract.result() or {}
        stats_rows = f_stats.result() or []
        book_res = f_book.result() or {}

    oi_map: dict[int, float] = {}
    ls_map: dict[int, float] = {}
    gate_liq_long_24h = 0.0
    gate_liq_short_24h = 0.0
    now_s = time.time()
    for row in stats_rows:
        if not isinstance(row, dict) or "time" not in row:
            continue
        ts = int(row["time"])
        oi_val = float(row.get("open_interest_usd") or 0)
        if oi_val > 0:
            oi_map[ts] = oi_val
        lsr = float(row.get("top_lsr_size") or row.get("lsr_account") or 0)
        if lsr > 0:
            ls_map[ts] = lsr / (1.0 + lsr)
        if now_s - ts <= 86400:
            gate_liq_long_24h += float(row.get("long_liq_usd") or 0)
            gate_liq_short_24h += float(row.get("short_liq_usd") or 0)

    oi_series = _align_series(times, oi_map)
    long_bias_series = _align_series(times, ls_map, default=0.5)

    oi_usd = float(oi_series[-1]) if np.any(oi_series > 0) else float(np.mean(quote_vols[-12:]) * 6.0)
    max_lev = int(float(cinfo.get("leverage_max") or 25)) if isinstance(cinfo, dict) else 25
    mmr = float(cinfo.get("maintenance_rate") or 0.01) if isinstance(cinfo, dict) else 0.01
    quanto_mult = float(cinfo.get("quanto_multiplier") or 1.0) if isinstance(cinfo, dict) else 1.0
    funding_rate = float(cinfo["funding_rate"]) if isinstance(cinfo, dict) and cinfo.get("funding_rate") is not None else None
    last_stat = stats_rows[-1] if stats_rows and isinstance(stats_rows[-1], dict) else {}
    ls_ratio = float(last_stat["lsr_account"]) if last_stat.get("lsr_account") else None
    top_ls_ratio = float(last_stat["top_lsr_size"]) if last_stat.get("top_lsr_size") else None

    bids, asks = [], []
    if isinstance(book_res, dict):
        for item in book_res.get("bids") or []:
            px, sz = float(item.get("p") or 0), float(item.get("s") or 0)
            if px > 0 and sz > 0:
                bids.append((px, px * sz * quanto_mult))
        for item in book_res.get("asks") or []:
            px, sz = float(item.get("p") or 0), float(item.get("s") or 0)
            if px > 0 and sz > 0:
                asks.append((px, px * sz * quanto_mult))

    return {
        "exchange": "gate",
        "short_code": "GT",
        "exchange_label": "Gate.io 永续",
        "pair": contract,
        "times": times,
        "opens": opens,
        "highs": highs,
        "lows": lows,
        "closes": closes,
        "quote_vols": quote_vols,
        "taker_buy_quote": taker_buy_quote,
        "oi_series": oi_series,
        "long_bias_series": long_bias_series,
        "oi_usd": oi_usd,
        "funding_rate": funding_rate,
        "ls_ratio": ls_ratio,
        "top_ls_ratio": top_ls_ratio,
        "max_leverage": max(5, min(max_lev, 125)),
        "mmr": max(0.004, min(mmr, 0.05)),
        "exchange_liq_24h": {"long": gate_liq_long_24h, "short": gate_liq_short_24h},
        "orderbook": {"bids": bids, "asks": asks},
    }


def _fetch_hyperliquid_bundle(symbol: str, range_key: str) -> dict[str, Any]:
    interval, limit, _, _, bar_sec = RANGE_SPECS[range_key]
    s = _make_session(direct=False)
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - limit * bar_sec * 1000

    def _safe_post(payload: dict) -> Any:
        try:
            rr = s.post("https://api.hyperliquid.xyz/info", json=payload, timeout=6)
            return rr.json() if rr.status_code == 200 else None
        except Exception:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        f_k = pool.submit(_safe_post, {
            "type": "candleSnapshot",
            "req": {"coin": symbol, "interval": interval, "startTime": start_ms, "endTime": now_ms},
        })
        f_meta = pool.submit(_safe_post, {"type": "metaAndAssetCtxs"})
        f_book = pool.submit(_safe_post, {"type": "l2Book", "coin": symbol})
        krows = f_k.result()
        meta = f_meta.result()
        book = f_book.result()

    if not isinstance(krows, list) or len(krows) < 15:
        raise ValueError(f"Hyperliquid 无可用永续数据: {symbol}")

    krows.sort(key=lambda x: int(x["t"]))
    times = np.array([int(row["t"]) // 1000 for row in krows], dtype=np.int64)
    opens = np.array([float(row["o"]) for row in krows], dtype=float)
    highs = np.array([float(row["h"]) for row in krows], dtype=float)
    lows = np.array([float(row["l"]) for row in krows], dtype=float)
    closes = np.array([float(row["c"]) for row in krows], dtype=float)
    quote_vols = np.array([float(row["v"]) * float(row["c"]) for row in krows], dtype=float)
    bar_span = np.maximum(highs - lows, 1e-12)
    taker_buy_quote = quote_vols * np.clip((closes - lows) / bar_span, 0.25, 0.75)

    oi_usd = float(np.mean(quote_vols[-12:]) * 5.0)
    funding_rate = None
    max_lev = 25
    if isinstance(meta, list) and len(meta) >= 2:
        universe = (meta[0] or {}).get("universe") or []
        ctxs = meta[1] or []
        for idx, asset in enumerate(universe):
            if str(asset.get("name", "")).upper() == symbol:
                max_lev = max(5, int(asset.get("maxLeverage") or 25))
                if idx < len(ctxs) and isinstance(ctxs[idx], dict):
                    ctx = ctxs[idx]
                    mpx = float(ctx.get("markPx") or closes[-1])
                    oi_coin = float(ctx.get("openInterest") or 0)
                    if oi_coin > 0 and mpx > 0:
                        oi_usd = oi_coin * mpx
                    if ctx.get("funding") is not None:
                        funding_rate = float(ctx["funding"])
                break

    bids, asks = [], []
    if isinstance(book, dict) and isinstance(book.get("levels"), list) and len(book["levels"]) >= 2:
        for lv in book["levels"][0] or []:
            px, sz = float(lv.get("px") or 0), float(lv.get("sz") or 0)
            if px > 0 and sz > 0:
                bids.append((px, px * sz))
        for lv in book["levels"][1] or []:
            px, sz = float(lv.get("px") or 0), float(lv.get("sz") or 0)
            if px > 0 and sz > 0:
                asks.append((px, px * sz))

    return {
        "exchange": "hyperliquid",
        "short_code": "HL",
        "exchange_label": "Hyperliquid 链上永续",
        "pair": f"{symbol}-USD",
        "times": times,
        "opens": opens,
        "highs": highs,
        "lows": lows,
        "closes": closes,
        "quote_vols": quote_vols,
        "taker_buy_quote": taker_buy_quote,
        "oi_series": np.full(len(times), oi_usd, dtype=float),
        "long_bias_series": np.full(len(times), 0.5, dtype=float),
        "oi_usd": oi_usd,
        "funding_rate": funding_rate,
        "ls_ratio": None,
        "top_ls_ratio": None,
        "max_leverage": max_lev,
        "mmr": 0.005 if symbol in ("BTC", "ETH") else 0.01,
        "orderbook": {"bids": bids, "asks": asks},
    }


EXCHANGE_FETCHERS = {
    "binance": _fetch_binance_bundle,
    "okx": _fetch_okx_bundle,
    "bitget": _fetch_bitget_bundle,
    "gate": _fetch_gate_bundle,
    "hyperliquid": _fetch_hyperliquid_bundle,
}


def aggregate_exchange_bundles(bundles: list[dict[str, Any]], range_key: str) -> dict[str, Any]:
    """Fuse multiple live exchange bundles into one cross-exchange aggregated market snapshot.

    - Selects the highest-liquidity venue (by OI, preferring Binance on close ties) as primary price timeline.
    - Sums per-bar quote volume, taker flow, Open Interest, and live Orderbook depth walls across ALL venues.
    - Computes OI-weighted Funding Rate and Long/Short Ratios.
    """
    if len(bundles) == 1:
        b = dict(bundles[0])
        b["exchanges_used"] = [b.get("short_code", b["exchange"].upper())]
        b["per_exchange_oi"] = {b["exchanges_used"][0]: float(b.get("oi_usd") or 0)}
        return b

    _, _, _, _, bar_sec = RANGE_SPECS.get(range_key, RANGE_SPECS["3d"])
    tol_sec = max(bar_sec // 2, 180)

    # Pick primary price timeline anchor (highest OI, slight tie-break preference to Binance for cleanest ticks)
    def _rank(b: dict) -> tuple[float, int]:
        pref = 1 if b["exchange"] == "binance" else 0
        return (float(b.get("oi_usd") or 0) * (1.10 if pref else 1.0), len(b["times"]))

    ranked = sorted(bundles, key=_rank, reverse=True)
    primary = ranked[0]

    p_times = primary["times"]
    agg_quote_vols = primary["quote_vols"].copy()
    agg_taker_buy = primary["taker_buy_quote"].copy()
    agg_oi_series = primary["oi_series"].copy()

    # OI-weighted long_bias_series
    p_w = max(float(primary.get("oi_usd") or 1.0), 1.0)
    bias_num = primary["long_bias_series"].copy() * p_w
    bias_den = np.full(len(p_times), p_w, dtype=float)

    merged_bids = list((primary.get("orderbook") or {}).get("bids") or [])
    merged_asks = list((primary.get("orderbook") or {}).get("asks") or [])
    per_ex_oi: dict[str, float] = {}
    used_codes: list[str] = []

    # Preserve canonical order (BN, OKX, BG, GT, HL) for neat badge display
    order_idx = {ex: i for i, ex in enumerate(ALL_EXCHANGES)}
    for b in sorted(bundles, key=lambda x: order_idx.get(x["exchange"], 99)):
        code = b.get("short_code", b["exchange"].upper())
        used_codes.append(code)
        per_ex_oi[code] = float(b.get("oi_usd") or 0)

    total_oi = float(primary.get("oi_usd") or 0)
    fr_num, fr_den = 0.0, 0.0
    ls_num, ls_den = 0.0, 0.0
    top_ls_num, top_ls_den = 0.0, 0.0
    max_lev = int(primary.get("max_leverage") or 25)
    gate_liq_24h = primary.get("exchange_liq_24h")

    for b in ranked:
        w = max(float(b.get("oi_usd") or 1.0), 1.0)
        if b.get("funding_rate") is not None:
            fr_num += float(b["funding_rate"]) * w
            fr_den += w
        if b.get("ls_ratio"):
            ls_num += float(b["ls_ratio"]) * w
            ls_den += w
        if b.get("top_ls_ratio"):
            top_ls_num += float(b["top_ls_ratio"]) * w
            top_ls_den += w
        max_lev = max(max_lev, int(b.get("max_leverage") or 25))
        if not gate_liq_24h and b.get("exchange_liq_24h"):
            gate_liq_24h = b["exchange_liq_24h"]

        if b is primary:
            continue

        total_oi += float(b.get("oi_usd") or 0)
        agg_quote_vols += _align_additive_series(p_times, b["times"], b["quote_vols"], tol_sec)
        agg_taker_buy += _align_additive_series(p_times, b["times"], b["taker_buy_quote"], tol_sec)

        # Align secondary OI series (forward-fill) and add
        sec_oi_map = {int(t): float(v) for t, v in zip(b["times"], b["oi_series"]) if v > 0}
        if sec_oi_map:
            agg_oi_series += _align_series(p_times, sec_oi_map, default=float(b.get("oi_usd") or 0))
        elif b.get("oi_usd"):
            agg_oi_series += float(b["oi_usd"])

        sec_bias_map = {int(t): float(v) for t, v in zip(b["times"], b["long_bias_series"])}
        if sec_bias_map:
            aligned_bias = _align_series(p_times, sec_bias_map, default=0.5)
            bias_num += aligned_bias * w
            bias_den += w

        ob = b.get("orderbook") or {}
        merged_bids.extend(ob.get("bids") or [])
        merged_asks.extend(ob.get("asks") or [])

    codes_str = "·".join(used_codes)
    return {
        "exchange": "aggregated",
        "short_code": "ALL",
        "exchange_label": f"全网 {len(used_codes)} 所聚合 ({codes_str})",
        "exchanges_used": used_codes,
        "per_exchange_oi": per_ex_oi,
        "pair": primary["pair"],
        "times": p_times,
        "opens": primary["opens"],
        "highs": primary["highs"],
        "lows": primary["lows"],
        "closes": primary["closes"],
        "quote_vols": agg_quote_vols,
        "taker_buy_quote": agg_taker_buy,
        "oi_series": agg_oi_series,
        "long_bias_series": bias_num / np.maximum(bias_den, 1.0),
        "oi_usd": total_oi,
        "funding_rate": (fr_num / fr_den) if fr_den > 0 else primary.get("funding_rate"),
        "ls_ratio": (ls_num / ls_den) if ls_den > 0 else primary.get("ls_ratio"),
        "top_ls_ratio": (top_ls_num / top_ls_den) if top_ls_den > 0 else primary.get("top_ls_ratio"),
        "max_leverage": max_lev,
        "mmr": primary.get("mmr", 0.008),
        "exchange_liq_24h": gate_liq_24h,
        "orderbook": {"bids": merged_bids, "asks": merged_asks},
    }


def _fetch_marginpad_telemetry(symbol: str) -> dict[str, Any]:
    """Fetch real 12-exchange 24h liquidation histogram + optional cluster profile from MarginPad (keyless),
    with automatic Gate.io 24h real liquidation fallback if MarginPad's collector is temporarily unreachable."""
    s = _make_session(direct=False)
    out: dict[str, Any] = {
        "liq_24h_long": 0.0,
        "liq_24h_short": 0.0,
        "liq_source": "",
        "clusters": [],
        "has_real_liq": False,
    }

    def _get(url: str) -> Any:
        try:
            r = s.get(url, timeout=6)
            return r.json() if r.status_code == 200 else None
        except Exception:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f_rec = pool.submit(_get, f"https://marginpad.io/api/v1/liquidations/recent?symbol={symbol}&minutes=1440")
        f_cl = pool.submit(_get, f"https://marginpad.io/api/v1/clusters?symbol={symbol}")
        rec = f_rec.result()
        cl = f_cl.result()

    if isinstance(rec, dict) and isinstance(rec.get("buckets"), list) and rec["buckets"]:
        out["liq_24h_long"] = sum(float(b.get("long") or 0) for b in rec["buckets"])
        out["liq_24h_short"] = sum(float(b.get("short") or 0) for b in rec["buckets"])
        if (out["liq_24h_long"] + out["liq_24h_short"]) > 0:
            out["has_real_liq"] = True
            out["liq_source"] = "12所全网"

    if isinstance(cl, dict) and isinstance(cl.get("clusters"), list) and cl["clusters"]:
        out["clusters"] = cl["clusters"]

    if not out["has_real_liq"]:
        try:
            gr = s.get(
                "https://api.gateio.ws/api/v4/futures/usdt/contract_stats",
                params={"contract": f"{symbol}_USDT", "interval": "1h", "limit": 24},
                timeout=5,
            )
            if gr.status_code == 200 and isinstance(gr.json(), list):
                gl = sum(float(x.get("long_liq_usd") or 0) for x in gr.json() if isinstance(x, dict))
                gs = sum(float(x.get("short_liq_usd") or 0) for x in gr.json() if isinstance(x, dict))
                if (gl + gs) > 0:
                    out["liq_24h_long"] = gl
                    out["liq_24h_short"] = gs
                    out["has_real_liq"] = True
                    out["liq_source"] = "Gate.io"
        except Exception:
            pass

    return out


# ---------------------------------------------------------------------------
# Quantitative Multi-Exchange Liquidation + Real Orderbook Wall Model
# ---------------------------------------------------------------------------

def _gaussian_smooth_1d(arr: np.ndarray, sigma: float = 1.05, axis: int = 0) -> np.ndarray:
    """Pure-NumPy 1D Gaussian filter along `axis` (no scipy dependency required)."""
    radius = max(1, int(math.ceil(3.0 * sigma)))
    x = np.arange(-radius, radius + 1, dtype=float)
    kernel = np.exp(-0.5 * (x / sigma) ** 2)
    kernel /= kernel.sum()
    if arr.ndim == 1:
        return np.convolve(arr, kernel, mode="same")
    if axis == 0:
        padded = np.pad(arr, ((radius, radius), (0, 0)), mode="edge")
        out = np.zeros_like(arr)
        for k_idx, w in enumerate(kernel):
            out += w * padded[k_idx : k_idx + arr.shape[0], :]
        return out
    return np.apply_along_axis(lambda m: np.convolve(m, kernel, mode="same"), axis, arr)


def _bin_orderbook_walls(
    orderbook: dict[str, list[tuple[float, float]]] | None,
    y_values: np.ndarray,
    curr_price: float,
) -> dict[str, Any]:
    """Bin multi-exchange live resting bids/asks onto the Y grid and extract exact VWAP Bid/Ask walls."""
    n_y = len(y_values)
    y_low, y_high = float(y_values[0]), float(y_values[-1])
    dy = (y_high - y_low) / max(n_y - 1, 1)
    ob_bids = np.zeros(n_y, dtype=float)
    ob_asks = np.zeros(n_y, dtype=float)
    ob_bids_pxw = np.zeros(n_y, dtype=float)
    ob_asks_pxw = np.zeros(n_y, dtype=float)

    if orderbook:
        for px, usd in orderbook.get("bids") or []:
            if usd > 0 and y_low <= px < curr_price:
                idx = int(math.floor((px - y_low) / dy))
                if 0 <= idx < n_y:
                    ob_bids[idx] += float(usd)
                    ob_bids_pxw[idx] += float(px) * float(usd)
        for px, usd in orderbook.get("asks") or []:
            if usd > 0 and curr_price < px <= y_high:
                idx = int(math.ceil((px - y_low) / dy))
                if 0 <= idx < n_y:
                    ob_asks[idx] += float(usd)
                    ob_asks_pxw[idx] += float(px) * float(usd)

    def _top_walls(arr: np.ndarray, pxw: np.ndarray, side: str, n_top: int = 2) -> list[dict[str, float]]:
        if not np.any(arr > 0):
            return []
        band = np.convolve(arr, np.ones(3), mode="same")
        band_pxw = np.convolve(pxw, np.ones(3), mode="same")
        valid_mask = (y_values > curr_price) if side == "ask" else (y_values < curr_price)
        work = np.where(valid_mask, band, 0.0)
        walls = []
        for _ in range(n_top):
            idx = int(np.argmax(work))
            val = float(work[idx])
            if val <= 0:
                break
            px = float(band_pxw[idx] / val) if band_pxw[idx] > 0 else float(y_values[idx])
            if side == "ask" and px <= curr_price:
                px = float(y_values[idx])
            elif side == "bid" and px >= curr_price:
                px = float(y_values[idx])
            walls.append({"price": px, "volume": val, "dist_pct": (px - curr_price) / curr_price * 100.0})
            work[max(0, idx - 5) : min(n_y, idx + 6)] = 0.0
        return walls

    return {
        "ob_bids_grid": ob_bids,
        "ob_asks_grid": ob_asks,
        "bid_walls": _top_walls(ob_bids, ob_bids_pxw, "bid", n_top=2),
        "ask_walls": _top_walls(ob_asks, ob_asks_pxw, "ask", n_top=2),
        "total_bid_depth": float(ob_bids.sum()),
        "total_ask_depth": float(ob_asks.sum()),
    }


def compute_liquidation_heatmap(
    bundle: dict[str, Any],
    marginpad: dict[str, Any] | None = None,
    n_y: int = 180,
) -> dict[str, Any]:
    """Compute a time-evolving, price-swept 2D liquidation heatmap fused with live orderbook depth."""
    times = bundle["times"]
    opens = bundle["opens"]
    highs = bundle["highs"]
    lows = bundle["lows"]
    closes = bundle["closes"]
    quote_vols = bundle["quote_vols"]
    taker_buy = bundle["taker_buy_quote"]
    oi_series = bundle["oi_series"]
    long_bias = bundle["long_bias_series"]

    n_t = len(times)
    curr_price = float(closes[-1])
    p_min = float(np.min(lows))
    p_max = float(np.max(highs))
    p_span = max(p_max - p_min, curr_price * 0.04)

    pad_up = min(max(p_span * 0.38, curr_price * 0.065), curr_price * 0.55)
    pad_dn = min(max(p_span * 0.38, curr_price * 0.065), curr_price * 0.42)
    y_low = max(p_min * 0.50, min(p_min, curr_price) - pad_dn)
    y_high = max(p_max, curr_price) + pad_up
    if y_high <= y_low:
        y_low = curr_price * 0.85
        y_high = curr_price * 1.15

    y_values = np.linspace(y_low, y_high, n_y)
    dy = (y_high - y_low) / max(n_y - 1, 1)

    max_lev = int(bundle.get("max_leverage") or 25)
    mmr = float(bundle.get("mmr") or 0.008)

    base_tiers = [(100, 0.14), (50, 0.28), (25, 0.30), (10, 0.18), (5, 0.10)]
    tiers = [(lev, w) for lev, w in base_tiers if lev <= max_lev]
    if not tiers:
        tiers = [(max(2, max_lev), 1.0)]
    w_sum = sum(w for _, w in tiers)
    tiers = [(lev, w / w_sum) for lev, w in tiers]

    decay = 0.990 if n_t >= 120 else 0.985

    has_oi = bool(np.any(oi_series > 0))
    mean_vol = float(np.mean(quote_vols)) if np.any(quote_vols > 0) else 1e6
    oi_usd = float(bundle.get("oi_usd") or mean_vol * 6.0)
    oi_vol_scale = min(0.35, max(0.05, oi_usd / max(mean_vol * n_t, 1.0)))

    long_pool = np.zeros(n_y, dtype=float)
    short_pool = np.zeros(n_y, dtype=float)
    grid = np.zeros((n_y, n_t), dtype=float)

    for t in range(n_t):
        o_t, h_t, l_t, c_t = opens[t], highs[t], lows[t], closes[t]
        vol_t = max(float(quote_vols[t]), 0.0)
        doi_pos = max(0.0, float(oi_series[t] - oi_series[t - 1])) if (has_oi and t > 0) else 0.0
        vol_surge = (vol_t / max(mean_vol, 1.0)) ** 1.25
        new_flow = 0.55 * doi_pos + 0.45 * (mean_vol * vol_surge * oi_vol_scale)
        if new_flow <= 0:
            new_flow = mean_vol * oi_vol_scale * 0.20

        taker_frac = (taker_buy[t] / vol_t) if vol_t > 0 else 0.5
        ls_frac = float(long_bias[t]) if 0.05 <= long_bias[t] <= 0.95 else 0.5
        long_share = float(np.clip(0.55 * taker_frac + 0.45 * ls_frac, 0.28, 0.72))
        short_share = 1.0 - long_share

        long_pool *= decay
        short_pool *= decay

        # Causal sweep extinction
        long_pool[y_values >= l_t] = 0.0
        short_pool[y_values <= h_t] = 0.0

        entry_px = (h_t + l_t + 2.0 * c_t) * 0.25
        l_amt_base = new_flow * long_share
        s_amt_base = new_flow * short_share
        for lev, t_w in tiers:
            liq_long = entry_px * (1.0 - 1.0 / lev + mmr)
            if y_low <= liq_long < c_t:
                idx = int(round((liq_long - y_low) / dy))
                if 0 <= idx < n_y:
                    long_pool[idx] += l_amt_base * t_w

            liq_short = entry_px * (1.0 + 1.0 / lev - mmr)
            if c_t < liq_short <= y_high:
                idx = int(round((liq_short - y_low) / dy))
                if 0 <= idx < n_y:
                    short_pool[idx] += s_amt_base * t_w

        grid[:, t] = long_pool + short_pool

    # Calibrate total active unliquidated magnitude to cross-exchange OI & MarginPad clusters
    if marginpad and marginpad.get("clusters"):
        mp_long = np.zeros(n_y, dtype=float)
        mp_short = np.zeros(n_y, dtype=float)
        for item in marginpad["clusters"]:
            px = float(item.get("price") or 0)
            notional = float(item.get("est_notional") or 0)
            side = str(item.get("side") or "")
            if notional <= 0 or not (y_low <= px <= y_high):
                continue
            idx = int(round((px - y_low) / dy))
            if 0 <= idx < n_y:
                if side == "long_liquidated" and px < curr_price:
                    mp_long[idx] += notional
                elif side == "short_liquidated" and px > curr_price:
                    mp_short[idx] += notional
        mp_total = float(mp_long.sum() + mp_short.sum())
        mod_total = float(long_pool.sum() + short_pool.sum())
        if mp_total > 0 and mod_total > 0:
            target_total = max(oi_usd * 0.18, mp_total * 0.45)
            scale_ratio = target_total / mod_total
            grid *= scale_ratio
            long_pool = long_pool * scale_ratio * 0.70 + mp_long * (target_total / mp_total) * 0.30
            short_pool = short_pool * scale_ratio * 0.70 + mp_short * (target_total / mp_total) * 0.30
            ramp = np.linspace(0.0, 0.30, min(24, n_t))
            mp_scaled = (mp_long + mp_short) * (target_total / mp_total)
            grid[:, -len(ramp):] = grid[:, -len(ramp):] * (1.0 - ramp) + np.outer(mp_scaled, ramp)
    else:
        mod_total = float(long_pool.sum() + short_pool.sum())
        target_pool = max(oi_usd * 0.18, 50_000.0)
        if mod_total > 0:
            scale = target_pool / mod_total
            grid *= scale
            long_pool *= scale
            short_pool *= scale

    # Bin real multi-exchange Orderbook Depth Walls & blend gentle confluence highlight on recent edge
    ob_info = _bin_orderbook_walls(bundle.get("orderbook"), y_values, curr_price)
    ob_combined = ob_info["ob_bids_grid"] + ob_info["ob_asks_grid"]
    if np.any(ob_combined > 0) and np.any(grid > 0):
        # Soft confluence boost right near current time where live resting orders reinforce liquidity walls
        ob_norm = ob_combined / max(float(np.max(ob_combined)), 1.0)
        edge_ref = float(np.percentile(grid[grid > 0], 92))
        ob_boost = ob_norm * edge_ref * 0.32
        tail_k = min(14, n_t)
        tail_ramp = np.linspace(0.0, 1.0, tail_k)
        grid[:, -tail_k:] += np.outer(ob_boost, tail_ramp)

    grid_smooth = _gaussian_smooth_1d(grid, sigma=1.05, axis=0)
    active_long = _gaussian_smooth_1d(long_pool, sigma=1.05, axis=0)
    active_short = _gaussian_smooth_1d(short_pool, sigma=1.05, axis=0)
    active_long[y_values >= curr_price] = 0.0
    active_short[y_values <= curr_price] = 0.0

    short_clusters = _extract_top_clusters(y_values, active_short, curr_price, side="short", top_n=4)
    long_clusters = _extract_top_clusters(y_values, active_long, curr_price, side="long", top_n=4)

    return {
        "y_values": y_values,
        "grid": grid_smooth,
        "active_long": active_long,
        "active_short": active_short,
        "short_clusters": short_clusters,
        "long_clusters": long_clusters,
        "total_long_liq_pool": float(long_pool.sum()),
        "total_short_liq_pool": float(short_pool.sum()),
        "curr_price": curr_price,
        "orderbook_info": ob_info,
    }


def _extract_top_clusters(
    y_values: np.ndarray,
    profile: np.ndarray,
    curr_price: float,
    side: str,
    top_n: int = 4,
    min_sep_bins: int = 8,
) -> list[dict[str, float]]:
    """Greedy non-maximum suppression to find well-separated magnetic liquidation price zones."""
    n = len(profile)
    band_energy = np.convolve(profile, np.ones(5), mode="same")
    valid_mask = (y_values > curr_price * 1.008) if side == "short" else (y_values < curr_price * 0.992)
    masked = np.where(valid_mask, band_energy, 0.0)

    peaks: list[dict[str, float]] = []
    work = masked.copy()
    for _ in range(top_n):
        idx = int(np.argmax(work))
        val = float(work[idx])
        if val <= 0:
            break
        px = float(y_values[idx])
        dist_pct = (px - curr_price) / curr_price * 100.0
        peaks.append({"price": px, "volume": val, "dist_pct": dist_pct})
        work[max(0, idx - min_sep_bins) : min(n, idx + min_sep_bins + 1)] = 0.0

    peaks.sort(key=lambda d: d["price"], reverse=True)
    return peaks


def _analyze_coinglass_grid(cg_data: dict[str, Any]) -> dict[str, Any]:
    """Derive active profile and top clusters from an official CoinGlass v4 heatmap payload."""
    y_values = cg_data["y_values"]
    grid = cg_data["grid"]
    curr_price = float(cg_data["closes"][-1])
    last_col = grid[:, -1] if grid.shape[1] > 0 else np.zeros(len(y_values))
    active_long = np.where(y_values < curr_price, last_col, 0.0)
    active_short = np.where(y_values > curr_price, last_col, 0.0)
    grid_smooth = _gaussian_smooth_1d(grid, sigma=1.0, axis=0)
    ob_info = _bin_orderbook_walls(cg_data.get("orderbook"), y_values, curr_price)
    return {
        "y_values": y_values,
        "grid": grid_smooth,
        "active_long": active_long,
        "active_short": active_short,
        "short_clusters": _extract_top_clusters(y_values, active_short, curr_price, side="short", top_n=4),
        "long_clusters": _extract_top_clusters(y_values, active_long, curr_price, side="long", top_n=4),
        "total_long_liq_pool": float(active_long.sum()),
        "total_short_liq_pool": float(active_short.sum()),
        "curr_price": curr_price,
        "orderbook_info": ob_info,
    }


# ---------------------------------------------------------------------------
# Pro Dark-Terminal Renderer (CoinGlass Pro / TradingView Aesthetic)
# ---------------------------------------------------------------------------

def render_pro_liquidation_heatmap(
    symbol: str,
    range_key: str,
    bundle: dict[str, Any],
    model: dict[str, Any],
    marginpad: dict[str, Any] | None,
    out_path: str,
) -> str:
    """Render a high-DPI Bloomberg/CoinGlass-Pro style dark liquidation heatmap dashboard."""
    BG_OUTER = "#090c14"
    BG_CARD = "#111624"
    BG_PLOT = "#0b0f19"
    BORDER = "#222b42"
    TEXT_PRI = "#f1f5f9"
    TEXT_SEC = "#94a3b8"
    TEXT_DIM = "#64748b"
    BULL = "#00d4a1"
    BEAR = "#ff4d6d"
    GOLD = "#ffd166"
    CYAN = "#38bdf8"

    times = bundle["times"]
    opens = bundle["opens"]
    highs = bundle["highs"]
    lows = bundle["lows"]
    closes = bundle["closes"]
    quote_vols = bundle["quote_vols"]

    y_values = model["y_values"]
    grid = model["grid"]
    active_long = model["active_long"]
    active_short = model["active_short"]
    short_clusters = model["short_clusters"]
    long_clusters = model["long_clusters"]
    curr_price = model["curr_price"]
    ob_info = model.get("orderbook_info") or {}

    first_open = float(opens[0]) if len(opens) else curr_price
    chg_pct = ((curr_price - first_open) / first_open * 100.0) if first_open > 0 else 0.0
    chg_color = BULL if chg_pct >= 0 else BEAR
    chg_sign = "+" if chg_pct >= 0 else ""

    GAMMA = 0.60
    pos_vals = grid[grid > 0]
    right_slice = grid[:, max(0, grid.shape[1] // 2):]
    right_pos = right_slice[right_slice > 0]
    if pos_vals.size > 0:
        p_all = float(np.percentile(pos_vals, 98.8))
        p_right = float(np.percentile(right_pos, 99.2)) if right_pos.size > 0 else p_all
        cap_val = max(min(p_all, p_right * 1.45), p_right * 0.9, 1.0)
        norm = np.clip(grid / cap_val, 0.0, 1.0)
        intensity = np.power(norm, GAMMA)
    else:
        cap_val = 1.0
        intensity = np.zeros_like(grid)

    dt_list = [datetime.fromtimestamp(int(t), tz=TZ_BJ).replace(tzinfo=None) for t in times]
    t_nums = mdates.date2num(dt_list)
    delta = (t_nums[1] - t_nums[0]) if len(t_nums) > 1 else (1.0 / 48.0)
    extent = [t_nums[0] - delta / 2.0, t_nums[-1] + delta / 2.0, float(y_values[0]), float(y_values[-1])]

    fig = plt.figure(figsize=(16.2, 9.2), facecolor=BG_OUTER, dpi=180)

    ax_cbar = fig.add_axes([0.028, 0.215, 0.013, 0.600])
    ax_main = fig.add_axes([0.078, 0.215, 0.578, 0.600])
    ax_vol = fig.add_axes([0.078, 0.080, 0.578, 0.118], sharex=ax_main)
    ax_prof = fig.add_axes([0.662, 0.215, 0.062, 0.600], sharey=ax_main)
    ax_side = fig.add_axes([0.788, 0.080, 0.194, 0.735])

    # ---------- 1. Main Heatmap Canvas ----------
    ax_main.set_facecolor(BG_PLOT)
    img = ax_main.imshow(
        intensity,
        extent=extent,
        origin="lower",
        aspect="auto",
        cmap=PRO_HEATMAP_CMAP,
        vmin=0.0,
        vmax=1.0,
        interpolation="bilinear",
        zorder=1,
    )
    ax_main.grid(True, color="#1d2740", linewidth=0.5, linestyle="--", alpha=0.45, zorder=2)

    candle_w = delta * 0.68
    up = closes >= opens
    ax_main.vlines(t_nums, lows, highs, color="#06080f", linewidth=1.6, alpha=0.75, zorder=3)
    ax_main.vlines(t_nums[up], lows[up], highs[up], color=BULL, linewidth=0.85, alpha=0.95, zorder=4)
    ax_main.vlines(t_nums[~up], lows[~up], highs[~up], color=BEAR, linewidth=0.85, alpha=0.95, zorder=4)

    body_min = (float(y_values[-1]) - float(y_values[0])) * 0.0018
    up_h = np.maximum(closes[up] - opens[up], body_min)
    dn_h = np.maximum(opens[~up] - closes[~up], body_min)
    ax_main.bar(
        t_nums[up], up_h, width=candle_w, bottom=opens[up],
        color=BULL, edgecolor="#071a14", linewidth=0.45, alpha=0.96, zorder=5,
    )
    ax_main.bar(
        t_nums[~up], dn_h, width=candle_w, bottom=closes[~up],
        color=BEAR, edgecolor="#22070d", linewidth=0.45, alpha=0.96, zorder=5,
    )
    ax_main.axhline(curr_price, color=GOLD, linestyle="--", linewidth=1.0, alpha=0.85, zorder=6)

    n_t_bars = len(t_nums)
    split_k = max(1, n_t_bars // 3)
    left_lo, left_hi = float(np.min(lows[:split_k])), float(np.max(highs[:split_k]))
    right_lo, right_hi = float(np.min(lows[-split_k:])), float(np.max(highs[-split_k:]))
    y_span = max(float(y_values[-1]) - float(y_values[0]), 1e-12)

    def _pick_callout_x(target_y: float) -> tuple[float, str]:
        d_left = 0.0 if (left_lo <= target_y <= left_hi) else min(abs(target_y - left_lo), abs(target_y - left_hi))
        d_right = 0.0 if (right_lo <= target_y <= right_hi) else min(abs(target_y - right_lo), abs(target_y - right_hi))
        if d_right >= d_left:
            return t_nums[-1] - delta * 1.5, "right"
        return t_nums[0] + delta * 1.5, "left"

    if short_clusters:
        top_short = max(short_clusters, key=lambda c: c["volume"])
        cx_s, ha_s = _pick_callout_x(top_short["price"])
        va_s = "top" if (float(y_values[-1]) - top_short["price"]) < y_span * 0.08 else "bottom"
        ax_main.axhline(top_short["price"], color="#ff7a59", linestyle=":", linewidth=0.85, alpha=0.65, zorder=4)
        ax_main.text(
            cx_s,
            top_short["price"],
            f" ▲ 空单强磁区 {fmt_price(top_short['price'])} ({fmt_usd(top_short['volume'])}, +{abs(top_short['dist_pct']):.1f}%) ",
            color="#ffe0d6",
            fontsize=8.3,
            fontweight="bold",
            va=va_s,
            ha=ha_s,
            zorder=8,
            bbox=dict(boxstyle="round,pad=0.26", facecolor="#2a1118", edgecolor="#ff5c77", alpha=0.88, linewidth=0.8),
        )
    if long_clusters:
        top_long = max(long_clusters, key=lambda c: c["volume"])
        cx_l, ha_l = _pick_callout_x(top_long["price"])
        va_l = "bottom" if (top_long["price"] - float(y_values[0])) < y_span * 0.08 else "top"
        ax_main.axhline(top_long["price"], color=CYAN, linestyle=":", linewidth=0.85, alpha=0.65, zorder=4)
        ax_main.text(
            cx_l,
            top_long["price"],
            f" ▼ 多单强磁区 {fmt_price(top_long['price'])} ({fmt_usd(top_long['volume'])}, -{abs(top_long['dist_pct']):.1f}%) ",
            color="#d4f6ff",
            fontsize=8.3,
            fontweight="bold",
            va=va_l,
            ha=ha_l,
            zorder=8,
            bbox=dict(boxstyle="round,pad=0.26", facecolor="#0b2230", edgecolor="#22d3ee", alpha=0.88, linewidth=0.8),
        )

    ax_main.set_xlim(extent[0], extent[1])
    ax_main.set_ylim(float(y_values[0]), float(y_values[-1]))
    ax_main.tick_params(axis="x", labelbottom=False, length=0)
    ax_main.tick_params(axis="y", left=False, labelleft=False, right=False, labelright=False)
    for sp in ax_main.spines.values():
        sp.set_color(BORDER)
        sp.set_linewidth(0.8)

    # ---------- 2. Left Sleek Colorbar ----------
    cbar = fig.colorbar(img, cax=ax_cbar, orientation="vertical")
    cbar.outline.set_edgecolor(BORDER)
    cbar.outline.set_linewidth(0.7)
    ticks = np.linspace(0.0, 1.0, 6)
    cbar.set_ticks(ticks)
    cbar.set_ticklabels([fmt_usd(cap_val * (t ** (1.0 / GAMMA))) if t > 0 else "0" for t in ticks])
    ax_cbar.yaxis.set_ticks_position("right")
    ax_cbar.tick_params(colors=TEXT_SEC, labelsize=7.6, length=2, pad=2)
    ax_cbar.set_title("清算强度", color=TEXT_SEC, fontsize=8, pad=6)

    # ---------- 3. Attached Horizontal Liquidation + Live Orderbook Profile Strip ----------
    ax_prof.set_facecolor("#0d121f")
    max_prof = max(float(np.max(active_short)), float(np.max(active_long)), 1.0)
    bar_h = (float(y_values[1]) - float(y_values[0])) * 0.92 if len(y_values) > 1 else 1.0

    ax_prof.barh(y_values, active_short / max_prof, height=bar_h, color="#ff6b6b", alpha=0.80, edgecolor="none", zorder=3)
    ax_prof.barh(y_values, active_long / max_prof, height=bar_h, color="#22d3ee", alpha=0.80, edgecolor="none", zorder=3)

    # Overlay real live orderbook resting walls as sharp golden-white ticks inside the profile strip
    ob_bids_g = ob_info.get("ob_bids_grid")
    ob_asks_g = ob_info.get("ob_asks_grid")
    if isinstance(ob_bids_g, np.ndarray) and isinstance(ob_asks_g, np.ndarray):
        ob_all = ob_bids_g + ob_asks_g
        max_ob = float(np.max(ob_all)) if ob_all.size else 0.0
        if max_ob > 0:
            ax_prof.barh(y_values, (ob_asks_g / max_ob) * 0.55, height=bar_h * 0.55, color="#fef08a", alpha=0.55, edgecolor="none", zorder=4)
            ax_prof.barh(y_values, (ob_bids_g / max_ob) * 0.55, height=bar_h * 0.55, color="#a7f3d0", alpha=0.55, edgecolor="none", zorder=4)

    ax_prof.axhline(curr_price, color=GOLD, linestyle="--", linewidth=1.0, alpha=0.9, zorder=5)
    ax_prof.set_xlim(0.0, 1.08)
    ax_prof.set_xticks([])
    ax_prof.yaxis.tick_right()
    ax_prof.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: fmt_price(v)))
    ax_prof.tick_params(axis="y", colors=TEXT_PRI, labelsize=8.3, length=3, pad=4)
    ax_prof.grid(True, axis="y", color="#1d2740", linewidth=0.5, linestyle="--", alpha=0.45)
    ax_prof.set_title("清算/盘口", color=TEXT_SEC, fontsize=8, pad=6)
    for sp in ax_prof.spines.values():
        sp.set_color(BORDER)
        sp.set_linewidth(0.8)

    ax_prof.annotate(
        f" {fmt_price(curr_price)} ",
        xy=(1.08, curr_price),
        xytext=(6, 0),
        textcoords="offset points",
        color="#090c14",
        fontsize=8.5,
        fontweight="bold",
        va="center",
        ha="left",
        annotation_clip=False,
        zorder=10,
        bbox=dict(boxstyle="round,pad=0.22", facecolor=GOLD, edgecolor="none"),
    )

    # ---------- 4. Bottom Volume Sub-Strip ----------
    ax_vol.set_facecolor(BG_PLOT)
    v_colors = [BULL if closes[i] >= opens[i] else BEAR for i in range(len(closes))]
    ax_vol.bar(t_nums, quote_vols, width=candle_w, color=v_colors, alpha=0.68, zorder=3)
    max_v = float(np.max(quote_vols)) if len(quote_vols) and np.max(quote_vols) > 0 else 1.0
    ax_vol.set_ylim(0.0, max_v * 1.24)
    ax_vol.grid(True, color="#1d2740", linewidth=0.45, linestyle="--", alpha=0.4, zorder=1)
    ax_vol.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: fmt_usd(v)))
    ax_vol.yaxis.set_major_locator(mticker.MaxNLocator(3))
    ax_vol.tick_params(axis="y", colors=TEXT_DIM, labelsize=7.5, length=2)
    ax_vol.tick_params(axis="x", colors=TEXT_SEC, labelsize=8.2, length=3)
    ax_vol.xaxis_date()
    _, _, x_fmt, _, _ = RANGE_SPECS.get(range_key, RANGE_SPECS["3d"])
    ax_vol.xaxis.set_major_locator(mdates.AutoDateLocator(minticks=6, maxticks=10))
    ax_vol.xaxis.set_major_formatter(mdates.DateFormatter(x_fmt))
    vol_lbl = " 聚合总成交额 (USDT) " if len(bundle.get("exchanges_used") or []) > 1 else " 成交额 (USDT) "
    ax_vol.text(
        0.008, 0.90, vol_lbl, transform=ax_vol.transAxes,
        color=TEXT_SEC, fontsize=7.6, va="top", ha="left", zorder=6,
        bbox=dict(boxstyle="round,pad=0.18", facecolor=BG_PLOT, edgecolor="none", alpha=0.85),
    )
    for sp in ax_vol.spines.values():
        sp.set_color(BORDER)
        sp.set_linewidth(0.8)

    # ---------- 5. Top Header & 5 KPI Glass Cards ----------
    now_bj = datetime.now(TZ_BJ)
    ex_label = bundle.get("exchange_label", "全网多所聚合")
    mode_badge = "CoinGlass V4 官方" if bundle.get("source_mode") == "coinglass_v4" else ex_label

    fig.text(
        0.028, 0.952, f"{symbol} / USDT  清算热力图",
        color=TEXT_PRI, fontsize=19, fontweight="bold", va="center", ha="left",
    )
    badge_x1 = min(0.35, 0.205 + len(symbol) * 0.0115)
    # Scale badge_x2 dynamically by badge text width so long multi-exchange badges never collide with period pill
    badge_w_est = max(0.11, len(mode_badge) * 0.0076 + 0.028)
    badge_x2 = min(0.69, badge_x1 + badge_w_est)
    fig.text(
        badge_x1, 0.952, f"  {mode_badge}  ",
        color="#93c5fd", fontsize=9.0, fontweight="bold", va="center", ha="left",
        bbox=dict(boxstyle="round,pad=0.30", facecolor="#172554", edgecolor="#3b82f6", linewidth=0.8),
    )
    fig.text(
        badge_x2, 0.952, f"  周期: {range_key.upper()}  ",
        color="#fde68a", fontsize=9.0, fontweight="bold", va="center", ha="left",
        bbox=dict(boxstyle="round,pad=0.30", facecolor="#29210b", edgecolor="#eab308", linewidth=0.8),
    )

    price_disp = f"${fmt_price(curr_price)}"
    fig.text(
        0.982, 0.956, price_disp,
        color=TEXT_PRI, fontsize=20, fontweight="bold", va="center", ha="right",
    )
    chg_x = max(0.76, 0.982 - len(price_disp) * 0.0118 - 0.022)
    fig.text(
        chg_x, 0.955, f" {chg_sign}{chg_pct:.2f}% ({range_key.upper()}) ",
        color=chg_color, fontsize=10, fontweight="bold", va="center", ha="right",
        bbox=dict(
            boxstyle="round,pad=0.25",
            facecolor="#06281e" if chg_pct >= 0 else "#2c0b14",
            edgecolor=chg_color,
            linewidth=0.8,
        ),
    )
    fig.text(
        0.982, 0.922, f"更新时间 {now_bj:%Y-%m-%d %H:%M} (UTC+8)",
        color=TEXT_DIM, fontsize=8.3, va="center", ha="right",
    )

    # 5 KPI Cards Row
    oi_lbl = f"聚合总持仓 ({len(bundle.get('exchanges_used') or [])}所 OI)" if len(bundle.get("exchanges_used") or []) > 1 else "当前持仓量 (OI)"
    oi_str = fmt_usd(bundle["oi_usd"]) if bundle.get("oi_usd") else "—"
    fr = bundle.get("funding_rate")
    fr_str = f"{fr * 100:+.4f}%" if fr is not None else "—"
    fr_color = BULL if (fr is not None and fr >= 0) else (BEAR if fr is not None else TEXT_PRI)

    ls_val = bundle.get("ls_ratio")
    top_ls = bundle.get("top_ls_ratio")
    if ls_val and top_ls:
        ls_str = f"{ls_val:.2f} / 大户 {top_ls:.2f}"
    elif ls_val:
        ls_str = f"{ls_val:.2f}"
    elif top_ls:
        ls_str = f"大户 {top_ls:.2f}"
    else:
        ls_str = "—"

    liq_l = float((marginpad or {}).get("liq_24h_long") or 0)
    liq_s = float((marginpad or {}).get("liq_24h_short") or 0)
    liq_src = str((marginpad or {}).get("liq_source") or "")
    if (liq_l + liq_s) <= 0 and bundle.get("exchange_liq_24h"):
        liq_l = float(bundle["exchange_liq_24h"].get("long") or 0)
        liq_s = float(bundle["exchange_liq_24h"].get("short") or 0)
        if (liq_l + liq_s) > 0:
            liq_src = "Gate.io"
    liq_24h_title = f"24h 实爆 ({liq_src})" if liq_src else "24h 实际已爆仓"
    liq_24h_str = f"多 {fmt_usd(liq_l)} / 空 {fmt_usd(liq_s)}" if (liq_l + liq_s) > 0 else "暂无实时记录"

    tot_long_pool = model["total_long_liq_pool"]
    tot_short_pool = model["total_short_liq_pool"]
    tot_pool = max(tot_long_pool + tot_short_pool, 1.0)
    short_pct = tot_short_pool / tot_pool * 100.0
    long_pct = 100.0 - short_pct
    bias_label = f"空磁 {short_pct:.0f}% vs 多磁 {long_pct:.0f}%"
    bias_color = BEAR if short_pct > 55 else (BULL if long_pct > 55 else GOLD)

    kpis = [
        (oi_lbl, oi_str, CYAN),
        ("资金费率 (加权)", fr_str, fr_color),
        ("多空比 (L/S)", ls_str, TEXT_PRI),
        (liq_24h_title, liq_24h_str, GOLD),
        ("未清算池偏斜", bias_label, bias_color),
    ]
    card_w = 0.184
    card_gap = 0.0085
    x0 = 0.028
    for idx, (k_lbl, k_val, k_col) in enumerate(kpis):
        cx = x0 + idx * (card_w + card_gap)
        rect = FancyBboxPatch(
            (cx, 0.840), card_w, 0.062,
            boxstyle="round,pad=0.004,rounding_size=0.008",
            facecolor=BG_CARD, edgecolor=BORDER, linewidth=0.85,
            transform=fig.transFigure, zorder=2,
        )
        fig.patches.append(rect)
        fig.text(cx + 0.010, 0.885, k_lbl, color=TEXT_SEC, fontsize=8.0, va="center", ha="left", zorder=3)
        fig.text(cx + 0.010, 0.858, k_val, color=k_col, fontsize=10.3, fontweight="bold", va="center", ha="left", zorder=3)

    # ---------- 6. Right-Hand Dashboard Sidebar ----------
    ax_side.set_facecolor(BG_OUTER)
    ax_side.set_xlim(0, 1)
    ax_side.set_ylim(0, 1)
    ax_side.axis("off")

    # Card A: Key Liquidation Clusters (y = 0.395 .. 1.00)
    card_a = FancyBboxPatch(
        (0.0, 0.395), 1.0, 0.605,
        boxstyle="round,pad=0.01,rounding_size=0.03",
        facecolor=BG_CARD, edgecolor=BORDER, linewidth=1.0, zorder=1,
    )
    ax_side.add_patch(card_a)
    ax_side.text(0.06, 0.966, "关键清算价位", color=TEXT_PRI, fontsize=11.3, fontweight="bold", va="top")
    ax_side.text(0.94, 0.964, "估算强度", color=TEXT_DIM, fontsize=8.1, va="top", ha="right")

    ax_side.text(0.06, 0.912, "▲ 上方 · 空单清算 (看涨磁吸)", color="#ff6b7a", fontsize=8.6, fontweight="bold", va="center")
    y_cursor = 0.862
    if short_clusters:
        for c in short_clusters[:4]:
            ax_side.text(0.06, y_cursor, fmt_price(c["price"]), color=TEXT_PRI, fontsize=9.4, fontweight="bold", va="center")
            ax_side.text(0.58, y_cursor, fmt_usd(c["volume"]), color=GOLD, fontsize=9.0, fontweight="bold", va="center", ha="right")
            ax_side.text(0.94, y_cursor, f"+{abs(c['dist_pct']):.1f}%", color=BULL, fontsize=8.6, va="center", ha="right")
            y_cursor -= 0.044
    else:
        ax_side.text(0.06, y_cursor, "上方暂无显著聚集", color=TEXT_DIM, fontsize=8.4, va="center")

    mid_y = 0.680
    ax_side.plot([0.05, 0.95], [mid_y, mid_y], color=GOLD, linewidth=0.9, linestyle="--", alpha=0.65, zorder=2)
    ax_side.text(
        0.50, mid_y, f" 现价 {fmt_price(curr_price)} ",
        color="#090c14", fontsize=8.4, fontweight="bold", va="center", ha="center", zorder=3,
        bbox=dict(boxstyle="round,pad=0.22", facecolor=GOLD, edgecolor="none"),
    )

    ax_side.text(0.06, 0.630, "▼ 下方 · 多单清算 (看跌磁吸)", color=CYAN, fontsize=8.6, fontweight="bold", va="center")
    y_cursor = 0.580
    if long_clusters:
        for c in long_clusters[:4]:
            ax_side.text(0.06, y_cursor, fmt_price(c["price"]), color=TEXT_PRI, fontsize=9.4, fontweight="bold", va="center")
            ax_side.text(0.58, y_cursor, fmt_usd(c["volume"]), color=CYAN, fontsize=9.0, fontweight="bold", va="center", ha="right")
            ax_side.text(0.94, y_cursor, f"-{abs(c['dist_pct']):.1f}%", color=BEAR, fontsize=8.6, va="center", ha="right")
            y_cursor -= 0.044
    else:
        ax_side.text(0.06, y_cursor, "下方暂无显著聚集", color=TEXT_DIM, fontsize=8.4, va="center")

    # Card B: Market Overview + Live Orderbook Walls (y = 0.00 .. 0.372)
    card_b = FancyBboxPatch(
        (0.0, 0.0), 1.0, 0.372,
        boxstyle="round,pad=0.01,rounding_size=0.03",
        facecolor=BG_CARD, edgecolor=BORDER, linewidth=1.0, zorder=1,
    )
    ax_side.add_patch(card_b)
    ax_side.text(0.06, 0.344, "市场清算与盘口概览", color=TEXT_PRI, fontsize=10.6, fontweight="bold", va="top")

    # 1. Unliquidated Pool
    ax_side.text(0.06, 0.292, "未清算池合计", color=TEXT_SEC, fontsize=8.2, va="center")
    ax_side.text(0.94, 0.292, fmt_usd(tot_long_pool + tot_short_pool), color=TEXT_PRI, fontsize=9.4, fontweight="bold", va="center", ha="right")

    bar_x, bar_w_full, bar_h_px = 0.06, 0.88, 0.020
    l_w = bar_w_full * (long_pct / 100.0)
    s_w = bar_w_full - l_w
    ax_side.add_patch(FancyBboxPatch((bar_x, 0.252), max(l_w, 0.01), bar_h_px, boxstyle="round,pad=0.0,rounding_size=0.007", facecolor=BULL, edgecolor="none", zorder=3))
    ax_side.add_patch(FancyBboxPatch((bar_x + l_w, 0.252), max(s_w, 0.01), bar_h_px, boxstyle="round,pad=0.0,rounding_size=0.007", facecolor=BEAR, edgecolor="none", zorder=3))
    ax_side.text(0.06, 0.228, f"多(下) {fmt_usd(tot_long_pool)} ({long_pct:.0f}%)", color=BULL, fontsize=7.6, va="center")
    ax_side.text(0.94, 0.228, f"空(上) {fmt_usd(tot_short_pool)} ({short_pct:.0f}%)", color=BEAR, fontsize=7.6, va="center", ha="right")

    # 2. 24h Actual Liquidations
    ax_side.text(0.06, 0.184, liq_24h_title, color=TEXT_SEC, fontsize=8.2, va="center")
    tot_real = liq_l + liq_s
    ax_side.text(0.94, 0.184, fmt_usd(tot_real) if tot_real > 0 else "—", color=GOLD, fontsize=9.2, fontweight="bold", va="center", ha="right")
    if tot_real > 0:
        rl_pct = liq_l / tot_real * 100.0
        rs_pct = 100.0 - rl_pct
        rl_w = bar_w_full * (rl_pct / 100.0)
        rs_w = bar_w_full - rl_w
        ax_side.add_patch(FancyBboxPatch((bar_x, 0.145), max(rl_w, 0.01), bar_h_px, boxstyle="round,pad=0.0,rounding_size=0.007", facecolor="#38bdf8", edgecolor="none", zorder=3))
        ax_side.add_patch(FancyBboxPatch((bar_x + rl_w, 0.145), max(rs_w, 0.01), bar_h_px, boxstyle="round,pad=0.0,rounding_size=0.007", facecolor="#f97316", edgecolor="none", zorder=3))
        ax_side.text(0.06, 0.121, f"爆多 {fmt_usd(liq_l)} ({rl_pct:.0f}%)", color="#38bdf8", fontsize=7.6, va="center")
        ax_side.text(0.94, 0.121, f"爆空 {fmt_usd(liq_s)} ({rs_pct:.0f}%)", color="#f97316", fontsize=7.6, va="center", ha="right")
    else:
        ax_side.text(0.06, 0.140, "暂无 24h 全网实爆流", color=TEXT_DIM, fontsize=7.6, va="center")

    # 3. Real Live Orderbook Walls (aggregated across all active venues)
    ax_side.plot([0.05, 0.95], [0.095, 0.095], color=BORDER, linewidth=0.7, alpha=0.8)
    ax_side.text(0.06, 0.074, "实时盘口大单墙 (深度聚合)", color=TEXT_SEC, fontsize=8.0, fontweight="bold", va="center")
    ask_walls = ob_info.get("ask_walls") or []
    bid_walls = ob_info.get("bid_walls") or []
    if ask_walls:
        aw = ask_walls[0]
        ax_side.text(0.06, 0.047, f"卖墙 {fmt_price(aw['price'])}", color="#fef08a", fontsize=8.0, fontweight="bold", va="center")
        ax_side.text(0.94, 0.047, f"{fmt_usd(aw['volume'])} (+{abs(aw['dist_pct']):.1f}%)", color="#ff8fa3", fontsize=7.9, va="center", ha="right")
    else:
        ax_side.text(0.06, 0.047, "卖墙 —", color=TEXT_DIM, fontsize=7.8, va="center")
    if bid_walls:
        bw = bid_walls[0]
        ax_side.text(0.06, 0.022, f"买墙 {fmt_price(bw['price'])}", color="#a7f3d0", fontsize=8.0, fontweight="bold", va="center")
        ax_side.text(0.94, 0.022, f"{fmt_usd(bw['volume'])} (-{abs(bw['dist_pct']):.1f}%)", color=BULL, fontsize=7.9, va="center", ha="right")
    else:
        ax_side.text(0.06, 0.022, "买墙 —", color=TEXT_DIM, fontsize=7.8, va="center")

    # Footer
    ex_used_str = "+".join(bundle.get("exchanges_used") or [])
    fig.text(
        0.028, 0.022,
        f"NemoBot Quant Terminal  •  聚合交易所: {ex_used_str} (实时K线+OI+盘口深度)  |  实爆流: MarginPad/Gate  |  上限杠杆: {bundle.get('max_leverage', 25)}x（清算热力为模型估算，盘口墙为真实挂单）",
        color=TEXT_DIM, fontsize=7.9, va="center", ha="left",
    )

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    fig.savefig(out_path, dpi=180, facecolor=BG_OUTER)
    plt.close(fig)
    return out_path


# ---------------------------------------------------------------------------
# Public Orchestrator & Plugin Entry Point
# ---------------------------------------------------------------------------

def generate_liquidation_heatmap(
    symbol: str,
    range_key: str = "3d",
    target_exchange: str | None = None,
    plugin_config: dict | None = None,
    out_path: str | None = None,
) -> dict[str, Any]:
    """End-to-end 5-exchange concurrent aggregator + modeler + renderer."""
    api_key = _get_coinglass_api_key(plugin_config)

    exchanges_to_fetch = [target_exchange] if target_exchange else list(ALL_EXCHANGES)
    bundles: list[dict[str, Any]] = []
    errors: list[str] = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(exchanges_to_fetch) + 2) as pool:
        f_mp = pool.submit(_fetch_marginpad_telemetry, symbol)
        f_cg = pool.submit(fetch_coinglass_v4_heatmap, symbol, range_key, api_key, target_exchange) if api_key else None

        ex_futures = {
            ex: pool.submit(EXCHANGE_FETCHERS[ex], symbol, range_key)
            for ex in exchanges_to_fetch
            if ex in EXCHANGE_FETCHERS
        }

        cg_data = f_cg.result() if f_cg else None
        for ex, fut in ex_futures.items():
            try:
                bundles.append(fut.result())
            except Exception as e:
                errors.append(f"{ex}: {e}")
        marginpad = f_mp.result()

    if cg_data is not None:
        # Enrich CoinGlass v4 payload with live aggregated OI/orderbook if available
        if bundles:
            agg_live = aggregate_exchange_bundles(bundles, range_key)
            cg_data["oi_usd"] = agg_live.get("oi_usd", 0.0)
            cg_data["funding_rate"] = agg_live.get("funding_rate")
            cg_data["ls_ratio"] = agg_live.get("ls_ratio")
            cg_data["top_ls_ratio"] = agg_live.get("top_ls_ratio")
            cg_data["orderbook"] = agg_live.get("orderbook", {"bids": [], "asks": []})
        bundle = cg_data
        model = _analyze_coinglass_grid(bundle)
    else:
        if not bundles:
            raise ValueError(f"全网均未找到 {symbol} 的合约行情与清算数据（{'; '.join(errors)}）")
        bundle = aggregate_exchange_bundles(bundles, range_key)
        model = compute_liquidation_heatmap(bundle, marginpad=marginpad)

    if not out_path:
        charts_dir = os.path.join("data", "charts")
        os.makedirs(charts_dir, exist_ok=True)
        out_path = os.path.abspath(os.path.join(charts_dir, f"liq_{symbol}_{range_key}_{uuid.uuid4().hex[:8]}.png"))

    render_pro_liquidation_heatmap(symbol, range_key, bundle, model, marginpad, out_path)

    # Concise text summary accompanying the chart (highlight top 2 strongest walls by volume)
    curr = model["curr_price"]
    top_s = sorted(model["short_clusters"], key=lambda c: c["volume"], reverse=True)[:2]
    top_l = sorted(model["long_clusters"], key=lambda c: c["volume"], reverse=True)[:2]
    s_txt = " / ".join(f"{fmt_price(c['price'])}({fmt_usd(c['volume'])}, +{abs(c['dist_pct']):.1f}%)" for c in top_s) or "暂无明显聚集"
    l_txt = " / ".join(f"{fmt_price(c['price'])}({fmt_usd(c['volume'])}, -{abs(c['dist_pct']):.1f}%)" for c in top_l) or "暂无明显聚集"

    liq_l = float((marginpad or {}).get("liq_24h_long") or 0)
    liq_s = float((marginpad or {}).get("liq_24h_short") or 0)
    if (liq_l + liq_s) <= 0 and bundle.get("exchange_liq_24h"):
        liq_l = float(bundle["exchange_liq_24h"].get("long") or 0)
        liq_s = float(bundle["exchange_liq_24h"].get("short") or 0)

    ob_info = model.get("orderbook_info") or {}
    ask_w = (ob_info.get("ask_walls") or [None])[0]
    bid_w = (ob_info.get("bid_walls") or [None])[0]
    ob_parts = []
    if ask_w:
        ob_parts.append(f"卖墙 {fmt_price(ask_w['price'])}({fmt_usd(ask_w['volume'])})")
    if bid_w:
        ob_parts.append(f"买墙 {fmt_price(bid_w['price'])}({fmt_usd(bid_w['volume'])})")
    ob_line = f"\n• 实时盘口墙: {' | '.join(ob_parts)}" if ob_parts else ""

    fr = bundle.get("funding_rate")
    fr_part = f" | 费率: {fr * 100:+.4f}%" if fr is not None else ""
    oi_part = f"聚合OI: {fmt_usd(bundle['oi_usd'])}" if bundle.get("oi_usd") else ""
    liq_part = f" | 24h实爆: 多{fmt_usd(liq_l)} / 空{fmt_usd(liq_s)}" if (liq_l + liq_s) > 0 else ""

    summary = (
        f"🔥【{symbol} 清算热力图 ({range_key.upper()})】现价: {fmt_price(curr)} USDT ({bundle['exchange_label']})\n"
        f"• 上方空单磁吸: {s_txt}\n"
        f"• 下方多单磁吸: {l_txt}{ob_line}\n"
        f"• {oi_part}{fr_part}{liq_part}"
    ).strip()

    payload = {
        "symbol": symbol,
        "range": range_key,
        "exchange": bundle.get("exchange_label"),
        "exchanges_used": bundle.get("exchanges_used", []),
        "per_exchange_oi": bundle.get("per_exchange_oi", {}),
        "price": curr,
        "oi_usd": bundle.get("oi_usd"),
        "funding_rate": bundle.get("funding_rate"),
        "ls_ratio": bundle.get("ls_ratio"),
        "top_ls_ratio": bundle.get("top_ls_ratio"),
        "short_clusters": model["short_clusters"],
        "long_clusters": model["long_clusters"],
        "orderbook_walls": {
            "ask_walls": ob_info.get("ask_walls", []),
            "bid_walls": ob_info.get("bid_walls", []),
            "total_bid_depth": ob_info.get("total_bid_depth", 0.0),
            "total_ask_depth": ob_info.get("total_ask_depth", 0.0),
        },
        "total_long_liq_pool": model["total_long_liq_pool"],
        "total_short_liq_pool": model["total_short_liq_pool"],
        "real_liq_24h": {"long": liq_l, "short": liq_s},
    }

    return {"chart_path": out_path, "summary": summary, "payload": payload}


@generic_exception_handler
def bot_execute(message: Message, config: dict):
    symbol, range_key, target_exchange = parse_liq_args(message.request.args)
    try:
        res = generate_liquidation_heatmap(
            symbol=symbol,
            range_key=range_key,
            target_exchange=target_exchange,
            plugin_config=config,
        )
    except ValueError as e:
        message.reply(f"404: nemo: {e}")
        return
    except requests.Timeout:
        message.reply(f"504: nemo: 获取 {symbol} 清算热力图超时，请稍后再试。")
        return
    except Exception as e:
        logger.exception("Failed to generate liquidation heatmap for %s", symbol)
        message.reply(f"500: nemo: 生成 {symbol} 清算热力图失败: {e}")
        return

    message.payload = res["payload"]
    message.reply(res["summary"], photo_url=res["chart_path"])
