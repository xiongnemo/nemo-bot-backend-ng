import io
import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image

from core.avatar_cache import AvatarCache
from core.recording_message import RecordingMessage
from plugins.get_avatar import bot_execute
from runtime import context as rt_context
from store.database import Database
from store.message_store import MessageStore
from store.state_store import StateStore


def _make_jpeg_bytes(color=(120, 180, 240), size=(320, 320)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=90)
    return buf.getvalue()


class TestAvatarCacheAndPlugin(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self._td.name, "avatar_test.sqlite"))
        self.state = StateStore(self.db)
        self.mstore = MessageStore(self.db)
        self.cache = AvatarCache(self.state, cache_dir=os.path.join(self._td.name, "avatars"))

        self._old_db = getattr(rt_context, "db", None)
        self._old_state = getattr(rt_context, "state_store", None)
        self._old_ms = getattr(rt_context, "msg_store", None)
        self._old_ac = getattr(rt_context, "avatar_cache", None)

        rt_context.db = self.db
        rt_context.state_store = self.state
        rt_context.msg_store = self.mstore
        rt_context.avatar_cache = self.cache

    def tearDown(self):
        rt_context.db = self._old_db
        rt_context.state_store = self._old_state
        rt_context.msg_store = self._old_ms
        rt_context.avatar_cache = self._old_ac
        self.db.close()
        self._td.cleanup()

    @patch("core.avatar_cache._fetch_qq_avatar")
    def test_avatar_cache_hit_ttl_and_force_refresh(self, mock_fetch):
        mock_fetch.return_value = (_make_jpeg_bytes((20, 80, 200), (640, 640)), "https://q1.qlogo.cn/g?b=qq&nk=512065954&s=640")

        # 1st fetch: cold miss -> downloads & persists
        r1 = self.cache.ensure_cached("onebot", "512065954", user_name="最憂鬱的嘉欣")
        self.assertFalse(r1["cache_hit"])
        self.assertEqual(mock_fetch.call_count, 1)
        self.assertTrue(os.path.exists(r1["local_path"]))
        self.assertTrue(r1["file_url"].startswith("file:///"))
        self.assertEqual((r1["width"], r1["height"]), (640, 640))

        # 2nd fetch within TTL -> cache hit, 0 network calls!
        r2 = self.cache.ensure_cached("onebot", "512065954", user_name="最憂鬱的嘉欣")
        self.assertTrue(r2["cache_hit"])
        self.assertEqual(mock_fetch.call_count, 1)
        self.assertEqual(r2["sha256"], r1["sha256"])

        # 3rd fetch with force_refresh=True -> re-downloads
        mock_fetch.return_value = (_make_jpeg_bytes((220, 50, 50), (500, 500)), "https://q1.qlogo.cn/g?b=qq&nk=512065954&s=640")
        r3 = self.cache.ensure_cached("onebot", "512065954", force_refresh=True)
        self.assertFalse(r3["cache_hit"])
        self.assertEqual(mock_fetch.call_count, 2)
        self.assertNotEqual(r3["sha256"], r1["sha256"])

        # Async ingest hook skips already-fresh users without submitting jobs
        mock_exec = MagicMock()
        queued = self.cache.maybe_cache_async(mock_exec, "onebot", "512065954", "最憂鬱的嘉欣")
        self.assertFalse(queued)
        mock_exec.submit_dispatch.assert_not_called()

        # New user queues exactly once
        queued_new = self.cache.maybe_cache_async(mock_exec, "onebot", "1917740741", "何处西南任好风")
        self.assertTrue(queued_new)
        self.assertEqual(mock_exec.submit_dispatch.call_count, 1)

    @patch("core.avatar_cache._fetch_qq_avatar")
    def test_get_avatar_plugin_resolves_me_bot_nickname_and_reuses_vision_tag(self, mock_fetch):
        mock_fetch.return_value = (_make_jpeg_bytes((50, 200, 120), (400, 400)), "https://q1.qlogo.cn/test")

        # Seed group member with Traditional Chinese card
        self.mstore.ingest(
            frontend="onebot", group_id="102023170", user_id="512065954",
            user_name="最憂鬱的嘉欣", text="hello", message_id="m_jx",
        )

        # 1. Agent looks up simplified nickname "嘉欣"
        rec = RecordingMessage({
            "frontend": "onebot",
            "context": {"group_id": "102023170", "user_id": "1917740741", "user_name": "好风", "message_id": "m1", "self_id": "1735920271"},
            "request": {"command": "get_avatar", "args": json.dumps({"target": "嘉欣"}), "is_agent": True},
        })
        bot_execute(rec, {})
        self.assertEqual(len(rec.outbox), 1)
        self.assertIn("512065954", rec.outbox[0].text)
        self.assertIn("file:///", rec.outbox[0].text)
        self.assertIn("vision_analyze", rec.outbox[0].text)
        self.assertIsNone(rec.outbox[0].photo_url)  # Agent mode doesn't spam photo unless requested

        # 2. Seed cached sha256 vision_tag -> next call includes <图像内容分析> directly!
        sha = rec.payload["sha256"]
        self.state.set("img_tags", "sha256", sha, "一只戴墨镜的酷酷小猫头像")
        rec2 = RecordingMessage({
            "frontend": "onebot",
            "context": {"group_id": "102023170", "user_id": "1917740741", "user_name": "好风", "message_id": "m2", "self_id": "1735920271"},
            "request": {"command": "get_avatar", "args": json.dumps({"target": "嘉欣"}), "is_agent": True},
        })
        bot_execute(rec2, {})
        self.assertIn("<图像内容分析>: 一只戴墨镜的酷酷小猫头像", rec2.outbox[0].text)

        # 3. Direct CLI command `头像 bot` sends photo directly
        rec_bot = RecordingMessage({
            "frontend": "onebot",
            "context": {"group_id": "102023170", "user_id": "1917740741", "user_name": "好风", "message_id": "m3", "self_id": "1735920271"},
            "request": {"command": "头像", "args": "bot", "is_agent": False},
        })
        bot_execute(rec_bot, {})
        self.assertEqual(rec_bot.payload["user_id"], "1735920271")
        self.assertTrue(rec_bot.outbox[0].photo_url and os.path.exists(rec_bot.outbox[0].photo_url))

        # 4. Unknown user -> 404 formatted error
        rec_404 = RecordingMessage({
            "frontend": "onebot",
            "context": {"group_id": "102023170", "user_id": "1917740741", "user_name": "好风", "message_id": "m4", "self_id": "1735920271"},
            "request": {"command": "get_avatar", "args": json.dumps({"target": "不存在的神秘人999"}), "is_agent": True},
        })
        bot_execute(rec_404, {})
        self.assertTrue(rec_404.outbox[0].text.startswith("404: nemo: "))


if __name__ == "__main__":
    unittest.main()
