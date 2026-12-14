from __future__ import annotations

import atexit
import os
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path


SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    source TEXT,
    decision_id TEXT,
    intent_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_events_timestamp
    ON audit_events(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_audit_events_event_type_timestamp
    ON audit_events(event_type, timestamp DESC);

CREATE TABLE IF NOT EXISTS signal_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    source TEXT,
    decision_id TEXT,
    intent_id TEXT,
    decision_type TEXT NOT NULL,
    symbol TEXT,
    previous_leader_symbol TEXT,
    next_leader_symbol TEXT,
    position_count INTEGER,
    order_status_count INTEGER,
    broker_response_count INTEGER,
    stop_replacement_count INTEGER,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_signal_decisions_timestamp
    ON signal_decisions(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_signal_decisions_decision_type_timestamp
    ON signal_decisions(decision_type, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_signal_decisions_next_leader_timestamp
    ON signal_decisions(next_leader_symbol, timestamp DESC);

CREATE TABLE IF NOT EXISTS broker_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    source TEXT,
    symbol TEXT,
    action_type TEXT NOT NULL,
    order_type TEXT,
    order_id TEXT,
    client_order_id TEXT,
    client_algo_id TEXT,
    decision_id TEXT,
    intent_id TEXT,
    order_status TEXT,
    side TEXT,
    quantity REAL,
    price REAL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_broker_orders_timestamp
    ON broker_orders(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_broker_orders_action_type_timestamp
    ON broker_orders(action_type, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_broker_orders_symbol_timestamp
    ON broker_orders(symbol, timestamp DESC);

CREATE TABLE IF NOT EXISTS trade_fills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    source TEXT,
    symbol TEXT,
    order_id TEXT,
    trade_id TEXT,
    client_order_id TEXT,
    decision_id TEXT,
    intent_id TEXT,
    order_status TEXT,
    execution_type TEXT,
    side TEXT,
    order_type TEXT,
    quantity TEXT,
    cumulative_quantity TEXT,
    average_price TEXT,
    last_price TEXT,
    realized_pnl TEXT,
    commission TEXT,
    commission_asset TEXT,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trade_fills_timestamp
    ON trade_fills(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_trade_fills_symbol_timestamp
    ON trade_fills(symbol, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_trade_fills_trade_id
    ON trade_fills(trade_id);

CREATE TABLE IF NOT EXISTS algo_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    source TEXT,
    symbol TEXT,
    algo_id TEXT,
    client_algo_id TEXT,
    decision_id TEXT,
    intent_id TEXT,
    algo_status TEXT,
    side TEXT,
    order_type TEXT,
    trigger_price TEXT,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_algo_orders_timestamp
    ON algo_orders(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_algo_orders_symbol_timestamp
    ON algo_orders(symbol, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_algo_orders_algo_id
    ON algo_orders(algo_id);

CREATE TABLE IF NOT EXISTS account_flows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    source TEXT,
    reason TEXT,
    asset TEXT,
    wallet_balance TEXT,
    cross_wallet_balance TEXT,
    balance_change TEXT,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_account_flows_timestamp
    ON account_flows(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_account_flows_reason_timestamp
    ON account_flows(reason, timestamp DESC);

CREATE TABLE IF NOT EXISTS trade_round_trips (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    round_trip_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    opened_at TEXT NOT NULL,
    closed_at TEXT NOT NULL,
    entry_fill_count INTEGER NOT NULL,
    exit_fill_count INTEGER NOT NULL,
    total_entry_quantity TEXT,
    total_exit_quantity TEXT,
    weighted_avg_entry_price TEXT,
    weighted_avg_exit_price TEXT,
    realized_pnl TEXT,
    commission TEXT,
    net_pnl TEXT,
    exit_reason TEXT,
    duration_seconds INTEGER,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trade_round_trips_closed_at
    ON trade_round_trips(closed_at DESC);
CREATE INDEX IF NOT EXISTS idx_trade_round_trips_symbol_closed_at
    ON trade_round_trips(symbol, closed_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_trade_round_trips_round_trip_id
    ON trade_round_trips(round_trip_id);

CREATE TABLE IF NOT EXISTS daily_review_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_date TEXT NOT NULL,
    window_start TEXT NOT NULL,
    window_end TEXT NOT NULL,
    generated_at TEXT NOT NULL,
    status TEXT NOT NULL,
    trade_count INTEGER NOT NULL,
    actual_total_pnl TEXT NOT NULL,
    counterfactual_total_pnl TEXT NOT NULL,
    pnl_delta TEXT NOT NULL,
    replayed_add_on_count INTEGER NOT NULL,
    stop_budget_usdt TEXT NOT NULL,
    entry_start_hour_utc INTEGER NOT NULL,
    entry_end_hour_utc INTEGER NOT NULL,
    warning_json TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_daily_review_reports_report_date
    ON daily_review_reports(report_date);
CREATE INDEX IF NOT EXISTS idx_daily_review_reports_generated_at
    ON daily_review_reports(generated_at DESC);


CREATE TABLE IF NOT EXISTS stop_exit_summaries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    symbol TEXT NOT NULL,
    round_trip_id TEXT NOT NULL,
    trigger_price TEXT,
    average_exit_price TEXT,
    slippage_abs TEXT,
    slippage_pct TEXT,
    exit_quantity TEXT,
    realized_pnl TEXT,
    commission TEXT,
    net_pnl TEXT,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_stop_exit_summaries_timestamp
    ON stop_exit_summaries(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_stop_exit_summaries_symbol_timestamp
    ON stop_exit_summaries(symbol, timestamp DESC);

CREATE TABLE IF NOT EXISTS position_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    source TEXT,
    leader_symbol TEXT,
    decision_id TEXT,
    intent_id TEXT,
    position_count INTEGER NOT NULL,
    order_status_count INTEGER NOT NULL,
    symbol_count INTEGER,
    submit_orders INTEGER,
    restore_positions INTEGER,
    execute_stop_replacements INTEGER,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_position_snapshots_timestamp
    ON position_snapshots(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_position_snapshots_leader_timestamp
    ON position_snapshots(leader_symbol, timestamp DESC);

CREATE TABLE IF NOT EXISTS account_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    source TEXT,
    decision_id TEXT,
    intent_id TEXT,
    wallet_balance TEXT,
    available_balance TEXT,
    equity TEXT,
    unrealized_pnl TEXT,
    position_count INTEGER NOT NULL,
    open_order_count INTEGER NOT NULL,
    leader_symbol TEXT,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_account_snapshots_timestamp
    ON account_snapshots(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_account_snapshots_leader_timestamp
    ON account_snapshots(leader_symbol, timestamp DESC);

CREATE TABLE IF NOT EXISTS notification_statuses (
    status_key TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS strategy_state (
    id INTEGER PRIMARY KEY,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dashboard_live_state (
    state_key TEXT PRIMARY KEY,
    timestamp TEXT NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dashboard_live_series (
    series_type TEXT NOT NULL,
    bucket_timestamp TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    PRIMARY KEY(series_type, bucket_timestamp)
);
CREATE INDEX IF NOT EXISTS idx_dashboard_live_series_timestamp
    ON dashboard_live_series(series_type, bucket_timestamp);

CREATE TABLE IF NOT EXISTS daily_open_prices (
    trading_day TEXT NOT NULL,
    symbol TEXT NOT NULL,
    open_price TEXT NOT NULL,
    source TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    PRIMARY KEY(trading_day, symbol)
);
CREATE INDEX IF NOT EXISTS idx_daily_open_prices_day
    ON daily_open_prices(trading_day, symbol);

CREATE TABLE IF NOT EXISTS trade_sync_cursors (
    cursor_kind TEXT NOT NULL,
    symbol TEXT NOT NULL DEFAULT '',
    cursor_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(cursor_kind, symbol)
);

CREATE TABLE IF NOT EXISTS trade_sync_dirty_symbols (
    symbol TEXT PRIMARY KEY,
    first_dirty_at TEXT NOT NULL,
    last_dirty_at TEXT NOT NULL,
    reasons_json TEXT NOT NULL,
    dirty_version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_trade_sync_dirty_symbols_last_dirty
    ON trade_sync_dirty_symbols(last_dirty_at, symbol);

CREATE TABLE IF NOT EXISTS trade_sync_orders (
    symbol TEXT NOT NULL,
    order_id TEXT NOT NULL,
    update_time TEXT,
    synced_at TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    PRIMARY KEY(symbol, order_id)
);
CREATE INDEX IF NOT EXISTS idx_trade_sync_orders_update_time
    ON trade_sync_orders(symbol, update_time DESC);

CREATE TABLE IF NOT EXISTS runtime_control_requests (
    request_key TEXT PRIMARY KEY,
    requested_at TEXT NOT NULL,
    reason TEXT
);
"""


_REUSED_RUNTIME_CONNECTION: ContextVar[tuple[Path, sqlite3.Connection] | None] = ContextVar(
    "reused_runtime_connection",
    default=None,
)
_ORIGINAL_SQLITE_CONNECT = sqlite3.connect
_BOOTSTRAPPED_DB_LOCK = threading.Lock()
_BOOTSTRAPPED_DB_IDENTITIES: set[tuple[Path, int, int]] = set()
_DASHBOARD_LIVE_SCHEMA_IDENTITIES: set[tuple[Path, int, int]] = set()
_MAX_CACHED_DB_IDENTITIES = 256
# Only the long-lived main thread keeps connections across operations.
# HTTP and background worker threads share one per session, then close it.
_MAIN_CONNECTIONS: dict[tuple[Path, bool], tuple[sqlite3.Connection, int, int]] = {}
_MAX_MAIN_CONNECTIONS = 8


def close_cached_runtime_connections() -> None:
    for connection, _, _ in _MAIN_CONNECTIONS.values():
        connection.close()
    _MAIN_CONNECTIONS.clear()


atexit.register(close_cached_runtime_connections)


def _runtime_connection_key(path: Path) -> Path:
    active = _REUSED_RUNTIME_CONNECTION.get()
    if active is not None and path == active[0]:
        return active[0]
    return Path(path).resolve()


def _db_file_identity(resolved_path: Path) -> tuple[Path, int, int] | None:
    try:
        stat = os.stat(resolved_path)
    except OSError:
        return None
    if stat.st_size <= 0:
        return None
    return (resolved_path, stat.st_dev, stat.st_ino)


def _is_db_bootstrapped(resolved_path: Path) -> bool:
    identity = _db_file_identity(resolved_path)
    if identity is None:
        return False
    with _BOOTSTRAPPED_DB_LOCK:
        return identity in _BOOTSTRAPPED_DB_IDENTITIES


def _mark_db_bootstrapped(resolved_path: Path) -> None:
    identity = _db_file_identity(resolved_path)
    if identity is None:
        return
    with _BOOTSTRAPPED_DB_LOCK:
        if len(_BOOTSTRAPPED_DB_IDENTITIES) >= _MAX_CACHED_DB_IDENTITIES:
            _BOOTSTRAPPED_DB_IDENTITIES.clear()
        _BOOTSTRAPPED_DB_IDENTITIES.add(identity)
        if len(_DASHBOARD_LIVE_SCHEMA_IDENTITIES) >= _MAX_CACHED_DB_IDENTITIES:
            _DASHBOARD_LIVE_SCHEMA_IDENTITIES.clear()
        _DASHBOARD_LIVE_SCHEMA_IDENTITIES.add(identity)


def reset_bootstrap_cache() -> None:
    with _BOOTSTRAPPED_DB_LOCK:
        _BOOTSTRAPPED_DB_IDENTITIES.clear()
        _DASHBOARD_LIVE_SCHEMA_IDENTITIES.clear()


def _get_reused_runtime_connection(path: Path) -> sqlite3.Connection | None:
    active = _REUSED_RUNTIME_CONNECTION.get()
    if active is None or active[0] != _runtime_connection_key(path):
        return None
    return active[1]


@contextmanager
def _reuse_runtime_connection(*, path: Path, connection: sqlite3.Connection):
    token = _REUSED_RUNTIME_CONNECTION.set((_runtime_connection_key(path), connection))
    try:
        yield connection
    finally:
        _REUSED_RUNTIME_CONNECTION.reset(token)


@contextmanager
def runtime_write_session(*, path: Path):
    """Reuse a single SQLite write connection and transaction for batched operations."""
    resolved_path = _runtime_connection_key(path)
    bootstrap_runtime_db(path=resolved_path)
    with _connect(resolved_path) as connection:
        with _reuse_runtime_connection(path=resolved_path, connection=connection):
            yield connection


@dataclass
class SQLiteLockStats:
    total_immediate_acquires: int = 0
    total_immediate_contentions: int = 0
    total_wait_seconds: float = 0.0
    max_wait_seconds: float = 0.0


_LOCK_STATS = SQLiteLockStats()


def get_sqlite_lock_stats() -> dict[str, object]:
    return {
        "total_immediate_acquires": _LOCK_STATS.total_immediate_acquires,
        "total_immediate_contentions": _LOCK_STATS.total_immediate_contentions,
        "total_wait_seconds": round(_LOCK_STATS.total_wait_seconds, 6),
        "max_wait_seconds": round(_LOCK_STATS.max_wait_seconds, 6),
    }


def reset_sqlite_lock_stats() -> None:
    _LOCK_STATS.total_immediate_acquires = 0
    _LOCK_STATS.total_immediate_contentions = 0
    _LOCK_STATS.total_wait_seconds = 0.0
    _LOCK_STATS.max_wait_seconds = 0.0


_SQLITE_LOCK_RETRY_DELAYS = (0.05, 0.2, 0.5)
_SQLITE_RETRY_BUSY_TIMEOUT_MS = 1000


def is_sqlite_lock_error(error: BaseException) -> bool:
    if not isinstance(error, sqlite3.OperationalError):
        return False
    message = str(error).lower()
    return "database is locked" in message or "database table is locked" in message or "database is busy" in message


def begin_immediate_with_retry(
    connection: sqlite3.Connection,
    *,
    logger_fn: Callable[..., None] | None = None,
) -> float:
    """Acquire the write lock with bounded retries before running user code.

    Returns the wait duration in seconds (0.0 if acquired immediately).
    """
    connection.execute(f"PRAGMA busy_timeout={_SQLITE_RETRY_BUSY_TIMEOUT_MS}")
    start_time = time.monotonic()
    _LOCK_STATS.total_immediate_acquires += 1
    try:
        for attempt in range(len(_SQLITE_LOCK_RETRY_DELAYS) + 1):
            try:
                connection.execute("BEGIN IMMEDIATE")
                wait_time = time.monotonic() - start_time
                if attempt > 0:
                    _LOCK_STATS.total_immediate_contentions += 1
                    _LOCK_STATS.total_wait_seconds += wait_time
                    if wait_time > _LOCK_STATS.max_wait_seconds:
                        _LOCK_STATS.max_wait_seconds = wait_time
                    if logger_fn is not None:
                        logger_fn(
                            f"sqlite write lock acquired after contention (attempt={attempt + 1}, wait_seconds={wait_time:.4f})"
                        )
                return wait_time
            except sqlite3.OperationalError as error:
                if not is_sqlite_lock_error(error) or attempt == len(_SQLITE_LOCK_RETRY_DELAYS):
                    raise
                delay = _SQLITE_LOCK_RETRY_DELAYS[attempt]
                time.sleep(delay)
        return time.monotonic() - start_time
    finally:
        try:
            connection.execute("PRAGMA busy_timeout=30000")
        except sqlite3.Error:
            pass


@contextmanager
def _connect(path: Path, *, readonly: bool = False):
    reused_connection = _get_reused_runtime_connection(path)
    if reused_connection is not None:
        yield reused_connection
        return

    resolved_path = Path(path).resolve()
    key = (resolved_path, readonly)
    keep_open = threading.current_thread() is threading.main_thread() and sqlite3.connect is _ORIGINAL_SQLITE_CONNECT
    cached = _MAIN_CONNECTIONS.pop(key, None) if keep_open else None
    if cached is not None:
        connection, device, inode = cached
        if _db_file_identity(resolved_path) == (resolved_path, device, inode):
            _MAIN_CONNECTIONS[key] = cached
            with connection:
                yield connection
            return
        connection.close()

    if readonly:
        if not resolved_path.exists():
            raise FileNotFoundError(f"runtime database does not exist at {resolved_path}")
        connection = sqlite3.connect(f"{resolved_path.as_uri()}?mode=ro", uri=True, timeout=30.0)
    else:
        resolved_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(resolved_path, timeout=30.0)

    try:
        if not readonly:
            if not _is_db_bootstrapped(resolved_path):
                connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("PRAGMA busy_timeout=30000")
        connection.execute("PRAGMA temp_store=MEMORY")
        connection.execute("PRAGMA cache_size=-16000")
        connection.execute("PRAGMA mmap_size=67108864")
        if keep_open:
            if len(_MAIN_CONNECTIONS) >= _MAX_MAIN_CONNECTIONS:
                oldest, _, _ = _MAIN_CONNECTIONS.pop(next(iter(_MAIN_CONNECTIONS)))
                oldest.close()
            stat = resolved_path.stat()
            _MAIN_CONNECTIONS[key] = (connection, stat.st_dev, stat.st_ino)
    except BaseException:
        connection.close()
        raise

    try:
        with connection:
            yield connection
    finally:
        if not keep_open:
            connection.close()


def _ensure_columns(*, connection: sqlite3.Connection, table_name: str, column_definitions: tuple[str, ...]) -> None:
    existing_columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table_name})").fetchall()}
    for column_definition in column_definitions:
        column_name = column_definition.split()[0]
        if column_name in existing_columns:
            continue
        connection.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_definition}")


def _migrate_runtime_db(connection: sqlite3.Connection) -> None:
    columns_by_table = {
        "audit_events": ("decision_id TEXT", "intent_id TEXT"),
        "signal_decisions": ("decision_id TEXT", "intent_id TEXT"),
        "broker_orders": ("client_algo_id TEXT", "decision_id TEXT", "intent_id TEXT"),
        "trade_fills": ("decision_id TEXT", "intent_id TEXT"),
        "algo_orders": ("decision_id TEXT", "intent_id TEXT"),
        "position_snapshots": ("decision_id TEXT", "intent_id TEXT"),
        "account_snapshots": ("decision_id TEXT", "intent_id TEXT"),
        "trade_sync_dirty_symbols": ("dirty_version INTEGER NOT NULL DEFAULT 1",),
    }
    for table_name, column_definitions in columns_by_table.items():
        _ensure_columns(connection=connection, table_name=table_name, column_definitions=column_definitions)

    connection.executescript(
        """
        CREATE INDEX IF NOT EXISTS idx_audit_events_decision_id
            ON audit_events(decision_id);
        CREATE INDEX IF NOT EXISTS idx_audit_events_intent_id
            ON audit_events(intent_id);

        CREATE INDEX IF NOT EXISTS idx_signal_decisions_decision_id
            ON signal_decisions(decision_id);
        CREATE INDEX IF NOT EXISTS idx_signal_decisions_intent_id
            ON signal_decisions(intent_id);

        CREATE INDEX IF NOT EXISTS idx_broker_orders_decision_id
            ON broker_orders(decision_id);
        CREATE INDEX IF NOT EXISTS idx_broker_orders_intent_id
            ON broker_orders(intent_id);
        CREATE INDEX IF NOT EXISTS idx_broker_orders_client_order_id
            ON broker_orders(client_order_id);
        CREATE INDEX IF NOT EXISTS idx_broker_orders_client_algo_id
            ON broker_orders(client_algo_id);

        CREATE INDEX IF NOT EXISTS idx_trade_fills_decision_id
            ON trade_fills(decision_id);
        CREATE INDEX IF NOT EXISTS idx_trade_fills_intent_id
            ON trade_fills(intent_id);
        CREATE INDEX IF NOT EXISTS idx_trade_fills_client_order_id
            ON trade_fills(client_order_id);
        CREATE INDEX IF NOT EXISTS idx_algo_orders_decision_id
            ON algo_orders(decision_id);
        CREATE INDEX IF NOT EXISTS idx_algo_orders_intent_id
            ON algo_orders(intent_id);
        CREATE INDEX IF NOT EXISTS idx_algo_orders_client_algo_id
            ON algo_orders(client_algo_id);

        CREATE INDEX IF NOT EXISTS idx_position_snapshots_decision_id
            ON position_snapshots(decision_id);
        CREATE INDEX IF NOT EXISTS idx_position_snapshots_intent_id
            ON position_snapshots(intent_id);

        CREATE INDEX IF NOT EXISTS idx_account_snapshots_decision_id
            ON account_snapshots(decision_id);
        CREATE INDEX IF NOT EXISTS idx_account_snapshots_intent_id
            ON account_snapshots(intent_id);
        """
    )
    has_trade_fill_dedup_index = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'idx_trade_fills_symbol_trade_id'"
    ).fetchone()
    if has_trade_fill_dedup_index is None:
        connection.execute(
            """
            DELETE FROM trade_fills
            WHERE trade_id IS NOT NULL
              AND id NOT IN (
                  SELECT MIN(id)
                  FROM trade_fills
                  WHERE trade_id IS NOT NULL
                  GROUP BY symbol, trade_id
              )
            """
        )
        connection.execute(
            """
            CREATE UNIQUE INDEX idx_trade_fills_symbol_trade_id
                ON trade_fills(symbol, trade_id)
                WHERE trade_id IS NOT NULL
            """
        )


def bootstrap_runtime_db(*, path: Path) -> None:
    resolved_path = _runtime_connection_key(path)
    if _is_db_bootstrapped(resolved_path):
        return
    with _connect(resolved_path) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.executescript(SCHEMA)
        _migrate_runtime_db(connection)
    _mark_db_bootstrapped(resolved_path)


def ensure_dashboard_live_schema(*, path: Path) -> None:
    """Create only the small live projection used by dashboard refreshes."""
    resolved_path = _runtime_connection_key(path)
    identity = _db_file_identity(resolved_path)
    if identity is not None:
        with _BOOTSTRAPPED_DB_LOCK:
            if identity in _DASHBOARD_LIVE_SCHEMA_IDENTITIES:
                return
    with _connect(resolved_path) as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS dashboard_live_state (
                state_key TEXT PRIMARY KEY,
                timestamp TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS dashboard_live_series (
                series_type TEXT NOT NULL,
                bucket_timestamp TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                PRIMARY KEY(series_type, bucket_timestamp)
            );
            CREATE INDEX IF NOT EXISTS idx_dashboard_live_series_timestamp
                ON dashboard_live_series(series_type, bucket_timestamp);
            """
        )
    identity = _db_file_identity(resolved_path)
    if identity is not None:
        with _BOOTSTRAPPED_DB_LOCK:
            if len(_DASHBOARD_LIVE_SCHEMA_IDENTITIES) >= _MAX_CACHED_DB_IDENTITIES:
                _DASHBOARD_LIVE_SCHEMA_IDENTITIES.clear()
            _DASHBOARD_LIVE_SCHEMA_IDENTITIES.add(identity)
