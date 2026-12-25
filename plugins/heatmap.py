"""
TradingView Market Heatmap (市场热力云图) Plugin
-------------------------------------------------
Fetches market-wide components (S&P 500, Nasdaq 100, Dow Jones, Crypto, A-Shares)
directly from TradingView's Scanner API and renders dark financial terminal-grade
treemap heatmaps (1920x1080) grouped by sector and sized by market capitalization.

Supports both direct invocation (`hm`, `heatmap`, `云图`) and delegation via `tv` (`tv hm`).
"""

import os
import re
import sys
import uuid
import time
import logging
import datetime
from typing import Optional, List, Dict, Any, Tuple

import numpy as np
import pandas as pd
import requests

import matplotlib
matplotlib.use("Agg")
matplotlib.rcParams['font.sans-serif'] = ['Microsoft YaHei', 'SimHei', 'PingFang SC', 'WenQuanYi Micro Hei', 'sans-serif']
matplotlib.rcParams['axes.unicode_minus'] = False
import matplotlib.pyplot as plt
import matplotlib.patches as patches

from core.message import Message
from utilities import generic_exception_handler

logger = logging.getLogger(__name__)

_name = "市场热力云图 (Market Heatmap)"
_command = ["heatmap", "hm", "云图", "热力图", "大盘云图"]
_man = """市场热力云图 (Market Heatmap):
基于 TradingView 原生数据源渲染标普500、纳斯达克100、全网主流加密货币与A股的暗黑板块热力树状图。
用法: hm [市场] [周期]
或者: tv hm [市场] [周期]

【支持市场】
- spx / 标普 / 美股 (默认) : 标普 500 指数全体成分股 (按 20 个大行业板块分类)
- ndx / 纳指 / 科技       : 纳斯达克 100 科技核心龙头
- dji / 道指             : 道琼斯 30 核心工业蓝筹
- crypto / 加密 / 币圈   : 全网市值前 60 主流代币
- cn / a股 / 大a         : A 股全市场核心龙头资产

【支持周期】
- 1d (默认，日内最新涨跌)
- 1w (近 1 周表现)
- 1m (近 1 月表现)

【常用示例】
  hm              (查看美股标普 500 今日板块热力云图)
  hm ndx          (查看纳斯达克 100 科技股热力图)
  hm crypto       (查看加密货币全网市值走势云图)
  hm spx 1w       (查看标普 500 周线级别板块表现)
  tv hm           (通过 tv 子指令同样可无缝调用)
"""
_tool_description = (
    "获取全球金融市场（美股标普500、纳斯达克100、道琼斯、全网加密货币、A股）的板块市值热力云图（Heatmap/Treemap）与宏观情绪摘要。\n"
    "支持传入 market ('spx', 'ndx', 'dji', 'crypto', 'cn') 与 timeframe ('1d', '1w', '1m')。\n"
    "返回高清暗黑板块树状图海报、全市场涨跌情绪统计（涨跌家数比、中位数）、板块强弱榜（领涨领跌行业）及核心权重龙头（Mag 7 / 头部代币）速报。"
)
_enabled = 1

# Sector Chinese Mapping
SECTOR_CN_MAP = {
    "Electronic Technology": "电子科技",
    "Technology Services": "科技服务/软件",
    "Finance": "金融银行",
    "Health Technology": "医疗制药",
    "Retail Trade": "商业零售",
    "Consumer Non-Durables": "必需消费",
    "Consumer Durables": "耐用消费",
    "Consumer Services": "消费服务",
    "Energy Minerals": "能源矿产",
    "Producer Manufacturing": "工业制造",
    "Utilities": "公用事业",
    "Transportation": "交通运输",
    "Commercial Services": "商业服务",
    "Process Industries": "加工制造",
    "Communications": "通信服务",
    "Non-Energy Minerals": "基础原材料",
    "Health Services": "医疗服务",
    "Distribution Services": "分销物流",
    "Industrial Services": "工业服务",
    "Miscellaneous": "综合其他",
}

# Core Market Aliases
MARKET_ALIASES = {
    "SPX": "SPX", "SP500": "SPX", "S&P": "SPX", "S&P500": "SPX", "标普": "SPX", "标普500": "SPX", "美股": "SPX",
    "NDX": "NDX", "NASDAQ": "NDX", "NASDAQ100": "NDX", "NAS100": "NDX", "纳指": "NDX", "纳斯达克": "NDX", "科技": "NDX",
    "DJI": "DJI", "DJIA": "DJI", "DOW": "DJI", "道指": "DJI", "道琼斯": "DJI",
    "CRYPTO": "CRYPTO", "COIN": "CRYPTO", "BTC": "CRYPTO", "币圈": "CRYPTO", "加密": "CRYPTO", "加密货币": "CRYPTO",
    "CN": "CN", "A": "CN", "A股": "CN", "大A": "CN", "沪深": "CN", "沪深300": "CN", "300": "CN", "CSI300": "CN", "中国": "CN"
}

