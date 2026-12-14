from __future__ import annotations

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


class PollWorkerTests(unittest.TestCase):
    def test_poll_only_rewrites_add_on_hour_when_it_advances(self) -> None:
        from momentum_alpha.poll_worker import run_forever
        from momentum_alpha.runtime_schema import _connect, bootstrap_runtime_db
        from momentum_alpha.runtime_store import RuntimeStateStore

        exchange_info = self._exchange_info()

        class Client:
            def fetch_exchange_info(self):
                return exchange_info

        first = datetime(2026, 4, 21, 1, 59, tzinfo=timezone.utc)
        times = iter(first + timedelta(minutes=i) for i in range(3))
        with TemporaryDirectory() as tmpdir:
            store = RuntimeStateStore(Path(tmpdir) / "runtime.db")
            bootstrap_runtime_db(path=store.path)
            with _connect(store.path) as db:
                db.execute("CREATE TABLE saved_hours(hour INTEGER)")
                db.execute("""
                    CREATE TRIGGER log_saved_hour AFTER INSERT ON strategy_state
                    BEGIN
                        INSERT INTO saved_hours VALUES (json_extract(NEW.payload_json, '$.last_add_on_hour'));
                    END
                """)
            with patch("momentum_alpha.poll_worker_core_live.build_live_market", return_value=([], [], 0)):
                run_forever(
                    symbols=["BTCUSDT"], previous_leader_symbol=None, submit_orders=False,
                    runtime_state_store=store, client_factory=Client, broker_factory=lambda client: object(),
                    now_provider=lambda: next(times), sleep_fn=lambda seconds: None,
                    logger=lambda message: None, max_ticks=3,
                )
            with _connect(store.path) as db:
                hours = db.execute("SELECT hour FROM saved_hours ORDER BY rowid").fetchall()
            self.assertEqual(hours, [(1,), (1,), (2,), (2,)])
            self.assertEqual(store.load().last_add_on_hour, 2)

    def test_poll_timing_partitions_elapsed_time_and_accumulates_repeated_stages(self) -> None:
        from momentum_alpha.telemetry import PollTiming

        with patch("momentum_alpha.telemetry.perf_counter_ns", side_effect=[
            0, 1_000_000, 5_000_000, 11_000_000, 13_000_000,
        ]):
            timing = PollTiming()
            timing.switch("risk")
            timing.switch("replace_stops")
            timing.switch("risk")
            metrics = timing.metrics()
        self.assertEqual(metrics["elapsed_ms"], 13)
        self.assertEqual(metrics["stage_ms"], {"setup": 1, "risk": 6, "replace_stops": 6})

    def test_poll_timing_persisted_on_failure_and_next_success(self) -> None:
        from momentum_alpha.audit import AuditRecorder
        from momentum_alpha.poll_worker import run_forever
        from momentum_alpha.runtime_store import fetch_recent_audit_events

        now = datetime(2026, 4, 21, 1, 1, 0, 1500, tzinfo=timezone.utc)
        times = iter([now, now, now, now + timedelta(minutes=1)])
        logs: list[str] = []

        class Client:
            supports_concurrent_requests = True
            attempts = 0

            def fetch_exchange_info(self):
                return exchange_info

            def fetch_ticker_prices(self):
                self.attempts += 1
                if self.attempts == 1:
                    raise TimeoutError("ticker timeout")
                return []

            def fetch_klines(self, **kwargs):
                return []

        exchange_info = self._exchange_info()
        with TemporaryDirectory() as tmpdir:
            db = Path(tmpdir) / "runtime.db"
            run_forever(
                symbols=["BTCUSDT"], previous_leader_symbol=None, submit_orders=False,
                runtime_state_store=None, client_factory=Client, broker_factory=lambda client: object(),
                now_provider=lambda: next(times), sleep_fn=lambda seconds: None, max_ticks=2,
                logger=logs.append, audit_recorder=AuditRecorder(runtime_db_path=db, source="poll"),
            )
            events = {row["event_type"]: row["payload"] for row in fetch_recent_audit_events(path=db)}
        self.assertEqual(events["poll_error"]["failed_stage"], "account_and_tickers")
        self.assertEqual(events["poll_error"]["message"], "ticker timeout")
        self.assertNotIn("decision", events["poll_error"]["stage_ms"])
        tick = events["poll_tick"]
        self.assertEqual(tick["start_delay_ms"], 1.5)
        self.assertAlmostEqual(sum(tick["stage_ms"].values()), tick["elapsed_ms"], delta=0.01)
        self.assertTrue({"account_and_tickers", "market", "decision", "risk", "audit"} <= tick["stage_ms"].keys())
        self.assertNotIn("submit_orders", tick["stage_ms"])
        self.assertEqual(sum("event=tick-timing " in line for line in logs), 1)

    @staticmethod
    def _exchange_info() -> dict:
        return {
            "symbols": [
                {
                    "symbol": symbol,
                    "contractType": "PERPETUAL",
                    "quoteAsset": "USDT",
                    "status": "TRADING",
                    "filters": [
                        {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                        {"filterType": "MARKET_LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                        {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                        {"filterType": "MIN_NOTIONAL", "notional": "5"},
                    ],
                }
                for symbol in ("BTCUSDT", "ETHUSDT")
            ]
        }

    @staticmethod
    def _leader_change_market() -> tuple[list[dict], list[dict], int]:
        snapshots = [
            {
                "symbol": "BTCUSDT",
                "daily_open_price": Decimal("100"),
                "latest_price": Decimal("115"),
                "previous_hour_low": Decimal("108"),
                "current_hour_low": Decimal("112"),
                "tradable": True,
                "has_previous_hour_candle": True,
            },
            {
                "symbol": "ETHUSDT",
                "daily_open_price": Decimal("100"),
                "latest_price": Decimal("120"),
                "previous_hour_low": Decimal("110"),
                "current_hour_low": Decimal("116"),
                "tradable": True,
                "has_previous_hour_candle": True,
            },
        ]

        return snapshots, snapshots[1:], len(snapshots)

    def test_poll_worker_exports_live_entrypoints(self) -> None:
        from momentum_alpha import poll_worker

        self.assertTrue(callable(poll_worker.run_once))
        self.assertTrue(callable(poll_worker.run_once_live))
        self.assertTrue(callable(poll_worker.run_forever))
        self.assertTrue(hasattr(poll_worker, "RunOnceResult"))

    def test_continuous_poll_preconnects_off_the_scheduler_thread(self) -> None:
        from threading import Event, current_thread
        from momentum_alpha.poll_worker import run_forever

        started = Event()
        workers = []

        class Client:
            def preconnect(self, *, connections: int) -> None:
                workers.append((current_thread(), connections))
                started.set()

        now = datetime(2026, 4, 21, 1, 0, 56, tzinfo=timezone.utc)
        with (
            patch("momentum_alpha.poll_worker_loop.LiveMarketDataCache"),
            patch("momentum_alpha.poll_worker_loop.LiveAccountStateCache"),
            patch("momentum_alpha.poll_worker_loop.run_loop") as loop,
        ):
            run_forever(
                symbols=["BTCUSDT"], previous_leader_symbol=None, submit_orders=False,
                runtime_state_store=None, client_factory=Client, broker_factory=lambda client: object(),
                now_provider=lambda: now, logger=lambda line: None,
            )
            loop.call_args.kwargs["on_prepare"](now)
            self.assertTrue(started.wait(timeout=2))
            self.assertIsNot(workers[0][0], current_thread())
            self.assertEqual(workers[0][1], 2)

    def test_parallel_market_read_matches_serial_decision_and_request_count(self) -> None:
        from threading import Barrier
        from unittest.mock import Mock
        from momentum_alpha.market_data import LiveMarketDataCache
        from momentum_alpha.market_data_windows import _previous_closed_hour_window_ms
        from momentum_alpha.poll_worker_core_live import run_once_live

        now = datetime(2026, 4, 21, 1, 1, tzinfo=timezone.utc)
        symbols = ["BTCUSDT", "ETHUSDT"]
        results = []
        for parallel, stream in [(False, False), (True, False), (True, True)]:
            barrier = Barrier(2, timeout=2) if parallel and not stream else None
            cache = LiveMarketDataCache()
            cache.daily_open_day = now.date()
            cache.daily_open_prices = dict.fromkeys(symbols, Decimal("100"))
            cache.previous_hour_window = _previous_closed_hour_window_ms(now=now)
            cache.previous_hour_lows = dict.fromkeys(symbols, (True, Decimal("90")))
            if stream:
                cache.mini_ticker_stream_handle = object()
                cache.stream_latest_prices = {s: (Decimal(p), now) for s, p in zip(symbols, ["115", "120"])}

            def account():
                if barrier:
                    barrier.wait()
                return {"positions": []}

            def tickers():
                if barrier:
                    barrier.wait()
                return [{"symbol": "BTCUSDT", "price": "115"}, {"symbol": "ETHUSDT", "price": "120"}]

            client = Mock(spec=["fetch_account_info", "fetch_ticker_prices", "fetch_exchange_info"])
            client.supports_concurrent_requests = parallel
            client.fetch_exchange_info.return_value = self._exchange_info()
            client.fetch_account_info.side_effect = account
            client.fetch_ticker_prices.side_effect = tickers
            logs: list[str] = []
            result = run_once_live(
                symbols=symbols, now=now, previous_leader_symbol="BTCUSDT",
                client=client, broker=object(), submit_orders=False, market_data_cache=cache,
                logger=logs.append,
            )
            timings = [line for line in logs if "event=parallel-account-tickers" in line]
            self.assertEqual(len(timings), 1 if parallel and not stream else 0)
            for line in timings:
                self.assertGreaterEqual(float(line.split("elapsed_ms=")[1]), 0)
            client.fetch_account_info.assert_called_once()
            self.assertEqual(client.fetch_ticker_prices.call_count, 0 if stream else 1)
            results.append(result.runtime_result)
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0], results[2])
        self.assertEqual(results[0].decision.new_previous_leader_symbol, "ETHUSDT")

    def test_parallel_read_failure_stops_before_orders(self) -> None:
        from unittest.mock import Mock
        from momentum_alpha.market_data import LiveMarketDataCache
        from momentum_alpha.poll_worker_core_live import run_once_live

        for failure in ("account", "ticker"):
            with self.subTest(failure=failure):
                client = Mock(supports_concurrent_requests=True)
                account = Mock()
                broker = Mock()
                if failure == "account":
                    account.snapshot.side_effect = TimeoutError("account")
                else:
                    client.fetch_ticker_prices.side_effect = TimeoutError("ticker")
                with self.assertRaisesRegex(TimeoutError, failure):
                    run_once_live(
                        symbols=["BTCUSDT"], now=datetime(2026, 4, 21, 1, 1, tzinfo=timezone.utc),
                        previous_leader_symbol=None, client=client, broker=broker, submit_orders=True,
                        restore_positions=True, execute_stop_replacements=True,
                        market_data_cache=LiveMarketDataCache(), account_state_cache=account,
                    )
                client.fetch_ticker_prices.assert_called_once()
                account.snapshot.assert_called_once()
                self.assertEqual(broker.method_calls, [])

    def test_shutdown_signal_handler_only_requests_graceful_stop(self) -> None:
        from threading import Event

        from momentum_alpha.poll_worker_loop import _install_shutdown_handlers

        class FakeSignalModule:
            SIGINT = 2
            SIGTERM = 15

            def __init__(self) -> None:
                self.handlers = {}
                self.restored = []

            def getsignal(self, signum):
                return f"previous-{signum}"

            def signal(self, signum, handler):
                if isinstance(handler, str):
                    self.restored.append((signum, handler))
                else:
                    self.handlers[signum] = handler

        stop_event = Event()
        signal_module = FakeSignalModule()
        restore = _install_shutdown_handlers(
            shutdown_requested=stop_event,
            signal_module=signal_module,
            is_main_thread=lambda: True,
        )

        signal_module.handlers[signal_module.SIGTERM](signal_module.SIGTERM, None)

        self.assertTrue(stop_event.is_set())

        restore()
        self.assertEqual(
            signal_module.restored,
            [
                (signal_module.SIGTERM, "previous-15"),
                (signal_module.SIGINT, "previous-2"),
            ],
        )

    def test_run_forever_validates_strategy_config_before_creating_client(self) -> None:
        from momentum_alpha.poll_worker import run_forever

        client_factory_calls = []

        with patch.dict(os.environ, {"STOP_BUDGET_USDT": "invalid"}):
            with self.assertRaisesRegex(ValueError, "STOP_BUDGET_USDT"):
                run_forever(
                    symbols=["BTCUSDT"],
                    previous_leader_symbol=None,
                    submit_orders=False,
                    runtime_state_store=None,
                    client_factory=lambda: client_factory_calls.append(True),
                    broker_factory=lambda client: object(),
                    now_provider=lambda: datetime(2026, 4, 21, 1, 0, tzinfo=timezone.utc),
                    sleep_fn=lambda seconds: None,
                    max_ticks=0,
                )

        self.assertEqual(client_factory_calls, [])

    def test_run_forever_restores_current_hour_add_on_guard_after_restart(self) -> None:
        from momentum_alpha.execution import ExecutionPlan
        from momentum_alpha.models import StrategyState, TickDecision
        from momentum_alpha.poll_worker import RunOnceResult, run_forever
        from momentum_alpha.runtime import RuntimeTickResult
        from momentum_alpha.runtime_store import RuntimeStateStore
        from momentum_alpha.strategy_state_codec import StoredStrategyState

        calls = []

        class Client:
            def fetch_exchange_info(self):
                return {"symbols": []}

        def live_runner(**kwargs):
            calls.append(kwargs["last_add_on_hour"])
            return RunOnceResult(
                runtime_result=RuntimeTickResult(
                    decision=TickDecision(
                        base_entries=[],
                        add_on_entries=[],
                        updated_stop_prices={},
                        new_previous_leader_symbol=None,
                        new_last_add_on_hour=1,
                    ),
                    execution_plan=ExecutionPlan(entry_orders=[], stop_orders=[]),
                    next_state=StrategyState(
                        current_day=datetime(2026, 4, 21, tzinfo=timezone.utc).date(),
                        previous_leader_symbol=None,
                    ),
                ),
                broker_responses=[],
                stop_replacements=[],
            )

        with TemporaryDirectory() as tmpdir:
            store = RuntimeStateStore(Path(tmpdir) / "runtime.db")
            store.save(
                StoredStrategyState(
                    current_day="2026-04-21",
                    previous_leader_symbol=None,
                    last_add_on_hour=1,
                )
            )
            run_forever(
                symbols=["BTCUSDT"],
                previous_leader_symbol=None,
                submit_orders=False,
                runtime_state_store=store,
                client_factory=lambda: Client(),
                broker_factory=lambda client: object(),
                now_provider=lambda: datetime(2026, 4, 21, 1, 30, tzinfo=timezone.utc),
                sleep_fn=lambda seconds: None,
                max_ticks=1,
                run_once_live_fn=live_runner,
            )
            loaded = store.load()

        self.assertEqual(calls, [1])
        self.assertEqual(loaded.last_add_on_hour, 1)

    def test_run_forever_passes_last_add_on_hour_to_live_runner(self) -> None:
        from momentum_alpha.execution import ExecutionPlan
        from momentum_alpha.models import StrategyState, TickDecision
        from momentum_alpha.poll_worker import RunOnceResult, run_forever
        from momentum_alpha.runtime import RuntimeTickResult

        calls = []

        class Client:
            def fetch_exchange_info(self):
                return {
                    "symbols": [
                        {
                            "symbol": "BTCUSDT",
                            "contractType": "PERPETUAL",
                            "quoteAsset": "USDT",
                            "status": "TRADING",
                            "filters": [
                                {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                                {"filterType": "MARKET_LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                                {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                            ],
                        }
                    ]
                }

        class Broker:
            pass

        def live_runner(**kwargs):
            calls.append(kwargs["last_add_on_hour"])
            decision = TickDecision(
                base_entries=[],
                add_on_entries=[],
                updated_stop_prices={},
                new_previous_leader_symbol=None,
                new_last_add_on_hour=2,
            )
            state = StrategyState(
                current_day=datetime(2026, 4, 21, tzinfo=timezone.utc).date(),
                previous_leader_symbol=None,
            )
            return RunOnceResult(
                runtime_result=RuntimeTickResult(
                    decision=decision,
                    execution_plan=ExecutionPlan(entry_orders=[], stop_orders=[]),
                    next_state=state,
                ),
                broker_responses=[],
                stop_replacements=[],
            )

        times = [
            datetime(2026, 4, 21, 1, 0, tzinfo=timezone.utc),
            datetime(2026, 4, 21, 2, 0, tzinfo=timezone.utc),
        ]

        run_forever(
            symbols=["BTCUSDT"],
            previous_leader_symbol=None,
            submit_orders=False,
            runtime_state_store=None,
            client_factory=lambda: Client(),
            broker_factory=lambda client: Broker(),
            now_provider=lambda: times.pop(0),
            sleep_fn=lambda seconds: None,
            max_ticks=2,
            run_once_live_fn=live_runner,
        )

        self.assertEqual(calls, [0, 2])

    def test_run_forever_keeps_add_on_hour_when_add_on_entry_submission_is_retryable(self) -> None:
        from momentum_alpha.execution import ExecutionPlan
        from momentum_alpha.models import EntryIntent, StrategyState, TickDecision
        from momentum_alpha.poll_worker import RunOnceResult, run_forever
        from momentum_alpha.runtime import RuntimeTickResult

        calls = []

        class Client:
            def fetch_exchange_info(self):
                return {
                    "symbols": [
                        {
                            "symbol": "BTCUSDT",
                            "contractType": "PERPETUAL",
                            "quoteAsset": "USDT",
                            "status": "TRADING",
                            "filters": [
                                {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                                {"filterType": "MARKET_LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                                {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                            ],
                        }
                    ]
                }

        class Broker:
            pass

        def live_runner(**kwargs):
            calls.append(kwargs["last_add_on_hour"])
            decision = TickDecision(
                base_entries=[],
                add_on_entries=[EntryIntent(symbol="BTCUSDT", stop_price=Decimal("61000"), leg_type="add_on")],
                updated_stop_prices={},
                new_previous_leader_symbol="BTCUSDT",
                new_last_add_on_hour=2,
            )
            state = StrategyState(
                current_day=datetime(2026, 4, 21, tzinfo=timezone.utc).date(),
                previous_leader_symbol="BTCUSDT",
            )
            return RunOnceResult(
                runtime_result=RuntimeTickResult(
                    decision=decision,
                    execution_plan=ExecutionPlan(entry_orders=[], stop_orders=[]),
                    next_state=state,
                ),
                broker_responses=[],
                stop_replacements=[],
                entry_order_failures=[
                    {
                        "symbol": "BTCUSDT",
                        "clientOrderId": "ma_260421020000_BTCUSDT_a00e",
                        "status": "SUBMIT_FAILED",
                        "retryable": True,
                    }
                ],
            )

        times = [
            datetime(2026, 4, 21, 1, 59, tzinfo=timezone.utc),
            datetime(2026, 4, 21, 2, 0, tzinfo=timezone.utc),
        ]

        run_forever(
            symbols=["BTCUSDT"],
            previous_leader_symbol=None,
            submit_orders=True,
            runtime_state_store=None,
            client_factory=lambda: Client(),
            broker_factory=lambda client: Broker(),
            now_provider=lambda: times.pop(0),
            sleep_fn=lambda seconds: None,
            max_ticks=2,
            run_once_live_fn=live_runner,
        )

        self.assertEqual(calls, [1, 1])

    def test_run_forever_advances_add_on_hour_after_deterministic_rejection(self) -> None:
        from types import SimpleNamespace

        from momentum_alpha.execution import ExecutionPlan
        from momentum_alpha.models import EntryIntent, StrategyState, TickDecision
        from momentum_alpha.poll_worker import RunOnceResult, run_forever
        from momentum_alpha.runtime import RuntimeTickResult

        calls = []

        class Client:
            def fetch_exchange_info(self):
                return {"symbols": []}

        def live_runner(**kwargs):
            calls.append(kwargs["last_add_on_hour"])
            decision = TickDecision(
                base_entries=[],
                add_on_entries=[EntryIntent(symbol="BTCUSDT", stop_price=Decimal("61000"), leg_type="add_on")],
                updated_stop_prices={},
                new_previous_leader_symbol="BTCUSDT",
                new_last_add_on_hour=2,
            )
            return RunOnceResult(
                runtime_result=RuntimeTickResult(
                    decision=decision,
                    execution_plan=ExecutionPlan(entry_orders=[], stop_orders=[]),
                    next_state=StrategyState(
                        current_day=datetime(2026, 4, 21, tzinfo=timezone.utc).date(),
                        previous_leader_symbol="BTCUSDT",
                    ),
                ),
                broker_responses=[],
                stop_replacements=[],
                entry_order_failures=[
                    {
                        "symbol": "BTCUSDT",
                        "clientOrderId": "ma_260421020000_BTCUSDT_a00e",
                        "status": "SUBMIT_FAILED",
                        "retryable": False,
                    }
                ],
            )

        times = [
            datetime(2026, 4, 21, 1, 59, tzinfo=timezone.utc),
            datetime(2026, 4, 21, 2, 0, tzinfo=timezone.utc),
        ]
        run_forever(
            symbols=["BTCUSDT"],
            previous_leader_symbol=None,
            submit_orders=True,
            runtime_state_store=None,
            client_factory=lambda: Client(),
            broker_factory=lambda client: SimpleNamespace(),
            now_provider=lambda: times.pop(0),
            sleep_fn=lambda seconds: None,
            max_ticks=2,
            run_once_live_fn=live_runner,
        )

        self.assertEqual(calls, [1, 2])

    def test_run_forever_refreshes_auto_symbols_at_a_low_frequency(self) -> None:
        from momentum_alpha.execution import ExecutionPlan
        from momentum_alpha.models import StrategyState, TickDecision
        from momentum_alpha.poll_worker import RunOnceResult, run_forever
        from momentum_alpha.runtime import RuntimeTickResult

        symbol_batches = []

        class Client:
            def __init__(self) -> None:
                self.exchange_info_calls = 0

            def fetch_exchange_info(self):
                self.exchange_info_calls += 1
                symbols = ["BTCUSDT"] if self.exchange_info_calls == 1 else ["BTCUSDT", "NEWUSDT"]
                return {
                    "symbols": [
                        {
                            "symbol": symbol,
                            "contractType": "PERPETUAL",
                            "quoteAsset": "USDT",
                            "status": "TRADING",
                            "filters": [
                                {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                                {"filterType": "MARKET_LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                                {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                            ],
                        }
                        for symbol in symbols
                    ]
                }

        class Broker:
            pass

        def live_runner(**kwargs):
            symbol_batches.append(kwargs["symbols"])
            decision = TickDecision(
                base_entries=[],
                add_on_entries=[],
                updated_stop_prices={},
                new_previous_leader_symbol=None,
                new_last_add_on_hour=kwargs["last_add_on_hour"],
            )
            state = StrategyState(
                current_day=datetime(2026, 4, 21, tzinfo=timezone.utc).date(),
                previous_leader_symbol=None,
            )
            return RunOnceResult(
                runtime_result=RuntimeTickResult(
                    decision=decision,
                    execution_plan=ExecutionPlan(entry_orders=[], stop_orders=[]),
                    next_state=state,
                ),
                broker_responses=[],
                stop_replacements=[],
            )

        times = [
            datetime(2026, 4, 21, 1, 0, tzinfo=timezone.utc),
            datetime(2026, 4, 21, 1, 1, tzinfo=timezone.utc),
            datetime(2026, 4, 21, 2, 0, tzinfo=timezone.utc),
        ]

        client = Client()
        run_forever(
            symbols=None,
            previous_leader_symbol=None,
            submit_orders=False,
            runtime_state_store=None,
            client_factory=lambda: client,
            broker_factory=lambda client: Broker(),
            now_provider=lambda: times.pop(0),
            sleep_fn=lambda seconds: None,
            max_ticks=3,
            run_once_live_fn=live_runner,
        )

        self.assertEqual(
            symbol_batches,
            [["BTCUSDT"], ["BTCUSDT"], ["BTCUSDT", "NEWUSDT"]],
        )
        self.assertEqual(client.exchange_info_calls, 2)

    def test_run_once_live_restores_daily_base_history_without_positions(self) -> None:
        from momentum_alpha.poll_worker_core_live import run_once_live
        from momentum_alpha.runtime_store import RuntimeStateStore
        from momentum_alpha.strategy_state_codec import StoredStrategyState

        now = datetime(2026, 6, 12, 2, 5, tzinfo=timezone.utc)

        class Client:
            def fetch_exchange_info(self):
                return self_test._exchange_info()

            def fetch_open_orders(self):
                return []

            def fetch_position_risk(self):
                return []

        class Broker:
            pass

        self_test = self
        with TemporaryDirectory() as tmpdir:
            store = RuntimeStateStore(path=Path(tmpdir) / "runtime.db")
            store.save(
                StoredStrategyState(
                    current_day="2026-06-12",
                    previous_leader_symbol="BTCUSDT",
                    daily_base_signal_times={"ETHUSDT": "2026-06-12T01:05:00+00:00"},
                    daily_base_signal_counts={"ETHUSDT": 1},
                    positions={},
                    processed_event_ids={},
                    order_statuses={},
                    recent_stop_loss_exits={},
                )
            )
            with (
                patch(
                    "momentum_alpha.poll_worker_core_live._resolve_symbols",
                    return_value=["BTCUSDT", "ETHUSDT"],
                ),
                patch(
                    "momentum_alpha.poll_worker_core_live.build_live_market",
                    return_value=self._leader_change_market(),
                ),
            ):
                result = run_once_live(
                    symbols=None,
                    now=now,
                    previous_leader_symbol=None,
                    client=Client(),
                    broker=Broker(),
                    submit_orders=False,
                    restore_positions=False,
                    runtime_state_store=store,
                )

        self.assertEqual(result.runtime_result.decision.base_entries, [])
        self.assertEqual(
            [item.symbol for item in result.runtime_result.decision.skipped_base_entries],
            ["ETHUSDT"],
        )

    def test_rejected_first_base_submission_releases_daily_opportunity(self) -> None:
        from momentum_alpha.telemetry import PollTiming
        from momentum_alpha.poll_worker_core_live import run_once_live
        from momentum_alpha.runtime_store import RuntimeStateStore
        from momentum_alpha.strategy_state_codec import StoredStrategyState

        # 11:05 Beijing time is outside the morning entry block.
        now = datetime(2026, 6, 12, 3, 5, tzinfo=timezone.utc)

        class Client:
            def fetch_exchange_info(self):
                return self_test._exchange_info()

            def fetch_open_orders(self):
                return []

            def fetch_position_risk(self):
                return []

        class Broker:
            last_entry_order_failures = []

            def submit_execution_plan(self, plan):
                self_test.assertEqual([order["symbol"] for order in plan.entry_orders], ["ETHUSDT"])
                self.last_entry_order_failures = [
                    {"symbol": "ETHUSDT", "status": "SUBMIT_FAILED", "retryable": False}
                ]
                return []

        self_test = self
        timing = PollTiming()
        with TemporaryDirectory() as tmpdir:
            store = RuntimeStateStore(path=Path(tmpdir) / "runtime.db")
            store.save(
                StoredStrategyState(
                    current_day="2026-06-12",
                    previous_leader_symbol="BTCUSDT",
                    positions={},
                    processed_event_ids={},
                    order_statuses={},
                    recent_stop_loss_exits={},
                )
            )
            with (
                patch(
                    "momentum_alpha.poll_worker_core_live._resolve_symbols",
                    return_value=["BTCUSDT", "ETHUSDT"],
                ),
                patch(
                    "momentum_alpha.poll_worker_core_live.build_live_market",
                    return_value=self._leader_change_market(),
                ),
            ):
                run_once_live(
                    symbols=None,
                    now=now,
                    previous_leader_symbol=None,
                    client=Client(),
                    broker=Broker(),
                    submit_orders=True,
                    restore_positions=True,
                    execute_stop_replacements=True,
                    runtime_state_store=store,
                    timing=timing,
                )
            loaded = store.load()

        self.assertIn("submit_orders", timing.metrics()["stage_ms"])
        self.assertEqual(loaded.daily_base_signal_times, {})
        self.assertEqual(loaded.daily_base_signal_counts, {})

    def test_retryable_base_submission_rewinds_leader_for_next_tick(self) -> None:
        from momentum_alpha.execution import ExecutionPlan
        from momentum_alpha.models import EntryIntent, StrategyState, TickDecision
        from momentum_alpha.poll_worker_core_live import _release_rejected_base_entries
        from momentum_alpha.poll_worker_core import RunOnceResult
        from momentum_alpha.runtime import RuntimeTickResult

        now = datetime(2026, 6, 12, 2, 5, tzinfo=timezone.utc)
        state = StrategyState(
            current_day=now.date(),
            previous_leader_symbol="ETHUSDT",
            daily_base_signal_times={"ETHUSDT": now},
            daily_base_signal_counts={"ETHUSDT": 1},
        )
        result = RunOnceResult(
            runtime_result=RuntimeTickResult(
                decision=TickDecision(
                    base_entries=[EntryIntent(symbol="ETHUSDT", stop_price=Decimal("110"), leg_type="base")],
                    add_on_entries=[],
                    updated_stop_prices={},
                    new_previous_leader_symbol="ETHUSDT",
                    new_last_add_on_hour=None,
                ),
                execution_plan=ExecutionPlan(
                    entry_orders=[
                        {
                            "symbol": "ETHUSDT",
                            "side": "BUY",
                            "type": "MARKET",
                            "quantity": "1",
                            "newClientOrderId": "ma_260612020500_ETHUSDT_b00e",
                        }
                    ],
                    stop_orders=[],
                ),
                next_state=state,
            ),
            broker_responses=[],
            stop_replacements=[],
            entry_order_failures=[
                {
                    "symbol": "ETHUSDT",
                    "clientOrderId": "ma_260612020500_ETHUSDT_b00e",
                    "retryable": True,
                }
            ],
        )

        updated = _release_rejected_base_entries(
            result=result,
            submit_orders=True,
            previous_leader_symbol="BTCUSDT",
        )

        self.assertEqual(updated.runtime_result.next_state.previous_leader_symbol, "BTCUSDT")
        self.assertEqual(updated.runtime_result.next_state.daily_base_signal_times, {})
        self.assertEqual(updated.runtime_result.next_state.daily_base_signal_counts, {})

    def test_poll_state_save_does_not_overwrite_newer_stop_exit_cooldown(self) -> None:
        from momentum_alpha.poll_worker_core_state import _save_strategy_state
        from momentum_alpha.runtime_store import RuntimeStateStore
        from momentum_alpha.strategy_state_codec import StoredStrategyState

        with TemporaryDirectory() as tmpdir:
            store = RuntimeStateStore(path=Path(tmpdir) / "runtime.db")
            store.save(
                StoredStrategyState(
                    current_day="2026-06-12",
                    previous_leader_symbol="BTCUSDT",
                    positions={},
                    processed_event_ids={},
                    order_statuses={},
                    recent_stop_loss_exits={"ETHUSDT": "2026-06-12T04:00:00+00:00"},
                )
            )
            _save_strategy_state(
                runtime_state_store=store,
                state=StoredStrategyState(
                    current_day="2026-06-12",
                    previous_leader_symbol="BTCUSDT",
                    positions={},
                    processed_event_ids={},
                    order_statuses={},
                    recent_stop_loss_exits={"ETHUSDT": "2026-06-12T03:00:00+00:00"},
                ),
            )
            loaded = store.load()

        self.assertEqual(
            loaded.recent_stop_loss_exits,
            {"ETHUSDT": "2026-06-12T04:00:00+00:00"},
        )

    def test_failed_stop_submission_immediately_repairs_partial_stop_coverage(self) -> None:
        from momentum_alpha.models import MarketSnapshot
        from momentum_alpha.poll_worker_core_live import _repair_failed_stop_coverage

        now = datetime(2026, 6, 12, 2, 5, tzinfo=timezone.utc)
        class Broker:
            def __init__(self) -> None:
                self.last_stop_replacement_failures = []
                self.replacement_calls = []

            def replace_stop_orders(self, *, replacements: list):
                self.replacement_calls = list(replacements)
                return [{"status": "NEW"}]

        broker = Broker()

        repaired, responses, failures = _repair_failed_stop_coverage(
            broker=broker,
            failed_stop_orders=[{"symbol": "ETHUSDT"}],
            runtime_market={
                "ETHUSDT": MarketSnapshot(
                    symbol="ETHUSDT",
                    daily_open_price=Decimal("100"),
                    latest_price=Decimal("120"),
                    previous_hour_low=Decimal("110"),
                    tradable=True,
                    has_previous_hour_candle=True,
                )
            },
            current_day=now,
            previous_leader_symbol="ETHUSDT",
            position_side=None,
            position_risk=[
                {
                    "symbol": "ETHUSDT",
                    "positionAmt": "2",
                    "entryPrice": "120",
                    "updateTime": int(now.timestamp() * 1000),
                }
            ],
            open_orders=[
                {
                    "symbol": "ETHUSDT",
                    "orderType": "STOP_MARKET",
                    "side": "SELL",
                    "algoStatus": "NEW",
                    "quantity": "1",
                    "triggerPrice": "110",
                    "clientAlgoId": "ma_260612020000_ETHUSDT_a00s",
                }
            ],
        )

        self.assertEqual(repaired, [("ETHUSDT", Decimal("110"))])
        self.assertEqual(responses, [{"status": "NEW"}])
        self.assertEqual(failures, [])
        self.assertEqual(broker.replacement_calls, [("ETHUSDT", "2", "110")])

    def test_repeated_base_persists_complete_replay_telemetry(self) -> None:
        from momentum_alpha.audit import AuditRecorder
        from momentum_alpha.exchange_info import parse_exchange_info
        from momentum_alpha.poll_worker_core_live import run_once_live
        from momentum_alpha.runtime_store import (
            RuntimeStateStore,
            fetch_recent_audit_events,
            fetch_recent_position_snapshots,
            fetch_recent_signal_decisions,
        )
        from momentum_alpha.strategy_state_codec import StoredStrategyState

        now = datetime(2026, 6, 12, 2, 5, tzinfo=timezone.utc)
        first_at = datetime(2026, 6, 12, 1, 5, tzinfo=timezone.utc)

        class Client:
            def fetch_exchange_info(self):
                return self_test._exchange_info()

        class Broker:
            pass

        class MarketDataCache:
            def resolve_symbols(self, *, symbols, client):
                return ["BTCUSDT", "ETHUSDT"]

            def exchange_symbol_map(self, *, client):
                return parse_exchange_info(client.fetch_exchange_info())

        self_test = self
        with TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "runtime.db"
            store = RuntimeStateStore(path=db_path)
            store.save(
                StoredStrategyState(
                    current_day="2026-06-12",
                    previous_leader_symbol="BTCUSDT",
                    daily_base_signal_times={"ETHUSDT": first_at.isoformat()},
                    daily_base_signal_counts={"ETHUSDT": 1},
                    positions={},
                    processed_event_ids={},
                    order_statuses={},
                    recent_stop_loss_exits={},
                )
            )
            with patch(
                "momentum_alpha.poll_worker_core_live.build_live_market",
                return_value=self._leader_change_market(),
            ):
                run_once_live(
                    symbols=None,
                    now=now,
                    previous_leader_symbol=None,
                    client=Client(),
                    broker=Broker(),
                    submit_orders=False,
                    restore_positions=False,
                    runtime_state_store=store,
                    market_data_cache=MarketDataCache(),
                    audit_recorder=AuditRecorder(runtime_db_path=db_path, source="poll"),
                )

            decisions = fetch_recent_signal_decisions(path=db_path, limit=10)
            snapshots = fetch_recent_position_snapshots(path=db_path, limit=1)
            events = fetch_recent_audit_events(path=db_path, limit=10)

        skipped = next(row for row in decisions if row["decision_type"] == "base_entry_skipped")
        self.assertEqual(skipped["symbol"], "ETHUSDT")
        self.assertEqual(skipped["intent_id"], "shadow_260612020500_ETHUSDT_02")
        self.assertEqual(
            skipped["payload"],
            {
                "base_signal_sequence": 2,
                "blocked_reason": "daily_repeat_base",
                "current_hour_low": "116",
                "daily_change_pct": "0.2",
                "daily_open_price": "100",
                "first_base_signal_at": first_at.isoformat(),
                "has_previous_hour_candle": True,
                "latest_price": "120",
                "leader_gap_pct": "0.05",
                "leg_type": "base",
                "min_notional": "5",
                "min_qty": "0.001",
                "previous_hour_low": "110",
                "shadow_opportunity_id": "shadow_260612020500_ETHUSDT_02",
                "step_size": "0.001",
                "stop_budget_usdt": "10",
                "stop_price": "110",
                "symbol": "ETHUSDT",
                "tick_size": "0.01",
                "tradable": True,
            },
        )
        self.assertEqual(snapshots[0]["payload"]["skipped_base_symbols"], ["ETHUSDT"])
        tick_event = next(row for row in events if row["event_type"] == "tick_result")
        self.assertEqual(tick_event["payload"]["skipped_base_symbols"], ["ETHUSDT"])

    def test_beijing_nine_base_block_persists_replayable_shadow_without_consuming_daily_state(self) -> None:
        from momentum_alpha.audit import AuditRecorder
        from momentum_alpha.exchange_info import parse_exchange_info
        from momentum_alpha.poll_worker_core_live import run_once_live
        from momentum_alpha.runtime_store import RuntimeStateStore, fetch_recent_signal_decisions
        from momentum_alpha.strategy_state_codec import StoredStrategyState

        now = datetime(2026, 7, 14, 1, 5, tzinfo=timezone.utc)

        class Client:
            def fetch_exchange_info(self):
                return self_test._exchange_info()

        class Broker:
            pass

        class MarketDataCache:
            def resolve_symbols(self, *, symbols, client):
                return ["BTCUSDT", "ETHUSDT"]

            def exchange_symbol_map(self, *, client):
                return parse_exchange_info(client.fetch_exchange_info())

        self_test = self
        with TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "runtime.db"
            store = RuntimeStateStore(path=db_path)
            store.save(
                StoredStrategyState(
                    current_day="2026-07-14",
                    previous_leader_symbol="BTCUSDT",
                    positions={},
                    processed_event_ids={},
                    order_statuses={},
                    recent_stop_loss_exits={},
                )
            )
            with patch(
                "momentum_alpha.poll_worker_core_live.build_live_market",
                return_value=self._leader_change_market(),
            ):
                run_once_live(
                    symbols=None,
                    now=now,
                    previous_leader_symbol=None,
                    client=Client(),
                    broker=Broker(),
                    submit_orders=False,
                    restore_positions=False,
                    runtime_state_store=store,
                    market_data_cache=MarketDataCache(),
                    audit_recorder=AuditRecorder(runtime_db_path=db_path, source="poll"),
                )
            decisions = fetch_recent_signal_decisions(path=db_path, limit=10)
            loaded = store.load()

        skipped = next(row for row in decisions if row["decision_type"] == "base_entry_skipped")
        self.assertEqual(skipped["intent_id"], "shadow_260714010500_ETHUSDT_01")
        self.assertEqual(skipped["payload"]["blocked_reason"], "beijing_09_base_block")
        self.assertEqual(skipped["payload"]["base_signal_sequence"], 1)
        self.assertEqual(skipped["payload"]["first_base_signal_at"], now.isoformat())
        self.assertEqual(loaded.daily_base_signal_times, {})
        self.assertEqual(loaded.daily_base_signal_counts, {})

    def test_early_first_add_on_persists_shadow_age_and_keeps_stop_update(self) -> None:
        from momentum_alpha.audit import AuditRecorder
        from momentum_alpha.exchange_info import parse_exchange_info
        from momentum_alpha.models import Position, PositionLeg
        from momentum_alpha.poll_worker_core_live import run_once_live
        from momentum_alpha.runtime_store import RuntimeStateStore, fetch_recent_signal_decisions
        from momentum_alpha.strategy_state_codec import StoredStrategyState

        now = datetime(2026, 7, 14, 2, 0, tzinfo=timezone.utc)
        base_opened_at = now - timedelta(minutes=15)
        position = Position(
            symbol="ETHUSDT",
            stop_price=Decimal("100"),
            legs=(PositionLeg("ETHUSDT", Decimal("1"), Decimal("120"), Decimal("100"), base_opened_at, "base"),),
        )

        class Client:
            def fetch_exchange_info(self):
                return self_test._exchange_info()

            def fetch_open_orders(self, *, symbol=None):
                return []

            def fetch_position_risk(self):
                return [
                    {
                        "symbol": "ETHUSDT",
                        "positionAmt": "1",
                        "entryPrice": "120",
                        "updateTime": int(base_opened_at.timestamp() * 1000),
                    }
                ]

        class Broker:
            pass

        class MarketDataCache:
            def resolve_symbols(self, *, symbols, client):
                return ["BTCUSDT", "ETHUSDT"]

            def exchange_symbol_map(self, *, client):
                return parse_exchange_info(client.fetch_exchange_info())

        self_test = self
        with TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "runtime.db"
            store = RuntimeStateStore(path=db_path)
            store.save(
                StoredStrategyState(
                    current_day="2026-07-14",
                    previous_leader_symbol="ETHUSDT",
                    positions={"ETHUSDT": position},
                    processed_event_ids={},
                    order_statuses={},
                    recent_stop_loss_exits={},
                )
            )
            with patch(
                "momentum_alpha.poll_worker_core_live.build_live_market",
                return_value=self._leader_change_market(),
            ):
                result = run_once_live(
                    symbols=None,
                    now=now,
                    previous_leader_symbol=None,
                    client=Client(),
                    broker=Broker(),
                    submit_orders=False,
                    restore_positions=True,
                    runtime_state_store=store,
                    market_data_cache=MarketDataCache(),
                    audit_recorder=AuditRecorder(runtime_db_path=db_path, source="poll"),
                    last_add_on_hour=1,
                )
            decisions = fetch_recent_signal_decisions(path=db_path, limit=10)

        self.assertEqual(
            [intent.symbol for intent in result.runtime_result.decision.add_on_entries],
            ["ETHUSDT"],
        )
        self.assertEqual(result.runtime_result.decision.updated_stop_prices, {"ETHUSDT": Decimal("110")})
        shadow = next(row for row in decisions if row["decision_type"] == "add_on_shadow")
        self.assertEqual(shadow["payload"]["blocked_reason"], "first_add_on_before_30m")
        self.assertEqual(shadow["payload"]["base_opened_at"], base_opened_at.isoformat())
        self.assertEqual(Decimal(shadow["payload"]["base_age_minutes"]), Decimal("15"))
        self.assertTrue(shadow["payload"]["shadow_only"])
        self.assertTrue(shadow["payload"]["would_add_on_under_previous_strategy"])
