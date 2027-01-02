import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import numpy as np

from core.recording_message import RecordingMessage
from plugins.liq_heatmap import (
    _bin_orderbook_walls,
    aggregate_exchange_bundles,
    bot_execute,
    compute_liquidation_heatmap,
    fetch_coinglass_v4_heatmap,
    fmt_price,
    fmt_usd,
    normalize_base_symbol,
    parse_liq_args,
    render_pro_liquidation_heatmap,
)


def _make_mock_bundle(
    n_bars: int = 80,
    base_price: float = 50000.0,
    exchange: str = "binance",
    short_code: str = "BN",
    oi_usd: float = 5_100_000_000.0,
) -> dict:
    times = np.array([1798600000 + i * 1800 for i in range(n_bars)], dtype=np.int64)
    opens = np.array([base_price + np.sin(i / 6.0) * base_price * 0.03 for i in range(n_bars)], dtype=float)
    closes = opens + np.cos(np.arange(n_bars) / 4.0) * base_price * 0.008
    highs = np.maximum(opens, closes) + base_price * 0.006
    lows = np.minimum(opens, closes) - base_price * 0.006
    quote_vols = np.full(n_bars, 45_000_000.0, dtype=float)
    taker_buy = quote_vols * 0.52
    oi_series = np.linspace(oi_usd * 0.88, oi_usd, n_bars)
    long_bias = np.full(n_bars, 0.54, dtype=float)
    curr = float(closes[-1])
    return {
        "exchange": exchange,
        "short_code": short_code,
        "exchange_label": f"{exchange.upper()} 永续",
        "pair": "BTCUSDT",
        "times": times,
        "opens": opens,
        "highs": highs,
        "lows": lows,
        "closes": closes,
        "quote_vols": quote_vols,
        "taker_buy_quote": taker_buy,
        "oi_series": oi_series,
        "long_bias_series": long_bias,
        "oi_usd": float(oi_series[-1]),
        "funding_rate": 0.00012,
        "ls_ratio": 1.65,
        "top_ls_ratio": 1.42,
        "max_leverage": 100,
        "mmr": 0.005,
        "orderbook": {
            "bids": [(curr * 0.985, 12_000_000.0), (curr * 0.97, 8_000_000.0)],
            "asks": [(curr * 1.015, 15_000_000.0), (curr * 1.03, 9_000_000.0)],
        },
    }


