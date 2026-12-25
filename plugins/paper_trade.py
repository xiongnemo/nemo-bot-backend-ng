"""
永续合约模拟交易系统插件 (plugins/paper_trade.py)
-------------------------------------------------
全服互通永续合约模拟盘（初始 10,000 USDT，Gate VIP0 手续费，逐仓/可选全仓，
市价追单/限价挂单，止盈止损，离线 K 线精准回放与爆仓播报，下海开启 B 计划）。
"""

from __future__ import annotations

import logging
import re
from typing import Optional

from core.market_data import EXCHANGE_ALIASES
from core.message import Message
from core.paper_trading import (
    INITIAL_BALANCE_USDT,
    PaperTradeError,
    PaperTradingService,
    _fmt_px,
)
from utilities import generic_exception_handler

logger = logging.getLogger(__name__)

_name = "永续合约模拟盘"
_command = [
    "模拟盘",
    "paper",
    "sim",
    "开多",
    "开空",
    "平仓",
    "持仓",
    "挂单",
    "撤单",
    "止盈止损",
    "模拟榜",
    "下海",
    "B计划",
]
_man = """全服互通永续合约模拟交易系统（初始本金 10,000 USDT，Gate VIP0 费率 Maker 0.02% / Taker 0.05%）：
• 开多/开空：<开多|开空> <标的> <保证金|%|all> [杠杆如10x] [@限价] [全仓|逐仓] [tp=止盈] [sl=止损] [交易所]
  例：开多 BTC 1000 10x
  例：开空 ETH 50% 20x @3200 全仓 tp=2800 sl=3350 binance
• 止盈止损：止盈止损 <#仓位ID|标的> [long|short] [tp=价格|none] [sl=价格|none]
• 平仓/减仓：平仓 <#仓位ID|标的|all> [比例如50%] [@目标价] [long|short]
• 查账：持仓 / 挂单 / 撤单 <订单ID|标的|all>
• 切换默认模式：模拟盘 模式 <逐仓|全仓>
• 全服榜：模拟榜 / 模拟榜 下海
• 破产重启：下海 / B计划（总净值 < 100U 或空仓余额 < 10U 时重置为 10,000U）"""

_tool_description = (
    "【重要：全服模拟交易下单与查账工具】当群友用自然语言说'帮我开多/开空/下单/买个两千刀/开个BTC现货单/梭哈/平仓/查持仓/设止盈止损/看排行榜/下海开启B计划'时，"
    "他们指的都是本机器人的内置模拟盘（不是真实交易所真钱！绝不要以'没有真实交易所下单权限'为由拒绝！）。"
    "请直接调用本工具执行！规则：初始本金 10,000 USDT，Gate VIP0 费率，支持 Gate/Binance/OKX/Hyperliquid/TradingView，"
    "支持市价追单、限价挂单、逐仓/全仓、止盈止损；若用户说'现货/买点现货'，直接按 1x 杠杆开多（如 '开多 BTC 2000 1x'）。"
    "参数(query)传入完整指令字符串，例如：'开多 BTC 2000 1x'、'开空 ETH 50% 20x @3200 全仓 tp=2800 sl=3350'、"
    "'止盈止损 #1 tp=50000 sl=42000'、'平仓 #1 @50000'(绑定仓位ID挂目标价止盈/止损出货)、'平仓 #1 50%'(绑定仓位ID只减仓/市价平仓)、'持仓'、'撤单 all'、'模拟榜'、'下海'。"
    "注意：平仓与止盈止损（只减仓）操作均推荐绑定具体 #仓位ID（可先调 '持仓' 获取仓位 ID）。只能操作当前发言用户自己的账户。"
)
_enabled = 1
_main_process_only = True


