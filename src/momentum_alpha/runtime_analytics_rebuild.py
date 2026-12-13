from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Mapping
from datetime import datetime, timedelta
from decimal import Decimal
import fcntl
from functools import wraps
from operator import itemgetter
from pathlib import Path

from momentum_alpha.orders import is_strategy_client_order_id
from momentum_alpha.runtime_schema import _connect, begin_immediate_with_retry

from .runtime_analytics_common import _as_utc_iso, _decimal_to_text, _json_dumps, _json_loads, _text_to_decimal, _text_to_optional_decimal
from .runtime_analytics_legs import _build_trade_round_trip_leg_payload, _position_net_risk, _strategy_stop_client_order_id
from .runtime_analytics_stops import (
    _extract_stop_trigger_price_from_broker_order,
    _extract_stop_trigger_price_from_signal_decision,
    _resolve_stop_trigger_price_for_exit,
)


def _serialize_analytics_rebuilds(function):
    """Serialize rebuild readers and writers across poll/stream/timer processes."""

    @wraps(function)
    def _wrapped(*args, **kwargs):
        path = Path(kwargs["path"])
        if not path.exists():
            return function(*args, **kwargs)
        lock_path = path.with_name(f"{path.name}.analytics.lock")
        with lock_path.open("a+") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                return function(*args, **kwargs)
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    return _wrapped


def _snapshot_position_risk(position: object) -> Decimal | None:
    if not isinstance(position, Mapping):
        return None
    legs = position.get("legs") or []
    if not isinstance(legs, (list, tuple)) or not legs:
        return None
    direction = str(position.get("side") or position.get("direction") or "LONG").upper()
    stop_price = _snapshot_position_stop_price(position)
    if stop_price is None:
        return None
    return _position_net_risk(legs=legs, stop_price=stop_price, direction=direction)


def _snapshot_position_stop_price(position: object) -> Decimal | None:
    if not isinstance(position, Mapping):
        return None
    stop_price = _text_to_optional_decimal(position.get("stop_price"))
    if stop_price is not None and stop_price > Decimal("0"):
        return stop_price
    legs = position.get("legs") or []
    if not isinstance(legs, (list, tuple)) or not legs:
        return None
    candidate_stop_prices: list[Decimal] = []
    for leg in legs:
        if not isinstance(leg, Mapping):
            continue
        leg_stop = _text_to_optional_decimal(leg.get("stop_price"))
        if leg_stop is None or leg_stop <= Decimal("0"):
            continue
        candidate_stop_prices.append(leg_stop)
    if not candidate_stop_prices:
        return None
    first_stop = candidate_stop_prices[0]
    if any(leg_stop != first_stop for leg_stop in candidate_stop_prices[1:]):
        return None
    return first_stop


def _snapshot_position_has_valid_stop(position: object) -> bool:
    if not isinstance(position, Mapping):
        return False
    stop_price = _text_to_optional_decimal(position.get("stop_price"))
    if stop_price is not None and stop_price > Decimal("0"):
        return True
    legs = position.get("legs") or []
    if not isinstance(legs, (list, tuple)):
        return False
    for leg in legs:
        if not isinstance(leg, Mapping):
            continue
        leg_stop = _text_to_optional_decimal(leg.get("stop_price"))
        if leg_stop is not None and leg_stop > Decimal("0"):
            return True
    return False


