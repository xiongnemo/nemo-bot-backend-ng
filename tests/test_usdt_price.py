import unittest
from unittest.mock import patch, MagicMock

from core.recording_message import RecordingMessage
from plugins.usdt_price import bot_execute, workload, calculate_premium


def make_test_msg(command: str, args: str) -> RecordingMessage:
    msg_dict = {
        "frontend": "onebot",
        "context": {
            "group_id": "1064595974",
            "user_id": "123456",
            "user_name": "trader",
            "message_id": "m1",
            "self_id": "bot",
            "ated": False,
            "frontend_system_info": {}
        },
        "request": {
            "command": command,
            "args": args,
            "imgs": [],
            "raw_message": f"{command} {args}".strip(),
            "reply_to": None,
            "message_id": "m1",
            "is_agent": False,
            "files": []
        }
    }
    return RecordingMessage(msg_dict)


class TestUsdtPricePlugin(unittest.TestCase):

    def test_calculate_premium(self):
        # Above benchmark (premium)
        self.assertIn("溢价 +1.00%", calculate_premium(6.868, 6.80))
        # Below benchmark (discount)
        self.assertIn("折价 -1.47%", calculate_premium(6.70, 6.80))
        # No benchmark
        self.assertEqual("", calculate_premium(6.80, None))
        self.assertEqual("", calculate_premium(6.80, 0))

    @patch("plugins.usdt_price.fetch_usd_cny_rate")
    @patch("plugins.usdt_price.fetch_binance_c2c")
    @patch("plugins.usdt_price.fetch_okx_c2c")
    def test_normal_quote_without_amount(self, mock_okx, mock_binance, mock_rate):
        mock_rate.return_value = 6.80
        mock_okx.return_value = (
            [{"price": "6.85", "quoteMinAmountPerOrder": "1000", "quoteMaxAmountPerOrder": "50000", "availableAmount": "10000", "nickName": "OK-Merchant"}],
            [{"price": "6.82", "quoteMinAmountPerOrder": "1000", "quoteMaxAmountPerOrder": "50000", "availableAmount": "10000", "nickName": "OK-Buyer"}]
        )
        mock_binance.return_value = (
            [{"adv": {"price": "6.84", "minSingleTransAmount": "500", "maxSingleTransAmount": "60000", "tradableQuantity": "15000"}, "advertiser": {"nickName": "BN-Merchant"}}],
            [{"adv": {"price": "6.81", "minSingleTransAmount": "500", "maxSingleTransAmount": "60000", "tradableQuantity": "15000"}, "advertiser": {"nickName": "BN-Buyer"}}]
        )

        msg = make_test_msg("U", "")
        bot_execute(msg, {})

        self.assertEqual(len(msg.outbox), 1)
        text = msg.outbox[0].text
        self.assertIn("C2C USDT 实时行情", text)
        self.assertIn("欧易 OKX C2C", text)
        self.assertIn("最低买入: 6.85 CNY", text)
        self.assertIn("最高卖出: 6.82 CNY", text)
        self.assertIn("币安 Binance C2C", text)
        self.assertIn("最低买入: 6.84 CNY", text)
        self.assertIn("最高卖出: 6.81 CNY", text)
        self.assertIn("汇率基准 (USD/CNY): 6.8000", text)

    @patch("plugins.usdt_price.fetch_usd_cny_rate")
    @patch("plugins.usdt_price.fetch_binance_c2c")
    @patch("plugins.usdt_price.fetch_okx_c2c")
    def test_quote_with_amount_matching(self, mock_okx, mock_binance, mock_rate):
        mock_rate.return_value = 6.80
        mock_okx.return_value = (
            [{"price": "6.85", "quoteMinAmountPerOrder": "1000", "quoteMaxAmountPerOrder": "50000", "availableAmount": "10000", "nickName": "OK-Shop"}],
            [{"price": "6.82", "quoteMinAmountPerOrder": "1000", "quoteMaxAmountPerOrder": "50000", "availableAmount": "10000", "nickName": "OK-Buyer"}]
        )
        mock_binance.return_value = (
            [{"adv": {"price": "6.84", "minSingleTransAmount": "500", "maxSingleTransAmount": "60000", "tradableQuantity": "15000"}, "advertiser": {"nickName": "BN-Shop"}}],
            [{"adv": {"price": "6.81", "minSingleTransAmount": "500", "maxSingleTransAmount": "60000", "tradableQuantity": "15000"}, "advertiser": {"nickName": "BN-Buyer"}}]
        )

        msg = make_test_msg("U", "1000")
        bot_execute(msg, {})

        self.assertEqual(len(msg.outbox), 1)
        text = msg.outbox[0].text
        self.assertIn("深度测算 (1000 USDT)", text)
        self.assertIn("买入 1000 USDT 需: 6,850.00 CNY (OK-Shop)", text)
        self.assertIn("出售 1000 USDT 可得: 6,820.00 CNY (OK-Buyer)", text)
        self.assertIn("买入 1000 USDT 需: 6,840.00 CNY (BN-Shop)", text)
        self.assertIn("出售 1000 USDT 可得: 6,810.00 CNY (BN-Buyer)", text)

    @patch("plugins.usdt_price.fetch_usd_cny_rate")
    @patch("plugins.usdt_price.fetch_binance_c2c")
    @patch("plugins.usdt_price.fetch_okx_c2c")
    def test_partial_exchange_failure_tolerance(self, mock_okx, mock_binance, mock_rate):
        mock_rate.return_value = None
        # Binance succeeds, OKX fails
        mock_okx.return_value = ([], [])
        mock_binance.return_value = (
            [{"adv": {"price": "6.84", "minSingleTransAmount": "500", "maxSingleTransAmount": "60000", "tradableQuantity": "15000"}, "advertiser": {"nickName": "BN-Shop"}}],
            []
        )

        msg = make_test_msg("u价", "")
        bot_execute(msg, {})

        self.assertEqual(len(msg.outbox), 1)
        text = msg.outbox[0].text
        self.assertIn("币安 Binance C2C", text)
        self.assertIn("最低买入: 6.84 CNY", text)
        self.assertIn("暂未获取到有效盘口数据", text)

    @patch("plugins.usdt_price.fetch_usd_cny_rate")
    @patch("plugins.usdt_price.fetch_binance_c2c")
    @patch("plugins.usdt_price.fetch_okx_c2c")
    def test_all_exchanges_failure(self, mock_okx, mock_binance, mock_rate):
        mock_rate.return_value = None
        mock_okx.return_value = ([], [])
        mock_binance.return_value = ([], [])

        msg = make_test_msg("usdt", "")
        bot_execute(msg, {})

        self.assertEqual(len(msg.outbox), 1)
        text = msg.outbox[0].text
        self.assertTrue(text.startswith("502: nemo: "))


if __name__ == "__main__":
    unittest.main()