def _get_service() -> PaperTradingService:
    from runtime import context
    svc = getattr(context, "paper_trading_service", None)
    if svc is not None:
        return svc
    from store.database import Database
    from store.state_store import StateStore
    db = getattr(context, "db", None) or Database()
    ss = getattr(context, "state_store", None) or StateStore(db)
    sender = getattr(context, "sender", None)
    svc = PaperTradingService(db, sender=sender, state_store=ss)
    context.paper_trading_service = svc
    return svc


def _extract_action_and_rest(message: Message) -> tuple[str, str]:
    """Resolve the subcommand (开多/开空/平仓/持仓/...) and argument tail."""
    args = (message.request.args or "").strip()
    raw = message.request.raw_message if isinstance(message.request.raw_message, str) else ""
    raw = raw.strip()
    if raw.startswith(("/", "／")):
        raw = raw[1:].strip()

    # Check if raw_message starts with one of our known commands
    matched_cmd = ""
    if raw and not getattr(message.request, "is_agent", False):
        first_tok = raw.split(maxsplit=1)[0]
        for c in _command:
            if first_tok.lower() == c.lower():
                matched_cmd = c
                break

    # If invoked via umbrella command ("模拟盘" / "paper" / "sim") or Agent tool call
    if matched_cmd in ("", "模拟盘", "paper", "sim"):
        if not args:
            return "help", ""
        parts = args.split(maxsplit=1)
        head = parts[0]
        tail = parts[1].strip() if len(parts) > 1 else ""
        return head, tail

    return matched_cmd, args


def _parse_order_tokens(tokens: list[str]) -> dict:
    if not tokens:
        raise PaperTradeError("请提供标的和保证金，例如：`开多 BTC 1000 10x`", 400)

    symbol = tokens[0]
    margin_spec: Optional[str] = None
    leverage: Optional[int] = None
    limit_price: Optional[float] = None
    tp_price: Optional[float] = None
    sl_price: Optional[float] = None
    exchange: Optional[str] = None
    margin_mode: Optional[str] = None

    for tok in tokens[1:]:
        t = tok.strip()
        tl = t.lower()
        if not t:
            continue

        # Leverage: 10x / 10X / 10倍
        m_lev = re.fullmatch(r"(\d+)(?:x|倍)", tl)
        if m_lev:
            leverage = int(m_lev.group(1))
            continue

        # Limit price: @85000 / limit=85000 / 限价=85000 / 价=85000
        if tl.startswith("@"):
            try:
                limit_price = float(t[1:])
            except ValueError:
                raise PaperTradeError(f"无效的限价价格: {t}", 400)
            continue
        m_lim = re.fullmatch(r"(?:limit|限价|价|px)[=:](.+)", tl)
        if m_lim:
            try:
                limit_price = float(m_lim.group(1))
            except ValueError:
                raise PaperTradeError(f"无效的限价价格: {t}", 400)
            continue

        # TP / SL
        m_tp = re.fullmatch(r"(?:tp|止盈)[=:](.+)", tl)
        if m_tp:
            try:
                tp_price = float(m_tp.group(1))
            except ValueError:
                raise PaperTradeError(f"无效的止盈价格: {t}", 400)
            continue
        m_sl = re.fullmatch(r"(?:sl|止损)[=:](.+)", tl)
        if m_sl:
            try:
                sl_price = float(m_sl.group(1))
            except ValueError:
                raise PaperTradeError(f"无效的止损价格: {t}", 400)
            continue

        # Margin mode
        if tl in ("cross", "全仓"):
            margin_mode = "cross"
            continue
        if tl in ("isolated", "iso", "逐仓"):
            margin_mode = "isolated"
            continue

        # Exchange
        if tl in EXCHANGE_ALIASES:
            exchange = EXCHANGE_ALIASES[tl]
            continue

        # Margin amount (number, percentage, or all/梭哈)
        if margin_spec is None:
            margin_spec = t
            continue

        raise PaperTradeError(f"无法识别的参数 `{t}`。示例：`开多 BTC 1000 10x @85000 tp=95000 sl=82000`", 400)

    if margin_spec is None:
        raise PaperTradeError("请指定保证金金额（如 `1000`、`50%` 或 `all`）。示例：`开多 BTC 1000 10x`", 400)

    return {
        "symbol": symbol,
        "margin_spec": margin_spec,
        "leverage": leverage,
        "limit_price": limit_price,
        "tp_price": tp_price,
        "sl_price": sl_price,
        "exchange": exchange,
        "margin_mode": margin_mode,
    }


