from __future__ import annotations

from io import BytesIO
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


class DashboardServerTests(unittest.TestCase):
    def test_dashboard_server_module_exports_server_entrypoint(self) -> None:
        from momentum_alpha import dashboard_server

        self.assertTrue(callable(dashboard_server.run_dashboard_server))

    def test_unknown_route_does_not_load_dashboard_snapshot(self) -> None:
        from momentum_alpha import dashboard_server

        captured = {}

        class FakeServer:
            def __init__(self, address, handler_class):
                captured["address"] = address
                captured["handler_class"] = handler_class

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, traceback):
                return False

            def serve_forever(self):
                return None

        with patch.object(dashboard_server, "load_dashboard_snapshot") as load_snapshot:
            dashboard_server.run_dashboard_server(
                host="127.0.0.1",
                port=8080,
                runtime_db_file=Path("/tmp/runtime.db"),
                server_factory=FakeServer,
            )
            handler = captured["handler_class"].__new__(captured["handler_class"])
            handler.path = "/favicon.ico"
            responses = []
            handler.send_response = responses.append
            handler.end_headers = lambda: None

            handler.do_GET()

        self.assertEqual(responses, [404])
        load_snapshot.assert_not_called()

    def test_static_dashboard_assets_do_not_load_dashboard_snapshot(self) -> None:
        from momentum_alpha import dashboard_server

        captured = {}

        class FakeServer:
            def __init__(self, address, handler_class):
                captured["handler_class"] = handler_class

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, traceback):
                return False

            def serve_forever(self):
                return None

        with patch.object(dashboard_server, "load_dashboard_snapshot") as load_snapshot:
            dashboard_server.run_dashboard_server(
                host="127.0.0.1",
                port=8080,
                runtime_db_file=Path("/tmp/runtime.db"),
                server_factory=FakeServer,
            )
            handler = captured["handler_class"].__new__(captured["handler_class"])
            handler.path = "/assets/dashboard.css?v=2"
            responses = []
            headers = []
            handler.send_response = responses.append
            handler.send_header = lambda name, value: headers.append((name, value))
            handler.end_headers = lambda: None
            handler.wfile = BytesIO()

            handler.do_GET()

        self.assertEqual(responses, [200])
        self.assertIn(("Content-Type", "text/css; charset=utf-8"), headers)
        self.assertIn(("Cache-Control", "public, max-age=31536000, immutable"), headers)
        self.assertIn(".app", handler.wfile.getvalue().decode("utf-8"))

        import base64
        import gzip
        import hashlib
        from momentum_alpha.dashboard_assets_head import ECHARTS_ASSET_ROUTE, ECHARTS_ASSET_INTEGRITY

        handler.path = ECHARTS_ASSET_ROUTE
        handler.headers = {"Accept-Encoding": "gzip"}
        handler.wfile = BytesIO()
        headers.clear()
        handler.do_GET()
        self.assertIn(("Content-Encoding", "gzip"), headers)
        self.assertIn(("Cache-Control", "public, max-age=31536000, immutable"), headers)
        self.assertLess(len(handler.wfile.getvalue()), 230_000)
        digest = hashlib.sha512(gzip.decompress(handler.wfile.getvalue())).digest()
        self.assertEqual("sha512-" + base64.b64encode(digest).decode(), ECHARTS_ASSET_INTEGRITY)
        load_snapshot.assert_not_called()

    def test_dashboard_snapshot_cache_reuses_and_invalidates_entries(self) -> None:
        from momentum_alpha.dashboard_server import _DashboardSnapshotCache

        with TemporaryDirectory() as tmpdir:
            runtime_db_file = Path(tmpdir) / "runtime.db"
            runtime_db_file.write_bytes(b"initial")
            cache = _DashboardSnapshotCache(ttl_seconds=60)
            calls = []

            def load_snapshot():
                calls.append(len(calls) + 1)
                return {"version": len(calls)}

            first = cache.get_or_load(
                key=("1D", None),
                runtime_db_file=runtime_db_file,
                loader=load_snapshot,
            )
            second = cache.get_or_load(
                key=("1D", None),
                runtime_db_file=runtime_db_file,
                loader=load_snapshot,
            )
            runtime_db_file.write_bytes(b"changed_and_extended_content")
            stat_now = os.stat(runtime_db_file)
            os.utime(runtime_db_file, (stat_now.st_atime + 5, stat_now.st_mtime + 5))
            third = cache.get_or_load(
                key=("1D", None),
                runtime_db_file=runtime_db_file,
                loader=load_snapshot,
            )

        self.assertEqual(first, {"version": 1})
        self.assertIs(second, first)
        self.assertEqual(third, {"version": 2})
        self.assertEqual(calls, [1, 2])

    def test_dashboard_requests_share_snapshot_cache(self) -> None:
        from momentum_alpha import dashboard_server

        captured = {}

        class FakeServer:
            def __init__(self, address, handler_class):
                captured["handler_class"] = handler_class

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, traceback):
                return False

            def serve_forever(self):
                return None

        with TemporaryDirectory() as tmpdir:
            runtime_db_file = Path(tmpdir) / "runtime.db"
            runtime_db_file.write_bytes(b"initial")
            with (
                patch.object(dashboard_server, "load_dashboard_snapshot", return_value={"snapshot": True}) as load_snapshot,
                patch.object(dashboard_server, "render_dashboard_html", return_value="<html></html>") as render_html,
            ):
                dashboard_server.run_dashboard_server(
                    host="127.0.0.1",
                    port=8080,
                    runtime_db_file=runtime_db_file,
                    server_factory=FakeServer,
                )
                handler = captured["handler_class"].__new__(captured["handler_class"])
                handler.path = "/"
                handler.send_response = lambda status: None
                handler.send_header = lambda name, value: None
                handler.end_headers = lambda: None

                for _ in range(2):
                    handler.wfile = BytesIO()
                    handler.do_GET()

        self.assertEqual(load_snapshot.call_count, 1)
        self.assertEqual(render_html.call_count, 1)
        self.assertTrue(render_html.call_args.kwargs["use_external_assets"])

    def test_navigation_reuses_snapshot_but_keeps_full_document_separate(self) -> None:
        from unittest.mock import MagicMock
        from momentum_alpha import dashboard_server

        factory = MagicMock()
        with (
            TemporaryDirectory() as tmpdir,
            patch.object(dashboard_server, "load_dashboard_snapshot", return_value={
                "runtime": {}, "health": {"overall_status": "OK", "items": []},
            }) as loader,
        ):
            dashboard_server.run_dashboard_server(
                host="localhost", port=0, runtime_db_file=Path(tmpdir) / "runtime.db", server_factory=factory,
            )
            cls = factory.call_args.args[1]
            handler = cls.__new__(cls)
            handler.send_response = MagicMock()
            handler.send_header = MagicMock()
            handler.end_headers = MagicMock()
            for room in ("system", "review", "live"):
                for fragment in (True, False, True):
                    handler.path = f"/?room={room}" + ("&fragment=1" if fragment else "")
                    handler.wfile = BytesIO()
                    handler.do_GET()
                    html = handler.wfile.getvalue().decode()
                    self.assertIn(f"data-dashboard-active-room='{room}'", html)
                    self.assertEqual("<head>" in html, not fragment)
                    self.assertEqual("assets/dashboard.js" in html, not fragment)
                    if fragment:
                        body = html
                    else:
                        self.assertIn(body, html)
            self.assertEqual(loader.call_count, 3)

    def test_long_range_page_and_refresh_share_history_until_database_changes(self) -> None:
        from unittest.mock import MagicMock
        from momentum_alpha import dashboard_server

        factory = MagicMock()
        snapshot = {"runtime": {}, "health": {"overall_status": "OK", "items": []}}
        with (
            TemporaryDirectory() as tmpdir,
            patch.object(dashboard_server, "load_dashboard_snapshot", return_value=snapshot) as page,
            patch.object(dashboard_server, "load_dashboard_live_snapshot", return_value=snapshot) as live,
        ):
            path = Path(tmpdir) / "runtime.db"
            dashboard_server.run_dashboard_server(
                host="localhost", port=0, runtime_db_file=path, server_factory=factory,
            )
            cls = factory.call_args.args[1]
            handler = cls.__new__(cls)
            handler.send_response = MagicMock()
            handler.send_header = MagicMock()
            handler.end_headers = MagicMock()
            for key in ("1M", "1Y", "ALL", "1D"):
                for route in ("/?range=", "/api/dashboard/summary?live=1&range="):
                    handler.path = route + key
                    handler.wfile = BytesIO()
                    handler.do_GET()
            self.assertEqual(page.call_count, 4)
            self.assertEqual([call.kwargs["account_range_key"] for call in live.call_args_list], ["1D"])
            path.touch()
            handler.path = "/api/dashboard/summary?live=1&range=ALL"
            handler.wfile = BytesIO()
            handler.do_GET()
            self.assertEqual(live.call_count, 2)

    def test_review_page_cache_separates_html_and_reuses_full_snapshot(self) -> None:
        from unittest.mock import MagicMock
        from momentum_alpha import dashboard_server

        server = MagicMock()
        with (
            TemporaryDirectory() as tmpdir,
            patch.object(dashboard_server, "load_dashboard_snapshot", return_value={}) as loader,
            patch.object(dashboard_server, "render_dashboard_html", side_effect=lambda snapshot, **kw: str(kw["trade_page"])) as render,
        ):
            dashboard_server.run_dashboard_server(
                host="127.0.0.1", port=8080, runtime_db_file=Path(tmpdir) / "runtime.db", server_factory=server,
            )
            handler_class = server.call_args.args[1]
            handler = handler_class.__new__(handler_class)
            handler.send_response = MagicMock()
            handler.send_header = MagicMock()
            handler.end_headers = MagicMock()
            for page, expected in (("1", b"1"), ("2", b"2"), ("invalid", b"1")):
                handler.path = f"/?room=review&trade_page={page}"
                handler.wfile = BytesIO()
                handler.do_GET()
                self.assertEqual(handler.wfile.getvalue(), expected)
            self.assertEqual(loader.call_count, 1)
            self.assertEqual(render.call_count, 2)

    def test_live_summary_omits_only_matching_chart_and_keeps_full_response_cached(self) -> None:
        import json
        import re
        from unittest.mock import MagicMock
        from momentum_alpha import dashboard_server

        snapshot = {
            "health": {"overall_status": "OK", "items": []},
            "runtime": {"latest_signal_decision": {"symbol": "BTCUSDT"}},
            "recent_account_snapshots": [{"timestamp": "2026-12-17T02:00:00+00:00", "equity": "100"}],
        }
        server = MagicMock()
        with TemporaryDirectory() as tmpdir, patch.object(
            dashboard_server, "load_dashboard_live_snapshot", return_value=snapshot
        ) as loader:
            path = Path(tmpdir) / "runtime.db"
            dashboard_server.run_dashboard_server(
                host="localhost", port=0, runtime_db_file=path, server_factory=server,
            )
            handler_class = server.call_args.args[1]
            handler = handler_class.__new__(handler_class)
            handler.send_response = MagicMock()
            handler.send_header = MagicMock()
            handler.end_headers = MagicMock()

            def live_html(query: str) -> str:
                handler.path = "/api/dashboard/summary?live=1&" + query
                handler.wfile = BytesIO()
                handler.do_GET()
                return json.loads(handler.wfile.getvalue())["live_html"]

            full = live_html("range=1D")
            version = re.findall(r"data-chart-version='([0-9a-f]{64})'", full)[0]
            query = f"range=1D&chart_version={version}"
            reduced = live_html(query)
            self.assertEqual(reduced, re.sub(r"<script id='core-live-lines-json'.*?</script>", "", full))
            self.assertEqual(live_html("range=1D"), full)
            self.assertEqual(live_html("range=1D&chart_version=stale"), full)
            self.assertEqual(loader.call_count, 1)
            self.assertIn("core-live-lines-json", live_html(f"range=1H&chart_version={version}"))

            path.touch()
            loader.return_value = dict(snapshot, runtime={"latest_signal_decision": {"symbol": "ETHUSDT"}})
            updated = live_html(query)
            self.assertIn("ETHUSDT", updated)
            self.assertNotIn("core-live-lines-json", updated)
            path.write_bytes(b"changed")
            loader.return_value = dict(snapshot, recent_account_snapshots=[
                {"timestamp": "2026-12-17T02:00:00+00:00", "equity": "101"},
            ])
            corrected = live_html(query)
            self.assertIn("core-live-lines-json", corrected)
            self.assertNotIn(version, corrected)

    def test_live_summary_api_uses_lightweight_snapshot_loader(self) -> None:
        from momentum_alpha import dashboard_server

        captured = {}

        class FakeServer:
            def __init__(self, address, handler_class):
                captured["handler_class"] = handler_class

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, traceback):
                return False

            def serve_forever(self):
                return None

        with TemporaryDirectory() as tmpdir:
            runtime_db_file = Path(tmpdir) / "runtime.db"
            runtime_db_file.write_bytes(b"initial")
            with (
                patch.object(dashboard_server, "load_dashboard_snapshot") as full_loader,
                patch.object(dashboard_server, "load_dashboard_live_snapshot", return_value={
                    "runtime": {"latest_account_snapshot": {"equity": "1"}},
                    "health": {"overall_status": "OK"},
                }) as live_loader,
            ):
                dashboard_server.run_dashboard_server(
                    host="127.0.0.1",
                    port=8080,
                    runtime_db_file=runtime_db_file,
                    server_factory=FakeServer,
                )
                handler = captured["handler_class"].__new__(captured["handler_class"])
                handler.path = "/api/dashboard/summary?range=1D&live=1"
                handler.send_response = lambda status: None
                handler.send_header = lambda name, value: None
                handler.end_headers = lambda: None
                handler.wfile = BytesIO()

                handler.do_GET()

        self.assertEqual(live_loader.call_count, 1)
        full_loader.assert_not_called()
        self.assertIn(b'"account"', handler.wfile.getvalue())

    def test_dashboard_review_api_serves_review_payload(self) -> None:
        from momentum_alpha import dashboard_server

        captured = {}

        class FakeServer:
            def __init__(self, address, handler_class):
                captured["handler_class"] = handler_class

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, traceback):
                return False

            def serve_forever(self):
                return None

        with TemporaryDirectory() as tmpdir:
            runtime_db_file = Path(tmpdir) / "runtime.db"
            runtime_db_file.write_bytes(b"initial")
            with patch.object(
                dashboard_server,
                "load_dashboard_review_report",
                return_value={
                    "daily_review_report": {"report_date": "2026-04-20"},
                },
            ) as report_loader:
                dashboard_server.run_dashboard_server(
                    host="127.0.0.1",
                    port=8080,
                    runtime_db_file=runtime_db_file,
                    server_factory=FakeServer,
                )
                handler = captured["handler_class"].__new__(captured["handler_class"])
                handler.path = "/api/dashboard/review?report_date=2026-04-20"
                handler.send_response = lambda status: None
                handler.send_header = lambda name, value: None
                handler.end_headers = lambda: None
                handler.wfile = BytesIO()

                handler.do_GET()

            report_loader.assert_called_once_with(runtime_db_file=runtime_db_file, report_date="2026-04-20")
            self.assertIn(b'"daily_review_report"', handler.wfile.getvalue())
            self.assertIn(b"2026-04-20", handler.wfile.getvalue())

    def test_dashboard_server_gzips_responses_and_caches_api_serialization(self) -> None:
        import gzip
        from momentum_alpha import dashboard_server

        captured = {}

        class FakeServer:
            def __init__(self, address, handler_class):
                captured["handler_class"] = handler_class

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, traceback):
                return False

            def serve_forever(self):
                return None

        with TemporaryDirectory() as tmpdir:
            runtime_db_file = Path(tmpdir) / "runtime.db"
            runtime_db_file.write_bytes(b"initial")
            large_snapshot = {
                "runtime": {"latest_account_snapshot": {"equity": "1000"}},
                "health": {"overall_status": "OK"},
                "padding": "x" * 2048,
            }
            with (
                patch.object(dashboard_server, "load_dashboard_snapshot", return_value=large_snapshot),
                patch.object(
                    dashboard_server,
                    "build_dashboard_response_json",
                    wraps=dashboard_server.build_dashboard_response_json,
                ) as json_spy,
            ):
                dashboard_server.run_dashboard_server(
                    host="127.0.0.1",
                    port=8080,
                    runtime_db_file=runtime_db_file,
                    server_factory=FakeServer,
                )
                handler = captured["handler_class"].__new__(captured["handler_class"])
                handler.path = "/api/dashboard"
                handler.headers = {"Accept-Encoding": "gzip, deflate"}
                headers: list[tuple[str, str]] = []
                handler.send_response = lambda status: None
                handler.send_header = lambda name, value: headers.append((name, value))
                handler.end_headers = lambda: None

                handler.wfile = BytesIO()
                handler.do_GET()
                first_body = handler.wfile.getvalue()

                handler.wfile = BytesIO()
                handler.do_GET()
                second_body = handler.wfile.getvalue()

        self.assertEqual(json_spy.call_count, 1)
        self.assertEqual(first_body, second_body)
        self.assertIn(("Content-Encoding", "gzip"), headers)
        decompressed = gzip.decompress(first_body).decode("utf-8")
        self.assertIn('"equity": "1000"', decompressed)

    def test_load_dashboard_snapshot_does_not_crash_on_empty_live_state_readonly_db(self) -> None:
        from datetime import datetime, timezone
        from momentum_alpha.dashboard_data_loader import load_dashboard_snapshot
        from momentum_alpha.runtime_schema import _connect, bootstrap_runtime_db

        with TemporaryDirectory() as tmpdir:
            runtime_db_file = Path(tmpdir) / "runtime.db"
            bootstrap_runtime_db(path=runtime_db_file)
            now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
            with _connect(runtime_db_file) as conn:
                conn.execute(
                    "INSERT INTO account_snapshots(timestamp, source, position_count, open_order_count, equity, payload_json) VALUES (?, ?, ?, ?, ?, ?)",
                    (now.isoformat(), "poll", 0, 0, "1000", "{}"),
                )
            snapshot = load_dashboard_snapshot(
                now=now,
                runtime_db_file=runtime_db_file,
                account_range_key="1D",
            )
            self.assertEqual(snapshot["runtime"]["latest_account_snapshot"]["equity"], "1000")


if __name__ == "__main__":
    unittest.main()
