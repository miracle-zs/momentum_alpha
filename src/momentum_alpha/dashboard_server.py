from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from functools import partial
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sqlite3
from threading import Lock
from time import monotonic
from urllib.parse import parse_qs, urlparse

from momentum_alpha.dashboard_assets import (
    DASHBOARD_CSS_ASSET_ROUTE,
    DASHBOARD_JS_ASSET_ROUTE,
    render_dashboard_script_asset,
    render_dashboard_stylesheet,
)
from momentum_alpha.dashboard_assets_head import ECHARTS_ASSET_ROUTE
from momentum_alpha.dashboard import (
    build_dashboard_response_json,
    build_dashboard_summary_payload,
    build_dashboard_tables_payload,
    build_dashboard_timeseries_payload,
    load_dashboard_live_snapshot,
    load_dashboard_snapshot,
    normalize_account_range,
    normalize_dashboard_room,
    normalize_review_view,
    render_dashboard_body,
    render_dashboard_html,
)
from momentum_alpha.dashboard_data_loader import load_dashboard_review_report
from momentum_alpha.operational_read_model import OperationalReadModel
from momentum_alpha.runtime_live_state import LIVE_SERIES_WINDOWS
from momentum_alpha.runtime_schema import ensure_dashboard_live_schema


_DASHBOARD_SNAPSHOT_CACHE_TTL_SECONDS = 5.0
_GZIP_MIN_BYTES = 512
_RESPONSE_BODY_CACHE_MAX_ENTRIES = 8


class _DashboardHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def _compress_if_beneficial(raw_body: bytes) -> bytes | None:
    if len(raw_body) < _GZIP_MIN_BYTES:
        return None
    compressed = gzip.compress(raw_body, compresslevel=1)
    return compressed if len(compressed) < len(raw_body) else None


class _ResponseBodyCache:
    def __init__(self, *, max_entries: int = _RESPONSE_BODY_CACHE_MAX_ENTRIES) -> None:
        self._max_entries = max(1, max_entries)
        self._entries: dict[tuple[object, ...], tuple[dict, bytes, bytes | None]] = {}
        self._lock = Lock()

    def get_or_build(
        self,
        *,
        key: tuple[object, ...],
        snapshot: dict,
        builder: Callable[[], bytes],
    ) -> tuple[bytes, bytes | None]:
        with self._lock:
            cached = self._entries.get(key)
            if cached is not None and cached[0] is snapshot:
                return cached[1], cached[2]
        raw_body = builder()
        gzip_body = _compress_if_beneficial(raw_body)
        with self._lock:
            if key not in self._entries and len(self._entries) >= self._max_entries:
                del self._entries[next(iter(self._entries))]
            self._entries[key] = (snapshot, raw_body, gzip_body)
        return raw_body, gzip_body


def _runtime_db_signature(path: Path) -> tuple[tuple[int, int] | None, ...]:
    signature: list[tuple[int, int] | None] = []
    for suffix in ("", "-wal"):
        candidate = path if not suffix else Path(f"{path}{suffix}")
        try:
            stat = candidate.stat()
        except OSError:
            signature.append(None)
        else:
            signature.append((stat.st_mtime_ns, stat.st_size))
    return tuple(signature)


class _DashboardSnapshotCache:
    def __init__(self, *, ttl_seconds: float = _DASHBOARD_SNAPSHOT_CACHE_TTL_SECONDS) -> None:
        self._ttl_seconds = max(0.0, float(ttl_seconds))
        self._entries: dict[tuple[object, ...], tuple[float, tuple[tuple[int, int] | None, ...], dict]] = {}
        self._lock = Lock()

    def get_or_load(
        self,
        *,
        key: tuple[object, ...],
        runtime_db_file: Path,
        loader: Callable[[], dict],
    ) -> dict:
        now = monotonic()
        signature = _runtime_db_signature(runtime_db_file)
        with self._lock:
            cached = self._entries.get(key)
            if cached is not None:
                created_at, cached_signature, snapshot = cached
                if now - created_at < self._ttl_seconds and cached_signature == signature:
                    return snapshot

            snapshot = loader()
            self._entries[key] = (monotonic(), _runtime_db_signature(runtime_db_file), snapshot)
            return snapshot


