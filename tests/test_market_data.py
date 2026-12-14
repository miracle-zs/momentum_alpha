from __future__ import annotations

import sys
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


class MarketDataTests(unittest.TestCase):
    def test_live_decision_matches_full_market_with_ties_and_held_symbols(self) -> None:
        from types import SimpleNamespace
        from momentum_alpha.binance_filters import SymbolFilters
        from momentum_alpha.exchange_info import ExchangeSymbol
        from momentum_alpha.market_data import LiveMarketDataCache, build_live_snapshots
        from momentum_alpha.market_data_snapshots import build_live_market
        from momentum_alpha.market_data_windows import _previous_closed_hour_window_ms
        from momentum_alpha.models import Position, PositionLeg, StrategyState
        from momentum_alpha.runtime import build_runtime, process_runtime_tick
        from momentum_alpha.telemetry import build_market_context_payloads

        now = datetime(2026, 4, 21, 3, 0, tzinfo=timezone.utc)
        cache = LiveMarketDataCache()
        tickers = [
            {"symbol": s, "price": p}
            for s, p in [("Z", "110"), ("A", "110"), ("C", "107"), ("HELD", "102")]
        ]
        cache.daily_open_day = now.date()
        cache.daily_open_prices = {t["symbol"]: Decimal("100") for t in tickers}
        cache.previous_hour_window = _previous_closed_hour_window_ms(now=now)
        cache.previous_hour_lows = dict.fromkeys(cache.daily_open_prices, (True, Decimal("99")))
        params = dict(
            symbols=["Z", "A", "C", "A"], held_symbols={"HELD"},
            client=SimpleNamespace(fetch_ticker_prices=lambda: tickers), now=now,
            market_data_cache=cache,
        )
        snapshots, candidates, count = build_live_market(**params)
        self.assertEqual(count, 4)
        self.assertEqual([s["symbol"] for s in snapshots], ["Z", "A", "C", "HELD"])
        self.assertEqual([s["symbol"] for s in candidates], ["A", "HELD"])
        self.assertEqual(snapshots, build_live_snapshots(**params))
        payloads, gap = build_market_context_payloads(snapshots=snapshots, top_n=2, include_symbols={"HELD"})
        self.assertEqual(list(payloads), ["Z", "A", "HELD"])
        self.assertEqual(gap, Decimal("0"))
        held = Position(
            symbol="HELD", stop_price=Decimal("90"),
            legs=(PositionLeg(
                symbol="HELD", quantity=Decimal("1"), entry_price=Decimal("95"),
                stop_price=Decimal("90"), opened_at=now.replace(hour=1), leg_type="base",
            ),),
        )
        state = StrategyState(current_day=now.date(), previous_leader_symbol="Z", positions={"HELD": held})
        filters = SymbolFilters(step_size=Decimal("0.01"), min_qty=Decimal("0.01"), tick_size=Decimal("0.01"))
        exchange = {s: ExchangeSymbol(s, "TRADING", filters, Decimal("5")) for s in cache.daily_open_prices}
        full, reduced = [
            process_runtime_tick(
                runtime=build_runtime(snapshots=items).with_exchange_symbols(exchange),
                state=state, now=now, last_add_on_hour=2,
            )
            for items in (snapshots, candidates)
        ]
        self.assertEqual(full.decision.new_previous_leader_symbol, "A")
        self.assertEqual(full.decision.updated_stop_prices, {"HELD": Decimal("99")})
        self.assertTrue(full.execution_plan.entry_orders)
        self.assertTrue(full.execution_plan.stop_orders)
        self.assertEqual(full, reduced)

    def test_audit_cut_preserves_ties_leader_and_external_holding(self) -> None:
        from momentum_alpha.market_data import LiveMarketDataCache
        from momentum_alpha.market_data_snapshots import build_live_market
        from momentum_alpha.market_data_windows import _previous_closed_hour_window_ms
        from momentum_alpha.telemetry import build_market_context_payloads

        now = datetime(2026, 4, 21, 3, 0, tzinfo=timezone.utc)
        cache = LiveMarketDataCache()
        cache.daily_open_day = now.date()
        cache.daily_open_prices = dict.fromkeys("ZYXAHD", Decimal("100"))
        cache.previous_hour_window = _previous_closed_hour_window_ms(now=now)
        cache.previous_hour_lows = dict.fromkeys("AH", (True, Decimal("90")))
        params = dict(
            symbols=list("ZYXADZ"), held_symbols={"H"}, client=object(), now=now,
            market_data_cache=cache,
            prefetched_tickers=[
                {"symbol": s, "price": "110" if s in "ZYXA" else "100"} for s in "ZYXADH"
            ],
        )
        full, expected, count = build_live_market(**params)
        reduced, candidates, scanned = build_live_market(**params, audit_top_n=2)
        self.assertEqual(scanned, count)
        self.assertEqual(scanned, 6)
        self.assertEqual([row["symbol"] for row in reduced], list("ZYAH"))
        self.assertEqual(candidates, expected)
        for included in ({"H"}, {"A", "H"}):
            self.assertEqual(
                build_market_context_payloads(snapshots=reduced, top_n=2, include_symbols=included),
                build_market_context_payloads(snapshots=full, top_n=2, include_symbols=included),
            )

    def test_mini_ticker_uses_market_route_on_both_networks(self) -> None:
        from threading import Event
        from momentum_alpha.market_data_ticker_stream import MiniTickerStream

        for testnet, host in [(False, "fstream.binance.com"), (True, "stream.binancefuture.com")]:
            with self.subTest(testnet=testnet):
                urls = []
                updates = []
                logs: list[str] = []

                def runner(*, url, on_message, stop_event, logger):
                    urls.append(url)
                    stop_event.set()
                    on_message([{"e": "24hrMiniTicker", "s": "BTCUSDT", "c": "101", "E": 1787529601000}])

                stream = MiniTickerStream(
                    on_updates=updates.extend, testnet=testnet, websocket_runner=runner, logger=logs.append,
                )
                stream.run_forever(stop_event=Event())
                self.assertEqual(urls, [f"wss://{host}/market/ws/!miniTicker@arr"])
                self.assertEqual([u.close_price for u in updates], [Decimal("101")])
                self.assertIn("event=first-batch updates=1", logs[-1])

    def test_prefetched_batch_only_refetches_missing_held_symbol(self) -> None:
        from unittest.mock import Mock
        from momentum_alpha.market_data import LiveMarketDataCache

        client = Mock()
        client.fetch_ticker_price.return_value = {"symbol": "ETHUSDT", "price": "200"}
        prices = LiveMarketDataCache().latest_prices(
            symbols=["BTCUSDT", "ETHUSDT", "SOLUSDT"], client=client,
            fallback_symbols={"ETHUSDT"},
            prefetched_tickers=[{"symbol": "BTCUSDT", "price": "100"}],
        )
        self.assertEqual(prices, {"BTCUSDT": Decimal("100"), "ETHUSDT": Decimal("200")})
        client.fetch_ticker_prices.assert_not_called()
        client.fetch_ticker_price.assert_called_once_with(symbol="ETHUSDT")

    def test_market_data_split_modules_export_key_entrypoints(self) -> None:
        from momentum_alpha import (
            market_data_cache,
            market_data_klines,
            market_data_snapshots,
            market_data_symbols,
            market_data_windows,
        )

        self.assertTrue(callable(market_data_symbols._resolve_symbols))
        self.assertTrue(callable(market_data_windows._utc_midnight_window_ms))
        self.assertTrue(callable(market_data_klines._fetch_daily_open_klines))
        self.assertTrue(callable(market_data_snapshots._build_live_snapshots))
        self.assertTrue(callable(market_data_cache.LiveMarketDataCache))

    def test_utc_midnight_window_targets_first_utc_minute(self) -> None:
        from momentum_alpha.market_data import utc_midnight_window_ms

        start_ms, end_ms = utc_midnight_window_ms(
            now=datetime(2026, 4, 21, 9, 30, tzinfo=timezone.utc)
        )

        self.assertEqual(start_ms, 1776729600000)
        self.assertEqual(end_ms, 1776729659999)

    def test_live_market_data_cache_deduplicates_requested_symbols(self) -> None:
        from momentum_alpha.market_data import LiveMarketDataCache

        class Client:
            def fetch_exchange_info(self):
                raise AssertionError("explicit symbols should not fetch exchange info")

        cache = LiveMarketDataCache()

        self.assertEqual(
            cache.resolve_symbols(symbols=["BTCUSDT", "ETHUSDT", "BTCUSDT"], client=Client()),
            ["BTCUSDT", "ETHUSDT"],
        )

    def test_previous_hour_empty_response_is_retried_within_the_same_hour(self) -> None:
        from momentum_alpha.market_data import LiveMarketDataCache

        class Client:
            def __init__(self) -> None:
                self.calls = 0

            def fetch_klines(self, **_kwargs):
                self.calls += 1
                return [] if self.calls == 1 else [[0, "100", "110", "95", "105"]]

        now = datetime(2026, 4, 21, 2, 5, tzinfo=timezone.utc)
        cache = LiveMarketDataCache()
        client = Client()

        cache.ensure_previous_hour_lows(symbols={"BTCUSDT"}, client=client, now=now)
        cache.ensure_previous_hour_lows(symbols={"BTCUSDT"}, client=client, now=now)

        self.assertEqual(client.calls, 2)
        self.assertEqual(cache.previous_hour_lows["BTCUSDT"], (True, Decimal("95")))

    def test_build_live_snapshots_skips_unusable_prices(self) -> None:
        from momentum_alpha.market_data import build_live_snapshots

        class Client:
            def fetch_ticker_prices(self):
                return [
                    {"symbol": "BTCUSDT", "price": "105"},
                    {"symbol": "BADUSDT", "price": "not-a-number"},
                ]

            def fetch_klines(self, *, symbol, interval, limit, start_time_ms=None, end_time_ms=None):
                if symbol == "BTCUSDT" and interval == "1m":
                    return [[0, "100", "106", "99", "105", "1", 0, "1", 1, "1", "1", "0"]]
                if symbol == "BTCUSDT" and interval == "1h":
                    return [[0, "100", "106", "95", "105", "1", 0, "1", 1, "1", "1", "0"]]
                return []

        snapshots = build_live_snapshots(
            symbols=["BTCUSDT", "BADUSDT"],
            held_symbols=set(),
            client=Client(),
            now=datetime(2026, 4, 21, 2, 0, tzinfo=timezone.utc),
        )

        self.assertEqual([item["symbol"] for item in snapshots], ["BTCUSDT"])
        self.assertEqual(snapshots[0]["daily_open_price"], Decimal("100"))
        self.assertEqual(snapshots[0]["latest_price"], Decimal("105"))
        self.assertEqual(snapshots[0]["previous_hour_low"], Decimal("95"))

    def test_build_live_snapshots_keeps_held_symbol_in_tracking_universe(self) -> None:
        from momentum_alpha.market_data import build_live_snapshots

        class Client:
            def fetch_ticker_prices(self):
                return [
                    {"symbol": "BTCUSDT", "price": "105"},
                    {"symbol": "ETHUSDT", "price": "205"},
                ]

            def fetch_klines(self, *, symbol, interval, limit, start_time_ms=None, end_time_ms=None):
                if interval == "1m":
                    return [[0, "100" if symbol == "BTCUSDT" else "200", "0", "0", "0"]]
                return [[0, "0", "0", "95" if symbol == "BTCUSDT" else "195", "0"]]

        snapshots = build_live_snapshots(
            symbols=["BTCUSDT"],
            held_symbols={"ETHUSDT"},
            client=Client(),
            now=datetime(2026, 4, 21, 2, 0, tzinfo=timezone.utc),
        )

        self.assertEqual({item["symbol"] for item in snapshots}, {"BTCUSDT", "ETHUSDT"})

    def test_build_live_snapshots_falls_back_to_single_ticker_for_missing_held_symbol(self) -> None:
        from momentum_alpha.market_data import build_live_snapshots

        class Client:
            def __init__(self) -> None:
                self.fallback_calls = []

            def fetch_ticker_prices(self):
                return [{"symbol": "BTCUSDT", "price": "105"}]

            def fetch_ticker_price(self, *, symbol):
                self.fallback_calls.append(symbol)
                return {"symbol": symbol, "price": "205"}

            def fetch_klines(self, *, symbol, interval, limit, start_time_ms=None, end_time_ms=None):
                if interval == "1m":
                    return [[0, "100" if symbol == "BTCUSDT" else "200", "0", "0", "0"]]
                return [[0, "0", "0", "95" if symbol == "BTCUSDT" else "195", "0"]]

        client = Client()
        snapshots = build_live_snapshots(
            symbols=["BTCUSDT"],
            held_symbols={"ETHUSDT"},
            client=client,
            now=datetime(2026, 4, 21, 2, 0, tzinfo=timezone.utc),
        )

        self.assertEqual({item["symbol"] for item in snapshots}, {"BTCUSDT", "ETHUSDT"})
        self.assertEqual(client.fallback_calls, ["ETHUSDT"])

    def test_build_live_snapshots_uses_first_available_daily_minute_for_new_listing_open(self) -> None:
        from momentum_alpha.market_data import build_live_snapshots

        class Client:
            def __init__(self) -> None:
                self.kline_calls = []

            def fetch_ticker_prices(self):
                return [{"symbol": "NEWUSDT", "price": "135"}]

            def fetch_klines(self, *, symbol, interval, limit, start_time_ms=None, end_time_ms=None):
                self.kline_calls.append(
                    {
                        "symbol": symbol,
                        "interval": interval,
                        "limit": limit,
                        "start_time_ms": start_time_ms,
                        "end_time_ms": end_time_ms,
                    }
                )
                if interval == "1m" and start_time_ms == 1776211200000 and end_time_ms == 1776211259999:
                    return []
                if interval == "1m" and start_time_ms == 1776211200000:
                    return [[1776258000000, "100", "136", "99", "135", "1", 0, "1", 1, "1", "1", "0"]]
                if interval == "1h":
                    return [[1776254400000, "105", "136", "104", "135", "1", 0, "1", 1, "1", "1", "0"]]
                return []

        client = Client()

        snapshots = build_live_snapshots(
            symbols=["NEWUSDT"],
            held_symbols=set(),
            client=client,
            now=datetime(2026, 4, 15, 14, 0, tzinfo=timezone.utc),
        )

        self.assertEqual([item["symbol"] for item in snapshots], ["NEWUSDT"])
        self.assertEqual(snapshots[0]["daily_open_price"], Decimal("100"))
        self.assertEqual(client.kline_calls[1]["limit"], 1)
        self.assertEqual(client.kline_calls[1]["start_time_ms"], 1776211200000)

    def test_build_live_snapshots_does_not_use_listing_open_as_daily_open_for_existing_symbol(self) -> None:
        from momentum_alpha.market_data import build_live_snapshots

        class Client:
            def __init__(self) -> None:
                self.kline_calls = []

            def fetch_ticker_prices(self):
                return [{"symbol": "SOLUSDT", "price": "75"}]

            def fetch_klines(self, *, symbol, interval, limit, start_time_ms=None, end_time_ms=None):
                self.kline_calls.append(
                    {
                        "symbol": symbol,
                        "interval": interval,
                        "limit": limit,
                        "start_time_ms": start_time_ms,
                        "end_time_ms": end_time_ms,
                    }
                )
                if interval == "1m" and start_time_ms == 1776211200000 and end_time_ms == 1776211259999:
                    return []
                if interval == "1m" and start_time_ms == 0:
                    return [[0, "3.2002", "4", "3", "3.5", "1", 0, "1", 1, "1", "1", "0"]]
                if interval == "1m" and start_time_ms == 1776211200000:
                    return [[1776213000000, "74.50", "75.20", "74.10", "75", "1", 0, "1", 1, "1", "1", "0"]]
                if interval == "1h":
                    return [[1776254400000, "74.8", "75.2", "74.0", "75", "1", 0, "1", 1, "1", "1", "0"]]
                return []

        client = Client()

        snapshots = build_live_snapshots(
            symbols=["SOLUSDT"],
            held_symbols=set(),
            client=client,
            now=datetime(2026, 4, 15, 14, 0, tzinfo=timezone.utc),
        )

        self.assertEqual([item["symbol"] for item in snapshots], ["SOLUSDT"])
        self.assertEqual(snapshots[0]["daily_open_price"], Decimal("74.50"))
        self.assertNotIn(0, [call["start_time_ms"] for call in client.kline_calls if call["interval"] == "1m"])

    def test_mini_ticker_update_parsing(self) -> None:
        from momentum_alpha.market_data_ticker_stream import parse_mini_ticker_update, parse_mini_ticker_updates

        valid_raw = {
            "e": "24hrMiniTicker",
            "E": 1776211200000,
            "s": "BTCUSDT",
            "c": "65000.5",
            "o": "64000.0",
            "h": "66000.0",
            "l": "63500.0",
        }
        update = parse_mini_ticker_update(valid_raw)
        self.assertIsNotNone(update)
        self.assertEqual(update.symbol, "BTCUSDT")
        self.assertEqual(update.close_price, Decimal("65000.5"))
        self.assertEqual(update.open_price, Decimal("64000.0"))

        # Batch parsing (raw list and combined stream dict)
        updates1 = parse_mini_ticker_updates([valid_raw, {"e": "unknown"}])
        self.assertEqual(len(updates1), 1)

        updates2 = parse_mini_ticker_updates({"stream": "!miniTicker@arr", "data": [valid_raw]})
        self.assertEqual(len(updates2), 1)

    def test_live_market_data_cache_uses_mini_ticker_stream_fast_path(self) -> None:
        import threading
        from momentum_alpha.market_data import LiveMarketDataCache
        from momentum_alpha.market_data_ticker_stream import MiniTickerStream, MiniTickerUpdate

        cache = LiveMarketDataCache()
        now = datetime(2026, 4, 15, 14, 0, 0, tzinfo=timezone.utc)

        class MockRunner:
            def __call__(self, *, url, on_message, stop_event, logger=None):
                on_message([
                    {"e": "24hrMiniTicker", "E": int(now.timestamp() * 1000), "s": "BTCUSDT", "c": "100.5"},
                    {"e": "24hrMiniTicker", "E": int(now.timestamp() * 1000), "s": "ETHUSDT", "c": "200.5"},
                ])
                stop_event.wait(timeout=0.5)

        class Client:
            def fetch_ticker_prices(self):
                raise AssertionError("REST fetch_ticker_prices should not be called when stream is fresh")

        def factory(on_updates, testnet, logger):
            return MiniTickerStream(on_updates=on_updates, testnet=testnet, logger=logger, websocket_runner=MockRunner())

        cache.start_mini_ticker_stream(stream_factory=factory)
        try:
            prices = cache.latest_prices(
                symbols=["BTCUSDT", "ETHUSDT"],
                client=Client(),
                now=now,
            )
            self.assertEqual(prices["BTCUSDT"], Decimal("100.5"))
            self.assertEqual(prices["ETHUSDT"], Decimal("200.5"))
        finally:
            cache.stop_mini_ticker_stream()

    def test_live_market_data_cache_falls_back_to_rest_when_stream_is_stale(self) -> None:
        from momentum_alpha.market_data import LiveMarketDataCache
        from momentum_alpha.market_data_ticker_stream import MiniTickerUpdate

        cache = LiveMarketDataCache()
        # Fake an active stream handle
        cache.mini_ticker_stream_handle = type("Handle", (), {"stop": lambda self: None})()
        stale_time = datetime(2026, 4, 15, 13, 0, 0, tzinfo=timezone.utc)
        cache.record_mini_ticker_updates([
            MiniTickerUpdate(
                symbol="BTCUSDT",
                close_price=Decimal("100"),
                open_price=None,
                high_price=None,
                low_price=None,
                observed_at=stale_time,
            )
        ])

        now = datetime(2026, 4, 15, 14, 0, 0, tzinfo=timezone.utc)
        rest_called = False

        class Client:
            def fetch_ticker_prices(self):
                nonlocal rest_called
                rest_called = True
                return [{"symbol": "BTCUSDT", "price": "105"}]

        prices = cache.latest_prices(
            symbols=["BTCUSDT"],
            client=Client(),
            now=now,
            max_stream_age_seconds=15,
        )
        self.assertTrue(rest_called)
        self.assertEqual(prices["BTCUSDT"], Decimal("105"))
