import unittest
from unittest.mock import patch, MagicMock

from plugins.rmbfx import workload, CURRENCY_MAP, CURRENCY_NAMES
from core.message import Message

MOCK_HTML = """
<html>
<body>
<div class="container">
<table class="table show_all bank-compare-summary-table show_aud">
  <caption>各类最优价按该类报价的最近日期比较</caption>
  <tr>
    <th class="best-label-cell" scope="row">结汇</th>
    <td class="best-source-cell">渤海</td>
    <td class="best-rate-cell">4.4328<br><small><time datetime="2026-11-21">2026-11-21</time></small></td>
    <td class="best-result-cell">1,000 AUD ≈ 4,432.80 元</td>
  </tr>
  <tr>
    <th class="best-label-cell" scope="row">结钞</th>
    <td class="best-source-cell">建行</td>
    <td class="best-rate-cell">4.4174<br><small><time datetime="2026-11-21">2026-11-21</time></small></td>
    <td class="best-result-cell">1,000 AUD ≈ 4,417.40 元</td>
  </tr>
  <tr>
    <th class="best-label-cell" scope="row">购汇</th>
    <td class="best-source-cell">农行</td>
    <td class="best-rate-cell">4.43121<br><small><time datetime="2026-11-21">2026-11-21</time></small></td>
    <td class="best-result-cell">1,000 元 ≈ 225.67 AUD</td>
  </tr>
  <tr>
    <th class="best-label-cell" scope="row">购钞</th>
    <td class="best-source-cell">农行</td>
    <td class="best-rate-cell">4.43121<br><small><time datetime="2026-11-21">2026-11-21</time></small></td>
    <td class="best-result-cell">1,000 元 ≈ 225.67 AUD</td>
  </tr>
</table>

<table id="bank_rate_aud" class="table">
  <tr><th>银行</th><th>买入价</th><th>买入价</th><th>卖出价</th><th>卖出价</th><th>日期</th></tr>
  <tr><th></th><th>现汇</th><th>现钞</th><th>现汇</th><th>现钞</th><th></th></tr>
  <tr><td>中国银行</td><td>4.4067</td><td>4.4067</td><td>4.4417</td><td>4.4417</td><td>2026-11-21</td></tr>
  <tr><td>中国农业银行</td><td>4.40029</td><td>4.40029</td><td>4.43121</td><td>4.43121</td><td>2026-11-21</td></tr>
</table>
</div>
</body>
</html>
"""


class TestRmbFx(unittest.TestCase):
    @patch("plugins.rmbfx.requests.get")
    def test_parse_aud_success(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = MOCK_HTML
        mock_get.return_value = mock_resp

        res = workload("AUD")
        self.assertIn("各大银行最优牌价（AUD / 澳大利亚元）", res)
        self.assertIn("结汇: 渤海 4.4328", res)
        self.assertIn("结钞: 建行 4.4174", res)
        self.assertIn("购汇: 农行 4.43121", res)
        self.assertIn("购钞: 农行 4.43121", res)
        self.assertIn("购买 100 AUD 现钞约需 443.12 CNY", res)
        self.assertIn("中行: 购钞 4.4417 / 结汇 4.4067", res)

    @patch("plugins.rmbfx.requests.get")
    def test_parse_with_amount_and_alias(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = MOCK_HTML
        mock_get.return_value = mock_resp

        res = workload("澳元 500")
        self.assertIn("购买 500 AUD 现钞约需 2,215.61 CNY", res)

        res2 = workload("500 澳元")
        self.assertIn("购买 500 AUD 现钞约需 2,215.61 CNY", res2)

    def test_invalid_args(self):
        res = workload("INVALID_CURRENCY")
        self.assertTrue(res.startswith("404: nemo: 未支持的币种"))

        res_neg = workload("AUD -100")
        self.assertTrue(res_neg.startswith("400: nemo:"))


if __name__ == "__main__":
    unittest.main()
