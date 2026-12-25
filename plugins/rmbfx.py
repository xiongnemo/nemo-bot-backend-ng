import logging
import traceback
import requests
from bs4 import BeautifulSoup

from core.message import Message
from utilities import generic_exception_handler

logger = logging.getLogger(__name__)

URL = "https://www.kylc.com/bank/rmbfx.html"

CURRENCY_MAP = {
    # 常用币种及其中英文别名
    "美元": "USD", "USD": "USD", "美金": "USD", "刀": "USD",
    "港币": "HKD", "HKD": "HKD", "港元": "HKD",
    "澳门元": "MOP", "MOP": "MOP", "葡币": "MOP", "澳门币": "MOP",
    "欧元": "EUR", "EUR": "EUR",
    "英镑": "GBP", "GBP": "GBP", "镑": "GBP",
    "日元": "JPY", "JPY": "JPY", "日币": "JPY",
    "澳大利亚元": "AUD", "AUD": "AUD", "澳元": "AUD", "澳币": "AUD",
    "加拿大元": "CAD", "CAD": "CAD", "加元": "CAD", "加币": "CAD",
    "新西兰元": "NZD", "NZD": "NZD", "纽元": "NZD", "纽币": "NZD",
    "新加坡元": "SGD", "SGD": "SGD", "新币": "SGD", "坡币": "SGD",
    "瑞士法郎": "CHF", "CHF": "CHF", "瑞郎": "CHF",
    "韩元": "KRW", "KRW": "KRW", "韩国元": "KRW", "韩币": "KRW",
    "泰国铢": "THB", "THB": "THB", "泰铢": "THB",
    "新台币": "TWD", "TWD": "TWD", "台币": "TWD",
    "卢布": "RUB", "RUB": "RUB", "俄罗斯卢布": "RUB",
    "马来西亚元": "MYR", "MYR": "MYR", "马币": "MYR", "林吉特": "MYR",
    "南非兰特": "ZAR", "ZAR": "ZAR", "兰特": "ZAR",
    "瑞典克朗": "SEK", "SEK": "SEK",
    "丹麦克朗": "DKK", "DKK": "DKK",
    "挪威克朗": "NOK", "NOK": "NOK",
    "印尼卢比": "IDR", "IDR": "IDR",
    "阿联酋迪拉姆": "AED", "AED": "AED", "迪拉姆": "AED",
    "墨西哥比索": "MXN", "MXN": "MXN",
}

CURRENCY_NAMES = {
    "USD": "美元", "HKD": "港币", "MOP": "澳门元", "EUR": "欧元",
    "GBP": "英镑", "JPY": "日元", "AUD": "澳大利亚元", "CAD": "加拿大元",
    "NZD": "新西兰元", "SGD": "新加坡元", "CHF": "瑞士法郎", "KRW": "韩元",
    "THB": "泰铢", "TWD": "新台币", "RUB": "卢布", "MYR": "马来西亚林吉特",
    "ZAR": "南非兰特", "SEK": "瑞典克朗", "DKK": "丹麦克朗", "NOK": "挪威克朗",
    "IDR": "印尼卢比", "AED": "阿联酋迪拉姆", "MXN": "墨西哥比索",
}

_command = ["rmbfx", "银行汇率牌价", "外汇牌价"]
_require_space = True
_name = "银行结售汇钞牌价"
_man = """数据来源自 https://www.kylc.com/bank/rmbfx.html
用法: {0} [币种] [金额(可选)]
例如: {0} AUD 或 {0} 澳元 1000 或 {0} 500 USD
支持币种: 美元、澳元、欧元、日元、英镑、港币、加元、韩元、泰铢等"""

_tool_description = (
    "比较各大银行（工行、建行、中行、农行、招行、交行等）的外汇结售汇牌价，"
    "帮用户找到结汇/购汇的最优银行并换算所需人民币金额。"
    "参数(query)传入币种名称（中文或代码，如 'AUD', '澳元', 'USD', '日元'）及可选金额（如 'AUD 1000'）。"
    "如不传参，默认查美元。"
)
_enabled = 1