def _timeline_peak_cumulative_risk(
    *,
    legs: list[dict],
    opened_at: datetime,
    closed_at: datetime,
    trade_side: str | None,
    stop_events: list[tuple[datetime, Decimal]],
) -> Decimal | None:
    if not legs:
        return None

    normalized_legs: list[dict] = []
    for leg in legs:
        leg_opened_at = datetime.fromisoformat(str(leg.get("opened_at") or ""))
        if leg_opened_at < opened_at or leg_opened_at > closed_at:
            continue
        quantity = _text_to_optional_decimal(leg.get("quantity"))
        entry_price = _text_to_optional_decimal(leg.get("entry_price"))
        stop_price_at_entry = _text_to_optional_decimal(leg.get("stop_price_at_entry"))
        if quantity is None or entry_price is None:
            return None
        normalized_legs.append(
            {
                "opened_at": leg_opened_at,
                "quantity": quantity,
                "entry_price": entry_price,
                "stop_price_at_entry": stop_price_at_entry,
            }
        )

    if not normalized_legs:
        return None

    # Include the last stop before entry and only changes through the exit.
    start = bisect_left(stop_events, opened_at, key=itemgetter(0))
    end = bisect_right(stop_events, closed_at, lo=start, key=itemgetter(0))
    timeline_points = sorted(
        {
            *(leg["opened_at"] for leg in normalized_legs),
            *(timestamp for timestamp, _ in stop_events[start:end]),
        }
    )
    if not timeline_points:
        return None

    peak_risk: Decimal | None = None
    current_stop = stop_events[start - 1][1] if start else None
    stop_index = start
    for timeline_point in timeline_points:
        while stop_index < len(stop_events) and stop_events[stop_index][0] <= timeline_point:
            current_stop = stop_events[stop_index][1]
            stop_index += 1

        active_legs = [leg for leg in normalized_legs if leg["opened_at"] <= timeline_point]
        if not active_legs:
            continue

        effective_stop = current_stop
        if effective_stop is None:
            stop_candidates = [leg["stop_price_at_entry"] for leg in active_legs if leg["stop_price_at_entry"] is not None and leg["stop_price_at_entry"] > Decimal("0")]
            if stop_candidates:
                if trade_side == "SELL":
                    effective_stop = min(stop_candidates)
                else:
                    effective_stop = max(stop_candidates)
        if effective_stop is None:
            continue

        direction = "SHORT" if trade_side == "SELL" else "LONG"
        risk = _position_net_risk(
            legs=active_legs,
            stop_price=effective_stop,
            direction=direction,
        )
        if risk is None:
            continue
        if peak_risk is None or risk > peak_risk:
            peak_risk = risk

    return peak_risk


def _snapshot_peak_cumulative_risk(
    *,
    snapshot_entries: list[tuple[datetime, str, str]],
    snapshot_times: list[datetime],
    parsed_positions_cache: dict[int, Mapping | None],
    symbol: str,
    opened_at: datetime,
    closed_at: datetime,
) -> Decimal | None:
    lo = bisect_left(snapshot_times, opened_at)
    hi = bisect_right(snapshot_times, closed_at)
    if lo >= hi:
        return None
    symbol_needle = f'"{symbol}"'
    peak_risk: Decimal | None = None
    current_timestamp_text: str | None = None
    current_timestamp_risk: Decimal | None = None
    for idx in range(lo, hi):
        _snapshot_time, timestamp_text, payload_json = snapshot_entries[idx]
        if current_timestamp_text is not None and timestamp_text != current_timestamp_text:
            if current_timestamp_risk is not None and (peak_risk is None or current_timestamp_risk > peak_risk):
                peak_risk = current_timestamp_risk
            current_timestamp_risk = None
        current_timestamp_text = timestamp_text
        if symbol_needle not in payload_json:
            continue
        positions = parsed_positions_cache.get(idx)
        if positions is None and idx not in parsed_positions_cache:
            payload = _json_loads(payload_json)
            raw_positions = payload.get("positions")
            positions = raw_positions if isinstance(raw_positions, Mapping) else None
            parsed_positions_cache[idx] = positions
        if not positions:
            continue
        position = positions.get(symbol)
        if not _snapshot_position_has_valid_stop(position):
            continue
        risk = _snapshot_position_risk(position)
        if risk is None:
            continue
        current_timestamp_risk = risk
    if current_timestamp_risk is not None and (peak_risk is None or current_timestamp_risk > peak_risk):
        peak_risk = current_timestamp_risk
    return peak_risk


