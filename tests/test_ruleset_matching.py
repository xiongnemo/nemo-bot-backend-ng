import unittest
from unittest.mock import MagicMock
from core.types import IngestMessage
from routing.ruleset import Ruleset
from routing.router import Router


def _msg(text: str) -> IngestMessage:
    return IngestMessage(
        frontend="onebot",
        group_id="1001",
        group_name="test_group",
        user_id="888",
        user_name="tester",
        text=text,
        message_id="m1",
    )


class TestRulesetMatching(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ruleset = Ruleset()
        cls.ruleset.load_defaults()

    def test_space_required_commands_trigger_with_space(self):
        cases = [
            ("股票 600519", "sina_stock", "600519"),
            ("美股 AAPL", "yahoo_stock", "AAPL"),
            ("汇率 JPY", "currencies", "JPY"),
            ("银联汇率 AUD", "unionpay_card_fx", "AUD"),
            ("rmbfx AUD", "rmbfx", "AUD"),
            ("画线 BTC", "crypto_trend", "BTC"),
            ("币 ETH", "ticker", "ETH"),
            ("oaisearch 苹果发布会", "oaisearch", "苹果发布会"),
            ("/oaisearch AI", "oaisearch", "AI"),
            ("antsearch 苹果发布会", "antsearch", "苹果发布会"),
            ("/antsearch AI", "antsearch", "AI"),
            ("画图 一只橘猫", "image_gen", "一只橘猫"),
            ("/draw cyberpunk cat", "image_gen", "cyberpunk cat"),
            ("生图 赛博朋克城市", "image_gen", "赛博朋克城市"),
            ("改图 把背景换成雪山", "image_gen", "把背景换成雪山"),
            ("/汇率 JPY", "currencies", "JPY"),
            ("/画线 BTC 1h", "crypto_trend", "BTC 1h"),
            ("爆仓图 BTC", "liq_heatmap", "BTC"),
            ("清算图 MAGMA 3d", "liq_heatmap", "MAGMA 3d"),
            ("coinglass ETH 24h", "liq_heatmap", "ETH 24h"),
            ("/爆仓图 RITUAL", "liq_heatmap", "RITUAL"),
        ]
        for text, expected_plugin, expected_args in cases:
            m = self.ruleset.match(_msg(text))
            self.assertIsNotNone(m, f"Expected match for {text!r}")
            self.assertEqual(m.plugin, expected_plugin, f"text={text!r}")
            self.assertEqual(m.args, expected_args, f"text={text!r}")

    def test_no_false_trigger_without_space_or_bare_word(self):
        non_triggers = [
            "股票今天怎么又跌了",
            "股票",
            "美股还没大跌何谈底部",
            "美股",
            "汇率破4.4了",
            "汇率",
            "画线真准",
            "画线",
            "隧道效应",
            "隧道",
            "币圈完了",
            "币",
            "合约爆仓了",
            "合约",
            "搜索了一下没找到",
            "搜索",
            "oaisearch一下",
            "oaisearch",
            "antsearch一下",
            "antsearch",
            "画图好累啊",
            "画图",
            "生图效果真好",
            "生图",
            "改图太慢了",
            "改图",
            "爆仓图真好看",
            "爆仓图",
            "coinglass炸了",
            "银联卡好用吗",
            "银联",
            "天气真好啊",
            "好感度怎么算",
            "角色扮演",
            "取消掉了",
        ]
        for text in non_triggers:
            m = self.ruleset.match(_msg(text))
            self.assertIsNone(m, f"Expected NO match for {text!r}, got {m}")

    def test_explicit_slash_and_zero_arg_commands_still_work(self):
        for text, expected_plugin in [
            ("/画线", "crypto_trend"),
            ("/汇率", "currencies"),
            ("/股票", "sina_stock"),
            ("ping", "ping"),
            ("黄历", "cyber_daily"),
            ("好感度", "affinity"),
            ("天气", "weather"),
            ("天气 北京", "weather"),
            ("世界时间", "world_time"),
            ("/世界时间", "world_time"),
            ("world_time", "world_time"),
            ("世界时间 America/New_York", "world_time"),
            ("world_time UTC", "world_time"),
        ]:
            m = self.ruleset.match(_msg(text))
            self.assertIsNotNone(m, f"Expected match for {text!r}")
            self.assertEqual(m.plugin, expected_plugin, f"text={text!r}")
        self.assertIsNone(self.ruleset.match(_msg("世界时间是什么")))


class TestRouterWakeWords(unittest.TestCase):
    def setUp(self):
        self.ruleset = Ruleset()
        self.state_store = MagicMock()
        self.state_store.get_alias.return_value = None
        self.router = Router(
            ruleset=self.ruleset,
            state_store=self.state_store,
            bot_names=["nemo"],
            trigger_prefixes=["nemonemo", "@nemo"],
        )

    def test_literal_at_nemo_wakes_agent(self):
        for text, expected_query in [
            ("@nemo 你好", "你好"),
            ("@Nemo 帮我查一下", "帮我查一下"),
            ("@NEMO，今天天气", "，今天天气"),
            ("帮我查一下 @nemo", "帮我查一下"),
            ("@nemo", ""),
            ("nemonemo 测一下", "测一下"),
            ("帮我查一下 nemonemo", "帮我查一下"),
            ("今天nemonemo帮我看下", "今天帮我看下"),
            ("问一下 nemonemo 怎么回事", "问一下 怎么回事"),
            ("帮我看下nemonemo！", "帮我看下！"),
            ("NEMONEMO", ""),
        ]:
            res = self.router.route(_msg(text))
            self.assertEqual(res.mode, "agent", f"text={text!r}")
            self.assertEqual(res.query, expected_query, f"text={text!r}")

    def test_at_nemo_boundaries_no_false_positive(self):
        for text in [
            "test@nemo.com",
            "@nemo123 你好",
            "@nemo_bot 你好",
            "my_nemonemo_test 你好",
            "anemonemone",
            "nemonemo123 你好",
            "hello world",
        ]:
            res = self.router.route(_msg(text))
            self.assertEqual(res.mode, "silent", f"Expected silent for {text!r}, got {res}")


if __name__ == "__main__":
    unittest.main()