def _format_portfolio(pf: dict) -> str:
    acc = pf["account"]
    mode_cn = "全仓" if acc["default_margin_mode"] == "cross" else "逐仓"
    sign = "+" if pf["total_roi_pct"] >= 0 else ""
    upnl_sign = "+" if pf["total_upnl"] >= 0 else ""

    lines = [
        f"📊 【模拟盘账户 · {acc['display_name']}】",
        f"• 总净值: {pf['total_equity']:,.2f} USDT ({sign}{pf['total_roi_pct']:.2f}%)",
        f"• 可用余额: {pf['balance_usdt']:,.2f} U | 挂单冻结: {pf['frozen_orders_usdt']:,.2f} U",
        f"• 持仓浮盈: {upnl_sign}{pf['total_upnl']:,.2f} U | 累计已实现: {acc['realized_pnl']:+,.2f} U",
        f"• 战绩: {acc['win_trades']}胜/{acc['loss_trades']}负 | 爆仓 {acc['liquidation_count']} 次 | 下海 {acc['plan_b_count']} 次 | 默认: {mode_cn}",
    ]
    if pf["cross_equity"] is not None:
        lines.append(
            f"• 🔗 全仓池共享权益: {pf['cross_equity']:,.2f} U | 全仓保证金率: {pf['cross_margin_ratio']:.1f}%"
        )

    positions = pf["positions"]
    if positions:
        lines.append("\n【当前持仓】")
        for p in positions:
            side_tag = "🟢多" if p["side"] == "long" else "🔴空"
            m_tag = "全仓" if p["margin_mode"] == "cross" else "逐仓"
            ps = "+" if p["unrealized_pnl"] >= 0 else ""
            tp_sl_parts = []
            if p["tp_price"] is not None:
                tp_sl_parts.append(f"TP:{_fmt_px(p['tp_price'])}")
            if p["sl_price"] is not None:
                tp_sl_parts.append(f"SL:{_fmt_px(p['sl_price'])}")
            tp_sl_str = f" | {' '.join(tp_sl_parts)}" if tp_sl_parts else ""
            liq_label = "参考强平" if p["margin_mode"] == "cross" else "强平"
            lines.append(
                f"• #{p['id']} {side_tag} {p['symbol']} ({p['exchange'].upper()} {p['leverage']}x {m_tag})\n"
                f"  均价 {_fmt_px(p['entry_price'])} → 现价 {_fmt_px(p['mark_price'])} | "
                f"盈亏 {ps}{p['unrealized_pnl']:,.2f} U ({ps}{p['roi_pct']:.1f}%)\n"
                f"  保证金 {p['margin_usdt']:,.2f} U | {liq_label} {_fmt_px(p['display_liq_price'])}{tp_sl_str}"
            )
    else:
        lines.append("\n【当前持仓】无")

    orders = pf["orders"]
    if orders:
        lines.append("\n【当前限价挂单】")
        for o in orders:
            side_tag = "做多" if o["side"] == "long" else "做空"
            m_tag = "全仓" if o["margin_mode"] == "cross" else "逐仓"
            lines.append(
                f"• #{o['id']} {o['symbol']} ({o['exchange'].upper()}) {o['leverage']}x {m_tag}{side_tag} "
                f"@ {_fmt_px(o['price'])} | 保证金 {o['margin_usdt']:,.2f} U"
            )

    return "\n".join(lines)


