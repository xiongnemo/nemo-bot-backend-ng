"""
Crypto Liquidation Heatmap Plugin (CoinGlass-Style Pro Terminal)
----------------------------------------------------------------
Generates a high-DPI, dark-terminal Liquidation Heatmap chart with:
  1. Optional Tier-1 CoinGlass Official Open API v4 support (if `CG_API_KEY` / config key is set).
  2. Built-in Tier-2 Quantitative Multi-Exchange Liquidation Heatmap Engine using public documented
     derivatives APIs (Binance Futures -> Gate.io Futures -> OKX Swap for OHLCV, historical Open
     Interest, Long/Short Ratios, Funding Rate & Exchange Max Leverage) fused with real 12-exchange
     24h actual liquidation data from MarginPad's free keyless API.
  3. Pro 5-panel Bloomberg/CoinGlass-inspired visual dashboard:
     - Clean header with live price pill, 24h change badge, and 5 KPI glass cards
     - Smooth luminous dark-indigo -> emerald -> molten-gold heatmap with causal price-sweep extinction
     - Crisp candlesticks with high-contrast halos + top magnetic cluster callouts
     - Attached horizontal active liquidation density profile aligned to the price Y-axis
     - Right-hand "Key Liquidation Clusters" + "Market Liquidity Balance" + "24h Real Liquidations" sidebar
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
import pandas as pd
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

_name = "合约爆仓清算热力图 (CoinGlass 风格)"
_command = ["爆仓图", "清算图", "清算热力图", "爆仓热力图", "liq", "liqmap", "coinglass", "cg"]
_require_space = True
_man = """查询加密货币永续合约爆仓清算热力图（CoinGlass 风格高颜值终端图表），展示上下方关键清算磁吸价位、多空清算分布、持仓量(OI)、资金费率与全网 24h 实时爆仓数据。
用法:
  爆仓图 <币种> [时间范围] [交易所]
示例:
  爆仓图 BTC
  爆仓图 ETH 24h
  爆仓图 MAGMA 3d
  爆仓图 BAN 7d binance
  爆仓图 RITUAL 3d gate
