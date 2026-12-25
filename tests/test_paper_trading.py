import os
import tempfile
import time
import unittest
from unittest.mock import MagicMock

from core.market_data import Candle, ContractSpec
from core.message import Message
from core.paper_trading import (
    INITIAL_BALANCE_USDT,
    MAKER_FEE_RATE,
    PaperTradeError,
    PaperTradingService,
    TAKER_FEE_RATE,
    calc_isolated_liq_price,
)
from runtime import context
from scheduler.jobs import paper_trading_sync_job
from store.database import Database
from store.state_store import StateStore
from store.system_control import SystemControl
import plugins.paper_trade as paper_trade_plugin


class MockMarketProvider:
    def __init__(self):
        self.specs: dict[tuple[str, str], ContractSpec] = {}
        self.klines: dict[tuple[str, str, str], list[Candle]] = {}

    def set_spec(self, spec: ContractSpec):
        self.specs[(spec.exchange, spec.symbol.upper())] = spec

    def set_klines(self, exchange: str, symbol: str, candles: list[Candle], interval: str = "1m"):
        self.klines[(exchange, symbol.upper(), interval)] = candles

    def get_contract_spec(self, symbol: str, exchange: str | None = None, allow_fallback: bool = True) -> ContractSpec:
        ex = (exchange or "gate").lower()
        sym = symbol.upper()
        if (ex, sym) in self.specs:
            return self.specs[(ex, sym)]
        if allow_fallback:
            for (k_ex, k_sym), spec in self.specs.items():
                if k_sym == sym:
                    return spec
        from core.market_data import MarketDataError
        raise MarketDataError(f"Mock symbol not found: {ex}:{sym}")

    def fetch_klines_range(self, exchange: str, symbol: str, interval: str, start_ms: int, end_ms: int) -> list[Candle]:
        rows = self.klines.get((exchange.lower(), symbol.upper(), interval), [])
        return [c for c in rows if c.close_ms >= start_ms and c.open_ms <= end_ms]