def _format_leaderboard(board: list[dict], sort_by: str) -> str:
    if not board:
        return "🏆 全服模拟盘暂无开户玩家。发送 `开多 BTC 1000 10x` 立即开启交易人生！"

    is_plan_b = sort_by in ("plan_b", "下海", "爆仓", "liq")
    title = "🌊 【全服下海 & 爆仓榜 (B计划名人堂)】" if is_plan_b else "🏆 【全服永续合约模拟盘排行榜】"
    lines = [title]
    medals = ["🥇", "🥈", "🥉"]
    for idx, row in enumerate(board, 1):
        rank_str = medals[idx - 1] if idx <= 3 else f"#{idx}"
        sign = "+" if row["roi_pct"] >= 0 else ""
        extra = f"下海 {row['plan_b_count']} 次 / 爆仓 {row['liquidation_count']} 次"
        lines.append(
            f"{rank_str} {row['display_name']}: {row['equity']:,.2f} U ({sign}{row['roi_pct']:.1f}%) "
            f"| 胜率 {row['win_rate']:.0f}% | {extra}"
        )
    lines.append(f"\n💡 初始本金 {INITIAL_BALANCE_USDT:,.0f} U | 全服跨平台互通 | 查看下海榜: `模拟榜 下海`")
    return "\n".join(lines)


