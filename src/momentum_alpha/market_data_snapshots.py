from __future__ import annotations

from datetime import datetime
from decimal import Decimal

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
    snapshots, _ = build_live_market(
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
) -> tuple[list[dict], list[dict]]:
    """Return all quotes in input order and the subset used for trading."""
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
    leader_symbol: str | None = None
    best_leader_key: tuple[Decimal, str] | None = None
    for symbol in tracked_symbols:
        latest_price = latest_prices.get(symbol)
        daily_open_price = cache.daily_open_prices.get(symbol)
        if latest_price is None or daily_open_price is None:
            continue
        if daily_open_price > 0:
            change_pct = (latest_price - daily_open_price) / daily_open_price
            leader_key = (-change_pct, symbol)
            if best_leader_key is None or leader_key < best_leader_key:
                best_leader_key = leader_key
                leader_symbol = symbol
        prices.append((symbol, daily_open_price, latest_price))

    if not prices:
        return [], []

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
    return snapshots, candidates
