from __future__ import annotations

from datetime import datetime
from decimal import Decimal
import heapq
from time import perf_counter_ns
from typing import TypedDict

from momentum_alpha.audit import AuditRecorder
from momentum_alpha.runtime_store import (
    insert_account_snapshot,
    insert_broker_order,
    insert_position_snapshot,
    insert_signal_decision,
)
from momentum_alpha.structured_log import emit_structured_log
from momentum_alpha.trace_ids import build_intent_id_from_client_order_id


class PollMetrics(TypedDict):
    elapsed_ms: float
    stage_ms: dict[str, float]


class PollTiming:
    """Measure consecutive wall-clock intervals on the polling thread."""

    def __init__(self) -> None:
        self.stage = "setup"
        self._start = self._last = perf_counter_ns()
        self._durations: dict[str, int] = {}

    def switch(self, stage: str) -> float:
        """Start the next stage and return the previous interval in milliseconds."""
        now = perf_counter_ns()
        elapsed = now - self._last
        self._durations[self.stage] = self._durations.get(self.stage, 0) + elapsed
        self._last = now
        self.stage = stage
        return round(elapsed / 1_000_000, 3)

    def metrics(self) -> PollMetrics:
        now = perf_counter_ns()
        durations = self._durations.copy()
        durations[self.stage] = durations.get(self.stage, 0) + (now - self._last)
        return {
            "elapsed_ms": round((now - self._start) / 1_000_000, 3),
            "stage_ms": {stage: round(ns / 1_000_000, 3) for stage, ns in durations.items()},
        }


def _record_telemetry_error(
    *,
    audit_recorder: AuditRecorder | None,
    now: datetime,
    event_type: str,
    level_event: str,
    payload: dict,
    error: str,
) -> None:
    if audit_recorder is None:
        return
    payload_with_error = {**payload, "error": error}
    if audit_recorder.error_logger is not None:
        emit_structured_log(
            audit_recorder.error_logger,
            service=audit_recorder.source or "telemetry",
            event=level_event,
            level="ERROR",
            **payload_with_error,
        )
    try:
        audit_recorder.record(event_type=event_type, now=now, payload=payload_with_error)
    except Exception:
        pass


def _serialize_snapshot_position(position) -> dict:
    legs = []
    for leg in getattr(position, "legs", ()) or ():
        legs.append(
            {
                "symbol": leg.symbol,
                "quantity": str(leg.quantity),
                "entry_price": str(leg.entry_price),
                "stop_price": str(leg.stop_price),
                "opened_at": leg.opened_at.isoformat(),
                "leg_type": leg.leg_type,
                "leg_source": leg.leg_source,
                "entry_order_id": leg.entry_order_id,
            }
        )
    payload = {
        "symbol": getattr(position, "symbol", None),
        "stop_price": str(getattr(position, "stop_price", None)),
        "legs": legs,
    }
    total_quantity = getattr(position, "total_quantity", None)
    if total_quantity is not None:
        payload["total_quantity"] = str(total_quantity)
    return payload


def _build_snapshot_market_context_payload(
    *,
    leader_symbol: str | None,
    market_payloads: dict[str, dict] | None,
    leader_gap_pct: Decimal | None,
) -> dict:
    return {
        "leader_symbol": leader_symbol,
        "leader_gap_pct": str(leader_gap_pct) if leader_gap_pct is not None else None,
        "candidates": list((market_payloads or {}).values())[:5],
    }


def _record_position_snapshot(
    *,
    audit_recorder: AuditRecorder | None,
    now: datetime,
    leader_symbol: str | None,
    decision_id: str | None = None,
    intent_id: str | None = None,
    position_count: int,
    order_status_count: int,
    symbol_count: int | None = None,
    submit_orders: bool | None = None,
    restore_positions: bool | None = None,
    execute_stop_replacements: bool | None = None,
    positions: dict[str, object] | None = None,
    market_payloads: dict[str, dict] | None = None,
    market_context: dict | None = None,
    payload: dict | None = None,
) -> None:
    if audit_recorder is None or audit_recorder.runtime_db_path is None:
        return
    try:
        snapshot_payload = dict(payload or {})
        snapshot_positions: dict[str, dict] = {}
        for symbol, position in (positions or {}).items():
            position_payload = _serialize_snapshot_position(position)
            if market_payloads is not None and symbol in market_payloads:
                position_payload.update(market_payloads[symbol])
            snapshot_positions[symbol] = position_payload
        if snapshot_positions:
            snapshot_payload["positions"] = snapshot_positions
        if market_context is not None:
            snapshot_payload["market_context"] = market_context
        insert_position_snapshot(
            path=audit_recorder.runtime_db_path,
            timestamp=now,
            source=audit_recorder.source,
            leader_symbol=leader_symbol,
            decision_id=decision_id,
            intent_id=intent_id,
            position_count=position_count,
            order_status_count=order_status_count,
            symbol_count=symbol_count,
            submit_orders=submit_orders,
            restore_positions=restore_positions,
            execute_stop_replacements=execute_stop_replacements,
            payload=snapshot_payload,
        )
    except Exception as exc:
        _record_telemetry_error(
            audit_recorder=audit_recorder,
            now=now,
            event_type="position_snapshot_insert_error",
            level_event="position-snapshot-insert-error",
            payload={
                "decision_id": decision_id,
                "intent_id": intent_id,
                "leader_symbol": leader_symbol,
            },
            error=str(exc),
        )