支持范围: 12h, 24h(1d), 3d(默认), 7d(1w), 14d, 30d(1m)
支持交易所: binance(默认优先), gate, okx（自动回退）
"""

_tool_description = (
    "生成加密货币永续合约清算热力图 / 爆仓热力图（CoinGlass 风格高颜值高清图表 + 关键清算磁吸价位数据）。"
    "当群友询问某币种（如 BTC、ETH、SOL、MAGMA、BAN、RITUAL 等）的爆仓图、清算图、清算热力图、上下方流动性磁吸区、"
    "多空清算分布或 CoinGlass 热力图时调用。支持传入 query，如 'BTC'、'ETH 24h'、'MAGMA 3d'、'RITUAL 3d gate'。"
    "系统会自动随回复发出高清热力图，并返回上方空单清算价位、下方多单清算价位、持仓量(OI)、资金费率与 24h 实爆数据。"
)
_enabled = 1

TZ_BJ = timezone(timedelta(hours=8))

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "application/json",
}

# Range specification: label -> (binance/okx/gate interval, bar count, x_fmt, cg_range)
RANGE_SPECS: dict[str, tuple[str, int, str, str]] = {
    "12h": ("5m", 144, "%H:%M", "12h"),
    "24h": ("15m", 96, "%H:%M", "24h"),
    "3d": ("30m", 144, "%m/%d %H:%M", "3d"),
    "7d": ("1h", 168, "%m/%d", "7d"),
    "14d": ("2h", 168, "%m/%d", "14d"),
    "30d": ("4h", 180, "%m/%d", "30d"),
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
    "BINANCE": "binance", "BN": "binance", "币安": "binance",
    "GATE": "gate", "GATEIO": "gate", "GT": "gate", "芝麻": "gate",
    "OKX": "okx", "OK": "okx", "欧易": "okx",
}

# Known Binance max leverage defaults (public leverageBracket requires signed key)
BINANCE_MAX_LEVERAGE: dict[str, int] = {
    "BTC": 125, "ETH": 100, "BNB": 75, "SOL": 75, "XRP": 75,
    "DOGE": 75, "ADA": 75, "AVAX": 50, "LINK": 75, "DOT": 50,
    "SUI": 75, "LTC": 75, "BCH": 75, "TRX": 75, "TON": 50,
    "PEPE": 50, "WIF": 50, "HYPE": 50, "PAXG": 50,
}

# True CoinGlass-Pro deep obsidian-indigo -> royal-blue -> luminous-teal -> emerald -> molten-gold palette
# Deep dark purple-indigo across 0.00..0.32 keeps background rich & dark so candles and bright gold walls POP!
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
# Formatting helpers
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
    """Compact USD formatter ($1.24B, $42.5M, $572K, $850)."""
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
    """Parse `(symbol, range_key, target_exchange)` from command/tool args."""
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
            target_exchange = EXCHANGE_ALIASES[tu]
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
    _, _, _, cg_range = RANGE_SPECS.get(range_key, RANGE_SPECS["3d"])
    headers = {"accept": "application/json", "CG-API-KEY": api_key}
    try:
        if target_exchange:
            ex_name = {"binance": "Binance", "okx": "OKX", "gate": "Gate"}.get(target_exchange, "Binance")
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
        }
    except Exception as e:
        logger.warning("[LiqHeatmap] CoinGlass v4 fetch failed, falling back to public engine: %s", e)
        return None


# ---------------------------------------------------------------------------
# Tier 2: Public Multi-Exchange Derivatives Fetchers + MarginPad Telemetry
# ---------------------------------------------------------------------------

def _make_session(direct: bool = False) -> requests.Session:
    s = requests.Session()
    if direct:
        s.trust_env = False
    s.headers.update(DEFAULT_HEADERS)
    return s


def _fetch_binance_bundle(symbol: str, range_key: str) -> dict[str, Any]:
    interval, limit, _, _ = RANGE_SPECS[range_key]
    pair = f"{symbol}USDT"
    s = _make_session(direct=True)

    # 1. K-lines (mandatory)
    r = s.get(
        "https://fapi.binance.com/fapi/v1/klines",
        params={"symbol": pair, "interval": interval, "limit": limit},
        timeout=8,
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

    # Map interval to Binance statistics period (supports 5m, 15m, 30m, 1h, 2h, 4h, 1d)
    stat_period = interval if interval in ("5m", "15m", "30m", "1h", "2h", "4h", "1d") else "1h"

    def _safe_get(url: str, params: dict) -> Any:
        try:
            rr = s.get(url, params=params, timeout=6)
            return rr.json() if rr.status_code == 200 else None
        except Exception:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        f_oi = pool.submit(_safe_get, "https://fapi.binance.com/futures/data/openInterestHist",
                           {"symbol": pair, "period": stat_period, "limit": min(limit, 200)})
        f_ls = pool.submit(_safe_get, "https://fapi.binance.com/futures/data/globalLongShortAccountRatio",
                           {"symbol": pair, "period": stat_period, "limit": min(limit, 200)})
        f_top = pool.submit(_safe_get, "https://fapi.binance.com/futures/data/topLongShortPositionRatio",
                            {"symbol": pair, "period": stat_period, "limit": min(limit, 200)})
        f_prem = pool.submit(_safe_get, "https://fapi.binance.com/fapi/v1/premiumIndex", {"symbol": pair})

        oi_rows = f_oi.result() or []
        ls_rows = f_ls.result() or []
        top_rows = f_top.result() or []
        prem = f_prem.result() or {}

    # Align OI & L/S series to kline timestamps
    oi_map = {int(x["timestamp"]) // 1000: float(x.get("sumOpenInterestValue") or 0) for x in oi_rows if isinstance(x, dict) and "timestamp" in x}
    top_map = {int(x["timestamp"]) // 1000: float(x.get("longAccount") or 0.5) for x in top_rows if isinstance(x, dict) and "timestamp" in x}
    ls_map = {int(x["timestamp"]) // 1000: float(x.get("longAccount") or 0.5) for x in ls_rows if isinstance(x, dict) and "timestamp" in x}

    oi_series = _align_series(times, oi_map)
    long_bias_series = _align_series(times, top_map or ls_map, default=0.5)

    oi_usd = float(oi_series[-1]) if np.any(oi_series > 0) else float(np.mean(quote_vols[-12:]) * 6.0)
    funding_rate = float(prem["lastFundingRate"]) if isinstance(prem, dict) and prem.get("lastFundingRate") is not None else None
    ls_ratio = float(ls_rows[-1]["longShortRatio"]) if ls_rows and isinstance(ls_rows[-1], dict) and ls_rows[-1].get("longShortRatio") else None
    top_ls_ratio = float(top_rows[-1]["longShortRatio"]) if top_rows and isinstance(top_rows[-1], dict) and top_rows[-1].get("longShortRatio") else None

    return {
        "exchange": "binance",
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
    }


def _fetch_gate_bundle(symbol: str, range_key: str) -> dict[str, Any]:
    interval, limit, _, _ = RANGE_SPECS[range_key]
    # Gate supports 5m, 15m, 30m, 1h, 4h, 1d (map 2h -> 1h with 2x bars)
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
        timeout=8,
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
    # Approximate taker buy split from intrabar close position when not explicitly provided
    bar_span = np.maximum(highs - lows, 1e-12)
    close_pos = np.clip((closes - lows) / bar_span, 0.25, 0.75)
    taker_buy_quote = quote_vols * close_pos

    stat_iv = gate_iv if gate_iv in ("5m", "15m", "30m", "1h", "4h", "1d") else "1h"

    def _safe_get(url: str, params: dict | None = None) -> Any:
        try:
            rr = s.get(url, params=params, timeout=6)
            return rr.json() if rr.status_code == 200 else None
        except Exception:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f_contract = pool.submit(_safe_get, f"https://api.gateio.ws/api/v4/futures/usdt/contracts/{contract}")
        f_stats = pool.submit(
            _safe_get,
            "https://api.gateio.ws/api/v4/futures/usdt/contract_stats",
            {"contract": contract, "interval": stat_iv, "limit": min(gate_limit, 200)},
        )
        cinfo = f_contract.result() or {}
        stats_rows = f_stats.result() or []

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
    funding_rate = float(cinfo["funding_rate"]) if isinstance(cinfo, dict) and cinfo.get("funding_rate") is not None else None
    last_stat = stats_rows[-1] if stats_rows and isinstance(stats_rows[-1], dict) else {}
    ls_ratio = float(last_stat["lsr_account"]) if last_stat.get("lsr_account") else None
    top_ls_ratio = float(last_stat["top_lsr_size"]) if last_stat.get("top_lsr_size") else None

    return {
        "exchange": "gate",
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
    }


def _fetch_okx_bundle(symbol: str, range_key: str) -> dict[str, Any]:
    interval, limit, _, _ = RANGE_SPECS[range_key]
    bar_map = {"5m": "5m", "15m": "15m", "30m": "30m", "1h": "1H", "2h": "2H", "4h": "4H", "1d": "1D"}
    bar = bar_map.get(interval, "30m")
    inst_id = f"{symbol}-USDT-SWAP"
    s = _make_session(direct=False)

    r = s.get(
        "https://www.okx.com/api/v5/market/candles",
        params={"instId": inst_id, "bar": bar, "limit": str(min(limit, 100))},
        timeout=8,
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

    funding_rate = None
    oi_usd = float(np.mean(quote_vols[-12:]) * 6.0)
    try:
        fr = s.get("https://www.okx.com/api/v5/public/funding-rate", params={"instId": inst_id}, timeout=5).json()
        if fr.get("data"):
            funding_rate = float(fr["data"][0].get("fundingRate") or 0)
    except Exception:
        pass
    try:
        oir = s.get("https://www.okx.com/api/v5/public/open-interest", params={"instType": "SWAP", "instId": inst_id}, timeout=5).json()
        if oir.get("data"):
            oi_ccy = float(oir["data"][0].get("oiCcy") or 0)
            if oi_ccy > 0:
                oi_usd = oi_ccy * float(closes[-1])
    except Exception:
        pass

    return {
        "exchange": "okx",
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
        "max_leverage": 75 if symbol in ("BTC", "ETH", "SOL") else 25,
        "mmr": 0.005 if symbol in ("BTC", "ETH") else 0.01,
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

    # Reliable fallback: Gate.io public 24h contract_stats real liquidations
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


# ---------------------------------------------------------------------------
# Quantitative Time-Evolving Swept Liquidation Heatmap Model
# ---------------------------------------------------------------------------

def _gaussian_smooth_1d(arr: np.ndarray, sigma: float = 1.35, axis: int = 0) -> np.ndarray:
    """Pure-NumPy 1D Gaussian filter along `axis` (no scipy dependency required)."""
    radius = max(1, int(math.ceil(3.0 * sigma)))
    x = np.arange(-radius, radius + 1, dtype=float)
    kernel = np.exp(-0.5 * (x / sigma) ** 2)
    kernel /= kernel.sum()
    if arr.ndim == 1:
        return np.convolve(arr, kernel, mode="same")
    # Apply along axis=0 (vertical price bins)
    if axis == 0:
        padded = np.pad(arr, ((radius, radius), (0, 0)), mode="edge")
        out = np.zeros_like(arr)
        for k_idx, w in enumerate(kernel):
            out += w * padded[k_idx : k_idx + arr.shape[0], :]
        return out
    return np.apply_along_axis(lambda m: np.convolve(m, kernel, mode="same"), axis, arr)


def compute_liquidation_heatmap(
    bundle: dict[str, Any],
    marginpad: dict[str, Any] | None = None,
    n_y: int = 180,
) -> dict[str, Any]:
    """Compute a time-evolving, price-swept 2D liquidation heatmap matrix and key clusters."""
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

    # Smart Y-axis envelope: show both nearby high-leverage and mid-leverage magnetic zones clearly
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

    # Sharp exchange-bounded leverage bands so distinct magnetic liquidity walls emerge clearly
    base_tiers = [(100, 0.14), (50, 0.28), (25, 0.30), (10, 0.18), (5, 0.10)]
    tiers = [(lev, w) for lev, w in base_tiers if lev <= max_lev]
    if not tiers:
        tiers = [(max(2, max_lev), 1.0)]
    w_sum = sum(w for _, w in tiers)
    tiers = [(lev, w / w_sum) for lev, w in tiers]

    # Position turnover decay per bar (keeps recent structure prominent while fading stale levels)
    decay = 0.990 if n_t >= 120 else 0.985

    # Estimate OI-to-volume flow normalization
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
        # Emphasize real volume surges & OI expansion spikes so major pivot bars form bright bands
        vol_surge = (vol_t / max(mean_vol, 1.0)) ** 1.25
        new_flow = 0.55 * doi_pos + 0.45 * (mean_vol * vol_surge * oi_vol_scale)
        if new_flow <= 0:
            new_flow = mean_vol * oi_vol_scale * 0.20

        # Long/Short split from taker flow + exchange L/S ratio
        taker_frac = (taker_buy[t] / vol_t) if vol_t > 0 else 0.5
        ls_frac = float(long_bias[t]) if 0.05 <= long_bias[t] <= 0.95 else 0.5
        long_share = float(np.clip(0.55 * taker_frac + 0.45 * ls_frac, 0.28, 0.72))
        short_share = 1.0 - long_share

        # 1. Mild voluntary-close decay & causal price-sweep extinction
        long_pool *= decay
        short_pool *= decay

        # Sweep: any long liq level >= candle low is liquidated; any short liq level <= candle high is liquidated
        long_pool[y_values >= l_t] = 0.0
        short_pool[y_values <= h_t] = 0.0

        # 2. Deposit new leverage positions anchored at bar VWAP proxy for razor-sharp bands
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

    # Optional calibration with MarginPad cross-exchange live clusters (for BTC/ETH/SOL majors)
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
            # Blend MarginPad cross-exchange cluster distribution into the active horizon smoothly
            scale_ratio = (mp_total * 0.45) / mod_total
            grid *= scale_ratio
            long_pool = long_pool * scale_ratio * 0.65 + mp_long * 0.35
            short_pool = short_pool * scale_ratio * 0.65 + mp_short * 0.35
            # Inject soft right-edge calibration so heatmap aligns smoothly with the profile bar
            ramp = np.linspace(0.0, 0.35, min(24, n_t))
            mp_combined = mp_long + mp_short
            grid[:, -len(ramp):] = grid[:, -len(ramp):] * (1.0 - ramp) + np.outer(mp_combined, ramp)
    else:
        # Calibrate total active unliquidated USD magnitude to realistic share (~18%) of symbol OI
        mod_total = float(long_pool.sum() + short_pool.sum())
        target_pool = max(oi_usd * 0.18, 50_000.0)
        if mod_total > 0:
            scale = target_pool / mod_total
            grid *= scale
            long_pool *= scale
            short_pool *= scale

    # Crisp vertical Gaussian kernel (sigma=1.05 keeps glowing walls distinct with dark gaps between tiers)
    grid_smooth = _gaussian_smooth_1d(grid, sigma=1.05, axis=0)
    active_long = _gaussian_smooth_1d(long_pool, sigma=1.05, axis=0)
    active_short = _gaussian_smooth_1d(short_pool, sigma=1.05, axis=0)
    active_long[y_values >= curr_price] = 0.0
    active_short[y_values <= curr_price] = 0.0

    # Extract distinct top clusters above (shorts) & below (longs) current price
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
    # Integrate local band energy over +-2 bins to measure true cluster zone notional
    band_energy = np.convolve(profile, np.ones(5), mode="same")
    # Mask out levels too close (<0.8%) to current price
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
        lo = max(0, idx - min_sep_bins)
        hi = min(n, idx + min_sep_bins + 1)
        work[lo:hi] = 0.0

    # Sort descending by price (high-to-low, visually matching the chart Y-axis!)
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

    first_open = float(opens[0]) if len(opens) else curr_price
    chg_pct = ((curr_price - first_open) / first_open * 100.0) if first_open > 0 else 0.0
    chg_color = BULL if chg_pct >= 0 else BEAR
    chg_sign = "+" if chg_pct >= 0 else ""

    # Power-law gamma stretch (gamma=0.60) anchored to active/recent high percentile so
    # an old swept wick never dims current active magnetic walls near spot price!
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
    vmax = 1.0

    # Convert timestamps to Beijing Time (UTC+8) naive datetimes for Matplotlib date axis
    dt_list = [datetime.fromtimestamp(int(t), tz=TZ_BJ).replace(tzinfo=None) for t in times]
    t_nums = mdates.date2num(dt_list)
    delta = (t_nums[1] - t_nums[0]) if len(t_nums) > 1 else (1.0 / 48.0)
    extent = [t_nums[0] - delta / 2.0, t_nums[-1] + delta / 2.0, float(y_values[0]), float(y_values[-1])]

    # Figure geometry: 16 x 9.2 inches @ 180 DPI -> 2880 x 1656 crisp PNG
    fig = plt.figure(figsize=(16.2, 9.2), facecolor=BG_OUTER, dpi=180)

    # Manual axes coordinates for surgical pixel-tight layout with ZERO overlap:
    # Header area:   y = 0.845 .. 0.985
    # Colorbar:      x = 0.022 .. 0.036, y = 0.215 .. 0.815
    # Main heatmap:  x = 0.072 .. 0.655, y = 0.215 .. 0.815
    # Volume strip:  x = 0.072 .. 0.655, y = 0.080 .. 0.195
    # Profile strip: x = 0.662 .. 0.728, y = 0.215 .. 0.815 (shares Y-axis with main heatmap!)
    # Right sidebar: x = 0.780 .. 0.982, y = 0.080 .. 0.815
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
        vmax=vmax,
        interpolation="bilinear",
        zorder=1,
    )
    ax_main.grid(True, color="#1d2740", linewidth=0.5, linestyle="--", alpha=0.45, zorder=2)

    # Candlesticks with crisp dark halo outline so they stand out cleanly over glowing yellow bands
    candle_w = delta * 0.68
    up = closes >= opens
    # Dark outer halo for wicks and bodies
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

    # Current price dashed reference line
    ax_main.axhline(curr_price, color=GOLD, linestyle="--", linewidth=1.0, alpha=0.85, zorder=6)

    # Smart on-chart callout pills for #1 Short Magnet (above) & #1 Long Magnet (below):
    # Pick left or right edge dynamically to stay clear of candle bodies!
    n_t_bars = len(t_nums)
    split_k = max(1, n_t_bars // 3)
    left_lo, left_hi = float(np.min(lows[:split_k])), float(np.max(highs[:split_k]))
    right_lo, right_hi = float(np.min(lows[-split_k:])), float(np.max(highs[-split_k:]))
    y_span = max(float(y_values[-1]) - float(y_values[0]), 1e-12)

    def _pick_callout_x(target_y: float) -> tuple[float, str]:
        # Distance from candle box in left third vs right third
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

    # ---------- 3. Attached Horizontal Liquidity Profile Strip + Right Price Axis ----------
    ax_prof.set_facecolor("#0d121f")
    max_prof = max(float(np.max(active_short)), float(np.max(active_long)), 1.0)
    bar_h = (float(y_values[1]) - float(y_values[0])) * 0.92 if len(y_values) > 1 else 1.0

    # Shorts above price (coral-amber), Longs below price (emerald-cyan)
    ax_prof.barh(y_values, active_short / max_prof, height=bar_h, color="#ff6b6b", alpha=0.82, edgecolor="none", zorder=3)
    ax_prof.barh(y_values, active_long / max_prof, height=bar_h, color="#22d3ee", alpha=0.82, edgecolor="none", zorder=3)
    ax_prof.axhline(curr_price, color=GOLD, linestyle="--", linewidth=1.0, alpha=0.9, zorder=5)
    ax_prof.set_xlim(0.0, 1.08)
    ax_prof.set_xticks([])
    ax_prof.yaxis.tick_right()
    ax_prof.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: fmt_price(v)))
    ax_prof.tick_params(axis="y", colors=TEXT_PRI, labelsize=8.3, length=3, pad=4)
    ax_prof.grid(True, axis="y", color="#1d2740", linewidth=0.5, linestyle="--", alpha=0.45)
    ax_prof.set_title("清算分布", color=TEXT_SEC, fontsize=8, pad=6)
    for sp in ax_prof.spines.values():
        sp.set_color(BORDER)
        sp.set_linewidth(0.8)

    # Current price highlighted pill on right price axis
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
    _, _, x_fmt, _ = RANGE_SPECS.get(range_key, RANGE_SPECS["3d"])
    ax_vol.xaxis.set_major_locator(mdates.AutoDateLocator(minticks=6, maxticks=10))
    ax_vol.xaxis.set_major_formatter(mdates.DateFormatter(x_fmt))
    ax_vol.text(
        0.008, 0.90, " 成交额 (USDT) ", transform=ax_vol.transAxes,
        color=TEXT_SEC, fontsize=7.6, va="top", ha="left", zorder=6,
        bbox=dict(boxstyle="round,pad=0.18", facecolor=BG_PLOT, edgecolor="none", alpha=0.85),
    )
    for sp in ax_vol.spines.values():
        sp.set_color(BORDER)
        sp.set_linewidth(0.8)

    # ---------- 5. Top Header & 5 KPI Glass Cards ----------
    now_bj = datetime.now(TZ_BJ)
    ex_label = bundle.get("exchange_label", "Binance 永续")
    mode_badge = "CoinGlass V4 官方" if bundle.get("source_mode") == "coinglass_v4" else f"{ex_label} · 量化估算"

    title_str = f"{symbol} / USDT  清算热力图"
    fig.text(
        0.028, 0.952, title_str,
        color=TEXT_PRI, fontsize=19, fontweight="bold", va="center", ha="left",
    )
    # Dynamic badge positioning scaled by symbol character length so spacing is balanced for BTC and 1000PEPE alike
    badge_x1 = min(0.36, 0.205 + len(symbol) * 0.0115)
    badge_x2 = badge_x1 + 0.125
    fig.text(
        badge_x1, 0.952, f"  {mode_badge}  ",
        color="#93c5fd", fontsize=9.2, fontweight="bold", va="center", ha="left",
        bbox=dict(boxstyle="round,pad=0.30", facecolor="#172554", edgecolor="#3b82f6", linewidth=0.8),
    )
    fig.text(
        badge_x2, 0.952, f"  周期: {range_key.upper()}  ",
        color="#fde68a", fontsize=9.2, fontweight="bold", va="center", ha="left",
        bbox=dict(boxstyle="round,pad=0.30", facecolor="#29210b", edgecolor="#eab308", linewidth=0.8),
    )
    # Right side of top bar: Live Price + Range % Change + Update Time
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

    # 5 KPI Cards Row (y = 0.840 .. 0.902)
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
        ("当前持仓量 (OI)", oi_str, CYAN),
        ("资金费率 (Funding)", fr_str, fr_color),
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
        fig.text(cx + 0.010, 0.858, k_val, color=k_col, fontsize=10.5, fontweight="bold", va="center", ha="left", zorder=3)

    # ---------- 6. Right-Hand Dashboard Sidebar (CoinGlass-style Key Clusters + Overview) ----------
    ax_side.set_facecolor(BG_OUTER)
    ax_side.set_xlim(0, 1)
    ax_side.set_ylim(0, 1)
    ax_side.axis("off")

    # Card A: Key Liquidation Clusters (y = 0.36 .. 1.00)
    card_a = FancyBboxPatch(
        (0.0, 0.355), 1.0, 0.645,
        boxstyle="round,pad=0.01,rounding_size=0.03",
        facecolor=BG_CARD, edgecolor=BORDER, linewidth=1.0, zorder=1,
    )
    ax_side.add_patch(card_a)
    ax_side.text(0.06, 0.962, "关键清算价位", color=TEXT_PRI, fontsize=11.5, fontweight="bold", va="top")
    ax_side.text(0.94, 0.960, "估算强度", color=TEXT_DIM, fontsize=8.2, va="top", ha="right")

    # Section 1: Short Clusters (Above Current Price)
    ax_side.text(0.06, 0.905, "▲ 上方 · 空单清算 (看涨磁吸)", color="#ff6b7a", fontsize=8.8, fontweight="bold", va="center")
    y_cursor = 0.852
    if short_clusters:
        for c in short_clusters[:4]:
            ax_side.text(0.06, y_cursor, fmt_price(c["price"]), color=TEXT_PRI, fontsize=9.6, fontweight="bold", va="center")
            ax_side.text(0.56, y_cursor, fmt_usd(c["volume"]), color=GOLD, fontsize=9.2, fontweight="bold", va="center", ha="right")
            ax_side.text(0.94, y_cursor, f"+{abs(c['dist_pct']):.1f}%", color=BULL, fontsize=8.8, va="center", ha="right")
            y_cursor -= 0.048
    else:
        ax_side.text(0.06, y_cursor, "上方暂无显著聚集", color=TEXT_DIM, fontsize=8.5, va="center")

    # Current Price Divider Pill
    mid_y = 0.658
    ax_side.plot([0.05, 0.95], [mid_y, mid_y], color=GOLD, linewidth=0.9, linestyle="--", alpha=0.65, zorder=2)
    ax_side.text(
        0.50, mid_y, f" 现价 {fmt_price(curr_price)} ",
        color="#090c14", fontsize=8.5, fontweight="bold", va="center", ha="center", zorder=3,
        bbox=dict(boxstyle="round,pad=0.22", facecolor=GOLD, edgecolor="none"),
    )

    # Section 2: Long Clusters (Below Current Price)
    ax_side.text(0.06, 0.605, "▼ 下方 · 多单清算 (看跌磁吸)", color=CYAN, fontsize=8.8, fontweight="bold", va="center")
    y_cursor = 0.552
    if long_clusters:
        for c in long_clusters[:4]:
            ax_side.text(0.06, y_cursor, fmt_price(c["price"]), color=TEXT_PRI, fontsize=9.6, fontweight="bold", va="center")
            ax_side.text(0.56, y_cursor, fmt_usd(c["volume"]), color=CYAN, fontsize=9.2, fontweight="bold", va="center", ha="right")
            ax_side.text(0.94, y_cursor, f"-{abs(c['dist_pct']):.1f}%", color=BEAR, fontsize=8.8, va="center", ha="right")
            y_cursor -= 0.048
    else:
        ax_side.text(0.06, y_cursor, "下方暂无显著聚集", color=TEXT_DIM, fontsize=8.5, va="center")

    # Card B: Market Overview & Liquidity Ratio Bars (y = 0.00 .. 0.335)
    card_b = FancyBboxPatch(
        (0.0, 0.0), 1.0, 0.332,
        boxstyle="round,pad=0.01,rounding_size=0.03",
        facecolor=BG_CARD, edgecolor=BORDER, linewidth=1.0, zorder=1,
    )
    ax_side.add_patch(card_b)
    ax_side.text(0.06, 0.300, "市场清算概览", color=TEXT_PRI, fontsize=11.0, fontweight="bold", va="top")

    ax_side.text(0.06, 0.242, "未清算池合计", color=TEXT_SEC, fontsize=8.5, va="center")
    ax_side.text(0.94, 0.242, fmt_usd(tot_long_pool + tot_short_pool), color=TEXT_PRI, fontsize=9.8, fontweight="bold", va="center", ha="right")

    # Stacked Bar 1: Unliquidated Pool Long vs Short
    bar_x, bar_y, bar_w_full, bar_h_px = 0.06, 0.192, 0.88, 0.022
    l_w = bar_w_full * (long_pct / 100.0)
    s_w = bar_w_full - l_w
    ax_side.add_patch(FancyBboxPatch((bar_x, bar_y), max(l_w, 0.01), bar_h_px, boxstyle="round,pad=0.0,rounding_size=0.008", facecolor=BULL, edgecolor="none", zorder=3))
    ax_side.add_patch(FancyBboxPatch((bar_x + l_w, bar_y), max(s_w, 0.01), bar_h_px, boxstyle="round,pad=0.0,rounding_size=0.008", facecolor=BEAR, edgecolor="none", zorder=3))
    ax_side.text(0.06, 0.163, f"多单(下) {fmt_usd(tot_long_pool)} ({long_pct:.0f}%)", color=BULL, fontsize=7.8, va="center")
    ax_side.text(0.94, 0.163, f"空单(上) {fmt_usd(tot_short_pool)} ({short_pct:.0f}%)", color=BEAR, fontsize=7.8, va="center", ha="right")

    # Stacked Bar 2: 24h Actual Liquidations (real telemetry)
    ax_side.text(0.06, 0.112, liq_24h_title, color=TEXT_SEC, fontsize=8.5, va="center")
    tot_real = liq_l + liq_s
    ax_side.text(0.94, 0.112, fmt_usd(tot_real) if tot_real > 0 else "—", color=GOLD, fontsize=9.5, fontweight="bold", va="center", ha="right")
    if tot_real > 0:
        rl_pct = liq_l / tot_real * 100.0
        rs_pct = 100.0 - rl_pct
        rl_w = bar_w_full * (rl_pct / 100.0)
        rs_w = bar_w_full - rl_w
        ax_side.add_patch(FancyBboxPatch((bar_x, 0.065), max(rl_w, 0.01), bar_h_px, boxstyle="round,pad=0.0,rounding_size=0.008", facecolor="#38bdf8", edgecolor="none", zorder=3))
        ax_side.add_patch(FancyBboxPatch((bar_x + rl_w, 0.065), max(rs_w, 0.01), bar_h_px, boxstyle="round,pad=0.0,rounding_size=0.008", facecolor="#f97316", edgecolor="none", zorder=3))
        ax_side.text(0.06, 0.036, f"爆多 {fmt_usd(liq_l)} ({rl_pct:.0f}%)", color="#38bdf8", fontsize=7.8, va="center")
        ax_side.text(0.94, 0.036, f"爆空 {fmt_usd(liq_s)} ({rs_pct:.0f}%)", color="#f97316", fontsize=7.8, va="center", ha="right")
    else:
        ax_side.text(0.06, 0.055, "当前小币种暂无 24h 全网实爆流", color=TEXT_DIM, fontsize=7.8, va="center")

    # Footer
    fig.text(
        0.028, 0.022,
        f"NemoBot Liquidation Terminal  •  主行情: {ex_label}  |  实爆流: MarginPad 12所聚合  |  最大杠杆建模上限: {bundle.get('max_leverage', 25)}x（清算热力为模型估算，仅供参考）",
        color=TEXT_DIM, fontsize=8.0, va="center", ha="left",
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
    """End-to-end fetcher + modeler + renderer returning chart path, text summary, and structured payload."""
    api_key = _get_coinglass_api_key(plugin_config)

    # Fetch MarginPad 12-exchange real 24h liquidation feed in parallel
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f_mp = pool.submit(_fetch_marginpad_telemetry, symbol)

        cg_data = fetch_coinglass_v4_heatmap(symbol, range_key, api_key, target_exchange) if api_key else None
        bundle = None
        errors = []
        if cg_data is not None:
            bundle = cg_data
        else:
            order = [target_exchange] if target_exchange else ["binance", "gate", "okx"]
            fetchers = {
                "binance": _fetch_binance_bundle,
                "gate": _fetch_gate_bundle,
                "okx": _fetch_okx_bundle,
            }
            for ex in order:
                fn = fetchers.get(ex)
                if not fn:
                    continue
                try:
                    bundle = fn(symbol, range_key)
                    break
                except Exception as e:
                    errors.append(f"{ex}: {e}")

        marginpad = f_mp.result()

    if bundle is None:
        raise ValueError(f"未能获取 {symbol} 的合约行情与清算数据（{'; '.join(errors)}）")

    if bundle.get("source_mode") == "coinglass_v4":
        model = _analyze_coinglass_grid(bundle)
    else:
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

    fr = bundle.get("funding_rate")
    fr_part = f" | 费率: {fr * 100:+.4f}%" if fr is not None else ""
    oi_part = f"OI: {fmt_usd(bundle['oi_usd'])}" if bundle.get("oi_usd") else ""
    liq_part = f" | 24h实爆: 多{fmt_usd(liq_l)} / 空{fmt_usd(liq_s)}" if (liq_l + liq_s) > 0 else ""

    summary = (
        f"🔥【{symbol} 清算热力图 ({range_key.upper()})】现价: {fmt_price(curr)} USDT ({bundle['exchange_label']})\n"
        f"• 上方空单磁吸: {s_txt}\n"
        f"• 下方多单磁吸: {l_txt}\n"
        f"• {oi_part}{fr_part}{liq_part}"
    ).strip()

    payload = {
        "symbol": symbol,
        "range": range_key,
        "exchange": bundle.get("exchange_label"),
        "price": curr,
        "oi_usd": bundle.get("oi_usd"),
        "funding_rate": bundle.get("funding_rate"),
        "ls_ratio": bundle.get("ls_ratio"),
        "top_ls_ratio": bundle.get("top_ls_ratio"),
        "short_clusters": model["short_clusters"],
        "long_clusters": model["long_clusters"],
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