# A-Share Name Cleaners & Shorteners
CN_NAME_ALIASES = {
    "寒武纪科技": "寒武纪",
    "盛美上海半导体": "盛美上海",
    "百利天恒药业": "百利天恒",
    "中微半导体设备": "中微公司",
    "上海硅产业集团": "沪硅产业",
    "华电新能源集团": "华电新能",
    "芯原微电子": "芯原微电",
    "阿特斯阳光电力": "阿特斯",
    "华润微电子": "华润微",
}

TIMEFRAME_MAP = {
    "1D": ("change", "1D"), "D": ("change", "1D"), "日": ("change", "1D"), "日线": ("change", "1D"), "今日": ("change", "1D"),
    "1W": ("Perf.W", "1W"), "W": ("Perf.W", "1W"), "周": ("Perf.W", "1W"), "周线": ("Perf.W", "1W"), "本周": ("Perf.W", "1W"),
    "1M": ("Perf.1M", "1M"), "M": ("Perf.1M", "1M"), "月": ("Perf.1M", "1M"), "月线": ("Perf.1M", "1M"), "本月": ("Perf.1M", "1M"),
}


# ==========================================
# Squarified Treemap Layout Algorithm
# ==========================================

def normalize_sizes(sizes: List[float], dx: float, dy: float) -> List[float]:
    """Normalize raw positive sizes so their sum equals dx * dy."""
    total = sum(s for s in sizes if s > 0)
    if total <= 0:
        return [0.0] * len(sizes)
    area = dx * dy
    return [max(0.0, s * area / total) for s in sizes]


def layout_strip(sizes: List[float], x: float, y: float, dx: float, dy: float) -> List[Dict[str, float]]:
    """Subdivide a strip along the shorter dimension."""
    out = []
    strip_area = sum(sizes)
    if strip_area <= 0:
        return [{'x': x, 'y': y, 'dx': 0.0, 'dy': 0.0} for _ in sizes]

    if dx >= dy:
        strip_w = strip_area / dy if dy > 0 else 0.0
        cur_y = y
        for s in sizes:
            h = s / strip_w if strip_w > 0 else 0.0
            out.append({'x': x, 'y': cur_y, 'dx': strip_w, 'dy': h})
            cur_y += h
    else:
        strip_h = strip_area / dx if dx > 0 else 0.0
        cur_x = x
        for s in sizes:
            w = s / strip_h if strip_h > 0 else 0.0
            out.append({'x': cur_x, 'y': y, 'dx': w, 'dy': strip_h})
            cur_x += w
    return out


def worst_ratio(sizes: List[float], w: float) -> float:
    """Calculate the worst aspect ratio among rectangles in a proposed strip."""
    if not sizes or w <= 0:
        return float('inf')
    s_sum = sum(sizes)
    if s_sum <= 0:
        return float('inf')
    max_s = max(sizes)
    min_s = min(sizes)
    if min_s <= 0:
        return float('inf')
    return max((w ** 2 * max_s) / (s_sum ** 2), (s_sum ** 2) / (w ** 2 * min_s))


def squarify(sizes: List[float], x: float, y: float, dx: float, dy: float) -> List[Dict[str, float]]:
    """Squarified treemap recursive layout (Bruls, Huizing, van Wijk)."""
    if not sizes:
        return []
    if len(sizes) == 1:
        return [{'x': x, 'y': y, 'dx': dx, 'dy': dy}]
    w = min(dx, dy)
    if w <= 0:
        return [{'x': x, 'y': y, 'dx': 0.0, 'dy': 0.0} for _ in sizes]

    row = [sizes[0]]
    for i in range(1, len(sizes)):
        curr_ratio = worst_ratio(row, w)
        new_row = row + [sizes[i]]
        new_ratio = worst_ratio(new_row, w)
        if new_ratio <= curr_ratio:
            row = new_row
        else:
            strip_rects = layout_strip(row, x, y, dx, dy)
            strip_area = sum(row)
            if dx >= dy:
                rem_x = x + (strip_area / dy)
                rem_y = y
                rem_dx = max(0.0, dx - (strip_area / dy))
                rem_dy = dy
            else:
                rem_x = x
                rem_y = y + (strip_area / dx)
                rem_dx = dx
                rem_dy = max(0.0, dy - (strip_area / dx))
            return strip_rects + squarify(sizes[i:], rem_x, rem_y, rem_dx, rem_dy)

    return layout_strip(row, x, y, dx, dy)