def _record_signal_decision(
    *,
    audit_recorder: AuditRecorder | None,
    now: datetime,
    decision_id: str | None = None,
    intent_id: str | None = None,
    decision_type: str,
    symbol: str | None,
    previous_leader_symbol: str | None,
    next_leader_symbol: str | None,
    position_count: int,
    order_status_count: int,
    broker_response_count: int,
    stop_replacement_count: int,
    payload: dict | None = None,
) -> None:
    if audit_recorder is None or audit_recorder.runtime_db_path is None:
        return
    try:
        insert_signal_decision(
            path=audit_recorder.runtime_db_path,
            timestamp=now,
            source=audit_recorder.source,
            decision_id=decision_id,
            intent_id=intent_id,
            decision_type=decision_type,
            symbol=symbol,
            previous_leader_symbol=previous_leader_symbol,
            next_leader_symbol=next_leader_symbol,
            position_count=position_count,
            order_status_count=order_status_count,
            broker_response_count=broker_response_count,
            stop_replacement_count=stop_replacement_count,
            payload=payload or {},
        )
    except Exception as exc:
        _record_telemetry_error(
            audit_recorder=audit_recorder,
            now=now,
            event_type="signal_decision_insert_error",
            level_event="signal-decision-insert-error",
            payload={
                "decision_id": decision_id,
                "intent_id": intent_id,
                "decision_type": decision_type,
                "symbol": symbol,
            },
            error=str(exc),
        )


def _build_market_context_payloads(
    *,
    snapshots: list[dict],
    exchange_symbols: dict[str, object] | None = None,
    top_n: int | None = None,
    include_symbols: set[str] | None = None,
) -> tuple[dict[str, dict], Decimal | None]:
    scored = [
        {
            "symbol": snapshot["symbol"],
            "daily_change_pct": (snapshot["latest_price"] - snapshot["daily_open_price"]) / snapshot["daily_open_price"],
            "latest_price": snapshot["latest_price"],
            "daily_open_price": snapshot["daily_open_price"],
            "previous_hour_low": snapshot["previous_hour_low"],
            "current_hour_low": snapshot.get("current_hour_low", snapshot["previous_hour_low"]),
            "tradable": snapshot.get("tradable"),
            "has_previous_hour_candle": snapshot.get("has_previous_hour_candle"),
        }
        for snapshot in snapshots
        if snapshot.get("daily_open_price") not in (None, Decimal("0"))
    ]
    if not scored:
        return {}, None

    if top_n is not None:
        k = max(top_n, 2)
        top_items = heapq.nlargest(k, scored, key=lambda item: item["daily_change_pct"])
        selected_items = list(top_items[:top_n])
        if include_symbols:
            selected_symbols = {item["symbol"] for item in selected_items}
            extras = [
                item
                for item in scored
                if item["symbol"] in include_symbols and item["symbol"] not in selected_symbols
            ]
            if len(extras) > 1:
                extras.sort(key=lambda item: item["daily_change_pct"], reverse=True)
            selected_items.extend(extras)
        leader_symbol = top_items[0]["symbol"]
        leader_gap_pct = (
            top_items[0]["daily_change_pct"] - top_items[1]["daily_change_pct"]
            if len(top_items) >= 2
            else None
        )
    else:
        scored.sort(key=lambda item: item["daily_change_pct"], reverse=True)
        selected_items = scored
        leader_symbol = scored[0]["symbol"]
        leader_gap_pct = (
            scored[0]["daily_change_pct"] - scored[1]["daily_change_pct"]
            if len(scored) >= 2
            else None
        )

    payloads: dict[str, dict] = {}
    for item in selected_items:
        exchange_symbol = None if exchange_symbols is None else exchange_symbols.get(item["symbol"])
        symbol_filters = getattr(exchange_symbol, "filters", None)
        payload = {
            "latest_price": str(item["latest_price"]),
            "daily_open_price": str(item["daily_open_price"]),
            "daily_change_pct": str(item["daily_change_pct"]),
            "previous_hour_low": str(item["previous_hour_low"]),
            "current_hour_low": str(item["current_hour_low"]),
            "symbol": item["symbol"],
            "tradable": item["tradable"],
            "has_previous_hour_candle": item["has_previous_hour_candle"],
            "leader_gap_pct": str(leader_gap_pct) if item["symbol"] == leader_symbol and leader_gap_pct is not None else None,
            "step_size": str(symbol_filters.step_size) if symbol_filters is not None else None,
            "min_qty": str(symbol_filters.min_qty) if symbol_filters is not None else None,
            "tick_size": str(symbol_filters.tick_size) if symbol_filters is not None else None,
            "min_notional": str(exchange_symbol.min_notional) if exchange_symbol is not None else None,
        }
        payloads[item["symbol"]] = payload
    return payloads, leader_gap_pct