def workload(args: str) -> str:
    tokens = args.strip().split()
    if not tokens:
        target_code = "USD"
        amount = -1
    elif len(tokens) == 1:
        tok = tokens[0].upper()
        try:
            amt = float(tok)
            if amt <= 0:
                return "400: nemo: 金额必须大于 0"
            amount = round(amt, 2)
            target_code = "USD"
        except ValueError:
            target_code = CURRENCY_MAP.get(tok) or CURRENCY_MAP.get(tokens[0])
            if not target_code:
                supported = ", ".join(sorted(set(CURRENCY_NAMES.values())))
                return f"404: nemo: 未支持的币种 '{tokens[0]}'。支持币种：{supported}"
            amount = -1
    else:
        val1, val2 = tokens[0], tokens[1]
        amt1, amt2 = None, None
        try:
            f1 = float(val1)
            if f1 > 0:
                amt1 = f1
        except ValueError:
            pass
        try:
            f2 = float(val2)
            if f2 > 0:
                amt2 = f2
        except ValueError:
            pass

        if amt1 is not None and amt2 is None:
            amount = round(amt1, 2)
            cur_token = val2
        elif amt2 is not None and amt1 is None:
            amount = round(amt2, 2)
            cur_token = val1
        elif amt1 is not None and amt2 is not None:
            return "400: nemo: 参数格式有误，请输入币种与金额，例如：rmbfx AUD 1000"
        else:
            return "400: nemo: 金额必须是大于 0 的数字，例如：rmbfx AUD 1000"

        cur_token_upper = cur_token.upper()
        target_code = CURRENCY_MAP.get(cur_token_upper) or CURRENCY_MAP.get(cur_token)
        if not target_code:
            supported = ", ".join(sorted(set(CURRENCY_NAMES.values())))
            return f"404: nemo: 未支持的币种 '{cur_token}'。支持币种：{supported}"

    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        }
        r = requests.get(URL, headers=headers, timeout=15)
        if r.status_code != 200:
            return f"502: nemo: 远端牌价服务响应异常 (HTTP {r.status_code})"
    except Exception as e:
        logger.error(f"Failed to fetch rmbfx from {URL}: {e}")
        return f"502: nemo: 请求外汇牌价网站超时或网络错误: {e}"

    soup = BeautifulSoup(r.text, "html.parser")
    table = soup.select_one(f"table.show_{target_code.lower()}")
    if not table:
        return f"404: nemo: 远端网站未收录币种 '{target_code}' 的牌价数据"

    rows = []
    buy_cash_rate = None
    buy_cash_bank = None

    for tr in table.find_all("tr"):
        th = tr.find("th")
        if not th:
            continue
        label = th.get_text(strip=True)
        source_td = tr.find("td", class_="best-source-cell")
        rate_td = tr.find("td", class_="best-rate-cell")
        result_td = tr.find("td", class_="best-result-cell")

        if not (source_td and rate_td):
            continue

        bank = source_td.get_text(strip=True)

        rate_str = ""
        for child in rate_td.children:
            if child.name is None:
                t = child.strip()
                if t:
                    rate_str = t
                    break
        if not rate_str and rate_td.contents:
            rate_str = rate_td.contents[0].get_text(strip=True)

        res_calc = result_td.get_text(strip=True) if result_td else ""

        try:
            rate_float = float(rate_str)
        except ValueError:
            rate_float = None

        if "购钞" in label:
            buy_cash_rate = rate_float
            buy_cash_bank = bank
        elif "购汇" in label and buy_cash_rate is None:
            buy_cash_rate = rate_float
            buy_cash_bank = bank

        rows.append((label, bank, rate_str, res_calc))

    cn_name = CURRENCY_NAMES.get(target_code, target_code)
    lines = [f"【各大银行最优牌价（{target_code} / {cn_name}）】"]
    for label, bank, rate_str, res_calc in rows:
        calc_note = f" ({res_calc})" if res_calc else ""
        lines.append(f"• {label}: {bank} {rate_str}{calc_note}")

    rate_table = soup.find("table", id=f"bank_rate_{target_code.lower()}")
    if rate_table:
        major_names = {
            "中国银行": "中行", "中国工商银行": "工行", "中国农业银行": "农行",
            "中国建设银行": "建行", "招商银行": "招行", "交通银行": "交行"
        }
        major_lines = []
        for tr in rate_table.find_all("tr"):
            cells = [c.get_text(strip=True) for c in tr.find_all(["th", "td"])]
            if cells and cells[0] in major_names:
                b_name = major_names[cells[0]]
                sell_cash = cells[4] if len(cells) > 4 else "-"
                buy_fx = cells[1] if len(cells) > 1 else "-"
                major_lines.append(f"{b_name}: 购钞 {sell_cash} / 结汇 {buy_fx}")
        if major_lines:
            lines.append("\n【主流大行参考 (购钞/结汇)】")
            for i in range(0, len(major_lines), 2):
                lines.append(" | ".join(major_lines[i:i+2]))

    if buy_cash_rate:
        if amount <= 0:
            calc_amount = 10000 if target_code == "JPY" else 100
        else:
            calc_amount = amount
        total_cny = round(calc_amount * buy_cash_rate, 2)
        calc_amt_str = f"{calc_amount:g}" if isinstance(calc_amount, (int, float)) else str(calc_amount)
        lines.append(f"\nnemo: 购买 {calc_amt_str} {target_code} 现钞约需 {total_cny:,.2f} CNY（最优银行: {buy_cash_bank}，牌价 {buy_cash_rate}）")

    return "\n".join(lines)


@generic_exception_handler
def bot_execute(message: Message, config: dict):
    args = message.request.args.strip()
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

    args = " ".join(sys.argv[1:]) if len(sys.argv) > 1 else "AUD"
    msg = MockMessage(args)
    print(f"Testing with args: '{args}'")
    bot_execute(msg, {})
