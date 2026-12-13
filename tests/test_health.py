import sqlite3
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


class HealthTests(unittest.TestCase):
    def test_latest_event_across_types_respects_cutoff_and_breaks_ties_by_id(self) -> None:
        from momentum_alpha.health import _latest_audit_event
        from momentum_alpha.runtime_store import insert_audit_event

        with TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "runtime.db"
            now = datetime(2026, 4, 15, 14, 0, tzinfo=timezone.utc)
            for name in ("broker_replace", "broker_submit", "broker_replace", "unrelated"):
                insert_audit_event(path=path, timestamp=now, event_type=name, payload={}, source="poll")
            kinds = ("broker_replace", "broker_submit", "stop_replacements")
            self.assertEqual(
                _latest_audit_event(path=path, event_types=kinds, not_before=now),
                (now, "broker_replace", now.isoformat()),
            )
            self.assertIsNone(_latest_audit_event(
                path=path, event_types=kinds, not_before=now + timedelta(seconds=1),
            ))

    def test_strategy_state_audit_query_failure_is_not_reported_healthy(self) -> None:
        from momentum_alpha.health import _check_strategy_state_freshness
        from momentum_alpha.runtime_store import RuntimeStateStore, StoredStrategyState

        with TemporaryDirectory() as tmpdir:
            now = datetime(2026, 4, 15, 14, 0, tzinfo=timezone.utc)
            runtime_db_file = Path(tmpdir) / "runtime.db"
            RuntimeStateStore(path=runtime_db_file).save(
                StoredStrategyState(current_day="2026-04-15", previous_leader_symbol="BTCUSDT")
            )
            connection = sqlite3.connect(runtime_db_file)
            try:
                connection.execute("DROP TABLE audit_events")
                connection.commit()
            finally:
                connection.close()

            item = _check_strategy_state_freshness(
                path=runtime_db_file,
                now=now,
                max_age_seconds=180,
            )

        self.assertEqual(item.status, "FAIL")
        self.assertIn("audit check failed", item.message)

    def test_build_health_report_marks_recent_db_activity_ok(self) -> None:
        from momentum_alpha.health import build_runtime_health_report
        from momentum_alpha.runtime_store import RuntimeStateStore, StoredStrategyState, insert_audit_event

        with TemporaryDirectory() as tmpdir:
            now = datetime(2026, 4, 15, 14, 0, tzinfo=timezone.utc)
            runtime_db_file = Path(tmpdir) / "runtime.db"
            RuntimeStateStore(path=runtime_db_file).save(
                StoredStrategyState(current_day="2026-04-15", previous_leader_symbol="BTCUSDT")
            )

            insert_audit_event(
                path=runtime_db_file,
                timestamp=now,
                event_type="poll_tick",
                payload={"symbol_count": 538},
                source="poll",
            )
            insert_audit_event(
                path=runtime_db_file,
                timestamp=now,
                event_type="user_stream_heartbeat",
                payload={"stream_active": True},
                source="user-stream",
            )
            insert_audit_event(
                path=runtime_db_file,
                timestamp=now,
                event_type="user_stream_event",
                payload={"event_type": "ACCOUNT_UPDATE"},
                source="user-stream",
            )

            report = build_runtime_health_report(
                now=now,
                runtime_db_file=runtime_db_file,
            )
            self.assertEqual(report.overall_status, "OK")
            self.assertTrue(all(item.status == "OK" for item in report.items))
            self.assertEqual(report.items[1].name, "poll_events")
            self.assertEqual(report.items[2].name, "user_stream_heartbeat")
            self.assertEqual(report.items[3].name, "user_stream_events")
            self.assertEqual(report.items[4].name, "runtime_db")

    def test_build_health_report_marks_stale_poll_events_fail(self) -> None:
        from momentum_alpha.health import build_runtime_health_report
        from momentum_alpha.runtime_store import RuntimeStateStore, StoredStrategyState, insert_audit_event

        with TemporaryDirectory() as tmpdir:
            now = datetime(2026, 4, 15, 14, 0, tzinfo=timezone.utc)
            runtime_db_file = Path(tmpdir) / "runtime.db"
            RuntimeStateStore(path=runtime_db_file).save(
                StoredStrategyState(current_day="2026-04-15", previous_leader_symbol="BTCUSDT")
            )

            insert_audit_event(
                path=runtime_db_file,
                timestamp=now - timedelta(minutes=10),
                event_type="poll_tick",
                payload={"symbol_count": 538},
                source="poll",
            )

            report = build_runtime_health_report(
                now=now,
                runtime_db_file=runtime_db_file,
                max_poll_event_age_seconds=180,
            )
            self.assertEqual(report.overall_status, "FAIL")
            self.assertEqual(report.items[1].name, "poll_events")
            self.assertEqual(report.items[1].status, "FAIL")

    def test_build_health_report_marks_malformed_audit_timestamp_fail(self) -> None:
        from momentum_alpha.health import build_runtime_health_report
        from momentum_alpha.runtime_store import RuntimeStateStore, StoredStrategyState

        with TemporaryDirectory() as tmpdir:
            now = datetime(2026, 4, 15, 14, 0, tzinfo=timezone.utc)
            runtime_db_file = Path(tmpdir) / "runtime.db"
            RuntimeStateStore(path=runtime_db_file).save(
                StoredStrategyState(current_day="2026-04-15", previous_leader_symbol="BTCUSDT")
            )
            from momentum_alpha.runtime_schema import _connect

            with _connect(runtime_db_file) as connection:
                connection.execute(
                    "INSERT INTO audit_events(timestamp, event_type, payload_json) VALUES (?, ?, ?)",
                    ("not-a-timestamp", "poll_tick", "{}"),
                )

            report = build_runtime_health_report(now=now, runtime_db_file=runtime_db_file)

        self.assertEqual(report.overall_status, "FAIL")
        self.assertTrue(any("invalid audit timestamp" in item.message for item in report.items))

    def test_build_health_report_marks_stale_user_stream_events_fail(self) -> None:
        from momentum_alpha.health import build_runtime_health_report
        from momentum_alpha.runtime_store import RuntimeStateStore, StoredStrategyState, insert_audit_event

        with TemporaryDirectory() as tmpdir:
            now = datetime(2026, 4, 15, 14, 0, tzinfo=timezone.utc)
            runtime_db_file = Path(tmpdir) / "runtime.db"
            RuntimeStateStore(path=runtime_db_file).save(
                StoredStrategyState(current_day="2026-04-15", previous_leader_symbol="BTCUSDT")
            )

            insert_audit_event(
                path=runtime_db_file,
                timestamp=now,
                event_type="user_stream_heartbeat",
                payload={"stream_active": True},
                source="user-stream",
            )
            insert_audit_event(
                path=runtime_db_file,
                timestamp=now,
                event_type="poll_tick",
                payload={"symbol_count": 538},
                source="poll",
            )
            insert_audit_event(
                path=runtime_db_file,
                timestamp=now - timedelta(minutes=45),
                event_type="user_stream_worker_start",
                payload={"reconnect_on_stream_end": True},
                source="user-stream",
            )
            insert_audit_event(
                path=runtime_db_file,
                timestamp=now - timedelta(minutes=40),
                event_type="user_stream_event",
                payload={"event_type": "ACCOUNT_UPDATE"},
                source="user-stream",
            )
            insert_audit_event(
                path=runtime_db_file,
                timestamp=now - timedelta(minutes=30),
                event_type="broker_submit",
                payload={"symbol": "BTCUSDT"},
                source="broker",
            )

            report = build_runtime_health_report(
                now=now,
                runtime_db_file=runtime_db_file,
                max_user_stream_event_age_seconds=1800 - 1,
            )

            self.assertEqual(report.overall_status, "FAIL")
            self.assertEqual(report.items[2].name, "user_stream_heartbeat")
            self.assertEqual(report.items[2].status, "OK")
            self.assertEqual(report.items[3].name, "user_stream_events")
            self.assertEqual(report.items[3].status, "FAIL")
            self.assertIn("stale_after_action", report.items[3].message)
            self.assertIn("broker_submit", report.items[3].message)

    def test_build_health_report_allows_idle_user_stream_without_business_events(self) -> None:
        from momentum_alpha.health import build_runtime_health_report
        from momentum_alpha.runtime_store import RuntimeStateStore, StoredStrategyState, insert_audit_event

        with TemporaryDirectory() as tmpdir:
            now = datetime(2026, 4, 15, 14, 0, tzinfo=timezone.utc)
            runtime_db_file = Path(tmpdir) / "runtime.db"
            RuntimeStateStore(path=runtime_db_file).save(
                StoredStrategyState(current_day="2026-04-15", previous_leader_symbol="BTCUSDT")
            )

            insert_audit_event(
                path=runtime_db_file,
                timestamp=now,
                event_type="poll_tick",
                payload={"symbol_count": 538},
                source="poll",
            )
            insert_audit_event(
                path=runtime_db_file,
                timestamp=now,
                event_type="user_stream_heartbeat",
                payload={"stream_active": True},
                source="user-stream",
            )
            insert_audit_event(
                path=runtime_db_file,
                timestamp=now - timedelta(minutes=5),
                event_type="user_stream_worker_start",
                payload={"reconnect_on_stream_end": True},
                source="user-stream",
            )

            report = build_runtime_health_report(
                now=now,
                runtime_db_file=runtime_db_file,
            )

            self.assertEqual(report.overall_status, "OK")
            self.assertEqual(report.items[2].name, "user_stream_heartbeat")
            self.assertEqual(report.items[2].status, "OK")
            self.assertEqual(report.items[3].name, "user_stream_events")
            self.assertEqual(report.items[3].status, "OK")
            self.assertIn("idle", report.items[3].message)

    def test_build_health_report_ignores_old_user_stream_event_when_current_cycle_is_idle(self) -> None:
        from momentum_alpha.health import build_runtime_health_report
        from momentum_alpha.runtime_store import RuntimeStateStore, StoredStrategyState, insert_audit_event

        with TemporaryDirectory() as tmpdir:
            now = datetime(2026, 4, 15, 14, 0, tzinfo=timezone.utc)
            runtime_db_file = Path(tmpdir) / "runtime.db"
            RuntimeStateStore(path=runtime_db_file).save(
                StoredStrategyState(current_day="2026-04-15", previous_leader_symbol="BTCUSDT")
            )

            insert_audit_event(
                path=runtime_db_file,
                timestamp=now,
                event_type="poll_tick",
                payload={"symbol_count": 538},
                source="poll",
            )
            insert_audit_event(
                path=runtime_db_file,
                timestamp=now,
                event_type="user_stream_heartbeat",
                payload={"stream_active": True},
                source="user-stream",
            )
            insert_audit_event(
                path=runtime_db_file,
                timestamp=now - timedelta(days=3),
                event_type="user_stream_event",
                payload={"event_type": "ACCOUNT_UPDATE"},
                source="user-stream",
            )
            insert_audit_event(
                path=runtime_db_file,
                timestamp=now - timedelta(minutes=5),
                event_type="user_stream_worker_start",
                payload={"reconnect_on_stream_end": True},
                source="user-stream",
            )

            report = build_runtime_health_report(
                now=now,
                runtime_db_file=runtime_db_file,
            )

            self.assertEqual(report.overall_status, "OK")
            self.assertEqual(report.items[3].name, "user_stream_events")
            self.assertEqual(report.items[3].status, "OK")
            self.assertIn("idle", report.items[3].message)

    def test_check_sqlite_lock_health_reporting(self) -> None:
        from momentum_alpha.health import _check_sqlite_lock_health
        from momentum_alpha.runtime_store import bootstrap_runtime_db, insert_audit_event

        with TemporaryDirectory() as tmpdir:
            runtime_db_file = Path(tmpdir) / "runtime.db"
            bootstrap_runtime_db(path=runtime_db_file)
            now = datetime(2026, 4, 15, 14, 0, tzinfo=timezone.utc)

            # 1. No data yet
            item_empty = _check_sqlite_lock_health(path=runtime_db_file)
            self.assertEqual(item_empty.status, "OK")

            # 2. Normal contention
            insert_audit_event(
                path=runtime_db_file,
                timestamp=now,
                event_type="poll_tick",
                payload={
                    "symbol_count": 50,
                    "sqlite_lock_stats": {
                        "total_immediate_acquires": 100,
                        "total_immediate_contentions": 2,
                        "total_wait_seconds": 0.1,
                        "max_wait_seconds": 0.05,
                    },
                },
                source="poll",
            )
            item_ok = _check_sqlite_lock_health(path=runtime_db_file)
            self.assertEqual(item_ok.status, "OK")
            self.assertIn("acquires=100", item_ok.message)

            # 3. High contention
            insert_audit_event(
                path=runtime_db_file,
                timestamp=now + timedelta(minutes=1),
                event_type="poll_tick",
                payload={
                    "symbol_count": 50,
                    "sqlite_lock_stats": {
                        "total_immediate_acquires": 100,
                        "total_immediate_contentions": 50,
                        "total_wait_seconds": 15.0,
                        "max_wait_seconds": 6.5,
                    },
                },
                source="poll",
            )
            item_warn = _check_sqlite_lock_health(path=runtime_db_file)
            self.assertEqual(item_warn.status, "WARN")
            self.assertIn("high contention", item_warn.message)
