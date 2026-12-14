from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal

from momentum_alpha.audit import AuditRecorder
from momentum_alpha.broker import BinanceBroker
from momentum_alpha.config import StrategyConfig
from momentum_alpha.live_account_state import (
    LiveAccountStateCache,
    is_position_mode_error,
)
from momentum_alpha.exchange_info import parse_exchange_info
from momentum_alpha.market_data import LiveMarketDataCache, _resolve_symbols
from momentum_alpha.market_data_snapshots import build_live_market
from momentum_alpha.models import Position, StrategyState
from momentum_alpha.orders import is_strategy_client_order_id
from momentum_alpha.reconciliation import (
    build_stop_coverage_reconciliation_plan,
    build_missing_stop_reconciliation_plan,
    build_stale_stop_reconciliation_plan,
    build_stop_reconciliation_plan,
    find_uncovered_stop_symbols,
    merge_position_history,
    restore_state,
)
from momentum_alpha.runtime import process_runtime_tick
from momentum_alpha.runtime_schema import runtime_write_session
from momentum_alpha.runtime_store import RuntimeStateStore
from momentum_alpha.runtime_sync_state import RuntimeSyncStateStore
from momentum_alpha.strategy_state_codec import StoredStrategyState
from momentum_alpha.structured_log import emit_structured_log
from momentum_alpha.telemetry import (
    PollTiming,
    _build_market_context_payloads,
    _build_snapshot_market_context_payload,
    _record_account_snapshot,
    _record_broker_orders,
    _record_position_snapshot,
    _record_signal_decision,
)
from momentum_alpha.trace_ids import build_decision_id, build_intent_id_from_client_order_id, build_order_intent_id

from .poll_worker_core_execution import RunOnceResult, build_runtime_from_snapshots
from .poll_worker_core_state import _save_strategy_state


def _has_strategy_stop_evidence(
    *,
    symbol: str,
    position: Position,
    order_statuses: dict[str, dict] | None,
) -> bool:
    if position.stop_price > Decimal("0"):
        return True
    active_statuses = {"NEW", "PARTIALLY_FILLED", "PENDING"}
    for snapshot in (order_statuses or {}).values():
        if snapshot is None or snapshot.get("symbol") != symbol:
            continue
        if snapshot.get("status") not in active_statuses:
            continue
        order_type = snapshot.get("original_order_type") or snapshot.get("type") or snapshot.get("orderType")
        client_order_id = (
            snapshot.get("client_order_id")
            or snapshot.get("clientOrderId")
            or snapshot.get("clientAlgoId")
        )
        if order_type == "STOP_MARKET" and is_strategy_client_order_id(client_order_id) and str(client_order_id).endswith("s"):
            return True
    return False


def _apply_restored_stop_loss_cooldowns(
    *,
    restored_state: StrategyState,
    stored_state: StoredStrategyState | None,
    now: datetime,
) -> StrategyState:
    if stored_state is None or not stored_state.positions:
        return restored_state

    recent_stop_loss_exits = dict(restored_state.recent_stop_loss_exits)
    current_symbols = set(restored_state.positions)
    for symbol, previous_position in stored_state.positions.items():
        if symbol in current_symbols or symbol in recent_stop_loss_exits:
            continue
        if _has_strategy_stop_evidence(
            symbol=symbol,
            position=previous_position,
            order_statuses=stored_state.order_statuses,
        ):
            recent_stop_loss_exits[symbol] = now

    if recent_stop_loss_exits == restored_state.recent_stop_loss_exits:
        return restored_state
    return replace(restored_state, recent_stop_loss_exits=recent_stop_loss_exits)


def _prefer_position_history(existing: Position | None, candidate: Position) -> Position:
    """Keep richer leg history when restored data would collapse a position."""
    return merge_position_history(existing, candidate)


def _is_add_on_client_order_id(client_order_id: str | None) -> bool:
    intent_id = build_intent_id_from_client_order_id(client_order_id)
    return bool(intent_id and intent_id.rsplit("_", 1)[-1].startswith("a"))


