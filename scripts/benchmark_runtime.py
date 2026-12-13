"""Compare checkouts with PYTHONPATH=<checkout>/src on the same offline SQLite copy."""

from argparse import ArgumentParser
from contextlib import closing
from datetime import datetime, timedelta
from decimal import Decimal
import gc
import gzip
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import sqlite3
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from momentum_alpha import dashboard_server
from momentum_alpha.health import build_runtime_health_report
from momentum_alpha.market_data_cache import LiveMarketDataCache
from momentum_alpha.market_data_snapshots import _build_live_snapshots
from momentum_alpha.market_data_windows import _previous_closed_hour_window_ms
from momentum_alpha.models import StrategyState
from momentum_alpha.runtime import build_runtime
from momentum_alpha.runtime_analytics_rebuild import rebuild_trade_analytics
from momentum_alpha.strategy import evaluate_minute_close


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("database_copy", type=Path)
    parser.add_argument("--now", required=True, type=datetime.fromisoformat)
    parser.add_argument("--runs", type=int, default=9)
    parser.add_argument("--rebuild", action="store_true", help="Also rebuild analytics in a temporary database")
    args = parser.parse_args()
    path = args.database_copy.resolve(strict=True)
    now = args.now
    if now.utcoffset() != timedelta(0) or args.runs < 1:
        parser.error("specify a UTC timestamp and a positive run count")

    symbols = [f"S{i:04}USDT" for i in range(600)]
    tickers = [{"symbol": s, "price": str(100 + i * 173 % 601)} for i, s in enumerate(symbols)]
    client = SimpleNamespace(fetch_ticker_prices=lambda: tickers)
    cache = LiveMarketDataCache()
    cache.daily_open_day = now.date()
    cache.daily_open_prices = dict.fromkeys(symbols, Decimal("100"))
    cache.previous_hour_window = _previous_closed_hour_window_ms(now=now)
    cache.previous_hour_lows = dict.fromkeys(symbols, (True, Decimal("90")))
    state = StrategyState(current_day=now.date(), previous_leader_symbol=None)
    routes = [
        "market-600", "health", "/?room=system", "/?room=system&range=ALL",
        "/api/dashboard/review", "/?room=review&review_view=daily", "/?room=review",
        "/", "/api/dashboard/summary?live=1", "/api/dashboard/timeseries?live=1",
    ]
    for route in routes:
        elapsed = []
        repeated = []
        digests = set()
        runs = args.runs if route.startswith("/") else max(51, args.runs)
        for iteration in range(runs + 1):
            # Fresh handler cache on every request. No listener, schema changes or network calls.
            if route.startswith("/"):
                factory = MagicMock()
                with patch.object(dashboard_server, "ensure_dashboard_live_schema"):
                    dashboard_server.run_dashboard_server(
                        host="localhost", port=0, runtime_db_file=path,
                        now_provider=lambda: now, server_factory=factory,
                    )
                handler_type = factory.call_args.args[1]
                handler = handler_type.__new__(handler_type)
                handler.path = route
                handler.headers = {"Accept-Encoding": "gzip"}
                handler.send_response = lambda status: None
                handler.send_header = lambda name, value: None
                handler.end_headers = lambda: None
                handler.wfile = BytesIO()
            gc.collect()
            start = perf_counter_ns()
            if route == "market-600":
                snapshots = _build_live_snapshots(
                    symbols=symbols, held_symbols=set(), client=client, now=now, market_data_cache=cache,
                )
                result = evaluate_minute_close(now=now, state=state, market=build_runtime(snapshots=snapshots).market)
            elif route == "health":
                result = build_runtime_health_report(now=now, runtime_db_file=path)
            else:
                handler.do_GET()
            duration = (perf_counter_ns() - start) / 1_000_000
            if iteration:
                elapsed.append(duration)
            if route.startswith("/"):
                body = handler.wfile.getvalue()
                handler.wfile = BytesIO()
                start = perf_counter_ns()
                handler.do_GET()
                repeat_ms = (perf_counter_ns() - start) / 1_000_000
                if iteration:
                    repeated.append(repeat_ms)
                repeat_body = handler.wfile.getvalue()
                if body.startswith(b"\x1f\x8b"):
                    body = gzip.decompress(body)
                    repeat_body = gzip.decompress(repeat_body)
                if body != repeat_body:
                    raise ValueError(f"response changed on repeat for {route}")
                del handler, handler_type, factory
            else:
                body = repr(result).encode()
            digests.add(sha256(body).hexdigest())
        if len(digests) != 1:
            raise ValueError(f"inconsistent output for {route}")
        warm = f"{median(repeated):.3f}" if repeated else "-"
        print(route, f"{median(elapsed):.3f}", warm, len(body), digests.pop(), flush=True)

    if args.rebuild:
        inputs = ("trade_fills", "signal_decisions", "broker_orders", "algo_orders", "position_snapshots")
        outputs = ("trade_round_trips", "stop_exit_summaries")
        with TemporaryDirectory() as directory:
            scratch = Path(directory) / "analytics.db"
            with closing(sqlite3.connect(scratch, uri=True)) as db:
                db.execute("ATTACH DATABASE ? AS ref", (f"{path.as_uri()}?mode=ro",))
                for table in inputs + outputs:
                    schema = db.execute(
                        "SELECT sql FROM ref.sqlite_master WHERE name = ? AND type = 'table'", (table,),
                    ).fetchone()[0]
                    db.execute(schema)
                    if table in inputs:
                        db.execute(f"INSERT INTO main.{table} SELECT * FROM ref.{table}")
                    for (ddl,) in db.execute(
                        "SELECT sql FROM ref.sqlite_master WHERE tbl_name = ? AND type = 'index' AND sql IS NOT NULL",
                        (table,),
                    ).fetchall():
                        db.execute(ddl)
                db.commit()
                db.execute("DETACH DATABASE ref")
                db.execute("PRAGMA journal_mode=WAL")
                elapsed = []
                digests = set()
                for iteration in range(args.runs + 1):
                    start = perf_counter_ns()
                    rebuild_trade_analytics(path=scratch)
                    duration = (perf_counter_ns() - start) / 1_000_000
                    if iteration:
                        elapsed.append(duration)
                    digest = sha256()
                    count = 0
                    for table in outputs:
                        for row in db.execute(f"SELECT * FROM {table} ORDER BY id"):
                            # The autoincrement ID changes on every rebuild.
                            digest.update(repr(row[1:]).encode())
                            count += 1
                    digests.add(digest.hexdigest())
                if len(digests) != 1:
                    raise ValueError("inconsistent analytics results")
                print("rebuild", f"{median(elapsed):.3f}", "-", count, digests.pop(), flush=True)
