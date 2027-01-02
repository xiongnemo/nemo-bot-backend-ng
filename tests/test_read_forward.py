import json
import unittest
from unittest.mock import MagicMock, patch

from adapters import onebot as onebot_adapter
from classes.message_context import MessageContext
from core.recording_message import RecordingMessage
from plugins.read_forward import bot_execute


def _ctx(gid: str = "102023170", uid: str = "512065954", mid: str = "m1") -> MessageContext:
    return MessageContext({
        "group_id": gid,
        "user_id": uid,
        "user_name": "tester",
        "message_id": mid,
        "self_id": "1735920271",
    })


class TestReadForward(unittest.TestCase):
    @patch("adapters.onebot.requests.post")
    def test_onebot_get_forward_msg_recursive_collapse_and_image_priority(self, mock_post):
        outer_payload = {
            "status": "ok",
            "data": {
                "messages": [
                    {
                        "sender": {"nickname": "accm", "user_id": 1001},
                        "time": 1798812253,
                        "content": [{"type": "forward", "data": {"id": "nested_999"}}],
                    },
                    {
                        "sender": {"nickname": "accm", "user_id": 1001},
                        "time": 1798812254,
                        "content": [{"type": "text", "data": {"text": "有钱也太爽了吧"}}],
                    },
                    {
                        "sender": {"nickname": "海龟先生", "user_id": 1002},
                        "time": 1798812783,
                        "content": [{"type": "text", "data": {"text": "给你看几个不爽的"}}],
                    },
                    {
                        "sender": {"nickname": "海龟先生", "user_id": 1002},
                        "time": 1798812792,
                        "content": [{"type": "image", "data": {"url": "https://multimedia.nt.qq.com.cn/outer1.png"}}],
                    },
                    {
                        "sender": {"nickname": "海龟先生", "user_id": 1002},
                        "time": 1798812793,
                        "content": [{"type": "image", "data": {"url": "https://multimedia.nt.qq.com.cn/outer2.png"}}],
                    },
                ]
            },
        }
        nested_payload = {
            "status": "ok",
            "data": {
                "messages": [
                    {
                        "sender": {"nickname": "解析器", "user_id": 2001},
                        "time": 1798812000 + i,
                        "content": [{"type": "image", "data": {"url": f"https://multimedia.nt.qq.com.cn/nested_{i}.png"}}],
                    }
                    for i in range(6)
                ]
            },
        }

        def fake_post(url, json=None, timeout=12):
            resp = MagicMock()
            if json and json.get("id") == "outer_123":
                resp.json.return_value = outer_payload
            elif json and json.get("id") == "nested_999":
                resp.json.return_value = nested_payload
            else:
                resp.json.return_value = {"status": "failed"}
            return resp

        mock_post.side_effect = fake_post

        res = onebot_adapter.get_forward_msg(_ctx(), forward_id="outer_123", max_depth=3, max_images=4)
        self.assertTrue(res["ok"])
        self.assertEqual(res["forward_id"], "outer_123")
        self.assertEqual(res["total_images"], 8)  # 6 nested + 2 outer
        # Consecutive image-only messages collapsed cleanly
        self.assertIn("共6张", res["transcript"])
        self.assertIn("共2张", res["transcript"])
        self.assertIn("有钱也太爽了吧", res["transcript"])
        self.assertIn("给你看几个不爽的", res["transcript"])
        # Outer-level (depth=0) images MUST be prioritized ahead of nested images AND normalized to http://
        self.assertEqual(len(res["images"]), 4)
        self.assertEqual(res["images"][0]["depth"], 0)
        self.assertEqual(res["images"][1]["depth"], 0)
        self.assertEqual(res["images"][0]["url"], "http://multimedia.nt.qq.com.cn/outer1.png")
        self.assertEqual(res["images"][2]["depth"], 1)

    @patch("plugins.read_forward.is_superuser", return_value=False)
    @patch("adapters.onebot.get_msg")
    def test_cross_group_message_id_blocked_for_normal_user(self, mock_get_msg, _mock_su):
        mock_get_msg.return_value = {
            "group_id": 999999999,
            "user_id": 111,
            "message": [{"type": "forward", "data": {"id": "secret_fwd"}}],
        }
        rec = RecordingMessage({
            "frontend": "onebot",
            "context": {"group_id": "102023170", "user_id": "512065954", "user_name": "user", "message_id": "m2"},
            "request": {"command": "read_forward", "args": json.dumps({"message_id": "-999"}), "is_agent": True},
        })
        bot_execute(rec, {})
        self.assertEqual(len(rec.outbox), 1)
        self.assertTrue(rec.outbox[0].text.startswith("403: nemo: "))

    @patch("plugins.read_forward.is_superuser", return_value=False)
    @patch("adapters.onebot.get_forward_msg")
    @patch("adapters.onebot.get_msg")
    def test_auto_resolves_from_reply_to_forward_marker(self, mock_get_msg, mock_get_fwd, _mock_su):
        mock_get_msg.return_value = {
            "group_id": 102023170,
            "user_id": 512065954,
            "message": [{"type": "forward", "data": {"id": "7726235682711374043"}}],
        }
        mock_get_fwd.return_value = {
            "ok": True,
            "forward_id": "7726235682711374043",
            "total_lines": 2,
            "total_images": 1,
            "truncated": False,
            "transcript": "[01-03 02:41] accm: 有钱也太爽了吧",
            "images": [{"index": 1, "depth": 0, "sender": "海龟先生", "url": "http://multimedia.nt.qq.com.cn/a.png"}],
        }
        rec = RecordingMessage({
            "frontend": "onebot",
            "context": {"group_id": "102023170", "user_id": "512065954", "user_name": "user", "message_id": "m3"},
            "request": {
                "command": "read_forward",
                "args": "{}",
                "reply_to": {
                    "message_id": "-578655808",
                    "text": "[合并转发聊天记录 forward_id=7726235682711374043]",
                },
                "is_agent": True,
            },
        })
        bot_execute(rec, {})
        self.assertEqual(len(rec.outbox), 1)
        self.assertIn("合并转发聊天记录", rec.outbox[0].text)
        self.assertIn("有钱也太爽了吧", rec.outbox[0].text)
        self.assertIn("vision_analyze", rec.outbox[0].text)
        self.assertEqual(rec.payload["forward_id"], "7726235682711374043")


if __name__ == "__main__":
    unittest.main()
