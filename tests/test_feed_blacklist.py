import unittest
import os
import tempfile
import sqlite3
from unittest.mock import MagicMock

from store.database import Database
from core.feed_service import FeedService
from core.message import Message, MessageContext
from agent.builtin_tools import (
    subscribe_channel_executor,
    set_subscription_blacklist_executor,
    list_my_subscriptions_executor,
)
from runtime import context

class TestFeedBlacklist(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".sqlite")
        self.tmp.close()
        self.db = Database(self.tmp.name)
        context.db = self.db

        self.sender = MagicMock()
        self.feed_service = FeedService(self.db, self.sender)

        # Create test channel with gatekeeper bypassed (enable_gatekeeper=0) for easy broadcast testing
        conn = self.db.get_conn()
        conn.execute("INSERT INTO channels (name, description, enable_gatekeeper) VALUES ('crypto_news', 'Test Channel', 0)")
        conn.commit()

    def tearDown(self):
        self.db.close()
        if os.path.exists(self.tmp.name):
            try:
                os.remove(self.tmp.name)
            except Exception:
                pass

    def test_subscribe_and_manage_blacklist(self):
        msg = Message({
            "frontend": "onebot",
            "context": {"group_id": "1001", "user_id": "888"},
            "request": {"command": "", "args": "", "is_agent": True}
        })

        # 1. Subscribe with keywords and blacklist
        res = subscribe_channel_executor({
            "channel_name": "crypto_news",
            "keywords": "btc,eth",
            "blacklist_keywords": "airdrop,rugpull"
        }, msg)
        self.assertIn("成功订阅", res.get("result", ""))
        self.assertIn("airdrop,rugpull", res.get("result", ""))

        # 2. Check list_my_subscriptions
        res_list = list_my_subscriptions_executor({}, msg)
        self.assertIn("白名单关键词: [btc,eth]", res_list.get("result", ""))
        self.assertIn("黑名单过滤词: [airdrop,rugpull]", res_list.get("result", ""))

        # 3. Update blacklist using set_subscription_blacklist
        res_bl = set_subscription_blacklist_executor({
            "channel_name": "crypto_news",
            "blacklist_keywords": "scam,phishing"
        }, msg)
        self.assertIn("成功", res_bl.get("result", ""))

        res_list2 = list_my_subscriptions_executor({}, msg)
        self.assertIn("黑名单过滤词: [scam,phishing]", res_list2.get("result", ""))

        # 4. Clear blacklist
        res_clear = set_subscription_blacklist_executor({
            "channel_name": "crypto_news",
            "blacklist_keywords": "clear"
        }, msg)
        self.assertIn("清空", res_clear.get("result", ""))

        res_list3 = list_my_subscriptions_executor({}, msg)
        self.assertIn("黑名单过滤词: [无]", res_list3.get("result", ""))

    def test_feed_filtering_with_blacklist(self):
        conn = self.db.get_conn()
        # Group 1: Whitelist btc, eth; Blacklist: airdrop, meme
        conn.execute(
            "INSERT INTO subscriptions (channel_name, target_group, keywords, blacklist_keywords) VALUES (?, ?, ?, ?)",
            ("crypto_news", "onebot:1001", "btc,eth", "airdrop,meme")
        )
        # Group 2: Whitelist all (*); Blacklist: scam
        conn.execute(
            "INSERT INTO subscriptions (channel_name, target_group, keywords, blacklist_keywords) VALUES (?, ?, ?, ?)",
            ("crypto_news", "onebot:1002", "*", "scam")
        )
        conn.commit()

        # Case 1: Matches BTC, no blacklist words -> Group 1 & Group 2 should both receive it
        feed1 = {
            "channel_name": "crypto_news",
            "title": "BTC Breaks New All-Time High",
            "content": "Bitcoin surged past $100,000 in heavy volume.",
            "original_time": 1700000000
        }
        ok, text, code = self.feed_service.handle_incoming_feed(feed1)
        self.assertTrue(ok)
        self.assertEqual(code, 200)

        # Give broadcast thread a moment
        import time
        time.sleep(0.1)
        # Verify sender was called for both groups
        self.assertEqual(self.sender.send_text.call_count, 2)
        sent_groups = {call.args[0]["context"]["group_id"] for call in self.sender.send_text.call_args_list}
        self.assertEqual(sent_groups, {"1001", "1002"})

        self.sender.reset_mock()

        # Case 2: Matches ETH, but contains 'airdrop' -> Group 1 should DROP it, Group 2 should RECEIVE it
        feed2 = {
            "channel_name": "crypto_news",
            "title": "ETH Layer2 Project Launches Huge Airdrop",
            "content": "Claim your free tokens on Ethereum.",
            "original_time": 1700000010
        }
        ok, text, code = self.feed_service.handle_incoming_feed(feed2)
        self.assertTrue(ok)
        time.sleep(0.1)

        self.assertEqual(self.sender.send_text.call_count, 1)
        sent_group = self.sender.send_text.call_args_list[0].args[0]["context"]["group_id"]
        self.assertEqual(sent_group, "1002")

        self.sender.reset_mock()

        # Case 3: Matches all (*), but contains 'scam' -> Group 2 should DROP it, Group 1 doesn't match Solana -> 0 received
        feed3 = {
            "channel_name": "crypto_news",
            "title": "Solana Fake Token Scam Alert",
            "content": "Users warned against malicious contract.",
            "original_time": 1700000020
        }
        ok, text, code = self.feed_service.handle_incoming_feed(feed3)
        self.assertTrue(ok)
        time.sleep(0.1)

        self.assertEqual(self.sender.send_text.call_count, 0)

    def test_wildcard_blacklist_and_whitelist(self):
        conn = self.db.get_conn()
        # Group 3: Whitelist "现货黄金,现货白银"; Blacklist wildcard "技术*Pro,期货*追踪"
        conn.execute(
            "INSERT INTO subscriptions (channel_name, target_group, keywords, blacklist_keywords) VALUES (?, ?, ?, ?)",
            ("crypto_news", "onebot:1003", "现货黄金,现货白银", "技术*Pro,期货*追踪")
        )
        # Group 4: Whitelist wildcard "黄金*突破"; No blacklist
        conn.execute(
            "INSERT INTO subscriptions (channel_name, target_group, keywords, blacklist_keywords) VALUES (?, ?, ?, ?)",
            ("crypto_news", "onebot:1004", "黄金*突破", "")
        )
        conn.commit()

        import time
        self.sender.reset_mock()

        # Case 1: Title "技术刘Pro：现货黄金反弹", matches whitelist "现货黄金", but matches blacklist wildcard "技术*Pro" -> DROP
        feed1 = {
            "channel_name": "crypto_news",
            "title": "技术刘Pro：黄金空头欲推动行情再创日低",
            "content": "国际现货黄金反弹力度偏弱，初期看跌信号可能是...",
            "original_time": 1700000030
        }
        ok, text, code = self.feed_service.handle_incoming_feed(feed1)
        self.assertTrue(ok)
        time.sleep(0.1)
        # Group 1003 should drop due to 技术*Pro; Group 1004 doesn't match 黄金*突破 -> 0 sent
        self.assertEqual(self.sender.send_text.call_count, 0)

        # Case 2: Title "现货黄金突破历史新高", matches whitelist "现货黄金" (1003) and wildcard "黄金*突破" (1004) -> BOTH receive
        self.sender.reset_mock()
        feed2 = {
            "channel_name": "crypto_news",
            "title": "现货黄金强势拉升突破历史新高",
            "content": "现货黄金日内涨幅达3%，势头迅猛。",
            "original_time": 1700000040
        }
        ok, text, code = self.feed_service.handle_incoming_feed(feed2)
        self.assertTrue(ok)
        time.sleep(0.1)
        self.assertEqual(self.sender.send_text.call_count, 2)
        sent_groups = {call.args[0]["context"]["group_id"] for call in self.sender.send_text.call_args_list}
        self.assertEqual(sent_groups, {"1003", "1004"})

        # Case 3: Single-char wildcard '?' support:
        self.assertTrue(self.feed_service._match_keyword("技术?pro", "技术刘pro"))
        self.assertFalse(self.feed_service._match_keyword("技术?pro", "技术面分析pro"))
        self.assertTrue(self.feed_service._match_keyword("技术*pro", "技术面分析pro"))

if __name__ == "__main__":
    unittest.main()