def _release_rejected_base_entries(
    *,
    result: RunOnceResult,
    submit_orders: bool,
    previous_leader_symbol: str | None,
) -> RunOnceResult:
    """Allow a later leader rotation after a locally skipped or rejected base order."""

    if not submit_orders:
        return result
    base_symbols = {intent.symbol for intent in result.runtime_result.decision.base_entries}
    if not base_symbols:
        return result

    planned_base_symbols = {
        order.get("symbol")
        for order in result.execution_plan.entry_orders
        if not _is_add_on_client_order_id(order.get("newClientOrderId"))
    }
    released_symbols = base_symbols - planned_base_symbols
    retryable_symbols: set[str] = set()
    for failure in result.entry_order_failures:
        client_order_id = failure.get("clientOrderId") or failure.get("client_order_id")
        symbol = failure.get("symbol")
        if (
            symbol in base_symbols
            and not _is_add_on_client_order_id(client_order_id)
        ):
            if failure.get("retryable") is True:
                retryable_symbols.add(symbol)
                released_symbols.add(symbol)
            elif failure.get("retryable") is False:
                released_symbols.add(symbol)
    if not released_symbols:
        return result

    next_state = result.runtime_result.next_state
    daily_signal_times = dict(next_state.daily_base_signal_times)
    daily_signal_counts = dict(next_state.daily_base_signal_counts)
    for symbol in released_symbols:
        daily_signal_times.pop(symbol, None)
        daily_signal_counts.pop(symbol, None)
    return replace(
        result,
        runtime_result=replace(
            result.runtime_result,
            next_state=replace(
                next_state,
                previous_leader_symbol=(
                    previous_leader_symbol
                    if retryable_symbols
                    else next_state.previous_leader_symbol
                ),
                daily_base_signal_times=daily_signal_times,
                daily_base_signal_counts=daily_signal_counts,
            ),
        ),
    )


def _repair_failed_stop_coverage(
    *,
    broker: BinanceBroker,
    failed_stop_orders: list[dict],
    runtime_market: dict,
    current_day: datetime,
    previous_leader_symbol: str | None,
    position_side: str | None,
    position_risk: list[dict] | tuple[dict, ...],
    open_orders: list[dict] | tuple[dict, ...],
) -> tuple[list[tuple[str, Decimal]], list[dict], list[dict]]:
    failed_symbols = {failure.get("symbol") for failure in failed_stop_orders if failure.get("symbol")}
    if not failed_symbols:
        return [], [], []
    recovered_state = restore_state(
        current_day=current_day.date().isoformat(),
        previous_leader_symbol=previous_leader_symbol,
        position_risk=list(position_risk),
        open_orders=list(open_orders),
    )
    replacements = [
        replacement
        for replacement in build_stop_coverage_reconciliation_plan(
            state=recovered_state,
            market=runtime_market,
            open_orders=open_orders,
        )
        if replacement[0] in failed_symbols
    ]
    if not replacements:
        return [], [], []
    responses = broker.replace_stop_orders(
        replacements=[
            (symbol, str(recovered_state.positions[symbol].total_quantity), str(stop_price))
            if position_side is None
            else (symbol, str(recovered_state.positions[symbol].total_quantity), str(stop_price), position_side)
            for symbol, stop_price in replacements
        ]
    )
    return replacements, responses, list(getattr(broker, "last_stop_replacement_failures", []) or [])


def _verify_stop_protection(
    *,
    current_day: datetime,
    previous_leader_symbol: str | None,
    position_risk: list[dict] | tuple[dict, ...],
    open_orders: list[dict] | tuple[dict, ...],
) -> tuple[str, list[str], str | None]:
    try:
        state = restore_state(
            current_day=current_day.astimezone(timezone.utc).date().isoformat(),
            previous_leader_symbol=previous_leader_symbol,
            position_risk=list(position_risk),
            open_orders=list(open_orders),
        )
        uncovered_symbols = find_uncovered_stop_symbols(state=state, open_orders=list(open_orders))
    except Exception as exc:
        return "check_failed", [], str(exc)
    if uncovered_symbols:
        return "unprotected", uncovered_symbols, None
    return "confirmed", [], None