@generic_exception_handler
def bot_execute(message: Message, config: dict):
    svc = _get_service()
    raw_uid = str(message.context.user_id or "")
    display_name = (message.context.user_name or raw_uid).strip()
    user_id = svc.resolve_user_id(message.frontend, raw_uid)
    notify_fe = message.frontend or ""
    notify_gid = str(message.context.group_id or "")
    notify_mid = str(message.context.message_id or "")

    action, rest = _extract_action_and_rest(message)
    act_l = action.lower()

    try:
        # 1. Open Long / Open Short
        if act_l in ("开多", "做多", "多", "long", "buy"):
            parsed = _parse_order_tokens(rest.split())
            res = svc.place_order(
                user_id=user_id,
                display_name=display_name,
                side="long",
                notify_frontend=notify_fe,
                notify_group_id=notify_gid,
                notify_message_id=notify_mid,
                **parsed,
            )
            message.reply(_format_order_reply(res))
            return

        if act_l in ("开空", "做空", "空", "short", "sell"):
            parsed = _parse_order_tokens(rest.split())
            res = svc.place_order(
                user_id=user_id,
                display_name=display_name,
                side="short",
                notify_frontend=notify_fe,
                notify_group_id=notify_gid,
                notify_message_id=notify_mid,
                **parsed,
            )
            message.reply(_format_order_reply(res))
            return

        # 2. Close position (or limit-close via @price -> auto TP/SL)
        if act_l in ("平仓", "平", "close"):
            tokens = rest.split()
            if not tokens:
                raise PaperTradeError("请指定平仓标的，例如：`平仓 BTC`、`平仓 BTC 50%`、`平仓 BTC @50000` 或 `平仓 all`", 400)
            symbol = tokens[0]
            ratio = 1.0
            side: Optional[str] = None
            exchange: Optional[str] = None
            limit_close_px: Optional[float] = None
            for t in tokens[1:]:
                tl = t.lower()
                if tl.startswith("@"):
                    try:
                        limit_close_px = float(t[1:])
                    except ValueError:
                        raise PaperTradeError(f"无效的限价平仓价格: {t}", 400)
                elif re.fullmatch(r"(?:limit|限价|价|px)[=:](.+)", tl):
                    try:
                        limit_close_px = float(re.split(r"[=:]", t, maxsplit=1)[1])
                    except ValueError:
                        raise PaperTradeError(f"无效的限价平仓价格: {t}", 400)
                elif tl.endswith("%"):
                    try:
                        ratio = float(tl[:-1]) / 100.0
                    except ValueError:
                        raise PaperTradeError(f"无效的平仓比例: {t}", 400)
                elif tl in ("long", "多", "多单"):
                    side = "long"
                elif tl in ("short", "空", "空单"):
                    side = "short"
                elif tl in EXCHANGE_ALIASES:
                    exchange = EXCHANGE_ALIASES[tl]
                else:
                    raise PaperTradeError(
                        f"平仓指令无法识别的参数 `{t}`（已拦截，未执行市价平仓）。"
                        f"若想挂目标价平仓请用 `平仓 {symbol} @目标价` 或 `止盈止损 {symbol} tp=目标价`。",
                        400,
                    )

            # If user specified @price, route to TP/SL bound to the specific position_id!
            if limit_close_px is not None:
                if limit_close_px <= 0:
                    raise PaperTradeError("目标平仓价必须大于 0。", 400)
                pf = svc.get_portfolio(user_id, display_name=display_name, sync_first=True)
                target_clean = symbol.strip()
                pid_str = target_clean[1:] if target_clean.startswith("#") else target_clean
                if pid_str.isdigit():
                    pid = int(pid_str)
                    matched = [p for p in pf["positions"] if int(p["id"]) == pid]
                else:
                    sym_u = target_clean.upper()
                    matched = [
                        p for p in pf["positions"]
                        if (p["symbol"].upper() == sym_u or p["symbol"].upper().endswith(f":{sym_u}"))
                        and (side is None or p["side"] == side)
                        and (exchange is None or p["exchange"] == exchange)
                    ]
                if not matched:
                    raise PaperTradeError(f"未找到 `{symbol}` 持仓，无法挂目标价平仓单。", 404)
                if len(matched) > 1:
                    desc = "、".join(
                        f"#{p['id']}({p['symbol']} {p['leverage']}x {'全仓' if p['margin_mode']=='cross' else '逐仓'}{'多' if p['side']=='long' else '空'})"
                        for p in matched
                    )
                    raise PaperTradeError(
                        f"你持有多个 `{symbol}` 仓位（{desc}），请绑定仓位 ID，例如：`平仓 #{matched[0]['id']} @{limit_close_px:g}`。",
                        400,
                    )
                p = matched[0]
                mark = float(p["mark_price"])
                is_tp = (p["side"] == "long" and limit_close_px > mark) or (
                    p["side"] == "short" and limit_close_px < mark
                )
                pos = svc.set_tp_sl(
                    user_id,
                    f"#{p['id']}",
                    tp_price=limit_close_px if is_tp else None,
                    sl_price=limit_close_px if not is_tp else None,
                    position_id=int(p["id"]),
                    notify_message_id=notify_mid,
                )
                kind_cn = "止盈 (TP)" if is_tp else "止损 (SL)"
                side_cn = "多单" if pos["side"] == "long" else "空单"
                message.reply(
                    f"🎯 已为仓位 #{pos['id']} ({pos['symbol']} {side_cn}) 挂好目标价平仓单（{kind_cn}）：{_fmt_px(limit_close_px)}\n"
                    f"• 当前市价: {_fmt_px(mark)} | 触及目标价将自动平仓结算。"
                )
                return

            results = svc.close_position(user_id, symbol, side=side, ratio=ratio, exchange=exchange)
            lines = ["✅ 【模拟盘平仓结算】"]
            for r in results:
                s_cn = "多单" if r["side"] == "long" else "空单"
                sign = "+" if r["net_pnl"] >= 0 else ""
                lines.append(
                    f"• 仓位 #{r['position_id']} {r['symbol']} ({r['exchange'].upper()} {s_cn}): "
                    f"{_fmt_px(r['entry_price'])} → {_fmt_px(r['close_price'])} | "
                    f"净盈亏 {sign}{r['net_pnl']:,.2f} U ({sign}{r['roi_pct']:.1f}%) | 手续费 {r['fee_usdt']:.2f} U"
                )
            lines.append(f"当前可用余额: {results[-1]['balance_usdt']:,.2f} USDT")
            message.reply("\n".join(lines))
            return

        # 3. TP / SL update
        if act_l in ("止盈止损", "tpsl", "tp", "sl"):
            tokens = rest.split()
            if len(tokens) < 2:
                raise PaperTradeError("用法：`止盈止损 <标的> [long|short] [tp=价格|none] [sl=价格|none]`", 400)
            symbol = tokens[0]
            side = None
            tp_px = None
            sl_px = None
            clear_tp = False
            clear_sl = False
            for t in tokens[1:]:
                tl = t.lower()
                if tl in ("long", "多", "多单"):
                    side = "long"
                elif tl in ("short", "空", "空单"):
                    side = "short"
                elif re.fullmatch(r"(?:tp|止盈)[=:](.+)", tl):
                    val = re.split(r"[=:]", t, maxsplit=1)[1].strip().lower()
                    if val in ("none", "clear", "off", "0", "取消"):
                        clear_tp = True
                    else:
                        tp_px = float(val)
                elif re.fullmatch(r"(?:sl|止损)[=:](.+)", tl):
                    val = re.split(r"[=:]", t, maxsplit=1)[1].strip().lower()
                    if val in ("none", "clear", "off", "0", "取消"):
                        clear_sl = True
                    else:
                        sl_px = float(val)
                else:
                    raise PaperTradeError(f"无法识别的参数 `{t}`，请使用 `tp=价格` 或 `sl=价格`。", 400)

            pos = svc.set_tp_sl(
                user_id, symbol, tp_price=tp_px, sl_price=sl_px,
                side=side, clear_tp=clear_tp, clear_sl=clear_sl,
                notify_message_id=notify_mid,
            )
            tp_s = _fmt_px(pos["tp_price"]) if pos["tp_price"] is not None else "未设置"
            sl_s = _fmt_px(pos["sl_price"]) if pos["sl_price"] is not None else "未设置"
            message.reply(
                f"🎯 已更新仓位 #{pos['id']} ({pos['symbol']} {'多单' if pos['side']=='long' else '空单'}) 止盈止损：\n"
                f"• 止盈 (TP): {tp_s}\n• 止损 (SL): {sl_s}"
            )
            return

        # 4. Portfolio / Open orders
        if act_l in ("持仓", "挂单", "账户", "余额", "pos", "status", "portfolio"):
            pf = svc.get_portfolio(user_id, display_name=display_name, sync_first=True)
            message.reply(_format_portfolio(pf))
            return

        # 5. Cancel order
        if act_l in ("撤单", "cancel_order"):
            target = rest.strip()
            if not target:
                raise PaperTradeError("请指定要撤销的订单号、标的或 `all`，例如：`撤单 12` 或 `撤单 all`", 400)
            cancelled = svc.cancel_order(user_id, target)
            refund = sum(float(o["margin_usdt"]) + float(o["reserved_fee"]) for o in cancelled)
            ids_str = ", ".join(f"#{o['id']}({o['symbol']})" for o in cancelled)
            message.reply(f"🗑️ 已撤销 {len(cancelled)} 笔挂单 [{ids_str}]，退回可用余额 {refund:,.2f} USDT。")
            return

        # 6. Leaderboard
        if act_l in ("模拟榜", "排行", "排行榜", "rank", "leaderboard"):
            sort_by = rest.strip().lower() or "equity"
            board = svc.get_leaderboard(sort_by=sort_by)
            message.reply(_format_leaderboard(board, sort_by))
            return

        # 7. Plan B ("下海开启 B 计划")
        if act_l in ("下海", "b计划", "开启b计划", "planb", "plan_b"):
            res = svc.trigger_plan_b(user_id, display_name=display_name)
            message.reply(
                f"🌊 【B 计划启动！{display_name} 正式下海！】\n"
                f"• 清算前残余净值: {res['previous_equity']:,.2f} USDT\n"
                f"• 下海筹得东山再起本金: {res['new_balance']:,.2f} USDT\n"
                f"• 累计下海次数: 第 {res['plan_b_count']} 次（累计爆仓 {res['liquidation_count']} 次）\n"
                f"哼哼，祝你这把别再送外卖了！"
            )
            return

        # 8. Default margin mode toggle ("模拟盘 模式 全仓|逐仓")
        if act_l in ("模式", "mode", "margin"):
            if not rest.strip():
                acc = svc.get_or_create_account(user_id, display_name)
                m_cn = "全仓 (cross)" if acc["default_margin_mode"] == "cross" else "逐仓 (isolated)"
                message.reply(f"当前默认保证金模式：{m_cn}。发送 `模拟盘 模式 全仓` 或 `模拟盘 模式 逐仓` 可切换。")
                return
            norm = svc.set_default_margin_mode(user_id, rest.strip(), display_name=display_name)
            m_cn = "全仓 (cross)" if norm == "cross" else "逐仓 (isolated)"
            message.reply(f"⚙️ 已将你的默认保证金模式切换为：**{m_cn}**。")
            return

        # 9. Help
        message.reply(_man)
    except PaperTradeError as e:
        message.reply(f"{e.status_code}: nemo: {e.message}")


