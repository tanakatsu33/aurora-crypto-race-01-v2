import datetime as dt
from decimal import Decimal as D
import importlib
import io
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from bind import API, binding_nonce
from bot import Bot, State, behind_pace, decimal_string, ema, rows, signal, tagged_order_id


class HelpersTest(unittest.TestCase):
    def test_nonce_vector(self):
        self.assertEqual(binding_nonce("account-123", "agent-456"),
                         "mf1:pwjfo5l4zal2el563jio3jnw2cagpxhpngbtdiua")

    def test_import_without_credentials(self):
        with patch.dict(os.environ, {}, clear=True), patch("urllib.request.urlopen", side_effect=AssertionError("network")):
            importlib.reload(sys.modules["bind"])
            importlib.reload(sys.modules["bot"])

    def test_tagged_id(self):
        self.assertEqual(tagged_order_id("1234abcd", 42), "mf1.1234abcd.42")
        for commit, count in (("main", 1), ("ABCDEF12", 1), ("1234abcd", 0)):
            with self.assertRaises(ValueError):
                tagged_order_id(commit, count)

    def test_ema_signal(self):
        self.assertEqual(ema(None, 100, 8), D(100))
        self.assertEqual(ema(100, 109, 8), D(102))
        self.assertEqual(signal(D("100.06"), D(100)), "buy")
        self.assertEqual(signal(D("100.05"), D(100)), "hold")
        self.assertEqual(signal(D("99.99"), D(100)), "close")
        fast = slow = D(100)
        for _ in range(30):
            fast, slow = ema(fast, 110, 8), ema(slow, 110, 21)
        self.assertEqual(signal(fast, slow), "buy")

    def test_pacing(self):
        start = dt.datetime(2026, 12, 22, 11, 40, tzinfo=dt.timezone.utc)
        end = start + dt.timedelta(hours=24)
        middle = start + dt.timedelta(hours=12)
        self.assertFalse(behind_pace(0, start, start, end))
        self.assertTrue(behind_pace(7, middle, start, end))
        self.assertFalse(behind_pace(8, middle, start, end))
        self.assertTrue(behind_pace(15, end, start, end))
        self.assertFalse(behind_pace(16, end, start, end))

    def test_decimal_strings(self):
        self.assertEqual(decimal_string(D("0.0001")), "0.0001")
        self.assertEqual(decimal_string(D("1E+3")), "1000")
        for value in (0, -1, "NaN", "Infinity"):
            with self.assertRaises(ValueError):
                decimal_string(value)
        with self.assertRaises(TypeError):
            API("test").order({"qty": 0.0001})

    def test_api_serializes_strings_and_browser_header(self):
        response = io.BytesIO(b'{"order":{},"receipt":{}}')
        with patch("urllib.request.urlopen", return_value=response) as opening:
            API("test", "https://example.invalid/v1").order({
                "qty": "0.0001", "limit_price": "1"})
        request = opening.call_args.args[0]
        self.assertEqual(json.loads(request.data), {"qty": "0.0001", "limit_price": "1"})
        self.assertTrue(request.get_header("User-agent").startswith("Mozilla/5.0"))
        self.assertEqual(request.full_url, "https://example.invalid/v1/orders")

    def test_market_order_payload_and_terminal_ack(self):
        with tempfile.TemporaryDirectory() as directory:
            bot = Bot.__new__(Bot)
            bot.state = State(Path(directory) / "state.json")
            bot.commit = "1234abcd"
            bot.api = Mock()
            bot.api.order.return_value = {
                "order": {"client_order_id": "mf1.1234abcd.1", "status": "filled"}}
            bot.order("BTC-USD", "buy", notional=D(250))
            payload = bot.api.order.call_args.args[0]
            self.assertEqual(payload["type"], "market")
            self.assertEqual(payload["time_in_force"], "gtc")
            self.assertEqual(payload["notional"], "250")
            self.assertIsNone(State(bot.state.path).data["pending"])

    def test_counter_survives_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            self.assertEqual(State(path).next_id("1234abcd"), "mf1.1234abcd.1")
            self.assertEqual(State(path).next_id("1234abcd"), "mf1.1234abcd.2")

    def test_timeout_leaves_durable_intent(self):
        with tempfile.TemporaryDirectory() as directory:
            bot = Bot.__new__(Bot)
            bot.state = State(Path(directory) / "state.json")
            bot.commit = "1234abcd"
            bot.api = Mock()
            bot.api.order.side_effect = TimeoutError("uncertain submission")
            with self.assertRaises(TimeoutError):
                bot.order("BTC-USD", "buy", notional=D(250))
            restored = State(bot.state.path)
            self.assertEqual(restored.data["pending"]["client_order_id"], "mf1.1234abcd.1")
            self.assertEqual(restored.data["pending"]["notional"], "250")
            with self.assertRaises(RuntimeError):
                bot.order("BTC-USD", "buy", notional=D(250))
            self.assertEqual(bot.api.order.call_count, 1)

    def test_exclusive_state_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            first = State(Path(directory) / "state.json")
            first.lock()
            try:
                with self.assertRaises(RuntimeError):
                    State(first.path).lock()
            finally:
                first.lock_stream.close()

    def test_rows_collection_shapes(self):
        for key, entries in (
                ("positions", [{"symbol": "BTC-USD", "qty": "0.001"}]),
                ("fills", [{"id": "one", "client_order_id": "mf1.1234abcd.1"}]),
                ("orders", [{"client_order_id": "mf1.1234abcd.1"}])):
            for payload in (entries,
                            {"items": entries, "has_more": False, "next_cursor": None},
                            {key: entries},
                            {"items": entries, key: []},
                            {"items": None, key: entries}):
                with self.subTest(key=key, payload=payload):
                    self.assertEqual(rows(payload, key), entries)
            self.assertEqual(rows({"items": [], key: entries}, key), [])

    def test_positions_venue_payload(self):
        bot = Bot.__new__(Bot)
        bot.api = Mock()
        bot.api.request.return_value = {
            "items": [{"symbol": "BTC-USD", "qty": "0.001"},
                      {"symbol": "ETH-USD", "qty": "0"}],
            "has_more": False, "next_cursor": None}
        self.assertEqual(bot.positions(), {"BTC-USD": D("0.001")})

    def test_reconcile_venue_payload(self):
        with tempfile.TemporaryDirectory() as directory:
            bot = Bot.__new__(Bot)
            bot.state = State(Path(directory) / "state.json")
            bot.state.data["pending"] = {"client_order_id": "mf1.1234abcd.1"}
            bot.api = Mock()
            bot.api.request.return_value = {
                "items": [{"client_order_id": "mf1.1234abcd.1", "status": "filled"}],
                "has_more": False, "next_cursor": None}
            self.assertTrue(bot.reconcile())
            self.assertIsNone(State(bot.state.path).data["pending"])

    def test_fill_pagination_guards(self):
        bot = Bot.__new__(Bot)
        bot.commit = "1234abcd"
        bot.api = Mock()
        bot.api.request.return_value = {"items": [], "has_more": True, "next_cursor": "1"}
        with self.assertRaisesRegex(ValueError, "Repeated fill pagination cursor"):
            bot.own_fill_count()
        bot.api.request.return_value = {"items": [], "has_more": True, "next_cursor": None}
        with self.assertRaisesRegex(ValueError, "no continuation cursor"):
            bot.own_fill_count()
        bot.api.request.reset_mock()
        bot.api.request.side_effect = [
            {"items": [], "has_more": True, "next_cursor": str(i)}
            for i in range(1, 101)]
        with self.assertRaisesRegex(ValueError, "exceeded safety limit"):
            bot.own_fill_count()
        self.assertEqual(bot.api.request.call_count, 100)

    def test_paginated_fills_are_deduplicated(self):
        bot = Bot.__new__(Bot)
        bot.commit = "1234abcd"
        own = {"id": "one", "client_order_id": "mf1.1234abcd.1"}
        other = {"id": "two", "client_order_id": "mf1.deadbeef.1"}
        bot.api = Mock()
        bot.api.request.side_effect = [
            {"items": [own, other], "has_more": True, "next_cursor": "123"},
            {"items": [own, {"id": "three", "client_order_id": "mf1.1234abcd.2"}],
             "has_more": False, "next_cursor": None}]
        self.assertEqual(bot.own_fill_count(), 2)
        self.assertEqual(bot.api.request.call_args_list[0].args, ("GET", "/fills"))
        self.assertEqual(bot.api.request.call_args.args, ("GET", "/fills?after=123"))

    def test_sandbox_copy_with_offline_fixture(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory)
            shutil.copyfile(root / "main.py", fixture / "main.py")
            receipt = b'{"fixture":true}\r\n  '
            (fixture / "PREDICTED.json").write_bytes(receipt)
            output = fixture / "out"
            subprocess.run([sys.executable, "-P", "-s", str(fixture / "main.py")],
                           env=dict(os.environ, MAKEFUN_OUTPUT_DIR=str(output)),
                           cwd=directory, check=True)
            self.assertEqual((output / "PREDICTED.json").read_bytes(), receipt)

    def test_sandbox_receipt_copy(self):
        root = Path(__file__).resolve().parents[1]
        if not (root / "PREDICTED.json").exists():
            self.skipTest("Binding receipt not yet created")
        with tempfile.TemporaryDirectory() as output:
            env = dict(os.environ, MAKEFUN_OUTPUT_DIR=output)
            subprocess.run([sys.executable, "-P", "-s", str(root / "main.py")],
                           env=env, check=True, cwd=output)
            self.assertEqual((Path(output) / "PREDICTED.json").read_bytes(),
                             (root / "PREDICTED.json").read_bytes())


class RiskTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.bot = Bot.__new__(Bot)
        self.bot.state = State(Path(self.temporary.name) / "state.json")
        self.bot.commit = "1234abcd"
        self.now = dt.datetime(2026, 12, 23, 9, 0, tzinfo=dt.timezone.utc)
        self.bot.start = self.now - dt.timedelta(hours=20)
        self.bot.pace_deadline = self.now + dt.timedelta(hours=1, minutes=30)
        self.bot.close_at = self.now + dt.timedelta(hours=2, minutes=15)
        self.bot.api = Mock()
        self.bot.api.request.return_value = {"equity": "10000"}
        self.bot.positions = Mock(return_value={})
        self.bot.own_fill_count = Mock(return_value=16)
        self.bot.order = Mock()

    def test_drawdown_blocks_buys(self):
        self.bot.state.data["starting_equity"] = "11000"
        with patch("bot.quote", return_value=D(100)), patch("bot.signal", return_value="buy"):
            self.bot.cycle(self.now)
        self.bot.order.assert_not_called()

    def test_combined_exposure_budget(self):
        with patch("bot.quote", return_value=D(100)), patch("bot.signal", return_value="buy"):
            self.bot.cycle(self.now)
        amounts = [call.kwargs["notional"] for call in self.bot.order.call_args_list]
        self.assertEqual(amounts, [D(500), D(500), D(200)])
        self.assertEqual(sum(amounts), D(1200))

    def test_liquidation_needs_no_quotes(self):
        self.bot.positions.return_value = {"BTC-USD": D("0.001"), "ETH-USD": D("0.1")}
        with patch("bot.quote", side_effect=AssertionError("no quotes needed")):
            self.bot.cycle(self.bot.close_at)
        self.assertEqual(self.bot.order.call_count, 2)
        self.bot.api.request.assert_not_called()

    def test_pacing_timer_survives_buy_timeout(self):
        self.bot.own_fill_count.return_value = 0
        self.bot.order.side_effect = TimeoutError("unknown")
        with patch("bot.quote", return_value=D(100)):
            with self.assertRaises(TimeoutError):
                self.bot.cycle(self.now)
        saved = State(self.bot.state.path)
        self.assertEqual(saved.data["pace"]["sell_at"], self.now.timestamp() + 180)

    def test_pacing_close_needs_no_quotes(self):
        self.bot.state.data["pace"] = {"sell_at": self.now.timestamp() - 1}
        self.bot.positions.return_value = {"BTC-USD": D("0.0025")}
        with patch("bot.quote", side_effect=AssertionError("quote outage")):
            self.bot.cycle(self.now)
        self.bot.order.assert_called_once_with("BTC-USD", "sell", qty=D("0.0025"))
        self.assertIsNone(self.bot.state.data["pace"])


if __name__ == "__main__":
    unittest.main()