def run_once_live(
    *,
    symbols: list[str] | None,
    now: datetime,
    previous_leader_symbol: str | None,
    client,
    broker: BinanceBroker,
    submit_orders: bool,
    restore_positions: bool = False,
    execute_stop_replacements: bool = False,
    runtime_state_store: RuntimeStateStore | None = None,
    market_data_cache: LiveMarketDataCache | None = None,
    account_state_cache: LiveAccountStateCache | None = None,
    audit_recorder: AuditRecorder | None = None,
    last_add_on_hour: int | None = None,
    logger: object | None = None,
    strategy_config: StrategyConfig | None = None,
    timing: PollTiming | None = None,
) -> RunOnceResult:
    if timing is None:
        timing = PollTiming()
    if submit_orders and not restore_positions:
        raise ValueError("live order submission requires restore_positions=True")
    if submit_orders and not execute_stop_replacements:
        raise ValueError("live order submission requires execute_stop_replacements=True")

    strategy_config = strategy_config or StrategyConfig.from_env()
    stored_state = runtime_state_store.load() if runtime_state_store is not None else None
    runtime_sync_store = (
        RuntimeSyncStateStore(path=runtime_state_store.path)
        if runtime_state_store is not None
        else None
    )

    def _begin_live_order_priority(reason: str) -> datetime | None:
        if runtime_sync_store is None:
            return None
        try:
            runtime_sync_store.request_control(
                key="live_order_priority",
                requested_at=now,
                reason=reason,
            )
            return now
        except Exception as exc:
            if logger is not None:
                emit_structured_log(
                    logger,
                    service="poll",
                    event="live-priority-persist-error",
                    level="ERROR",
                    reason=reason,
                    error=str(exc),
                )
            return None

    def _end_live_order_priority(requested_at: datetime | None) -> None:
        if runtime_sync_store is None or requested_at is None:
            return
        try:
            runtime_sync_store.clear_control(
                key="live_order_priority",
                requested_at=requested_at,
            )
        except Exception as exc:
            if logger is not None:
                emit_structured_log(
                    logger,
                    service="poll",
                    event="live-priority-clear-error",
                    level="ERROR",
                    error=str(exc),
                )
    if account_state_cache is None:
        account_state_cache = LiveAccountStateCache(
            client=client,
            runtime_db_path=(runtime_state_store.path if runtime_state_store is not None else None),
        )
    # Only the unfiltered ticker batch is independent of restored positions.
    parallel_tickers = (
        symbols is not None and len(symbols) > 0
        and market_data_cache is not None
        and getattr(client, "supports_concurrent_requests", False) is True
        and callable(getattr(client, "fetch_ticker_prices", None))
        and market_data_cache.fresh_stream_prices(symbols=symbols, now=now) is None
    )
    timing.switch("account_and_tickers" if parallel_tickers else "account")
    with (ThreadPoolExecutor(max_workers=1) if parallel_tickers else nullcontext()) as pool:
        ticker_read = pool.submit(client.fetch_ticker_prices) if pool is not None else None
        account_snapshot = account_state_cache.snapshot(
            now=now,
            stored_state=stored_state,
            restore_positions=restore_positions,
            submit_orders=submit_orders,
        )
        prefetched_tickers = ticker_read.result() if ticker_read is not None else None
    read_ms = timing.switch("restore")
    if parallel_tickers and logger is not None:
        emit_structured_log(
            logger,
            service="poll",
            event="parallel-account-tickers",
            elapsed_ms=read_ms,
        )
    current_day = now.astimezone(timezone.utc).date()
    stored_daily_base_signal_times = {}
    stored_daily_base_signal_counts = {}
    if stored_state is not None and stored_state.current_day == current_day.isoformat():
        stored_daily_base_signal_times = {
            symbol: datetime.fromisoformat(timestamp)
            for symbol, timestamp in (stored_state.daily_base_signal_times or {}).items()
        }
        stored_daily_base_signal_counts = dict(stored_state.daily_base_signal_counts or {})

    position_side = account_snapshot.position_side
    if previous_leader_symbol is None and stored_state is not None:
        previous_leader_symbol = stored_state.previous_leader_symbol

    initial_state = StrategyState(
        current_day=current_day,
        previous_leader_symbol=previous_leader_symbol,
        daily_base_signal_times=stored_daily_base_signal_times,
        daily_base_signal_counts=stored_daily_base_signal_counts,
    )
    removed_positions: dict[str, Position] = {}
    restored_open_orders: list[dict] = []
    if restore_positions:
        open_orders = list(account_snapshot.open_orders)
        restored_open_orders = open_orders
        initial_state = restore_state(
            current_day=f"{now.year:04d}-{now.month:02d}-{now.day:02d}",
            previous_leader_symbol=previous_leader_symbol,
            position_risk=list(account_snapshot.position_risk),
            open_orders=open_orders,
        )
        initial_state = replace(
            initial_state,
            daily_base_signal_times=stored_daily_base_signal_times,
            daily_base_signal_counts=stored_daily_base_signal_counts,
        )
        if stored_state is not None:
            removed_positions = {
                symbol: position
                for symbol, position in (stored_state.positions or {}).items()
                if symbol not in initial_state.positions
            }
            merged_restored_positions = {
                symbol: _prefer_position_history(stored_state.positions.get(symbol), candidate)
                for symbol, candidate in initial_state.positions.items()
            }
            initial_state = replace(
                initial_state,
                positions=merged_restored_positions,
                recent_stop_loss_exits={
                    symbol: datetime.fromisoformat(timestamp)
                    for symbol, timestamp in (stored_state.recent_stop_loss_exits or {}).items()
                },
            )
            initial_state = _apply_restored_stop_loss_cooldowns(
                restored_state=initial_state,
                stored_state=stored_state,
                now=now,
            )

    timing.switch("market")
    resolved_symbols = (
        market_data_cache.resolve_symbols(symbols=symbols, client=client)
        if market_data_cache is not None
        else _resolve_symbols(symbols=symbols, client=client)
    )
    held_symbols = set(initial_state.positions)
    audit_top_n = 5
    snapshots, candidates, symbol_count = build_live_market(
        symbols=resolved_symbols,
        held_symbols=held_symbols,
        client=client,
        now=now,
        market_data_cache=market_data_cache,
        prefetched_tickers=prefetched_tickers,
        audit_top_n=audit_top_n,
    )
    snapshot_symbols = {snapshot["symbol"] for snapshot in candidates}
    missing_held_symbols = sorted(held_symbols - snapshot_symbols)
    if missing_held_symbols and logger is not None:
        emit_structured_log(
            logger,
            service="poll",
            event="held-position-market-data-missing",
            level="ERROR",
            symbols=missing_held_symbols,
        )

    timing.switch("decision")
    # Only the global leader can open a base position. Hourly actions and
    # stop reconciliation also need every held symbol, even outside the universe.
    runtime = build_runtime_from_snapshots(snapshots=candidates, config=strategy_config).with_exchange_symbols(
        market_data_cache.exchange_symbol_map(client=client)
        if market_data_cache is not None
        else parse_exchange_info(client.fetch_exchange_info())
    )
    result = RunOnceResult(
        runtime_result=process_runtime_tick(
            runtime=runtime,
            state=initial_state,
            now=now,
            position_side=position_side,
            last_add_on_hour=last_add_on_hour,
        ),
        broker_responses=[],
        stop_replacements=[],
    )
    timing.switch("risk")
    # The broker is reused across ticks, so a previous rate-limit marker must
    # not suppress this tick before its own REST calls have started.
    if hasattr(broker, "last_rate_limit_error"):
        broker.last_rate_limit_error = None
    stop_replacements: list[tuple[str, Decimal]] = []
    stop_replacement_responses: list[dict] = []
    stop_replacement_failures: list[dict] = []
    stop_protection_status = "not_applicable"
    unprotected_position_symbols: list[str] = []
    stop_protection_check_error: str | None = None
    stop_protection_verified_before_entry = False
    def _remember_dirty(symbols_to_mark, reason: str) -> None:
        if runtime_sync_store is None:
            return
        for symbol in sorted({str(symbol).upper() for symbol in symbols_to_mark if symbol}):
            try:
                runtime_sync_store.mark_dirty(
                    symbol=symbol,
                    reason=reason,
                    observed_at=now,
                )
            except Exception as exc:
                if logger is not None:
                    emit_structured_log(
                        logger,
                        service="poll",
                        event="dirty-symbol-persist-error",
                        level="ERROR",
                        symbol=symbol,
                        reason=reason,
                        error=str(exc),
                    )

    runtime_market = runtime.market
    if restore_positions and initial_state is not None:
        initial_uncovered_stop_symbols = find_uncovered_stop_symbols(
            state=initial_state,
            open_orders=restored_open_orders,
        )
        if not initial_state.positions:
            stop_protection_status = "not_applicable"
        else:
            stop_protection_status = "pending_execution" if initial_uncovered_stop_symbols else "confirmed"
        stop_replacements = build_stop_reconciliation_plan(
            state=initial_state,
            decision=result.runtime_result.decision,
        )
        missing_stop_replacements = build_missing_stop_reconciliation_plan(
            state=initial_state,
            market=runtime_market,
        )
        stale_stop_replacements = build_stale_stop_reconciliation_plan(
            state=initial_state,
            market=runtime_market,
        )
        uncovered_stop_replacements = build_stop_coverage_reconciliation_plan(
            state=initial_state,
            market=runtime_market,
            open_orders=restored_open_orders,
        )
        merged_replacements = {symbol: stop_price for symbol, stop_price in stop_replacements}
        for symbol, stop_price in stale_stop_replacements:
            merged_replacements.setdefault(symbol, stop_price)
        for symbol, stop_price in missing_stop_replacements:
            merged_replacements.setdefault(symbol, stop_price)
        for symbol, stop_price in uncovered_stop_replacements:
            merged_replacements[symbol] = stop_price
        stop_replacements = sorted(merged_replacements.items())
        if execute_stop_replacements and stop_replacements:
            _remember_dirty((symbol for symbol, _ in stop_replacements), "local_stop_replacement")
            priority_request = _begin_live_order_priority("stop_replacement")
            timing.switch("replace_stops")
            try:
                try:
                    stop_replacement_responses = broker.replace_stop_orders(
                        replacements=[
                            (
                                symbol,
                                str(initial_state.positions[symbol].total_quantity),
                                str(stop_price),
                            )
                            if position_side is None
                            else (
                                symbol,
                                str(initial_state.positions[symbol].total_quantity),
                                str(stop_price),
                                position_side,
                            )
                            for symbol, stop_price in stop_replacements
                            if symbol in initial_state.positions
                        ]
                    )
                    stop_replacement_failures = list(getattr(broker, "last_stop_replacement_failures", []) or [])
                except Exception as exc:
                    # A raised batch has no per-order result. Report it once and
                    # continue to the exchange coverage check before any entry.
                    stop_replacement_failures.extend(getattr(broker, "last_stop_replacement_failures", []))
                    stop_replacement_failures.append({
                        "status": "STOP_REPLACEMENT_BATCH_FAILED",
                        "symbols": [symbol for symbol, _ in stop_replacements],
                        "message": str(exc),
                    })
                    if logger is not None:
                        emit_structured_log(
                            logger,
                            service="poll",
                            event="stop-replacement-failed",
                            level="ERROR",
                            error=str(exc),
                        )
                    else:
                        print(f"stop replacement failed: {exc}")
            finally:
                timing.switch("risk")
                _end_live_order_priority(priority_request)
    if restore_positions and execute_stop_replacements and (
        initial_uncovered_stop_symbols or stop_replacements
    ):
        priority_request = _begin_live_order_priority("stop_protection_verification")
        try:
            account_snapshot = account_state_cache.refresh_symbols(
                symbols=set(initial_state.positions),
                now=now,
                stored_state=stored_state,
            )
        finally:
            _end_live_order_priority(priority_request)
        (
            stop_protection_status,
            unprotected_position_symbols,
            stop_protection_check_error,
        ) = _verify_stop_protection(
            current_day=now,
            previous_leader_symbol=previous_leader_symbol,
            position_risk=account_snapshot.position_risk,
            open_orders=account_snapshot.open_orders,
        )
        stop_protection_verified_before_entry = True

    rate_limit_error = getattr(broker, "last_rate_limit_error", None)
    broker_responses: list[dict] = []
    entry_order_failures: list[dict] = []
    stop_order_failures: list[dict] = []
    entries_blocked_by_stop_protection = stop_protection_status in {"unprotected", "check_failed"}
    if submit_orders:
        if rate_limit_error is None and not entries_blocked_by_stop_protection:
            _remember_dirty(
                (
                    order.get("symbol")
                    for order in [
                        *result.execution_plan.entry_orders,
                        *result.execution_plan.stop_orders,
                    ]
                ),
                "local_order_submit",
            )
            priority_request = _begin_live_order_priority("order_submission")
            if result.execution_plan.entry_orders or result.execution_plan.stop_orders:
                timing.switch("submit_orders")
            try:
                broker_responses = broker.submit_execution_plan(result.execution_plan)
                timing.switch("post_trade")
            finally:
                _end_live_order_priority(priority_request)
            entry_order_failures = list(getattr(broker, "last_entry_order_failures", []) or [])
            stop_order_failures = list(getattr(broker, "last_stop_order_failures", []) or [])
            rate_limit_error = getattr(broker, "last_rate_limit_error", None)
        elif entries_blocked_by_stop_protection:
            entry_order_failures = [
                {
                    "symbol": order.get("symbol"),
                    "clientOrderId": order.get("newClientOrderId"),
                    "status": "ENTRY_BLOCKED_STOP_PROTECTION",
                    "retryable": True,
                    "error": stop_protection_check_error,
                }
                for order in result.execution_plan.entry_orders
            ]
        result = replace(
            result,
            broker_responses=broker_responses,
            entry_order_failures=entry_order_failures,
            stop_order_failures=stop_order_failures,
            rate_limit_error=rate_limit_error,
        )
        result = _release_rejected_base_entries(
            result=result,
            submit_orders=submit_orders,
            previous_leader_symbol=previous_leader_symbol,
        )
        if stop_order_failures and rate_limit_error is None:
            timing.switch("repair_stops")
            priority_request = _begin_live_order_priority("failed_stop_coverage_repair")
            try:
                failed_symbols = {
                    str(failure.get("symbol"))
                    for failure in stop_order_failures
                    if failure.get("symbol")
                }
                account_snapshot = account_state_cache.refresh_symbols(
                    symbols=failed_symbols,
                    now=now,
                    stored_state=stored_state,
                    refresh_account=True,
                )
                repaired_replacements, repaired_responses, repaired_failures = _repair_failed_stop_coverage(
                    broker=broker,
                    failed_stop_orders=stop_order_failures,
                    runtime_market=runtime_market,
                    current_day=now,
                    previous_leader_symbol=previous_leader_symbol,
                    position_side=position_side,
                    position_risk=account_snapshot.position_risk,
                    open_orders=account_snapshot.open_orders,
                )
                stop_replacements = sorted({*stop_replacements, *repaired_replacements})
                _remember_dirty(
                    (symbol for symbol, _ in repaired_replacements),
                    "local_stop_repair",
                )
                stop_replacement_responses.extend(repaired_responses)
                stop_replacement_failures.extend(repaired_failures)
                rate_limit_error = getattr(broker, "last_rate_limit_error", None)
            except Exception as exc:
                if logger is not None:
                    emit_structured_log(
                        logger,
                        service="poll",
                        event="failed-stop-coverage-repair-failed",
                        level="ERROR",
                        error=str(exc),
                    )
            finally:
                _end_live_order_priority(priority_request)
            timing.switch("post_trade")
    result = replace(result, rate_limit_error=rate_limit_error)
    if restore_positions:
        needs_stop_verification = bool(
            initial_uncovered_stop_symbols
            or stop_order_failures
            or stop_replacement_failures
            or (execute_stop_replacements and stop_replacements)
        )
        if (
            needs_stop_verification
            and (execute_stop_replacements or stop_order_failures)
            and (not stop_protection_verified_before_entry or stop_order_failures)
        ):
            verification_symbols = {
                *initial_state.positions,
                *(failure.get("symbol") for failure in stop_order_failures if failure.get("symbol")),
                *(failure.get("symbol") for failure in stop_replacement_failures if failure.get("symbol")),
            }
            priority_request = _begin_live_order_priority("stop_protection_verification")
            try:
                account_snapshot = account_state_cache.refresh_symbols(
                    symbols={str(symbol) for symbol in verification_symbols if symbol},
                    now=now,
                    stored_state=stored_state,
                )
            finally:
                _end_live_order_priority(priority_request)
            (
                stop_protection_status,
                unprotected_position_symbols,
                stop_protection_check_error,
            ) = _verify_stop_protection(
                current_day=now,
                previous_leader_symbol=previous_leader_symbol,
                position_risk=account_snapshot.position_risk,
                open_orders=account_snapshot.open_orders,
            )
        elif initial_uncovered_stop_symbols:
            unprotected_position_symbols = initial_uncovered_stop_symbols
    if any(
        is_position_mode_error(failure.get("error") or failure.get("message"))
        for failure in [*entry_order_failures, *stop_order_failures, *stop_replacement_failures]
    ):
        account_state_cache.invalidate_position_mode()
    if logger is not None and stop_protection_status in {"unprotected", "check_failed"}:
        emit_structured_log(
            logger,
            service="poll",
            event="stop-protection-unconfirmed",
            level="ERROR",
            status=stop_protection_status,
            symbols=unprotected_position_symbols,
            error=stop_protection_check_error,
        )
    if runtime_state_store is not None:
        timing.switch("save_state")
        stored_state = runtime_state_store.load()
        merged_positions = {}
        for symbol, candidate_position in result.runtime_result.next_state.positions.items():
            merged_positions[symbol] = _prefer_position_history(
                None if stored_state is None or not stored_state.positions else stored_state.positions.get(symbol),
                candidate_position,
            )
        merged_next_state = replace(result.runtime_result.next_state, positions=merged_positions)
        result = replace(result, runtime_result=replace(result.runtime_result, next_state=merged_next_state))
        merged_state = StoredStrategyState(
            current_day=result.runtime_result.next_state.current_day.isoformat(),
            previous_leader_symbol=result.runtime_result.next_state.previous_leader_symbol,
            daily_base_signal_times={
                symbol: timestamp.isoformat()
                for symbol, timestamp in result.runtime_result.next_state.daily_base_signal_times.items()
            },
            daily_base_signal_counts=dict(result.runtime_result.next_state.daily_base_signal_counts),
            positions=result.runtime_result.next_state.positions,
            recent_stop_loss_exits={
                symbol: timestamp.isoformat()
                for symbol, timestamp in result.runtime_result.next_state.recent_stop_loss_exits.items()
            },
            processed_event_ids=stored_state.processed_event_ids if stored_state is not None else {},
            order_statuses=stored_state.order_statuses if stored_state is not None else {},
            last_add_on_hour=last_add_on_hour,
        )
        _save_strategy_state(
            runtime_state_store=runtime_state_store,
            state=merged_state,
            removed_positions=removed_positions,
            now=now,
        )
    if audit_recorder is not None:
        timing.switch("audit")
        skipped_base_symbols = [
            item.symbol
            for item in result.runtime_result.decision.skipped_base_entries
        ]
        account_info = account_snapshot.account_info
        telemetry_symbols = {
            *result.runtime_result.next_state.positions,
            *(intent.symbol for intent in result.runtime_result.decision.base_entries),
            *(intent.symbol for intent in result.runtime_result.decision.add_on_entries),
            *skipped_base_symbols,
            *(skipped.symbol for skipped in result.runtime_result.decision.skipped_add_ons),
            *result.runtime_result.decision.updated_stop_prices,
        }
        market_payloads, leader_gap_pct = _build_market_context_payloads(
            snapshots=snapshots,
            exchange_symbols=(
                market_data_cache.exchange_symbol_map(client=client) if market_data_cache is not None else None
            ),
            top_n=audit_top_n,
            include_symbols=telemetry_symbols,
        )
        decision_id = build_decision_id(now=now)
        audit_db_path = getattr(audit_recorder, "runtime_db_path", None)
        write_ctx = (
            runtime_write_session(path=audit_db_path)
            if audit_db_path is not None
            else nullcontext()
        )
        with write_ctx:
            audit_recorder.record(
                event_type="tick_result",
                now=now,
                decision_id=decision_id,
                payload={
                    "decision_id": decision_id,
                    "symbol_count": symbol_count,
                    "base_entry_symbols": [intent.symbol for intent in result.runtime_result.decision.base_entries],
                    "skipped_base_symbols": skipped_base_symbols,
                    "add_on_symbols": [intent.symbol for intent in result.runtime_result.decision.add_on_entries],
                    "updated_stop_symbols": sorted(result.runtime_result.decision.updated_stop_prices),
                    "previous_leader_symbol": previous_leader_symbol,
                    "next_previous_leader_symbol": result.runtime_result.next_state.previous_leader_symbol,
                    "broker_response_count": len(result.broker_responses),
                    "entry_order_failure_count": len(entry_order_failures),
                    "stop_order_failure_count": len(stop_order_failures),
                    "stop_replacement_count": len(stop_replacements),
                    "stop_replacement_failure_count": len(stop_replacement_failures),
                    "missing_held_symbols": missing_held_symbols,
                    "stop_protection_status": stop_protection_status,
                    "unprotected_position_symbols": unprotected_position_symbols,
                    "stop_protection_check_error": stop_protection_check_error,
                    "entry_submission_blocked_by_stop_protection": entries_blocked_by_stop_protection,
                    "account_rest_weight": account_snapshot.request_weight,
                    "account_full_sync": account_snapshot.full_sync,
                },
            )
            position_count = len(result.runtime_result.next_state.positions)
            order_status_count = len(account_snapshot.order_statuses)
            signal_records: list[tuple[str, str | None, str | None, dict]] = []
            stop_budget_usdt = strategy_config.stop_budget_usdt
            for sequence, intent in enumerate([*result.runtime_result.decision.base_entries, *result.runtime_result.decision.add_on_entries]):
                signal_records.append(
                    (
                        "base_entry" if intent.leg_type == "base" else "add_on",
                        intent.symbol,
                        build_order_intent_id(symbol=intent.symbol, opened_at=now, leg_type=intent.leg_type, sequence=sequence),
                        {
                            "leg_type": intent.leg_type,
                            "stop_price": str(intent.stop_price),
                            **{key: value for key, value in market_payloads.get(intent.symbol, {}).items() if value is not None},
                        },
                    )
                )
            signal_records.extend(
                (
                    "base_entry_skipped",
                    skipped.symbol,
                    skipped.shadow_opportunity_id,
                    {
                        "leg_type": "base",
                        "blocked_reason": skipped.reason,
                        "base_signal_sequence": skipped.base_signal_sequence,
                        "first_base_signal_at": skipped.first_base_signal_at.isoformat(),
                        "shadow_opportunity_id": skipped.shadow_opportunity_id,
                        "stop_price": str(skipped.stop_price),
                        "stop_budget_usdt": str(stop_budget_usdt),
                        **{
                            key: value
                            for key, value in market_payloads.get(skipped.symbol, {}).items()
                            if value is not None
                        },
                    },
                )
                for skipped in result.runtime_result.decision.skipped_base_entries
            )
            signal_records.extend(
                (
                    "add_on_shadow" if skipped.shadow_only else "add_on_skipped",
                    skipped.symbol,
                    None,
                    {
                        "leg_type": "add_on",
                        "blocked_reason": skipped.reason,
                        "stop_price": str(skipped.stop_price),
                        "shadow_only": skipped.shadow_only,
                        "would_add_on_under_previous_strategy": True,
                        "coverage_fee_rate": str(strategy_config.taker_fee_rate),
                        **(
                            {"base_opened_at": skipped.base_opened_at.isoformat()}
                            if skipped.base_opened_at is not None
                            else {}
                        ),
                        **(
                            {"base_age_minutes": str(skipped.base_age_minutes)}
                            if skipped.base_age_minutes is not None
                            else {}
                        ),
                        **(
                            {"expected_net_pnl_at_stop": str(skipped.expected_net_pnl_at_stop)}
                            if skipped.expected_net_pnl_at_stop is not None
                            else {}
                        ),
                        **(
                            {"candidate_quantity": str(skipped.candidate_quantity)}
                            if skipped.candidate_quantity is not None
                            else {}
                        ),
                        **{key: value for key, value in market_payloads.get(skipped.symbol, {}).items() if value is not None},
                    },
                )
                for skipped in result.runtime_result.decision.skipped_add_ons
            )
            signal_records.extend(
                (
                    "stop_update",
                    symbol,
                    None,
                    {
                        "stop_price": str(stop_price),
                        **{key: value for key, value in market_payloads.get(symbol, {}).items() if value is not None},
                    },
                )
                for symbol, stop_price in sorted(result.runtime_result.decision.updated_stop_prices.items())
            )
            if not signal_records:
                signal_records.append(
                    (
                        "no_action",
                        result.runtime_result.next_state.previous_leader_symbol,
                        None,
                        (
                            {"blocked_reason": result.runtime_result.decision.blocked_reason}
                            if result.runtime_result.decision.blocked_reason is not None
                            else {}
                        ),
                    )
                )
            for decision_type, symbol, intent_id, payload in signal_records:
                _record_signal_decision(
                    audit_recorder=audit_recorder,
                    now=now,
                    decision_id=decision_id,
                    intent_id=intent_id,
                    decision_type=decision_type,
                    symbol=symbol,
                    previous_leader_symbol=previous_leader_symbol,
                    next_leader_symbol=result.runtime_result.next_state.previous_leader_symbol,
                    position_count=position_count,
                    order_status_count=order_status_count,
                    broker_response_count=len(result.broker_responses),
                    stop_replacement_count=len(stop_replacements),
                    payload=payload,
                )
            market_context = _build_snapshot_market_context_payload(
                leader_symbol=result.runtime_result.next_state.previous_leader_symbol,
                market_payloads=market_payloads,
                leader_gap_pct=leader_gap_pct,
            )
            _record_position_snapshot(
                audit_recorder=audit_recorder,
                now=now,
                leader_symbol=result.runtime_result.next_state.previous_leader_symbol,
                decision_id=decision_id,
                position_count=position_count,
                order_status_count=order_status_count,
                symbol_count=symbol_count,
                submit_orders=submit_orders,
                restore_positions=restore_positions,
                execute_stop_replacements=execute_stop_replacements,
                positions=result.runtime_result.next_state.positions,
                market_payloads=market_payloads,
                market_context=market_context,
                payload={
                    "decision_id": decision_id,
                    "base_entry_symbols": [intent.symbol for intent in result.runtime_result.decision.base_entries],
                    "skipped_base_symbols": skipped_base_symbols,
                    "add_on_symbols": [intent.symbol for intent in result.runtime_result.decision.add_on_entries],
                    "updated_stop_symbols": sorted(result.runtime_result.decision.updated_stop_prices),
                    "stop_protection_status": stop_protection_status,
                    "unprotected_position_symbols": unprotected_position_symbols,
                },
            )
            _record_account_snapshot(
                audit_recorder=audit_recorder,
                now=now,
                leader_symbol=result.runtime_result.next_state.previous_leader_symbol,
                decision_id=decision_id,
                position_count=position_count,
                open_order_count=order_status_count,
                account_info=account_info,
                payload={
                    "decision_id": decision_id,
                    "symbol_count": symbol_count,
                    "base_entry_symbols": [intent.symbol for intent in result.runtime_result.decision.base_entries],
                    "add_on_symbols": [intent.symbol for intent in result.runtime_result.decision.add_on_entries],
                    "updated_stop_symbols": sorted(result.runtime_result.decision.updated_stop_prices),
                },
            )
            if result.broker_responses:
                audit_recorder.record(
                    event_type="broker_submit",
                    now=now,
                    decision_id=decision_id,
                    payload={"responses": result.broker_responses, "decision_id": decision_id},
                )
                _record_broker_orders(
                    audit_recorder=audit_recorder,
                    now=now,
                    responses=result.broker_responses,
                    action_type="submit_order",
                    decision_id=decision_id,
                )
            order_submit_failures = [*entry_order_failures, *stop_order_failures]
            if order_submit_failures:
                audit_recorder.record(
                    event_type="broker_submit_failures",
                    now=now,
                    decision_id=decision_id,
                    payload={"failures": order_submit_failures, "decision_id": decision_id},
                )
                _record_broker_orders(
                    audit_recorder=audit_recorder,
                    now=now,
                    responses=order_submit_failures,
                    action_type="submit_order_failed",
                    decision_id=decision_id,
                )
            if stop_replacement_responses:
                audit_recorder.record(
                    event_type="broker_replace",
                    now=now,
                    decision_id=decision_id,
                    payload={"responses": stop_replacement_responses, "decision_id": decision_id},
                )
                _record_broker_orders(
                    audit_recorder=audit_recorder,
                    now=now,
                    responses=stop_replacement_responses,
                    action_type="replace_stop_order",
                    decision_id=decision_id,
                )
            if stop_replacements:
                audit_recorder.record(
                    event_type="stop_replacements",
                    now=now,
                    decision_id=decision_id,
                    payload={
                        "replacements": [(symbol, str(stop_price)) for symbol, stop_price in stop_replacements],
                        "decision_id": decision_id,
                    },
                )
            if stop_replacement_failures:
                audit_recorder.record(
                    event_type="stop_replacement_failures",
                    now=now,
                    decision_id=decision_id,
                    payload={"failures": stop_replacement_failures, "decision_id": decision_id},
                )
            if stop_protection_status in {"unprotected", "check_failed"} or (
                submit_orders and stop_protection_status == "pending_execution"
            ):
                audit_recorder.record(
                    event_type="stop_protection_unconfirmed",
                    now=now,
                    decision_id=decision_id,
                    payload={
                        "status": stop_protection_status,
                        "symbols": unprotected_position_symbols,
                        "error": stop_protection_check_error,
                        "decision_id": decision_id,
                    },
                )
    return RunOnceResult(
        runtime_result=result.runtime_result,
        broker_responses=result.broker_responses,
        stop_replacements=stop_replacements,
        entry_order_failures=entry_order_failures,
        stop_order_failures=stop_order_failures,
        rate_limit_error=rate_limit_error,
        stop_protection_status=stop_protection_status,
        unprotected_position_symbols=unprotected_position_symbols,
        stop_protection_check_error=stop_protection_check_error,
    )
