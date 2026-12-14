from __future__ import annotations

import heapq
from datetime import datetime
from decimal import Decimal
from operator import itemgetter

from .market_data_cache import LiveMarketDataCache


def _build_live_snapshots(
    *,
    symbols: list[str],
    held_symbols: set[str],
    client,
    now: datetime,
    market_data_cache: LiveMarketDataCache | None = None,
    prefetched_tickers: list[dict] | None = None,
) -> list[dict]:
    snapshots, _, _ = build_live_market(
        symbols=symbols, held_symbols=held_symbols, client=client, now=now,
        market_data_cache=market_data_cache, prefetched_tickers=prefetched_tickers,
    )
    return snapshots


def build_live_market(
    *,
    symbols: list[str],
    held_symbols: set[str],
    client,
    now: datetime,
    market_data_cache: LiveMarketDataCache | None = None,
    prefetched_tickers: list[dict] | None = None,
    audit_top_n: int | None = None,
) -> tuple[list[dict], list[dict], int]:
    """Return snapshots in input order, trading candidates and full quote count."""
    cache = market_data_cache or LiveMarketDataCache()
    tracked_symbols = list(dict.fromkeys([*symbols, *sorted(held_symbols)]))
    latest_prices = cache.latest_prices(
        symbols=tracked_symbols,
        client=client,
        fallback_symbols=held_symbols,
        prefetched_tickers=prefetched_tickers,
        now=now,
    )
    cache.ensure_daily_open_prices(
        symbols=tracked_symbols,
        client=client,
        now=now,
        priority_symbols=held_symbols,
    )

    prices: list[tuple[str, Decimal, Decimal]] = []
    scores: list[tuple[Decimal, str]] = []
    leader_symbol: str | None = None
    best_leader_key: tuple[Decimal, str] | None = None
    for symbol in tracked_symbols:
        latest_price = latest_prices.get(symbol)
        daily_open_price = cache.daily_open_prices.get(symbol)
        if latest_price is None or daily_open_price is None:
            continue
        prices.append((symbol, daily_open_price, latest_price))
        if daily_open_price == 0:
            continue
        change_pct = (latest_price - daily_open_price) / daily_open_price
        if audit_top_n is not None:
            scores.append((change_pct, symbol))
        if daily_open_price > 0:
            leader_key = (-change_pct, symbol)
            if best_leader_key is None or leader_key < best_leader_key:
                best_leader_key = leader_key
                leader_symbol = symbol

    if not prices:
        return [], [], 0

    symbols_requiring_hour_data = set(held_symbols)
    if leader_symbol is not None:
        symbols_requiring_hour_data.add(leader_symbol)

    cache.ensure_previous_hour_lows(symbols=symbols_requiring_hour_data, client=client, now=now)
    zero = Decimal("0")
    missing_low = (False, zero)
    current_hour_symbols = set()
    for symbol in symbols_requiring_hour_data:
        has_candle, low = cache.previous_hour_lows.get(symbol, missing_low)
        if has_candle and latest_prices.get(symbol, zero) < low:
            current_hour_symbols.add(symbol)
    cache.ensure_current_hour_lows(symbols=current_hour_symbols, client=client, now=now)

    symbol_count = len(prices)
    if audit_top_n is not None:
        # Audit ties follow input order. The trading leader uses symbol order
        # and can fall outside the audit cut when many changes are equal.
        ranked = heapq.nlargest(max(2, audit_top_n), scores, key=itemgetter(0))
        selected = symbols_requiring_hour_data.union(symbol for _, symbol in ranked)
        prices = [row for row in prices if row[0] in selected]

    snapshots: list[dict] = []
    candidates: list[dict] = []
    for symbol, daily_open_price, latest_price in prices:
        has_previous_hour_candle, previous_hour_low = cache.previous_hour_lows.get(symbol, missing_low)
        current_hour_low = cache.current_hour_lows.get(symbol, previous_hour_low)
        snapshot = {
            "symbol": symbol,
            "daily_open_price": daily_open_price,
            "latest_price": latest_price,
            "tradable": True,
            "previous_hour_low": previous_hour_low,
            "has_previous_hour_candle": has_previous_hour_candle,
            "current_hour_low": current_hour_low,
        }
        snapshots.append(snapshot)
        if symbol in symbols_requiring_hour_data:
            candidates.append(snapshot)
    return snapshots, candidates, symbol_count
