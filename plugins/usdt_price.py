import concurrent.futures
import logging
import re
import requests

from core.message import Message
from utilities import generic_exception_handler

logger = logging.getLogger(__name__)

_command = ["U", "u价", "usdt", "c2c"]
_name = "C2C USDT 价格行情（OKX / 币安）"
_man = """查询 OKX 与币安当前 C2C USDT 场外买入/卖出价格、汇率溢价率及深度测算。
用法:
  U                - 查看 OKX 与币安实时最低买入价、最高卖出价与买卖价差
  U <数量>         - 匹配盘口商家单笔限额，测算买入/出售 <数量> USDT 真实成交总额 (如: U 1000)
  usdt 500         - 测算 500 USDT 成交总额
"""
_tool_description = (
    "查询主流交易所（OKX 欧易、Binance 币安）的 USDT 场外 C2C 人民币(CNY)买入价、卖出价、"
    "美元官方汇率溢价率/折价率，以及指定交易数量的商家深度成交总额测算。"
    "参数(amount/query)可选，传入数字代表测算的 USDT 数量（例如 '1000'），不传则返回当前全盘实时行情。"
)
_enabled = 1


DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json",
}


def fetch_binance_c2c() -> tuple[list, list]:
    """Fetch Binance C2C advertisements for USDT/CNY."""
    url = "https://p2p.binance.com/bapi/c2c/v2/friendly/c2c/adv/search"
    headers = {
        **DEFAULT_HEADERS,
        "Content-Type": "application/json",
        "clienttype": "web",
    }

    def _fetch(trade_type: str) -> list:
        try:
            payload = {
                "asset": "USDT",
                "fiat": "CNY",
                "merchantCheck": False,
                "page": 1,
                "payTypes": [],
                "rows": 20,
                "tradeType": trade_type,
            }
            with requests.Session() as s:
                s.trust_env = False
                resp = s.post(url, json=payload, headers=headers, timeout=5)
            if resp.status_code == 200:
                data = resp.json()
                if data.get("data") and isinstance(data["data"], list):
                    return data["data"]
        except Exception as e:
            logger.warning("Failed to fetch Binance C2C (%s): %s", trade_type, e)
        return []

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        f_buy = executor.submit(_fetch, "BUY")
        f_sell = executor.submit(_fetch, "SELL")
        return f_buy.result(), f_sell.result()


def fetch_okx_c2c() -> tuple[list, list]:
    """Fetch OKX C2C advertisements for USDT/CNY."""
    url = "https://www.okx.com/v3/c2c/tradingOrders/books"

    def _fetch(side: str) -> list:
        try:
            resp = requests.get(
                url,
                params={"side": side, "baseCurrency": "usdt", "quoteCurrency": "cny", "userType": "all"},
                headers=DEFAULT_HEADERS,
                timeout=5,
            )
            if resp.status_code == 200:
                data = resp.json()
                items = data.get("data", {}).get(side, [])
                if isinstance(items, list):
                    return items
        except Exception as e:
            logger.warning("Failed to fetch OKX C2C (%s): %s", side, e)
        return []

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        # User BUY -> Merchants SELL (side='sell')
        # User SELL -> Merchants BUY (side='buy')
        f_buy = executor.submit(_fetch, "sell")
        f_sell = executor.submit(_fetch, "buy")
        return f_buy.result(), f_sell.result()


def fetch_usd_cny_rate() -> float | None:
    """Fetch official USD/CNY exchange rate reference from OKX market API."""
    try:
        resp = requests.get("https://www.okx.com/api/v5/market/exchange-rate", headers=DEFAULT_HEADERS, timeout=4)
        if resp.status_code == 200:
            data = resp.json()
            if data.get("code") == "0" and data.get("data"):
                rate = float(data["data"][0].get("usdCny", 0))
                if rate > 0:
                    return rate
    except Exception as e:
        logger.debug("Failed to fetch USD/CNY benchmark rate: %s", e)
    return None


def calculate_premium(price: float, benchmark: float | None) -> str:
    """Calculate premium or discount rate relative to benchmark USD/CNY."""
    if not benchmark or benchmark <= 0:
        return ""
    diff = (price - benchmark) / benchmark * 100
    sign = "+" if diff > 0 else ""
    label = "溢价" if diff >= 0 else "折价"
    return f" ({label} {sign}{diff:.2f}%)"