def _record_broker_orders(
    *,
    audit_recorder: AuditRecorder | None,
    now: datetime,
    responses: list[dict],
    action_type: str,
    decision_id: str | None = None,
) -> None:
    if audit_recorder is None or audit_recorder.runtime_db_path is None:
        return
    for response in responses:
        try:
            client_order_id = response.get("clientOrderId") or response.get("client_order_id")
            client_algo_id = response.get("clientAlgoId") or response.get("client_algo_id")
            quantity = response.get("quantity") or response.get("origQty")
            price = response.get("price") or response.get("stopPrice") or response.get("triggerPrice")
            insert_broker_order(
                path=audit_recorder.runtime_db_path,
                timestamp=now,
                source=audit_recorder.source,
                action_type=action_type,
                order_type=response.get("type") or response.get("orderType"),
                symbol=response.get("symbol"),
                order_id=str(response.get("orderId")) if response.get("orderId") is not None else None,
                client_order_id=client_order_id,
                client_algo_id=client_algo_id,
                decision_id=decision_id,
                intent_id=response.get("intent_id") or build_intent_id_from_client_order_id(client_order_id or client_algo_id),
                order_status=response.get("status"),
                side=response.get("side"),
                quantity=float(quantity) if quantity not in (None, "") else None,
                price=float(price) if price not in (None, "") else None,
                payload=response,
            )
        except Exception as exc:
            _record_telemetry_error(
                audit_recorder=audit_recorder,
                now=now,
                event_type="broker_order_insert_error",
                level_event="broker-order-insert-error",
                payload={
                    "decision_id": decision_id,
                    "symbol": response.get("symbol"),
                    "order_id": response.get("orderId"),
                    "client_order_id": response.get("clientOrderId"),
                    "client_algo_id": response.get("clientAlgoId"),
                },
                error=str(exc),
            )


def _record_account_snapshot(
    *,
    audit_recorder: AuditRecorder | None,
    now: datetime,
    leader_symbol: str | None,
    decision_id: str | None = None,
    intent_id: str | None = None,
    position_count: int,
    open_order_count: int,
    account_info: dict | None,
    payload: dict | None = None,
) -> None:
    if audit_recorder is None or audit_recorder.runtime_db_path is None or account_info is None:
        return
    try:
        insert_account_snapshot(
            path=audit_recorder.runtime_db_path,
            timestamp=now,
            source=audit_recorder.source,
            decision_id=decision_id,
            intent_id=intent_id,
            wallet_balance=account_info.get("totalWalletBalance"),
            available_balance=account_info.get("availableBalance"),
            equity=account_info.get("totalMarginBalance"),
            unrealized_pnl=account_info.get("totalUnrealizedProfit"),
            position_count=position_count,
            open_order_count=open_order_count,
            leader_symbol=leader_symbol,
            payload=payload or account_info,
        )
    except Exception as exc:
        _record_telemetry_error(
            audit_recorder=audit_recorder,
            now=now,
            event_type="account_snapshot_insert_error",
            level_event="account-snapshot-insert-error",
            payload={
                "decision_id": decision_id,
                "intent_id": intent_id,
                "leader_symbol": leader_symbol,
            },
            error=str(exc),
        )


build_snapshot_market_context_payload = _build_snapshot_market_context_payload
build_market_context_payloads = _build_market_context_payloads
record_position_snapshot = _record_position_snapshot
record_signal_decision = _record_signal_decision
record_broker_orders = _record_broker_orders
record_account_snapshot = _record_account_snapshot