def run_dashboard_server(
    *,
    host: str,
    port: int,
    poll_log_file: Path | None = None,
    user_stream_log_file: Path | None = None,
    runtime_db_file: Path,
    now_provider=None,
    server_factory=_DashboardHTTPServer,
    stop_budget_usdt: str | None = None,
    entry_start_hour_utc: int = 1,
    entry_end_hour_utc: int = 23,
    testnet: bool = False,
    submit_orders: bool = False,
    read_model: OperationalReadModel | None = None,
    enable_background_updater: bool = False,
) -> int:
    now_provider = now_provider or datetime.now
    server_factory = server_factory or _DashboardHTTPServer
    css_bytes = render_dashboard_stylesheet().encode("utf-8")
    js_bytes = render_dashboard_script_asset().encode("utf-8")
    echarts = (Path(__file__).parent / "vendor" / "echarts-5.6.0" / "echarts.common.min.js").read_bytes()
    # Static assets are compressed once at startup, outside the request path.
    static_assets = {
        ECHARTS_ASSET_ROUTE: (
            echarts,
            gzip.compress(echarts, compresslevel=9),
            "application/javascript; charset=utf-8",
        ),
        DASHBOARD_CSS_ASSET_ROUTE: (
            css_bytes,
            gzip.compress(css_bytes, compresslevel=9),
            "text/css; charset=utf-8",
        ),
        DASHBOARD_JS_ASSET_ROUTE: (
            js_bytes,
            gzip.compress(js_bytes, compresslevel=9),
            "application/javascript; charset=utf-8",
        ),
    }
    snapshot_cache = _DashboardSnapshotCache()
    response_body_cache = _ResponseBodyCache()
    if read_model is None:
        read_model = OperationalReadModel(
            runtime_db_file=runtime_db_file,
            ttl_seconds=_DASHBOARD_SNAPSHOT_CACHE_TTL_SECONDS,
            now_provider=now_provider,
            stop_budget_usdt=stop_budget_usdt,
            entry_start_hour_utc=entry_start_hour_utc,
            entry_end_hour_utc=entry_end_hour_utc,
            testnet=testnet,
            submit_orders=submit_orders,
        )
    if enable_background_updater:
        read_model.start_background_updater()

    if runtime_db_file.exists():
        try:
            ensure_dashboard_live_schema(path=runtime_db_file)
        except (OSError, sqlite3.Error):
            # The normal loader will surface an invalid database in the response.
            pass

    class DashboardHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _accepts_gzip(self) -> bool:
            req_headers = getattr(self, "headers", None)
            if req_headers is None:
                return False
            return "gzip" in str(req_headers.get("Accept-Encoding") or "").lower()

        def _send_bytes(
            self,
            *,
            raw_body: bytes,
            gzip_body: bytes | None,
            content_type: str,
            cache_control: str | None = None,
        ) -> None:
            use_gzip = gzip_body is not None and self._accepts_gzip()
            body = gzip_body if use_gzip else raw_body
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            if use_gzip:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            if cache_control is not None:
                self.send_header("Cache-Control", cache_control)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            parsed_url = urlparse(self.path)
            supported_paths = {
                "/",
                "/api/dashboard",
                "/api/dashboard/summary",
                "/api/dashboard/timeseries",
                "/api/dashboard/tables",
                "/api/dashboard/review",
                *static_assets,
            }
            if parsed_url.path not in supported_paths:
                self.send_response(404)
                if getattr(self, "request_version", None) is not None:
                    self.send_header("Content-Length", "0")
                self.end_headers()
                return

            static_asset = static_assets.get(parsed_url.path)
            if static_asset is not None:
                raw_body, gzip_body, content_type = static_asset
                self._send_bytes(
                    raw_body=raw_body,
                    gzip_body=gzip_body,
                    content_type=content_type,
                    cache_control="public, max-age=31536000, immutable",
                )
                return

            query_params = parse_qs(parsed_url.query)
            active_room = normalize_dashboard_room(query_params.get("room", [query_params.get("tab", [None])[0]])[0])
            review_view = normalize_review_view(query_params.get("review_view", [None])[0])
            account_range_key = normalize_account_range(query_params.get("range", [None])[0])
            report_date = query_params.get("report_date", [None])[0]
            live_requested = (
                query_params.get("live", ["0"])[0].lower() in {"1", "true", "yes"}
                and parsed_url.path in {"/api/dashboard/summary", "/api/dashboard/timeseries"}
            )
            requested_room = active_room if parsed_url.path == "/" else None
            snapshot_room = requested_room
            if live_requested:
                snapshot_room = "live-api" if account_range_key in LIVE_SERIES_WINDOWS else "live"
            cache_key = (
                snapshot_room,
                review_view if requested_room == "review" else None,
                account_range_key,
                report_date,
            )
            if parsed_url.path == "/api/dashboard/review":
                cache_key = ("report", report_date)
                snapshot = snapshot_cache.get_or_load(
                    key=cache_key,
                    runtime_db_file=runtime_db_file,
                    loader=lambda: load_dashboard_review_report(
                        runtime_db_file=runtime_db_file, report_date=report_date,
                    ),
                )
            elif (
                enable_background_updater
                and live_requested
                and report_date is None
                and read_model.is_fresh(room="live", account_range_key=account_range_key)
            ):
                snapshot = read_model.get_snapshot(room="live", account_range_key=account_range_key)
            else:
                snapshot = snapshot_cache.get_or_load(
                    key=cache_key,
                    runtime_db_file=runtime_db_file,
                    loader=lambda: (
                        load_dashboard_live_snapshot(
                            now=now_provider().astimezone(),
                            runtime_db_file=runtime_db_file,
                            stop_budget_usdt=stop_budget_usdt,
                            entry_start_hour_utc=entry_start_hour_utc,
                            entry_end_hour_utc=entry_end_hour_utc,
                            testnet=testnet,
                            submit_orders=submit_orders,
                            account_range_key=account_range_key,
                            report_date=report_date,
                        )
                        if live_requested
                        else load_dashboard_snapshot(
                            now=now_provider().astimezone(),
                            runtime_db_file=runtime_db_file,
                            stop_budget_usdt=stop_budget_usdt,
                            entry_start_hour_utc=entry_start_hour_utc,
                            entry_end_hour_utc=entry_end_hour_utc,
                            testnet=testnet,
                            submit_orders=submit_orders,
                            account_range_key=account_range_key,
                            report_date=report_date,
                            room=requested_room,
                            review_view=review_view,
                        )
                    ),
                )
            if parsed_url.path in {"/api/dashboard", "/api/dashboard/summary", "/api/dashboard/timeseries", "/api/dashboard/tables", "/api/dashboard/review"}:
                known_chart_version = None
                if live_requested and parsed_url.path == "/api/dashboard/summary":
                    known_chart_version = query_params.get("chart_version", [None])[0]

                def _build_api_body() -> bytes:
                    if parsed_url.path == "/api/dashboard/summary":
                        payload = build_dashboard_summary_payload(snapshot)
                        if live_requested:
                            health = snapshot.get("health") or {}
                            payload["live_html"] = (
                                render_dashboard_body(
                                    snapshot,
                                    active_room="live",
                                    known_chart_version=known_chart_version,
                                    account_range_key=account_range_key,
                                )
                                if isinstance(health.get("items"), list)
                                else ""
                            )
                    elif parsed_url.path == "/api/dashboard/timeseries":
                        payload = build_dashboard_timeseries_payload(snapshot)
                    elif parsed_url.path == "/api/dashboard/tables":
                        payload = build_dashboard_tables_payload(snapshot)
                    elif parsed_url.path == "/api/dashboard/review":
                        payload = {
                            "daily_review_report": snapshot.get("daily_review_report"),
                            "report_date": report_date or (snapshot.get("daily_review_report") or {}).get("report_date"),
                        }
                    else:
                        payload = snapshot
                    return build_dashboard_response_json(payload).encode("utf-8")

                raw_body, gzip_body = response_body_cache.get_or_build(
                    key=(parsed_url.path, *cache_key, known_chart_version),
                    snapshot=snapshot,
                    builder=_build_api_body,
                )
                self._send_bytes(
                    raw_body=raw_body,
                    gzip_body=gzip_body,
                    content_type="application/json; charset=utf-8",
                )
                return
            if parsed_url.path == "/":
                trade_page = None
                if active_room == "review" and review_view == "overview":
                    page = query_params.get("trade_page", ["1"])[0]
                    trade_page = max(1, int(page)) if page.isdecimal() and len(page) <= 9 else 1
                fragment = query_params.get("fragment", ["0"])[0] == "1"
                render_page = render_dashboard_body if fragment else partial(render_dashboard_html, use_external_assets=True)
                raw_body, gzip_body = response_body_cache.get_or_build(
                    key=(parsed_url.path, *cache_key, trade_page, fragment),
                    snapshot=snapshot,
                    builder=lambda: render_page(
                        snapshot,
                        active_room=active_room,
                        review_view=review_view,
                        account_range_key=account_range_key,
                        trade_page=trade_page,
                    ).encode("utf-8"),
                )
                self._send_bytes(
                    raw_body=raw_body,
                    gzip_body=gzip_body,
                    content_type="text/html; charset=utf-8",
                )
                return
        def log_message(self, format, *args):  # noqa: A003
            return

    try:
        with server_factory((host, port), DashboardHandler) as server:
            server.serve_forever()
    finally:
        read_model.stop_background_updater()
    return 0