def format_exchange_c2c(
    title: str,
    buy_list: list,
    sell_list: list,
    amount: float | None,
    usd_cny: float | None,
    is_binance: bool = False,
) -> list[str]:
    """Format single exchange C2C section."""
    lines = [f"\n{title}"]
    if not buy_list and not sell_list:
        lines.append("  • 暂未获取到有效盘口数据")
        return lines

    # 1. Buy side (User buys USDT from merchants)
    if buy_list:
        if is_binance:
            best_buy = float(buy_list[0].get("adv", {}).get("price", 0))
        else:
            best_buy = float(buy_list[0].get("price", 0))

        p_str = calculate_premium(best_buy, usd_cny)
        lines.append(f"  • 最低买入: {best_buy:.2f} CNY{p_str}")

        if amount:
            matched_cny = None
            matched_nick = None
            for item in buy_list:
                if is_binance:
                    ad = item.get("adv", {})
                    p = float(ad.get("price", 0))
                    min_cny = float(ad.get("minSingleTransAmount") or 0)
                    max_cny = float(ad.get("maxSingleTransAmount") or float("inf"))
                    avail_u = float(ad.get("tradableQuantity") or float("inf"))
                    nick = item.get("advertiser", {}).get("nickName", "")
                else:
                    p = float(item.get("price", 0))
                    min_cny = float(item.get("quoteMinAmountPerOrder") or 0)
                    max_cny = float(item.get("quoteMaxAmountPerOrder") or float("inf"))
                    avail_u = float(item.get("availableAmount") or float("inf"))
                    nick = item.get("nickName", "")

                total_cny = amount * p
                if min_cny <= total_cny <= max_cny and avail_u >= amount:
                    matched_cny = total_cny
                    matched_nick = nick
                    break

            if matched_cny:
                merchant_label = f" ({matched_nick})" if matched_nick else ""
                lines.append(f"    ➔ 买入 {amount:g} USDT 需: {matched_cny:,.2f} CNY{merchant_label}")
            else:
                lines.append(f"    ➔ 买入 {amount:g} USDT 参考估算: {amount * best_buy:,.2f} CNY (单笔限额未匹配)")
    else:
        lines.append("  • 最低买入: 暂无在售订单")

    # 2. Sell side (User sells USDT to merchants)
    if sell_list:
        if is_binance:
            best_sell = float(sell_list[0].get("adv", {}).get("price", 0))
        else:
            best_sell = float(sell_list[0].get("price", 0))

        p_str = calculate_premium(best_sell, usd_cny)
        lines.append(f"  • 最高卖出: {best_sell:.2f} CNY{p_str}")

        if amount:
            matched_cny = None
            matched_nick = None
            for item in sell_list:
                if is_binance:
                    ad = item.get("adv", {})
                    p = float(ad.get("price", 0))
                    min_cny = float(ad.get("minSingleTransAmount") or 0)
                    max_cny = float(ad.get("maxSingleTransAmount") or float("inf"))
                    avail_u = float(ad.get("tradableQuantity") or float("inf"))
                    nick = item.get("advertiser", {}).get("nickName", "")
                else:
                    p = float(item.get("price", 0))
                    min_cny = float(item.get("quoteMinAmountPerOrder") or 0)
                    max_cny = float(item.get("quoteMaxAmountPerOrder") or float("inf"))
                    avail_u = float(item.get("availableAmount") or float("inf"))
                    nick = item.get("nickName", "")

                total_cny = amount * p
                if min_cny <= total_cny <= max_cny and avail_u >= amount:
                    matched_cny = total_cny
                    matched_nick = nick
                    break

            if matched_cny:
                merchant_label = f" ({matched_nick})" if matched_nick else ""
                lines.append(f"    ➔ 出售 {amount:g} USDT 可得: {matched_cny:,.2f} CNY{merchant_label}")
            else:
                lines.append(f"    ➔ 出售 {amount:g} USDT 参考估算: {amount * best_sell:,.2f} CNY (单笔限额未匹配)")
    else:
        lines.append("  • 最高卖出: 暂无收购订单")

    return lines


def workload(args: str = "") -> str:
    """Main workload to fetch and format C2C USDT data from OKX & Binance."""
    amount: float | None = None
    clean_args = (args or "").strip()
    if clean_args:
        # Extract first numeric value if user enters e.g. "1000", "1000u", "$500"
        m = re.search(r"(\d+(?:\.\d+)?)", clean_args)
        if m:
            try:
                parsed_val = float(m.group(1))
                if parsed_val > 0:
                    amount = parsed_val
            except ValueError:
                pass

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
        f_okx = executor.submit(fetch_okx_c2c)
        f_binance = executor.submit(fetch_binance_c2c)
        f_usd_cny = executor.submit(fetch_usd_cny_rate)

        ok_buy, ok_sell = f_okx.result()
        bn_buy, bn_sell = f_binance.result()
        usd_cny = f_usd_cny.result()

    if not ok_buy and not ok_sell and not bn_buy and not bn_sell:
        return "502: nemo: 无法连接至各大交易所 C2C 行情接口，请检查网络或稍后重试。"

    result_lines = []
    if amount:
        result_lines.append(f"💵 C2C USDT 实时行情 & 深度测算 ({amount:g} USDT)")
    else:
        result_lines.append("💵 C2C USDT 实时行情 (OKX / 币安)")

    # 1. OKX
    result_lines.extend(format_exchange_c2c("⚡ 欧易 OKX C2C:", ok_buy, ok_sell, amount, usd_cny, is_binance=False))

    # 2. Binance
    result_lines.extend(format_exchange_c2c("🏦 币安 Binance C2C:", bn_buy, bn_sell, amount, usd_cny, is_binance=True))

    # 3. Benchmark rate & tip
    if usd_cny:
        result_lines.append(f"\n📊 汇率基准 (USD/CNY): {usd_cny:.4f}")

    if not amount:
        result_lines.append("💡 发送 'U <数量>' 可计算真实买卖成交总价（如: U 1000）")

    return "\n".join(result_lines)


@generic_exception_handler
def bot_execute(message: Message, config: dict):
    args = message.request.args.strip() if message.request else ""
    result = workload(args)
    message.reply(result)


if __name__ == "__main__":
    import sys

    class MockRequest:
        def __init__(self, args):
            self.args = args

    class MockMessage:
        def __init__(self, args):
            self.request = MockRequest(args)
            self.replies = []

        def reply(self, text, **kwargs):
            print(f"[{__name__}] REPLY:\n{text}")
            self.replies.append(text)

    test_args = " ".join(sys.argv[1:])
    msg = MockMessage(test_args)
    bot_execute(msg, {})