def get_heatmap_color(chp: float, color_scheme: str = "intl") -> str:
    """
    Heat gradient:
    - intl: Green Up, Red Down (国际主流: 绿涨红跌)
    - cn: Red Up, Green Down (中国 A 股: 红涨绿跌)
    """
    if pd.isna(chp) or chp is None:
        return "#2a2e39"

    if color_scheme == "cn":
        # China convention: Red Up, Green Down
        if chp >= 3.0:
            return "#f23645"  # Vibrant Bull Red
        elif chp >= 1.5:
            return "#b2282d"
        elif chp >= 0.5:
            return "#732529"
        elif chp >= 0.0:
            return "#42282a"
        elif chp > -0.5:
            return "#214a38"
        elif chp > -1.5:
            return "#1b5e43"
        elif chp > -3.0:
            return "#137356"
        else:
            return "#089981"  # Vibrant Bear Green
    else:
        # International convention: Green Up, Red Down
        if chp >= 3.0:
            return "#089981"  # Vibrant Bull Green
        elif chp >= 1.5:
            return "#137356"
        elif chp >= 0.5:
            return "#1b5e43"
        elif chp >= 0.0:
            return "#214a38"
        elif chp > -0.5:
            return "#42282a"
        elif chp > -1.5:
            return "#732529"
        elif chp > -3.0:
            return "#b2282d"
        else:
            return "#f23645"  # Vibrant Bear Red


# ==========================================
# Data Fetcher via TradingView Scanner
# ==========================================