class TestLiqHeatmap(unittest.TestCase):
    def test_parse_args_and_formatters(self):
        self.assertEqual(parse_liq_args(""), ("BTC", "3d", None))
        self.assertEqual(parse_liq_args("eth 24h"), ("ETH", "24h", None))
        self.assertEqual(parse_liq_args("MAGMAUSDT 7天 币安"), ("MAGMA", "7d", "binance"))
        self.assertEqual(parse_liq_args("RITUAL_USDT 3d gate"), ("RITUAL", "3d", "gate"))
        self.assertEqual(parse_liq_args('{"query": "SOL 12h okx"}'), ("SOL", "12h", "okx"))

        self.assertEqual(normalize_base_symbol("BTC-USDT-SWAP"), "BTC")
        self.assertEqual(normalize_base_symbol("$banusdt"), "BAN")

        self.assertEqual(fmt_price(46982.4), "46,982.4")
        self.assertEqual(fmt_price(3.288), "3.288")
        self.assertEqual(fmt_price(0.0258), "0.0258")
        self.assertEqual(fmt_price(0.00001234), "0.00001234")
        self.assertEqual(fmt_usd(5_650_000_000), "$5.65B")
        self.assertEqual(fmt_usd(11_140_000), "$11.14M")
        self.assertEqual(fmt_usd(572_000), "$572.0K")

    def test_causal_sweep_extinction_and_cluster_extraction(self):
        bundle = _make_mock_bundle(n_bars=72, base_price=50000.0)
        model = compute_liquidation_heatmap(bundle, marginpad=None, n_y=160)

        y = model["y_values"]
        curr = model["curr_price"]
        self.assertEqual(model["grid"].shape, (160, 72))
        # Active longs MUST strictly sit below current price, active shorts strictly above
        self.assertTrue(np.all(model["active_long"][y >= curr] == 0.0))
        self.assertTrue(np.all(model["active_short"][y <= curr] == 0.0))
        self.assertGreater(len(model["short_clusters"]), 0)
        self.assertGreater(len(model["long_clusters"]), 0)
        self.assertTrue(all(c["price"] > curr for c in model["short_clusters"]))
        self.assertTrue(all(c["price"] < curr for c in model["long_clusters"]))

    def test_render_pro_chart_creates_valid_high_res_png(self):
        bundle = _make_mock_bundle(n_bars=72, base_price=3.3)
        model = compute_liquidation_heatmap(bundle, marginpad=None, n_y=160)
        marginpad = {"liq_24h_long": 1_640_000.0, "liq_24h_short": 1_970_000.0, "liq_source": "12所全网", "clusters": []}

        with tempfile.TemporaryDirectory() as td:
            out_path = os.path.join(td, "test_liq.png")
            saved = render_pro_liquidation_heatmap("MAGMA", "3d", bundle, model, marginpad, out_path)
            self.assertEqual(saved, out_path)
            self.assertTrue(os.path.exists(out_path))
            self.assertGreater(os.path.getsize(out_path), 80_000)

    @patch("plugins.liq_heatmap.requests.get")
    def test_coinglass_v4_official_parser(self, mock_get):
        resp = MagicMock(status_code=200)
        resp.json.return_value = {
            "code": "0",
            "data": {
                "y_axis": [45000, 46000, 47000, 48000],
                "price_candlesticks": [
                    [1798700000, "46500", "46800", "46200", "46600", "1000000"],
                    [1798701800, "46600", "47000", "46400", "46900", "1200000"],
                ],
                "liquidation_leverage_data": [
                    [0, 0, 5000000],
                    [1, 3, 8500000],
                ],
            },
        }
        mock_get.return_value = resp
        cg = fetch_coinglass_v4_heatmap("BTC", "3d", api_key="test-key")
        self.assertIsNotNone(cg)
        self.assertEqual(cg["source_mode"], "coinglass_v4")
        self.assertEqual(cg["grid"].shape, (4, 2))
        self.assertEqual(mock_get.call_args.kwargs["headers"]["CG-API-KEY"], "test-key")

    @patch("plugins.liq_heatmap._fetch_marginpad_telemetry")
    def test_bot_execute_end_to_end_and_error_format(self, mock_mp):
        b_bn = _make_mock_bundle(n_bars=60, base_price=47000.0, exchange="binance", short_code="BN", oi_usd=5_000_000_000.0)
        b_hl = _make_mock_bundle(n_bars=60, base_price=47000.0, exchange="hyperliquid", short_code="HL", oi_usd=2_000_000_000.0)
        mock_mp.return_value = {
            "liq_24h_long": 197_000_000.0,
            "liq_24h_short": 42_000_000.0,
            "liq_source": "12所全网",
            "clusters": [],
            "has_real_liq": True,
        }
        fake_fetchers = {
            "binance": MagicMock(return_value=b_bn),
            "okx": MagicMock(side_effect=ValueError("no okx")),
            "bitget": MagicMock(side_effect=ValueError("no bg")),
            "gate": MagicMock(side_effect=ValueError("no gate")),
            "hyperliquid": MagicMock(return_value=b_hl),
        }
        with patch.dict("plugins.liq_heatmap.EXCHANGE_FETCHERS", fake_fetchers, clear=True):
            rec = RecordingMessage({
                "frontend": "onebot",
                "context": {"group_id": "902512889", "user_id": "123", "user_name": "tester"},
                "request": {"command": "爆仓图", "args": "BTC 3d", "is_agent": False},
            })
            bot_execute(rec, {})
            self.assertEqual(len(rec.outbox), 1)
            action = rec.outbox[0]
            self.assertIn("BTC 清算热力图 (3D)", action.text)
            self.assertIn("全网 2 所聚合 (BN·HL)", action.text)
            self.assertIn("实时盘口墙", action.text)
            self.assertEqual(rec.payload["exchanges_used"], ["BN", "HL"])
            self.assertAlmostEqual(rec.payload["oi_usd"], 7_000_000_000.0, delta=1.0)
            self.assertTrue(action.photo_url and os.path.exists(action.photo_url))
            try:
                os.remove(action.photo_url)
            except Exception:
                pass

        # 404 formatted error when symbol unavailable on all exchanges
        all_fail = {k: MagicMock(side_effect=ValueError("not found")) for k in fake_fetchers}
        with patch.dict("plugins.liq_heatmap.EXCHANGE_FETCHERS", all_fail, clear=True):
            rec_err = RecordingMessage({
                "frontend": "onebot",
                "context": {"group_id": "902512889", "user_id": "123", "user_name": "tester"},
                "request": {"command": "爆仓图", "args": "FAKECOIN999", "is_agent": False},
            })
            bot_execute(rec_err, {})
            self.assertTrue(rec_err.outbox[0].text.startswith("404: nemo: "))

    def test_multi_exchange_aggregation_and_orderbook_wall_binning(self):
        b1 = _make_mock_bundle(n_bars=40, base_price=50000.0, exchange="binance", short_code="BN", oi_usd=4_000_000_000.0)
        b2 = _make_mock_bundle(n_bars=40, base_price=50000.0, exchange="okx", short_code="OKX", oi_usd=2_000_000_000.0)
        b2["funding_rate"] = 0.00030
        agg = aggregate_exchange_bundles([b1, b2], "3d")

        self.assertEqual(agg["exchanges_used"], ["BN", "OKX"])
        self.assertAlmostEqual(agg["oi_usd"], 6_000_000_000.0, delta=1.0)
        # Volume summed across both venues
        self.assertAlmostEqual(float(agg["quote_vols"][-1]), 90_000_000.0, delta=1.0)
        # OI-weighted funding: (4B * 0.00012 + 2B * 0.00030) / 6B = 0.00018
        self.assertAlmostEqual(agg["funding_rate"], 0.00018, places=6)
        # Orderbook walls merged from both venues
        y_vals = np.linspace(45000.0, 55000.0, 120)
        ob = _bin_orderbook_walls(agg["orderbook"], y_vals, float(agg["closes"][-1]))
        self.assertGreater(ob["total_bid_depth"], 30_000_000.0)
        self.assertGreater(ob["total_ask_depth"], 40_000_000.0)
        self.assertGreater(len(ob["ask_walls"]), 0)
        self.assertGreater(len(ob["bid_walls"]), 0)


if __name__ == "__main__":
    unittest.main()