class TestPaperTrading(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".sqlite")
        self.tmp.close()
        self.db = Database(self.tmp.name)
        self.state_store = StateStore(self.db)
        self.sender = MagicMock()
        self.market = MockMarketProvider()

        self.market.set_spec(ContractSpec("gate", "BTC", max_leverage=100, mmr=0.005, last_price=100000.0, bid=99990.0, ask=100010.0))
        self.market.set_spec(ContractSpec("gate", "ETH", max_leverage=50, mmr=0.005, last_price=3000.0, bid=2999.0, ask=3001.0))
        self.market.set_spec(ContractSpec("tv", "OANDA:XAUUSD", max_leverage=5, mmr=0.01, last_price=2600.0, bid=2600.0, ask=2600.0, market_type="tradfi"))

        self.svc = PaperTradingService(self.db, sender=self.sender, state_store=self.state_store, market=self.market)

        self._old_svc = getattr(context, "paper_trading_service", None)
        self._old_sys = getattr(context, "system_control", None)
        context.paper_trading_service = self.svc
        context.system_control = SystemControl(self.state_store)

    def tearDown(self):
        context.paper_trading_service = self._old_svc
        context.system_control = self._old_sys
        self.db.close()
        if os.path.exists(self.tmp.name):
            try:
                os.remove(self.tmp.name)
            except Exception:
                pass

    def test_market_order_fees_leverage_and_close(self):
        # Exceeding max leverage should fail (TV fallback 5x)
        with self.assertRaises(PaperTradeError):
            self.svc.place_order("u1", "Alice", "OANDA:XAUUSD", "long", 500, leverage=10, exchange="tv")

        # Market long BTC 1000U margin 10x on Gate -> notional 10,000, taker fee = 5.0
        res = self.svc.place_order("u1", "Alice", "BTC", "long", 1000, leverage=10)
        self.assertTrue(res["filled"])
        self.assertAlmostEqual(res["fee_usdt"], 1000 * 10 * TAKER_FEE_RATE, places=4)
        self.assertAlmostEqual(res["balance_usdt"], INITIAL_BALANCE_USDT - 1000 - 5.0, places=4)

        pos = res["position"]
        expected_liq = calc_isolated_liq_price("long", 100010.0, 10, 0.005)
        self.assertAlmostEqual(pos["liq_price"], expected_liq, places=2)

        # Price rises to 110,000 -> close 50%
        self.market.set_spec(ContractSpec("gate", "BTC", max_leverage=100, mmr=0.005, last_price=110000.0, bid=110000.0, ask=110010.0))
        closed = self.svc.close_position("u1", "BTC", ratio=0.5)
        self.assertEqual(len(closed), 1)
        self.assertGreater(closed[0]["net_pnl"], 450.0)

        pf = self.svc.get_portfolio("u1", sync_first=False)
        self.assertEqual(len(pf["positions"]), 1)
        self.assertAlmostEqual(pf["positions"][0]["margin_usdt"], 500.0, places=2)

    def test_crossing_limit_order_executes_as_taker(self):
        # Limit long at 105,000 when ask is 100,010 -> immediately fills as Taker at 100,010
        res = self.svc.place_order("u1", "Alice", "BTC", "long", 1000, leverage=10, limit_price=105000.0)
        self.assertTrue(res["filled"])
        self.assertEqual(res["order_type"], "limit_crossed_market")
        self.assertAlmostEqual(res["fill_price"], 100010.0, places=2)
        self.assertAlmostEqual(res["fee_usdt"], 1000 * 10 * TAKER_FEE_RATE, places=4)

    def test_offline_kline_replay_limit_fill_tp_sl_and_liquidation(self):
        # Place resting limit long at 95,000 with 20x (liq ~ 90,772.5) and TP=99,000
        res = self.svc.place_order(
            "u1", "Alice", "BTC", "long", 1000, leverage=20,
            limit_price=95000.0, tp_price=99000.0,
            notify_frontend="onebot", notify_group_id="1001",
        )
        self.assertFalse(res["filled"])
        self.assertAlmostEqual(res["reserved_fee"], 1000 * 20 * MAKER_FEE_RATE, places=4)

        now_ms = int(time.time() * 1000)
        # Candle 1: dips to 94,800 -> limit fills at 95,000
        # Candle 2: flash crash down to 90,000 AND bounces to 99,500 -> conservative disambiguation: LIQ > TP!
        c1 = Candle(now_ms - 180_000, now_ms - 120_001, 96000, 96200, 94800, 95500, is_closed=True)
        c2 = Candle(now_ms - 120_000, now_ms - 60_001, 95500, 99500, 90000, 98000, is_closed=True)
        # Rewind order created_at & cursor to before c1 to simulate offline gap
        conn = self.db.get_conn()
        conn.execute("UPDATE sim_orders SET created_at = ?", ((now_ms - 240_000) / 1000.0,))
        conn.execute("UPDATE sim_symbol_cursors SET last_checked_ms = ?", (now_ms - 240_000,))
        conn.commit()
        self.market.set_klines("gate", "BTC", [c1, c2], "1m")

        events = self.svc.sync_all_active()
        ev_types = [e["type"] for e in events]
        self.assertIn("LIMIT_FILL", ev_types)
        self.assertIn("LIQUIDATION", ev_types)
        self.assertNotIn("TP", ev_types)  # Conservative: liquidation wins over TP in same candle

        pf = self.svc.get_portfolio("u1", sync_first=False)
        self.assertEqual(len(pf["positions"]), 0)
        self.assertEqual(pf["account"]["liquidation_count"], 1)
        self.sender.send_text.assert_called_once()

    def test_cross_margin_survives_isolated_crash_and_liquidates_on_portfolio_wipeout(self):
        # User opens 1 isolated ETH position (should stay untouched by cross liquidation)
        self.svc.place_order("u2", "Bob", "ETH", "long", 1000, leverage=5, margin_mode="isolated")
        # User opens 2 cross positions: BTC 20x (margin 1000 -> notional 20,000) and ETH 20x (margin 1000 -> notional 20,000)
        # Remaining available balance ~ 10,000 - 1002.5 - 1010 - 1010 = 6,977.5
        self.svc.place_order("u2", "Bob", "BTC", "long", 1000, leverage=20, margin_mode="cross")
        self.svc.place_order("u2", "Bob", "ETH", "long", 1000, leverage=20, margin_mode="cross")

        now_ms = int(time.time() * 1000)
        conn = self.db.get_conn()
        conn.execute("UPDATE sim_positions SET opened_at = ?", ((now_ms - 240_000) / 1000.0,))
        conn.execute("UPDATE sim_symbol_cursors SET last_checked_ms = ?", (now_ms - 240_000,))
        conn.commit()

        # Minute 1: BTC drops 6% (would liquidate 20x isolated, but cross shared balance ~7000 easily absorbs -1200 loss!)
        c_btc_1 = Candle(now_ms - 180_000, now_ms - 120_001, 100000, 100000, 94000, 95000, is_closed=True)
        c_eth_1 = Candle(now_ms - 180_000, now_ms - 120_001, 3000, 3000, 2950, 2980, is_closed=True)
        self.market.set_klines("gate", "BTC", [c_btc_1], "1m")
        self.market.set_klines("gate", "ETH", [c_eth_1], "1m")

        ev1 = self.svc.sync_all_active()
        self.assertEqual(len(ev1), 0)  # Survived!

        # Minute 2: Both BTC and ETH crash -25% simultaneously -> cross loss ~ -10,000 > cross equity ~ 9,000 -> CROSS LIQUIDATION!
        # Note: ETH isolated 5x liq is ~2416, so set ETH low to 2500 (-16.7%) and BTC low to 68000 (-32%):
        # Cross loss = 0.32*20000 + 0.167*20000 = 9740 -> wipes cross equity (~8977)!
        # Meanwhile ETH isolated 5x (liq ~2416) stays ALIVE!
        c_btc_2 = Candle(now_ms - 120_000, now_ms - 60_001, 95000, 95000, 68000, 70000, is_closed=True)
        c_eth_2 = Candle(now_ms - 120_000, now_ms - 60_001, 2980, 2980, 2500, 2600, is_closed=True)
        self.market.set_klines("gate", "BTC", [c_btc_2], "1m")
        self.market.set_klines("gate", "ETH", [c_eth_2], "1m")

        ev2 = self.svc.sync_all_active()
        self.assertTrue(any(e["type"] == "CROSS_LIQUIDATION" for e in ev2))

        pf = self.svc.get_portfolio("u2", sync_first=False)
        self.assertAlmostEqual(pf["balance_usdt"], 0.0, places=4)
        # Only the isolated ETH position remains!
        self.assertEqual(len(pf["positions"]), 1)
        self.assertEqual(pf["positions"][0]["margin_mode"], "isolated")
        self.assertEqual(pf["positions"][0]["symbol"], "ETH")

    def test_plan_b_reset_and_leaderboard_and_maintenance_independence(self):
        # Fresh account (10,000 U) cannot trigger Plan B
        self.svc.get_or_create_account("u3", "Charlie")
        with self.assertRaises(PaperTradeError):
            self.svc.trigger_plan_b("u3", "Charlie")

        # Wipe balance down to 5 U -> eligible for Plan B ("下海开启 B 计划")
        conn = self.db.get_conn()
        conn.execute("UPDATE sim_accounts SET balance_usdt = 5.0 WHERE user_id = 'u3'")
        conn.commit()
        res = self.svc.trigger_plan_b("u3", "Charlie")
        self.assertEqual(res["plan_b_count"], 1)
        self.assertAlmostEqual(res["new_balance"], INITIAL_BALANCE_USDT, places=2)

        # Cross-platform identity resolution via user_link
        self.state_store.set("user_link", "global", "telegram:tg_999", "u3")
        self.assertEqual(self.svc.resolve_user_id("telegram", "tg_999"), "u3")

        # Leaderboard
        board = self.svc.get_leaderboard(sort_by="plan_b")
        self.assertEqual(board[0]["user_id"], "u3")
        self.assertEqual(board[0]["plan_b_count"], 1)

        # LLM maintenance mode enabled -> paper_trading_sync_job MUST still run!
        context.system_control.set_maintenance_mode(True)
        self.assertFalse(context.system_control.is_jobs_enabled())
        mock_sync = MagicMock()
        self.svc.sync_all_active = mock_sync
        paper_trading_sync_job()
        mock_sync.assert_called_once()

    def test_plugin_commands_end_to_end(self):
        def _call(raw_text: str, args: str):
            m = Message({
                "frontend": "onebot",
                "context": {"group_id": "1001", "user_id": "u_plug", "user_name": "Tester"},
                "request": {"command": "paper_trade", "args": args, "raw_message": raw_text},
            })
            m.reply = MagicMock()
            paper_trade_plugin.bot_execute(m, {})
            return m.reply.call_args[0][0]

        r_open = _call("开多 BTC 1000 10x tp=120000 sl=95000", "BTC 1000 10x tp=120000 sl=95000")
        self.assertIn("开仓成交", r_open)
        self.assertIn("仓位ID: #", r_open)
        self.assertIn("TP: 120,000.00", r_open)

        pid = self.svc.get_portfolio("u_plug", sync_first=False)["positions"][0]["id"]

        r_pos = _call("持仓", "")
        self.assertIn(f"#{pid}", r_pos)
        self.assertIn("总净值", r_pos)

        # Update TP/SL bound to #pid
        r_tpsl = _call(f"止盈止损 #{pid} tp=125000", f"#{pid} tp=125000")
        self.assertIn(f"仓位 #{pid}", r_tpsl)
        self.assertIn("125,000.00", r_tpsl)

        # Limit-close bound to #pid should set TP, NOT immediately market-close!
        r_lim_close = _call(f"平仓 #{pid} @130000", f"#{pid} @130000")
        self.assertIn(f"仓位 #{pid}", r_lim_close)
        self.assertIn("止盈 (TP)", r_lim_close)
        self.assertEqual(len(self.svc.get_portfolio("u_plug", sync_first=False)["positions"]), 1)

        # Unknown argument in `平仓` must fail with 400 instead of silently market-closing!
        r_bad_close = _call(f"平仓 #{pid} 乱七八糟", f"#{pid} 乱七八糟")
        self.assertIn("400: nemo:", r_bad_close)
        self.assertEqual(len(self.svc.get_portfolio("u_plug", sync_first=False)["positions"]), 1)

        # Open a second BTC position (short) -> closing by bare symbol "BTC" must require #pid!
        _call("开空 BTC 500 5x", "BTC 500 5x")
        r_ambig = _call("平仓 BTC", "BTC")
        self.assertIn("400: nemo:", r_ambig)
        self.assertIn("仓位 ID", r_ambig)

        # Close specifically by #pid succeeds and leaves the other position intact
        r_close = _call(f"平仓 #{pid}", f"#{pid}")
        self.assertIn("平仓结算", r_close)
        self.assertIn(f"仓位 #{pid}", r_close)
        self.assertEqual(len(self.svc.get_portfolio("u_plug", sync_first=False)["positions"]), 1)

        r_rank = _call("模拟榜", "")
        self.assertIn("Tester", r_rank)

    def test_quoted_reply_on_fill_tp_and_liquidation(self):
        # 1. Limit order placed by msg_id "msg_limit_1" -> fill notification MUST quote "msg_limit_1"
        self.svc.place_order(
            "u_q", "Quoter", "BTC", "long", 1000, leverage=10,
            limit_price=95000.0,
            notify_frontend="onebot", notify_group_id="1001", notify_message_id="msg_limit_1",
        )
        now_ms = int(time.time() * 1000)
        conn = self.db.get_conn()
        conn.execute("UPDATE sim_orders SET created_at = ?", ((now_ms - 240_000) / 1000.0,))
        conn.execute("UPDATE sim_symbol_cursors SET last_checked_ms = ?", (now_ms - 240_000,))
        conn.commit()
        c_fill = Candle(now_ms - 180_000, now_ms - 120_001, 96000, 96200, 94900, 95500, is_closed=True)
        self.market.set_klines("gate", "BTC", [c_fill], "1m")

        self.svc.sync_all_active()
        self.sender.send_text.assert_called_once()
        _, kwargs = self.sender.send_text.call_args
        self.assertTrue(kwargs.get("reply"))
        self.assertEqual(kwargs.get("target_id"), "msg_limit_1")

        # 2. User sets TP from a DIFFERENT message "msg_tp_2" -> TP trigger MUST quote "msg_tp_2"
        self.sender.reset_mock()
        pos = self.svc.get_portfolio("u_q", sync_first=False)["positions"][0]
        self.svc.set_tp_sl("u_q", f"#{pos['id']}", tp_price=105000.0, notify_message_id="msg_tp_2")

        c_tp = Candle(now_ms - 120_000, now_ms - 60_001, 95500, 105500, 95400, 105200, is_closed=True)
        self.market.set_klines("gate", "BTC", [c_fill, c_tp], "1m")
        self.svc.sync_all_active()

        self.sender.send_text.assert_called_once()
        _, kwargs2 = self.sender.send_text.call_args
        self.assertTrue(kwargs2.get("reply"))
        self.assertEqual(kwargs2.get("target_id"), "msg_tp_2")

    def test_birth_minute_pre_open_wick_does_not_falsely_liquidate(self):
        # Open 20x BTC long at 100,010 (liq ~ 95,559) mid-way through the current candle
        self.svc.place_order(
            "u_w", "WickTest", "BTC", "long", 1000, leverage=20,
            notify_frontend="onebot", notify_group_id="1001", notify_message_id="msg_open_w",
        )
        now_ms = int(time.time() * 1000)
        # Birth candle opened 30s BEFORE position opened, had a low wick to 94,000, but closed at 100,100
        birth_c = Candle(now_ms - 30_000, now_ms + 29_999, 99000, 100200, 94000, 100100, is_closed=False)
        self.market.set_klines("gate", "BTC", [birth_c], "1m")

        evs = self.svc.sync_all_active()
        self.assertEqual(len(evs), 0)
        self.assertEqual(len(self.svc.get_portfolio("u_w", sync_first=False)["positions"]), 1)

    def test_bare_at_mention_injects_recent_same_user_message(self):
        from unittest.mock import patch
        from store.message_store import MessageStore
        from store.conversation_store import ConversationStore
        from nemollm.memory import ConversationMemory
        from nemollm.types import LLMResponse
        from agent.runner import AgentRunner

        msg_store = MessageStore(self.db)
        conv_store = ConversationStore(self.db)
        old_ms = getattr(context, "msg_store", None)
        old_db = getattr(context, "db", None)
        context.msg_store = msg_store
        context.db = self.db

        try:
            now_ts = time.time()
            # 10s ago user forgot to @bot and sent their actual request
            msg_store.ingest(
                frontend="onebot", group_id="1064595974",
                user_id="2571037260", user_name="覿爾、明曦",
                text="帮我开个保证金1w刀的50倍btc空单", message_id="m_prev",
                timestamp=now_ts - 10.0,
            )
            # Now user sends bare @nemo (stripped query == "")
            msg_store.ingest(
                frontend="onebot", group_id="1064595974",
                user_id="2571037260", user_name="覿爾、明曦",
                text="@nemo", message_id="m_curr", ated=True,
                timestamp=now_ts,
            )

            captured_messages = []

            class FakeClient:
                def chat(self, model, messages, system=None, tools=None):
                    captured_messages.extend(messages)
                    return LLMResponse(text="收到，马上处理！", tool_calls=[])

            fake_reg = MagicMock()
            fake_reg.get_models.return_value = [(FakeClient(), "mock-model")]

            tool_reg = MagicMock()
            tool_reg.get_tools_for_user.return_value = []
            runner = AgentRunner(
                memory=ConversationMemory(conv_store),
                state_store=self.state_store,
                tool_registry=tool_reg,
                tool_executor=MagicMock(),
                max_steps=2,
            )

            m = Message({
                "frontend": "onebot",
                "context": {
                    "group_id": "1064595974", "group_name": "基金群",
                    "user_id": "2571037260", "user_name": "覿爾、明曦",
                    "message_id": "m_curr", "ated": True,
                },
                "request": {"args": "", "command": "", "imgs": []},
            })
            with patch("nemollm.registry.get_registry", return_value=fake_reg):
                runner.run(m, query="")

            self.assertTrue(captured_messages)
            last_user = [cm for cm in captured_messages if cm.role == "user"][-1]
            self.assertIn("帮我开个保证金1w刀的50倍btc空单", last_user.content)
        finally:
            context.msg_store = old_ms
            context.db = old_db

    def test_fmt_time_shows_beijing_and_local_time(self):
        from datetime import datetime, timedelta, timezone
        from core.paper_trading import _fmt_time

        # 2026-12-09 14:48:00 UTC -> 2026-12-09 22:48 Beijing (UTC+8)
        ts = datetime(2026, 12, 9, 14, 48, 0, tzinfo=timezone.utc).timestamp()
        rendered = _fmt_time(ts)
        self.assertIn("12-09 22:48 北京时间", rendered)

        local_dt = datetime.fromtimestamp(ts).astimezone()
        if local_dt.utcoffset() == timedelta(hours=8):
            self.assertIn("UTC+8", rendered)
        else:
            self.assertIn(local_dt.strftime("%m-%d %H:%M"), rendered)
            self.assertIn("本地(UTC", rendered)


if __name__ == "__main__":
    unittest.main()
