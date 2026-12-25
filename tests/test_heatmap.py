import os
import unittest
from unittest.mock import patch, MagicMock
import pandas as pd

from core.recording_message import RecordingMessage
from plugins.heatmap import (
    squarify,
    normalize_sizes,
    get_heatmap_color,
    format_heatmap_report,
    get_visual_width_units,
    fit_font_size,
    CN_NAME_ALIASES,
    bot_execute as heatmap_bot_execute
)
import plugins.tradingview as tv_plugin


def make_test_msg(command: str, args: str) -> RecordingMessage:
    msg_dict = {
        "frontend": "onebot",
        "context": {
            "group_id": "123456",
            "user_id": "789",
            "user_name": "trader",
            "message_id": "m_test",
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
            "message_id": "m_test",
            "is_agent": False,
            "files": []
        }
    }
    return RecordingMessage(msg_dict)


class TestHeatmapPlugin(unittest.TestCase):

    def test_normalize_sizes(self):
        sizes = [100.0, 200.0, 300.0]
        dx, dy = 100.0, 50.0
        norm = normalize_sizes(sizes, dx, dy)
        self.assertAlmostEqual(sum(norm), dx * dy)
        self.assertEqual(len(norm), 3)

        # Zero handling
        zero_norm = normalize_sizes([0.0, 0.0], 100, 50)
        self.assertEqual(zero_norm, [0.0, 0.0])

    def test_squarify_layout(self):
        # Empty and single
        self.assertEqual(squarify([], 0, 0, 100, 100), [])
        single = squarify([10000.0], 0, 0, 100, 100)
        self.assertEqual(len(single), 1)
        self.assertEqual(single[0], {'x': 0, 'y': 0, 'dx': 100, 'dy': 100})

        # Multiple items layout
        sizes = normalize_sizes([6, 6, 4, 3, 2, 2, 1], 6, 4)
        rects = squarify(sizes, 0, 0, 6, 4)
        self.assertEqual(len(rects), 7)
        for r in rects:
            self.assertGreaterEqual(r['dx'], 0)
            self.assertGreaterEqual(r['dy'], 0)

    def test_heatmap_colors(self):
        # International (Green Up, Red Down)
        self.assertEqual(get_heatmap_color(4.5), "#089981")   # Vibrant Green
        self.assertEqual(get_heatmap_color(1.8), "#137356")
        self.assertEqual(get_heatmap_color(-0.8), "#732529")
        self.assertEqual(get_heatmap_color(-5.0), "#f23645")  # Vibrant Red
        self.assertEqual(get_heatmap_color(None), "#2a2e39")

        # China (Red Up, Green Down)
        self.assertEqual(get_heatmap_color(4.5, color_scheme="cn"), "#f23645")   # Vibrant Red
        self.assertEqual(get_heatmap_color(-5.0, color_scheme="cn"), "#089981")  # Vibrant Green

    def test_typography_helpers(self):
        # ASCII vs Chinese width weighting
        w_ascii = get_visual_width_units("AAPL")
        w_cn = get_visual_width_units("贵州茅台")
        self.assertGreater(w_cn, w_ascii)

        # fit_font_size bounds
        fs_huge = fit_font_size("NVDA", 1000, 1000, max_fs=36, min_fs=8)
        self.assertEqual(fs_huge, 36)
        fs_tiny = fit_font_size("VERYLONGSYMBOLNAME", 20, 10, max_fs=24, min_fs=6)
        self.assertEqual(fs_tiny, 6)

        # CN aliases
        self.assertEqual(CN_NAME_ALIASES.get("寒武纪科技"), "寒武纪")
        self.assertEqual(CN_NAME_ALIASES.get("阿特斯阳光电力"), "阿特斯")

    def test_format_heatmap_report(self):
        mock_items = [
            {"symbol": "AAPL", "close": 230.0, "change": 2.5, "market_cap": 3.5e12, "sector": "Electronic Technology"},
            {"symbol": "NVDA", "close": 120.0, "change": -4.0, "market_cap": 3.0e12, "sector": "Electronic Technology"},
            {"symbol": "MSFT", "close": 440.0, "change": 0.0, "market_cap": 3.2e12, "sector": "Technology Services"},
            {"symbol": "JPM", "close": 210.0, "change": 1.2, "market_cap": 6.0e11, "sector": "Finance"},
        ]
        text, stats = format_heatmap_report(mock_items, "标普 500", "1D")
        self.assertIn("TradingView 市场热力云图", text)
        self.assertEqual(stats["up_count"], 2)
        self.assertEqual(stats["down_count"], 1)
        self.assertEqual(stats["flat_count"], 1)
        self.assertIn("AAPL", text)
        self.assertIn("NVDA", text)

    @patch("plugins.heatmap.fetch_market_components")
    @patch("plugins.heatmap.render_heatmap_image")
    def test_bot_execute_spx(self, mock_render, mock_fetch):
        mock_fetch.return_value = [
            {"symbol": "AAPL", "close": 230.0, "change": 1.5, "market_cap": 3.5e12, "sector": "Tech", "description": "Apple"}
        ]
        msg = make_test_msg("hm", "spx")
        heatmap_bot_execute(msg, {})
        self.assertEqual(len(msg.outbox), 1)
        self.assertIn("标普 500", msg.outbox[0].text)
        self.assertIsNotNone(msg.payload)
        self.assertEqual(msg.payload["market"], "SPX")

    @patch("plugins.heatmap.fetch_market_components")
    @patch("plugins.heatmap.render_heatmap_image")
    def test_tv_delegation_to_heatmap(self, mock_render, mock_fetch):
        mock_fetch.return_value = [
            {"symbol": "BTC", "close": 76000.0, "change": -2.0, "market_cap": 1.5e12, "sector": "Cryptocurrency", "description": "Bitcoin"}
        ]
        msg = make_test_msg("tv", "hm crypto")
        tv_plugin.bot_execute(msg, {})
        self.assertEqual(len(msg.outbox), 1)
        self.assertIn("加密货币", msg.outbox[0].text)
        self.assertEqual(msg.payload["market"], "CRYPTO")

    @patch("plugins.heatmap.fetch_market_components")
    @patch("plugins.heatmap.render_heatmap_image")
    def test_bot_execute_cn(self, mock_render, mock_fetch):
        mock_fetch.return_value = [
            {"symbol": "贵州茅台", "close": 1450.0, "change": 1.5, "market_cap": 1.8e12, "sector": "Consumer Non-Durables", "description": "贵州茅台"}
        ]
        msg = make_test_msg("hm", "a股")
        heatmap_bot_execute(msg, {})
        self.assertEqual(len(msg.outbox), 1)
        self.assertIn("沪深 300", msg.outbox[0].text)
        self.assertEqual(msg.payload["market"], "CN")

    @patch("plugins.heatmap.fetch_market_components")
    @patch("plugins.heatmap.render_heatmap_image")
    def test_bot_execute_dapan_yuntu_empty_args(self, mock_render, mock_fetch):
        # Directly sending "大盘云图" with no args must route to CN (沪深 300) without crashing
        mock_fetch.return_value = [
            {"symbol": "贵州茅台", "close": 1450.0, "change": 1.5, "market_cap": 1.8e12, "sector": "Consumer Non-Durables", "description": "贵州茅台"}
        ]
        msg = make_test_msg("大盘云图", "")
        heatmap_bot_execute(msg, {})
        self.assertEqual(len(msg.outbox), 1)
        self.assertIn("沪深 300", msg.outbox[0].text)
        self.assertEqual(msg.payload["market"], "CN")

    @patch("plugins.heatmap.fetch_market_components")
    @patch("plugins.heatmap.render_heatmap_image")
    def test_bot_execute_hm_empty_args(self, mock_render, mock_fetch):
        # Directly sending "hm" with no args must route to SPX (标普 500) without crashing
        mock_fetch.return_value = [
            {"symbol": "AAPL", "close": 230.0, "change": 1.5, "market_cap": 3.5e12, "sector": "Tech", "description": "Apple"}
        ]
        msg = make_test_msg("hm", "")
        heatmap_bot_execute(msg, {})
        self.assertEqual(len(msg.outbox), 1)
        self.assertIn("标普 500", msg.outbox[0].text)
        self.assertEqual(msg.payload["market"], "SPX")

    @patch("plugins.heatmap.fetch_market_components")
    @patch("plugins.heatmap.render_heatmap_image")
    def test_tv_delegation_empty_args(self, mock_render, mock_fetch):
        # Sending "tv hm" with no extra args must route to SPX without crashing
        mock_fetch.return_value = [
            {"symbol": "AAPL", "close": 230.0, "change": 1.5, "market_cap": 3.5e12, "sector": "Tech", "description": "Apple"}
        ]
        msg = make_test_msg("tv", "hm")
        tv_plugin.bot_execute(msg, {})
        self.assertEqual(len(msg.outbox), 1)
        self.assertIn("标普 500", msg.outbox[0].text)
        self.assertEqual(msg.payload["market"], "SPX")


if __name__ == "__main__":
    unittest.main()
