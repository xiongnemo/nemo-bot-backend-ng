import unittest
import sqlite3
import json
import time
from unittest.mock import patch, MagicMock

from core.feed_service import FeedService
from runtime import context
from store.system_control import SystemControl


class MockDB:
    def __init__(self):
        self._conn = sqlite3.connect(":memory:", check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_tables()

    def _init_tables(self):
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE,
                description TEXT,
                enable_gatekeeper INTEGER DEFAULT 1
            )
        """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS subscriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_name TEXT,
                target_group TEXT,
                keywords TEXT,
                blacklist_keywords TEXT DEFAULT ''
            )
        """)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS feeds (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_name TEXT,
                title TEXT,
                content TEXT,
                original_time REAL,
                created_at REAL,
                is_duplicate INTEGER DEFAULT 0,
                meta_score INTEGER DEFAULT 0,
                meta_json TEXT
            )
        """)
        self._conn.commit()

    def get_conn(self):
        return self._conn


class MockStateStore:
    def __init__(self):
        self._data = {}

    def get(self, namespace: str, scope: str, key: str, default=None):
        return self._data.get((namespace, scope, key), default)

    def set(self, namespace: str, scope: str, key: str, value):
        self._data[(namespace, scope, key)] = value


class TestFeedGatekeeperMaintenance(unittest.TestCase):
    def setUp(self):
        self.mock_db = MockDB()
        self.mock_state = MockStateStore()
        self.sys_ctrl = SystemControl(self.mock_state)

        # Attach to runtime context
        context.db = self.mock_db
        context.system_control = self.sys_ctrl

        self.mock_sender = MagicMock()
        self.feed_service = FeedService(self.mock_db, self.mock_sender)

        # Seed channel and subscription
        conn = self.mock_db.get_conn()
        conn.execute("INSERT INTO channels (name, description, enable_gatekeeper) VALUES ('news_ch', 'Tech News', 1)")
        conn.execute("INSERT INTO subscriptions (channel_name, target_group, keywords) VALUES ('news_ch', 'group_100', 'bitcoin,btc,crypto')")
        conn.commit()

    def tearDown(self):
        context.db = None
        context.system_control = None

    @patch("core.feed_service.Thread")
    def test_gatekeeper_runs_when_system_normal(self, mock_thread):
        payload = {
            "channel_name": "news_ch",
            "title": "Bitcoin reaches new high",
            "content": "BTC surges past expectations today.",
            "original_time": time.time()
        }
        ok, msg, code = self.feed_service.handle_incoming_feed(payload)
        self.assertTrue(ok)
        self.assertEqual(code, 200)

        # Feed was saved to DB
        conn = self.mock_db.get_conn()
        cur = conn.execute("SELECT COUNT(*) as cnt FROM feeds")
        self.assertEqual(cur.fetchone()["cnt"], 1)

        # Gatekeeper thread was dispatched
        mock_thread.assert_called_once()
        self.assertEqual(mock_thread.call_args[1]["target"], self.feed_service._run_gatekeeper)

    @patch("core.feed_service.Thread")
    def test_gatekeeper_skipped_when_maintenance_on(self, mock_thread):
        # Enable maintenance mode
        self.sys_ctrl.set_maintenance_mode(True, reason="系统维护中")

        payload = {
            "channel_name": "news_ch",
            "title": "Bitcoin reaches new high",
            "content": "BTC surges past expectations today.",
            "original_time": time.time()
        }
        ok, msg, code = self.feed_service.handle_incoming_feed(payload)
        self.assertTrue(ok)
        self.assertEqual(code, 200)
        self.assertIn("suspended by maintenance", msg)

        # Feed was still saved to DB
        conn = self.mock_db.get_conn()
        cur = conn.execute("SELECT COUNT(*) as cnt FROM feeds")
        self.assertEqual(cur.fetchone()["cnt"], 1)

        # Gatekeeper thread was NOT dispatched
        mock_thread.assert_not_called()

    @patch("core.feed_service.Thread")
    def test_gatekeeper_granular_switch(self, mock_thread):
        # Turn off only gatekeeper switch
        self.sys_ctrl.set_component_switch("gatekeeper", False)

        payload = {
            "channel_name": "news_ch",
            "title": "Bitcoin reaches new high",
            "content": "BTC surges past expectations today.",
            "original_time": time.time()
        }
        ok, msg, code = self.feed_service.handle_incoming_feed(payload)
        self.assertTrue(ok)
        mock_thread.assert_not_called()

        # Re-enable gatekeeper switch
        self.sys_ctrl.set_component_switch("gatekeeper", True)
        ok2, msg2, code2 = self.feed_service.handle_incoming_feed(payload)
        self.assertTrue(ok2)
        mock_thread.assert_called_once()

    @patch("core.feed_service.get_client")
    def test_run_gatekeeper_method_skips_when_maintenance_on(self, mock_get_client):
        # Test defense inside _run_gatekeeper method itself
        self.sys_ctrl.set_maintenance_mode(True)

        self.feed_service._run_gatekeeper(
            feed_id=1,
            channel_name="news_ch",
            title="BTC News",
            content="Content",
            target_groups=["group_100"]
        )

        # LLM client was never requested
        mock_get_client.assert_not_called()

    @patch("core.feed_service.Thread")
    def test_legacy_system_control_without_is_gatekeeper_enabled_falls_back_cleanly(self, mock_thread):
        # Emulate older SystemControl object in memory that lacks is_gatekeeper_enabled
        legacy_ctrl = MagicMock(spec=["is_master_agent_enabled"])
        legacy_ctrl.is_master_agent_enabled.return_value = True
        context.system_control = legacy_ctrl

        payload = {
            "channel_name": "news_ch",
            "title": "Bitcoin reaches new high",
            "content": "BTC surges past expectations today.",
            "original_time": time.time()
        }
        ok, msg, code = self.feed_service.handle_incoming_feed(payload)
        self.assertTrue(ok)
        self.assertEqual(code, 200)
        mock_thread.assert_called_once()


if __name__ == "__main__":
    unittest.main()