def fetch_market_components(market: str, perf_col: str = "change") -> List[Dict[str, Any]]:
    """Fetch all component stocks/coins for a designated market from TradingView Scanner."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Origin": "https://www.tradingview.com",
        "Referer": "https://www.tradingview.com/",
    }

    if market == "SPX":
        url = "https://scanner.tradingview.com/america/scan"
        payload = {
            "symbols": {"symbolset": ["SYML:SP;SPX"]},
            "columns": ["name", "close", perf_col, "market_cap_basic", "sector", "description"],
            "sort": {"sortBy": "market_cap_basic", "sortOrder": "desc"},
            "range": [0, 505]
        }
    elif market == "NDX":
        url = "https://scanner.tradingview.com/america/scan"
        payload = {
            "symbols": {"symbolset": ["SYML:NASDAQ;NDX"]},
            "columns": ["name", "close", perf_col, "market_cap_basic", "sector", "description"],
            "sort": {"sortBy": "market_cap_basic", "sortOrder": "desc"},
            "range": [0, 105]
        }
    elif market == "DJI":
        url = "https://scanner.tradingview.com/america/scan"
        payload = {
            "symbols": {"symbolset": ["SYML:DJ;DJI"]},
            "columns": ["name", "close", perf_col, "market_cap_basic", "sector", "description"],
            "sort": {"sortBy": "market_cap_basic", "sortOrder": "desc"},
            "range": [0, 35]
        }
    elif market == "CRYPTO":
        url = "https://scanner.tradingview.com/coin/scan"
        payload = {
            "columns": ["name", "close", perf_col, "market_cap_calc", "description"],
            "sort": {"sortBy": "market_cap_calc", "sortOrder": "desc"},
            "range": [0, 65]
        }
    elif market == "CN":
        url = "https://scanner.tradingview.com/china/scan"
        payload = {
            "symbols": {"symbolset": ["SYML:SSE;000300"]},
            "columns": ["name", "close", perf_col, "market_cap_basic", "sector", "description"],
            "options": {"lang": "zh"},
            "sort": {"sortBy": "market_cap_basic", "sortOrder": "desc"},
            "range": [0, 305]
        }
    else:
        raise ValueError(f"不支持的市场标识: {market}")

    try:
        r = requests.post(url, json=payload, headers=headers, timeout=12)
        if r.status_code != 200:
            raise RuntimeError(f"TradingView Scanner 返回异常状态码 {r.status_code}: {r.text[:200]}")
        data = r.json().get("data", [])
    except Exception as e:
        logger.error("Failed to query TradingView Scanner for %s (%s): %s", market, perf_col, e)
        raise RuntimeError(f"未能从 TradingView Scanner 获取到 {market} 的成分数据: {e}")

    items = []
    for row in data:
        d = row.get("d", [])
        if not d or len(d) < 4:
            continue
        raw_sym = str(d[0])
        close_p = d[1]
        perf = d[2]
        cap = d[3]

        if cap is None or cap <= 0 or close_p is None:
            continue

        if market == "CRYPTO":
            # Strip trailing USD/USDT suffix only (avoid turning USDT into T or USDC into C)
            if raw_sym.endswith("USDT"):
                clean_sym = raw_sym[:-4]
            elif raw_sym.endswith("USD"):
                clean_sym = raw_sym[:-3]
            else:
                clean_sym = raw_sym
            sector = "Cryptocurrency"
            desc = d[4] if len(d) > 4 and d[4] else clean_sym
        elif market == "CN":
            # For A-shares, use Chinese description (e.g. 贵州茅台) as primary label
            raw_name = str(d[5]) if len(d) > 5 and d[5] else raw_sym
            clean_sym = raw_name.replace(" ", "")
            clean_sym = CN_NAME_ALIASES.get(clean_sym, clean_sym)
            sector = d[4] if len(d) > 4 and d[4] else "Other"
            desc = clean_sym
        else:
            clean_sym = raw_sym
            sector = d[4] if len(d) > 4 and d[4] else "Other"
            desc = d[5] if len(d) > 5 and d[5] else clean_sym

        items.append({
            "symbol": clean_sym,
            "close": float(close_p),
            "change": float(perf) if perf is not None else 0.0,
            "market_cap": float(cap),
            "sector": sector,
            "description": str(desc)
        })

    return items


# ==========================================
# Heatmap Chart Renderer & Typography
# ==========================================

def get_visual_width_units(s: str) -> float:
    """Estimate visual text width in font-size proportional units.
    Chinese / CJK ideographs count as ~1.8 ASCII characters in standard sans fonts.
    """
    return sum(1.8 if ord(c) > 127 else 0.95 for c in s)


def fit_font_size(text: str, max_w: float, max_h: float, max_fs: float = 24.0, min_fs: float = 6.0) -> float:
    """Calculate the maximum font size (in pt) that fits cleanly inside max_w x max_h."""
    units = max(get_visual_width_units(text), 1.0)
    fs_w = (max_w * 0.88) / units
    fs_h = max_h * 0.72
    return max(min(fs_w, fs_h, max_fs), min_fs)


def draw_cell_text(
    ax,
    cx: float,
    cy: float,
    bdx: float,
    bdy: float,
    symbol: str,
    p_str: str,
    chp_str: str,
    allow_price: bool = True
) -> None:
    """Clean, adaptive financial treemap typography that strictly eliminates overlaps and boundary overflow."""
    if bdx < 30 or bdy < 20:
        return  # Pure color tile; skip text to avoid clutter

    # 1. 3-line mode: Symbol + Price + Change% (for sufficiently spacious cells)
    if allow_price and bdy >= 68 and bdx >= 65:
        max_fs_sym = min(36.0, max(18.0, min(bdx, bdy) * 0.16))
        max_fs_p = min(18.0, max(11.5, min(bdx, bdy) * 0.08))
        max_fs_chp = min(20.0, max(12.5, min(bdx, bdy) * 0.09))

        fs_sym = fit_font_size(symbol, bdx, bdy * 0.32, max_fs=max_fs_sym, min_fs=8.0)
        fs_p = fit_font_size(p_str, bdx, bdy * 0.22, max_fs=max_fs_p, min_fs=6.5)
        fs_chp = fit_font_size(chp_str, bdx, bdy * 0.26, max_fs=max_fs_chp, min_fs=7.5)

        h_sym = fs_sym * 1.35
        h_p = fs_p * 1.35
        h_chp = fs_chp * 1.35
        line_pad = 4.0 if bdy >= 100 else 2.0
        total_h = h_sym + h_p + h_chp + (2 * line_pad)

        if total_h <= bdy * 0.90:
            y1 = cy - (total_h / 2) + (h_sym / 2)
            y2 = y1 + (h_sym / 2) + line_pad + (h_p / 2)
            y3 = y2 + (h_p / 2) + line_pad + (h_chp / 2)

            ax.text(cx, y1, symbol, color="#ffffff", fontweight="bold", fontsize=fs_sym, ha="center", va="center", zorder=5)
            ax.text(cx, y2, p_str, color="#d1d4dc", fontsize=fs_p, ha="center", va="center", zorder=5)
            ax.text(cx, y3, chp_str, color="#ffffff", fontweight="bold", fontsize=fs_chp, ha="center", va="center", zorder=5)
            return

    # 2. 2-line mode: Symbol + Change% (for medium cells)
    if bdy >= 36 and bdx >= 38:
        max_fs_sym = min(22.0, max(14.0, min(bdx, bdy) * 0.18))
        max_fs_chp = min(16.0, max(11.0, min(bdx, bdy) * 0.14))

        fs_sym = fit_font_size(symbol, bdx, bdy * 0.44, max_fs=max_fs_sym, min_fs=7.0)
        fs_chp = fit_font_size(chp_str, bdx, bdy * 0.38, max_fs=max_fs_chp, min_fs=6.5)

        h_sym = fs_sym * 1.35
        h_chp = fs_chp * 1.35
        line_pad = 2.0
        total_h = h_sym + h_chp + line_pad

        if total_h <= bdy * 0.90 and fs_sym >= 7.0:
            y1 = cy - (total_h / 2) + (h_sym / 2)
            y2 = y1 + (h_sym / 2) + line_pad + (h_chp / 2)

            ax.text(cx, y1, symbol, color="#ffffff", fontweight="bold", fontsize=fs_sym, ha="center", va="center", zorder=5)
            ax.text(cx, y2, chp_str, color="#ffffff", fontsize=fs_chp, ha="center", va="center", zorder=5)
            return

    # 3. 1-line mode: Symbol only or Change% only (for small cells)
    if bdy >= 20 and bdx >= 28:
        fs_sym = fit_font_size(symbol, bdx, bdy * 0.70, max_fs=11.0, min_fs=6.5)
        units_sym = get_visual_width_units(symbol)
        if (units_sym * fs_sym) <= bdx * 0.88 and fs_sym >= 6.5:
            ax.text(cx, cy, symbol, color="#ffffff", fontweight="bold", fontsize=fs_sym, ha="center", va="center", zorder=5)
        else:
            fs_chp = fit_font_size(chp_str, bdx, bdy * 0.70, max_fs=10.0, min_fs=6.5)
            units_chp = get_visual_width_units(chp_str)
            if (units_chp * fs_chp) <= bdx * 0.88 and fs_chp >= 6.5:
                ax.text(cx, cy, chp_str, color="#ffffff", fontsize=fs_chp, ha="center", va="center", zorder=5)


def render_heatmap_image(
    items: List[Dict[str, Any]],
    market_name: str,
    timeframe_label: str,
    save_path: str
) -> None:
    """Render a 1920x1080 dark financial treemap heatmap."""
    if not items:
        raise ValueError("没有可用于绘制热力云图的数据。")

    df = pd.DataFrame(items)
    is_sector_grouped = df['sector'].nunique() > 1 and market_name != "CRYPTO"

    WIDTH = 1920
    HEIGHT = 1080
    HEADER_BAR_H = 65

    fig = plt.figure(figsize=(19.2, 10.8), dpi=100, facecolor="#131722")
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_facecolor("#131722")
    ax.set_xlim(0, WIDTH)
    ax.set_ylim(HEIGHT, 0)  # Invert Y so 0,0 is top-left
    ax.axis("off")

    # 1. Top Header Banner
    color_scheme = "cn" if market_name == "沪深 300" else "intl"
    up_cnt = len(df[df['change'] > 0])
    dn_cnt = len(df[df['change'] < 0])
    flat_cnt = len(df[df['change'] == 0])
    med_chp = df['change'].median()
    med_str = f"{med_chp:+.2f}%" if not pd.isna(med_chp) else "0.00%"
    sign_color = "#089981" if med_chp > 0 else ("#f23645" if med_chp < 0 else "#787b86")

    title_main = f"TRADINGVIEW MARKET HEATMAP  •  {market_name} [{timeframe_label.upper()}]"
    ax.text(32, 28, title_main, color="#ffffff", fontsize=15, fontweight="bold", va="center")

    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    scheme_label = "红涨绿跌" if color_scheme == "cn" else "绿涨红跌"
    sentiment_str = f"上涨: {up_cnt}  |  下跌: {dn_cnt}  |  平盘: {flat_cnt}  |  中位数: {med_str} ({scheme_label})  •  {now_str}"
    ax.text(32, 48, sentiment_str, color="#d1d4dc", fontsize=10, va="center")

    # Subtle divider
    ax.plot([24, WIDTH - 24], [HEADER_BAR_H - 4, HEADER_BAR_H - 4], color="#2a2e39", linewidth=1.0)

    # 2. Treemap Area
    map_x = 16
    map_y = HEADER_BAR_H + 4
    map_w = WIDTH - 32
    map_h = HEIGHT - map_y - 16

    if is_sector_grouped:
        # Group by Sector
        sectors_cap = df.groupby('sector')['market_cap'].sum().sort_values(ascending=False)
        sec_names = list(sectors_cap.index)
        sec_caps = list(sectors_cap.values)

        norm_sec_sizes = normalize_sizes(sec_caps, map_w, map_h)
        sec_rects = squarify(norm_sec_sizes, map_x, map_y, map_w, map_h)

        for s_name, s_box in zip(sec_names, sec_rects):
            sx, sy, sdx, sdy = s_box['x'], s_box['y'], s_box['dx'], s_box['dy']
            if sdx < 8 or sdy < 8:
                continue

            sec_header_h = 22 if sdy > 70 and sdx > 70 else 0
            # Sector outer boundary
            rect_sec = patches.Rectangle(
                (sx, sy), sdx, sdy,
                linewidth=1.2, edgecolor="#2a2e39", facecolor="none", zorder=3
            )
            ax.add_patch(rect_sec)

            if sec_header_h > 0:
                cn_name = SECTOR_CN_MAP.get(s_name, s_name)
                if sdx >= 220:
                    banner_label = f"{s_name.upper()} ({cn_name})" if cn_name != s_name else s_name.upper()
                elif sdx >= 90:
                    banner_label = cn_name if cn_name != s_name else s_name.upper()
                else:
                    banner_label = ""

                if banner_label:
                    fs_sec = fit_font_size(banner_label, sdx - 12, 16, max_fs=8.5, min_fs=6.5)
                    if get_visual_width_units(banner_label) * fs_sec <= (sdx - 10):
                        ax.text(
                            sx + 6, sy + 11, banner_label,
                            fontsize=fs_sec, fontweight="bold", color="#787b86", va="center", zorder=4
                        )

            # Stocks within sector
            sub_df = df[df['sector'] == s_name].sort_values('market_cap', ascending=False)
            stk_items = sub_df.to_dict('records')
            stk_caps = [item['market_cap'] for item in stk_items]

            inner_x = sx + 2
            inner_y = sy + sec_header_h + 2
            inner_dx = max(0.0, sdx - 4)
            inner_dy = max(0.0, sdy - sec_header_h - 4)

            if inner_dx <= 4 or inner_dy <= 4:
                continue

            norm_stk_sizes = normalize_sizes(stk_caps, inner_dx, inner_dy)
            stk_rects = squarify(norm_stk_sizes, inner_x, inner_y, inner_dx, inner_dy)

            for stk, b_box in zip(stk_items, stk_rects):
                bx, by, bdx, bdy = b_box['x'], b_box['y'], b_box['dx'], b_box['dy']
                if bdx < 2 or bdy < 2:
                    continue
                color = get_heatmap_color(stk['change'], color_scheme=color_scheme)
                patch = patches.Rectangle(
                    (bx + 1, by + 1), max(0.0, bdx - 2), max(0.0, bdy - 2),
                    facecolor=color, edgecolor="#131722", linewidth=1.0, zorder=2
                )
                ax.add_patch(patch)

                p = stk.get('close', 0.0)
                if color_scheme == "cn":
                    p_str = f"¥{p:,.2f}"
                else:
                    p_str = f"${p:,.2f}" if p >= 1.0 else f"${p:.4f}"
                chp_str = f"{stk['change']:+.2f}%"
                cx = bx + bdx / 2
                cy = by + bdy / 2

                draw_cell_text(ax, cx, cy, bdx, bdy, stk['symbol'], p_str, chp_str, allow_price=True)

    else:
        # Flat layout (e.g. Crypto Coins)
        sorted_items = df.sort_values('market_cap', ascending=False).to_dict('records')
        caps = [item['market_cap'] for item in sorted_items]
        norm_sizes = normalize_sizes(caps, map_w, map_h)
        rects = squarify(norm_sizes, map_x, map_y, map_w, map_h)

        for stk, box in zip(sorted_items, rects):
            bx, by, bdx, bdy = box['x'], box['y'], box['dx'], box['dy']
            if bdx < 2 or bdy < 2:
                continue
            color = get_heatmap_color(stk['change'], color_scheme=color_scheme)
            patch = patches.Rectangle(
                (bx + 1, by + 1), max(0.0, bdx - 2), max(0.0, bdy - 2),
                facecolor=color, edgecolor="#131722", linewidth=1.2, zorder=2
            )
            ax.add_patch(patch)

            p = stk.get('close', 0.0)
            p_str = f"${p:,.2f}" if p >= 1.0 else f"${p:.4f}"
            chp_str = f"{stk['change']:+.2f}%"
            cx = bx + bdx / 2
            cy = by + bdy / 2

            draw_cell_text(ax, cx, cy, bdx, bdy, stk['symbol'], p_str, chp_str, allow_price=True)

    os.makedirs(os.path.dirname(os.path.abspath(save_path)), exist_ok=True)
    plt.savefig(save_path, dpi=120, facecolor="#131722", edgecolor="none")
    plt.close(fig)


# ==========================================
# Report Formatting
# ==========================================

def format_heatmap_report(
    items: List[Dict[str, Any]],
    market_name: str,
    timeframe_label: str
) -> Tuple[str, Dict[str, Any]]:
    """Format market sentiment summary, sector ranking, and bellwether snapshot."""
    df = pd.DataFrame(items)
    up_cnt = len(df[df['change'] > 0])
    dn_cnt = len(df[df['change'] < 0])
    flat_cnt = len(df[df['change'] == 0])
    med_chp = df['change'].median()
    avg_chp = df['change'].mean()
    med_sign = "+" if med_chp > 0 else ""

    lines = []
    lines.append(f"🗺️ TradingView 市场热力云图: {market_name} [{timeframe_label.upper()}]")

    is_cn = (market_name == "沪深 300")
    if is_cn:
        mood_emoji = "🔴 多数普涨" if med_chp >= 1.0 else ("🟢 明显承压" if med_chp <= -1.0 else "⚪ 窄幅震荡")
        lines.append(f"• 情绪状态: {mood_emoji} (中位数: {med_sign}{med_chp:.2f}% | 红涨绿跌)")
        lines.append(f"• 涨跌分布: 🔴 上涨 {up_cnt} 家  |  🟢 下跌 {dn_cnt} 家  |  ⚪ 平盘 {flat_cnt} 家")
    else:
        mood_emoji = "🟢 普遍普涨" if med_chp >= 1.0 else ("🔴 明显承压" if med_chp <= -1.0 else "⚪ 震荡分化")
        lines.append(f"• 情绪状态: {mood_emoji} (中位数: {med_sign}{med_chp:.2f}%)")
        lines.append(f"• 涨跌分布: 🟢 上涨 {up_cnt} 家  |  🔴 下跌 {dn_cnt} 家  |  ⚪ 平盘 {flat_cnt} 家")

    # Sector Breakdown if available
    sector_summary = {}
    if df['sector'].nunique() > 1 and market_name != "CRYPTO":
        sec_perf = df.groupby('sector')['change'].mean().sort_values(ascending=False)
        top_sectors = sec_perf.head(3)
        bot_sectors = sec_perf.tail(3)

        lines.append("")
        lines.append("【行业板块强弱榜】")
        top_str = "、".join([f"{SECTOR_CN_MAP.get(s, s)} ({v:+.2f}%)" for s, v in top_sectors.items()])
        bot_str = "、".join([f"{SECTOR_CN_MAP.get(s, s)} ({v:+.2f}%)" for s, v in bot_sectors.items()])
        top_emoji = "🔴" if is_cn else "🟢"
        bot_emoji = "🟢" if is_cn else "🔴"
        lines.append(f"• 领涨板块: {top_emoji} {top_str}")
        lines.append(f"• 领跌板块: {bot_emoji} {bot_str}")

        sector_summary = {s: round(float(v), 2) for s, v in sec_perf.items()}

    # Bellwether Spotlight
    bellwethers = []
    if market_name in ("标普 500", "纳斯达克 100"):
        mag7_syms = ["AAPL", "NVDA", "MSFT", "GOOGL", "AMZN", "META", "TSLA"]
        m7_df = df[df['symbol'].isin(mag7_syms)]
        if not m7_df.empty:
            lines.append("")
            lines.append("【科技七巨头 (Mag 7) 速览】")
            m7_lines = []
            for _, r in m7_df.iterrows():
                sign = "+" if r['change'] >= 0 else ""
                emoji = "🟢" if r['change'] >= 0 else "🔴"
                m7_lines.append(f"{r['symbol']}: ${r['close']:.2f} ({emoji} {sign}{r['change']:.2f}%)")
                bellwethers.append({"symbol": r['symbol'], "price": r['close'], "change": r['change']})
            lines.append(" • " + "  |  ".join(m7_lines[:4]))
            if len(m7_lines) > 4:
                lines.append(" • " + "  |  ".join(m7_lines[4:]))

    elif market_name == "沪深 300":
        a_core_syms = ["贵州茅台", "宁德时代", "工商银行", "中国平安", "比亚迪", "招商银行", "中国移动", "长江电力"]
        core_df = df[df['symbol'].isin(a_core_syms)]
        if not core_df.empty:
            lines.append("")
            lines.append("【核心权重龙头速览】")
            core_lines = []
            for _, r in core_df.iterrows():
                sign = "+" if r['change'] >= 0 else ""
                emoji = "🔴" if r['change'] >= 0 else "🟢"
                core_lines.append(f"{r['symbol']}: ¥{r['close']:.2f} ({emoji} {sign}{r['change']:.2f}%)")
                bellwethers.append({"symbol": r['symbol'], "price": r['close'], "change": r['change']})
            lines.append(" • " + "  |  ".join(core_lines[:4]))
            if len(core_lines) > 4:
                lines.append(" • " + "  |  ".join(core_lines[4:]))

    elif market_name == "加密货币":
        top_coins = df.head(5)
        lines.append("")
        lines.append("【头部主流代币速览】")
        coin_lines = []
        for _, r in top_coins.iterrows():
            sign = "+" if r['change'] >= 0 else ""
            emoji = "🟢" if r['change'] >= 0 else "🔴"
            p = r['close']
            p_str = f"${p:,.2f}" if p >= 1.0 else f"${p:.4f}"
            coin_lines.append(f"{r['symbol']}: {p_str} ({emoji} {sign}{r['change']:.2f}%)")
            bellwethers.append({"symbol": r['symbol'], "price": r['close'], "change": r['change']})
        lines.append(" • " + "  |  ".join(coin_lines[:3]))
        if len(coin_lines) > 3:
            lines.append(" • " + "  |  ".join(coin_lines[3:]))

    payload_stats = {
        "market": market_name,
        "timeframe": timeframe_label,
        "up_count": up_cnt,
        "down_count": dn_cnt,
        "flat_count": flat_cnt,
        "median_change": med_chp,
        "average_change": avg_chp,
        "sector_performance": sector_summary,
        "bellwethers": bellwethers
    }

    return "\n".join(lines), payload_stats


# ==========================================
# Main Bot Entrypoint
# ==========================================

@generic_exception_handler
def bot_execute(message: Message, config: dict):
    """
    Main entrypoint for TradingView Market Heatmap plugin.
    Compatible with Nemo-bot router and Agent tool registry.
    """
    raw_args = ""
    cmd = ""
    if hasattr(message, "request") and message.request is not None:
        raw_args = str(getattr(message.request, "args", "") or "").strip()
        cmd = str(getattr(message.request, "command", "") or "").strip().lower()
    elif hasattr(message, "text"):
        raw_text = str(getattr(message, "text", "") or "").strip()
        tokens_all = [t.strip() for t in re.split(r'[\s,，、;/／]+', raw_text) if t.strip()]
        if tokens_all and tokens_all[0].lower() in [c.lower() for c in _command]:
            raw_args = " ".join(tokens_all[1:]).strip()
            cmd = tokens_all[0].lower()
        else:
            raw_args = raw_text

    tokens = [t.strip() for t in re.split(r'[\s,，、;/／]+', raw_args) if t.strip()]

    # If invoked directly as "大盘云图" without args, default to A-Shares (沪深 300)
    # Otherwise default to S&P 500 (SPX)
    if not tokens and cmd in ("大盘云图",):
        target_market_token = "CN"
    else:
        target_market_token = "SPX"

    timeframe_token = "1D"

    for tok in tokens:
        tok_u = tok.upper()
        if tok_u in MARKET_ALIASES:
            target_market_token = MARKET_ALIASES[tok_u]
        elif tok_u in TIMEFRAME_MAP:
            timeframe_token = tok_u
        elif tok_u.startswith("1") or tok_u in ("W", "M", "D"):
            if tok_u in TIMEFRAME_MAP:
                timeframe_token = tok_u

    market_display_names = {
        "SPX": "标普 500",
        "NDX": "纳斯达克 100",
        "DJI": "道琼斯 30",
        "CRYPTO": "加密货币",
        "CN": "沪深 300"
    }
    market_title = market_display_names.get(target_market_token, target_market_token)
    perf_col, tf_label = TIMEFRAME_MAP.get(timeframe_token, ("change", "1D"))

    # 1. Fetch market components
    try:
        items = fetch_market_components(target_market_token, perf_col=perf_col)
    except Exception as e:
        logger.error("Failed to fetch heatmap data for %s: %s", target_market_token, e)
        message.reply(f"500: nemo: 获取市场云图数据失败: {e}")
        return

    if not items:
        message.reply(f"404: nemo: 未能获取到 {market_title} 的有效市场云图成分数据。")
        return

    # 2. Render Heatmap Image
    chart_dir = os.path.join(os.getcwd(), "data", "charts")
    os.makedirs(chart_dir, exist_ok=True)
    chart_filename = f"heatmap_{target_market_token.lower()}_{tf_label.lower()}_{uuid.uuid4().hex[:8]}.png"
    chart_filepath = os.path.join(chart_dir, chart_filename)

    try:
        render_heatmap_image(items, market_title, tf_label, chart_filepath)
    except Exception as e:
        logger.error("Failed to render heatmap image: %s", e)
        message.reply(f"500: nemo: 渲染市场热力云图失败: {e}")
        return

    # 3. Format Text Report
    text_report, report_stats = format_heatmap_report(items, market_title, tf_label)

    # 4. Agent Payload & Outbound Dispatch
    message.payload = {
        "market": target_market_token,
        "market_name": market_title,
        "timeframe": tf_label,
        "chart_local_path": os.path.abspath(chart_filepath) if os.path.exists(chart_filepath) else None,
        "stats": report_stats
    }

    if os.path.exists(chart_filepath):
        message.reply(text_report, photo_url=os.path.abspath(chart_filepath))
    else:
        message.reply(text_report)
