import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent.builtin_tools import search_history_executor
from core.message import Message
from store.database import Database
from store.message_store import MessageStore


class TestChatHistorySearch(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.td.name, "test_chat_search.sqlite")
        self.db = Database(self.db_path)
        self.store = MessageStore(self.db)
        self.gid = "102023170"

        # Seed realistic group messages (Traditional nickname, renamed nickname, multi-token nickname, CJK text)
        self.store.ingest(
            frontend="onebot", group_id=self.gid, user_id="512065954",
            user_name="最憂鬱的嘉欣", text="老公。。。", message_id="m1", timestamp=1000.0,
        )
        self.store.ingest(
            frontend="onebot", group_id=self.gid, user_id="512065954",
            user_name="旧名片嘉欣", text="今天好困想吃草莓蛋糕", message_id="m2", timestamp=900.0,
        )
        self.store.ingest(
            frontend="onebot", group_id=self.gid, user_id="512065954",
            user_name="最憂鬱的嘉欣", text="", imgs=["http://img.test/a.jpg"], message_id="m3", timestamp=1050.0,
        )
        # Distractor with similar Simplified prefix ("最忧郁的嘉豪") — must NOT beat Traditional "最憂鬱的嘉欣"
        self.store.ingest(
            frontend="onebot", group_id=self.gid, user_id="865531792",
            user_name="最忧郁的嘉豪", text="我是嘉豪", message_id="m_distractor", timestamp=1060.0,
        )
        self.store.ingest(
            frontend="onebot", group_id=self.gid, user_id="3240295516",
            user_name="Python 3.16.0a1 on darwin 思维", text="拉蒂娜烤肉吃到自闭", message_id="m4", timestamp=1100.0,
        )

    def tearDown(self):
        self.db.close()
        self.td.cleanup()

    def _msg(self):
        return Message({
            "frontend": "onebot",
            "context": {"group_id": self.gid, "user_id": "1917740741", "user_name": "tester", "message_id": "m_cur"},
            "request": {"command": "", "args": "", "imgs": [], "raw_message": ""},
        })

    def test_duplicate_query_equals_user_returns_users_messages(self):
        # Exact failure seen in production logs: {'query': '最憂鬱的嘉欣', 'user': '最憂鬱的嘉欣'}
        rows = self.store.search(query="最憂鬱的嘉欣", user="最憂鬱的嘉欣", group_id=self.gid, limit=10)
        self.assertEqual(len(rows), 3)
        texts = [r["text"] for r in rows]
        self.assertIn("老公。。。", texts)
        # Also returns older message from before rename via unified user_id!
        self.assertIn("今天好困想吃草莓蛋糕", texts)

    def test_at_prefix_simplified_traditional_and_multitoken_user_matching(self):
        # Leading '@'
        rows_at = self.store.search(user="@最憂鬱的嘉欣", group_id=self.gid, limit=10)
        self.assertEqual(len(rows_at), 3)

        # Simplified Chinese query matching Traditional Chinese nickname (must NOT match distractor 嘉豪)
        rows_simp = self.store.search(user="最忧郁的嘉欣", group_id=self.gid, limit=10)
        self.assertEqual(len(rows_simp), 3)
        self.assertTrue(all(r["user_id"] == "512065954" for r in rows_simp))

        # Multi-token partial nickname ("Python 思维" -> "Python 3.16.0a1 on darwin 思维")
        rows_tok = self.store.search(user="Python 思维", group_id=self.gid, limit=10)
        self.assertEqual(len(rows_tok), 1)
        self.assertIn("烤肉", rows_tok[0]["text"])

    def test_cjk_substring_search_works_despite_fts5_unicode61(self):
        rows = self.store.search(query="烤肉", group_id=self.gid, limit=10)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["user_id"], "3240295516")

    def test_executor_formats_images_and_handles_name_variant_query_fallback(self):
        res = search_history_executor({"user": "最憂鬱的嘉欣", "query": "嘉欣", "limit": 10}, self._msg(), self.store)
        out = res["result"]
        self.assertIn("老公。。。", out)
        self.assertIn("[附图]", out)

        # Legitimate keyword miss gives helpful hint that user DOES exist
        res_miss = search_history_executor({"user": "最憂鬱的嘉欣", "query": "火箭发射", "limit": 10}, self._msg(), self.store)
        self.assertIn("将 query 留空", res_miss["result"])

    def test_runner_surfaces_at_mentioned_user_ids(self):
        from agent.runner import AgentRunner
        from agent.tool_registry import ToolRegistry
        from agent.tool_executor import ToolExecutor
        from nemollm.memory import ConversationMemory
        from store.conversation_store import ConversationStore
        from store.state_store import StateStore

        state = StateStore(self.db)
        conv = ConversationStore(self.db)
        reg = ToolRegistry()
        exe = ToolExecutor(reg, None, state, MagicMock())
        runner = AgentRunner(ConversationMemory(conv), state, reg, exe)

        captured_msgs = []
        fake_client = MagicMock()

        def _fake_chat(**kwargs):
            captured_msgs.extend(kwargs["messages"])
            return MagicMock(text="好的", tool_calls=[])

        fake_client.chat.side_effect = _fake_chat
        with patch("nemollm.registry.get_registry") as mock_get_reg:
            mock_reg = MagicMock()
            mock_reg.get_models.return_value = [(fake_client, "gpt-5.4")]
            mock_get_reg.return_value = mock_reg

            msg = Message({
                "frontend": "onebot",
                "context": {"group_id": self.gid, "user_id": "1917740741", "user_name": "好风", "message_id": "m_at", "self_id": "999999"},
                "request": {
                    "command": "",
                    "args": "画一下 @最憂鬱的嘉欣 的印象图",
                    "imgs": [],
                    "raw_message": [
                        {"type": "text", "data": {"text": "画一下 "}},
                        {"type": "at", "data": {"qq": "512065954", "name": "最憂鬱的嘉欣"}},
                        {"type": "at", "data": {"qq": "999999", "name": "nemo"}},
                        {"type": "text", "data": {"text": " 的印象图"}},
                    ],
                },
            })
            runner.run(msg, msg.request.args)

        last_user = captured_msgs[-1].content
        self.assertIn("最憂鬱的嘉欣 (ID: 512065954)", last_user)
        self.assertNotIn("999999", last_user)


if __name__ == "__main__":
    unittest.main()