@_serialize_analytics_rebuilds
def rebuild_trade_analytics(*, path: Path) -> None:
    if not path.exists():
        return
    with _connect(path, readonly=True) as read_connection:
        fill_rows = read_connection.execute(
            """
            SELECT
                timestamp,
                symbol,
                side,
                order_type,
                quantity,
                average_price,
                last_price,
                realized_pnl,
                commission,
                commission_asset,
                order_id,
                trade_id,
                client_order_id
            FROM trade_fills
            ORDER BY timestamp ASC, id ASC
            """
        ).fetchall()
        algo_rows = read_connection.execute(
            """
            SELECT timestamp, symbol, trigger_price, algo_status, order_type, client_algo_id
            FROM algo_orders
            ORDER BY timestamp ASC, id ASC
            """
        ).fetchall()
        signal_rows = read_connection.execute(
            """
            SELECT timestamp, symbol, decision_type, payload_json
            FROM signal_decisions
            WHERE decision_type IN ('base_entry', 'add_on', 'stop_update')
            ORDER BY timestamp ASC, id ASC
            """
        ).fetchall()

    algo_by_symbol: dict[str, list[dict]] = {}
    triggered_stop_algo_times_by_symbol: dict[str, list[datetime]] = {}
    stop_trigger_by_client_order_id: dict[str, Decimal] = {}
    stop_events_by_symbol: dict[str, list[tuple[datetime, Decimal]]] = {}
    for timestamp, symbol, trigger_price, algo_status, order_type, client_algo_id in algo_rows:
        if not symbol:
            continue
        parsed_time = datetime.fromisoformat(timestamp)
        parsed_trigger_price = _text_to_optional_decimal(trigger_price)
        algo_by_symbol.setdefault(symbol, []).append(
            {
                "timestamp": timestamp,
                "time": parsed_time,
                "trigger_price": parsed_trigger_price,
                "algo_status": algo_status,
                "order_type": order_type,
                "client_algo_id": client_algo_id,
            }
        )
        if (
            order_type == "STOP_MARKET"
            and algo_status == "TRIGGERED"
            and is_strategy_client_order_id(client_algo_id)
        ):
            triggered_stop_algo_times_by_symbol.setdefault(symbol, []).append(parsed_time)
        if client_algo_id and parsed_trigger_price is not None:
            stop_trigger_by_client_order_id[client_algo_id] = parsed_trigger_price
    for times in triggered_stop_algo_times_by_symbol.values():
        times.sort()

    signal_stop_price_by_symbol: dict[str, list[dict]] = {}
    for timestamp, symbol, decision_type, payload_json in signal_rows:
        if not symbol:
            continue
        payload = _json_loads(payload_json)
        parsed_stop_price = _extract_stop_trigger_price_from_signal_decision(payload)
        if parsed_stop_price is None:
            continue
        signal_stop_price_by_symbol.setdefault(symbol, []).append(
            {
                "timestamp": datetime.fromisoformat(timestamp),
                "decision_type": decision_type,
                "leg_type": payload.get("leg_type"),
                "stop_price": parsed_stop_price,
            }
        )
    # Older rows may encode the order type and client ID only in the payload.
    with _connect(path, readonly=True) as read_connection:
        broker_rows = read_connection.execute(
            """
            SELECT timestamp, symbol, order_type, client_order_id, price, payload_json
            FROM broker_orders
            WHERE symbol IS NOT NULL AND symbol != ''
              AND (order_type IS NULL OR order_type = 'STOP_MARKET' COLLATE NOCASE)
            ORDER BY timestamp ASC, id ASC
            """
        )
        for timestamp, symbol, order_type, client_order_id, price, payload_json in broker_rows:
            payload = _json_loads(payload_json)
            if not client_order_id:
                client_order_id = payload.get("clientAlgoId") or payload.get("clientOrderId")
            if not client_order_id:
                continue
            trigger_price = _extract_stop_trigger_price_from_broker_order(
                order_type=order_type,
                price=price,
                payload=payload,
            )
            if trigger_price is None:
                continue
            stop_events_by_symbol.setdefault(symbol, []).append((datetime.fromisoformat(timestamp), trigger_price))
            stop_trigger_by_client_order_id.setdefault(client_order_id, trigger_price)
            if is_strategy_client_order_id(client_order_id):
                stop_client_order_id = _strategy_stop_client_order_id(client_order_id)
                if stop_client_order_id is not None:
                    stop_trigger_by_client_order_id.setdefault(stop_client_order_id, trigger_price)

    for events in stop_events_by_symbol.values():
        events.sort(key=itemgetter(0))

    active_round_trips: dict[str, dict] = {}
    symbol_counters: dict[str, int] = {}
    completed_round_trips: list[dict] = []

    for (
        timestamp,
        symbol,
        side,
        order_type,
        quantity,
        average_price,
        last_price,
        realized_pnl,
        commission,
        commission_asset,
        order_id,
        trade_id,
        client_order_id,
    ) in fill_rows:
        if not symbol:
            continue
        qty = _text_to_decimal(quantity)
        if qty <= Decimal("0"):
            continue
        fill_time = datetime.fromisoformat(timestamp)
        # User Stream's average price is cumulative for the order. Each
        # trade_fills row represents one execution, so use its last price.
        fill_price = _text_to_decimal(last_price) or _text_to_decimal(average_price)
        fill_snapshot = {
            "timestamp": timestamp,
            "time": fill_time,
            "side": side,
            "order_type": order_type,
            "quantity": qty,
            "price": fill_price,
            "realized_pnl": _text_to_decimal(realized_pnl),
            "commission": _text_to_decimal(commission),
            "commission_asset": commission_asset,
            "order_id": order_id,
            "trade_id": trade_id,
            "client_order_id": client_order_id,
        }

        round_trip = active_round_trips.get(symbol)
        if side == "BUY":
            if round_trip is None or round_trip["net_quantity"] <= Decimal("0"):
                sequence = symbol_counters.get(symbol, 0) + 1
                symbol_counters[symbol] = sequence
                round_trip = {
                    "round_trip_id": f"{symbol}:{sequence}",
                    "symbol": symbol,
                    "opened_at": fill_time,
                    "entry_fills": [],
                    "exit_fills": [],
                    "net_quantity": Decimal("0"),
                }
                active_round_trips[symbol] = round_trip
            round_trip["entry_fills"].append(fill_snapshot)
            round_trip["net_quantity"] += qty
            continue

        if side != "SELL" or round_trip is None:
            continue

        round_trip["exit_fills"].append(fill_snapshot)
        round_trip["net_quantity"] -= qty
        if round_trip["net_quantity"] > Decimal("0"):
            continue

        entry_fills = round_trip["entry_fills"]
        exit_fills = round_trip["exit_fills"]
        total_entry_qty = sum((item["quantity"] for item in entry_fills), Decimal("0"))
        total_exit_qty = sum((item["quantity"] for item in exit_fills), Decimal("0"))
        if total_entry_qty <= Decimal("0") or total_exit_qty <= Decimal("0"):
            active_round_trips.pop(symbol, None)
            continue
        weighted_entry = sum((item["quantity"] * item["price"] for item in entry_fills), Decimal("0")) / total_entry_qty
        weighted_exit = sum((item["quantity"] * item["price"] for item in exit_fills), Decimal("0")) / total_exit_qty
        realized_total = sum((item["realized_pnl"] for item in [*entry_fills, *exit_fills]), Decimal("0"))
        commission_total = sum((item["commission"] for item in [*entry_fills, *exit_fills]), Decimal("0"))
        net_total = realized_total - commission_total
        closed_at = exit_fills[-1]["time"]
        has_stop_market_exit = any(item["order_type"] == "STOP_MARKET" for item in exit_fills)
        has_strategy_stop_client_id = any(
            is_strategy_client_order_id(item["client_order_id"]) and str(item["client_order_id"]).endswith("s")
            for item in exit_fills
        )
        has_triggered_stop_algo = False
        if not (has_stop_market_exit or has_strategy_stop_client_id):
            triggered_times = triggered_stop_algo_times_by_symbol.get(symbol)
            if triggered_times:
                idx = bisect_left(triggered_times, round_trip["opened_at"])
                has_triggered_stop_algo = idx < len(triggered_times) and triggered_times[idx] <= closed_at
        exit_reason = (
            "stop_loss"
            if has_stop_market_exit or has_strategy_stop_client_id or has_triggered_stop_algo
            else "sell"
        )
        duration_seconds = int((closed_at - round_trip["opened_at"]).total_seconds())
        legs, base_leg_risk, peak_cumulative_risk = _build_trade_round_trip_leg_payload(
            entry_fills=entry_fills,
            total_entry_qty=total_entry_qty,
            weighted_exit_price=weighted_exit,
            commission_total=commission_total,
            stop_trigger_by_client_order_id=stop_trigger_by_client_order_id,
            signal_stop_price_candidates=signal_stop_price_by_symbol.get(symbol, []),
        )
        stop_events = stop_events_by_symbol.get(symbol, [])
        needs_snapshot_fallback = True
        if stop_events:
            trade_side = str(entry_fills[0]["side"] or "").upper() if entry_fills else None
            timeline_peak_cumulative_risk = _timeline_peak_cumulative_risk(
                legs=legs,
                opened_at=round_trip["opened_at"],
                closed_at=closed_at,
                trade_side=trade_side,
                stop_events=stop_events,
            )
            if timeline_peak_cumulative_risk is not None:
                peak_cumulative_risk = timeline_peak_cumulative_risk
                needs_snapshot_fallback = False
        completed_round_trips.append(
            {
                "round_trip_id": round_trip["round_trip_id"],
                "symbol": symbol,
                "opened_at": round_trip["opened_at"],
                "closed_at": closed_at,
                "entry_fills": entry_fills,
                "exit_fills": exit_fills,
                "total_entry_qty": total_entry_qty,
                "total_exit_qty": total_exit_qty,
                "weighted_entry": weighted_entry,
                "weighted_exit": weighted_exit,
                "realized_total": realized_total,
                "commission_total": commission_total,
                "net_total": net_total,
                "exit_reason": exit_reason,
                "duration_seconds": duration_seconds,
                "legs": legs,
                "base_leg_risk": base_leg_risk,
                "peak_cumulative_risk": peak_cumulative_risk,
                "needs_snapshot_fallback": needs_snapshot_fallback,
            }
        )
        active_round_trips.pop(symbol, None)

    fallback_trips = [item for item in completed_round_trips if item["needs_snapshot_fallback"]]
    if fallback_trips:
        min_opened = min(item["opened_at"] for item in fallback_trips) - timedelta(days=1)
        max_closed = max(item["closed_at"] for item in fallback_trips) + timedelta(days=1)
        with _connect(path, readonly=True) as snap_connection:
            raw_snapshot_rows = snap_connection.execute(
                """
                SELECT timestamp, payload_json
                FROM position_snapshots
                WHERE timestamp >= ? AND timestamp <= ?
                  AND payload_json LIKE '%"positions"%'
                ORDER BY timestamp ASC, id ASC
                """,
                (_as_utc_iso(min_opened), _as_utc_iso(max_closed)),
            ).fetchall()
        snapshot_entries: list[tuple[datetime, str, str]] = [
            (datetime.fromisoformat(ts), ts, payload_json or "{}")
            for ts, payload_json in raw_snapshot_rows
        ]
        snapshot_times = [entry[0] for entry in snapshot_entries]
        parsed_positions_cache: dict[int, Mapping | None] = {}
        for item in fallback_trips:
            snapshot_peak_cumulative_risk = _snapshot_peak_cumulative_risk(
                snapshot_entries=snapshot_entries,
                snapshot_times=snapshot_times,
                parsed_positions_cache=parsed_positions_cache,
                symbol=item["symbol"],
                opened_at=item["opened_at"],
                closed_at=item["closed_at"],
            )
            if snapshot_peak_cumulative_risk is not None:
                item["peak_cumulative_risk"] = snapshot_peak_cumulative_risk

    round_trip_insert_rows: list[tuple] = []
    stop_exit_insert_rows: list[tuple] = []
    for item in completed_round_trips:
        entry_fills = item["entry_fills"]
        exit_fills = item["exit_fills"]
        symbol = item["symbol"]
        closed_at = item["closed_at"]
        weighted_exit = item["weighted_exit"]
        round_trip_payload = {
            "entry_order_ids": [fill["order_id"] for fill in entry_fills if fill["order_id"] is not None],
            "exit_order_ids": [fill["order_id"] for fill in exit_fills if fill["order_id"] is not None],
            "entry_trade_ids": [fill["trade_id"] for fill in entry_fills if fill["trade_id"] is not None],
            "exit_trade_ids": [fill["trade_id"] for fill in exit_fills if fill["trade_id"] is not None],
            "leg_count": len(item["legs"]),
            "add_on_leg_count": max(len(item["legs"]) - 1, 0),
            "base_leg_risk": _decimal_to_text(item["base_leg_risk"]),
            "peak_cumulative_risk": _decimal_to_text(item["peak_cumulative_risk"]),
            "legs": item["legs"],
        }
        round_trip_insert_rows.append(
            (
                item["round_trip_id"],
                symbol,
                _as_utc_iso(item["opened_at"]),
                _as_utc_iso(closed_at),
                len(entry_fills),
                len(exit_fills),
                _decimal_to_text(item["total_entry_qty"]),
                _decimal_to_text(item["total_exit_qty"]),
                _decimal_to_text(item["weighted_entry"]),
                _decimal_to_text(weighted_exit),
                _decimal_to_text(item["realized_total"]),
                _decimal_to_text(item["commission_total"]),
                _decimal_to_text(item["net_total"]),
                item["exit_reason"],
                item["duration_seconds"],
                _json_dumps(round_trip_payload),
            )
        )
        if item["exit_reason"] == "stop_loss":
            trigger_price = _resolve_stop_trigger_price_for_exit(
                exit_fills=exit_fills,
                symbol=symbol,
                opened_at=item["opened_at"],
                stop_trigger_by_client_order_id=stop_trigger_by_client_order_id,
                algo_by_symbol=algo_by_symbol,
            )
            slippage_abs = None
            slippage_pct = None
            if trigger_price is not None and trigger_price > Decimal("0"):
                slippage_abs = max(trigger_price - weighted_exit, Decimal("0"))
                slippage_pct = (slippage_abs / trigger_price) * Decimal("100")
            stop_exit_insert_rows.append(
                (
                    _as_utc_iso(closed_at),
                    symbol,
                    item["round_trip_id"],
                    _decimal_to_text(trigger_price),
                    _decimal_to_text(weighted_exit),
                    _decimal_to_text(slippage_abs),
                    _decimal_to_text(slippage_pct),
                    _decimal_to_text(item["total_exit_qty"]),
                    _decimal_to_text(item["realized_total"]),
                    _decimal_to_text(item["commission_total"]),
                    _decimal_to_text(item["net_total"]),
                    _json_dumps({"entry_fill_count": len(entry_fills), "exit_fill_count": len(exit_fills)}),
                )
            )

    with _connect(path) as write_connection:
        begin_immediate_with_retry(write_connection)
        write_connection.execute("DELETE FROM trade_round_trips")
        write_connection.execute("DELETE FROM stop_exit_summaries")
        if round_trip_insert_rows:
            write_connection.executemany(
                """
                INSERT INTO trade_round_trips(
                    round_trip_id,
                    symbol,
                    opened_at,
                    closed_at,
                    entry_fill_count,
                    exit_fill_count,
                    total_entry_quantity,
                    total_exit_quantity,
                    weighted_avg_entry_price,
                    weighted_avg_exit_price,
                    realized_pnl,
                    commission,
                    net_pnl,
                    exit_reason,
                    duration_seconds,
                    payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                round_trip_insert_rows,
            )
        if stop_exit_insert_rows:
            write_connection.executemany(
                """
                INSERT INTO stop_exit_summaries(
                    timestamp,
                    symbol,
                    round_trip_id,
                    trigger_price,
                    average_exit_price,
                    slippage_abs,
                    slippage_pct,
                    exit_quantity,
                    realized_pnl,
                    commission,
                    net_pnl,
                    payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                stop_exit_insert_rows,
            )