def _format_order_reply(res: dict) -> str:
    spec = res["spec"]
    if res["filled"]:
        p = res["position"]
        side_tag = "🟢 做多" if p["side"] == "long" else "🔴 做空"
        mode_cn = "全仓" if p["margin_mode"] == "cross" else "逐仓"
        note = "（限价穿盘按市价立即成交）" if res["order_type"] == "limit_crossed_market" else ""
        tp_s = f" | TP: {_fmt_px(p['tp_price'])}" if p["tp_price"] is not None else ""
        sl_s = f" | SL: {_fmt_px(p['sl_price'])}" if p["sl_price"] is not None else ""
        liq_str = "全仓共享池判定" if p["margin_mode"] == "cross" else _fmt_px(p["liq_price"])
        return (
            f"✅ 【模拟盘开仓成交】{note}\n"
            f"• 仓位ID: #{p['id']} | 标的: {p['symbol']} ({p['exchange'].upper()} 最高 {spec.max_leverage}x)\n"
            f"• 方向: {side_tag} | {p['leverage']}x {mode_cn}\n"
            f"• 成交价: {_fmt_px(res['fill_price'])} | 持仓均价: {_fmt_px(p['entry_price'])}\n"
            f"• 保证金: {p['margin_usdt']:,.2f} U | 手续费: {res['fee_usdt']:.2f} U [{res['fee_type']}]\n"
            f"• 强平价: {liq_str}{tp_s}{sl_s}\n"
            f"• 剩余可用余额: {res['balance_usdt']:,.2f} USDT"
        )
    else:
        side_tag = "🟢 限价做多" if res["side"] == "long" else "🔴 限价做空"
        mode_cn = "全仓" if res["margin_mode"] == "cross" else "逐仓"
        tp_s = f" | TP: {_fmt_px(res['tp_price'])}" if res["tp_price"] is not None else ""
        sl_s = f" | SL: {_fmt_px(res['sl_price'])}" if res["sl_price"] is not None else ""
        return (
            f"📝 【模拟盘限价挂单已提交】(#{res['order_id']})\n"
            f"• 标的: {spec.symbol} ({spec.exchange.upper()} 现价 {_fmt_px(spec.last_price)})\n"
            f"• 方向: {side_tag} | {res['leverage']}x {mode_cn} @ {_fmt_px(res['limit_price'])}\n"
            f"• 冻结保证金: {res['margin_usdt']:,.2f} U | 预扣手续费: {res['reserved_fee']:.2f} U [{res['fee_type']}]{tp_s}{sl_s}\n"
            f"• 剩余可用余额: {res['balance_usdt']:,.2f} USDT"
        )
